# Check: do the intervals hold with few tasks?

A simulation of the method on 2026-12-24. No agent was run and none of these numbers says anything
about one. `uv run python scripts/interval_coverage.py` prints every table again.

The project has 7 tasks so far. A 95% interval should hold the true value in 95 of 100 repeats of
the whole experiment. These are the shares that did.

## Result

- **The percentile interval is far too narrow with few tasks.** With 7 tasks and a true rate of 0.1
  or 0.9 it holds the truth in 49% to 88% of cases, not 95%. With 20 tasks it is 87% to 94%, with 40
  91% to 96%. At a rate of 0.5 it is 87% to 90% with 7 tasks and 92% or more from 14.
- **When all tasks agree it has no width**, such as 100% [100-100] after 7 of 7. The true rate could
  still be 65%. If tasks are solved always or never, this happens in 47% of cases at 7 tasks and a
  rate of 0.9.
- **More runs per task help little**, and not at all if a task is solved always or never. More tasks
  help.
- **The Wilson interval, counting each task once, holds in at least 94% of cases in every row**, and
  always has a width. When runs of a task disagree it is wider than needed (98% to 100%).
- **Two equal agents are called different too often by the percentile interval alone:** in up to 14%
  of cases with 6 or 7 tasks, instead of 5%. Asking for 6 tasks with a winner brings that to 4% when
  both ran a task equally often, but leaves 13% at 5 runs against 3. Asking for p <= 0.05 as well
  brings it to 4%, so `distinguishable` asks for both.

## Recommendation

| Shown | Use | Instead of |
|---|---|---|
| Solve rate | `rate_interval` | `bootstrap(scores, pass1)` |
| Cost per solved run | `cost_interval` | `bootstrap(scores, cost_per_resolved)` |
| "A is ahead of B" | `distinguishable` | a percentile interval without zero |
| Range of the difference | `wide` | `lo` and `hi` |

**The smallest number of tasks is 6, and they must have a winner.** Two equal agents give all of m
such tasks to the same side with a chance of 2 / 2^m. That is 6.3% for 5 tasks and 3.1% for 6, so with
fewer than 6 no result is rare enough. `distinguishable` is false below that. Ties do not count: 3
wins and 4 ties in 7 tasks give a percentile interval above zero, but p = 0.25. One loss can also
spoil it: 6 wins and 1 loss give p = 0.125.

6 is the least that can work, not enough to work well. With 3 runs each and a true gap of 40 points
(0.7 against 0.3), 7 tasks show it in 19% to 37% of cases, 14 in 62% to 91% and 20 in 84% to 98%. With
1 run each, only 40 tasks, the most tried, pass 90%. Smaller gaps need more.

## What was simulated

The true rate is the mean chance of solving over all tasks the project could have had, not only over
the tasks at hand. How the chance varies between tasks is unknown, so three cases are shown: the
same for every task, varied (a beta distribution with half of the variance possible), and fixed,
where a task is solved in every run or in none.

20,000 data sets per cell for rates, which leaves an error of about 0.3 points at 95% and 0.7 at 50%
(two standard errors); 5,000 for comparisons; 2,000 for two repos and for cost. The
percentile interval of a rate is computed exactly, as if from endless resamples; the others use 2,000
resamples. "3 to 5" draws the number of runs of each task at random.

P is the percentile interval and W is Wilson, each followed by the runs per task. Values are
percentages, widths are percentage points for 3 runs, and "All agree" is the share of data sets, with 3
runs, in which every task had the same result.

### Rate, same chance for every task

| Tasks | True rate | P 1 | P 3 | P 5 | P 3 to 5 | W 1 | W 3 | W 5 | W 3 to 5 | All agree | P width | W width |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 7 | 0.1 | 49.9 | 87.5 | 85.3 | 86.5 | 97.4 | 99.7 | 100.0 | 99.9 | 10.7 | 19 | 45 |
| 7 | 0.5 | 87.4 | 88.3 | 87.8 | 88.4 | 98.3 | 100.0 | 100.0 | 100.0 | 0.1 | 37 | 59 |
| 7 | 0.9 | 50.0 | 87.2 | 85.0 | 86.6 | 97.5 | 99.7 | 100.0 | 99.9 | 10.9 | 19 | 45 |
| 14 | 0.1 | 76.4 | 92.1 | 92.5 | 90.8 | 95.8 | 99.8 | 100.0 | 100.0 | 1.1 | 16 | 32 |
| 14 | 0.5 | 94.5 | 94.0 | 93.5 | 92.1 | 94.5 | 100.0 | 100.0 | 100.0 | 0.0 | 28 | 46 |
| 14 | 0.9 | 76.1 | 92.6 | 92.5 | 91.0 | 95.3 | 99.7 | 100.0 | 99.9 | 1.1 | 17 | 32 |
| 20 | 0.1 | 87.9 | 93.9 | 94.3 | 92.4 | 95.7 | 99.8 | 100.0 | 100.0 | 0.2 | 14 | 27 |
| 20 | 0.5 | 95.9 | 94.8 | 94.1 | 93.0 | 95.9 | 100.0 | 100.0 | 100.0 | 0.0 | 24 | 40 |
| 20 | 0.9 | 87.7 | 93.9 | 94.2 | 92.6 | 95.5 | 99.8 | 100.0 | 100.0 | 0.2 | 14 | 27 |
| 40 | 0.1 | 91.5 | 95.6 | 95.1 | 93.7 | 94.4 | 99.9 | 100.0 | 100.0 | 0.0 | 10 | 19 |
| 40 | 0.5 | 96.3 | 95.4 | 95.1 | 94.1 | 96.3 | 99.9 | 100.0 | 100.0 | 0.0 | 18 | 29 |
| 40 | 0.9 | 91.5 | 95.5 | 95.0 | 93.3 | 94.0 | 99.9 | 100.0 | 100.0 | 0.0 | 10 | 19 |

### Rate, chance varies between tasks

| Tasks | True rate | P 1 | P 3 | P 5 | P 3 to 5 | W 1 | W 3 | W 5 | W 3 to 5 | All agree | P width | W width |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 7 | 0.1 | 49.1 | 72.8 | 66.2 | 71.5 | 97.3 | 97.3 | 98.2 | 97.9 | 26.6 | 23 | 44 |
| 7 | 0.5 | 86.9 | 89.0 | 89.8 | 90.0 | 98.3 | 99.0 | 99.2 | 99.0 | 0.0 | 54 | 58 |
| 7 | 0.9 | 50.3 | 72.8 | 65.9 | 71.6 | 97.5 | 97.3 | 98.4 | 97.9 | 26.5 | 23 | 44 |
| 14 | 0.1 | 75.7 | 82.6 | 82.1 | 82.0 | 95.4 | 97.6 | 98.8 | 98.5 | 6.7 | 21 | 32 |
| 14 | 0.5 | 94.2 | 94.0 | 93.6 | 93.1 | 94.2 | 98.9 | 99.1 | 98.8 | 0.0 | 41 | 46 |
| 14 | 0.9 | 76.9 | 82.4 | 82.4 | 82.2 | 95.8 | 97.7 | 98.7 | 98.4 | 6.9 | 21 | 32 |
| 20 | 0.1 | 87.8 | 88.3 | 87.4 | 87.2 | 95.6 | 97.9 | 98.8 | 98.3 | 2.1 | 19 | 27 |
| 20 | 0.5 | 95.8 | 94.5 | 94.3 | 93.8 | 95.8 | 98.8 | 98.9 | 98.8 | 0.0 | 35 | 40 |
| 20 | 0.9 | 87.6 | 88.2 | 87.0 | 87.7 | 95.5 | 97.6 | 98.8 | 98.6 | 2.0 | 19 | 27 |
| 40 | 0.1 | 91.5 | 93.1 | 92.6 | 91.3 | 94.5 | 98.7 | 98.9 | 98.6 | 0.1 | 14 | 19 |
| 40 | 0.5 | 96.4 | 95.0 | 94.7 | 94.4 | 96.4 | 98.4 | 98.7 | 98.6 | 0.0 | 25 | 29 |
| 40 | 0.9 | 91.5 | 92.7 | 92.0 | 92.1 | 94.3 | 98.6 | 98.7 | 98.8 | 0.1 | 14 | 19 |

### Rate, tasks solved always or never

| Tasks | True rate | P 1 | P 3 | P 5 | P 3 to 5 | W 1 | W 3 | W 5 | W 3 to 5 | All agree | P width | W width |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 7 | 0.1 | 49.0 | 50.0 | 49.2 | 49.4 | 97.4 | 97.5 | 97.3 | 97.4 | 47.5 | 25 | 44 |
| 7 | 0.5 | 87.8 | 87.2 | 87.3 | 87.4 | 98.5 | 98.5 | 98.4 | 98.5 | 1.5 | 62 | 57 |
| 7 | 0.9 | 49.1 | 49.9 | 49.8 | 49.8 | 97.3 | 97.3 | 97.5 | 97.5 | 47.4 | 25 | 44 |
| 14 | 0.1 | 76.8 | 76.3 | 76.2 | 76.9 | 95.3 | 95.6 | 95.7 | 95.7 | 22.8 | 24 | 31 |
| 14 | 0.5 | 94.3 | 94.1 | 94.2 | 94.4 | 94.3 | 94.1 | 94.2 | 94.4 | 0.0 | 50 | 45 |
| 14 | 0.9 | 76.3 | 76.1 | 76.1 | 75.8 | 95.8 | 95.6 | 95.6 | 95.6 | 22.9 | 24 | 31 |
| 20 | 0.1 | 88.0 | 87.5 | 87.5 | 87.7 | 95.7 | 95.7 | 95.8 | 95.8 | 12.2 | 22 | 26 |
| 20 | 0.5 | 96.0 | 95.8 | 95.8 | 95.9 | 96.0 | 95.8 | 95.8 | 95.9 | 0.0 | 40 | 39 |
| 20 | 0.9 | 87.4 | 88.0 | 87.8 | 87.7 | 95.8 | 95.5 | 95.8 | 95.5 | 11.8 | 22 | 26 |
| 40 | 0.1 | 91.3 | 91.2 | 91.6 | 91.7 | 94.3 | 94.5 | 94.6 | 94.4 | 1.5 | 17 | 19 |
| 40 | 0.5 | 96.1 | 96.2 | 96.5 | 96.1 | 96.1 | 96.2 | 96.5 | 96.1 | 0.0 | 30 | 29 |
| 40 | 0.9 | 91.3 | 91.6 | 91.2 | 91.4 | 94.3 | 94.0 | 94.4 | 94.0 | 1.6 | 17 | 19 |

### Two agents

"Wrong" is how often two equal agents were called different (the worst of four cases: rates 0.1 and
0.5, with the same chance for every task or with easy and hard tasks of their own). "Found" is how
often a gap of 40 points was seen, over two cases. "Holds" is the lowest share over all six.

| Runs | Tasks | Wrong: interval | Wrong: and 6 differ | Wrong: and p <= 0.05 | Found: 6 differ | Found: and p <= 0.05 | P holds | Wide holds |
|---|---|---|---|---|---|---|---|---|
| 1 and 1 | 6 | 11.7 | 0.0 | 0.0 | 1 to 1 | 1 to 1 | 87.4 | 99.5 |
| 1 and 1 | 7 | 11.3 | 0.4 | 0.3 | 5 to 6 | 4 to 5 | 82.1 | 99.3 |
| 1 and 1 | 14 | 4.5 | 3.1 | 1.8 | 48 to 49 | 37 to 39 | 93.2 | 99.4 |
| 1 and 1 | 20 | 4.1 | 4.0 | 2.4 | 68 to 69 | 59 to 60 | 93.4 | 99.2 |
| 1 and 1 | 40 | 4.6 | 4.6 | 2.9 | 95 to 95 | 92 to 93 | 95.4 | 99.3 |
| 3 and 3 | 6 | 12.2 | 1.5 | 0.4 | 15 to 24 | 8 to 17 | 86.0 | 99.9 |
| 3 and 3 | 7 | 11.6 | 4.0 | 1.3 | 32 to 52 | 19 to 37 | 86.9 | 99.9 |
| 3 and 3 | 14 | 6.6 | 6.6 | 2.9 | 75 to 96 | 62 to 91 | 91.2 | 100.0 |
| 3 and 3 | 20 | 7.1 | 5.7 | 3.4 | 88 to 99 | 84 to 98 | 92.9 | 99.9 |
| 3 and 3 | 40 | 5.8 | 5.7 | 3.8 | 99 to 100 | 99 to 100 | 94.2 | 100.0 |
| 5 and 3 | 6 | 13.7 | 11.9 | 2.7 | 25 to 81 | 12 to 43 | 86.3 | 100.0 |
| 5 and 3 | 7 | 13.1 | 12.6 | 3.9 | 46 to 86 | 26 to 66 | 86.9 | 99.9 |
| 5 and 3 | 14 | 8.3 | 8.3 | 4.7 | 80 to 99 | 72 to 97 | 91.6 | 99.9 |
| 5 and 3 | 20 | 8.7 | 7.5 | 5.1 | 90 to 100 | 87 to 100 | 91.3 | 99.9 |
| 5 and 3 | 40 | 6.8 | 6.8 | 5.0 | 100 to 100 | 100 to 100 | 93.2 | 99.9 |

`p_value` counts all ways to swap the two agents' results per task. It is exact when both ran a task
equally often. With 5 runs against 3 it came to 5.1% at worst, which is 5% within the error here.

### Two repos with equal weight, 3 runs

| Tasks | True rates | P | W |
|---|---|---|---|
| 7 and 7 | 0.1 and 0.1 | 79.6 | 95.8 |
| 7 and 7 | 0.5 and 0.5 | 92.2 | 97.5 |
| 7 and 7 | 0.1 and 0.9 | 93.3 | 99.7 |
| 7 and 20 | 0.1 and 0.1 | 85.5 | 96.6 |
| 7 and 20 | 0.5 and 0.5 | 92.0 | 98.4 |
| 7 and 20 | 0.1 and 0.9 | 85.2 | 98.8 |

### Cost per solved run, 3 runs

A run costs about $1, varies a lot (log-normal, sigma 0.8), and costs half as much again when it fails.

| Model | Tasks | True rate | P | Wider of the two | None solved |
|---|---|---|---|---|---|
| varied | 7 | 0.1 | 72.3 | 98.8 | 26.1 |
| varied | 7 | 0.5 | 89.5 | 94.0 | 0.1 |
| varied | 7 | 0.9 | 83.9 | 95.0 | 0.0 |
| varied | 14 | 0.1 | 82.5 | 99.4 | 6.6 |
| varied | 14 | 0.5 | 93.1 | 95.2 | 0.0 |
| varied | 14 | 0.9 | 88.9 | 92.5 | 0.0 |
| varied | 20 | 0.1 | 89.0 | 99.2 | 2.1 |
| varied | 20 | 0.5 | 93.7 | 94.5 | 0.0 |
| varied | 20 | 0.9 | 90.9 | 92.5 | 0.0 |
| varied | 40 | 0.1 | 92.8 | 98.6 | 0.0 |
| varied | 40 | 0.5 | 94.8 | 95.0 | 0.0 |
| varied | 40 | 0.9 | 93.0 | 93.0 | 0.0 |
| fixed | 7 | 0.1 | 49.9 | 98.3 | 48.4 |
| fixed | 7 | 0.5 | 89.2 | 90.6 | 0.5 |
| fixed | 7 | 0.9 | 83.0 | 94.1 | 0.0 |
| fixed | 14 | 0.1 | 77.3 | 99.3 | 22.0 |
| fixed | 14 | 0.5 | 93.0 | 93.2 | 0.0 |
| fixed | 14 | 0.9 | 88.5 | 90.8 | 0.0 |
| fixed | 20 | 0.1 | 87.4 | 99.1 | 11.7 |
| fixed | 20 | 0.5 | 93.3 | 93.3 | 0.0 |
| fixed | 20 | 0.9 | 90.5 | 91.1 | 0.0 |
| fixed | 40 | 0.1 | 91.1 | 97.2 | 1.5 |
| fixed | 40 | 0.5 | 93.7 | 93.7 | 0.0 |
| fixed | 40 | 0.9 | 92.3 | 92.3 | 0.0 |

`cost_interval` takes the wider end of two intervals on each side: resampling, and the interval of
the solve rate. The second alone held in only about 65% of cases at a rate of 0.9, because the spend
varies too. The wider of the two still falls short in places (90.6% at worst). When nothing is solved,
resampling gives [infinite, infinite], while this gives a finite lower end.

## Limits

- Tasks are treated as a random draw. Real ones come from one project and one period.
- Tasks left out for a reason tied to how hard they are would shift the rate, and no interval shows
  that. So a task without a usable run raises an error, and a comparison lists the tasks that only
  one side ran.
- Real costs may vary more than here.
