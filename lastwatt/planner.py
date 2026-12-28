"""Robust CP-SAT planner.

Stage 1 chooses who gets a promise in strict order: critical, essential, comfort, and within a
tier the people already promised first. One promise outweighs every lower-ranked one combined.
Stage 2 keeps those promises, raises the lowest point of the worst-case battery level, and among
equals uses the least energy.

Clouds: up to `gamma` remaining slots may deliver `lo` instead of `hi`. The variables w[k] bound
the exact worst-case recursion from above, so any solution is safe for every cloud pattern.
Serving everyone contains the partition problem, so planning is NP-hard. One worker, a fixed seed and a limit
counted in solver work, not clock time, make the answer repeatable. See docs/ALGORITHM.md.
"""
from ortools.sat.python import cp_model

from .contracts import Plan, Problem
from .fallback import greedy

SOLVED = (cp_model.OPTIMAL, cp_model.FEASIBLE)
WORK_PER_SECOND = 0.3          # solver work units per second: 0.35 measured on one cloud core, rounded down
LARGEST_WEIGHT = 2 ** 53       # the solver also handles objectives as doubles; above this they round


class PlannerError(RuntimeError):
    pass


def draw_wh(watts):
    return -(-watts * 5 // 9)      # watts * 0.5 h / 0.9, rounded up


def _model(p: Problem):
    if p.soc < p.reserve:
        raise PlannerError("the battery is already below its reserve")
    m, x, admit, total = cp_model.CpModel(), {}, {}, len(p.hi)
    for d in p.loads:
        a = admit[d.id] = m.new_bool_var(f"admit:{d.id}")
        n = d.need.slots
        for t in range(total):
            if t < p.now:
                x[d.id, t] = d.history[t]
            elif d.arrive <= t < d.depart:
                x[d.id, t] = m.new_bool_var(f"x:{d.id}:{t}")
                m.add_implication(x[d.id, t], a)
            else:
                x[d.id, t] = 0
        stay = range(d.arrive, d.depart)
        if d.need.kind == "total":
            # exactly what is still owed: extra slots only drain the battery
            owed = max(0, n - sum(d.history[d.arrive:d.depart]))
            m.add(sum(x[d.id, t] for t in stay if t >= p.now) == owed * a)
        elif d.need.kind == "block":
            # a run may begin in the past only if the device has had power ever since
            starts = {s: m.new_bool_var(f"start:{d.id}:{s}") for s in range(d.arrive, d.depart - n + 1)
                      if all(d.history[k] for k in range(s, min(p.now, s + n)))}
            m.add(sum(starts.values()) == a)
            for t in range(max(p.now, d.arrive), d.depart):
                m.add(x[d.id, t] == sum(v for s, v in starts.items() if s <= t < s + n))
        else:
            for q in range(d.arrive, d.depart - d.need.every + 1):
                m.add(sum(x[d.id, t] for t in range(q, q + d.need.every)) >= n * a)
    low = m.new_int_var(0, p.cap, "lowest")
    # w[k]: level when at most k slots so far were cloudy. More clouds than cloudable slots so far
    # change nothing, so the list grows by one per cloudable slot and w[-1] is the worst case.
    w, energy = [p.soc], 0
    for t in range(p.now, total):
        m.add(sum(d.watts * x[d.id, t] for d in p.loads) <= p.inverter)
        m.add(sum(x[d.id, t] for d in p.loads) <= p.outlets)
        used = sum(draw_wh(d.watts) * x[d.id, t] for d in p.loads)
        cloudable = p.lo[t] < p.hi[t]          # at night a cloud changes nothing
        energy += used
        after = []
        for k in range(min(p.gamma, len(w) - 1 + cloudable) + 1):
            v = m.new_int_var(p.reserve, p.cap, f"w:{t}:{k}")
            m.add(v <= w[min(k, len(w) - 1)] + p.hi[t] - used)
            if k and cloudable:
                m.add(v <= w[k - 1] + p.lo[t] - used)
            after.append(v)
        w = after
        m.add(low <= w[-1])
    return m, x, admit, low, energy


def _run(m, limit):
    s = cp_model.CpSolver()
    s.parameters.num_workers = 1
    s.parameters.random_seed = 7
    s.parameters.linearization_level = 2
    s.parameters.max_deterministic_time = limit * WORK_PER_SECOND
    return s, s.solve(m)


def weights(p: Problem, promised):
    out, step = {}, 1
    for tier in (3, 2, 1):
        for kept in (False, True):
            group = [d.id for d in p.loads if d.tier == tier and (d.id in promised) == kept]
            out.update(dict.fromkeys(group, step))
            step *= len(group) + 1
    if step > LARGEST_WEIGHT:
        raise PlannerError(f"{len(p.loads)} people are too many to rank exactly")
    return out


def solve(p: Problem, promised=(), limit=2.0, must_admit=None, polish=True) -> Plan:
    """limit: rough solving time in seconds. must_admit: only answer whether these ids can all be served."""
    m, x, admit, _, _ = _model(p)
    hint = greedy(p, promised) if must_admit is None else None
    if hint:
        for i, a in admit.items():
            m.add_hint(a, int(i in hint.admitted))
        for (i, t), v in x.items():
            if not isinstance(v, int):
                m.add_hint(v, hint.x[i][t])
        weight = weights(p, promised)
        score = sum(weight[i] * a for i, a in admit.items())
        m.add(score >= sum(weight[i] for i in hint.admitted))    # never worse than the greedy plan
        m.maximize(score)
    else:
        for i in must_admit or ():
            m.add(admit[i] == 1)
    s, status = _run(m, limit)
    if status not in SOLVED:
        raise PlannerError(f"solver returned {s.status_name(status)}")

    def rows(s, x):
        return {d.id: tuple(v if isinstance(v := x[d.id, t], int) else int(s.value(v))
                            for t in range(len(p.hi))) for d in p.loads}

    chosen = tuple(i for i, a in admit.items() if s.value(a))
    best, optimal = rows(s, x), hint is not None and status == cp_model.OPTIMAL
    if hint and polish:
        m, x, admit, low, energy = _model(p)
        for i, a in admit.items():
            m.add(a == int(i in chosen))
        for (i, t), v in x.items():
            if not isinstance(v, int):
                m.add_hint(v, best[i][t])
        most = sum(draw_wh(d.watts) for d in p.loads) * (len(p.hi) - p.now)
        m.maximize(low * (most + 1) - energy)
        s, status = _run(m, limit / 4)
        if status in SOLVED:
            best = rows(s, x)
    return Plan(admitted=chosen, x=best, engine="cp-sat", optimal=optimal)
