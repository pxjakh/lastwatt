"""The drills themselves: they repeat, they work on a live-like hub, and they notice a hub that is broken."""
import json
import random
import time

import pytest
from conftest import publish, refusal, send

from lastwatt import chaos, scenario
from lastwatt import engine as engine_module
from lastwatt.checker import check
from lastwatt.contracts import ErrorCode, Plan, Refused, Report
from lastwatt.engine import Engine
from lastwatt.reducer import normalise, published_plan
from lastwatt.supervisor import Supervisor

GRACE = {k: v for k, v in scenario.GRACE.items() if k != "type"}
STAGES = {"ingest", "normalise", "plan", "check", "policy", "record"}


@pytest.fixture(scope="module")
def quick():
    """A solver with a shorter deadline, so that many hangs fit in one test run."""
    solver = Supervisor(deadline=1.5)
    yield solver
    solver.close()


def failed(verdict):
    return [c["name"] for c in verdict["checks"] if not c["ok"]]


def usable(engine, clock):
    """What must be true of a hub after any drill."""
    view = engine.view()
    assert engine.monotonic is clock and not engine.plugs.muted
    assert not any(p["label"] in (chaos.SCRIPT, "Drill guest") for p in view["people"])
    assert not any(m["stale"] for m in view["meters"]) and engine.replay()["ok"]
    problem, plan = normalise(engine.state), published_plan(engine.state)
    protected = check(problem, plan).safe or engine.state.proposal and check(problem, engine.state.proposal.plan).safe
    assert protected or engine.state.soc < engine.state.reserve and view["mode"] == "EMERGENCY"


# ---- fresh sandboxes
@pytest.fixture(scope="module")
def twice(supervisor):
    """Every drill on its own fresh hub, twice."""
    hubs = []

    def factory():
        hubs.append(Engine(":memory:", supervisor))
        return hubs[-1]
    yield [{v["case"]: v for v in chaos.run_all(factory)} for _ in range(2)]
    for hub in hubs:
        hub.close()


@pytest.mark.parametrize("name", chaos.CASES)
def test_sandbox_recovers_and_repeats(twice, name):
    one, two = twice[0][name], twice[1][name]
    assert set(one) == {"case", "title", "injected", "caught_by", "response", "recovered", "checks", "ms", "digest"}
    assert one["recovered"] and not failed(one), one
    assert one["caught_by"] in STAGES and len(one["checks"]) >= 5 and "Not applicable" not in one["response"]
    assert one["digest"] == two["digest"], (one, two)
    assert {k: v for k, v in one.items() if k != "ms"} == {k: v for k, v in two.items() if k != "ms"}
    json.dumps(one, allow_nan=False)


def test_the_contract_cases_are_all_here(twice):
    assert list(chaos.CASES) == list(twice[0]) == [
        "cloud_burst", "battery_failure", "mislabelled_device", "silent_meter", "corrupt_reading", "duplicate_command",
        "conflicting_edits", "solver_hang", "poisoned_plan", "script_in_name"]
    assert all(c.title and c.injects for c in chaos.CASES.values())


def test_the_hang_waits_for_the_real_deadline(twice):
    assert twice[0]["solver_hang"]["ms"] >= 3000


# ---- live-like hubs
def evening(engine):
    publish(engine)
    send(engine, "advance", to=8)


def grace_waits(engine):
    evening(engine)
    send(engine, "add_request", **GRACE)
    assert any(w["must_tell"] for w in engine.propose("coordinator")["withdrawn"])


def after_a_failure(engine):
    publish(engine)
    send(engine, "change_battery", wh=-5000)
    assert engine.view()["proposal"] and not engine.view()["check"]["safe"]


def before_dawn(engine):
    publish(engine)
    send(engine, "advance", to=26)


@pytest.mark.parametrize("prepare,order", [(evening, 0), (grace_waits, 1), (grace_waits, 2), (after_a_failure, 3), (before_dawn, 4)])
def test_every_drill_in_a_row_on_one_live_hub(make, clock, quick, prepare, order):
    engine, names = make(solver=quick), list(chaos.CASES)
    prepare(engine)
    random.Random(order).shuffle(names)
    now, slots = engine.state.now, []
    for name in names:
        vital = {p["id"] for p in engine.view()["people"] if p["tier"] <= 2 and p["status"] == "yes"}
        verdict = chaos.run(engine, name)
        assert verdict["recovered"], (order, names, verdict)
        usable(engine, clock)
        assert vital <= {p["id"] for p in engine.view()["people"] if p["status"] == "yes"}, (order, names, name)
        slots.append(engine.state.now)
        if "Not applicable" in verdict["response"]:
            assert prepare in (before_dawn, after_a_failure), verdict
    assert set(slots) == {now}                              # a drill never moves a night that has begun


def test_a_waiting_decision_is_still_there_afterwards(make, clock, quick):
    engine = make(solver=quick)
    grace_waits(engine)
    for name in ("duplicate_command", "conflicting_edits", "script_in_name", "mislabelled_device"):
        assert chaos.run(engine, name)["recovered"]
        assert engine.view()["proposal"], name
        assert next(p for p in engine.view()["people"] if p["label"] == "Grace")["status"] == "waiting"


def test_physical_faults_stay_and_can_be_repeated(make, clock):
    engine = make()
    evening(engine)
    caps = [engine.state.cap]
    for _ in range(4):
        verdict = chaos.run(engine, "battery_failure")
        assert verdict["recovered"]
        caps.append(engine.state.cap)
    assert caps == [13500, 9500, 5500, 1500, 1500] and "Not applicable" in verdict["response"]
    usable(engine, clock)


def test_mislabelled_picks_another_device_each_time(make, clock):
    engine, texts = make(), []
    evening(engine)
    for _ in range(3):
        texts.append(chaos.run(engine, "mislabelled_device"))
    assert "Theo" in texts[0]["response"] and "after 3 readings" in texts[0]["response"].lower()
    assert all(v["recovered"] for v in texts) and "Not applicable" in texts[-1]["response"]


@pytest.mark.parametrize("name", chaos.CASES)
def test_when_the_night_is_over(make, clock, quick, name):
    engine = make(solver=quick)
    publish(engine)
    send(engine, "advance", to=48)
    assert chaos.run(engine, name)["recovered"]
    usable(engine, clock)


@pytest.mark.parametrize("name", chaos.CASES)
def test_when_no_plan_can_pass(engine, clock, name):
    """Below the reserve the right answer is an emergency list, or an honest 'not applicable'."""
    publish(engine)
    send(engine, "read_battery", percent=5)
    verdict = chaos.run(engine, name)
    assert verdict["recovered"], verdict
    usable(engine, clock)
    if name == "cloud_burst":
        assert "No plan can pass" in verdict["response"] and engine.view()["mode"] == "EMERGENCY"


def test_with_the_plug_thread_running(supervisor):
    """The real hub: readings every few milliseconds from another thread, on the real clock."""
    engine = Engine(":memory:", supervisor)
    engine.plugs.every = 0.01
    try:
        publish(engine)
        send(engine, "advance", to=8)
        engine.plugs.start()
        for name in ("silent_meter", "corrupt_reading", "duplicate_command", "mislabelled_device", "conflicting_edits",
                     "script_in_name", "battery_failure"):
            verdict = chaos.run(engine, name)
            assert verdict["recovered"], verdict
        assert engine.monotonic is time.monotonic and engine.plugs._thread.is_alive()
        assert not any(m["stale"] for m in engine.view()["meters"])
    finally:
        engine.close()


# ---- a broken hub must fail its drills
def test_checker_that_accepts_everything(engine, monkeypatch):
    monkeypatch.setattr(engine_module, "check", lambda problem, plan: Report(
        violations=(), normal=(), worst=(), slack={"battery_wh": 1, "inverter_w": 1, "outlets": 1}))
    poisoned = chaos.run(engine, "poisoned_plan")
    assert not poisoned["recovered"] and poisoned["caught_by"] == "none"
    assert "the checker reported PROMISE_NOT_MET" in failed(poisoned) and "the poisoned plan was not used" in failed(poisoned)
    battery = chaos.run(engine, "battery_failure")
    assert not battery["recovered"] and "the hub's own safety verdict matches a separate check" in failed(battery)


def test_backup_planner_that_returns_junk(make, quick, monkeypatch):
    engine = make(solver=quick)
    publish(engine)
    monkeypatch.setattr(engine_module, "greedy", lambda *_: Plan(admitted=("nobody",), x={}, engine="greedy"))
    verdict = chaos.run(engine, "solver_hang")
    assert not verdict["recovered"] and ErrorCode.NO_SAFE_PLAN in verdict["response"]


def test_solver_that_is_never_stopped(engine, monkeypatch):
    """The fault is swallowed: no kill, no backup plan."""
    propose = engine.propose
    monkeypatch.setattr(engine, "propose", lambda who, fault=None: propose(who))
    verdict = chaos.run(engine, "solver_hang")
    assert not verdict["recovered"] and "the backup planner made the plan" in failed(verdict)


def test_lost_idempotency(engine, monkeypatch):
    monkeypatch.setattr(engine, "_stored", lambda *_: None)
    verdict = chaos.run(engine, "duplicate_command")
    assert not verdict["recovered"] and f"all {chaos.COPIES} answers are equal" in failed(verdict)


def test_lost_version_check(engine, monkeypatch):
    submit = engine.submit

    def last_writer_wins(command, who):
        with engine.lock:
            return submit({**command, "expected_version": engine.state.version}, who)
    monkeypatch.setattr(engine, "submit", last_writer_wins)
    verdict = chaos.run(engine, "conflicting_edits")
    assert "the other was refused with STALE_VERSION" in failed(verdict)


def test_deaf_meters(engine, monkeypatch):
    evening(engine)
    monkeypatch.setattr(engine.meters, "read", lambda *_: None)
    verdict = chaos.run(engine, "mislabelled_device")
    assert not verdict["recovered"] and "the planning watts now cover the real draw" in failed(verdict)


def test_silence_that_nobody_notices(engine, clock, monkeypatch):
    evening(engine)
    monkeypatch.setattr(engine.meters, "silent", lambda at: [])
    verdict = chaos.run(engine, "silent_meter")
    assert not verdict["recovered"] and "a 25% higher draw was assumed meanwhile" in failed(verdict)
    assert engine.monotonic is clock and not engine.plugs.muted


def test_bad_readings_let_through(engine, monkeypatch):
    submit = engine.submit

    def lenient(command, who):
        try:
            return submit(command, who)
        except Refused:
            return {"version": engine.state.version, "replayed": False, "result": {}}
    monkeypatch.setattr(engine, "submit", lenient)
    assert not chaos.run(engine, "corrupt_reading")["recovered"]


def test_names_that_are_rewritten(engine, monkeypatch):
    person = engine._person
    monkeypatch.setattr(engine, "_person", lambda n, o, r: person(n, o, {**r, "label": r["label"].strip("<")}))
    verdict = chaos.run(engine, "script_in_name")
    assert failed(verdict) == ["the name is stored and returned as the same plain text"]
    assert len(engine.state.people) == 11


def test_promises_withdrawn_in_silence(engine, monkeypatch):
    """A hub that publishes its own replacement although three people have to be told."""
    recover = engine._recover

    def rash():
        recover()
        if engine.state.proposal:
            send(engine, "publish_plan", plan_id=engine.state.proposal.id, told=engine.state.proposal.withdrawn)
    publish(engine)
    monkeypatch.setattr(engine, "_recover", rash)
    verdict = chaos.run(engine, "battery_failure")
    assert failed(verdict) == ["nobody critical or essential lost a promise without being told"]


def test_a_crash_is_a_verdict_not_an_exception(engine, clock, monkeypatch):
    publish(engine)

    def fall_over(*_):
        raise RuntimeError("private detail")
    monkeypatch.setattr(engine, "propose", fall_over)
    monkeypatch.setattr(engine, "check_meters", fall_over)
    for name in chaos.CASES:
        verdict = chaos.run(engine, name)
        assert verdict["case"] == name and "private detail" not in json.dumps(verdict)
        assert engine.monotonic is clock and not engine.plugs.muted
    assert not chaos.run(engine, "solver_hang")["recovered"]


def test_unknown_drill(engine):
    with pytest.raises(KeyError):
        chaos.run(engine, "earthquake")
    assert engine.state.version == 1 and refusal(engine.ticket, "x") == ErrorCode.NOT_FOUND
