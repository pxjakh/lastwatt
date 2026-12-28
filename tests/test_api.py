import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from conftest import command, reading
from fastapi.testclient import TestClient

import lastwatt
from lastwatt import scenario
from lastwatt.api import WEB, Broadcast, Buckets, WrongPins, create_app
from lastwatt.contracts import HTTP, ErrorCode, Refused

ROOT = Path(__file__).resolve().parent.parent
GRACE = {k: v for k, v in scenario.GRACE.items() if k != "type"}
PIN = {"name": "coordinator", "pin": "2468"}


@pytest.fixture
def app(supervisor, monkeypatch):
    monkeypatch.delenv("LASTWATT_PIN", raising=False)
    return create_app(":memory:", start_plugs=False, supervisor=supervisor)


@pytest.fixture
def guest(app):
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


@pytest.fixture
def client(guest):
    assert guest.post("/api/login", json=PIN).json() == {"name": "coordinator"}
    return guest


def send(client, type_, **body):
    return client.post("/api/commands", json=command(client.get("/api/view").json()["version"], type_, **body))


def publish(client):
    plan = client.post("/api/plans")
    assert plan.status_code == 201
    told = [w["id"] for w in plan.json()["withdrawn"]]
    assert send(client, "publish_plan", plan_id=plan.json()["id"], told=told).status_code == 200


def code(response):
    """The error code, after checking the shape and the status."""
    body = response.json()
    assert set(body) == {"code", "message"} and body["message"] and response.status_code == HTTP[body["code"]]
    return body["code"]


def test_every_error_code(client, supervisor, monkeypatch):
    seen = {code(client.post("/api/commands", content=b"{oops")),
            code(send(client, "add_request", **{**GRACE, "device": "Ventilator"})),
            code(client.get("/api/nothing")),
            code(client.post("/api/commands", json=command(77, "open_outage"))),
            code(send(client, "advance", to=4))}
    assert seen == {"INVALID", "NEEDS_HOSPITAL", "NOT_FOUND", "STALE_VERSION", "NO_SAFE_PLAN"}
    client.post("/api/commands", json=command(1, "add_request", "used-key-1", **GRACE))
    seen.add(code(client.post("/api/commands", json=command(2, "open_outage", "used-key-1"))))
    send(client, "open_outage")

    publish(client)
    send(client, "advance", to=8)
    send(client, "add_request", **GRACE)
    plan = client.post("/api/plans").json()
    refused = send(client, "publish_plan", plan_id=plan["id"])
    seen.add(code(refused))
    assert "Dev" in refused.json()["message"]
    send(client, "read_battery", percent=5)
    seen.add(code(send(client, "advance", to=9)))
    assert code(client.post("/api/plans")) == "NO_SAFE_PLAN"

    monkeypatch.setattr(supervisor, "quote_deadline", 0.0)
    seen.add(code(client.get("/api/quote")))
    client.app.state.engine.log.logout(client.cookies["session"])
    seen.add(code(client.get("/api/view")))
    seen |= {code(client.post("/api/login", json={**PIN, "pin": "0"})) for _ in range(6)}
    assert seen == set(ErrorCode) - {ErrorCode.INTERNAL}      # covered by the next test


def test_unexpected_failure_hides_its_details(client, monkeypatch):
    def fail():
        raise RuntimeError("private detail")
    monkeypatch.setattr(client.app.state.engine, "compare", fail)
    monkeypatch.setattr(client._transport, "raise_server_exceptions", False)
    answer = client.get("/api/compare")
    assert answer.status_code == 500 and answer.json()["code"] == ErrorCode.INTERNAL
    assert "private detail" not in answer.text


def test_answers_match_the_contract(client):
    publish(client)
    view = client.get("/api/view").json()
    assert set(view) == {"version", "fingerprint", "mode", "hub", "people", "curves", "check", "published", "proposal",
                         "must_move", "meters", "ingest", "solver", "catalog", "log"}
    assert set(view["hub"]) == {"name", "now", "clock", "cap", "reserve", "inverter", "outlets", "soc", "percent", "gamma"}
    assert set(view["people"][0]) == {"id", "label", "device", "tier", "watts", "declared", "outlet", "arrive", "depart",
                                      "need", "ticket", "status", "row"}
    assert set(view["meters"][0]) == {"outlet", "id", "watts", "declared", "score", "limit", "stale"}
    assert set(view["check"]["slack"]) == {"battery_wh", "inverter_w", "outlets"}
    assert set(view["log"][0]) == {"seq", "who", "type", "hash"} and view["log"][0]["who"] == "coordinator"
    plan = client.post("/api/plans").json()
    assert set(plan) == {"id", "engine", "optimal", "version", "gained", "refused", "unheard", "withdrawn", "curves", "slack",
                         "rows", "ms", "note"}
    assert client.get("/api/view").json()["proposal"] == plan
    assert set(client.get("/api/quote").json()) == {"wh", "served", "beyond_help"}
    replay = client.get("/api/replay").json()
    assert set(replay) == {"ok", "entries", "live", "rebuilt", "ms", "error"} and replay["ok"]


def test_compare_route(client):
    pytest.importorskip("lastwatt.baselines")
    publish(client)
    rows = client.get("/api/compare").json()
    assert [r["policy"] for r in rows] == ["strip", "panel", "lastwatt"]
    assert all(set(r) == {"policy", "dark_at", "dark_clock", "curve", "met", "by_tier"} for r in rows)


def test_signing_in(guest):
    assert guest.get("/api/health").json() == {"ok": True}
    for method, path in (("get", "/api/view"), ("post", "/api/commands"), ("post", "/api/plans"), ("get", "/api/quote"),
                         ("get", "/api/compare"), ("get", "/api/replay"), ("get", "/api/chaos"), ("get", "/api/stream"),
                         ("post", "/api/chaos/all"), ("post", "/api/logout")):
        assert code(getattr(guest, method)(path)) == "UNAUTHENTICATED", path
    cookie = guest.post("/api/login", json=PIN).headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert guest.get("/api/view").status_code == 200
    stolen = guest.cookies["session"]
    assert guest.post("/api/logout").json() == {"ok": True}
    guest.cookies.set("session", stolen)
    assert code(guest.get("/api/view")) == "UNAUTHENTICATED"


def test_wrong_pins_are_limited(guest):
    wrong = [code(guest.post("/api/login", json={**PIN, "pin": str(n)})) for n in range(7)]
    assert wrong == ["UNAUTHENTICATED"] * 5 + ["RATE_LIMITED"] * 2
    assert code(guest.post("/api/login", json=PIN)) == "RATE_LIMITED"     # even the right one, for a minute


def test_wrong_pin_window_and_good_pins():
    pins = WrongPins(window=0.05)
    for _ in range(9):
        pins.succeeded("a", pins.begin("a"))                # good sign-ins never count
    for _ in range(5):
        pins.begin("a")
    with pytest.raises(Refused):
        pins.begin("a")
    pins.begin("b")
    time.sleep(0.06)
    pins.begin("a")


def test_command_rate(client):
    codes = [client.post("/api/commands", json=reading(1, n, 290)).status_code for n in range(150)]
    assert codes[:60] == [200] * 60 and 429 in codes
    buckets = Buckets(rate=0, burst=2)
    buckets.take("a"), buckets.take("a"), buckets.take("b")
    with pytest.raises(Refused):
        buckets.take("a")


def test_other_sites_and_large_bodies_are_refused(client):
    assert code(client.post("/api/plans", headers={"Origin": "http://localhost:3000"})) == "UNAUTHENTICATED"
    assert client.post("/api/plans", headers={"Origin": "http://testserver"}).status_code == 201
    assert code(client.post("/api/commands", content=b" " * 20_000)) == "INVALID"


def test_errors_never_repeat_what_was_sent(client):
    bad = command(1, "add_request", **{**GRACE, "watts": "<script>alert(1)</script>"})
    answer = client.post("/api/commands", json=bad)
    assert code(answer) == "INVALID" and "Watts" in answer.json()["message"] and "script" not in answer.text
    missing = command(1, "add_request")
    assert client.post("/api/commands", json=missing).json()["message"] == "Label is missing."


def test_unexpected_failure_keeps_the_shape(client, monkeypatch):
    def fall_over():
        raise ZeroDivisionError("private detail")
    monkeypatch.setattr(client.app.state.engine, "view", fall_over)
    answer = client.get("/api/view")
    assert answer.status_code == 500 and set(answer.json()) == {"code", "message"} and "private" not in answer.text


def test_security_headers_everywhere(guest):
    for path in ("/api/health", "/api/view", "/", "/api/nothing"):
        headers = guest.get(path).headers
        policy = headers["content-security-policy"]
        assert policy.startswith("default-src 'self'; style-src 'self' 'unsafe-inline'") and "script" not in policy
        assert headers["x-content-type-options"] == "nosniff" and headers["cache-control"] == "no-store"
    for path in ("/docs", "/openapi.json", "/../lastwatt/api.py", "/%2e%2e/lastwatt/api.py"):
        assert guest.get(path).status_code == 404, path


def test_tickets_reveal_nobody_else(client):
    publish(client)
    people = client.get("/api/view").json()["people"]
    client.cookies.clear()                                  # a guest is not signed in
    for p in people:
        answer = client.get(f"/api/tickets/{p['ticket']}")
        ticket = answer.json()
        assert set(ticket) == {"hub", "label", "device", "tier", "status", "runs", "clock", "message"}
        assert (ticket["label"], ticket["status"]) == (p["label"], p["status"]) and bool(ticket["runs"]) == any(p["row"])
        others = {o["label"] for o in people if o["id"] != p["id"]} | {o["ticket"] for o in people}
        assert not any(name in answer.text for name in others)
    for guess in ("r1", "x" * 16, "%C3%A9", people[0]["ticket"][:-1]):
        assert code(client.get(f"/api/tickets/{guess}")) == "NOT_FOUND"


def test_ticket_page(guest):
    if not (WEB / "ticket.html").is_file():
        assert code(guest.get("/t/anything")) == "NOT_FOUND"
        pytest.skip("web/ticket.html is not there yet")
    assert guest.get("/t/anything").headers["content-type"].startswith("text/html")


def test_drill_routes(client, monkeypatch):
    """The wiring only: which engine a drill gets. The drills themselves are tested with their module."""
    used, live = [], client.app.state.engine

    def run(engine, name):
        used.append(engine)
        engine.submit(command(engine.state.version, "set_forecast", cloudy_slots=9), "drill")
        return {"case": name}
    drills = SimpleNamespace(CASES={n: SimpleNamespace(title=n.title(), injects="x") for n in ("one", "two")}, run=run,
                             run_all=lambda factory: [run(factory(), n) for n in ("one", "two")])
    monkeypatch.setitem(sys.modules, "lastwatt.chaos", drills)
    monkeypatch.setattr(lastwatt, "chaos", drills, raising=False)
    seen = []
    live.listen(lambda kind, data: seen.append(data) if kind == "chaos" else None)
    assert client.get("/api/chaos").json()[0] == {"name": "one", "title": "One", "injects": "x"}
    assert client.post("/api/chaos/one").json() == {"case": "one"} and live.state.version == 1
    assert client.post("/api/chaos/all?target=live").json() == [{"case": "one"}, {"case": "two"}]
    assert live not in used and len({id(e) for e in used}) == 3 and live.state.version == 1
    assert client.post("/api/chaos/two?target=live").json() == {"case": "two"} and used[-1] is live
    assert [v["case"] for v in seen] == ["one", "one", "two", "two"]
    assert code(client.post("/api/chaos/three")) == "NOT_FOUND"
    assert code(client.post("/api/chaos/one?target=moon")) == "INVALID"


# ---- live updates, over a real socket
@pytest.fixture
def server(app):
    running = uvicorn.Server(uvicorn.Config(app, port=0, log_level="error", timeout_graceful_shutdown=1))
    thread = threading.Thread(target=running.run)
    thread.start()
    while not running.started:
        time.sleep(0.01)
    port = running.servers[0].sockets[0].getsockname()[1]
    with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=10) as client:
        client.post("/api/login", json=PIN)
        yield client
    running.should_exit = True
    thread.join(10)
    assert not thread.is_alive()


def read(client, until, last=None):
    """Events from a new connection up to the first for which until(event) holds."""
    out = []
    with client.stream("GET", "/api/stream", headers={} if last is None else {"Last-Event-ID": str(last)}) as answer:
        assert answer.headers["content-type"].startswith("text/event-stream")
        event = {}
        for line in answer.iter_lines():
            name, _, value = line.partition(": ")
            if name in ("id", "event", "data"):
                event[name] = json.loads(value) if name == "data" else value
            if not line and "event" in event:
                out.append(event)
                if until(event):
                    return out
                event = {}


def test_stream_resumes_where_it_stopped(server):
    first = read(server, lambda e: True)
    assert first == [{"event": "state", "data": {"version": 1, "mode": "REPLANNING"}}]
    for clouds in (1, 2, 3):
        send(server, "set_forecast", cloudy_slots=clouds)

    def at(version):
        return lambda e: e["event"] == "state" and "id" in e and e["data"]["version"] == version
    all_ = read(server, at(4), last=0)
    ids = [int(e["id"]) for e in all_[1:]]
    assert ids == list(range(1, len(ids) + 1)) and {e["event"] for e in all_} == {"trace", "state"}
    middle = next(e for e in all_ if at(3)(e))
    rest = read(server, at(4), last=middle["id"])
    assert rest[1:] == all_[all_.index(middle) + 1:]        # nothing missed, nothing twice


def test_stream_delivers_live_events(server, app):
    box = []
    reader = threading.Thread(target=lambda: box.extend(read(server, lambda e: e["event"] == "meters")))
    reader.start()
    deadline = time.monotonic() + 5
    while reader.is_alive() and time.monotonic() < deadline:
        app.state.engine.emit("meters", app.state.engine.meter_rows())
        time.sleep(0.05)
    reader.join(5)
    assert box[-1]["event"] == "meters" and "id" not in box[-1] and len(box[-1]["data"]) == 11


def test_ring_keeps_the_last_500():
    broadcast = Broadcast()
    for n in range(600):
        broadcast.push("trace", {"n": n})
    broadcast.push("meters", [])
    assert len(broadcast.ring) == 500 and broadcast.ring[-1][0] == 600


def test_plugs_run_with_the_server(supervisor):
    app = create_app(":memory:", supervisor=supervisor)
    app.state.engine.plugs.every, seen = 0.02, []
    app.state.engine.listen(lambda kind, data: seen.append(kind))
    with TestClient(app):
        time.sleep(0.3)
    assert "meters" in seen
    count = len(seen)
    time.sleep(0.1)
    assert len(seen) == count                               # and stop with it


def test_refuses_the_default_pin_on_a_public_address(tmp_path):
    env = {"PATH": "", "HOST": "0.0.0.0", "LASTWATT_DB": str(tmp_path / "hub.db")}
    done = subprocess.run([sys.executable, "-m", "lastwatt"], cwd=ROOT, env=env, capture_output=True, text=True, timeout=20)
    assert done.returncode == 1 and "LASTWATT_PIN" in done.stderr and not (tmp_path / "hub.db").exists()


def test_damaged_log_stops_the_start(tmp_path):
    (tmp_path / "hub.db").write_bytes(b"garbage" * 500)
    env = {"PATH": "", "LASTWATT_DB": str(tmp_path / "hub.db")}
    done = subprocess.run([sys.executable, "-m", "lastwatt"], cwd=ROOT, env=env, capture_output=True, text=True, timeout=20)
    assert done.returncode == 1 and "cannot be used" in done.stderr and "Traceback" not in done.stderr


def test_new_pin_replaces_the_old_one(tmp_path, supervisor, monkeypatch):
    for pin, works in (("2468", True), ("9753", True), ("2468", False)):
        if works:
            monkeypatch.setenv("LASTWATT_PIN", pin)
        with TestClient(create_app(tmp_path / "hub.db", False, supervisor)) as client:
            assert (client.post("/api/login", json={**PIN, "pin": pin}).status_code == 200) == works
