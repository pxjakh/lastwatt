# LastWatt

LastWatt decides who can safely rely on one shared battery during a power cut. It gives each person a yes with times or a clear no, and it never publishes a plan until a separate checker has passed it.

**[Try the live demo](https://lastwatt.onrender.com)**. You get your own private hub, no sign-in needed. The first visit after a quiet spell can take about a minute, because the free server has to wake up.

![The hub at 20:00: giving Grace power means four named people lose theirs, and the plan cannot be published until each has been told](docs/img/who-loses.png)

## The problem

[More than 3 million people on Medicare](https://empowerprogram.hhs.gov/about.html) rely on electricity-dependent medical equipment. In a long power cut some of them may go to a library or community hall that has a battery and a few solar panels.

If everyone plugs in, the battery can run out in the night, and nobody finds out until the lights go off. The people in charge need to know in advance who can count on the battery, who needs another place to go, and what one more battery would change.

## How it works

You enter each person's device, its draw in watts, how long they need it and how important it is. Every planning request then goes through six stages, which the screen shows live with their timings.

| Stage | What it does |
| --- | --- |
| Read | Takes in the request. Malformed commands and meter readings are set aside and change nothing |
| Prepare | Turns the night into numbers: 48 half-hours, battery, inverter, outlets, expected sun |
| Plan | An exact solver (CP-SAT) chooses who gets a promise and when each device runs. If the solver fails or takes over 3 seconds, a simpler greedy planner is used |
| Check | A separate checker tests the plan against eight rules. It shares only data types with the planners |
| Policy | Blocks publishing until everyone critical or essential who would lose power is marked as told |
| Record | Writes the change to a log from which the whole state can be rebuilt |

People are served in strict order: critical, then essential, then comfort. Within each group, people who already have a promise come first.

**What a yes means.** You choose how many half-hours may turn cloudy, 4 in the demo. A plan passes only if the battery stays above its reserve whichever of the remaining half-hours those turn out to be. The checker works out that worst case exactly. The promise holds as long as the weather is no worse than that, devices draw no more than planned and the battery keeps its capacity. If one of those changes, LastWatt plans again and shows who is affected. [The maths and its proof](docs/ALGORITHM.md) are written up in full.

Smart plug readings are watched for devices that draw more than their label says. The hub can also work out the smallest extra battery that would serve every critical and essential person who can be helped.

## Benchmark

These are the needs met in 200 simulated nights, with the same nights for every policy.

| Policy | Critical | Essential | Comfort | Nights with a blackout |
| --- | ---: | ---: | ---: | ---: |
| Power strip, first come first served | 26.8% | 42.4% | 71.5% | 153 |
| Smart panel that sheds load at set battery levels | 54.6% | 44.0% | 36.4% | 84 |
| Power strip with heaters and kettles banned | 57.6% | 79.8% | 52.2% | 78 |
| Greedy planner with the same cloud allowance | 82.6% | 80.1% | 70.8% | 8 |
| **LastWatt** | **88.9%** | **81.8%** | **70.5%** | **6** |

What these numbers do not show:

- The nights, people and device mix are invented. The gains depend on that mix, and needs met are not health outcomes.
- LastWatt still broke promises: 14 critical, 88 essential and 70 comfort. All 14 critical ones followed weather worse than the 4 cloudy half-hours it planned for. Of the essential ones, 86 were withdrawn after someone new arrived.
- For essential needs, the gain over simply banning heaters is too small to be sure of. The clear gain is in critical needs.
- Most of the gain comes from planning ahead at all. The solver adds 0.21 critical needs a night over the greedy planner.

The [benchmark page](docs/BENCHMARK.md) has the method, intervals and all results.

## Quick start

You need Python 3.13, the version used for testing. Run this in the repository folder on Linux or macOS:

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m lastwatt
```

Open http://127.0.0.1:8000 and sign in as `coordinator` with PIN `2468`. Press **Make a plan** to begin, or follow the [two-minute demo](docs/DEMO.md).

| Setting | Default | Meaning |
| --- | --- | --- |
| `LASTWATT_PIN` | `2468` | Coordinator's PIN. The hub will not listen beyond this computer until you change it |
| `LASTWATT_DB` | `lastwatt.db` | File that holds the log |
| `LASTWATT_DEMO` | off | `1` runs the public demo below, which ignores the two settings above |
| `HOST`, `PORT` | `127.0.0.1`, `8000` | Address to listen on |

### Public demo

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/pxjakh/lastwatt)

With `LASTWATT_DEMO=1` there is no PIN. Every visitor gets a private hub with invented people, so strangers cannot see or disturb each other. Hubs live in memory and are thrown away when a visitor leaves, when the server restarts, or when up to 20 are open and one has been left alone. The solver gets 10 seconds instead of 3, because free servers are slow.

[`render.yaml`](render.yaml) sets this up on Render's free plan. A free server sleeps after 15 minutes without visitors and takes about a minute to wake.

### Docker

```sh
docker build -t lastwatt .
docker run --rm -e LASTWATT_PIN=choose-your-own -p 127.0.0.1:8000:8000 -v lastwatt-data:/data lastwatt
```

## Tests and benchmark

```sh
.venv/bin/python -m pytest -q                        # about 3 minutes
node tests/e2e/demo.mjs                              # whole demo in a real browser
node tests/e2e/public.mjs https://your-demo.example  # two visitors on a public demo
.venv/bin/python -m lastwatt.bench --dry-run         # 200 nights, 1 to 2 minutes
.venv/bin/python -m lastwatt.bench --scaling         # planning time up to 40 people
```

The browser test needs Node.js and Playwright: `npm install -g playwright`, then `npx playwright install chromium`. Without `--dry-run`, the benchmark rewrites its results in `docs/`. The same seed gives the same digest, so you can compare your run with ours.

## What is where

| Path | Contents |
| --- | --- |
| `lastwatt/checker.py` | The separate plan checker |
| `lastwatt/planner.py`, `fallback.py`, `quote.py` | Solver model, greedy planner, smallest extra battery |
| `lastwatt/engine.py`, `reducer.py`, `eventlog.py` | Commands, state and the log |
| `lastwatt/supervisor.py` | Runs the solver in its own process and stops it if it hangs |
| `lastwatt/meters.py`, `plugs.py` | Drift alarm and the simulated smart plugs |
| `lastwatt/chaos.py` | Ten fault drills |
| `lastwatt/bench.py`, `baselines.py` | Benchmark and the policies it compares |
| `lastwatt/api.py`, `web/` | HTTP server and the screen, in plain JavaScript |
| `lastwatt/demo.py`, `render.yaml` | Public demo with a private hub for each visitor |
| `tests/` | Python tests, and the browser test in `tests/e2e/` |
| `docs/` | [Maths](docs/ALGORITHM.md), [benchmark](docs/BENCHMARK.md), [contracts](docs/CONTRACTS.md), [demo script](docs/DEMO.md), [questions and answers](docs/JUDGE_QA.md) |

## Safety limits

- **Not for life support.** Someone on a ventilator or similar device needs a hospital. The hub refuses devices whose names it recognises, but it cannot know every product, so the coordinator must ask.
- **Not tried on real hardware.** The smart plugs are simulated, and LastWatt does not switch any power. It tells people what to plug in and when.
- **Not medical advice.** A person decides how important each need is, and LastWatt cannot tell if that is wrong.
- **Limited weather.** More cloudy half-hours than planned for, or darker ones, can still break a promise.
- **Limited log security.** The log's hash chain reveals damage and simple edits. It does not stop someone who can rewrite the whole file.
- **Local use.** The server speaks plain HTTP. Do not put a real hub on the open internet. Only the demo mode is meant for that, behind a host that adds HTTPS.

## Third-party software

| Package | Used for | Licence |
| --- | --- | --- |
| [OR-Tools](https://github.com/google/or-tools) 9.15 | Solver | Apache 2.0 |
| [FastAPI](https://github.com/fastapi/fastapi) 0.170 | HTTP routes | MIT |
| [Uvicorn](https://github.com/encode/uvicorn) 0.58 | HTTP server | BSD 3-Clause |
| [Pydantic](https://github.com/pydantic/pydantic) 2.14 | Data types and validation | MIT |
| [HTTPX](https://github.com/encode/httpx) 0.29 | API tests | BSD 3-Clause |
| [pytest](https://github.com/pytest-dev/pytest) 9.1 | Tests | MIT |
| [Playwright](https://github.com/microsoft/playwright) | Browser test, installed separately | Apache 2.0 |

These packages bring in others under their own licences.
