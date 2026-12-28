"""Checker, planner, greedy planner and quote, tested against brute force on random cases."""
import ast
import itertools
import os
import random
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

from lastwatt import checker, planner
from lastwatt.checker import battery_wh, check, need_met, worst_case
from lastwatt.contracts import SLOTS, Block, Cycle, Load, Plan, Problem, Total, Violation
from lastwatt.fallback import greedy
from lastwatt.planner import PlannerError, draw_wh, solve, weights
from lastwatt.quote import quote, with_battery
from lastwatt.scenario import CATALOG, GRACE, PEOPLE, hub

ROOT = Path(__file__).resolve().parent.parent
HUB = {k: tuple(v) if isinstance(v, list) else v for k, v in hub().items() if k != "hub"}


# ---- builders ------------------------------------------------------------------------
def load(id, tier=1, watts=90, arrive=0, depart=6, need=None, history=()):
    return Load(id=id, tier=tier, watts=watts, arrive=arrive, depart=depart,
                need=need or Total(slots=2), history=tuple(history))


def problem(*loads, total=6, **change):
    base = dict(now=0, cap=1000, reserve=100, inverter=1000, outlets=8, soc=1000, gamma=0,
                hi=(0,) * total, lo=(0,) * total)
    return Problem(**(base | change), loads=loads)


def library(people=PEOPLE):
    return Problem(now=0, **HUB, loads=tuple(
        Load(id=f"p{i:02d}", history=(), **{k: q[k] for k in ("tier", "watts", "arrive", "depart", "need")})
        for i, q in enumerate(people)))


def random_need(r, stay):
    kind = r.choice(("block", "total", "cycle") if stay >= 2 else ("block", "total"))
    if kind == "cycle":
        every = r.randint(2, stay)
        return Cycle(slots=r.randint(1, every - 1), every=every)
    return (Block if kind == "block" else Total)(slots=r.randint(1, stay))


def random_small(r, total=6, most=4):
    """A tight little night, sometimes already under way, with arbitrary power so far."""
    now, loads = r.choice((0, 0, 1, 2, 3, total)), []
    for i in range(r.randint(1, most)):
        arrive = r.randrange(total)
        depart = r.randint(arrive + 1, total)
        history = [int(arrive <= t < depart and r.random() < .6) for t in range(now)]
        loads.append(load(f"d{i}", r.choice((1, 1, 2, 3)), r.choice((90, 180, 200, 333)), arrive, depart,
                          random_need(r, depart - arrive), history))
    hi = [r.choice((0, 60, 150)) for _ in range(total)]
    cap = r.randint(250, 700)
    return problem(*loads, total=total, now=now, cap=cap, soc=r.randint(100, cap),
                   inverter=r.choice((290, 380, 513, 1000)), outlets=r.randint(1, 3),
                   gamma=r.randint(0, 3), hi=tuple(hi), lo=tuple(h // 3 for h in hi))


def random_people(r, n):
    out = []
    for _ in range(n):
        c, arrive = r.choice(CATALOG), r.randrange(20)
        out.append({"tier": c["tier"], "watts": int(c["watts"] * r.uniform(.6, 1.5)), "arrive": arrive,
                    "depart": min(SLOTS, arrive + c["stay_slots"] + r.randrange(6)), "need": c["need"]})
    return out


def met_ids(p, rows):
    return {d.id for d in p.loads if need_met(d, rows[d.id])}


def follow(p, plan, slots, r):
    """Live through `slots` slots of a plan while clouds that the forecast allows really happen."""
    soc, gamma, end = p.soc, p.gamma, min(len(p.hi), p.now + slots)
    for t in range(p.now, end):
        cloudy = gamma > 0 and p.lo[t] < p.hi[t] and r.random() < .5
        gamma -= cloudy
        used = sum(battery_wh(d.watts) for d in p.loads if plan.x[d.id][t])
        soc = min(p.cap, soc + (p.lo if cloudy else p.hi)[t] - used)
    return p.model_copy(update={"now": end, "soc": soc, "gamma": gamma, "loads": tuple(
        d.model_copy(update={"history": plan.x[d.id][:end]}) for d in p.loads)})


# ---- the worst case is exact ---------------------------------------------------------
def test_worst_case_equals_every_cloud_pattern():
    r = random.Random(1)
    for _ in range(4000):
        n, now = r.randint(1, 7), r.randint(0, 2)
        hi = [r.randint(0, 300) for _ in range(now + n)]
        lo = [r.randint(0, h) for h in hi]
        cap = r.randint(200, 900)
        p = problem(total=now + n, now=now, cap=cap, soc=r.randint(0, cap), gamma=r.randint(0, n),
                    hi=tuple(hi), lo=tuple(lo))
        used = [r.randint(0, 300) for _ in range(n)]
        lowest = [p.soc] + [10**9] * n
        for pattern in itertools.product((0, 1), repeat=n):
            if sum(pattern) > p.gamma:
                continue
            level = p.soc
            for i, cloudy in enumerate(pattern):
                level = min(cap, level + (lo if cloudy else hi)[now + i] - used[i])
                lowest[i + 1] = min(lowest[i + 1], level)
        assert worst_case(p, used) == lowest


# ---- the planner is optimal and safe -------------------------------------------------
def lean_rows(p, d):
    """Every timetable that meets the need and stops meeting it if any future slot is removed."""
    free = [t for t in range(p.now, len(p.hi)) if d.arrive <= t < d.depart]
    good = set()
    for bits in itertools.product((0, 1), repeat=len(free)):
        row = list(d.history) + [0] * (len(p.hi) - p.now)
        for t, b in zip(free, bits):
            row[t] = b
        if need_met(d, row):
            good.add(tuple(row))
    return [row for row in good if not any(
        row[t] and row[:t] + (0,) + row[t + 1:] in good for t in free)]


def servable(p, group):
    """Exhaustive search: can this group be served together?"""
    def place(i, watts, count, used):
        if i == len(group):
            return min(worst_case(p, used[p.now:])) >= p.reserve
        for row in options[group[i].id]:
            w = [a + group[i].watts * b for a, b in zip(watts, row)]
            c = [a + b for a, b in zip(count, row)]
            if max(w[p.now:], default=0) <= p.inverter and max(c[p.now:], default=0) <= p.outlets and place(
                    i + 1, w, c, [a + battery_wh(group[i].watts) * b for a, b in zip(used, row)]):
                return True
        return False
    options = {d.id: lean_rows(p, d) for d in group}
    zero = [0] * len(p.hi)
    return place(0, zero, zero, zero)


def rank(p, promised, ids):
    """People served per class, most important class first. Tuples compare in strict priority."""
    return tuple(sum(d.tier == tier and (d.id in promised) == kept for d in p.loads if d.id in ids)
                 for tier in (1, 2, 3) for kept in (True, False))


def test_admission_matches_exhaustive_search():
    r, refused = random.Random(2), 0
    for _ in range(1000):
        p = random_small(r)
        promised = tuple(d.id for d in p.loads if r.random() < .3)
        plan = solve(p, promised, polish=False)
        assert plan.optimal and check(p, plan).safe
        groups = sorted((g for n in range(len(p.loads) + 1) for g in itertools.combinations(p.loads, n)),
                        key=lambda g: rank(p, promised, {d.id for d in g}), reverse=True)
        best = next(g for g in groups if servable(p, g))
        assert rank(p, promised, plan.admitted) == rank(p, promised, {d.id for d in best})
        refused += len(best) < len(p.loads)
    assert refused > 300          # the cases are tight enough to mean something


def test_every_plan_passes_the_checker_on_small_nights():
    r = random.Random(3)
    for _ in range(1000):
        p = random_small(r)
        for plan in (solve(p), greedy(p)):
            assert check(p, plan).safe
            assert met_ids(p, {d.id: d.history + (0,) * (len(p.hi) - p.now) for d in p.loads}) <= set(plan.admitted)


def test_replanning_during_the_night():
    """Follow a plan, let things change, plan again. An undisturbed plan must stay safe all night."""
    r = random.Random(4)
    for round in range(24):
        p = library(random_people(r, r.randint(6, 14)))
        for _ in range(3):
            plan = (solve if round % 3 else greedy)(p)
            assert check(p, plan).safe
            p = follow(p, plan, r.randint(3, 18), r)
            assert check(p, plan).safe
            again = solve(p, plan.admitted)
            assert rank(p, plan.admitted, again.admitted) >= rank(p, plan.admitted, plan.admitted)
            if r.random() < .7 and p.now < SLOTS:
                victim = r.randrange(len(p.loads))
                loss = r.choice((0, 2000))
                p = p.model_copy(update={
                    "cap": p.cap - loss, "soc": max(p.reserve, min(p.soc, p.cap - loss)),
                    "gamma": r.randint(0, SLOTS - p.now),
                    "loads": tuple(d.model_copy(update={"watts": d.watts * 5 // 4}) if i == victim else d
                                   for i, d in enumerate(p.loads))})
            for plan in (solve(p, plan.admitted), greedy(p, plan.admitted)):
                assert check(p, plan).safe


def test_planner_never_ranks_below_greedy_when_cut_short():
    p = library(random_people(random.Random(5), 40))
    try:
        plan = solve(p, limit=0.3)
    except PlannerError:
        return                    # an honest "no answer" is allowed; the caller then uses greedy
    assert check(p, plan).safe
    assert rank(p, (), plan.admitted) >= rank(p, (), greedy(p).admitted)


# ---- edges ---------------------------------------------------------------------------
@pytest.mark.parametrize("make", [solve, greedy])
def test_part_served_needs(make):
    """Four slots into the night: what already happened counts, and only the rest is owed."""
    p = problem(load("running", need=Block(slots=5), depart=8, history=(0, 0, 1, 1)),
                load("ran", need=Block(slots=2), depart=8, history=(1, 1, 0, 0)),
                load("part", need=Total(slots=3), depart=8, history=(1, 0, 0, 1)),
                load("fridge", need=Cycle(slots=1, every=4), depart=8, history=(1, 0, 0, 0)),
                load("gone", need=Total(slots=1), depart=3, history=(0, 1, 0, 0)),
                load("missed", need=Total(slots=2), depart=3, history=(0, 1, 0, 0)),
                load("late", need=Block(slots=5), depart=8, history=(0, 0, 0, 0)),
                total=8, now=4)
    plan = make(p)
    assert check(p, plan).safe
    assert set(plan.admitted) == {"running", "ran", "part", "fridge", "gone"}
    assert plan.x["running"][4:] == (1, 1, 1, 0)
    assert sum(plan.x["ran"][4:]) == sum(plan.x["gone"][4:]) == 0
    assert sum(plan.x["part"][4:]) == 1
    assert plan.x["fridge"][4] == 1


@pytest.mark.parametrize("make", [solve, greedy])
def test_end_of_night_and_empty_hub(make):
    done = load("done", need=Total(slots=1), history=(1, 0, 0, 0, 0, 0))
    failed = load("failed", need=Total(slots=1), history=(0,) * 6)
    p = problem(done, failed, now=6)
    plan = make(p)
    assert plan.admitted == ("done",) and check(p, plan).safe
    assert check(p, plan).normal == check(p, plan).worst == (1000,)
    assert make(problem()).admitted == () and check(problem(), make(problem())).safe


def test_battery_already_below_reserve():
    p = problem(load("a"), soc=99)
    with pytest.raises(PlannerError):
        solve(p)
    assert [v.rule for v in check(p, greedy(p)).violations] == ["BELOW_RESERVE"]
    assert quote(p) == {"wh": 200, "served": ["a"], "beyond_help": []}


def test_need_met_reads_only_the_stay():
    assert need_met(load("a", arrive=1, depart=5, need=Block(slots=3)), (1, 1, 1, 1, 0, 0))
    assert not need_met(load("a", arrive=1, depart=5, need=Block(slots=4)), (1, 1, 1, 1, 0, 0))
    assert not need_met(load("a", arrive=2, depart=5, need=Total(slots=1)), (1, 1, 0, 0, 0, 1))
    assert not need_met(load("a", need=Cycle(slots=1, every=3)), (1, 0, 0, 0, 1, 0))
    assert need_met(load("a", need=Cycle(slots=1, every=3)), (0, 0, 1, 0, 0, 1))


def test_draw_functions_agree():
    for watts in range(1, 5001):
        assert draw_wh(watts) == battery_wh(watts)
        assert 0 <= battery_wh(watts) * 9 - watts * 5 < 9      # true value, rounded up


# ---- priorities ----------------------------------------------------------------------
def test_a_critical_need_is_never_traded():
    """One critical need uses all the energy that ten essential and ten comfort needs could share."""
    big = load("critical", 1, 900, need=Total(slots=1))
    small = [load(f"e{i}", 2, 90, need=Total(slots=1)) for i in range(10)]
    small += [load(f"c{i}", 3, 90, need=Total(slots=1)) for i in range(10)]
    p = problem(*small, big, soc=600, cap=600)
    assert solve(p).admitted == ("critical",)
    assert len(solve(p.model_copy(update={"loads": tuple(small)})).admitted) == 10


def test_people_already_promised_come_first_within_a_tier():
    p = problem(load("old", 2, 900, need=Total(slots=1)),
                *(load(f"new{i}", 2, 90, need=Total(slots=1)) for i in range(5)), soc=600, cap=600)
    assert solve(p, promised=("old",)).admitted == ("old",)
    assert len(solve(p).admitted) == 5


def test_weights_are_strict_and_bounded():
    loads = [load(f"{tier}{i}", tier) for tier in (1, 2, 3) for i in range(20)]
    p, promised = problem(*loads), {d.id for d in loads if d.id.endswith(("1", "2"))}
    w = weights(p, promised)
    order = sorted(set(w.values()))
    for value in order:
        assert sum(v for v in w.values() if v < value) < value
    assert len(order) == 6 and sum(w.values()) < planner.LARGEST_WEIGHT
    crowd = [load(f"{tier}{i}", tier) for tier in (1, 2, 3) for i in range(1000)]
    with pytest.raises(PlannerError, match="too many"):
        weights(problem(*crowd), {d.id for d in crowd[::2]})


# ---- repeatability and speed ---------------------------------------------------------
def test_same_input_same_plan_in_this_and_another_process():
    p = library(random_people(random.Random(6), 14))
    first = solve(p, ("p01", "p04"))
    assert solve(p, ("p04", "p01")) == first
    code = ("import sys; from lastwatt.contracts import Problem; from lastwatt.planner import solve; "
            "print(solve(Problem.model_validate_json(sys.stdin.read()), {'p01', 'p04'}).model_dump_json())")
    out = subprocess.run([sys.executable, "-c", code], input=p.model_dump_json(), text=True, cwd=ROOT,
                         capture_output=True, check=True, env=os.environ | {"PYTHONHASHSEED": "5"})
    assert Plan.model_validate_json(out.stdout) == first


def test_sample_night_is_solved_to_optimality_quickly():
    p = library()
    start = time.process_time()   # processor time, so a busy machine does not matter
    plan = solve(p)
    assert time.process_time() - start < 1
    assert len(p.loads) == 11 and plan.optimal and check(p, plan).safe
    assert {d.id for d in p.loads if d.tier <= 2} <= set(plan.admitted)


# ---- quote ---------------------------------------------------------------------------
def test_quote_is_tight():
    r, bought = random.Random(7), 0
    nights = [library(PEOPLE + [GRACE])] + [library(random_people(r, 9)).model_copy(update={"soc": 6000}) for _ in range(5)]
    for p in nights:
        q = quote(p)
        vital = {d.id for d in p.loads if d.tier <= 2}
        assert set(q["served"]) | set(q["beyond_help"]) == vital
        assert set(q["served"]) <= set(solve(with_battery(p, q["wh"]), polish=False).admitted)
        if q["wh"]:
            bought += 1
            with pytest.raises(PlannerError, match="INFEASIBLE"):
                solve(with_battery(p, q["wh"] - 100), must_admit=q["served"])
    assert bought >= 4


def test_quote_reports_needs_beyond_help():
    p = problem(load("huge", 1, 4000), load("ok", 2), load("comfort", 3, 4000))
    assert quote(p) == {"wh": 0, "served": ["ok"], "beyond_help": ["huge"]}


# ---- the checker catches every kind of bad plan --------------------------------------
BASE = problem(load("run", watts=180, arrive=1, need=Block(slots=3), history=(0, 1)),
               load("sum", watts=90, need=Total(slots=2), history=(1, 0)),
               load("no", watts=90, need=Total(slots=6), history=(0, 0)), now=2, soc=450)
GOOD = {"run": (0, 1, 1, 1, 0, 0), "sum": (1, 0, 0, 0, 1, 0), "no": (0,) * 6}


def verdict(p=BASE, admitted=("run", "sum"), **rows):
    return check(p, Plan(admitted=admitted, x=GOOD | rows, engine="greedy")).violations


def test_good_plan_passes():
    assert verdict() == ()
    r = check(BASE, Plan(admitted=("run", "sum"), x=GOOD, engine="greedy"))
    assert r.worst == r.normal == (450, 350, 250, 200, 200)
    assert r.slack == {"battery_wh": 100, "inverter_w": 820, "outlets": 7}


@pytest.mark.parametrize("found, expected", [
    (lambda: verdict(run=(0, 1, 1, 0, 1, 0)), Violation(rule="PROMISE_NOT_MET", who="run", margin=1)),
    (lambda: verdict(sum=(1, 0, 0, 0, 0, 0)), Violation(rule="PROMISE_NOT_MET", who="sum", margin=1)),
    (lambda: verdict(sum=(0, 0, 0, 1, 1, 0)), Violation(rule="REWRITES_HISTORY", who="sum", margin=1)),
    (lambda: verdict(no=(0, 0, 0, 0, 0, 1)), Violation(rule="POWER_WITHOUT_PROMISE", who="no", margin=1)),
    (lambda: verdict(BASE.model_copy(update={"inverter": 170})),
     Violation(rule="INVERTER_OVERLOAD", slot=2, margin=10)),
    (lambda: verdict(BASE.model_copy(update={"outlets": 0})), Violation(rule="TOO_MANY_OUTLETS", slot=2, margin=1)),
    (lambda: verdict(BASE.model_copy(update={"reserve": 201})), Violation(rule="BELOW_RESERVE", slot=5, margin=1)),
    (lambda: verdict(BASE.model_copy(update={"loads": (BASE.loads[0].model_copy(update={"depart": 4}),
                                                       BASE.loads[1], BASE.loads[2])}), run=(0, 1, 1, 1, 1, 0)),
     Violation(rule="OUTSIDE_STAY", who="run", slot=4, margin=1)),
])
def test_each_rule_fires(found, expected):
    assert found()[0] == expected


@pytest.mark.parametrize("bad", [
    lambda: verdict(run=(0, 1, 1)), lambda: verdict(run=(0, 1, 2, 1, 0, 0)), lambda: verdict(stranger=(0,) * 6),
    lambda: verdict(admitted=("stranger",)), lambda: verdict(admitted=("run", "sum", "sum")),
    lambda: check(BASE, Plan(admitted=(), x={}, engine="greedy")).violations,
])
def test_malformed_plans(bad):
    assert bad() == (Violation(rule="MALFORMED"),)


def test_checker_shares_no_code_with_the_planners():
    tree = ast.parse(Path(checker.__file__).read_text(encoding="utf-8"))
    imports = [n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))]
    assert [n.module for n in imports] == ["contracts"]


def reference(p, plan):
    """A second checker, written the slow and obvious way."""
    total, future, rules, uses = len(p.hi), range(p.now, len(p.hi)), set(), []
    for d in p.loads:
        row, n = plan.x[d.id], d.need.slots
        inside = [t for t in range(total) if row[t] and d.arrive <= t < d.depart]
        if d.need.kind == "total":
            met = len(inside) >= n
        elif d.need.kind == "block":
            met = any(set(range(s, s + n)) <= set(inside) for s in range(total))
        else:
            met = all(len(set(range(s, s + d.need.every)) & set(inside)) >= n
                      for s in range(d.arrive, d.depart - d.need.every + 1))
        if d.id in plan.admitted and not met:
            rules.add(("PROMISE_NOT_MET", d.id, None))
        if d.id not in plan.admitted and any(row[t] for t in future):
            rules.add(("POWER_WITHOUT_PROMISE", d.id, None))
        if any(row[t] != d.history[t] for t in range(p.now)):
            rules.add(("REWRITES_HISTORY", d.id, None))
        rules |= {("OUTSIDE_STAY", d.id, t) for t in future if row[t] and t not in inside}
    for t in future:
        on = [d.watts for d in p.loads if plan.x[d.id][t]]
        uses.append(sum(-(-w * 5 // 9) for w in on))
        if sum(on) > p.inverter:
            rules.add(("INVERTER_OVERLOAD", None, t))
        if len(on) > p.outlets:
            rules.add(("TOO_MANY_OUTLETS", None, t))
    lowest = [p.soc] + [10**9] * len(uses)
    for k in range(min(p.gamma, len(uses)) + 1):
        for cloudy in itertools.combinations(future, k):
            level = p.soc
            for i, t in enumerate(future):
                level = min(p.cap, level + (p.lo if t in cloudy else p.hi)[t] - uses[i])
                lowest[i + 1] = min(lowest[i + 1], level)
    broken = [p.now + i for i, level in enumerate(lowest) if level < p.reserve]
    if broken:
        rules.add(("BELOW_RESERVE", None, broken[0]))
    return rules, tuple(lowest)


def corpus(count):
    """Random problems with plans that are safe, slightly wrong or badly wrong."""
    r, out = random.Random(8), []
    for _ in range(count):
        p = random_small(r)
        plan = greedy(p)
        rows, admitted = {i: list(row) for i, row in plan.x.items()}, set(plan.admitted)
        for _ in range(r.choice((0, 1, 1, 2, 5))):
            row = rows[r.choice(p.loads).id]
            t = r.randrange(len(row))
            row[t] = 1 - row[t]
        if r.random() < .3:
            admitted ^= {r.choice(p.loads).id}
        plan = Plan(admitted=tuple(sorted(admitted)), x=rows, engine="greedy")
        if r.random() < .5:       # put the reserve exactly on, or just above, the lowest point
            p = p.model_copy(update={"reserve": max(0, min(reference(p, plan)[1]) + r.choice((0, 1)))})
        out.append((p, plan, *reference(p, plan)))
    return out


def agrees(check, cases):
    for p, plan, rules, lowest in cases:
        report = check(p, plan)
        if {(v.rule, v.who, v.slot) for v in report.violations} != rules or report.worst != lowest:
            return False
    return True


MUTANTS = [
    ("(watts * 5 + 8) // 9", "watts * 5 // 9"),
    ("return sum(stay) >= need.slots", "return sum(stay) > need.slots"),
    ("return best >= need.slots", "return best >= need.slots - 1"),
    ("run + 1 if on else 0", "run + on"),
    ("range(width, len(stay))", "range(width, len(stay) - 1)"),
    ("row[load.arrive:load.depart]", "row"),
    ("have += stay[i] - stay[i - width]", "have += stay[i]"),
    ("level[k - 1] + problem.lo[t]", "level[k - 1] + problem.hi[t]"),
    ("level[k - 1] + problem.lo[t]", "level[k] + problem.lo[t]"),
    ("path.append(level[-1])", "path.append(level[0])"),
    ("min(problem.cap, (min(", "min(10**9, (min("),
    ("if not d.arrive <= t < d.depart", "if not d.arrive <= t <= d.depart"),
    ("if tuple(row[:now]) != d.history", "if False"),
    ("elif any(row[now:])", "elif False"),
    ("elif any(row[now:])", "elif any(row)"),
    ("if watts[t] > problem.inverter", "if watts[t] >= problem.inverter"),
    ("if outlets[t] > problem.outlets", "if outlets[t] >= problem.outlets"),
    ("if level < problem.reserve", "if level <= problem.reserve"),
    ("if level < problem.reserve", "if level < problem.reserve - 1"),
    ("watts[t] += d.watts", "watts[t] = d.watts"),
    ("worst_case(problem, used[now:])", "worst_case(problem, used[:total - now])"),
]


def test_checker_matches_the_reference_and_every_broken_copy_is_caught():
    cases = corpus(2500)
    assert agrees(check, cases)
    seen = {rule for case in cases for rule, _, _ in case[2]}
    assert seen == set(Violation.model_fields["rule"].annotation.__args__) - {"MALFORMED"}
    assert sum(not case[2] for case in cases) > 300
    source = Path(checker.__file__).read_text(encoding="utf-8")
    for old, new in MUTANTS:
        assert source.count(old) == 1, old
        broken = types.ModuleType("lastwatt.broken_checker")
        broken.__package__ = "lastwatt"
        exec(source.replace(old, new), broken.__dict__)
        assert not agrees(broken.check, cases), f"not caught: {old} -> {new}"
