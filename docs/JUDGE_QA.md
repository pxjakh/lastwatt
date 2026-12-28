# Hard questions, short answers

Benchmark figures come from [200 simulated nights](BENCHMARK.md).

## 1. Why not just use a priority list?

A list says who comes first. It does not say whether the battery will last. The smart panel in the benchmark is a priority list with battery thresholds, and it met 54.6% of critical needs against 88.9% for LastWatt. Our greedy planner is a priority list with a safety check at every step, and it met 82.6%. See `baselines.py` and `fallback.py`.

## 2. Why not just ban heaters and kettles?

It is a good rule, and we tested it. It lifts a power strip from 26.8% to 57.6% of critical needs and from 42.4% to 79.8% of essential ones. LastWatt met 88.9% and 81.8%. The essential gain of 0.08 a night could be chance: the interval runs from -0.09 to +0.24. The critical gain of 1.04 a night is clear, from +0.83 to +1.26. The ban also ended in a blackout on 78 nights, against 6. It cannot tell anyone in advance whether they are safe.

## 3. The gain over your own greedy planner is small. Why have a solver?

It is small: 0.21 more critical needs met a night, with an interval of +0.14 to +0.28. The solver did better on 41 nights, the same on 157 and worse on 2. When everyone was known at the start, greedy did worse on 97 of 200 problems, though on only 9 did it promise fewer critical needs. The solver also proves its choice of people is the best possible, so a no means that no plan under the same rules does better. Most of the value is in planning ahead and checking, and greedy already has both. That is why it makes a good backup.

## 4. What happens when more clouds come than you planned for?

The guarantee ends there, and promises can break. On 59 of the 200 nights there were more than 4 cloudy half-hours. All 14 broken critical promises and all 6 blackout nights were among those. No promise broke because of weather that stayed within the budget. When the published plan stops passing, the hub makes a new one. If no safe plan exists, it lists the critical and essential people who must move and by when. See `test_emergency_and_way_out` in `tests/test_engine.py`.

## 5. Who decides who matters?

People do. The coordinator enters whether each need is critical, essential or comfort, and the device list only suggests a starting value. The order of the three groups is fixed, and earlier promises come first within a group. LastWatt cannot tell if a need was put in the wrong group. A real site should agree on the rules before a power cut. See "Who comes first" in [ALGORITHM.md](ALGORITHM.md).

## 6. What if the solver, the laptop or the battery fails?

- **Solver:** it runs in its own process and is stopped after 3 seconds. The greedy planner takes over, and its plan must pass the same check. See `test_solver_hang_falls_back`.
- **Laptop:** every accepted change is on disk before it is confirmed, and a restart rebuilds the state. See `test_kill_loses_no_acknowledged_command`. While the laptop is off there are no alarms, new plans or web tickets, so a real site should keep a printed timetable.
- **Battery:** the drill removes 4 of the 13.5 kWh. On the demo night at 16:00, the hub offers a new plan and names three people who must be told. See `_battery_failure` in `chaos.py`.

## 7. Is any of this hardcoded?

The demo night's people, battery and clouds are fixed in `scenario.py`, and so is Grace's form. Answers are not. Change a number on the **People** or **Night** tab and the plan is worked out again. The drills act on the running hub, and ten tests in `tests/test_chaos.py` sabotage the hub to confirm that a drill then reports failure.

We did choose a demo night on which the simpler policies fail. In the benchmark, the power strip got through 47 of 200 nights without a blackout.

## 8. Why no machine learning?

There is nothing here to learn from yet, and no need to guess. The battery, the sun and the needs can be written as rules, so a solver can prove its choice and a checker can test it. We also have no real shelter data to train on. The meter alarm is a standard statistical test (CUSUM) with fixed limits, in `meters.py`.

## 9. How do you know the checker is right?

We have a proof and three kinds of test, all in `tests/test_core.py`:

- Its worst case matched a brute-force search of every cloud pattern in 4,000 random cases.
- It agreed with a second checker, written the slow and obvious way, on 2,500 random plans.
- We broke it in 21 different ways, and the tests caught every one.

It imports only the shared data types. A wrong assumption shared by both checkers, such as the 90% inverter efficiency, would not be caught by any of this.

## 10. What if real meters are noisier than you assumed?

The alarm gets much worse. With the assumed noise there was 1 false alarm in 2,000 device-hours. With 1.5 times that noise there were 73 in 200. A false alarm makes the hub plan with a higher draw, which wastes some battery and may start a new plan. The hub does not publish by itself any plan that takes a critical or essential promise away. The noise setting must be measured on real plugs before anyone relies on the alarm. See "Meter alarm" in [BENCHMARK.md](BENCHMARK.md).

## 11. What is simulated?

The people, weather, battery, solar panels and smart plug readings are. The solver, checker, log, web server and drills are real code doing real work. LastWatt does not switch power on or off. It has never run on a real battery, and the simulated devices draw steady power. See "Limits" in [BENCHMARK.md](BENCHMARK.md).

## 12. How does it scale past 40 people?

It does not today. A hub accepts 40 people at most. At that size, planning took 1.54 seconds in the middle case and 2.35 at worst over eight random nights, and 7 of the 8 were proved optimal. Planning is NP-hard, so bigger hubs will hit the 3-second limit and use the greedy planner more often. For a larger site we would run one hub for each battery. Sharing people between hubs is not built. See "Hardness and cost" in [ALGORITHM.md](ALGORITHM.md).

## 13. Can a critical person lose a promise?

Yes, if the battery fails, a device draws more than planned or the weather is worse than allowed. A new arrival cannot cause it alone, because critical people with a promise come before all others. In the benchmark, arrivals broke 0 critical promises and weather broke 14.

The hub will not publish such a plan until a person ticks that they told the one who loses, and it shows when their power stops. It cannot check that the conversation took place. See `test_recovery_waits_for_a_person_when_someone_vital_loses`.

## 14. Your essential promises get broken too. How many?

LastWatt broke 88, against 653 essential needs met, and 86 of them were withdrawn after someone new arrived. That is the cost of always putting critical needs first, even late in the evening. The hub names the people affected, asks for them to be told and offers the smallest battery that would avoid it. A site that finds this too harsh could hold some battery back for late arrivals. We have not built or measured that.

## 15. What does "smallest fix" really promise?

It is the smallest charged battery, in steps of 100 Wh up to 20 kWh, for which the solver finds a plan that serves every critical and essential person who can be helped. If the solver runs out of time on one size, that size counts as too small. So the answer can be larger than needed, but not too small under the plan's assumptions. Anyone still refused with 20 kWh more is listed as beyond help from a battery. See `quote.py` and `test_quote_is_tight`.

## 16. Can someone tamper with the log?

Someone who can rewrite the whole file can. The hash chain detects damage and simple edits, and the hub refuses to start on a damaged log. It is there to find faults and rebuild the state, not to stop an attacker with full access. See `test_log_is_append_only_and_tampering_is_caught`.

## 17. What is the next real-world step?

One battery, a few real smart plugs and lamps or heaters as test loads, with no patients. We would compare the measured battery level with the planned worst case through several nights, and measure plug noise to set the alarm. After that, we would run a practice evening with a community centre to see whether a coordinator can use it under pressure.
