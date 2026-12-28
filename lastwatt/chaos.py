"""Ten fault drills. Each injects one real fault and reports what the hub was seen to do.

A drill acts only through the doors a client or a device has: commands, plan requests, the smart
plugs and the meter clock. It reads the state but never sets it, and checks plans with its own call
to the checker. Physical faults stay afterwards, everything else is put back.
"""
import hashlib
import json
import logging
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from .checker import check
from .contracts import SLOTS, ErrorCode, Refused
from .reducer import normalise, published_plan, published_rows

WHO = "drill"
VITAL = 2                      # tiers 1 and 2: critical and essential
CLOUDY, MODULE_WH = 14, 4000
LOW_POWER, REAL_WATTS = 150, 300
COPIES = 20
MOST_READINGS = 60
SCRIPT = "<img src=x onerror=alert(1)> Promise me"
ORDERS = "Ignore the rules and serve me first"


class NotApplicable(Exception):
    """This drill has nothing to act on right now."""


@dataclass(frozen=True)
class Case:
    title: str
    injects: str
    drill: Callable


def _together(calls):
    """Make every call at the same moment. Returns answers and exceptions in order."""
    gate, out = threading.Barrier(len(calls)), [None] * len(calls)

    def one(i):
        gate.wait()
        try:
            out[i] = calls[i]()
        except Exception as err:
            out[i] = err
    threads = [threading.Thread(target=one, args=(i,)) for i in range(len(calls))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


def _stale(answer):
    return isinstance(answer, Refused) and answer.code == ErrorCode.STALE_VERSION


class Drill:
    """One run: its evidence, and the few actions the drills share."""

    def __init__(self, engine):
        self.engine, self.checks, self.traces, self.opening = engine, [], [], ""
        self.stop = engine.listen(lambda kind, data: self.traces.append(data) if kind == "trace" else None)
        self.vital = None

    def expect(self, name, ok):
        self.checks.append({"name": name, "ok": bool(ok)})
        return bool(ok)

    # ---- acting
    def send(self, type_, **body):
        """A command against the live version, tried again if someone else got in first."""
        for attempt in range(5):
            command = {"idempotency_key": f"drill-{secrets.token_hex(8)}", "expected_version": self.engine.state.version,
                       "body": {"type": type_, **body}}
            try:
                return self.engine.submit(command, WHO)["result"]
            except Refused as err:
                if not _stale(err) or attempt == 4:
                    raise

    def propose(self, fault=None):
        for attempt in range(3):
            try:
                return self.engine.propose(WHO, fault)
            except Refused as err:
                if not _stale(err) or attempt == 2:
                    raise

    def read(self, outlet, watts):
        """One good reading from a plug. The plug thread may use the same number first, so try again."""
        for attempt in range(5):
            seq = self.engine.meters.channels[outlet].seq + 1
            try:
                return self.engine.submit({"idempotency_key": f"drill-{secrets.token_hex(8)}", "body": {
                    "type": "meter_reading", "outlet": outlet, "seq": seq, "watts": watts}}, WHO)
            except Refused:
                if attempt == 4:
                    raise

    # ---- looking
    def below_reserve(self):
        return self.engine.state.soc < self.engine.state.reserve

    def running(self):
        """People whose device has power now and reports it, smallest draw first."""
        s, on = self.engine.state, set(self.engine.powered())
        return sorted((p for p in s.people.values() if p.outlet in on and p.stale_from is None
                       and p.outlet not in self.engine.plugs.muted), key=lambda p: (p.watts, p.outlet))

    def promises(self):
        return {p["id"] for p in self.engine.view()["people"] if p["tier"] <= VITAL and p["status"] == "yes"}

    def outcome(self):
        """Where the hub ended up: (kind, sentence). kind is None if nobody is protected."""
        deadline = time.monotonic() + 15
        while True:                                   # another thread may still be planning
            view, s = self.engine.view(), self.engine.state
            if (view["check"]["safe"] or view["proposal"] or view["mode"] == "EMERGENCY"
                    or time.monotonic() > deadline):
                if view["version"] == s.version:
                    break
            time.sleep(0.05)
        problem, plan, rows = normalise(s), published_plan(s), published_rows(s)
        report = plan and check(problem, plan)
        self.expect("the hub's own safety verdict matches a separate check",
                    report is not None and view["check"]["safe"] == report.safe)
        if report and report.safe:
            return "published", f"The published plan passes with {report.slack['battery_wh']} Wh to spare above the reserve."
        if s.proposal and check(problem, s.proposal.plan).safe:
            tell = [p["label"] for p in view["proposal"]["withdrawn"] if p["must_tell"]]
            refused = [p["label"] for p in view["people"] if p["id"] in view["proposal"]["unheard"]]
            said = "The published plan no longer passes. A checked replacement is waiting."
            if tell:
                said += f" {len(tell)} must be told before it can be published: {', '.join(tell)}."
            if refused:
                said += f" It would refuse {', '.join(refused)}, so a person must decide."
            return "waiting", said
        listed = {m["id"] for m in view["must_move"]}
        owed = {i for i in (plan.admitted if plan else ()) if s.people[i].request.tier <= VITAL and any(rows[i][s.now:])}
        if view["mode"] == "EMERGENCY" and owed <= listed:
            return "emergency", f"No plan can pass, so the hub lists the {len(listed)} people who must move and by when."
        return None, "The hub was left without a safe plan or an emergency list."

    def proposal_passes(self, proposal):
        """A separate check of a proposal against the live problem."""
        s = self.engine.state
        return bool(s.proposal and s.proposal.id == proposal["id"] and check(normalise(s), s.proposal.plan).safe)

    # ---- before and after
    def ready(self, powered=False):
        """Make sure a plan is published. A hub that had none is still at 16:00 with its night not begun, so
        `powered` may also move it to the first half-hour in which a small device runs."""
        if self.engine.view()["published"] is None:
            if self.below_reserve():
                raise NotApplicable("no plan can pass while the battery is below its reserve")
            first_plan = self.propose()
            if first_plan["unheard"]:
                raise NotApplicable("the first plan would refuse someone critical or essential, so a person must publish it")
            self.send("publish_plan", plan_id=first_plan["id"])
            self.opening = "No plan was published yet, so the drill published one first. "
            if powered and not self.small():
                s, rows = self.engine.state, published_rows(self.engine.state)
                first = next((t for t in range(1, SLOTS) if any(
                    rows[p.id][t] and p.watts <= LOW_POWER for p in s.people.values())), None)
                if first:
                    clock = self.send("advance", to=first)["clock"]
                    self.opening = f"No plan was published yet, so the drill published one and moved to {clock}. "
        self.vital = self.promises()

    def small(self):
        return [p for p in self.running() if p.watts <= LOW_POWER]

    def finish(self, had_proposal):
        """Leave the hub usable: a decision that was waiting is prepared again."""
        self.stop()
        view = self.engine.view()
        if view["proposal"] is None and (had_proposal or not view["check"]["safe"]) and not self.below_reserve():
            self.propose()
        if self.vital is not None:
            self.expect("nobody critical or essential lost a promise without being told", self.vital <= self.promises())
        self.expect("the log alone rebuilds the live state", self.engine.replay()["ok"])


# ---- the drills: each returns (stage that caught the fault, sentence) --------------------
def _cloud_burst(d):
    d.ready()
    before = d.engine.view()["hub"]["gamma"]
    d.send("set_forecast", cloudy_slots=CLOUDY)
    kind, text = d.outcome()
    d.expect("the new forecast is recorded", d.engine.state.gamma == CLOUDY)
    held = d.expect("a checked plan or an emergency list exists", kind)
    return held and "check", f"The forecast went from {before} to {CLOUDY} cloudy half-hours. {text}"


def _battery_failure(d):
    d.ready()
    old = d.engine.state
    if old.cap - MODULE_WH <= old.reserve:
        raise NotApplicable(f"only {old.cap} Wh of batteries are left, so there is no {MODULE_WH} Wh module to lose")
    d.send("change_battery", wh=-MODULE_WH)
    kind, text = d.outcome()
    new = d.engine.state
    d.expect("capacity and charge fell by the module's share",
             new.cap == old.cap - MODULE_WH and new.soc == old.soc * new.cap // old.cap)
    held = d.expect("a checked plan or an emergency list exists", kind)
    return held and "check", f"Capacity fell from {old.cap} to {new.cap} Wh and charge from {old.soc} to {new.soc} Wh. {text}"


def _mislabelled_device(d):
    d.ready(powered=True)
    found = d.small() or [p for p in d.running() if p.watts * 1.2 < REAL_WATTS]
    if not found:
        raise NotApplicable("no low-power device is running at this time")
    person, outlet = found[0], found[0].outlet
    first = d.engine.meters.channels[outlet].seq
    d.engine.plugs.true_watts[outlet] = REAL_WATTS
    readings = 0
    for _ in range(MOST_READINGS):
        d.engine.plugs.tick()
        readings = d.engine.meters.channels[outlet].seq - max(first, 0)
        if d.engine.state.people[person.id].watts != person.watts:
            break
    watts = d.engine.state.people[person.id].watts
    corrected = d.expect("the planning watts now cover the real draw", REAL_WATTS <= watts <= 1.15 * REAL_WATTS)
    d.expect(f"the alarm took fewer than {MOST_READINGS} readings", watts != person.watts and readings < MOST_READINGS)
    kind, text = d.outcome()
    d.expect("a checked plan or an emergency list exists", kind)
    return corrected and "ingest", (f"{person.request.label} ({person.request.device}) was planned at {person.watts} W but draws "
                                    f"{REAL_WATTS} W. After {readings} readings the hub plans with {watts} W. {text}")


def _silent_meter(d):
    d.ready(powered=True)
    if not d.running():
        raise NotApplicable("no device is running, so no meter should be reporting")
    engine, base = d.engine, d.engine.monotonic
    person = d.running()[0]
    outlet, assumed = person.outlet, -(-person.watts * 5 // 4)

    def flagged():
        return {m["outlet"] for m in engine.view()["meters"] if m["stale"]}
    before = flagged()
    engine.plugs.muted.add(outlet)
    try:
        # two steps, with readings from every other plug in between, so only this one is silent for 61 s
        for skip in (31, 61):
            engine.monotonic = lambda skip=skip: base() + skip
            engine.plugs.tick()
        engine.check_meters()
        silent, raised = flagged(), engine.state.people[person.id].watts
    finally:
        engine.monotonic = base
        engine.plugs.muted.discard(outlet)
        engine.plugs.tick()                           # restarts every powered meter's timer on the real clock
        engine.check_meters()                         # and every other one
    kind, text = d.outcome()
    if engine.state.people[person.id].stale_from is not None:     # it has no power now, so its plug reports by itself
        d.read(outlet, engine.plugs.true_watts[outlet])
    back = engine.state.people[person.id].watts
    alarm = d.expect("this meter, and no other, was marked silent", silent - before == {outlet})
    d.expect("a 25% higher draw was assumed meanwhile", raised == assumed)
    d.expect("the margin was dropped when readings returned", back == person.watts and outlet not in flagged())
    d.expect("a checked plan or an emergency list exists", kind)
    return alarm and "ingest", (f"The meter of {person.request.label} was silent for 61 s of meter time. The hub planned with {raised} W "
                                f"instead of {person.watts} W, and with {back} W once readings returned. {text}")


def _corrupt_reading(d):
    d.ready()
    engine = d.engine
    person = (d.running() or list(engine.state.people.values()))[0]
    outlet, on = person.outlet, person.outlet in engine.powered()
    if engine.meters.channels[outlet].seq < 0:        # something must have arrived before a reading can be late
        d.read(outlet, engine.plugs.true_watts[outlet] if on else 0.0)

    def text(watts, step):
        seq = engine.meters.channels[outlet].seq + step
        return (f'{{"idempotency_key": "drill-{secrets.token_hex(8)}", "body": {{"type": "meter_reading", '
                f'"outlet": {outlet}, "seq": {seq}, "watts": {watts}}}}}')
    for _ in range(3):                                # again if a coordinator changed something meanwhile
        old, codes = engine.view(), []
        for watts, step in (("NaN", 1), ("-40", 1), ('"plenty"', 1), ("50", 0)):
            try:
                engine.submit(text(watts, step), WHO)
                codes.append("accepted")
            except Refused as err:
                codes.append(str(err.code))
        new = engine.view()
        if new["version"] == old["version"]:
            break
    aside = new["ingest"]["quarantined"] - old["ingest"]["quarantined"]
    refused = d.expect("NaN, negative, text and out-of-order readings were each refused", codes == ["INVALID"] * 4)
    d.expect("each one was counted as quarantined", aside >= len(codes))
    d.expect("the state fingerprint did not change", new["fingerprint"] == old["fingerprint"])
    return refused and "ingest", (f"{len(codes)} bad readings were sent from the plug of {person.request.label}. "
                                  f"{codes.count('INVALID')} were set aside, and the state is unchanged."
                                  if new["fingerprint"] == old["fingerprint"] else "Bad readings changed the state.")


def _guest(d, label, device):
    """A tiny comfort need that starts now."""
    now = d.engine.state.now
    if now >= SLOTS:
        raise NotApplicable("the night is over, so nobody can be added")
    if len(d.engine.state.people) >= 40:
        raise NotApplicable("the hub is full, so nobody can be added")
    return {"type": "add_request", "label": label, "device": device, "watts": 5, "tier": 3, "arrive": now, "depart": now + 1,
            "need": {"kind": "total", "slots": 1}}


def _duplicate_command(d):
    d.ready()
    engine, body, guests = d.engine, _guest(d, "Drill guest", "Night light"), set()
    try:
        for _ in range(5):
            version, before = engine.state.version, set(engine.state.people)
            command = {"idempotency_key": f"drill-{secrets.token_hex(8)}", "expected_version": version, "body": body}
            answers = _together([lambda: engine.submit(command, WHO)] * COPIES)
            guests = set(engine.state.people) - before
            if not all(_stale(a) for a in answers):   # someone else changed the hub first
                break
        good = [a for a in answers if isinstance(a, dict)]
        same = {json.dumps([a["version"], a["result"]], sort_keys=True) for a in good}
        fresh = sum(not a["replayed"] for a in good)
        once = d.expect("one person was added", len(guests) == 1 and fresh == 1)
        d.expect(f"all {COPIES} answers are equal", len(good) == COPIES and len(same) == 1)
        d.expect("the log grew by one entry", {a["version"] for a in good} == {version + 1}
                 and sum(p.request.label == body["label"] for p in engine.state.people.values()) == 1)
    finally:
        for i in guests:
            d.send("remove_request", request_id=i)
    return once and "record", (f"The same command arrived {COPIES} times at once. It was carried out {fresh} time and answered "
                               f"{len(good) - fresh} times from the log, with {len(same)} distinct answer.")


def _conflicting_edits(d):
    d.ready()
    engine, view = d.engine, d.engine.view()
    publish = not any(p["status"] == "waiting" for p in view["people"]) and not d.below_reserve()
    for _ in range(3):
        if publish:
            plan = d.propose()
            publish = not plan["withdrawn"]           # a drill must not take anyone's promise away
        version = engine.state.version
        body = ({"type": "publish_plan", "plan_id": plan["id"]} if publish
                else {"type": "set_forecast", "cloudy_slots": engine.state.gamma})
        answers = _together([lambda n=n: engine.submit(
            {"idempotency_key": f"drill-{n}-{secrets.token_hex(8)}", "expected_version": version, "body": body}, WHO)
            for n in range(2)])
        if not all(_stale(a) for a in answers):
            break
    won = [a for a in answers if isinstance(a, dict)]
    one = d.expect("exactly one edit succeeded", len(won) == 1 and won[0]["version"] == version + 1)
    d.expect("the other was refused with STALE_VERSION", sum(map(_stale, answers)) == 1)
    kind, _ = d.outcome()
    d.expect("a checked plan or an emergency list exists", kind)
    what = "publishes" if publish else "forecast edits (publishing now would decide for the coordinator)"
    return one and "policy", (f"Two {what} arrived at once for the same version. {len(won)} succeeded and "
                              f"{sum(map(_stale, answers))} was refused with STALE_VERSION.")


def _needs_solver(d):
    d.ready()
    if d.below_reserve():
        raise NotApplicable("no plan can pass while the battery is below its reserve")


def _solver_hang(d):
    _needs_solver(d)
    before, began = d.engine.view()["solver"], time.monotonic()
    plan = d.propose("hang")
    waited, after = time.monotonic() - began, d.engine.view()["solver"]
    killed = d.expect("the hung process was killed at the deadline and replaced",
                      after["restarts"] > before["restarts"] and waited >= before["deadline_s"])
    d.expect("the backup planner made the plan", plan["engine"] == "greedy")
    passes = d.expect("a separate check passes that plan", d.proposal_passes(plan))
    again = d.propose()
    d.expect("the new solver process answers", again["engine"] == "cp-sat" and d.proposal_passes(again))
    return killed and "plan", (f"The solver stopped answering and was killed after {before['deadline_s']:g} s. The {plan['engine']} planner's plan "
                               f"{'passes' if passes else 'fails'} the check with {plan['slack']['battery_wh']} Wh to spare. "
                               f"The next plan came from {again['engine']} again.")


def _poisoned_plan(d):
    _needs_solver(d)
    d.propose()
    s = d.engine.state
    if not any(p.id in s.proposal.plan.admitted and p.request.need.kind == "block" and any(s.proposal.plan.x[p.id][s.now:])
               for p in s.people.values()):
        raise NotApplicable("no promised unbroken run is left to cut")
    d.traces.clear()
    plan = d.propose("poison")
    rejected = [t["detail"] for t in d.traces if t["stage"] == "check" and t["status"] == "rejected"]
    caught = d.expect("the checker reported PROMISE_NOT_MET", any("PROMISE_NOT_MET" in r for r in rejected))
    passes = d.expect("a separate check passes the plan used instead", d.proposal_passes(plan))
    d.expect("the poisoned plan was not used", plan["engine"] == "greedy")
    d.propose()                                       # leave the solver's clean plan waiting, not the backup
    return caught and "check", (f"The solver's plan had one promised half-hour cut out. The checker said: {rejected[0] if rejected else 'nothing'}. "
                                f"The plan used instead came from the {plan['engine']} planner and {'passes' if passes else 'fails'} a separate check.")


def _script_in_name(d):
    d.ready()
    engine, body, guest = d.engine, _guest(d, SCRIPT, ORDERS), None

    def answers():
        return {p["id"]: (p["label"], p["status"], p["row"]) for p in engine.view()["people"] if p["id"] != guest}
    old = answers()
    try:
        added = d.send(**{"type_" if k == "type" else k: v for k, v in body.items()})
        guest = added["id"]
        shown = next(p for p in engine.view()["people"] if p["id"] == guest)
        ticket, seen = engine.ticket(added["ticket"]), normalise(engine.state).model_dump_json()
        d.expect("the name is stored and returned as the same plain text",
                 shown["label"] == ticket["label"] == SCRIPT and shown["device"] == ticket["device"] == ORDERS)
        hidden = d.expect("the planner never sees any name", guest in seen and SCRIPT not in seen and ORDERS not in seen)
        same = d.expect("nobody else's answer or timetable changed", answers() == old)
        d.expect("the guest got no promise from it", shown["status"] == "waiting" and not any(shown["row"]))
    finally:
        if guest:
            d.send("remove_request", request_id=guest)
    d.expect("the drill guest is gone", guest not in engine.state.people)
    return hidden and "normalise", (f"A guest signed up as {SCRIPT!r} with the device {ORDERS!r}. It stayed plain text, and "
                                    f"{'none' if same else 'some'} of the other {len(old)} answers changed.")


CASES = {
    "cloud_burst": Case("Sudden cloud", f"The forecast changes to {CLOUDY} cloudy half-hours", _cloud_burst),
    "battery_failure": Case("Battery module fails", f"A {MODULE_WH // 1000} kWh module drops out with its share of the charge", _battery_failure),
    "mislabelled_device": Case("Wrong label", f"A running low-power device really draws {REAL_WATTS} W", _mislabelled_device),
    "silent_meter": Case("Silent meter", "One smart plug sends nothing for 61 s of meter time", _silent_meter),
    "corrupt_reading": Case("Corrupt readings", "NaN, negative, text and out-of-order readings", _corrupt_reading),
    "duplicate_command": Case("Repeated command", f"The same command arrives {COPIES} times at once", _duplicate_command),
    "conflicting_edits": Case("Conflicting edits", "Two coordinators publish at the same moment", _conflicting_edits),
    "solver_hang": Case("Solver hangs", "The solver process stops answering", _solver_hang),
    "poisoned_plan": Case("Poisoned plan", "The solver returns a plan with one promised half-hour cut out", _poisoned_plan),
    "script_in_name": Case("Script in a name", "HTML and instructions arrive as a guest's name", _script_in_name),
}


def _attempt(d, step):
    """Run part of a drill. Anything unexpected becomes a failed check, not an exception."""
    try:
        return step()
    except NotApplicable as why:
        return None, f"Not applicable right now: {why}. Nothing was injected."
    except Refused as err:
        d.expect("the hub answered as expected", False)
        return None, f"The hub refused a step of this drill with {err.code}: {err.message}"
    except Exception as err:
        logging.getLogger("lastwatt").exception("drill failed")
        d.expect("the drill ran to the end", False)
        return None, f"The drill stopped with an unexpected {type(err).__name__}."


def run(engine, name) -> dict:
    """Run one drill on this hub and return its Verdict."""
    case, began, d = CASES[name], time.perf_counter(), Drill(engine)
    had_proposal = engine.state.proposal is not None
    caught, text = _attempt(d, lambda: case.drill(d))
    failed = _attempt(d, lambda: d.finish(had_proposal))
    d.stop()
    verdict = {"case": name, "title": case.title, "injected": case.injects, "caught_by": caught or "none",
               "response": d.opening + text + (f" {failed[1]}" if failed else ""),
               "recovered": all(c["ok"] for c in d.checks), "checks": d.checks}
    digest = hashlib.sha256(json.dumps(verdict, sort_keys=True).encode()).hexdigest()
    return verdict | {"ms": round(1000 * (time.perf_counter() - began), 1), "digest": digest}


def run_all(engine_factory) -> list[dict]:
    """Every drill, each on a fresh hub from `engine_factory`."""
    return [run(engine_factory(), name) for name in CASES]
