import json

import pytest

from lastwatt import bench
from lastwatt.baselines import play, simulate, step
from lastwatt.checker import battery_wh, need_met
from lastwatt.contracts import SLOTS, Block, Cycle, Load, Problem, Total

DARK = (0,) * SLOTS


def night(*loads, soc=1000, cap=2000, reserve=200, inverter=3000, outlets=8):
    return Problem(now=0, cap=cap, reserve=reserve, inverter=inverter, outlets=outlets, soc=soc,
                   hi=DARK, lo=DARK, gamma=0, loads=loads)


def load(name, tier, watts, need, arrive=0, depart=SLOTS):
    return Load(id=name, tier=tier, watts=watts, arrive=arrive, depart=depart, need=need, history=())


def test_strip_by_hand():
    # 360 W takes 200 Wh a slot: 1000 -> 200 after four slots, then the reserve is reached in slot 4.
    # 100 Wh of sun in slot 10 lifts it by exactly 5% of 2000, so slot 11 has 100 Wh: too little again.
    p = night(load("a", 1, 360, Block(slots=5)), load("b", 3, 360, Total(slots=1), arrive=20))
    sun = [0] * SLOTS
    sun[10], sun[19] = 100, 500
    rows, curve, dark_at = play(p, sun, (), "strip")
    assert dark_at == 4
    assert curve[:12] == [1000, 800, 600, 400, 200, 200, 200, 200, 200, 200, 200, 300]
    assert curve[12:20] == [200] * 8 and curve[20:22] == [700, 300]     # a and b together from slot 20
    assert [t for t in range(SLOTS) if rows["a"][t]] == [0, 1, 2, 3, 20]
    assert simulate(p, sun, (), "strip") == {"policy": "strip", "dark_at": 4, "curve": curve, "met": ["b"]}


def test_panel_by_hand():
    # Three devices take 100 Wh each per slot from 1300 of 2000. Comfort stops under 1000, essential under 600.
    p = night(load("c", 1, 180, Total(slots=9)), load("e", 2, 180, Total(slots=9)),
              load("x", 3, 180, Total(slots=9)), soc=1300)
    rows, curve, dark_at = play(p, DARK, (), "panel")
    assert curve[:10] == [1300, 1000, 700, 500, 400, 300, 200, 200, 200, 200]
    assert [sum(rows[i]) for i in "cex"] == [6, 3, 2]
    assert dark_at == 6


def test_battery_changes_apply_at_their_slot():
    p = night(load("a", 1, 360, Total(slots=6)))
    out = simulate(p, DARK, [(2, 1000, 1000), (3, -2500, -2500)], "strip")
    assert out["curve"][:5] == [1000, 800, 1600, 0, 0]
    assert out["dark_at"] == 3 and out["met"] == []


def test_a_finished_device_frees_its_outlet_and_a_fridge_cycles():
    p = night(load("a", 3, 90, Total(slots=2)), load("b", 1, 90, Total(slots=2)), outlets=1)
    rows, *_ = play(p, DARK, (), "strip")
    assert rows["a"][:5] == [1, 1, 0, 0, 0] and rows["b"][:5] == [0, 0, 1, 1, 0]
    fridge = night(load("f", 1, 75, Cycle(slots=1, every=4)))
    rows, *_ = play(fridge, DARK, (), "strip")
    assert rows["f"] == [1, 0, 0, 0] * 12


def test_step_stops_exactly_at_the_reserve():
    assert step(300, 0, 100, 200, 1000) == (200, False)
    assert step(300, 0, 101, 200, 1000) == (200, True)
    assert step(100, 50, 0, 200, 1000) == (150, True)
    assert step(950, 100, 0, 200, 1000) == (1000, False)


@pytest.mark.parametrize("policy", ["strip", "panel", *bench.ROLLING])
def test_every_policy_respects_the_same_limits(policy):
    for seed in range(4):
        p, sun = bench.make_night(seed)
        rows, curve, *_ = play(p, sun, (), policy) if policy not in bench.ROLLING else bench.roll(p, sun, policy)
        assert len(curve) == SLOTS + 1 and min(curve) >= p.reserve and max(curve) <= p.cap
        dark = False
        for t in range(SLOTS):
            on = [d for d in p.loads if rows[d.id][t]]
            assert sum(d.watts for d in on) <= p.inverter and len(on) <= p.outlets
            assert all(d.arrive <= t < d.depart for d in on)
            level, cut = curve[t] + sun[t] - sum(battery_wh(d.watts) for d in on), curve[t + 1]
            assert cut == min(p.cap, level) or (not on and cut == p.reserve)      # energy balances


def test_same_seed_same_numbers_and_nothing_rejected():
    a = bench.run(3, 1000, workers=1, meter_hours=1, trials=2)
    b = bench.run(3, 1000, workers=1, meter_hours=1, trials=2)
    assert a["digest"] == b["digest"] and a["results"]["policies"] == b["results"]["policies"]
    assert bench.run(3, 2000, workers=1, meter_hours=1, trials=2)["digest"] != a["digest"]
    for policy in bench.ROLLING:
        assert a["results"]["policies"][policy]["rejected_by_checker"] == 0
    assert a["results"]["static"]["rejected_by_checker"] == 0


def test_nobody_is_planned_for_before_they_arrive(monkeypatch):
    seen, real = [], bench.make_plan

    def spy(policy, problem, promised, log):
        seen.append(all(d.arrive <= problem.now for d in problem.loads))
        return real(policy, problem, promised, log)

    monkeypatch.setattr(bench, "make_plan", spy)
    bench.roll(*bench.make_night(1000), "greedy")
    assert seen and all(seen)


def test_need_is_judged_on_real_power():
    p, sun = bench.make_night(1003)
    rows, _, _, ever, broken, _ = bench.roll(p, sun, "robust")
    failed = {d.id for d in p.loads if not need_met(d, rows[d.id])}
    assert failed & ever <= set(broken)


def test_statistics():
    assert bench.spread([4, 1, 3, 2]) == {"p50": 2, "p95": 4, "max": 4}
    assert bench.poisson_upper(0) == pytest.approx(3.689, abs=0.001)
    assert bench.poisson_upper(10) == pytest.approx(18.39, abs=0.01)
    p = bench.paired([1, 1, 0, -1], 5)
    assert (p["mean"], p["more"], p["same"], p["fewer"]) == (0.25, 2, 1, 1) and p["low"] <= 0.25 <= p["high"]


def test_published_page_matches_the_data():
    results = json.loads(bench.JSON_PATH.read_text(encoding="utf-8"))
    page = bench.PAGE_PATH.read_text(encoding="utf-8")
    assert bench.with_results(page, results) == page
    assert bench.digest(results) == results["digest"]
    assert all(results["results"]["policies"][k]["rejected_by_checker"] == 0 for k in bench.ROLLING)
