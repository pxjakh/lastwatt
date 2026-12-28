# Benchmark

Does LastWatt serve more people than what is done today, and does it keep its word? Every figure on this page is
rendered from [`benchmark.json`](benchmark.json) by the command below.

## Reproduce

    python -m lastwatt.bench --nights 200 --seed 1000

The command prints the results, then rewrites `docs/benchmark.json` and the results section here. Add `--dry-run` to leave both
alone. The same seed gives the same digest; only timings differ. The JSON records package versions and the sha256 of each
measured file, so a later code change is visible.

## Results

<!-- results:start -->
200 nights from seed 1000: 667 critical, 798 essential and 736 comfort needs. On 59 nights more than 4 half-hours were cloudy, which is beyond the budget LastWatt plans for.

### Needs met

| Policy | Critical met | Essential met | Comfort met | Critical failed without an upfront no | Blackout nights |
| --- | ---: | ---: | ---: | ---: | ---: |
| Power strip | 179 of 667 (26.8%) | 338 of 798 (42.4%) | 526 of 736 (71.5%) | 488 | 153 |
| Smart panel | 364 of 667 (54.6%) | 351 of 798 (44.0%) | 268 of 736 (36.4%) | 303 | 84 |
| Power strip, heaters and kettles banned | 384 of 667 (57.6%) | 637 of 798 (79.8%) | 384 of 736 (52.2%) | 283 | 78 |
| Greedy, cloud budget 4 | 551 of 667 (82.6%) | 639 of 798 (80.1%) | 521 of 736 (70.8%) | 16 | 8 |
| Solver, no cloud budget | 558 of 667 (83.7%) | 656 of 798 (82.2%) | 530 of 736 (72.0%) | 58 | 20 |
| LastWatt: solver, cloud budget 4 | 593 of 667 (88.9%) | 653 of 798 (81.8%) | 519 of 736 (70.5%) | 14 | 6 |

### Night by night

Same nights, so the differences are paired. Brackets hold a bootstrap 95% interval over nights.

| LastWatt minus | Critical met per night | nights more / same / fewer | Essential met per night | Comfort met per night | Critical failures without an upfront no, per night |
| --- | ---: | ---: | ---: | ---: | ---: |
| Power strip | +2.07 (+1.86 to +2.28) | 146 / 54 / 0 | +1.57 (+1.32 to +1.82) | -0.04 (-0.17 to +0.10) | -2.37 (-2.62 to -2.12) |
| Smart panel | +1.15 (+0.92 to +1.36) | 83 / 113 / 4 | +1.51 (+1.29 to +1.73) | +1.25 (+1.09 to +1.42) | -1.45 (-1.72 to -1.18) |
| Power strip, heaters and kettles banned | +1.04 (+0.83 to +1.26) | 78 / 114 / 8 | +0.08 (-0.09 to +0.24) | +0.68 (+0.53 to +0.81) | -1.34 (-1.61 to -1.09) |
| Greedy, cloud budget 4 | +0.21 (+0.14 to +0.28) | 41 / 157 / 2 | +0.07 (-0.10 to +0.23) | -0.01 (-0.10 to +0.09) | -0.01 (-0.05 to +0.04) |
| Solver, no cloud budget | +0.17 (+0.07 to +0.28) | 19 / 173 / 8 | -0.01 (-0.14 to +0.12) | -0.06 (-0.14 to +0.03) | -0.22 (-0.34 to -0.12) |

### Promises

Counts are critical / essential / comfort. The other policies make no promises, so they are not listed.

| Policy | Broken promises | of which after an arrival | of which after weather | after weather, clouds within budget | Plans | Rejected by the checker |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Greedy, cloud budget 4 | 16 / 86 / 50 | 4 / 86 / 47 | 12 / 0 / 3 | 0 / 0 / 0 | 1868 | 0 |
| Solver, no cloud budget | 58 / 80 / 81 | 0 / 66 / 60 | 58 / 14 / 21 | 19 / 3 / 4 | 1885 | 0 |
| LastWatt: solver, cloud budget 4 | 14 / 88 / 70 | 0 / 86 / 64 | 14 / 2 / 6 | 0 / 0 / 0 | 1858 | 0 |

### Greedy against the solver on identical problems

Here everyone is known at 16:00. The solver proved its choice of people optimal on 200 of 200 (100.0%) problems; the rest of this paragraph covers those. Greedy matched the solver on 103 and did worse on 97, on 9 of them with fewer critical needs. Promises made, critical / essential / comfort: greedy 627 / 688 / 449, solver 636 / 723 / 517.

### Planning time

Measured with 4 worker processes at once on 4 cores. "Proved optimal" is about who gets a promise, not the timetable.

| Policy | p50 ms | p95 ms | max ms | over 3 s | Proved optimal |
| --- | ---: | ---: | ---: | ---: | ---: |
| Greedy, cloud budget 4 | 0.9 | 5.1 | 21.8 | 0 | not applicable |
| Solver, no cloud budget | 30.3 | 78.0 | 185.1 | 0 | 1885 of 1885 (100.0%) |
| LastWatt: solver, cloud budget 4 | 45.6 | 110.0 | 344.5 | 0 | 1858 of 1858 (100.0%) |

### Meter alarm

One simulated reading a second. False alarms on healthy devices, with the noise the alarm assumes: 1 in 2000 device-hours, 0.5 per 1000 hours (95% upper limit 2.79). With 1.5 times that noise: 73 in 200 device-hours, 365.0 per 1000 hours.

| Real draw above declared | Trials | Missed | p50 readings | p95 readings | max readings |
| --- | ---: | ---: | ---: | ---: | ---: |
| 10% | 400 | 0 | 16 | 54 | 120 |
| 20% | 400 | 0 | 7 | 15 | 21 |
| 50% | 400 | 0 | 3 | 5 | 6 |

### Run

Python 3.13.18, ortools 9.15.6755, pydantic 2.14.4, 53.8 s in total. Digest of all untimed results: `6523822578119977e317fba95155b7f8a2db7dbc78697613fc443fa61f3ea6c4`.
<!-- results:end -->

## Method

**Nights.** Each seed makes one invented 24-hour outage: battery charge, solar size, people, arrival times and clouds all vary.
The generator is `make_night` in `lastwatt/bench.py`. In most nights the clouds stay within the budget; in the rest they exceed it on purpose.

**Same conditions.** All policies face the same nights with the same battery, inverter, outlets and energy arithmetic. If a battery reaches its
reserve it cuts out, and it restarts once it has recovered by 5% of its capacity. That applies to LastWatt too. Nobody is visible to
a policy before they arrive.

**One judge.** `checker.need_met` decides every need from the power that really flowed, never from the plan.

| Policy | What it does |
| --- | --- |
| Power strip | Everyone plugs in on arrival until the battery cuts out |
| Smart panel | The same, but drops comfort devices below 50% charge and essential ones below 30% |
| Power strip, heaters and kettles banned | The obvious house rule: devices of 1000 W and up are refused |
| Greedy, cloud budget 4 | Replans through the night, adding one person at a time |
| Solver, no cloud budget | Replans with the solver, trusting the forecast |
| LastWatt | Replans with the solver, safe for any 4 cloudy half-hours |

The first three are kept sensible: people queue for an outlet, nobody plugs in what would overload the inverter, finished devices
are unplugged, and a fridge draws power only when its thermostat calls.

The last three replan when someone arrives, and when the published plan stops passing the checker under the cloud budget that is left.

**Failed without an upfront no.** The need was not met, and the person had not been refused from the start. Someone who relies on a power strip never hears
a no, so each failure there counts. **Broken promise.** The person was promised power, and the promise was withdrawn or not kept.

## Limits

- The nights and people are invented. The mix of devices is our guess, not survey data, and the size of every gain depends on it.
- Nothing here ran on a real battery or a real device. Devices draw a constant declared power in the planning runs.
- Weather is simple: a half-hour is either normal or cloudy, and a cloudy one delivers exactly the assumed cloudy amount.
  Weather worse than that is not tested.
- New plans take effect at once. In the live system a person must publish any plan that withdraws a critical or essential promise.
- Outlet counts cover powered devices. For the first three policies a plugged-in fridge holds its outlet between runs.
- The solver runs without the live system's 3-second deadline. The table shows how many solves went over it.
- Meter noise is simulated with the shape and size the alarm was built for. The noisier run shows how fast that breaks down.
- The intervals cover the luck of the draw among these invented nights. They say nothing about how real shelters differ from them.
- Needs met are not health outcomes.
