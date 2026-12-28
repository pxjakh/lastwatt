"""Repeatable benchmark: python -m lastwatt.bench --nights 200 --seed 1000

Six policies face the same seeded nights and learn about people only when they arrive. Every need
is judged by checker.need_met on the power that really flowed. Writes docs/benchmark.json and the
results part of docs/BENCHMARK.md. Same seed, same numbers, timings aside.
"""
import argparse
import hashlib
import json
import math
import multiprocessing as mp
import os
import platform
import random
import time
from importlib.metadata import version
from pathlib import Path

from .baselines import play, restarts, step
from .checker import battery_wh, check, need_met
from .contracts import SLOTS, AddRequest, Load, Problem
from .fallback import greedy
from .meters import Meters
from .planner import PlannerError, solve
from . import scenario
from .scenario import CATALOG, clear_sky

ROOT = Path(__file__).resolve().parent.parent
JSON_PATH, PAGE_PATH = ROOT / "docs" / "benchmark.json", ROOT / "docs" / "BENCHMARK.md"
START, END = "<!-- results:start -->", "<!-- results:end -->"
MEASURED = ("planner.py", "checker.py", "fallback.py", "meters.py", "scenario.py", "baselines.py", "bench.py")

GAMMA = 4
POLICIES = {"strip": "Power strip", "panel": "Smart panel",
            "no_heaters": "Power strip, heaters and kettles banned", "greedy": "Greedy, cloud budget 4",
            "nominal": "Solver, no cloud budget", "robust": "LastWatt: solver, cloud budget 4"}
ROLLING = {"greedy": GAMMA, "nominal": 0, "robust": GAMMA}
BANNED_FROM = 1000          # W; the obvious house rule: nothing that makes heat
TIERS = {1: "critical", 2: "essential", 3: "comfort"}
OVERLOADS, GIVE_UP = (10, 20, 50), 3600         # percent; readings before a trial counts as missed


# ---- nights --------------------------------------------------------------------------
def make_night(seed):
    """An invented night: (problem seen from slot 0, sun that really arrives per slot)."""
    g, asks = random.Random(f"night-{seed}"), []

    def add(device, watts, tier, arrive, stay, kind, slots, every=None):
        need = {"kind": kind, "slots": slots} | ({"every": every} if every else {})
        asks.append(AddRequest(label=device, device=device, watts=watts, tier=tier, arrive=arrive,
                               depart=min(SLOTS, arrive + stay), need=need))

    if g.random() < 0.8:
        add("Medicine fridge", 75, 1, g.randint(0, 6), SLOTS, "cycle", 1, 4)
    for _ in range(g.randint(0, 3)):
        n = g.randint(12, 28)
        add("Oxygen concentrator", 300, 1, g.randint(0, SLOTS - n - 2), n + g.randint(2, 6), "block", n)
    for _ in range(g.randint(0, 2)):
        n = g.randint(8, 24)
        add("Infusion pump", 60, 1, g.randint(0, SLOTS - n - 2), n + g.randint(2, 6), "block", n)
    for _ in range(g.randint(1, 4)):
        add("CPAP", 40, 2, g.randint(6, 14), g.randint(18, 26), "block", 16)
    for _ in range(g.randint(0, 3)):
        add("Wheelchair charger", 200, 2, g.randint(0, 30), g.randint(14, 26), "total", 10)
    for _ in range(g.randint(1, 3)):
        add("Phone table", 120, 3, g.randint(0, 30), g.randint(12, 30), "total", 6)
    for _ in range(g.randint(0, 2)):
        add("Kettle or soup warmer", 1000, 3, g.randint(0, 38), 8, "total", 3)
    if g.random() < 0.6:
        add("Space heater", 1500, 3, g.randint(0, 20), 26, "total", g.randint(4, 12))

    asks.sort(key=lambda a: a.arrive)
    loads = tuple(Load(id=f"p{i:02d}", tier=a.tier, watts=a.watts, arrive=a.arrive, depart=a.depart,
                       need=a.need, history=()) for i, a in enumerate(asks))
    sky, cap = clear_sky(g.uniform(1, 4)), 13500
    hi, lo = tuple(int(0.90 * w) for w in sky), tuple(int(0.25 * w) for w in sky)
    problem = Problem(now=0, cap=cap, reserve=1350, inverter=3000, outlets=8, soc=int(g.uniform(0.45, 1) * cap),
                      hi=hi, lo=lo, gamma=GAMMA, loads=loads)

    day = [t for t in range(SLOTS) if lo[t] < hi[t]]
    count = g.randint(0, GAMMA) if g.random() < 0.7 else g.randint(GAMMA + 1, 10)
    if g.random() < 0.5:                         # one long front, or scattered clouds
        first = g.randint(0, len(day) - count)
        cloudy = set(day[first:first + count])
    else:
        cloudy = set(g.sample(day, count))
    return problem, [lo[t] if t in cloudy else hi[t] for t in range(SLOTS)]


# ---- one policy, one night -----------------------------------------------------------
def make_plan(policy, problem, promised, log):
    """Solver, then checker, then greedy, then checker, as in the live system."""
    if policy != "greedy":
        began = time.perf_counter()
        try:
            plan = solve(problem, promised)
        except PlannerError:
            plan = None
        log["ms"].append(1000 * (time.perf_counter() - began))
        log["optimal"] += bool(plan and plan.optimal)
        if plan and check(problem, plan).safe:
            return plan
        log["rejected"] += plan is not None
        log["fallbacks"] += 1
    began = time.perf_counter()
    plan = greedy(problem, promised)
    if policy == "greedy":
        log["ms"].append(1000 * (time.perf_counter() - began))
    if check(problem, plan).safe:
        return plan
    log["rejected"] += 1
    return None


def roll(night, sun, policy):
    """Replan on every arrival and whenever the published plan stops passing the checker."""
    log = {"ms": [], "optimal": 0, "rejected": 0, "fallbacks": 0}
    rows, known, published = {}, [], None
    promised, ever, broken = set(), set(), {}
    level, budget, dark, dark_at, curve = night.soc, ROLLING[policy], False, None, []
    for t in range(SLOTS):
        curve.append(level)
        came = [d for d in night.loads if d.arrive == t]
        known += came
        rows.update({d.id: [0] * t for d in came})
        problem = night.model_copy(update={
            "now": t, "soc": level, "gamma": min(budget, SLOTS - t),
            "loads": tuple(d.model_copy(update={"history": tuple(rows[d.id])}) for d in known)})
        if published:
            tail = {d.id: published.x.get(d.id, (0,) * SLOTS)[t:] for d in known}
            published = published.model_copy(update={"x": {i: tuple(rows[i]) + tail[i] for i in tail}})
        still_safe = published is None or check(problem, published).safe
        if came or not still_safe:
            plan = make_plan(policy, problem, tuple(sorted(promised)), log)
            if plan:
                for d in known:
                    finished = need_met(d, rows[d.id] + [0] * (SLOTS - t))
                    if d.id in promised - set(plan.admitted) and not finished:
                        broken.setdefault(d.id, "arrival" if still_safe else "weather")
                published, promised = plan, set(plan.admitted)
                ever |= promised
        if dark and restarts(level, night.reserve, night.cap):
            dark = False
        on = [d for d in known if published and published.x[d.id][t] and not dark]
        level, cut = step(level, sun[t], sum(battery_wh(d.watts) for d in on), night.reserve, night.cap)
        if cut:
            dark, dark_at, on = True, t if dark_at is None else dark_at, []
        for d in known:
            rows[d.id].append(int(d in on))
        if sun[t] < night.hi[t]:
            budget = max(0, budget - 1)
    for d in known:
        if d.id in ever and not need_met(d, rows[d.id]):
            broken.setdefault(d.id, "weather")
    return rows, curve + [level], dark_at, ever, broken, log


def run_night(seed):
    night, sun = make_night(seed)
    clouds = sum(sun[t] < night.hi[t] for t in range(SLOTS))
    out = {"seed": seed, "over_budget": clouds > GAMMA, "needs": tally(night.loads), "policies": {}}
    for policy in POLICIES:
        if policy in ROLLING:
            rows, _, dark_at, ever, broken, log = roll(night, sun, policy)
        else:
            ban = policy == "no_heaters"
            allowed = [d for d in night.loads if not (ban and d.watts >= BANNED_FROM)]
            rows, _, dark_at = play(night.model_copy(update={"loads": tuple(allowed)}), sun, (),
                                    "strip" if ban else policy)
            rows = {d.id: [0] * SLOTS for d in night.loads} | rows
            ever, broken, log = {d.id for d in allowed}, {}, None
        met = [d for d in night.loads if need_met(d, rows[d.id])]
        # Without a planner nobody hears an upfront no, so every failure there is a surprise.
        surprise = [d for d in night.loads if d.id in ever and d not in met]
        out["policies"][policy] = {
            "met": tally(met), "surprise": tally(surprise), "blackout": dark_at is not None, "log": log,
            "broken": {why: tally(d for d in night.loads if broken.get(d.id) == why)
                       for why in ("arrival", "weather")}}
    out["static"] = static_gap(night)
    return out


def tally(loads):
    tiers = [d.tier for d in loads]
    return [tiers.count(t) for t in TIERS]


def static_gap(night):
    """Greedy and solver on one identical problem: everyone booked in advance."""
    a = greedy(night)
    b = solve(night, polish=False)
    pick = lambda plan: tally(d for d in night.loads if d.id in plan.admitted)
    return {"greedy": pick(a), "solver": pick(b), "optimal": b.optimal,
            "rejected": sum(not check(night, p).safe for p in (a, b))}


# ---- meters --------------------------------------------------------------------------
def meter_job(job):
    """Seeded readings, one a second, for one catalogue device."""
    kind, device, amount, count = job
    watts, g = CATALOG[device]["watts"], random.Random(f"meter-{job}")
    noise = 3 + 0.05 * watts
    if kind == "healthy":                        # amount: noise multiplier, count: hours
        meters, alarms = Meters(), 0
        meters.sync({1: watts})
        for i in range(int(count * 3600)):
            if meters.read(1, i, max(0.0, g.gauss(watts, amount * noise)), float(i)):
                alarms += 1
                meters = Meters()
                meters.sync({1: watts})
        return alarms
    delays = []                                  # amount: overload percent, count: trials
    while len(delays) < count:
        meters = Meters()
        meters.sync({1: watts})
        early = any([meters.read(1, i, max(0.0, g.gauss(watts, noise)), float(i)) for i in range(60)])
        if early:
            continue
        true = watts * (1 + amount / 100)
        delays.append(next((i + 1 for i in range(GIVE_UP)
                            if meters.read(1, 60 + i, max(0.0, g.gauss(true, noise)), 60.0 + i)), None))
    return delays


def meter_jobs(hours, trials):
    n = len(CATALOG)
    return ([("healthy", d, 1.0, hours / n) for d in range(n)]
            + [("healthy", d, 1.5, hours / 10 / n) for d in range(n)]
            + [("overload", d, pct, trials) for pct in OVERLOADS for d in range(n)])


def poisson_upper(k):
    """Upper end of the exact two-sided 95% interval for a count of k."""
    lo, hi = float(k), k + 10 + 10 * math.sqrt(k + 1)
    for _ in range(60):
        mid = (lo + hi) / 2
        below = sum(math.exp(i * math.log(mid) - mid - math.lgamma(i + 1)) for i in range(k + 1))
        lo, hi = (mid, hi) if below > 0.025 else (lo, mid)
    return hi


def meter_summary(jobs, answers, trials):
    out = {"readings_per_second": 1, "noise": "Gaussian, 3 W + 5% of the declared draw"}
    for name, scale in (("healthy", 1.0), ("noisier", 1.5)):
        picked = [(j, a) for j, a in zip(jobs, answers) if j[0] == "healthy" and j[2] == scale]
        hours, alarms = sum(j[3] for j, _ in picked), sum(a for _, a in picked)
        out[name] = {"noise_scale": scale, "device_hours": hours, "false_alarms": alarms,
                     "per_1000_h": round(1000 * alarms / hours, 2),
                     "upper_95_per_1000_h": round(1000 * poisson_upper(alarms) / hours, 2)}
    out["overload"] = {}
    for pct in OVERLOADS:
        delays = [d for j, a in zip(jobs, answers) if j[0] == "overload" and j[2] == pct for d in a]
        found = sorted(d for d in delays if d is not None)
        out["overload"][str(pct)] = {"trials": len(delays), "missed": len(delays) - len(found),
                                     **spread(found, 0)}
    return out


# ---- statistics ----------------------------------------------------------------------
def spread(values, digits=1):
    v = sorted(values)
    if not v:
        return {"p50": None, "p95": None, "max": None}
    at = lambda q: round(v[min(len(v) - 1, math.ceil(q * len(v)) - 1)], digits)
    return {"p50": at(0.5), "p95": at(0.95), "max": round(v[-1], digits)}


def paired(diffs, seed):
    """Mean difference per night, bootstrap 95% interval over nights, and win/tie/loss counts."""
    g, n = random.Random(f"bootstrap-{seed}"), len(diffs)
    means = sorted(sum(g.choices(diffs, k=n)) / n for _ in range(4000))
    return {"mean": round(sum(diffs) / n, 3), "low": round(means[100], 3), "high": round(means[3899], 3),
            "more": sum(d > 0 for d in diffs), "same": sum(d == 0 for d in diffs),
            "fewer": sum(d < 0 for d in diffs)}


def add_up(vectors):
    return [sum(c) for c in zip(*vectors)] or [0, 0, 0]


def summarise(nights, seed):
    out = {"needs": add_up(n["needs"] for n in nights), "over_budget_nights": sum(n["over_budget"] for n in nights),
           "policies": {}, "timing_ms": {}, "paired": {}}
    for policy in POLICIES:
        rows = [n["policies"][policy] for n in nights]
        entry = {"met": add_up(r["met"] for r in rows), "failed_without_upfront_no": add_up(r["surprise"] for r in rows),
                 "blackout_nights": sum(r["blackout"] for r in rows)}
        if policy in ROLLING:
            within = [r for r, n in zip(rows, nights) if not n["over_budget"]]
            entry |= {
                "broken": add_up(r["broken"][why] for r in rows for why in ("arrival", "weather")),
                "broken_by_arrival": add_up(r["broken"]["arrival"] for r in rows),
                "broken_by_weather": add_up(r["broken"]["weather"] for r in rows),
                "broken_by_weather_within_budget": add_up(r["broken"]["weather"] for r in within),
                "blackout_nights_within_budget": sum(r["blackout"] for r in within),
                "plans": sum(len(r["log"]["ms"]) for r in rows),
                "rejected_by_checker": sum(r["log"]["rejected"] for r in rows)}
            ms = [v for r in rows for v in r["log"]["ms"]]
            out["timing_ms"][policy] = spread(ms) | {"over_3_s": sum(v > 3000 for v in ms)}
            if policy != "greedy":
                entry |= {"proved_optimal": sum(r["log"]["optimal"] for r in rows),
                          "fallbacks": sum(r["log"]["fallbacks"] for r in rows)}
        out["policies"][policy] = entry
    for other in POLICIES:
        if other != "robust":
            get = lambda n, p, key, i: n["policies"][p][key][i]
            out["paired"][other] = {
                f"{name}_met": paired([get(n, "robust", "met", i) - get(n, other, "met", i) for n in nights], seed)
                for i, name in enumerate(TIERS.values())}
            out["paired"][other]["critical_surprises"] = paired(
                [get(n, "robust", "surprise", 0) - get(n, other, "surprise", 0) for n in nights], seed)
    gaps = [n["static"] for n in nights]
    proved = [s for s in gaps if s["optimal"]]
    out["static"] = {
        "problems": len(gaps), "proved_optimal": len(proved), "rejected_by_checker": sum(s["rejected"] for s in gaps),
        "greedy_admitted": add_up(s["greedy"] for s in proved), "solver_admitted": add_up(s["solver"] for s in proved),
        "greedy_matches": sum(s["greedy"] == s["solver"] for s in proved),
        "greedy_worse": sum(s["greedy"] < s["solver"] for s in proved),       # critical first, then essential
        "greedy_fewer_critical": sum(s["greedy"][0] < s["solver"][0] for s in proved)}
    return out


def digest(results):
    """Fingerprint of everything except timings and where it ran."""
    keep = {k: results[k] for k in ("settings", "results", "meters")}
    keep["settings"] = {k: v for k, v in keep["settings"].items() if k != "workers"}
    keep["results"] = {k: v for k, v in keep["results"].items() if k != "timing_ms"}
    return hashlib.sha256(json.dumps(keep, sort_keys=True).encode()).hexdigest()


def run(nights=200, seed=1000, workers=4, meter_hours=2000, trials=50):
    began, jobs = time.perf_counter(), meter_jobs(meter_hours, trials)
    seeds = range(seed, seed + nights)
    if workers > 1:
        with mp.get_context("spawn").Pool(workers) as pool:
            done = pool.map(run_night, seeds, chunksize=1)
            readings = pool.map(meter_job, jobs, chunksize=1)
    else:
        done, readings = [run_night(s) for s in seeds], [meter_job(j) for j in jobs]
    out = {
        "settings": {"nights": nights, "seed": seed, "gamma": GAMMA, "workers": workers,
                     "meter_hours": meter_hours, "overload_trials_per_device": trials, "banned_from_w": BANNED_FROM},
        "results": summarise(done, seed),
        "meters": meter_summary(jobs, readings, trials),
        "versions": {"python": platform.python_version(), "machine": platform.machine(), "cores": os.cpu_count()}
        | {p: version(p) for p in ("ortools", "pydantic")},
        "sha256": {f: hashlib.sha256((ROOT / "lastwatt" / f).read_bytes()).hexdigest() for f in MEASURED},
        "run_seconds": round(time.perf_counter() - began, 1)}
    return out | {"digest": digest(out)}


# ---- report --------------------------------------------------------------------------
def table(head, rows):
    lines = [head, ["---"] + ["---:"] * (len(head) - 1), *rows]
    return "\n".join("| " + " | ".join(str(c) for c in line) + " |" for line in lines)


def render(r):
    """The results as Markdown. Every figure is read from `r`."""
    res, cfg, m = r["results"], r["settings"], r["meters"]
    needs, pol, st = res["needs"], res["policies"], res["static"]
    share = lambda a, b: f"{a} of {b} ({100 * a / b:.1f}%)" if b else "0 of 0"
    slash = lambda v: " / ".join(map(str, v))
    ci = lambda p: f"{p['mean']:+.2f} ({p['low']:+.2f} to {p['high']:+.2f})"
    main = table(
        ["Policy", "Critical met", "Essential met", "Comfort met", "Critical failed without an upfront no",
         "Blackout nights"],
        [[label, *(share(pol[k]["met"][i], needs[i]) for i in range(3)), pol[k]["failed_without_upfront_no"][0],
          pol[k]["blackout_nights"]] for k, label in POLICIES.items()])
    promises = table(
        ["Policy", "Broken promises", "of which after an arrival", "of which after weather",
         "after weather, clouds within budget", "Plans", "Rejected by the checker"],
        [[POLICIES[k], slash(pol[k]["broken"]), slash(pol[k]["broken_by_arrival"]), slash(pol[k]["broken_by_weather"]),
          slash(pol[k]["broken_by_weather_within_budget"]), pol[k]["plans"], pol[k]["rejected_by_checker"]]
         for k in ROLLING])
    versus = table(
        ["LastWatt minus", "Critical met per night", "nights more / same / fewer", "Essential met per night",
         "Comfort met per night", "Critical failures without an upfront no, per night"],
        [[POLICIES[k], ci(p["critical_met"]), slash([p["critical_met"][w] for w in ("more", "same", "fewer")]),
          ci(p["essential_met"]), ci(p["comfort_met"]), ci(p["critical_surprises"])]
         for k, p in res["paired"].items()])
    times = table(
        ["Policy", "p50 ms", "p95 ms", "max ms", "over 3 s", "Proved optimal"],
        [[POLICIES[k], t["p50"], t["p95"], t["max"], t["over_3_s"],
          share(pol[k]["proved_optimal"], pol[k]["plans"]) if "proved_optimal" in pol[k] else "not applicable"]
         for k, t in res["timing_ms"].items()])
    alarms = table(
        ["Real draw above declared", "Trials", "Missed", "p50 readings", "p95 readings", "max readings"],
        [[f"{pct}%", o["trials"], o["missed"], o["p50"], o["p95"], o["max"]] for pct, o in m["overload"].items()])
    ok, loud = m["healthy"], m["noisier"]
    return f"""{cfg['nights']} nights from seed {cfg['seed']}: {needs[0]} critical, {needs[1]} essential and {needs[2]} comfort needs. \
On {res['over_budget_nights']} nights more than {cfg['gamma']} half-hours were cloudy, which is beyond the budget LastWatt plans for.

### Needs met

{main}

### Night by night

Same nights, so the differences are paired. Brackets hold a bootstrap 95% interval over nights.

{versus}

### Promises

Counts are critical / essential / comfort. The other policies make no promises, so they are not listed.

{promises}

### Greedy against the solver on identical problems

Here everyone is known at 16:00. The solver proved its choice of people optimal on {share(st['proved_optimal'], st['problems'])} \
problems; the rest of this paragraph covers those. Greedy matched the solver on {st['greedy_matches']} and did worse on \
{st['greedy_worse']}, on {st['greedy_fewer_critical']} of them with fewer critical needs. Promises made, critical / essential / comfort: \
greedy {slash(st['greedy_admitted'])}, solver {slash(st['solver_admitted'])}.

### Planning time

Measured with {cfg['workers']} worker processes at once on {r['versions']['cores']} cores. "Proved optimal" is about who gets a promise, not the timetable.

{times}

### Meter alarm

One simulated reading a second. False alarms on healthy devices, with the noise the alarm assumes: {ok['false_alarms']} in \
{ok['device_hours']:g} device-hours, {ok['per_1000_h']} per 1000 hours (95% upper limit {ok['upper_95_per_1000_h']}). \
With {loud['noise_scale']} times that noise: {loud['false_alarms']} in {loud['device_hours']:g} device-hours, \
{loud['per_1000_h']} per 1000 hours.

{alarms}

### Run

Python {r['versions']['python']}, ortools {r['versions']['ortools']}, pydantic {r['versions']['pydantic']}, \
{r['run_seconds']} s in total. Digest of all untimed results: `{r['digest']}`."""


def with_results(page, results):
    before, rest = page.split(START)
    return f"{before}{START}\n{render(results)}\n{END}{rest.split(END)[1]}"


def scaling(sizes=(12, 24, 40), nights=8, seed=1000):
    """Planning time as a hub grows. The demo needs are repeated with random stays; the hub grows with them."""
    out = []
    for size in sizes:
        times, proved, failed = [], 0, 0
        for n in range(nights):
            rng, base, loads = random.Random(seed + n), scenario.hub(), []
            for i in range(size):
                need = scenario.PEOPLE[i % len(scenario.PEOPLE)]
                shift = rng.randint(0, SLOTS - need["depart"])
                loads.append(Load(id=f"p{i}", tier=need["tier"], watts=need["watts"], arrive=need["arrive"] + shift,
                                  depart=need["depart"] + shift, need=need["need"], history=()))
            grow = size / len(scenario.PEOPLE)
            problem = Problem(now=0, cap=int(base["cap"] * grow), reserve=int(base["reserve"] * grow),
                              inverter=int(base["inverter"] * grow), outlets=int(base["outlets"] * grow),
                              soc=int(base["soc"] * grow), hi=tuple(int(w * grow) for w in base["hi"]),
                              lo=tuple(int(w * grow) for w in base["lo"]), gamma=base["gamma"], loads=tuple(loads))
            start = time.perf_counter()
            try:
                proved += solve(problem).optimal
            except PlannerError:
                failed += 1
            times.append(time.perf_counter() - start)
        times.sort()
        out.append({"people": size, "median_s": round(times[len(times) // 2], 2), "slowest_s": round(times[-1], 2),
                    "proved": proved, "no_answer": failed, "nights": nights})
    return out


def main():
    ap = argparse.ArgumentParser(description="Compare LastWatt with what people do today.")
    ap.add_argument("--nights", type=int, default=200)
    ap.add_argument("--seed", type=int, default=1000)
    ap.add_argument("--workers", type=int, default=os.cpu_count() or 1)
    ap.add_argument("--meter-hours", type=int, default=2000)
    ap.add_argument("--scaling", action="store_true", help="only measure planning time as the hub grows")
    ap.add_argument("--dry-run", action="store_true", help="print only, leave docs/ alone")
    a = ap.parse_args()
    if a.nights < 1 or a.workers < 1 or a.meter_hours < 1:
        ap.error("nights, workers and meter hours must be at least 1")
    if a.scaling:
        for row in scaling():
            print("{people} people: median {median_s} s, slowest {slowest_s} s, proved optimal on {proved} of {nights}, "
                  "no answer on {no_answer}".format(**row))
        return
    results = run(a.nights, a.seed, a.workers, a.meter_hours)
    print(render(results))
    if not a.dry_run:
        JSON_PATH.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8", newline="\n")
        PAGE_PATH.write_text(with_results(PAGE_PATH.read_text(encoding="utf-8"), results), encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
