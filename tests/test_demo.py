"""The public demo: strangers on one server must not see, disturb or crowd out each other."""
import re
import threading

import pytest
from conftest import command
from fastapi.testclient import TestClient

from lastwatt import demo
from lastwatt.api import create_app
from lastwatt.contracts import Refused


@pytest.fixture
def app(supervisor):
    app = create_app(supervisor=supervisor, start_plugs=False, demo=True)
    yield app
    app.state.demos.close()


def visitor(app):
    client = TestClient(app)
    assert client.post("/api/demo").status_code == 201
    return client


def send(client, type_, **body):
    return client.post("/api/commands", json=command(client.get("/api/view").json()["version"], type_, **body))


def test_the_environment_chooses_the_demo(monkeypatch, supervisor):
    monkeypatch.setenv("LASTWATT_DEMO", "1")
    assert TestClient(create_app(supervisor=supervisor)).get("/api/demo").json() == {"demo": True}


def test_an_ordinary_hub_has_no_open_door(supervisor, monkeypatch):
    monkeypatch.delenv("LASTWATT_DEMO", raising=False)
    client = TestClient(create_app(":memory:", start_plugs=False, supervisor=supervisor))
    assert client.get("/api/demo").json() == {"demo": False}
    assert client.post("/api/demo").status_code == 404 and client.get("/api/view").status_code == 401


def test_visitors_have_separate_hubs(app):
    ann, bob = visitor(app), visitor(app)
    before = bob.get("/api/view").json()
    assert send(ann, "set_forecast", cloudy_slots=9).status_code == 200
    assert ann.post("/api/chaos/battery_failure?target=live").json()["recovered"]
    after = bob.get("/api/view").json()
    assert (after["version"], after["fingerprint"]) == (before["version"], before["fingerprint"])
    assert not {p["ticket"] for p in ann.get("/api/view").json()["people"]} & {p["ticket"] for p in after["people"]}


def test_nothing_is_open_without_a_hub(app):
    guest = TestClient(app)
    assert guest.get("/api/view").status_code == 401 and guest.post("/api/chaos/all").status_code == 401
    assert guest.post("/api/login", json={"name": "coordinator", "pin": "2468"}).status_code == 404
    assert guest.post("/api/demo", headers={"Origin": "http://evil.example"}).status_code == 401
    assert app.state.demos.hubs == {}


def test_starting_twice_keeps_the_hub_and_leaving_removes_it(app):
    ann = visitor(app)
    send(ann, "set_forecast", cloudy_slots=9)
    ann.post("/api/demo")
    assert ann.get("/api/view").json()["hub"]["gamma"] == 9 and len(app.state.demos.hubs) == 1
    ann.post("/api/logout")
    assert app.state.demos.hubs == {} and ann.get("/api/view").status_code == 401


def test_tickets_open_without_a_cookie(app):
    visitor(app)
    person = visitor(app).get("/api/view").json()["people"][0]
    phone = TestClient(app)
    assert phone.get(f"/api/tickets/{person['ticket']}").json()["label"] == person["label"]
    assert phone.get("/api/tickets/%C3%A9").status_code == 404


def test_the_cookie_is_secure_behind_a_proxy(app):
    client = TestClient(app)
    assert "secure" not in client.post("/api/demo").headers["set-cookie"].lower()
    client.cookies.clear()
    answer = client.post("/api/demo", headers={"X-Forwarded-Proto": "https"})
    assert re.search(r"httponly.*samesite=strict.*secure", answer.headers["set-cookie"], re.I)


def test_a_full_server_drops_only_hubs_left_alone(app, monkeypatch):
    demos, now = app.state.demos, [0.0]
    demos.monotonic = lambda: now[0]
    monkeypatch.setattr(demo, "MOST_HUBS", 2)
    first, second = demos.open(), demos.open()
    with pytest.raises(Refused):
        demos.open()
    demos.find(first).stream.readers["screen"] = None         # someone is still looking at the first one
    now[0] = demo.AWAY + 1
    third = demos.open()
    assert demos.find(second) is None and demos.find(first) and demos.find(third)
    demos.find(first).stream.readers.clear()


def test_a_long_night_stops_growing(app, monkeypatch):
    monkeypatch.setattr("lastwatt.api.MOST_ENTRIES", 2)
    ann = visitor(app)
    assert send(ann, "set_forecast", cloudy_slots=9).status_code == 200
    assert send(ann, "set_forecast", cloudy_slots=8).status_code == 429
    assert ann.post("/api/plans").status_code == 429


def test_plugs_rest_while_nobody_looks(app):
    hub = app.state.demos.find(app.state.demos.open())
    plugs, ticked = hub.engine.plugs, threading.Event()
    plugs.every, plugs.tick = 0.01, ticked.set
    plugs.start()
    assert not ticked.wait(0.2)
    hub.stream.readers["screen"] = None
    assert ticked.wait(5)
    hub.stream.readers.clear()
