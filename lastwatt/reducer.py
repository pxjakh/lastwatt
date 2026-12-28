"""State and the only code that changes it.

apply(state, event) is pure: no clock, no randomness, no I/O. Replaying the log through it
rebuilds the exact same state, which `fingerprint` proves.
"""
import hashlib
import json

from pydantic import BaseModel

from .checker import battery_wh
from .contracts import SLOTS, AddRequest, Load, Plan, Problem


class Person(BaseModel):
    id: str
    ticket: str
    request: AddRequest
    watts: int                    # watts the planner uses: declared, or corrected by the meter
    outlet: int                   # number of this person's smart plug
    history: list[int] = []
    stale_from: int | None = None # watts before the safety margin for a silent meter, while it is silent


class Published(BaseModel):
    id: int
    plan: Plan


class Proposal(BaseModel):
    id: int
    plan: Plan
    withdrawn: list[str]          # had a promise, would lose it
    note: str | None = None       # why the backup planner was used


class State(BaseModel):
    version: int = 0
    hub: str = ""
    now: int = 0
    cap: int = 0
    reserve: int = 0
    inverter: int = 0
    outlets: int = 0
    soc: int = 0
    gamma: int = 0
    hi: list[int] = []
    lo: list[int] = []
    sun_seen: list[int] = []      # Wh that really arrived, per past slot
    soc_path: list[int] = []      # battery at the start of each past slot
    battery_log: list[tuple[int, int, int]] = []   # slot, change in cap, change in level
    people: dict[str, Person] = {}
    published: Published | None = None
    proposal: Proposal | None = None
    next_person: int = 1
    next_plan: int = 1


def apply(state: State, event: dict) -> State:
    """Return a new state. Unknown event types raise KeyError."""
    s = state.model_copy(deep=True)
    HANDLERS[event["type"]](s, event)
    return s


def _opened(s, e):
    fresh = State(**e["hub"], version=s.version)
    for name in State.model_fields:
        setattr(s, name, getattr(fresh, name))


def _added(s, e):
    s.people[e["id"]] = Person(id=e["id"], ticket=e["ticket"], request=e["request"], outlet=e["outlet"],
                               watts=e["request"]["watts"], history=[0] * s.now)
    s.next_person += 1
    s.proposal = None


def _removed(s, e):
    del s.people[e["id"]]
    s.proposal = None


def _watts(s, e):
    person = s.people[e["id"]]
    person.watts, person.stale_from = e["watts"], e.get("stale_from")
    s.proposal = None


def _forecast(s, e):
    s.gamma = e["gamma"]
    s.proposal = None


def _battery(s, e):
    s.battery_log.append((s.now, e["cap"] - s.cap, e["soc"] - s.soc))
    s.cap, s.soc, s.proposal = e["cap"], e["soc"], None


def _proposed(s, e):
    s.proposal = Proposal(id=s.next_plan, plan=e["plan"], withdrawn=e["withdrawn"],
                          note=e.get("note"))
    s.next_plan += 1


def _published(s, e):
    s.published = Published(id=s.proposal.id, plan=s.proposal.plan)
    s.proposal = None


def _advanced(s, e):
    """Run the published plan with the sun that really arrived."""
    rows = published_rows(s)
    for sun in e["sun"]:
        t = s.now
        used = sum(battery_wh(p.watts) for p in s.people.values() if rows[p.id][t])
        s.soc_path.append(s.soc)
        s.sun_seen.append(sun)
        s.soc = max(0, min(s.cap, s.soc + sun - used))
        if sun < s.hi[t] and s.gamma:
            s.gamma -= 1
        for p in s.people.values():
            p.history.append(rows[p.id][t])
        s.now += 1
    s.proposal = None


HANDLERS = {
    "outage_opened": _opened, "request_added": _added, "request_removed": _removed,
    "watts_corrected": _watts, "forecast_set": _forecast, "battery_set": _battery,
    "plan_proposed": _proposed, "plan_published": _published, "time_advanced": _advanced,
}


def fingerprint(state: State) -> str:
    text = json.dumps(state.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


# ---- normalisation: state -> planning problem -----------------------------------------
def published_rows(s: State) -> dict[str, tuple[int, ...]]:
    """Published timetable for everyone here now. People added since have no power yet."""
    plan = s.published.plan.x if s.published else {}
    return {i: tuple(p.history) + tuple(plan.get(i, (0,) * SLOTS)[s.now:]) for i, p in s.people.items()}


def published_plan(s: State) -> Plan | None:
    if not s.published:
        return None
    keep = tuple(i for i in s.published.plan.admitted if i in s.people)
    return s.published.plan.model_copy(update={"x": published_rows(s), "admitted": keep})


def normalise(s: State) -> Problem:
    return Problem(
        now=s.now, cap=s.cap, reserve=s.reserve, inverter=s.inverter, outlets=s.outlets, soc=s.soc,
        hi=tuple(s.hi), lo=tuple(s.lo), gamma=min(s.gamma, SLOTS - s.now),
        loads=tuple(Load(id=p.id, tier=p.request.tier, watts=p.watts, arrive=p.request.arrive,
                         depart=p.request.depart, need=p.request.need, history=tuple(p.history))
                    for p in s.people.values()))
