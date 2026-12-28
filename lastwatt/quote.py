"""Smallest charged portable battery that serves every critical and essential need.

Adding a charged battery lifts capacity and level by the same amount, so every point of every
battery curve moves up by exactly that amount and a plan that worked still works. That makes
bisection valid. Comfort loads are left out because they never compete with a vital one.
"""
from .contracts import Problem
from .planner import PlannerError, solve

STEP, CEILING = 100, 20_000


def with_battery(p: Problem, wh: int) -> Problem:
    return p.model_copy(update={"cap": p.cap + wh, "soc": p.soc + wh})


def feasible(p: Problem, wh: int, want) -> bool:
    try:
        solve(with_battery(p, wh), limit=1.0, must_admit=want)
        return True
    except PlannerError:
        return False


def quote(p: Problem, promised=()) -> dict:
    """{wh, served, beyond_help}. beyond_help: refused even with 20 kWh more, for example because
    the inverter is full or the stay is too short. If the solver runs out of time on one size, that
    size counts as too small, so the answer can be larger than needed but never too small."""
    p = p.model_copy(update={"loads": tuple(d for d in p.loads if d.tier <= 2)})
    vital = [d.id for d in p.loads]
    want = [i for i in vital if i in solve(with_battery(p, CEILING), promised, polish=False).admitted]
    p = p.model_copy(update={"loads": tuple(d for d in p.loads if d.id in want)})
    lo, hi = -1, CEILING // STEP
    while hi - lo > 1:                        # more battery never hurts, so bisection is valid
        mid = (lo + hi) // 2
        lo, hi = (lo, mid) if feasible(p, mid * STEP, want) else (mid, hi)
    return {"wh": hi * STEP, "served": want, "beyond_help": [i for i in vital if i not in want]}
