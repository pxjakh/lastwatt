"""Attempts to break the hub: hostile input, races, crashes, long random nights and rude HTTP clients."""
import itertools
import json
import os
import random
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn
from conftest import command, publish, reading, refusal, send
from fastapi.testclient import TestClient

from lastwatt import chaos, scenario
from lastwatt.api import create_app
from lastwatt.checker import check, need_met
from lastwatt.contracts import HTTP, SLOTS, ErrorCode, Refused
from lastwatt.engine import Engine
from lastwatt.eventlog import CorruptLog, fold
from lastwatt.meters import LIMIT
from lastwatt.reducer import fingerprint, normalise, published_plan
from lastwatt.supervisor import SolverDown, Supervisor

ROOT = Path(__file__).resolve().parent.parent
GRACE = {k: v for k, v in scenario.GRACE.items() if k != "type"}
PIN = {"name": "coordinator", "pin": "2468"}
SEED = int(os.environ.get("LASTWATT_SEED", "20260"))


class NoSolver:
    """The solver is out of action, so every plan comes from the backup planner."""
    restarts, deadline = 0, 3.0

    def plan(self, *_):
        raise SolverDown("switched off")

    quote = plan

    def close(self):
        pass


def body(text, version=1, key="hostile-key"):
    return f'{{"idempotency_key": "{key}", "expected_version": {version}, "body": {text}}}'


# ---- hostile input
HOSTILE = [
    "", "null", "[]", "0", '"text"', "{", "\x00", "[" * 100_000, '{"a":' * 50_000, "{}" * 10, "NaN",
    body("null"), body("[]"), body('{"type": "drop_table"}'), body('{"type": ["open_outage"]}'),
    body('{"type": "open_outage", "extra": 1}'), body('{"type": "open_outage"}', key="short"), body('{"type": "open_outage"}', key="k" * 65),
    body('{"type": "open_outage"}', version="null"), body('{"type": "open_outage"}', version=-1), body('{"type": "open_outage"}', version="1.5"),
    body('{"type": "open_outage"}', version="9" * 5000), body('{"type": "set_forecast", "cloudy_slots": 1e308}'),
    body('{"type": "set_forecast", "cloudy_slots": NaN}'), body('{"type": "set_forecast", "cloudy_slots": Infinity}'),
    body('{"type": "set_forecast", "cloudy_slots": 49}'), body('{"type": "set_forecast", "cloudy_slots": 4.5}'),
    body('{"type": "change_battery", "wh": 9223372036854775808}'), body('{"type": "change_battery", "wh": -20001}'),
    body('{"type": "advance", "to": 0}'), body('{"type": "advance", "to": -0.0}'), body('{"type": "advance", "to": 1e400}'),
    body('{"type": "read_battery", "percent": 101}'), body('{"type": "read_battery", "percent": {"$gt": 0}}'),
    body(json.dumps({"type": "publish_plan", "plan_id": 1, "told": {"r1": True}})),
    body(json.dumps({"type": "add_request", **GRACE, "label": "\ud800"})), body(json.dumps({"type": "add_request", **GRACE, "label": "x" * 41})),
    body(json.dumps({"type": "add_request", **GRACE, "watts": 1e308})), body(json.dumps({"type": "add_request", **GRACE, "watts": -0.0})),
    body(json.dumps({"type": "add_request", **GRACE, "ticket": "mine"})), body(json.dumps({"type": "add_request", **GRACE, "tier": 0})),
    body(json.dumps({"type": "add_request", **GRACE, "need": {"kind": "cycle", "slots": 4, "every": 4}})),
    body(json.dumps({"type": "add_request", **GRACE, "need": {"kind": "block", "slots": 27}})),
    '{"idempotency_key": "hostile-key", "idempotency_key": "x", "expected_version": 1, "body": {"type": "open_outage"}}',
]


@pytest.mark.parametrize("number", range(len(HOSTILE)))
def test_hostile_commands_are_quarantined(engine, number):
    before = engine.view()
    assert refusal(engine.submit, HOSTILE[number], "stranger") == ErrorCode.INVALID
    after = engine.view()
    assert after["ingest"]["quarantined"] == 1 and after["ingest"]["last_bad"]
    assert (after["version"], after["fingerprint"]) == (before["version"], before["fingerprint"])


@pytest.mark.parametrize("thing", [None, 7, 1.5, True, b"", (), set(), object(), {1: 2}, {"body": {"type": {}}}])
def test_things_that_are_not_commands(engine, thing):
    assert refusal(engine.submit, thing, "stranger") == ErrorCode.INVALID and engine.state.version == 1


@pytest.mark.parametrize("watts", ["NaN", "Infinity", "-Infinity", "1e308", "1e400", "-1e-9", "5000.01", "[]", "null", '"many"'])
def test_impossible_readings(engine, watts):
    text = f'{{"idempotency_key": "hostile-key", "body": {{"type": "meter_reading", "outlet": 1, "seq": 1, "watts": {watts}}}}}'
    assert refusal(engine.submit, text, "stranger") == ErrorCode.INVALID
    assert engine.meters.channels[1].seq == -1 and engine.state.version == 1


def test_negative_zero_is_zero(engine):
    engine.submit(reading(1, 1, -0.0), "plug")
    assert engine.view()["meters"][0]["watts"] == 0 and engine.meters.channels[1].score == 0


NAMES = ["نور", "\u202eevil\u202c", "Ω≈ç√", "👩‍🦽" * 5, "a\u0000b", "\n\t|", "'; DROP TABLE log;--", "{{7*7}}", "%s%n", "${x}",
         "</script><script>alert(1)</script>", "r1", "\ufeffbom", "\u0301" * 40]


def test_strange_names_survive_a_restart_unchanged(make, tmp_path):
    engine = make(tmp_path / "hub.db", NoSolver())
    tickets = [send(engine, "add_request", **{**GRACE, "label": name})["result"]["ticket"] for name in NAMES]
    engine.close()
    engine = make(tmp_path / "hub.db", NoSolver())
    assert [p["label"] for p in engine.view()["people"]][11:] == NAMES
    assert [engine.ticket(t)["label"] for t in tickets] == NAMES and engine.replay()["ok"]
    assert engine.view()["people"][0]["label"] == "Rosa"


def test_one_strange_reading_does_not_stop_the_others(engine):
    """A meter may send any whole number as its sequence. That may cost its own channel, not everyone else's."""
    publish(engine)
    send(engine, "advance", to=8)
    first, *others = engine.powered()
    assert others
    text = f'{{"idempotency_key": "huge-number", "body": {{"type": "meter_reading", "outlet": {first}, "seq": {"9" * 4300}, "watts": 290}}}}'
    try:
        engine.submit(text, "stranger")
    except Refused:
        pass
    before = engine.meters.accepted
    engine.plugs.tick()
    assert engine.meters.accepted >= before + len(others)


# ---- keys, versions and stale decisions
def test_keys_are_shared_by_all_users(engine):
    one = command(1, "add_request", "shared-key", **GRACE)
    first = engine.submit(one, "coordinator")
    assert engine.submit(one, "night shift") == {**first, "replayed": True}
    assert refusal(engine.submit, command(2, "open_outage", "shared-key"), "night shift") == ErrorCode.KEY_REUSED
    assert refusal(engine.submit, command(2, "set_forecast", "first-start", cloudy_slots=0), "x") == ErrorCode.KEY_REUSED
    taken = reading(1, 1, 290)
    engine.submit(taken, "plug")
    assert refusal(engine.submit, {**taken, "body": {**taken["body"], "watts": 291}}, "plug") == ErrorCode.KEY_REUSED
    assert len(engine.state.people) == 12


def test_refused_commands_do_not_use_up_their_key(engine):
    one = command(1, "advance", "try-again-later", to=4)
    assert refusal(engine.submit, one, "coordinator") == ErrorCode.NO_SAFE_PLAN
    publish(engine)
    assert engine.submit({**one, "expected_version": engine.state.version}, "coordinator")["result"]["now"] == 4


CHANGES = [("add_request", GRACE), ("remove_request", {"request_id": "r8"}), ("set_forecast", {"cloudy_slots": 4}),
           ("change_battery", {"wh": 100}), ("read_battery", {"percent": 80}), ("advance", {"to": 1}), ("open_outage", {})]


@pytest.mark.parametrize("type_,change", CHANGES)
def test_any_change_makes_an_old_proposal_unpublishable(engine, type_, change):
    publish(engine)
    old = engine.propose("coordinator")
    send(engine, type_, **change)
    assert engine.state.proposal is None
    print_ = engine.view()["fingerprint"]
    assert refusal(send, engine, "publish_plan", plan_id=old["id"]) == ErrorCode.NOT_FOUND
    assert refusal(engine.submit, command(old["version"], "publish_plan", plan_id=old["id"]), "c") == ErrorCode.STALE_VERSION
    assert engine.view()["fingerprint"] == print_


def test_a_meter_correction_also_ends_a_proposal(engine):
    publish(engine)
    old = engine.propose("coordinator")
    for seq in range(9):
        engine.submit(reading(8, seq, 400.0), "plug")
    assert engine.state.people["r8"].watts > 120
    assert refusal(send, engine, "publish_plan", plan_id=old["id"]) == ErrorCode.NOT_FOUND


def test_only_the_waiting_plan_can_be_published(engine):
    first, second = engine.propose("anna"), engine.propose("ben")
    for plan_id in (first["id"], second["id"] + 1, 0):
        assert refusal(send, engine, "publish_plan", plan_id=plan_id) == ErrorCode.NOT_FOUND
    for plan_id in (-1, 10 ** 30):
        assert refusal(send, engine, "publish_plan", plan_id=plan_id) == ErrorCode.INVALID
    send(engine, "publish_plan", plan_id=second["id"])
    assert refusal(send, engine, "publish_plan", plan_id=second["id"]) == ErrorCode.NOT_FOUND


def test_someone_who_must_be_told_leaves_first(engine):
    publish(engine)
    send(engine, "change_battery", wh=-5000)
    tell = [w["id"] for w in engine.view()["proposal"]["withdrawn"] if w["must_tell"]]
    assert refusal(send, engine, "publish_plan", plan_id=engine.state.proposal.id, told=["r99", "", *tell[1:]]) == ErrorCode.TELL_PEOPLE_FIRST
    ticket = engine.state.people[tell[0]].ticket
    send(engine, "remove_request", request_id=tell[0])
    assert refusal(engine.ticket, ticket) == ErrorCode.NOT_FOUND
    assert tell[0] not in {m["id"] for m in engine.view()["must_move"]}
    plan = publish(engine)
    assert tell[0] not in plan["rows"] and tell[0] not in {w["id"] for w in plan["withdrawn"]}
    assert engine.view()["check"]["safe"] and engine.replay()["ok"]


# ---- crowds, floods and long nights
def test_forty_people_arrive(engine):
    rng = random.Random(SEED)
    for n in range(29):
        c, arrive = rng.choice(scenario.CATALOG), rng.randint(0, 20)
        send(engine, "add_request", label=f"Guest {n}", device=c["device"], watts=c["watts"], tier=c["tier"], arrive=arrive,
             depart=min(SLOTS, arrive + c["stay_slots"]), need=c["need"])
    publish(engine)
    view = engine.view()
    assert len(view["people"]) == 40 and view["check"]["safe"] and view["mode"] in ("NORMAL", "FALLBACK"), f"seed {SEED}"
    assert refusal(send, engine, "add_request", **GRACE) == ErrorCode.INVALID
    assert send(engine, "advance", to=48)["result"]["now"] == 48 or not engine.view()["check"]["safe"]
    for p in engine.view()["people"]:                       # what was promised is what flowed
        if p["status"] == "yes" and engine.state.now == 48:
            assert need_met(next(d for d in normalise(engine.state).loads if d.id == p["id"]), p["row"]), f"seed {SEED}: {p['label']}"


def test_meter_flood(make):
    """Eight threads, thousands of readings in random order: the state still belongs to the log."""
    engine = make(solver=NoSolver())
    publish(engine)
    send(engine, "advance", to=5)
    errors = []

    def flood(n):
        rng = random.Random(SEED + n)
        for _ in range(400):
            try:
                engine.submit(reading(rng.randint(1, 14), rng.randint(0, 3000), rng.choice([0, 40, 300, 1000.5, 4999.9])), "plug")
            except Refused as err:
                if err.code != ErrorCode.INVALID:
                    errors.append(err)
            except Exception as err:
                errors.append(err)
    threads = [threading.Thread(target=flood, args=(n,)) for n in range(8)]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    view = engine.view()
    assert not errors and view["ingest"]["accepted"] + view["ingest"]["quarantined"] >= 3200, f"seed {SEED}"
    assert all(0 < p.watts <= 6250 for p in engine.state.people.values())
    assert all(c.score <= LIMIT for c in engine.meters.channels.values()) and engine.replay()["ok"]


class Witness:
    """Follows a hub from outside and checks everything that must always hold."""

    def __init__(self, engine, note):
        self.engine, self.note, self.shadow, self.seen = engine, note, None, 0
        self.vital = set()
        self.look(None, ())

    def look(self, sent, told):
        engine, note, view = self.engine, self.note, self.engine.view()
        json.dumps(view, allow_nan=False)
        state, problem = engine.state, normalise(engine.state)
        plan = published_plan(state)
        safe = plan is not None and check(problem, plan).safe
        assert view["check"]["safe"] == (safe if plan else state.soc >= state.reserve), note
        if not safe:
            assert view["mode"] in ("REPLANNING", "EMERGENCY"), (note, view["mode"])
        if view["mode"] == "EMERGENCY":
            owed = {p["id"] for p in view["people"] if p["tier"] <= 2 and p["status"] == "yes" and any(p["row"][state.now:])}
            assert owed == {m["id"] for m in view["must_move"]}, note
        if state.proposal:
            assert check(problem, state.proposal.plan).safe, note
        assert 0 <= state.soc <= state.cap and all(0 <= v for v in state.soc_path), note
        assert len(state.soc_path) == len(state.sun_seen) == state.now and all(len(p.history) == state.now for p in state.people.values()), note
        assert len({p.outlet for p in state.people.values()}) == len(state.people) <= 40, note

        # a replay kept up to date entry by entry gives the live state
        for row in engine.log.rows("SELECT seq, events FROM log WHERE seq > ? ORDER BY seq", self.seen):
            self.shadow = fold(self.shadow or type(state)(), json.loads(row[1]))
            self.seen = row[0]
        assert self.seen == state.version and fingerprint(self.shadow) == view["fingerprint"], note

        # a critical or essential promise ends only by an explicit publish that names the person, or by leaving
        vital = {p["id"] for p in view["people"] if p["tier"] <= 2 and p["status"] == "yes"}
        if sent != "open_outage":
            assert self.vital - vital <= set(told), (note, sent, self.vital - vital)
        self.vital = vital


def random_night(engine, clock, rng, steps, note):
    witness = Witness(engine, note)
    counts, faults = {}, [None] * 6 + ["poison"]

    def one():
        """One random act. Returns its type and the ids that may lose a promise by it."""
        s = engine.state
        act = rng.choices(["add", "remove", "forecast", "battery", "charge", "advance", "propose", "publish", "meter", "silent", "noise",
                           "stale", "reopen"], [10, 6, 6, 6, 5, 9, 12, 14, 14, 3, 4, 4, 1 if s.now > 30 else 0])[0]
        if act == "add":
            c, arrive = rng.choice(scenario.CATALOG), rng.randint(max(0, s.now - 1), 47)
            send(engine, "add_request", label=rng.choice(NAMES), device=c["device"], watts=c["watts"], tier=c["tier"], arrive=arrive,
                 depart=min(SLOTS, arrive + c["stay_slots"]), need=c["need"])
        elif act == "remove":
            who = rng.choice([*s.people, "r999"])
            send(engine, "remove_request", request_id=who)
            return "remove_request", {who}
        elif act == "forecast":
            send(engine, "set_forecast", cloudy_slots=rng.choice([0, 2, 4, 9, 48]))
        elif act == "battery":
            send(engine, "change_battery", wh=rng.choice([-4000, -1500, -200, 800, 4000]))
        elif act == "charge":
            send(engine, "read_battery", percent=rng.choice([3, 20, 45, 70, 100]))
        elif act == "advance":
            send(engine, "advance", to=min(48, s.now + rng.randint(0, 4)) or 1)
        elif act == "propose":
            engine.propose("coordinator", rng.choice(faults))
        elif act == "publish":
            waiting = s.proposal
            told = [i for i in waiting.withdrawn if rng.random() < 0.9] if waiting else []
            send(engine, "publish_plan", plan_id=waiting.id if waiting else 1, told=told)
            return "publish_plan", set(told)
        elif act == "meter":
            outlet = rng.choice([*engine.meters.channels, 63])
            channel = engine.meters.channels.get(outlet)
            base, factor = (channel.declared, rng.choice([0, 0.9, 1, 1.3, 4])) if channel else (1, 1)
            for n in range(rng.randint(1, 8)):
                engine.submit(reading(outlet, (channel.seq if channel else 0) + 1, min(5000, base * factor)), "plug")
        elif act == "silent":
            clock.now += rng.choice([10, 61, 500])
            engine.check_meters()
        elif act == "noise":
            engine.submit(rng.choice(HOSTILE), "stranger")
        elif act == "stale":
            engine.submit(command(max(0, s.version - rng.randint(1, 5)), "set_forecast", cloudy_slots=1), "coordinator")
        else:
            send(engine, "open_outage")
            return "open_outage", set()
        return act, set()

    for step in range(steps):
        try:
            sent, told = one()
            counts[sent] = counts.get(sent, 0) + 1
        except Refused as err:
            sent, told = None, set()
            counts[err.code] = counts.get(err.code, 0) + 1
            assert err.code != ErrorCode.INTERNAL
        witness.note = f"{note}, step {step}, counts {counts}"
        witness.look(sent, told)
    assert engine.replay()["ok"], note
    return counts


@pytest.mark.parametrize("seed", range(SEED, SEED + 4))
def test_random_nights_with_the_backup_planner(make, clock, seed, tmp_path):
    engine = make(tmp_path / "hub.db", NoSolver())
    counts = random_night(engine, clock, random.Random(seed), 250, f"seed {seed}")
    assert counts.get("publish_plan", 0) >= 3 and counts.get("advance", 0) >= 3, counts
    before = engine.view()
    engine.close()                                          # and the file holds all of it
    after = make(tmp_path / "hub.db", NoSolver()).view()
    if before["check"]["safe"]:
        assert after["fingerprint"] == before["fingerprint"], f"seed {seed}"


def test_random_night_with_the_real_solver(make, clock):
    random_night(make(), clock, random.Random(SEED), 100, f"seed {SEED}")


def test_life_goes_on_after_the_last_half_hour(engine):
    publish(engine)
    send(engine, "advance", to=48)
    assert refusal(send, engine, "advance", to=48) == ErrorCode.INVALID
    assert refusal(send, engine, "add_request", **GRACE) == ErrorCode.INVALID
    for type_, change in (("change_battery", {"wh": 500}), ("read_battery", {"percent": 40}), ("set_forecast", {"cloudy_slots": 9})):
        send(engine, type_, **change)
    engine.submit(reading(1, 1, 300), "plug")
    publish(engine)
    assert engine.powered() == [] and engine.check_meters() == [] and engine.view()["mode"] in ("NORMAL", "FALLBACK")
    assert len(engine.compare()) == 3 and engine.quote()["wh"] >= 0 and engine.replay()["ok"]
    send(engine, "open_outage")
    publish(engine)
    assert engine.view()["hub"]["now"] == 0 and engine.view()["mode"] == "NORMAL"


# ---- crashes and rival processes
def test_reopening_in_the_middle_of_drills(make, tmp_path):
    path, engine = tmp_path / "hub.db", None
    for name in ("battery_failure", "poisoned_plan", "mislabelled_device", "script_in_name"):
        engine = make(path)
        assert chaos.run(engine, name)["recovered"]
        send(engine, "add_request", **GRACE)
        print_ = engine.view()["fingerprint"]
        engine.close()
        engine = make(path)
        assert engine.replay()["ok"] and (engine.view()["fingerprint"] == print_ or engine.view()["proposal"])
        engine.close()


@pytest.mark.parametrize("how", ["SIGKILL", "SIGSTOP"])
def test_solver_process_is_attacked_from_outside(make, how):
    """Killed, or frozen by the system: the plan still comes, and so does the next one."""
    if not hasattr(signal, how):
        pytest.skip(f"this system has no {how}")
    solver = Supervisor(deadline=1.5)
    try:
        engine = make(solver=solver)
        engine.propose("coordinator")
        victim, box = solver.plans.proc.pid, []
        worker = threading.Thread(target=lambda: box.append(engine.propose("coordinator", "hang")))
        worker.start()                                      # it is busy when the signal arrives
        time.sleep(0.2)
        os.kill(victim, getattr(signal, how))
        worker.join(10)
        assert box[0]["engine"] == "greedy" and solver.restarts == 1 and solver.plans.proc.pid != victim
        assert engine.propose("coordinator")["engine"] == "cp-sat"
    finally:
        solver.close()


RIVAL = """
import sqlite3, sys
from lastwatt.contracts import Refused
from lastwatt.engine import Engine
from lastwatt.eventlog import CorruptLog
class NoSolver:
    restarts, deadline = 0, 3.0
    def close(self): pass
engine = Engine(sys.argv[1], NoSolver())
print("ready", flush=True)
sys.stdin.readline()
for n in range(40):
    try:
        print(engine.submit({"idempotency_key": f"{sys.argv[2]}-{n:06d}", "expected_version": engine.state.version,
                             "body": {"type": "set_forecast", "cloudy_slots": n}}, sys.argv[2])["version"], flush=True)
    except (CorruptLog, sqlite3.IntegrityError):
        print("refused", flush=True)
        break
"""


def test_two_processes_on_one_file(make, tmp_path):
    path = tmp_path / "hub.db"
    make(path, NoSolver()).close()
    rivals = [subprocess.Popen([sys.executable, "-c", RIVAL, str(path), name], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               text=True, cwd=ROOT) for name in ("rival-a", "rival-b")]
    for r in rivals:
        assert r.stdout.readline() == "ready\n"
    for r in rivals:
        r.stdin.write("go\n")
        r.stdin.flush()
    said = [r.communicate(timeout=30)[0].split() for r in rivals]
    written = [int(line) for lines in said for line in lines if line != "refused"]
    assert sum("refused" in lines for lines in said) >= 1   # they cannot both be right
    engine = make(path, NoSolver())
    assert sorted(written) == list(range(2, engine.state.version + 1)) and engine.replay()["ok"]


def test_a_missing_or_swapped_entry_is_noticed(engine):
    for clouds in range(5):
        send(engine, "set_forecast", cloudy_slots=clouds)
    rows = engine.log.entries()
    for damaged in (rows[:2] + rows[3:], rows[:1] + [rows[2], rows[1]] + rows[3:], rows[1:], rows + rows[-1:]):
        with pytest.raises(CorruptLog):
            engine.log.replay(damaged)
    assert engine.log.replay(rows).version == 6


# ---- HTTP
@pytest.fixture
def served(supervisor, monkeypatch):
    """A real server on a real socket: (client, app, port)."""
    monkeypatch.delenv("LASTWATT_PIN", raising=False)
    app = create_app(":memory:", start_plugs=False, supervisor=supervisor)
    running = uvicorn.Server(uvicorn.Config(app, port=0, log_level="critical", timeout_graceful_shutdown=1))
    thread = threading.Thread(target=running.run)
    thread.start()
    while not running.started:
        time.sleep(0.01)
    port = running.servers[0].sockets[0].getsockname()[1]
    with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=10, trust_env=False) as client:
        assert client.post("/api/login", json=PIN).status_code == 200
        yield client, app, port
    running.should_exit = True
    thread.join(10)
    assert not thread.is_alive()


def raw(port, data):
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall(data)
        out = b""
        while chunk := s.recv(65536):
            out += chunk
            if b"\r\n\r\n" in out:
                break
    return out


def test_paths_that_try_to_leave_the_web_folder(served):
    client, _, port = served
    for path in ("/../lastwatt/api.py", "/..%2flastwatt%2fapi.py", "/%2e%2e/%2e%2e/etc/passwd", "/....//lastwatt/api.py", "//etc/passwd",
                 "/%5c..%5clastwatt", "/%00", "/x%00.js", "/" + "a" * 5000, "/t/../../lastwatt/api.py", "/lastwatt.db", "/api/tickets/%00",
                 "/api/tickets/..%2f..%2fview", "/api/tickets/%ff%fe", "/api/tickets/" + "x" * 5000):
        answer = raw(port, f"GET {path} HTTP/1.1\r\nHost: hub\r\nConnection: close\r\n\r\n".encode())
        assert answer.startswith(b"HTTP/1.1 404") and b"content-security-policy" in answer, path
        assert b"root:" not in answer and b"import" not in answer, path
    assert client.get("/api/view").status_code == 200


def test_header_tricks(served):
    client, app, port = served
    good = client.cookies["session"]
    for cookie in ("", "x", "' OR 1=1 --", good[:-1], good + "x", "é" * 20, "a" * 4000):
        answer = raw(port, f"GET /api/view HTTP/1.1\r\nHost: hub\r\nCookie: session={cookie}\r\nX-User: coordinator\r\n"
                           "X-Forwarded-User: coordinator\r\nConnection: close\r\n\r\n".encode())
        assert answer.startswith(b"HTTP/1.1 401"), cookie
    for origin in ("null", "http://evil.example", "http://127.0.0.1", f"http://127.0.0.1:{port}@evil.example", "javascript:alert(1)"):
        answer = client.post("/api/plans", headers={"Origin": origin})
        assert answer.status_code == 401 and answer.json()["code"] == ErrorCode.UNAUTHENTICATED, origin
    assert app.state.engine.state.version == 1
    for last in ("-1", "x", "²", "1e9", "999999999999"):
        with client.stream("GET", "/api/stream", headers={"Last-Event-ID": last.encode()}) as answer:
            assert answer.status_code == 200 and next(answer.iter_lines()) == "retry: 1000", last
    assert b"200" not in raw(port, b"POST /api/commands HTTP/1.1\r\nHost: hub\r\nContent-Length: -5\r\n\r\n{}").split(b"\r\n")[0]


def test_every_hostile_body_gets_a_plain_answer(supervisor):
    app = create_app(":memory:", start_plugs=False, supervisor=supervisor)
    with TestClient(app) as client:
        client.post("/api/login", json=PIN)
        for text in HOSTILE:
            answer = client.post("/api/commands", content=text.encode("utf-8", "surrogatepass"))
            assert set(answer.json()) == {"code", "message"} and answer.status_code == HTTP[answer.json()["code"]] in (422, 429), text[:80]
            assert "Traceback" not in answer.text and "pydantic" not in answer.text
            time.sleep(0.01)
        for pin in ({"name": "coordinator"}, {"name": "coordinator", "pin": ["2468"]}, {"name": {"$ne": ""}, "pin": "2468"}, [], "2468"):
            assert client.post("/api/login", json=pin).status_code == 422
        assert app.state.engine.state.version == 1


def test_streams_that_connect_and_vanish(served):
    client, app, port = served
    head = f"GET /api/stream HTTP/1.1\r\nHost: hub\r\nCookie: session={client.cookies['session']}\r\n\r\n".encode()
    rng = random.Random(SEED)
    for n in range(40):
        s = socket.create_connection(("127.0.0.1", port), timeout=5)
        s.sendall(head if n % 4 else head[:rng.randint(1, len(head) - 1)])
        if rng.random() < 0.5:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\1\0\0\0\0\0\0\0")     # leave with a reset
        if n % 3:
            time.sleep(0.005)
        s.close()
    broadcast = next(callback.__self__ for callback in app.state.engine.listeners)
    deadline = time.monotonic() + 10
    while broadcast.readers and time.monotonic() < deadline:
        app.state.engine.emit("meters", [])
        time.sleep(0.05)
    assert not broadcast.readers, "vanished screens are still being fed"
    began = time.monotonic()
    assert client.get("/api/view").status_code == 200 and time.monotonic() - began < 2


def test_two_people_press_publish_over_http(served):
    client, app, _ = served
    plan = client.post("/api/plans").json()
    keys, gate, codes = itertools.count(), threading.Barrier(6), []

    def press():
        one = command(plan["version"], "publish_plan", f"press-{next(keys)}-xxxx", plan_id=plan["id"])
        gate.wait()
        codes.append(client.post("/api/commands", json=one).status_code)
    threads = [threading.Thread(target=press) for _ in range(6)]
    [t.start() for t in threads]
    [t.join(10) for t in threads]
    assert sorted(codes) == [200] + [409] * 5 and app.state.engine.state.version == plan["version"] + 1


def test_live_drills_over_http_leave_the_hub_usable(served):
    client, app, _ = served
    for name in ("cloud_burst", "corrupt_reading", "poisoned_plan"):
        verdict = client.post(f"/api/chaos/{name}?target=live").json()
        assert verdict["recovered"] and verdict["case"] == name
    view = client.get("/api/view").json()
    assert view["check"]["safe"] and view["hub"]["gamma"] == chaos.CLOUDY and client.get("/api/replay").json()["ok"]
    assert isinstance(app.state.engine, Engine)
