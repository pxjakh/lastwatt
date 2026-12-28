# How LastWatt decides

## The problem

A night has T = 48 half-hour slots. Person i has a device drawing P_i watts, a stay [a_i, d_i), a tier
(1 critical, 2 essential, 3 comfort) and a need:

- **block**: n slots in one unbroken run
- **total**: any n slots
- **cycle**: at least n powered slots in every stretch of m slots inside the stay

Choose who gets a promise, y_i ∈ {0,1}, and a timetable, x_it ∈ {0,1}, so that every promised need is
met and, in every slot from now on:

- Σ P_i x_it ≤ inverter, and Σ x_it ≤ outlets
- x_it = 0 outside the stay and for anyone without a promise
- the battery never falls below its reserve, whichever cloudy slots happen, as long as there are at most Γ (`gamma`)

Past slots are constants equal to what really happened, so a part-served need is owed only the rest.

**Energy.** One slot at P watts takes e = ⌈5P/9⌉ Wh: half an hour through a 90% efficient inverter, rounded up.
All arithmetic is in integers, so there is no tolerance to argue about. The planner and the checker each
have their own version of this formula. A test compares them for every wattage from 1 to 5000.

## The worst case is exact

Slot t delivers hi_t, or lo_t ≤ hi_t under cloud. With u_t = Σ e_i x_it, the battery moves by

    f_t(b, s) = min(cap, b + s − u_t)

Let W_t[k] be the lowest level at the start of slot t over all patterns with at most k clouds so far.
W_now[k] is the current level, and

    W_{t+1}[k] = min(cap, min(W_t[k] + hi_t, W_t[k−1] + lo_t) − u_t)        (first term only when k = 0)

**Claim.** This equals the true minimum over all patterns.

**Proof.** By induction on t. Take any pattern with at most k clouds up to and including slot t.
Either slot t is clear, and the earlier slots hold at most k clouds, or slot t is cloudy and they hold at
most k − 1. f_t never decreases when b rises, so in each case the lowest result comes from the lowest
earlier level, which is W_t[k] or W_t[k−1] by the induction hypothesis. That earlier level is reached by a
real pattern, so the bound is reached too. Taking the smaller of the two cases gives the formula. ∎

The cap is why this needs care. Subtracting the Γ largest losses is too pessimistic, because a cloud
while the battery is full may cost nothing. The recursion handles that, and a test compares it with brute force
over every pattern in 4,000 random cases.

**The planner's version.** The model has variables w_t[k] with w ≤ each term above and reserve ≤ w ≤ cap.
By the same monotonicity, w_t[k] ≤ W_t[k] in any solution, so reserve ≤ W_t[Γ]: every solution is safe. Setting
w = W is always allowed, so no safe timetable is lost. A slot with lo_t = hi_t cannot be made worse
by a cloud, so k only has to run up to the number of cloudable slots so far. This keeps nights small.

**A promise stays kept.** If a plan passes, then after any slot, with a cloud counted against Γ when it
happens, the rest of the plan still passes. It can fail only if something outside the model changes: a device
draws more, the forecast worsens or the battery loses capacity.

## Who comes first

Six classes in strict order: critical already promised, critical new, essential already promised, essential
new, comfort already promised, comfort new. From the bottom up, each member of a class gets weight

    v = Π (n_c + 1) over all lower classes c

All lower classes together add up to v − 1, so one person always outweighs everyone below. Maximising
Σ v_i y_i therefore maximises the class counts in strict order. Within a class every person counts the same.
Holding times, energy and arrival order do not matter.

**Size limit.** The total weight is at most Π (n_c + 1) − 1. For N people this is largest when the classes are
equal: (N/6 + 1)^6. For 64 people that is about 2.5 million. The solver works in 64-bit integers but also reports
objectives as doubles, which are exact only up to 2^53. The planner refuses anything above that, and any mix of up to
2,730 people stays below it. Solving time becomes the limit long before that.

**Second stage.** With promises fixed, the planner raises the lowest point of the worst-case battery level and,
among equals, uses the least energy. The two are combined as low × (M + 1) − energy, where M is more energy than
any timetable can use. If this stage runs out of time, the first stage's plan is used, and it is already safe.
`optimal` refers only to who gets a promise, not to this stage.

## Hardness and cost

**Planning is NP-hard.** Reduce from PARTITION, the case of 0/1 knapsack where each value equals its weight and
the capacity is half the total. Given integers a_1 … a_n with sum S, build a night of two slots with ample
battery and an inverter of S/2 watts. Person i needs any one slot at a_i watts. The two slots must
carry S watts in total and neither can exceed S/2, so everyone can be served exactly when the integers split
into two equal halves. Checking a plan is fast, so the decision version is NP-complete.

Limiting energy alone would not be enough for this proof. With one energy budget and equal value inside each class,
taking the smallest needs first is optimal. The difficulty comes from fitting needs into slots.

| Step | Cost |
| --- | --- |
| Checker | O(people × T + T × Γ), 0.1 ms for 12 people |
| Greedy planner | At most T + 2 checks per person |
| Exact planner | Exponential in the worst case. O(people × T + T × Γ) variables |
| Quote | One plan, then 8 yes/no solves |

Planning time on one cloud core, eight random nights per size, both stages and the greedy starting plan included.
Reproduce with `python -m lastwatt.bench --scaling`:

| People | Median | Slowest | Proven optimal | No answer |
| --- | --- | --- | --- | --- |
| 12 | 0.66 s | 0.89 s | 8 of 8 | 0 |
| 24 | 0.87 s | 1.40 s | 8 of 8 | 0 |
| 40 (the most a hub accepts) | 1.54 s | 2.35 s | 7 of 8 | 0 |

The limit counts solver work, not clock time, so the same problem gives the same plan. The factor that turns
seconds into work was measured on this one machine. On a much slower one the 3 s kill in `supervisor.py` can come first,
and the greedy plan is used.

## Quote

A charged portable battery of B Wh raises both capacity and level by B. Because min(cap + B, b + B + s − u) =
min(cap, b + s − u) + B, every point of every curve rises by exactly B. A plan that worked still works, so
"is B enough?" flips from no to yes once and bisection in 100 Wh steps finds the point.

`beyond_help` lists critical and essential needs still refused with 20 kWh more. Usually the stay is too short or
the inverter is full. When two needs compete for the inverter, only the one left out is listed.

## Meters

For each outlet with declared draw P and noise unit σ = 3 W + 5% of P:

    z = (reading − P) / σ        S = max(0, S + min(z, 6) − 0.5)        alarm when S > 15

This is a one-sided CUSUM. One reading adds at most 5.5, so an alarm takes at least three high readings. The corrected
draw is 1.05 × the median of the last five readings, never above 5000 W.

Measured by `python -m lastwatt.bench` with one simulated reading a second across the catalogue's devices:

- 1 false alarm in 2,000 healthy device-hours. With 1.5 times the assumed noise the rate is far higher: 73 in 200 hours.
- A 20% overload was found after 7 readings (median) and 21 at most, in 400 trials.

Below about 9 W a 20% overload is inside the drift allowance and is not found. It is under 2 W.

## What can go wrong

| Situation | What happens |
| --- | --- |
| Battery already below reserve | No plan is safe. The planner raises `PlannerError`. The greedy plan is empty and fails the check |
| Solver finds nothing in time | `PlannerError`, and the caller uses the greedy planner |
| Solver finds a plan but no proof | The plan is used with `optimal = false`. It never ranks below the greedy plan |
| Solver or planner has a bug | The checker, which shares only data types with it, rejects the plan |
| Quote solve runs out of time | That size counts as too small, so the quote can be too large but never too small |
| A cycle has already missed a stretch | It can no longer be met tonight and is refused. Adding the person again with arrival "now" starts a new need |
| A meter sends one absurdly high sequence number | Later readings are set aside until the channel goes stale and the higher draw is assumed |

## What is not modelled

- Clouds beyond Γ, or a slot darker than lo_t. The guarantee covers Γ cloudy slots and nothing more.
- Start-up surges, battery ageing, temperature, charge-rate limits, and losses other than the inverter's. Solar input is
  taken after charging losses.
- Changes inside a half-hour. Draw and sun are treated as even within a slot.
- Devices that alternate between high and low draw. The alarm looks for a lasting rise, so a short peak that is
  offset by quiet spells is not reported even if it strains the inverter.
- Fairness inside a tier, beyond keeping earlier promises first.
- Comfort of interruption. If a running block must be moved, a full new run later also counts as meeting the need.
- Medical judgement. The tier is entered by a person.
