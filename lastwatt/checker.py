"""Independent plan checker.

Shares only data types with the planner: no arithmetic, constants or helpers. A plan is
published only when this returns no violations.

Worst case. Let W[k] be the lowest possible battery level when at most k slots so far were
cloudy. The step  level -> min(cap, level + sun - load)  never decreases when `level` rises, so
the worst past always leads to the worst future and the recursion below is exact:
    W'[k] = min(cap, min(W[k] + hi, W[k-1] + lo) - load)
Cost: O(loads * slots + slots * gamma).
"""
from .contracts import Plan, Problem, Report, Violation


def battery_wh(watts):
    """Half an hour at `watts` through a 90% efficient inverter, rounded up."""
    return (watts * 5 + 8) // 9


def need_met(load, row):
    """True if the whole row, past and future, gives this load what it needs during its stay."""
    stay, need = row[load.arrive:load.depart], load.need
    if need.kind == "total":
        return sum(stay) >= need.slots
    if need.kind == "block":
        run = best = 0
        for on in stay:
            run = run + 1 if on else 0
            best = max(best, run)
        return best >= need.slots
    width = need.every
    have = sum(stay[:width])
    if have < need.slots:
        return False
    for i in range(width, len(stay)):
        have += stay[i] - stay[i - width]
        if have < need.slots:
            return False
    return True


def worst_case(problem, used):
    """Exact lowest battery level at each slot start, given Wh used per slot from now."""
    level, path = [problem.soc] * (problem.gamma + 1), [problem.soc]
    for i, wh in enumerate(used):
        t = problem.now + i
        level = [
            min(problem.cap, (min(level[k] + problem.hi[t], level[k - 1] + problem.lo[t])
                              if k else level[0] + problem.hi[t]) - wh)
            for k in range(problem.gamma + 1)
        ]
        path.append(level[-1])
    return path


def check(problem: Problem, plan: Plan) -> Report:
    total, now, bad = len(problem.hi), problem.now, []
    ids = [d.id for d in problem.loads]
    shaped = (len(set(ids)) == len(ids) and len(set(plan.admitted)) == len(plan.admitted)
              and set(plan.x) == set(ids) and set(plan.admitted) <= set(ids)
              and all(len(row) == total and set(row) <= {0, 1} for row in plan.x.values()))
    if not shaped:
        return Report(violations=(Violation(rule="MALFORMED"),))
    watts, outlets, used = [0] * total, [0] * total, [0] * total
    for d in problem.loads:
        row = plan.x[d.id]
        for t in range(now, total):
            if row[t]:
                watts[t] += d.watts
                outlets[t] += 1
                used[t] += battery_wh(d.watts)
                if not d.arrive <= t < d.depart:
                    bad.append(Violation(rule="OUTSIDE_STAY", who=d.id, slot=t, margin=1))
        if tuple(row[:now]) != d.history:
            bad.append(Violation(rule="REWRITES_HISTORY", who=d.id, margin=1))
        if d.id in plan.admitted:
            if not need_met(d, row):
                bad.append(Violation(rule="PROMISE_NOT_MET", who=d.id, margin=1))
        elif any(row[now:]):
            bad.append(Violation(rule="POWER_WITHOUT_PROMISE", who=d.id, margin=1))
    for t in range(now, total):
        if watts[t] > problem.inverter:
            bad.append(Violation(rule="INVERTER_OVERLOAD", slot=t, margin=watts[t] - problem.inverter))
        if outlets[t] > problem.outlets:
            bad.append(Violation(rule="TOO_MANY_OUTLETS", slot=t, margin=outlets[t] - problem.outlets))
    worst = worst_case(problem, used[now:])
    normal, level = [problem.soc], problem.soc
    for t in range(now, total):
        level = min(problem.cap, level + problem.hi[t] - used[t])
        normal.append(level)
    for i, level in enumerate(worst):
        if level < problem.reserve:
            bad.append(Violation(rule="BELOW_RESERVE", slot=now + i, margin=problem.reserve - level))
            break
    return Report(
        violations=tuple(bad), normal=tuple(normal), worst=tuple(worst),
        slack={"battery_wh": min(worst) - problem.reserve,
               "inverter_w": problem.inverter - max(watts[now:], default=0),
               "outlets": problem.outlets - max(outlets[now:], default=0)},
    )
