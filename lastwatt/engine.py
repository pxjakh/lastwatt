"""The pipeline: ingest -> normalise -> plan -> check -> policy -> record.

One lock guards the live state. Commands commit under it; planning always happens outside it, on a
snapshot, and is thrown away if the state moved meanwhile. Listeners are called after it is released.
"""
import itertools
import json
import logging
import re
import secrets
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from typing import get_args

from pydantic import ValidationError

from . import scenario
from .checker import battery_wh, check, need_met
from .contracts import SLOTS, Command, CommandBody, ErrorCode, Load, Plan, Problem, Refused, Report, clock
from .eventlog import CorruptLog, EventLog, fold, sha
from .fallback import greedy
from .meters import LIMIT, Meters
from .plugs import Plugs
from .reducer import State, apply, fingerprint, normalise, published_plan, published_rows
from .supervisor import SolverDown, Supervisor

VITAL = 2                     # tiers 1 and 2: critical and essential
MOST_PEOPLE = 40
MOST_BATTERY = 200_000        # Wh, a sanity limit on what can be plugged together
STALE_MARGIN = 5, 4           # a silent device is assumed to draw 25% more
RECHECKED = {"set_forecast", "change_battery", "read_battery", "advance", "add_request", "remove_request"}
TAGS = {"body", "need", "block", "total", "cycle"} | {      # steps in an error's path that are not field names
    kind.model_fields["type"].default for kind in get_args(get_args(CommandBody)[0])}


@dataclass(frozen=True)
class Facts:
    """Everything derived from one state. Computed once per version."""
    state: State
    print_: str
    problem: Problem
    plan: Plan | None         # the published plan
    report: Report            # its check, or the check of doing nothing if no plan is published

    @property
    def holds(self):
        return self.plan is not None and self.report.safe


class Trace:
    """Times the stages of one request. Events wait in `ready` until the lock is free."""
    ids = itertools.count(1)

    def __init__(self, engine):
        self.engine, self.id, self.ready, self.ms = engine, f"t{next(self.ids)}", [], {}

    @contextmanager
    def stage(self, name):
        note, start = {"status": "ok", "detail": ""}, time.perf_counter()
        try:
            yield note
        except Refused as err:
            note.update(status="blocked" if name == "policy" else "rejected", detail=err.message)
            raise
        except Exception as err:
            note.update(status="rejected", detail=str(err) if isinstance(err, SolverDown) else type(err).__name__)
            raise
        finally:
            ms = round(1000 * (time.perf_counter() - start), 2)
            self.ms[name] = round(self.ms.get(name, 0) + ms, 2)
            self.ready.append({"trace": self.id, "stage": name, "status": note["status"], "ms": ms,
                               "detail": note["detail"]})

    def flush(self):
        ready, self.ready = self.ready, []
        for event in ready:
            self.engine.emit("trace", event)


def _plain(err: ValidationError) -> str:
    """The first problem in plain English, without repeating what was sent."""
    first = err.errors(include_input=False, include_url=False)[0]
    field = next((str(p) for p in reversed(first["loc"]) if str(p) not in TAGS), None)
    if first["type"] == "json_invalid":
        return "This is not valid JSON."
    if first["type"] == "missing":
        return f"{(field or str(first['loc'][-1])).capitalize()} is missing."
    if first["type"] == "extra_forbidden":
        return "There is a field here that this command does not have."
    if first["type"].startswith("union_tag"):
        return "This is not a known type of command or need."
    text = first["msg"].removeprefix("Value error, ")
    name = field or "The command"
    text = re.sub(r"^(Input|String|Value|List)\b", name, text)
    return text[0].upper() + text[1:] + ("" if text.endswith(".") else ".")


def _names(state, ids):
    return ", ".join(state.people[i].request.label for i in ids)


class Engine:
    def __init__(self, path=":memory:", supervisor=None, monotonic=time.monotonic):
        self.monotonic, self.lock = monotonic, threading.RLock()
        self.listeners, self.accepted = [], 0
        self.failed = False                           # the last planning attempt found nothing safe
        self.plan_ms: dict[int, dict] = {}            # timings of recent plans, not part of the state
        self.answers: OrderedDict = OrderedDict()     # recent readings that were not worth logging
        self._facts, self._on = None, set()
        self.log = None
        try:
            self.log = EventLog(path)
            self.state = self.log.replay(self.log.entries())
        except CorruptLog as err:
            if self.log:
                self.log.close()
            raise CorruptLog(f"The log in {path} cannot be used: {err}. Nothing was started. "
                             "Restore a good copy, or move this file away to begin a new log.") from err
        self.own_supervisor = supervisor is None
        self.supervisor = supervisor or Supervisor()
        self.meters, self.plugs = Meters(), Plugs(self)
        if self.state.version == 0:
            self.submit({"idempotency_key": "first-start", "expected_version": 0,
                         "body": {"type": "open_outage"}}, "system")
        else:
            self._follow()
            self._recover()                           # finish a recovery that a crash interrupted

    def close(self):
        self.plugs.stop()
        if self.own_supervisor:
            self.supervisor.close()
        self.log.close()

    # ---- listeners
    def listen(self, callback):
        with self.lock:
            self.listeners.append(callback)

        def stop():
            with self.lock:
                if callback in self.listeners:
                    self.listeners.remove(callback)
        return stop

    def emit(self, kind, data):
        for callback in list(self.listeners):
            try:
                callback(kind, data)
            except Exception:                         # a broken listener must not undo a committed command
                logging.getLogger("lastwatt").exception("listener failed")

    def pulse(self):
        facts = self.facts()
        return {"version": facts.state.version, "mode": self._mode(facts)}

    def _announce(self):
        self.emit("state", self.pulse())

    # ---- derived facts
    def facts(self) -> Facts:
        state, known = self.state, self._facts
        if known is None or known.state is not state:
            problem, plan = normalise(state), published_plan(state)
            idle = Plan(admitted=(), x=published_rows(state), engine="greedy")
            known = self._facts = Facts(state, fingerprint(state), problem, plan, check(problem, plan or idle))
        return known

    def _mode(self, f: Facts):
        broken = f.plan is not None and not f.report.safe
        waiting = f.plan is None or any(i not in f.state.published.plan.x for i in f.state.people)
        if broken and self.failed and f.state.proposal is None:
            return "EMERGENCY"
        if waiting or broken:
            return "REPLANNING"
        if self.failed:
            return "HOLD_LAST_SAFE"
        return "FALLBACK" if f.plan.engine == "greedy" else "NORMAL"

    def powered(self) -> list[int]:
        """Outlets that have power in the current half-hour."""
        s = self.state
        if s.now >= SLOTS:
            return []
        rows = published_rows(s)
        return [p.outlet for p in s.people.values() if rows[p.id][s.now]]

    # ---- writing
    def submit(self, command, who):
        trace = Trace(self)
        try:
            with trace.stage("ingest") as note:
                command = self._parse(command)
                note["detail"] = command.body.type
            if command.body.type == "meter_reading":
                return self._reading(command, who, trace)
            digest = sha(command.body.model_dump_json())
            with self.lock:
                if stored := self._stored(command.idempotency_key, digest):
                    return stored
                if command.expected_version != self.state.version:
                    raise Refused(ErrorCode.STALE_VERSION, "Someone changed the plan or the people since you looked. "
                                                           "Check the screen and try again.")
                with trace.stage("policy") as note:
                    events, result = getattr(self, "_" + command.body.type)(command.body)
                    note["detail"] = "allowed"
                version = self._commit(command.idempotency_key, digest, who, command.body.model_dump_json(),
                                       events, result, trace)
                self.accepted += 1
        finally:
            trace.flush()
        self._announce()
        if command.body.type in RECHECKED:
            self._recover()
        return {"version": version, "replayed": False, "result": result}

    def _parse(self, command) -> Command:
        try:
            if isinstance(command, Command):
                return command
            if isinstance(command, (str, bytes)):
                return Command.model_validate_json(command)
            return Command.model_validate(command)
        except ValidationError as err:
            why = _plain(err)
        except (RecursionError, ValueError):
            why = "This is not a command."
        with self.lock:
            self.meters.quarantine(why)
        raise Refused(ErrorCode.INVALID, why)

    def _stored(self, key, digest):
        """The answer already given for this key, if any."""
        version, known, result = self.log.find(key) or self.answers.get(key) or (0, None, None)
        if known is None:
            return None
        if known != digest:
            raise Refused(ErrorCode.KEY_REUSED, "This idempotency key was already used for a different command.")
        return {"version": version, "replayed": True, "result": result}

    def _commit(self, key, digest, who, command, events, result, trace):
        """Apply and log. The caller holds the lock. Nothing changes in memory unless the disk write succeeds."""
        with trace.stage("record") as note:
            events = json.loads(json.dumps(events))   # exactly what a replay will read
            state = fold(self.state, events)
            self.log.append(state.version, key, digest, who, command, events, result, fingerprint(state))
            self.state = state
            note["detail"] = f"entry {state.version}"
            self._follow(fresh=events[0]["type"] == "outage_opened")
        return state.version

    def _follow(self, fresh=False):
        """Point the meters and plugs at the current people. An outlet's silence is timed from power-on."""
        people = self.state.people.values()
        if fresh:
            self.meters.sync({})
            self._on = set()
            self.plan_ms.clear()
        self.meters.sync({p.outlet: p.watts for p in people})
        self.plugs.sync(people, fresh)
        on, at = set(self.powered()), self.monotonic()
        for outlet, channel in self.meters.channels.items():
            if outlet not in on:
                channel.watts, channel.score = 0.0, 0.0
                channel.recent.clear()
            if outlet not in on or outlet not in self._on:
                channel.seen = at
        self._on = on

    # ---- one method per command: return (events, result) or raise Refused
    def _open_outage(self, _):
        events = [{"type": "outage_opened", "hub": scenario.hub()}]
        events += [self._person(n + 1, n + 1, body) for n, body in enumerate(scenario.PEOPLE)]
        return events, {"people": len(scenario.PEOPLE)}

    @staticmethod
    def _person(number, outlet, request):
        return {"type": "request_added", "id": f"r{number}", "ticket": secrets.token_urlsafe(12),
                "outlet": outlet, "request": request}

    def _add_request(self, body):
        s = self.state
        if scenario.is_life_support(body.device, body.label):
            raise Refused(ErrorCode.NEEDS_HOSPITAL, "This device cannot depend on a shared battery. "
                                                    "Call emergency services and arrange a transfer now.")
        if not all(any(c.isprintable() and not c.isspace() for c in text) for text in (body.label, body.device)):
            raise Refused(ErrorCode.INVALID, "Give a name and a device.")
        if body.arrive < s.now:
            raise Refused(ErrorCode.INVALID, f"It is already {clock(s.now)}. Pick a later arrival time.")
        if len(s.people) >= MOST_PEOPLE:
            raise Refused(ErrorCode.INVALID, f"This hub already has {MOST_PEOPLE} people, which is its limit.")
        used = {p.outlet for p in s.people.values()}
        outlet = next(n for n in itertools.count(1) if n not in used)
        event = self._person(s.next_person, outlet, body.model_dump(mode="json"))
        return [event], {"id": event["id"], "ticket": event["ticket"], "outlet": outlet}

    def _remove_request(self, body):
        person = self.state.people.get(body.request_id)
        if person is None:
            raise Refused(ErrorCode.NOT_FOUND, "That person is not on the list.")
        if any(person.history):
            raise Refused(ErrorCode.INVALID, "This device has already used power, so its record stays.")
        return [{"type": "request_removed", "id": person.id}], {"id": person.id}

    def _set_forecast(self, body):
        return [{"type": "forecast_set", "gamma": body.cloudy_slots}], {"gamma": body.cloudy_slots}

    def _change_battery(self, body):
        """A joining battery is full. A failing module takes its share of the charge with it."""
        s, cap = self.state, self.state.cap + body.wh
        if body.wh == 0:
            raise Refused(ErrorCode.INVALID, "Give the size of the battery that joined or failed.")
        if cap <= s.reserve:
            raise Refused(ErrorCode.INVALID, "That would leave no battery above the reserve. Check the size.")
        if cap > MOST_BATTERY:
            raise Refused(ErrorCode.INVALID, f"A hub can have at most {MOST_BATTERY // 1000} kWh of batteries.")
        soc = s.soc + body.wh if body.wh > 0 else s.soc * cap // s.cap
        return [{"type": "battery_set", "cap": cap, "soc": soc}], {"cap": cap, "soc": soc}

    def _read_battery(self, body):
        soc = self.state.cap * body.percent // 100
        return [{"type": "battery_set", "cap": self.state.cap, "soc": soc}], {"cap": self.state.cap, "soc": soc}

    def _publish_plan(self, body):
        s, f = self.state, self.facts()
        if s.proposal is None or s.proposal.id != body.plan_id:
            raise Refused(ErrorCode.NOT_FOUND, "That plan is not waiting to be published. Make a new plan.")
        if not check(f.problem, s.proposal.plan).safe:
            raise Refused(ErrorCode.UNSAFE_PLAN, "This plan fails the safety check and cannot be published.")
        untold = [i for i in self._must_tell(s) if i not in body.told]
        if untold:
            raise Refused(ErrorCode.TELL_PEOPLE_FIRST, f"Tell these people first that they lose power: {_names(s, untold)}.")
        return [{"type": "plan_published"}], {"plan_id": body.plan_id}

    def _advance(self, body):
        """Move time with the weather that really happens. Stops early if the plan stops being safe on the way."""
        s, f = self.state, self.facts()
        if body.to <= s.now:
            raise Refused(ErrorCode.INVALID, f"It is already {clock(s.now)}. Pick a later time.")
        if f.plan is None:
            raise Refused(ErrorCode.NO_SAFE_PLAN, "Publish a plan before moving time forward.")
        if not f.report.safe:
            raise Refused(ErrorCode.UNSAFE_PLAN, "The published plan no longer passes the safety check. Publish a new "
                          "plan first. If none passes, move people out, add a battery or correct the battery reading.")
        late = [i for i, p in s.people.items() if p.request.tier <= VITAL and p.request.arrive < body.to
                and self._status(s, i) == "waiting"]
        if late:
            raise Refused(ErrorCode.INVALID, f"{_names(s, late)} would arrive without an answer. Make and publish a plan first.")
        sun = []
        while s.now < body.to:
            t = s.now
            sun.append(s.lo[t] if t in scenario.CLOUDS else s.hi[t])
            s = apply(s, {"type": "time_advanced", "sun": sun[-1:]})
            if s.now < body.to and not check(normalise(s), published_plan(s)).safe:
                break
        return ([{"type": "time_advanced", "sun": sun}],
                {"now": s.now, "clock": clock(s.now), "stopped_early": s.now < body.to})

    # ---- meters
    def _reading(self, command, who, trace):
        """The hot path: memory only, unless the reading changes the watts we plan with."""
        body, key = command.body, command.idempotency_key
        digest = sha(body.model_dump_json())
        with self.lock:
            if stored := self._stored(key, digest):
                return stored
            before = self.meters.quarantined
            watts = self.meters.read(body.outlet, body.seq, body.watts, self.monotonic())
            if self.meters.quarantined > before:
                trace.ready.clear()
                with trace.stage("ingest"):
                    raise Refused(ErrorCode.INVALID, f"Reading set aside: {self.meters.last_bad}.")
            person = next(p for p in self.state.people.values() if p.outlet == body.outlet)
            watts = watts or person.stale_from        # the meter is back, so the margin can go
            if watts is None or watts == person.watts:
                trace.ready.clear()                   # routine readings are not worth a trace
                result = {"outlet": body.outlet, "watts": person.watts, "corrected": False}
                self.answers[key] = (self.state.version, digest, result)
                if len(self.answers) > 2000:
                    self.answers.popitem(last=False)
                return {"version": self.state.version, "replayed": False, "result": result}
            result = {"outlet": body.outlet, "watts": watts, "corrected": True}
            version = self._commit(key, digest, who, body.model_dump_json(),
                                   [{"type": "watts_corrected", "id": person.id, "watts": watts}], result, trace)
        trace.flush()
        self._announce()
        self._recover()
        return {"version": version, "replayed": False, "result": result}

    def check_meters(self) -> list[int]:
        """Assume 25% more draw for powered devices whose meter has gone silent. Returns their outlets."""
        trace = Trace(self)
        with self.lock:
            at, on = self.monotonic(), self._on
            for outlet, channel in self.meters.channels.items():
                if outlet not in on:
                    channel.seen = at                 # a device without power has nothing to report
            gone = set(self.meters.silent(at))
            people = [p for p in self.state.people.values() if p.outlet in gone and p.stale_from is None]
            outlets = [p.outlet for p in people]
            if not people:
                return []
            up, down = STALE_MARGIN
            events = [{"type": "watts_corrected", "id": p.id, "watts": -(-p.watts * up // down), "stale_from": p.watts}
                      for p in people]
            command = json.dumps({"type": "meter_silent", "outlets": outlets})
            self._commit(f"silent-{secrets.token_hex(8)}", sha(command), "system", command, events,
                         {"outlets": outlets}, trace)
        trace.flush()
        self._announce()
        self._recover()
        return outlets

    def meter_rows(self):
        with self.lock:
            person = {p.outlet: p for p in self.state.people.values()}
            return [{"outlet": o, "id": person[o].id, "watts": c.watts, "declared": c.declared,
                     "score": round(c.score, 2), "limit": LIMIT, "stale": person[o].stale_from is not None}
                    for o, c in sorted(self.meters.channels.items())]

    # ---- planning
    def _promised(self, state):
        plan = published_plan(state)
        return plan.admitted if plan else ()

    def _must_tell(self, state):
        return [i for i in state.proposal.withdrawn if state.people[i].request.tier <= VITAL]

    def _ladder(self, problem, promised, fault, trace):
        """solver -> checker -> greedy -> checker. Returns (safe plan or None, why the solver was not used)."""
        why = None
        for source in ("solver", "greedy"):
            try:
                with trace.stage("plan") as note:
                    if source == "solver":
                        plan = self.supervisor.plan(problem, promised, fault)
                    else:
                        plan = greedy(problem, promised)
                        note["status"] = "fallback"
                    note["detail"] = f"{plan.engine}: {len(plan.admitted)} of {len(problem.loads)} promised"
            except Exception as err:                  # whatever went wrong, the next rung still runs
                why = why or f"The solver gave no plan ({str(err) or type(err).__name__})."
                trace.flush()
                continue
            trace.flush()
            with trace.stage("check") as note:
                report = check(problem, plan)
                if not report.safe:
                    note.update(status="rejected", detail=self._why(report))
                else:
                    note["detail"] = f"{report.slack['battery_wh']} Wh above the reserve at the worst moment"
            trace.flush()
            if report.safe:
                return plan, why and f"{why} The backup planner made this plan."
            why = why or f"The checker rejected the solver's plan ({self._why(report)})."
        return None, why

    def _why(self, report):
        first, people = report.violations[0], self.state.people
        who = people[first.who].request.label if first.who in people else first.who
        return first.rule + (f" for {who}" if who else "") + (
            f" at {clock(first.slot)}" if first.slot is not None else "")

    def propose(self, who, fault=None):
        trace = Trace(self)
        try:
            for _ in range(2):
                with trace.stage("ingest") as note:
                    state = self.state                # states are never changed in place, so this is a snapshot
                    note["detail"] = f"version {state.version}"
                with trace.stage("normalise") as note:
                    problem, promised = normalise(state), self._promised(state)
                    note["detail"] = f"{len(problem.loads)} needs, {SLOTS - state.now} half-hours left"
                trace.flush()
                plan, why = self._ladder(problem, promised, fault, trace)
                with self.lock:
                    if self.state is not state:
                        continue
                    if self._record_plan(who, plan, promised, why, trace):
                        return self._proposal(self.facts())
                break
            else:
                raise Refused(ErrorCode.STALE_VERSION, "Things kept changing while the plan was being made. Try again.")
        finally:
            trace.flush()
            self._announce()
        raise Refused(ErrorCode.NO_SAFE_PLAN, "No plan passes the safety check. Keep the current plan, "
                                              "move people out or add a battery.")

    def _record_plan(self, who, plan, promised, why, trace):
        """Store a safe plan as the proposal. The caller holds the lock."""
        self.failed = plan is None
        if plan is None:
            return False
        state = self.state
        withdrawn = [i for i in promised if i not in plan.admitted]
        with trace.stage("policy") as note:
            tell, unheard = [i for i in withdrawn if state.people[i].request.tier <= VITAL], self._unheard(state, plan)
            said = [f"must be told first: {_names(state, tell)}"] if tell else []
            said += [f"would be refused, so a person must decide: {_names(state, unheard)}"] if unheard else []
            note["detail"] = "; ".join(said) or "nobody critical or essential loses a promise"
            if tell:
                note["status"] = "blocked"
        command = json.dumps({"type": "make_plan"})
        self._commit(f"plan-{secrets.token_hex(8)}", sha(command), who, command,
                     [{"type": "plan_proposed", "plan": plan.model_dump(mode="json"), "withdrawn": withdrawn, "note": why}],
                     {"plan_id": state.next_plan}, trace)
        self.plan_ms = {state.next_plan: dict(trace.ms)}
        return True

    def _recover(self):
        """Runs after a change is already saved, so a failure here must not look like a failed change."""
        try:
            self._replan_if_broken()
        except Exception:
            self.failed = True                        # shows as an emergency or a held plan, never as normal
            logging.getLogger("lastwatt").exception("automatic recovery")
            self._announce()

    def _replan_if_broken(self):
        """If the published plan no longer passes, make a new one. Publish it only if nobody critical
        or essential loses a promise; otherwise leave it for a person."""
        for _ in range(3):
            f = self.facts()
            if f.plan is None or f.report.safe or f.state.proposal:
                return
            trace = Trace(self)
            with trace.stage("check") as note:
                note.update(status="rejected", detail=f"published plan: {self._why(f.report)}")
            trace.flush()
            try:
                proposal = self.propose("system")
                if proposal["unheard"] or any(w["must_tell"] for w in proposal["withdrawn"]):
                    return                            # bad news for someone vital needs a person to deliver it
                self.submit({"idempotency_key": f"auto-{secrets.token_hex(8)}", "expected_version": proposal["version"],
                             "body": {"type": "publish_plan", "plan_id": proposal["id"]}}, "system")
                return
            except Refused as err:
                if err.code != ErrorCode.STALE_VERSION:
                    return                            # the mode already shows the emergency

    # ---- reading
    def _proposal(self, f: Facts):
        s, p = f.state, f.state.proposal
        if p is None:
            return None
        promised, report = set(self._promised(s)), check(f.problem, p.plan)
        return {
            "id": p.id, "engine": p.plan.engine, "optimal": p.plan.optimal, "version": s.version,
            "gained": [i for i in p.plan.admitted if i not in promised],
            "refused": [i for i in s.people if i not in p.plan.admitted and i not in promised],
            "unheard": self._unheard(s, p.plan),
            "withdrawn": [{"id": i, "label": r.label, "device": r.device, "tier": r.tier, "must_tell": r.tier <= VITAL}
                          for i in p.withdrawn for r in [s.people[i].request]],
            "curves": {"normal": list(report.normal), "worst": list(report.worst)}, "slack": report.slack,
            "rows": {i: list(row) for i, row in p.plan.x.items()}, "ms": self.plan_ms.get(p.id, {}), "note": p.note}

    def _unheard(self, s, plan):
        """Critical and essential people still waiting for an answer, whom this plan would refuse."""
        return [i for i, p in s.people.items()
                if p.request.tier <= VITAL and i not in plan.admitted and self._status(s, i) == "waiting"]

    def _status(self, s, i):
        if s.published is None or i not in s.published.plan.x:
            return "waiting"
        return "yes" if i in s.published.plan.admitted else "no"

    def _must_move(self, f: Facts, rows):
        """Critical and essential people about to lose power, and the time by which they must have moved."""
        s = f.state
        if f.plan is None:
            return []
        if s.proposal:                                # their power stops at the first half-hour the new plan takes away
            ids, limit = self._must_tell(s), None
        elif not f.report.safe:                       # the published plan holds until its first broken limit
            ids = [i for i in f.plan.admitted if s.people[i].request.tier <= VITAL]
            limit = min((v.slot for v in f.report.violations if v.slot is not None), default=s.now)
        else:
            return []
        out = []
        for i in ids:
            left = [t for t in range(s.now, SLOTS) if rows[i][t]]
            if left:
                out.append({"id": i, "label": s.people[i].request.label, "by": clock(left[0] if limit is None else limit)})
        return out

    def view(self):
        with self.lock:
            f, meters, log = self.facts(), self.meter_rows(), self.log.recent()
            mode, m = self._mode(f), self.meters
            ingest = {"accepted": self.accepted + m.accepted, "quarantined": m.quarantined, "last_bad": m.last_bad}
            proposal = self._proposal(f)
        s, r, rows = f.state, f.report, published_rows(f.state)
        people = [{
            "id": p.id, "label": p.request.label, "device": p.request.device, "tier": p.request.tier, "watts": p.watts,
            "declared": p.request.watts, "outlet": p.outlet, "arrive": p.request.arrive, "depart": p.request.depart,
            "need": p.request.need.model_dump(), "ticket": p.ticket, "status": self._status(s, p.id),
            "row": list(rows[p.id])} for p in s.people.values()]
        violations = [{"rule": v.rule, "who": v.who, "label": s.people[v.who].request.label if v.who else None,
                       "slot": v.slot, "clock": None if v.slot is None else clock(v.slot), "margin": v.margin}
                      for v in r.violations]
        return {
            "version": s.version, "fingerprint": f.print_, "mode": mode,
            "hub": {"name": s.hub, "now": s.now, "clock": clock(s.now), "cap": s.cap, "reserve": s.reserve,
                    "inverter": s.inverter, "outlets": s.outlets, "soc": s.soc, "percent": round(100 * s.soc / s.cap),
                    "gamma": f.problem.gamma},
            "people": people,
            "curves": {"past": s.soc_path, "normal": list(r.normal), "worst": list(r.worst)},
            "check": {"safe": r.safe, "violations": violations, "slack": r.slack},
            "published": f.plan and {"id": s.published.id, "engine": f.plan.engine, "optimal": f.plan.optimal},
            "proposal": proposal, "must_move": self._must_move(f, rows), "meters": meters, "ingest": ingest,
            "solver": {"restarts": self.supervisor.restarts, "deadline_s": self.supervisor.deadline},
            "catalog": scenario.CATALOG, "log": log}

    def quote(self):
        f = self.facts()
        try:
            return self.supervisor.quote(f.problem, f.plan.admitted if f.plan else ())
        except SolverDown as err:
            raise Refused(ErrorCode.SOLVER_UNAVAILABLE, "The solver is not answering, so this figure is not "
                                                        "available. Try again in a moment.") from err

    def compare(self):
        """The same night, weather and battery events under three policies."""
        from .baselines import simulate
        f = self.facts()
        s, rows = f.state, published_rows(f.state)
        first = [(dc, dl) for slot, dc, dl in s.battery_log if slot == 0]
        start = Problem(
            now=0, cap=s.cap - sum(dc for _, dc, _ in s.battery_log), reserve=s.reserve, inverter=s.inverter,
            outlets=s.outlets, soc=(s.soc_path[0] if s.soc_path else s.soc) - sum(dl for _, dl in first),
            hi=tuple(s.hi), lo=tuple(s.lo), gamma=s.gamma,
            loads=tuple(Load(**{**d.model_dump(), "history": ()}) for d in f.problem.loads))
        sun = list(s.sun_seen) + [s.lo[t] if t in scenario.CLOUDS else s.hi[t] for t in range(s.now, SLOTS)]
        out = [simulate(start, sun, s.battery_log, policy) for policy in ("strip", "panel")]

        level, curve, dark = s.soc, list(s.soc_path), None
        for t in range(s.now, SLOTS):
            curve.append(level)
            used = 0 if dark is not None else sum(battery_wh(d.watts) for d in f.problem.loads if rows[d.id][t])
            if level + sun[t] - used < s.reserve and used:      # only possible if the published plan fails its check
                dark, used = t, 0
            level = min(s.cap, level + sun[t] - used)
        flowed = {i: row if dark is None else row[:dark] + (0,) * (SLOTS - dark) for i, row in rows.items()}
        out.append({"policy": "lastwatt", "dark_at": dark, "curve": curve + [level],
                    "met": [d.id for d in f.problem.loads if need_met(d, flowed[d.id])]})
        tiers = {d.id: d.tier for d in f.problem.loads}
        for row in out:
            row["dark_clock"] = None if row["dark_at"] is None else clock(row["dark_at"])
            row["by_tier"] = {str(k): [sum(tiers[i] == k for i in row["met"]), sum(v == k for v in tiers.values())]
                              for k in (1, 2, 3)}
        return out

    def replay(self):
        """Rebuild the state from the log alone and compare it with the live one."""
        start = time.perf_counter()
        with self.lock:
            live = self.facts().print_
            try:
                entries, error = self.log.entries(), None
            except CorruptLog as err:
                entries, error = [], str(err)
        rebuilt = None
        if error is None:
            try:
                rebuilt = fingerprint(self.log.replay(entries))
            except CorruptLog as err:
                error = str(err)
        return {"ok": rebuilt == live, "entries": len(entries), "live": live, "rebuilt": rebuilt,
                "ms": round(1000 * (time.perf_counter() - start), 2), "error": error}

    def ticket(self, code):
        f = self.facts()
        s = f.state
        p = next((p for p in s.people.values() if secrets.compare_digest(p.ticket.encode(), str(code).encode())), None)
        if p is None:
            raise Refused(ErrorCode.NOT_FOUND, "This ticket is not valid.")
        row, runs = published_rows(s)[p.id], []
        for on, group in itertools.groupby(range(SLOTS), key=lambda t: row[t]):
            slots = list(group)
            if on:
                runs.append([clock(slots[0]), clock(slots[-1] + 1)])
        status = self._status(s, p.id)
        message = {"waiting": "Your request is in. The coordinator has not published an answer yet.",
                   "yes": "You have a promise of power at the times below.",
                   "no": "There is not enough battery for this device tonight. Please speak to the coordinator."}[status]
        if status == "yes" and not f.report.safe:
            message = "The plan is being changed. Please speak to the coordinator before relying on these times."
        return {"hub": s.hub, "label": p.request.label, "device": p.request.device, "tier": p.request.tier,
                "status": status, "runs": runs, "clock": clock(s.now), "message": message}
