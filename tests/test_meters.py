"""Drift alarm, bad readings and silent meters."""
import random

import pytest

from lastwatt.meters import Meters


def meters(**declared):
    m = Meters()
    m.sync({int(k[1:]): w for k, w in declared.items()})
    return m


def until_alarm(m, outlet, draw, limit):
    for n in range(1, limit + 1):
        fixed = m.read(outlet, n, draw(), n)
        if fixed is not None:
            return n, fixed
    return None


def test_no_false_alarm_in_long_healthy_runs():
    """Eight devices, 40,000 readings each (11 hours at one a second), 5% random noise."""
    r = random.Random(1)
    for outlet, watts in enumerate((40, 60, 75, 120, 200, 300, 1000, 1500), 1):
        m = meters(**{f"o{outlet}": watts})
        assert until_alarm(m, outlet, lambda: r.gauss(watts, 0.05 * watts), 40_000) is None
        assert m.accepted == 40_000 and m.quarantined == 0


@pytest.mark.parametrize("watts", [40, 60, 75, 120, 200, 300, 1000, 1500])
def test_overload_of_a_fifth_is_found_within_60_readings(watts):
    r = random.Random(watts)
    for _ in range(200):
        m = meters(o1=watts)
        for n in range(-30, 0):                # healthy first, so the score is not specially prepared
            assert m.read(1, n + 30, r.gauss(watts, 0.05 * watts), n) is None
        for n in range(1, 61):
            fixed = m.read(1, n + 30, r.gauss(1.2 * watts, 0.05 * watts), n)
            if fixed is not None:
                break
        assert fixed is not None and watts < fixed < 1.5 * watts


def test_mislabelled_device_is_corrected_from_the_new_draw_only():
    m = meters(o1=40)
    for n in range(10):
        assert m.read(1, n, 41, n) is None
    assert [m.read(1, n, 300, n) for n in range(10, 13)] == [None, None, 315]
    m.sync({1: 315})
    assert m.channels[1].score == 0
    assert all(m.read(1, n, 300, n) is None for n in range(13, 500))


@pytest.mark.parametrize("watts", [5, 40, 300, 1500])
def test_one_spike_does_not_alarm(watts):
    m = meters(o1=watts)
    for n in range(300):
        assert m.read(1, n, 5000 if n in (100, 200) else watts, n) is None


def test_correction_always_rises_and_never_passes_the_limit():
    m = meters(o1=4000)
    assert until_alarm(m, 1, lambda: 5000, 60)[1] == 5000
    m = meters(o1=1)
    assert until_alarm(m, 1, lambda: 5, 60)[1] > 1


def test_replayed_and_out_of_order_readings_are_quarantined():
    m = meters(o1=100)
    assert m.read(1, 5, 100, 0) is None
    before = (m.channels[1].score, m.channels[1].watts, m.channels[1].seen)
    for seq in (5, 4, 0, -1):
        assert m.read(1, seq, 5000, 9) is None
    assert m.quarantined == 4 and m.accepted == 1 and "after 5" in m.last_bad
    assert (m.channels[1].score, m.channels[1].watts, m.channels[1].seen) == before
    m.read(1, 6, 100, 10)
    assert m.accepted == 2


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -1, 5001])
def test_impossible_values_are_quarantined(value):
    m = meters(o1=100)
    assert m.read(1, 1, value, 0) is None
    assert m.quarantined == 1 and m.accepted == 0 and m.channels[1].seq == -1


def test_unknown_outlet_is_quarantined():
    m = meters(o1=100)
    assert m.read(2, 1, 100, 0) is None
    assert m.quarantined == 1 and "not in use" in m.last_bad


def test_silent_meter_is_reported_once_until_it_returns():
    m = meters(o1=100, o2=100)
    m.read(1, 1, 100, 0)
    m.read(2, 1, 100, 50)
    assert m.silent(60) == []
    assert m.silent(61) == [1] and m.channels[1].stale
    assert m.silent(62) == []
    m.read(1, 2, 100, 63)
    assert not m.channels[1].stale
    assert m.silent(111) == [2]
    assert m.silent(124) == [1]


def test_meter_that_never_reports_goes_stale():
    m = meters(o1=100)
    assert m.silent(1000) == []                # timing starts here
    assert m.silent(1060) == [] and m.silent(1061) == [1]


def test_sync_follows_the_outlets():
    m = meters(o1=100, o2=200)
    m.read(1, 9, 150, 0)
    m.sync({1: 100, 3: 50})
    assert set(m.channels) == {1, 3} and m.channels[1].score > 0
    m.sync({1: 160, 3: 50})
    assert m.channels[1].score == 0 and m.channels[1].seq == 9
