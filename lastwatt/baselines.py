"""What people do without LastWatt, played through the same battery.

strip  Everyone plugs in on arrival. The battery cuts out at its reserve, and comes back once it has
       recovered by 5% of its capacity.
panel  The same, but comfort devices are dropped below 50% charge and essential ones below 30%.

Both are sensible versions. People queue for a free outlet, nobody plugs in what would overload the
inverter, a finished device is unplugged, and a fridge runs only when its thermostat calls.
"""
from .checker import battery_wh, need_met

FLOOR = {"strip": {1: 0, 2: 0, 3: 0}, "panel": {1: 0, 2: 30, 3: 50}}     # percent charge, by tier


def step(level, sun, used, reserve, cap):
    """One slot of the battery: (new level, whether it cut out)."""
    if level + sun - used >= reserve:
        return min(cap, level + sun - used), False
    return min(level + sun, reserve), True


def restarts(level, reserve, cap):
    return (level - reserve) * 20 >= cap


def _wants_power(load, row, t):
    if load.need.kind != "cycle":
        return True
    recent = row[max(load.arrive, t - load.need.every + 1):t]
    return sum(recent) < load.need.slots


def play(problem, sun, battery_log, policy):
    """The whole night: ({id: row of power that really flowed}, battery curve, first dark slot)."""
    floor, total = FLOOR[policy], len(sun)
    rows = {d.id: [0] * total for d in problem.loads}
    level, cap, curve = problem.soc, problem.cap, []
    seated, dark, dark_at = [], False, None
    queue = sorted(problem.loads, key=lambda d: d.arrive)
    for t in range(total):
        for slot, more_cap, more_level in battery_log:
            if slot == t:
                cap += more_cap
                level = max(0, min(cap, level + more_level))
        curve.append(level)
        if dark and restarts(level, problem.reserve, cap):
            dark = False

        def stays(d):
            done = d.need.kind != "cycle" and need_met(d, rows[d.id])
            return d.arrive <= t < d.depart and not done and level * 100 >= floor[d.tier] * cap

        seated = [d for d in seated if stays(d)]
        for d in queue:
            if (d not in seated and stays(d) and len(seated) < problem.outlets
                    and sum(s.watts for s in seated) + d.watts <= problem.inverter):
                seated.append(d)
        on = [] if dark else [d for d in seated if _wants_power(d, rows[d.id], t)]
        level, cut = step(level, sun[t], sum(battery_wh(d.watts) for d in on), problem.reserve, cap)
        if cut:
            dark = True
            dark_at = t if dark_at is None else dark_at
        else:
            for d in on:
                rows[d.id][t] = 1
    return rows, curve + [level], dark_at


def simulate(problem, sun, battery_log, policy):
    rows, curve, dark_at = play(problem, sun, battery_log, policy)
    return {"policy": policy, "dark_at": dark_at, "curve": curve,
            "met": [d.id for d in problem.loads if need_met(d, rows[d.id])]}
