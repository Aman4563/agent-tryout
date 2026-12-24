# Results

> **Made-up data. No agent was run.** These pages show what a report looks like, not a result.

> **Not final.** 1 run waits for a person to read the change; 32 of 96 planned runs are in, 1 dropped, as each task is to be run 3 times.

pass@1 is how often one run solves a task: each task's share of solved runs, averaged over 8 tasks, with every repository weighing the same. In brackets is the 95% interval: with this few tasks, the rate on others like them could be anywhere in it.

| Config | pass@1 [95%] | If waiting runs were accepted | With the dropped tasks' runs | Runs done | Agent | Model | CLI | Run dates |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| fake-a | 88% [54–98] | 100% [65–100] | 80% [49–94] | 8 of 24 planned | fake | `made-up-model-a` | `0.0-made-up` | 2026-11-01 to 2026-11-03 |
| fake-b | 0% [0–35] | 0% [0–35] | 0% [0–33] | 8 of 24 planned, 1 dropped | fake | `made-up-model-b` | `0.0-made-up` | 2026-11-01 to 2026-11-03 |
| fake-c | 75% [43–89] | 75% [43–89] | 68% [38–85] | 8 of 24 planned | fake | `made-up-model-c` | `0.0-made-up` | 2026-11-01 to 2026-11-03 |
| fake-d | 50% [25–75] | 50% [25–75] | 50% [25–75] | 8 of 24 planned | fake | `made-up-model-d` | `0.0-made-up` | 2026-11-01 to 2026-11-03 |

- fake-a, waiting for a person: 1 of 8 runs. A waiting run passed the tests and counts as not solved until somebody has read it. If all were accepted, pass@1 would be 100% [65–100].
- fake-a, solved although the run had hit a limit: 1 of 7 (timeout 1).

Dropped from the test: beta-9 (flaky\_f2p; runs left out: 3, solved: 0). The headline leaves such a task out; the column beside it counts its runs as they were graded.

Rows are in name order, not ranked. What can be said between two is under differences, task by task, in the full report.

Campaigns: made-up-main, made-up-trial.

Intervals are 95%. For pass@1 and differences they are Wilson score intervals with the number of tasks as the sample size; for cost, the wider of that and resampled tasks. They say what other tasks like these could give, not tasks of another kind.

A difference is stated only if its interval leaves zero out and an exact sign-flip test agrees. Configs are listed by name, not ranked.

## All repos, weighted equally

| Config | pass@1 [95%] | Tasks | Runs | Runs solved | Runs not solved | Runs waiting for a person | Unstable runs | Cost per solved run [95%] | Median time | Agent | Model | CLI | Effort | Run dates |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| fake-a | 88% [54–98] | 8 of 8 | 8 of 24 planned | 7 | 0 | 1 | 0 | $0.32 [$0.27–$0.73] | 85 s | fake | `made-up-model-a` | `0.0-made-up` | default | 2026-11-01 to 2026-11-03 |
| fake-b | 0% [0–35] | 8 of 8 | 8 of 24 planned, 1 dropped | 0 | 8 | 0 | 1 | ∞ [$0.56–∞] | 85 s | fake | `made-up-model-b` | `0.0-made-up` | default | 2026-11-01 to 2026-11-03 |
| fake-c | 75% [43–89] | 8 of 8 | 8 of 24 planned | 6 | 2 | 0 | 0 | $0 (free model); API-equivalent $0.19 | 85 s | fake | `made-up-model-c` | `0.0-made-up` | default | 2026-11-01 to 2026-11-03 |
| fake-d | 50% [25–75] | 8 of 8 | 8 of 24 planned | 4 | 4 | 0 | 0 | n/a | 85 s | fake | `made-up-model-d` | `0.0-made-up` | default | 2026-11-01 to 2026-11-03 |

- fake-a, waiting for a person: 1 of 8 runs. A waiting run passed the tests and counts as not solved until somebody has read it. If all were accepted, pass@1 would be 100% [65–100].
- fake-a, solved although the run had hit a limit: 1 of 7 (timeout 1).
- fake-d has no known cost on: beta-2.

## alpha

| Config | pass@1 [95%] | Tasks | Runs | Runs solved | Runs not solved | Runs waiting for a person | Unstable runs | Cost per solved run [95%] | Median time | Agent | Model | CLI | Effort | Run dates |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| fake-a | 100% [51–100] | 4 of 4 | 4 of 12 planned | 4 | 0 | 0 | 0 | $0.28 [$0.27–$0.54] | 86 s | fake | `made-up-model-a` | `0.0-made-up` | default | 2026-11-01 to 2026-11-03 |
| fake-b | 0% [0–49] | 4 of 4 | 4 of 12 planned, 1 dropped | 0 | 4 | 0 | 0 | ∞ [$0.56–∞] | 86 s | fake | `made-up-model-b` | `0.0-made-up` | default | 2026-11-01 to 2026-11-03 |
| fake-c | 75% [30–95] | 4 of 4 | 4 of 12 planned | 3 | 1 | 0 | 0 | $0 (free model); API-equivalent $0.19 | 86 s | fake | `made-up-model-c` | `0.0-made-up` | default | 2026-11-01 to 2026-11-03 |
| fake-d | 50% [15–85] | 4 of 4 | 4 of 12 planned | 2 | 2 | 0 | 0 | $0.55 [$0.28–∞] | 86 s | fake | `made-up-model-d` | `0.0-made-up` | default | 2026-11-01 to 2026-11-03 |

- fake-a, solved although the run had hit a limit: 1 of 4 (timeout 1).

## beta

| Config | pass@1 [95%] | Tasks | Runs | Runs solved | Runs not solved | Runs waiting for a person | Unstable runs | Cost per solved run [95%] | Median time | Agent | Model | CLI | Effort | Run dates |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| fake-a | 75% [30–95] | 4 of 4 | 4 of 12 planned | 3 | 0 | 1 | 0 | $0.37 [$0.27–$1.14] | 84 s | fake | `made-up-model-a` | `0.0-made-up` | default | 2026-11-01 to 2026-11-03 |
| fake-b | 0% [0–49] | 4 of 4 | 4 of 12 planned | 0 | 4 | 0 | 1 | ∞ [$0.56–∞] | 84 s | fake | `made-up-model-b` | `0.0-made-up` | default | 2026-11-01 to 2026-11-03 |
| fake-c | 75% [30–95] | 4 of 4 | 4 of 12 planned | 3 | 1 | 0 | 0 | $0 (free model); API-equivalent $0.19 | 84 s | fake | `made-up-model-c` | `0.0-made-up` | default | 2026-11-01 to 2026-11-03 |
| fake-d | 50% [15–85] | 4 of 4 | 4 of 12 planned | 2 | 2 | 0 | 0 | n/a | 84 s | fake | `made-up-model-d` | `0.0-made-up` | default | 2026-11-01 to 2026-11-03 |

- fake-a, waiting for a person: 1 of 4 runs. A waiting run passed the tests and counts as not solved until somebody has read it. If all were accepted, pass@1 would be 100% [51–100].
- fake-d has no known cost on: beta-2.

![pass@1: how often one run solves a task](figures/pass1.svg)

| Config | pass@1 [95%] |
| --- | --- |
| fake-a | 88% [54–98] |
| fake-b | 0% [0–35] |
| fake-c | 75% [43–89] |
| fake-d | 50% [25–75] |

## Other ways to count

| Config | pass@1 [95%] | Without the tasks with weak tests | With the set-aside tests counted |
| --- | --- | --- | --- |
| fake-a | 88% [54–98] | 83% [47–97] | 88% [54–98] |
| fake-b | 0% [0–35] | 0% [0–40] | 0% [0–35] |
| fake-c | 75% [43–89] | 100% [60–100] | 63% [34–83] |
| fake-d | 50% [25–75] | 67% [34–86] | 50% [25–75] |

Weak tests: those of alpha-1, beta-1 miss an obvious mistake, so a run can pass there without being right.

Set aside: some tests of beta-2 ask for more than the issue tells, so they do not decide above. In this column a run must pass them too; where its test run could not tell, it has not.

## Differences, task by task

![Differences](figures/paired.svg)

| Pair | Tasks both ran | Difference [95%] | Won / tied / lost | Waiting |
| --- | --- | --- | --- | --- |
| fake-a and fake-b | 8 | fake-a ahead of fake-b by 88 points [19–99] | 7 / 1 / 0 | 1 and 0 |
| fake-a and fake-c | 8 | too few tasks to tell | – | 1 and 0 |
| fake-a and fake-d | 8 | too few tasks to tell | – | 1 and 0 |
| fake-c and fake-b | 8 | fake-c ahead of fake-b by 75 points [7–91] | 6 / 2 / 0 | 0 and 0 |
| fake-b and fake-d | 8 | too few tasks to tell | – | 0 and 0 |
| fake-c and fake-d | 8 | too few tasks to tell | – | 0 and 0 |

## Cost

![Share solved against cost](figures/cost_vs_pass.svg)

| Config | pass@1 [95%] | Cost per solved run [95%] |
| --- | --- | --- |
| fake-a | 88% [54–98] | $0.32 [$0.27–$0.73] |
| fake-b | 0% [0–35] | ∞ [$0.56–∞] |
| fake-c | 75% [43–89] | $0 (free model); API-equivalent $0.19 |
| fake-d | 50% [25–75] | n/a |

## How runs ended

![How runs ended](figures/failure_modes.svg)

| Ending | fake-a | fake-b | fake-c | fake-d |
| --- | --- | --- | --- | --- |
| solved | 7 | 0 | 6 | 4 |
| waiting for a person | 1 | 0 | 0 | 0 |
| gate fired | 0 | 1 | 0 | 0 |
| timeout | 0 | 1 | 0 | 0 |
| no change | 0 | 1 | 0 | 0 |
| does not build | 0 | 0 | 0 | 0 |
| regression | 0 | 0 | 0 | 0 |
| incomplete | 0 | 5 | 1 | 0 |
| passed, then turned down | 0 | 0 | 0 | 1 |
| tests never ended | 0 | 0 | 0 | 1 |
| out of memory | 0 | 0 | 1 | 0 |
| out of budget | 0 | 0 | 0 | 1 |
| over a size limit | 0 | 0 | 0 | 1 |
| the model's service failed | 0 | 0 | 0 | 0 |
| the model's service refused a request | 0 | 0 | 0 | 0 |
| harness error (not counted) | 0 | 0 | 1 | 0 |
| rate limited (not counted) | 0 | 0 | 0 | 0 |
| run again (not counted) | 0 | 0 | 0 | 0 |
| of all these: had hit a limit | 1 | 1 | 1 | 2 |

## Process

Medians over runs; a `share` is the part of the runs. Each is taken over the runs that measured it, shown in brackets out of all runs.

| Measure | fake-a | fake-b | fake-c | fake-d |
| --- | --- | --- | --- | --- |
| steps | 8 (7 of 8) | 6.5 (8 of 8) | 7 (8 of 8) | not measured (0 of 8) |
| turns | 3 (7 of 8) | 3 (8 of 8) | 3 (8 of 8) | not measured (0 of 8) |
| tool errors | 1 (7 of 8) | 1 (8 of 8) | 1 (8 of 8) | not measured (0 of 8) |
| tool error rate | 0.2 (7 of 8) | 0.2 (8 of 8) | 0.2 (8 of 8) | not measured (0 of 8) |
| wasted repeats | 0 (7 of 8) | 0 (8 of 8) | 0 (8 of 8) | not measured (0 of 8) |
| wasted reruns | 0 (7 of 8) | 0 (8 of 8) | 0 (8 of 8) | not measured (0 of 8) |
| reverted edits | not measured (0 of 8) | not measured (0 of 8) | not measured (0 of 8) | not measured (0 of 8) |
| share with ran tests | 1 (7 of 8) | 1 (8 of 8) | 1 (8 of 8) | not measured (0 of 8) |
| time to first edit s | 12.5 (7 of 8) | 12.5 (8 of 8) | 12.5 (8 of 8) | not measured (0 of 8) |
| blocked egress | 0 (7 of 8) | 0 (8 of 8) | 0 (8 of 8) | not measured (0 of 8) |
| share with retrieval attempts | 0.1429 (7 of 8) | 0 (8 of 8) | 0 (8 of 8) | not measured (0 of 8) |

## Grader

Every result is tested twice, and a third time if the two disagree. Agreeing: 31 of 32. Unstable: 1.

## Only tasks newer than the training data of `made-up-model-a`

The fixes of the other 4 of 8 tasks may have been public before its training data ended, so it may have seen them.

| Config | pass@1 [95%] | Tasks | Runs | Runs solved | Runs not solved | Runs waiting for a person | Unstable runs | Cost per solved run [95%] | Median time | Agent | Model | CLI | Effort | Run dates |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| fake-a | 75% [30–95] | 4 of 4 | 4 of 12 planned | 3 | 0 | 1 | 0 | $0.37 [$0.27–$1.14] | 84 s | fake | `made-up-model-a` | `0.0-made-up` | default | 2026-11-01 to 2026-11-03 |
| fake-b | 0% [0–49] | 4 of 4 | 4 of 12 planned | 0 | 4 | 0 | 1 | ∞ [$0.56–∞] | 84 s | fake | `made-up-model-b` | `0.0-made-up` | default | 2026-11-01 to 2026-11-03 |
| fake-c | 75% [30–95] | 4 of 4 | 4 of 12 planned | 3 | 1 | 0 | 0 | $0 (free model); API-equivalent $0.19 | 84 s | fake | `made-up-model-c` | `0.0-made-up` | default | 2026-11-01 to 2026-11-03 |
| fake-d | 50% [15–85] | 4 of 4 | 4 of 12 planned | 2 | 2 | 0 | 0 | n/a | 84 s | fake | `made-up-model-d` | `0.0-made-up` | default | 2026-11-01 to 2026-11-03 |

- fake-a, waiting for a person: 1 of 4 runs. A waiting run passed the tests and counts as not solved until somebody has read it. If all were accepted, pass@1 would be 100% [51–100].
- fake-d has no known cost on: beta-2.

## Training data

The end of the training data is not known here for `made-up-model-b`, `made-up-model-c`, `made-up-model-d`, so the fixes of these tasks may have been seen in training.

## Excluded

Left out of the tables above.

| Kind | Which | Why |
| --- | --- | --- |
| campaign | made-up-trial | not a headline campaign; runs left out: 1, solved: 1 |
| task | alpha-9 | made-up: its image no longer builds |
| task | beta-9 | flaky\_f2p; runs left out: 3, solved: 0 |
| dropped job | alpha-2.fake-b | `made-up: out of attempts, see https://example.invalid :tada:` |
| amendment | 2026-11-02 | made-up amendment |

## Spot-check

made-up-main: no spot-check recorded.

## To repeat the test

made-up-main:

| What | Value |
| --- | --- |
| planned runs of each task | 3 |
| time limit of a run | 1800 s |
| time limit of the tests | 600 s |
| sha256 of the frozen tasks | `dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd` |
| version of this tool | `0000000000000000000000000000000000000000000000000000000000000000` |
| images | `sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc` |
| fake-a: CLI | `0.0-made-up sha256 ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff` |
| fake-a: model asked for | `made-up-model-a` |
| fake-a: hosted by | `Made-up Host` |
| fake-a: token budget, in and out | 2000000 and 200000 |
| fake-a: context and output limit | 128000 and 16000 |
| fake-a: extra arguments | none |
| fake-a: most turns | not set |
| fake-a: most spent | not set |
| fake-b: CLI | `0.0-made-up sha256 ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff` |
| fake-b: model asked for | `made-up-model-b` |
| fake-b: hosted by | `Made-up Host` |
| fake-b: token budget, in and out | 2000000 and 200000 |
| fake-b: context and output limit | 128000 and 16000 |
| fake-b: extra arguments | none |
| fake-b: most turns | not set |
| fake-b: most spent | not set |
| fake-c: CLI | `0.0-made-up sha256 ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff` |
| fake-c: model asked for | `made-up-model-c` |
| fake-c: hosted by | not recorded |
| fake-c: token budget, in and out | not recorded |
| fake-c: context and output limit | not recorded |
| fake-c: extra arguments | none |
| fake-c: most turns | not set |
| fake-c: most spent | not set |
| fake-d: CLI | `0.0-made-up sha256 ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff` |
| fake-d: model asked for | `made-up-model-d` |
| fake-d: hosted by | not recorded |
| fake-d: token budget, in and out | not recorded |
| fake-d: context and output limit | not recorded |
| fake-d: extra arguments | none |
| fake-d: most turns | not set |
| fake-d: most spent | not set |

The runs themselves are in the Release asset `runs-made-up-main.tar.gz`. The page of a task has its base commit, the page of a run its image and tokens.

made-up-trial:

| What | Value |
| --- | --- |
| planned runs of each task | 1 |
| time limit of a run | 1800 s |
| time limit of the tests | 600 s |
| sha256 of the frozen tasks | `dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd` |
| version of this tool | `0000000000000000000000000000000000000000000000000000000000000000` |
| images | `sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc` |
| fake-a: CLI | `0.0-made-up sha256 ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff` |
| fake-a: model asked for | `made-up-model-a` |
| fake-a: hosted by | `Made-up Host` |
| fake-a: token budget, in and out | 2000000 and 200000 |
| fake-a: context and output limit | 128000 and 16000 |
| fake-a: extra arguments | none |
| fake-a: most turns | not set |
| fake-a: most spent | not set |

The runs themselves are in the Release asset `runs-made-up-trial.tar.gz`. The page of a task has its base commit, the page of a run its image and tokens.

## Manifests

| Campaign | sha256 |
| --- | --- |
| made-up-main | ca07187995141248cb2bce0b62e7fe983d980b113e430a8899aca45c6c5a6db5 |
| made-up-trial | none |

## Tasks

[alpha-1](tasks/alpha-1.md), [alpha-2](tasks/alpha-2.md), [alpha-3](tasks/alpha-3.md), [alpha-4](tasks/alpha-4.md), [beta-1](tasks/beta-1.md), [beta-2](tasks/beta-2.md), [beta-3](tasks/beta-3.md), [beta-4](tasks/beta-4.md), [beta-9](tasks/beta-9.md)

---

Made-up data. No agent was run. `tryout report` refuses synthetic runs, so only the report's own tests can build this.
