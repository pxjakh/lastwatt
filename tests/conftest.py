"""Shared fixtures. One solver process serves the whole run, because starting it is the slow part."""
import itertools

import pytest

from lastwatt.contracts import Refused
from lastwatt.engine import Engine
from lastwatt.supervisor import Supervisor

_keys = itertools.count(1)


class Clock:
    """Meter time that moves only when told to."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def command(version, type_, key=None, **body):
    return {"idempotency_key": key or f"test-key-{next(_keys)}", "expected_version": version,
            "body": {"type": type_, **body}}


def send(engine, type_, key=None, **body):
    """Submit against the live version."""
    return engine.submit(command(engine.state.version, type_, key, **body), "coordinator")


def reading(outlet, seq, watts):
    return {"idempotency_key": f"test-key-{next(_keys)}",
            "body": {"type": "meter_reading", "outlet": outlet, "seq": seq, "watts": watts}}


def refusal(call, *args, **kwargs):
    """The error code a call is refused with."""
    with pytest.raises(Refused) as caught:
        call(*args, **kwargs)
    assert caught.value.message and caught.value.message[0].isupper()
    return caught.value.code


def publish(engine, fault=None):
    """Plan and publish, telling whoever has to be told."""
    plan = engine.propose("coordinator", fault)
    send(engine, "publish_plan", plan_id=plan["id"], told=[w["id"] for w in plan["withdrawn"]])
    return plan


@pytest.fixture(scope="session")
def supervisor():
    solver = Supervisor()
    yield solver
    solver.close()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def make(supervisor, clock):
    """Build engines that are closed when the test ends. Each starts with the demo night opened."""
    built = []

    def build(path=":memory:", solver=None):
        built.append(Engine(str(path), solver or supervisor, clock))
        return built[-1]
    yield build
    for engine in built:
        engine.close()


@pytest.fixture
def engine(make):
    return make()
