import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from conftest import command, publish, reading, refusal, send

from lastwatt import engine as engine_module
from lastwatt import scenario
from lastwatt.checker import check
from lastwatt.contracts import ErrorCode, Plan
from lastwatt.eventlog import CorruptLog
from lastwatt.reducer import normalise, published_plan
from lastwatt.supervisor import SolverDown

ROOT = Path(__file__).resolve().parent.parent
GRACE = {k: v for k, v in scenario.GRACE.items() if k != "type"}


class NoSolver:
    """Stands in where a test needs the solver to be out of action, without waiting for it."""
    restarts, deadline = 0, 3.0

    def plan(self, *_):
        raise SolverDown("switched off")

    quote = plan

    def close(self):
        pass


def person(engine, label):
    return next(p for p in engine.view()["people"] if p["label"] == label)


def outlet_of(engine, label):
    return person(engine, label)["outlet"]


def listen(engine, *kinds):
    seen = []
    engine.listen(lambda kind, data: seen.append((kind, data)) if kind in kinds else None)
    return seen


# ---- the demo, end to end
def test_demo_night(engine):
    view = engine.view()
    assert (view["version"], view["mode"], view["hub"]["clock"], len(view["people"])) == (1, "REPLANNING", "16:00", 11)
    assert {p["status"] for p in view["people"]} == {"waiting"} and view["published"] is None

    first = engine.propose("coordinator")
    assert first["engine"] == "cp-sat" and first["withdrawn"] == [] and first["version"] == engine.state.version
    assert {"r10", "r11"} == set(first["refused"])          # the kettle and the space heater
    send(engine, "publish_plan", plan_id=first["id"])
    assert engine.view()["mode"] == "NORMAL"

    moved = send(engine, "advance", to=8)["result"]
    assert moved == {"now": 8, "clock": "20:00", "stopped_early": False}
    before = engine.view()
    assert len(before["curves"]["past"]) == 8 and len(before["curves"]["normal"]) == len(before["curves"]["worst"]) == 41

    grace = send(engine, "add_request", **GRACE)["result"]["id"]
    assert engine.view()["mode"] == "REPLANNING" and person(engine, "Grace")["status"] == "waiting"
    second = engine.propose("coordinator")
    lost = [w for w in second["withdrawn"] if w["must_tell"]]
    assert grace in second["gained"] and lost and all(w["tier"] == 2 for w in lost)
    moving = engine.view()["must_move"]
    assert {m["id"] for m in moving} == {w["id"] for w in lost} and all(m["by"] >= "20:00" or m["by"] < "09:00" for m in moving)
    assert refusal(send, engine, "publish_plan", plan_id=second["id"]) == ErrorCode.TELL_PEOPLE_FIRST
    assert refusal(send, engine, "publish_plan", plan_id=second["id"], told=[lost[0]["id"]] * 2) == ErrorCode.TELL_PEOPLE_FIRST \
        or len(lost) == 1

    needed = engine.quote()
    assert needed["wh"] > 0 and needed["beyond_help"] == [] and grace in needed["served"]
    send(engine, "change_battery", wh=needed["wh"])
    third = engine.propose("coordinator")
    assert not any(w["must_tell"] for w in third["withdrawn"]) and grace in third["gained"]
    send(engine, "publish_plan", plan_id=third["id"])
    after = engine.view()
    assert after["mode"] == "NORMAL" and after["check"]["safe"] and after["must_move"] == []
    assert all(p["status"] == "yes" for p in after["people"] if p["tier"] <= 2)

    send(engine, "advance", to=48)
    end = engine.view()
    assert end["hub"]["now"] == 48 and end["check"]["safe"] and len(end["curves"]["past"]) == 48
    assert engine.state.gamma == 1                          # three of four clouds were used up
    assert engine.replay()["ok"]


def test_every_stage_is_timed(engine):
    seen = listen(engine, "trace", "state")
    plan = engine.propose("coordinator")
    traces = [data for kind, data in seen if kind == "trace"]
    assert [t["stage"] for t in traces] == ["ingest", "normalise", "plan", "check", "policy", "record"]
    assert len({t["trace"] for t in traces}) == 1 and all(t["status"] == "ok" and t["ms"] >= 0 for t in traces)
    assert set(plan["ms"]) == {t["stage"] for t in traces} and plan["ms"]["plan"] > 1
    assert seen[-1] == ("state", {"version": engine.state.version, "mode": "REPLANNING"})


def test_compare_uses_one_night_for_all(engine):
    pytest.importorskip("lastwatt.baselines")
    publish(engine)
    send(engine, "advance", to=8)
    send(engine, "change_battery", wh=2000)
    rows = {r["policy"]: r for r in engine.compare()}
    assert list(rows) == ["strip", "panel", "lastwatt"]
    assert all(len(r["curve"]) == 49 and r["curve"][0] == 11000 for r in rows.values())
    assert rows["strip"]["dark_at"] is not None and rows["lastwatt"]["dark_at"] is None
    assert rows["lastwatt"]["by_tier"]["1"] == [3, 3] and rows["lastwatt"]["by_tier"]["2"] == [4, 4]
    assert rows["lastwatt"]["curve"][:8] == engine.view()["curves"]["past"]


# ---- idempotency and versions
def test_same_key_same_answer(engine):
    one = command(1, "add_request", "same-key-1", **GRACE)
    first = engine.submit(one, "coordinator")
    again = engine.submit(json.dumps(one), "coordinator")
    assert first["replayed"] is False and again == {**first, "replayed": True}
    other = command(engine.state.version, "set_forecast", "same-key-1", cloudy_slots=2)
    assert refusal(engine.submit, other, "coordinator") == ErrorCode.KEY_REUSED
    assert engine.state.version == 2 and len(engine.state.people) == 12


def test_stale_version(engine):
    send(engine, "set_forecast", cloudy_slots=5)
    assert refusal(engine.submit, command(1, "set_forecast", cloudy_slots=6), "coordinator") == ErrorCode.STALE_VERSION
    assert engine.state.gamma == 5


def together(count, work):
    """Run work(i) in `count` threads at the same moment."""
    gate, out = threading.Barrier(count), [None] * count

    def run(i):
        gate.wait()
        try:
            out[i] = work(i)
        except Exception as err:
            out[i] = err
    threads = [threading.Thread(target=run, args=(i,)) for i in range(count)]
    [t.start() for t in threads]
    [t.join(30) for t in threads]
    return out


def test_twenty_copies_at_once_change_one_thing(engine):
    one = command(1, "add_request", **GRACE)
    answers = together(20, lambda _: engine.submit(one, "coordinator"))
    assert sum(not a["replayed"] for a in answers) == 1
    assert len({json.dumps(a["result"], sort_keys=True) for a in answers}) == 1 and len({a["version"] for a in answers}) == 1
    assert len(engine.state.people) == 12


def test_two_publishes_one_winner(engine):
    plan = engine.propose("coordinator")
    answers = together(2, lambda _: engine.submit(command(plan["version"], "publish_plan", plan_id=plan["id"]), "coordinator"))
    lost = [a for a in answers if isinstance(a, Exception)]
    assert len(lost) == 1 and lost[0].code == ErrorCode.STALE_VERSION


def test_writes_go_through_while_the_solver_thinks(make):
    entered, release = threading.Event(), threading.Event()

    class Slow(NoSolver):
        def plan(self, *_):
            entered.set()
            release.wait(10)
            raise SolverDown("too slow")
    engine, box = make(solver=Slow()), []
    worker = threading.Thread(target=lambda: box.append(engine.propose("coordinator")))
    worker.start()
    assert entered.wait(5)
    start = time.perf_counter()
    send(engine, "set_forecast", cloudy_slots=6)            # would block here if planning held the lock
    engine.view()
    assert time.perf_counter() - start < 1
    release.set()
    worker.join(10)
    assert box[0]["version"] == engine.state.version        # planned again on the newer state


def test_gives_up_when_the_state_keeps_moving(make):
    class Meddling(NoSolver):
        def plan(self, *_):
            send(engine, "set_forecast", cloudy_slots=engine.state.gamma + 1)
            raise SolverDown("no")
    engine = make(solver=Meddling())
    assert refusal(engine.propose, "coordinator") == ErrorCode.STALE_VERSION
    assert engine.state.proposal is None


# ---- the log
def test_restart_rebuilds_everything(make, tmp_path):
    engine = make(tmp_path / "hub.db")
    publish(engine)
    send(engine, "advance", to=5)
    before = engine.view()
    engine.close()
    after = make(tmp_path / "hub.db").view()
    same = ("version", "fingerprint", "mode", "hub", "people", "curves", "check", "published", "log")
    assert {k: after[k] for k in same} == {k: before[k] for k in same}


def test_log_is_append_only_and_tampering_is_caught(make, tmp_path):
    path = tmp_path / "hub.db"
    engine = make(path)
    send(engine, "set_forecast", cloudy_slots=7)
    for sql in ("UPDATE log SET who='x'", "DELETE FROM log"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            engine.log.write(sql)
    assert engine.replay()["ok"]
    db = sqlite3.connect(path)                              # someone with the file and a text editor
    db.execute("DROP TRIGGER log_no_update")
    db.execute("UPDATE log SET events=replace(events,'\"gamma\": 7','\"gamma\": 1') WHERE seq=2")
    db.commit()
    db.close()
    found = engine.replay()
    assert not found["ok"] and "entry 2" in found["error"] and found["rebuilt"] is None
    engine.close()
    with pytest.raises(CorruptLog, match="Nothing was started"):
        make(path)


def test_a_file_that_is_not_a_log(make, tmp_path):
    (tmp_path / "hub.db").write_bytes(b"this is not a database" * 100)
    with pytest.raises(CorruptLog):
        make(tmp_path / "hub.db")


def test_a_second_writer_is_refused(make, tmp_path):
    one, two = make(tmp_path / "hub.db"), make(tmp_path / "hub.db")
    send(one, "set_forecast", cloudy_slots=3)
    with pytest.raises(CorruptLog, match="another process"):
        send(two, "set_forecast", cloudy_slots=9)
    assert two.state.gamma == 4 and one.replay()["ok"]


WRITER = """
import itertools, sys
from lastwatt.engine import Engine
class NoSolver:
    restarts, deadline = 0, 3.0
    def close(self): pass
engine = Engine(sys.argv[1], NoSolver())
for n in itertools.count():
    answer = engine.submit({"idempotency_key": f"writer-{n:06d}", "expected_version": engine.state.version,
                            "body": {"type": "set_forecast", "cloudy_slots": n % 49}}, "writer")
    print(answer["version"], flush=True)
"""


def test_kill_loses_no_acknowledged_command(make, tmp_path):
    process = subprocess.Popen([sys.executable, "-c", WRITER, str(tmp_path / "hub.db")], stdout=subprocess.PIPE,
                               text=True, cwd=ROOT)
    for _ in range(40):
        process.stdout.readline()
    os.kill(process.pid, signal.SIGKILL)
    acknowledged = [int(line) for line in process.stdout.read().split("\n")[:-1]] or [41]
    process.wait()
    engine = make(tmp_path / "hub.db")
    assert engine.state.version >= acknowledged[-1] >= 41
    assert engine.state.gamma == (engine.state.version - 2) % 49 and engine.replay()["ok"]


def test_nothing_changes_when_the_disk_fails(engine, monkeypatch):
    before = engine.view()["fingerprint"]

    def full(*_):
        raise sqlite3.OperationalError("database or disk is full")
    monkeypatch.setattr(engine.log, "append", full)
    with pytest.raises(sqlite3.OperationalError):
        send(engine, "set_forecast", cloudy_slots=9)
    monkeypatch.undo()
    assert engine.view()["fingerprint"] == before and engine.replay()["ok"]


# ---- the planning ladder and the modes
def test_solver_hang_falls_back(engine):
    seen, restarts, start = listen(engine, "trace"), engine.supervisor.restarts, time.perf_counter()
    plan = publish(engine, "hang")
    assert time.perf_counter() - start < 6
    assert plan["engine"] == "greedy" and "killed" in plan["note"] and engine.supervisor.restarts == restarts + 1
    assert [d["status"] for _, d in seen if d["stage"] == "plan"] == ["rejected", "fallback"]
    assert engine.view()["mode"] == "FALLBACK" and engine.view()["check"]["safe"]
    assert engine.propose("coordinator")["engine"] == "cp-sat"         # the new process works


def test_poisoned_plan_is_rejected(engine):
    seen = listen(engine, "trace")
    plan = engine.propose("coordinator", "poison")
    assert plan["engine"] == "greedy" and "PROMISE_NOT_MET" in plan["note"]
    checks = [d for _, d in seen if d["stage"] == "check"]
    assert [c["status"] for c in checks] == ["rejected", "ok"] and "PROMISE_NOT_MET" in checks[0]["detail"]


def test_holds_the_last_safe_plan(engine, monkeypatch):
    publish(engine)
    nothing = Plan(admitted=(), x={}, engine="greedy")
    monkeypatch.setattr(engine.supervisor, "plan", lambda *_: nothing)
    monkeypatch.setattr(engine_module, "greedy", lambda *_: nothing)
    version = engine.state.version
    assert refusal(engine.propose, "coordinator") == ErrorCode.NO_SAFE_PLAN
    assert engine.view()["mode"] == "HOLD_LAST_SAFE" and engine.state.version == version


def test_recovery_publishes_when_nobody_vital_loses(engine):
    publish(engine, "poison")                               # the backup planner's plan leaves almost no spare energy
    old = engine.state.published.id
    send(engine, "change_battery", wh=-300)                 # the solver can still serve everyone
    view = engine.view()
    assert engine.state.published.id > old and view["check"]["safe"] and view["proposal"] is None
    assert all(p["status"] == "yes" for p in view["people"] if p["tier"] <= 2)
    assert view["log"][0]["who"] == view["log"][1]["who"] == "system"


def test_recovery_waits_for_a_person_when_someone_vital_loses(engine):
    publish(engine)
    old = engine.state.published.id
    answer = send(engine, "change_battery", wh=-5000)
    view = engine.view()
    assert view["published"]["id"] == old and view["mode"] == "REPLANNING" and not view["check"]["safe"]
    assert any(w["must_tell"] for w in view["proposal"]["withdrawn"]) and view["must_move"]
    assert view["version"] == answer["version"] + 1
    assert refusal(send, engine, "advance", to=4) == ErrorCode.UNSAFE_PLAN


def test_emergency_and_way_out(engine):
    publish(engine)
    send(engine, "read_battery", percent=5)
    view = engine.view()
    assert view["mode"] == "EMERGENCY" and view["proposal"] is None
    assert {m["label"] for m in view["must_move"]} >= {"Rosa", "Theo"} and {m["by"] for m in view["must_move"]} == {"16:00"}
    assert refusal(engine.propose, "coordinator") == ErrorCode.NO_SAFE_PLAN
    send(engine, "read_battery", percent=85)
    assert engine.view()["check"]["safe"] and engine.view()["mode"] != "EMERGENCY"


def test_interrupted_recovery_finishes_after_a_restart(make, tmp_path, monkeypatch):
    engine = make(tmp_path / "hub.db")
    publish(engine, "poison")
    monkeypatch.setattr(engine, "_recover", lambda: None)   # as if the process died right after the commit
    send(engine, "change_battery", wh=-300)
    assert not engine.view()["check"]["safe"]
    engine.close()
    assert make(tmp_path / "hub.db").view()["check"]["safe"]


def test_time_stops_where_the_plan_breaks(make, monkeypatch):
    engine = make(solver=NoSolver())
    send(engine, "read_battery", percent=60)
    send(engine, "set_forecast", cloudy_slots=0)            # nobody allows for a cloud
    old = publish(engine)
    assert old["slack"]["battery_wh"] < 100
    monkeypatch.setattr(scenario, "CLOUDS", range(48))      # and then it never clears
    moved = send(engine, "advance", to=48)["result"]
    assert moved["stopped_early"] and engine.state.now == moved["now"] == 1
    assert engine.state.published.id > old["id"] or engine.state.proposal or engine.view()["mode"] == "EMERGENCY"
    assert engine.replay()["ok"]


# ---- meters and plugs
def test_quiet_readings_cost_no_write(engine):
    publish(engine)
    send(engine, "advance", to=5)
    version, print_ = engine.state.version, engine.view()["fingerprint"]
    rows = engine.log.rows("SELECT count(*) FROM log")
    for _ in range(100):
        engine.plugs.tick()
    assert engine.log.rows("SELECT count(*) FROM log") == rows
    view = engine.view()
    assert (view["version"], view["fingerprint"]) == (version, print_) and view["ingest"]["accepted"] >= 100


def test_plugs_only_speak_for_powered_unmuted_devices(engine):
    publish(engine)
    send(engine, "advance", to=5)
    on = set(engine.powered())
    assert on == {p["outlet"] for p in engine.view()["people"] if p["row"][5]} and len(on) >= 2
    quiet = outlet_of(engine, "Rosa")
    engine.plugs.muted.add(quiet)
    engine.plugs.tick()
    assert {r["outlet"] for r in engine.meter_rows() if r["watts"] > 0} == on - {quiet}


def test_mislabelled_device_is_corrected(engine):
    publish(engine)
    send(engine, "advance", to=5)
    outlet = outlet_of(engine, "Theo")                      # says 60 W
    engine.plugs.true_watts[outlet] = 300
    ticks = 0
    while person(engine, "Theo")["watts"] == 60 and ticks < 60:
        engine.plugs.tick()
        ticks += 1
    theo = person(engine, "Theo")
    assert ticks < 60 and 290 <= theo["watts"] <= 340 and theo["declared"] == 60
    assert engine.replay()["ok"]


def test_silent_meter_adds_a_margin_and_gives_it_back(engine, clock):
    publish(engine)
    send(engine, "advance", to=5)
    outlet, others = outlet_of(engine, "Rosa"), set(engine.powered()) - {outlet_of(engine, "Rosa")}
    engine.plugs.tick()
    engine.plugs.muted.add(outlet)
    clock.now += 61
    engine.plugs.tick()                                     # the others keep reporting
    assert others and engine.check_meters() == [outlet]
    assert person(engine, "Rosa")["watts"] == 375 and engine.check_meters() == []
    assert [r["stale"] for r in engine.meter_rows() if r["outlet"] == outlet] == [True]
    engine.plugs.muted.clear()
    engine.plugs.tick()
    assert person(engine, "Rosa")["watts"] == 300 and not any(r["stale"] for r in engine.meter_rows())


def test_margin_survives_a_restart(make, clock, tmp_path):
    engine = make(tmp_path / "hub.db")
    publish(engine)
    send(engine, "advance", to=5)
    clock.now += 61
    assert outlet_of(engine, "Rosa") in engine.check_meters()
    engine.close()
    engine = make(tmp_path / "hub.db")
    assert person(engine, "Rosa")["watts"] == 375
    engine.plugs.tick()
    assert person(engine, "Rosa")["watts"] == 300


def test_devices_without_power_are_not_silent(engine, clock):
    publish(engine)
    send(engine, "advance", to=5)
    asleep = {p["outlet"] for p in engine.view()["people"]} - set(engine.powered())
    clock.now += 3600
    assert asleep and not asleep & set(engine.check_meters())


def test_bad_readings_change_nothing(engine):
    publish(engine)
    engine.submit(reading(1, 10, 290.0), "plug")
    before = engine.view()
    bad = [reading(1, 11, float("nan")), reading(1, 11, -5), reading(1, 11, "plenty"), reading(1, 10, 290),
           reading(1, 3, 290), reading(40, 1, 100), "{not json", b"\xff\xfe", "[]", {"idempotency_key": "x"}]
    for n, item in enumerate(bad, 1):
        assert refusal(engine.submit, item, "plug") == ErrorCode.INVALID
        after = engine.view()
        assert after["ingest"]["quarantined"] == before["ingest"]["quarantined"] + n and after["ingest"]["last_bad"]
    assert after["fingerprint"] == before["fingerprint"]


def test_repeated_reading_gets_the_same_answer(engine):
    one = reading(1, 5, 280.0)
    first = engine.submit(one, "plug")
    assert engine.submit(one, "plug") == {**first, "replayed": True}


# ---- refusals
@pytest.mark.parametrize("type_,body,code", [
    ("add_request", {**GRACE, "device": "Home VENTILATOR"}, ErrorCode.NEEDS_HOSPITAL),
    ("add_request", {**GRACE, "device": "Heart-pump"}, ErrorCode.NEEDS_HOSPITAL),
    ("add_request", {**GRACE, "label": "  "}, ErrorCode.INVALID),
    ("add_request", {**GRACE, "arrive": 1}, ErrorCode.INVALID),
    ("add_request", {**GRACE, "depart": 11}, ErrorCode.INVALID),
    ("remove_request", {"request_id": "r99"}, ErrorCode.NOT_FOUND),
    ("remove_request", {"request_id": "r1"}, ErrorCode.INVALID),
    ("change_battery", {"wh": -13000}, ErrorCode.INVALID),
    ("change_battery", {"wh": 0}, ErrorCode.INVALID),
    ("advance", {"to": 5}, ErrorCode.INVALID),
    ("publish_plan", {"plan_id": 77}, ErrorCode.NOT_FOUND),
])
def test_refusals(engine, type_, body, code):
    publish(engine)
    send(engine, "advance", to=5)
    before = engine.view()["fingerprint"]
    assert refusal(send, engine, type_, **body) == code
    assert engine.view()["fingerprint"] == before


def test_refusals_without_a_plan(engine):
    assert refusal(send, engine, "advance", to=5) == ErrorCode.NO_SAFE_PLAN


def test_forty_people_at_most(make):
    engine = make(solver=NoSolver())
    for _ in range(29):
        send(engine, "add_request", **GRACE)
    assert refusal(send, engine, "add_request", **GRACE) == ErrorCode.INVALID
    assert [p["id"] for p in engine.view()["people"]] == [f"r{n}" for n in range(1, 41)]
    assert len({p["outlet"] for p in engine.view()["people"]}) == 40


def test_ids_are_never_reused(engine):
    first = send(engine, "add_request", **GRACE)["result"]
    send(engine, "remove_request", request_id=first["id"])
    second = send(engine, "add_request", **GRACE)["result"]
    assert (first["id"], second["id"]) == ("r12", "r13") and first["ticket"] != second["ticket"]


def test_opening_again_starts_clean(engine):
    publish(engine)
    send(engine, "advance", to=8)
    engine.plugs.muted.add(1)
    engine.plugs.true_watts[1] = 999
    old = engine.view()["people"][0]["ticket"]
    send(engine, "open_outage")
    view = engine.view()
    assert view["hub"]["now"] == 0 and view["published"] is None and view["curves"]["past"] == []
    assert not engine.plugs.muted and engine.plugs.true_watts[1] < 300
    assert refusal(engine.ticket, old) == ErrorCode.NOT_FOUND


def test_a_broken_listener_harms_nobody(engine):
    def broken(*_):
        raise RuntimeError("screen fell over")
    stop = engine.listen(broken)
    seen = listen(engine, "state")
    send(engine, "set_forecast", cloudy_slots=1)
    assert seen and engine.state.gamma == 1
    stop()
    assert broken not in engine.listeners


def test_published_plan_always_passes(engine):
    publish(engine)
    for change in (("set_forecast", {"cloudy_slots": 8}), ("change_battery", {"wh": 1500}), ("read_battery", {"percent": 80})):
        send(engine, change[0], **change[1])
        if engine.state.proposal is None:
            assert check(normalise(engine.state), published_plan(engine.state)).safe
