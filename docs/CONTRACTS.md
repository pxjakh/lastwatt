# LastWatt contracts (frozen, v1)

`lastwatt/contracts.py` is the single source of truth for types. This page fixes everything else that
crosses a module: file ownership, function signatures, HTTP payloads, events and modes.

## File ownership

| Area | Files |
| --- | --- |
| Architecture | `lastwatt/contracts.py`, `docs/CONTRACTS.md`, `requirements.txt`, `.gitignore` |
| Algorithm | `lastwatt/checker.py`, `planner.py`, `fallback.py`, `quote.py`, `meters.py`, `docs/ALGORITHM.md`, `tests/test_core.py`, `tests/test_meters.py` |
| Backend | `lastwatt/reducer.py`, `eventlog.py`, `supervisor.py`, `engine.py`, `scenario.py`, `plugs.py`, `api.py`, `demo.py`, `__main__.py`, `Dockerfile`, `.dockerignore`, `render.yaml`, `tests/test_engine.py`, `tests/test_api.py`, `tests/test_demo.py`, `tests/conftest.py` |
| Benchmark | `lastwatt/baselines.py`, `bench.py`, `docs/BENCHMARK.md`, `docs/benchmark.json`, `tests/test_bench.py` |
| Screen | `web/*`, `tests/e2e/*` |
| Resilience | `lastwatt/chaos.py`, `tests/test_chaos.py`, `tests/test_adversarial.py` |
| Review | `tests/test_review_fixes.py` |
| Pitch | `README.md`, `docs/DEMO.md`, `docs/JUDGE_QA.md` |

A file has exactly one owner. Anyone who needs a change elsewhere asks its owner.

## Build order

    contracts -> algorithm  ─┐
    contracts -> backend    ─┼-> screen     ─┐
    contracts -> benchmark  ─┘   resilience ─┴-> integration -> review -> pitch

## Time and energy

- 48 half-hour slots, slot 0 = 16:00. `clock(slot)` formats them. All energy is integer Wh, power integer W.
- `hi[t]` / `lo[t]`: Wh reaching the battery in slot t in normal / cloudy weather. At night both are 0.
- `gamma`: how many of the remaining slots may be cloudy. Each cloudy slot that really happens uses one up.

## Internal signatures

    checker.check(problem: Problem, plan: Plan) -> Report
    planner.solve(problem, promised=(), limit=2.0, must_admit=None, polish=True) -> Plan      raises PlannerError
    fallback.greedy(problem, promised=()) -> Plan
    quote.quote(problem, promised=()) -> {"wh": int, "served": [id], "beyond_help": [id]}
    supervisor.Supervisor(deadline=3.0): .plan(problem, promised, fault=None) .quote(problem) .restarts .close()   raises SolverDown
    meters.Meters: .sync({outlet: watts}) .read(outlet, seq, watts, at) -> corrected watts | None .silent(at) -> [outlet]
    reducer.apply(state, event) -> State, .fingerprint(state), .normalise(state) -> Problem, .published_plan(state), .published_rows(state)
    baselines.simulate(problem, sun, battery_log, policy) -> {"policy", "dark_at": slot | None, "curve": [49 ints], "met": [id]}
        problem is the night seen from slot 0; policy is "strip" or "panel"; battery_log is [(slot, change in cap, change in level)]
    chaos.CASES: dict[str, Case]; chaos.run(engine, name) -> Verdict dict; chaos.run_all(engine_factory) -> [Verdict]

    engine.Engine(path=":memory:", supervisor=None, monotonic=time.monotonic)
        .submit(command: Command | dict | str, who: str) -> {"version", "replayed": bool, "result": dict}   raises Refused
        .propose(who, fault=None) -> the `proposal` object of the view                                     raises Refused
        .view() .compare() .quote() .replay() .ticket(code) .check_meters() .close()
        .listen(callback) -> unsubscribe function; callback(kind, data) with kinds listed under Stream
        .plugs                the simulated smart plugs (see plugs.py): .true_watts[outlet], .muted: set, .tick()
        .state  .meters  .supervisor

## Rules every write follows

1. Parse into `Command`. Anything malformed is quarantined and changes nothing.
2. Same `idempotency_key` and same body: return the stored answer with `replayed: true`. Same key, different body: `KEY_REUSED`.
3. `expected_version` must equal the live version, except for `meter_reading`, which carries `seq` instead.
4. The command becomes events, events go through `reducer.apply`, and the entry is committed before the answer is sent.
5. A meter reading is logged only when it changes state (a corrected draw). Other readings live in memory.

Solving happens outside the lock. If the version moved while solving, retry once, then `STALE_VERSION`.

## Planning ladder

solver in a child process (killed after 3 s) -> checker -> greedy planner -> checker -> keep the published plan.
A plan from any source is stored as a proposal only if `Report.safe`.

**Automatic recovery.** After a corrected draw, a forecast change, a battery change or a battery reading, if the published plan
no longer passes, the engine proposes a new plan by itself. It publishes that plan by itself only when no critical or essential person
loses a promise and nobody critical or essential who is still waiting would be refused. Otherwise it waits for a person to publish.

## Modes

| Mode | When (first match wins) |
| --- | --- |
| `EMERGENCY` | the published plan fails the check and no safe proposal exists, after planning was tried |
| `REPLANNING` | no plan is published, someone is waiting for an answer, or the published plan fails the check |
| `HOLD_LAST_SAFE` | the last planning attempt failed and the published plan still passes |
| `FALLBACK` | the published plan came from the greedy planner |
| `NORMAL` | otherwise |

## HTTP

Errors are always `{"code": ErrorCode, "message": str}` with the status in `contracts.HTTP`. All routes need the session cookie except
login, health, demo and tickets. Sign-in: name `coordinator`, PIN from `LASTWATT_PIN`, default `2468`.

| Route | Body | Answer |
| --- | --- | --- |
| `GET /api/health` | | `{"ok": true}` |
| `GET /api/demo` | | `{"demo": bool}`, whether this server is the public demo |
| `POST /api/demo` | | Demo only: status 201, `{"name"}` and a cookie for a private hub. Otherwise `NOT_FOUND` |
| `POST /api/login` | `{"name","pin"}` | `{"name"}` and an HttpOnly, SameSite=Strict cookie. 5 wrong PINs a minute, then `RATE_LIMITED` |
| `POST /api/logout` | | `{"ok": true}` |
| `GET /api/view` | | View |
| `POST /api/commands` | Command | `{"version","replayed","result"}`. Over 30 a second per user (burst 60): `RATE_LIMITED` |
| `POST /api/plans` | | Proposal, status 201 |
| `GET /api/quote` | | `{"wh","served","beyond_help"}` |
| `GET /api/compare` | | `[{"policy": "strip" / "panel" / "lastwatt", "dark_at", "dark_clock", "curve", "met", "by_tier": {"1": [met, total], ...}}]` |
| `GET /api/replay` | | `{"ok", "entries", "live", "rebuilt", "ms", "error"}` where live and rebuilt are fingerprints |
| `GET /api/chaos` | | `[{"name","title","injects"}]` |
| `POST /api/chaos/{name}?target=live\|sandbox` | | Verdict. `name=all` runs every case in fresh sandboxes and returns a list |
| `GET /api/stream` | | server-sent events, resumes from `Last-Event-ID` (ring of 500) |
| `GET /api/tickets/{code}` | | `{"hub","label","device","tier","status","runs":[[from,to]],"clock","message"}` |
| `GET /t/{code}` | | guest ticket page |

### View

    {"version", "fingerprint", "mode",
     "hub": {"name","now","clock","cap","reserve","inverter","outlets","soc","percent","gamma"},
     "people": [{"id","label","device","tier","watts","declared","outlet","arrive","depart","need","ticket",
                 "status": "yes" | "no" | "waiting", "row": [48 of 0/1]}],
     "curves": {"past": [level at slots 0..now-1], "normal": [now..48], "worst": [now..48]},
     "check": {"safe","violations": [{"rule","who","label","slot","clock","margin"}],"slack": {"battery_wh","inverter_w","outlets"}},
     "published": null | {"id","engine","optimal"},
     "proposal": null | {"id","engine","optimal","version","gained": [id],"refused": [id],"unheard": [id],
                         "withdrawn": [{"id","label","device","tier","must_tell": bool}],
                         "curves": {"normal","worst"},"slack","rows": {id: [48]}, "ms": {stage: ms}, "note": str | null},
     "must_move": [{"id","label","by": clock}],
     "meters": [{"outlet","id","watts","declared","score","limit","stale"}],
     "ingest": {"accepted","quarantined","last_bad"},
     "solver": {"restarts","deadline_s"},
     "catalog": [{"device","watts","tier","need","stay_slots"}],
     "log": [{"seq","who","type","hash"}]}

`status` is `waiting` for anyone added since the published plan. `must_tell` is true for tiers 1 and 2. `note` explains a fallback.

### Stream

| Event | Data |
| --- | --- |
| `trace` | `{"trace","stage","status","ms","detail"}`; stage is `ingest`, `normalise`, `plan`, `check`, `policy` or `record`; status is `ok`, `rejected`, `fallback` or `blocked` |
| `state` | `{"version","mode"}`; the screen then fetches the view |
| `meters` | the view's `meters` array, once a second |
| `chaos` | a Verdict |

### Verdict

    {"case","title","injected","caught_by": stage,"response","recovered": bool,"checks": [{"name","ok"}],"ms","digest"}

`digest` hashes everything except `ms`, so two runs of one case in fresh sandboxes must give the same digest.

## Clarifications (v1.1)

- `INTERNAL` (500) covers an unexpected failure. It never carries internal details.
- `dark_at` is the first slot in which the battery cut out, even if power came back later.
- `advance` stops at the first slot where the published plan no longer passes, answers `stopped_early: true`, and starts recovery.
- `version` in a command's answer belongs to that command. Recovery may add entries, so read the view before the next command.
- The API route emits the `chaos` stream event. `chaos.py` does not.
- A cycle need that has already missed a stretch cannot be promised again that night. Remove the person and add them again from now.
- `beyond_help` means "still refused with 20 kWh more".
- `outlet` is a person's smart plug number, not one of the hub's sockets.
- `caught_by` can also be `none`, when the drill does not apply right now or nothing caught the fault.
- Time cannot move past the arrival of a critical or essential person who has no published answer yet (`INVALID`).
- Adding or removing a person also triggers automatic recovery, so a waiting replacement plan is remade, not dropped.
- The quote keeps existing promises first, exactly as planning does.
- At most 3 plans and 2 quotes are worked out at once over HTTP. More get `RATE_LIMITED`.
- With `LASTWATT_DEMO=1` each cookie opens its own in-memory hub. All hubs share one solver with a 10 s limit, and sandbox drills use it too. At most 8 plans
  and 4 quotes run or wait at once, a hub takes 5 commands a second (burst 30) and 500 log entries, and `POST /api/login` is `NOT_FOUND`.
- Commands use strict types: `"290"` and `true` are not numbers.
- The log's hash chain reveals damage and simple edits. It is not proof against someone who can rewrite the whole file.
- If the published plan survives an injected fault, the verdict says so. Nothing is changed for show.

## Chaos cases

| Name | Injects | Must hold afterwards |
| --- | --- | --- |
| `cloud_burst` | forecast changes to 14 cloudy slots | a checked plan or an emergency list exists |
| `battery_failure` | a 4 kWh module fails | same |
| `mislabelled_device` | a running low-power device really draws 300 W | alarm in under 60 readings, planning watts corrected |
| `silent_meter` | no readings for 61 s of meter time | channel stale, 25% higher draw assumed until readings return |
| `corrupt_reading` | NaN, negative, text and out-of-order readings | all quarantined, fingerprint unchanged |
| `duplicate_command` | the same command 20 times | one change, 20 equal results |
| `conflicting_edits` | two publishes at once on one version | exactly one succeeds, the other gets `STALE_VERSION` |
| `solver_hang` | the solver process stops answering | process killed, greedy plan passes the check |
| `poisoned_plan` | the solver returns a plan with one promised half-hour cut | checker reports `PROMISE_NOT_MET`, safe plan used instead |
| `script_in_name` | HTML and instructions as a guest name | stored as text, nobody else's answer changes |

## Demo night

Maple Street Library: 13.5 kWh battery at 11.0 kWh, 1.35 kWh reserve, 3 kW inverter, 8 outlets, 2 kW solar, gamma 4.
`hi` is 90% and `lo` 25% of the clear-sky curve. Eleven needs, all invented; Dev and Marta arrive at 20:30. World clouds that really happen: slots 33, 36 and 37.
A twelfth person, Grace (oxygen concentrator, 300 W, critical, slots 10 to 36, 24-slot block), arrives during the demo.
