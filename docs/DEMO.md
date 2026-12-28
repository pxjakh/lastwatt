# Two-minute demo

The script takes 108 seconds at 150 words a minute. That is the slowest of three runs in a real browser on the real server, with a pause for every spoken line, 0.7 seconds of hand movement before each click and 1.5 seconds to scroll. It leaves about 12 seconds spare before two minutes.

## Before the judges arrive

1. Install LastWatt as described in the [README](../README.md#quick-start). The demo needs no internet connection after that.
2. Start with a fresh file. On Linux or macOS: `LASTWATT_DB=demo.db .venv/bin/python -m lastwatt`. In Windows PowerShell: `$env:LASTWATT_DB="demo.db"; .venv\Scripts\python -m lastwatt`
3. Open http://127.0.0.1:8000 in a window of at least 1366 by 768 pixels, at 100% zoom. Sign in as `coordinator` with PIN `2468`.
4. Do one full run. The first plan after a start is slower, because the solver has to load.
5. Open the **Night** tab, press **Reset the demo night**, then **Yes, start again**. Go back to the **Plan** tab.
6. Check that the screen says "11 people are waiting for an answer" and the time is 16:00.
7. Save backup pictures of every step with `SCREENS=../demo-backup node tests/e2e/demo.mjs`, or in PowerShell `$env:SCREENS="../demo-backup"; node tests/e2e/demo.mjs`, and keep the folder open in another window.
8. Turn off notifications and screen sleep, and plug in the laptop.

## Opening hook, 30 seconds

Use this when you have time before the demo. It is not part of the 108 seconds.

> "More than three million people on Medicare rely on medical equipment that needs electricity. In a long power cut, some of them may go to a library with one shared battery. If everyone just plugs in, they may find out it was not enough at four in the morning. LastWatt works out who can count on that battery before that happens, and gives everyone else a clear no while there is time to go elsewhere."

## The script

Click first, then speak while the judges look at the result.

| Time | Click | On screen | Say |
| --- | --- | --- | --- |
| 0:00 | Nothing yet | "11 people are waiting for an answer" | "The power is out. This library has one battery, and eleven people want to rely on it. Who can safely hear yes?" |
| 0:09 | **Make a plan** | "Power for 9 of 11. Nobody loses a promise." Six stages pass across the top | "An exact solver chose who gets power. A separate checker then tested the plan against every way four half-hours could turn cloudy." |
| 0:19 | **Publish this plan**, then **Compare** | Power strip "dark at 21:30", smart panel "dark at 04:00". Critical needs: 0 of 3, 0 of 3 and 3 of 3 | "Here is the same night with a plain power strip and with a smart panel. Both go dark and fail every critical person. LastWatt serves all three, and to do that it refuses the kettle and the heater." |
| 0:36 | **Compare** again, **Skip to 20:00**, **Grace arrives**, **Add this person** | "Grace is waiting for an answer" | "At eight, Grace asks for twelve hours of oxygen." |
| 0:43 | **Make a plan** | "Power for Grace means 4 people lose theirs". Amir, June, Dev and Marta have tick boxes. **Publish this plan** is grey | "Now it is a trade. Power for Grace means four people lose theirs. They are named here, and I cannot publish until I tick that I told each one." |
| 0:55 | **Find the smallest fix** | "The smallest fix", 2.7 kWh | "Or I ask for the smallest battery that serves every critical and essential person. It is 2.7 kilowatt hours." |
| 1:04 | **Add 2.7 kWh and make a new plan**, then **Publish this plan** | "Power promised to 10 of 12" | "Grace has a yes, and nobody loses theirs." |
| 1:09 | **Chaos** tab, scroll to **Poisoned plan**, **Run live** | The Check stage turns red: "promise not met for Rosa". Below the drill: "Recovered" | "Now I break it. The solver returns a plan with half an hour secretly cut from Rosa's promise. The checker names her, rejects the plan, and a simpler planner takes over." |
| 1:27 | **Log** tab, **Replay the log** | "They match", with two equal fingerprints | "Every change is in one log. Rebuilt from nothing, it gives the same fingerprint as the live system." |
| 1:36 | Nothing | Leave the fingerprints up | "In 200 simulated nights, LastWatt met 89 percent of critical needs. A power strip with heaters banned met 58. Next, we want to try it on one real battery." |

The moment to slow down for is 0:43, when the four names appear. Give the judges a second to read them.

## Why this drill

**Poisoned plan** tests the claim that matters most: a wrong plan from the solver does not get through. It took 0.4 seconds in rehearsal, and the rejection appears in red on the Check stage. **Solver hangs** is a good drill too, but 3 seconds of it is waiting, and it shows a timeout, not a wrong answer being caught.

If the judges give you more time, run **Solver hangs** live as an extra after the log. Say: "This time the solver stops answering. After three seconds the hub kills it and uses the simpler planner." Allow about 15 seconds. It does not fit safely inside the two minutes.

After either drill, a new plan waits under the **Plan** tab. The published plan has not changed. The Policy stage may also show "must be told first: Marta". That belongs to the backup plan, which serves one person fewer and was never published.

## If something goes wrong

| What happens | What to do |
| --- | --- |
| A message says something changed while you were working | Press the same button again |
| You clicked the wrong thing | **Night** tab, **Reset the demo night**, **Yes, start again**, then resume from **Make a plan** |
| "Connection lost." | Run the start command again with the same `LASTWATT_DB` and reload the page. The night and your sign-in come back from the file. In our test this took under a second |
| The header says "Backup plan" | The solver did not answer in time. Say so: the simpler planner made this plan and the checker passed it. Press **Make a plan** to ask the solver again |
| The numbers differ from this script | Read out what is on the screen |
| The fix takes several seconds | Keep talking: "It is trying battery sizes in steps of 100 watt hours." |
| The laptop fails | Open https://lastwatt.onrender.com on any device, or show the backup pictures, and say the same words. Open the site a minute early, because the free server may be asleep |
| You are past 1:20 and have not started the drill | Skip the log replay and go to the last line |
