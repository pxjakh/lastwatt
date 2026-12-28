"""Greedy planner. Adds one load at a time and keeps it only if the checker accepts.

Never needs the solver and always stops: at most one check per load and candidate timetable. It
makes no claim to be optimal. If the battery is already below its reserve no plan is safe, and the
empty plan it then returns fails the check.
"""
from .checker import check
from .contracts import Plan, Problem


def _rows(load, now, total):
    """Candidate timetables for one load, earliest first."""
    past = list(load.history)
    yield tuple(past + [0] * (total - now))        # already served, or the stay is over
    begin = max(now, load.arrive)
    if load.need.kind == "cycle":
        for shift in range(load.need.every):
            yield tuple(past + [
                int(begin <= t < load.depart and (t - load.arrive - shift) % load.need.every < load.need.slots)
                for t in range(now, total)])
        return
    if load.need.kind == "block":
        running = 0
        for on in reversed(past[load.arrive:]):
            if not on:
                break
            running += 1
        if 0 < running < load.need.slots:          # finish the run that is under way
            yield tuple(past + [int(t < now + load.need.slots - running) for t in range(now, total)])
        left = load.need.slots
    else:
        left = max(0, load.need.slots - sum(past[load.arrive:load.depart]))
    for s in range(begin, load.depart - left + 1):
        yield tuple(past + [int(s <= t < s + left) for t in range(now, total)])


def greedy(problem: Problem, promised=()) -> Plan:
    now, total = problem.now, len(problem.hi)
    plan = Plan(admitted=(), engine="greedy",
                x={d.id: d.history + (0,) * (total - now) for d in problem.loads})
    order = sorted(problem.loads, key=lambda d: (d.tier, d.id not in promised, d.watts * d.need.slots, d.id))
    for d in order:
        for row in _rows(d, now, total):
            trial = Plan(admitted=plan.admitted + (d.id,), engine="greedy", x={**plan.x, d.id: row})
            if check(problem, trial).safe:
                plan = trial
                break
    return plan
