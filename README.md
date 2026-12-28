# agent-tryout: which coding agent fits your codebase?

> **In development.** The task miner, the test environments, the sandbox, the grader and the runner of
> a campaign work today. No agent has been measured with it yet, so there are no results here.

agent-tryout turns a repository's own merged pull requests into tasks for command-line coding agents:
the agent gets the issue and the code from before the fix, and the pull request's tests, which it
never sees, judge its patch. It shows how an agent does on your code instead of on a public
benchmark.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/tasks-dark.svg">
  <img src="docs/images/tasks-light.svg" width="640" alt="Of 191 pull requests merged into click in 2026, 168 were left out, 16 became tasks but were dropped after a closer check, and 7 were kept, 3 of them with weak tests.">
</picture>

*Every pull request that [click](https://github.com/pallets/click) merged from 1 January to 21 December 2026. Most
don't make a fair test, and each one left out has its reason on record.*

## How it works

```mermaid
flowchart TD
    PR[Merged pull request] --> F{Usable<br/>as a task?}
    F -- no --> L[Logged with the reason]
    F -- yes --> S[Split]
    S --> T[Task: issue text and<br/>code before the fix]
    S --> H[Kept apart:<br/>the fix and its tests]
    LOCK[The commit's lockfile] --> IMG[Offline image with the<br/>dependencies of that day]
    T -.-> A[Agent works in<br/>a locked-down container]
    IMG -.-> A
    A -.-> P[Its patch]
    P --> G[Hidden tests run in a fresh<br/>container without a network]
    H --> G
    IMG --> G
    G --> R[Verdict]
```

Solid arrows work today, dotted ones do not yet. OpenCode goes all the way to a verdict, but only on a
small sample project so far, with a scripted stand-in for its model. A usable pull request closes one
issue that is older than the work on it, and changes both source and tests.

## What works now

The first repository is [pallets/click](https://github.com/pallets/click).

- **Mining.** Of 191 pull requests merged from 1 January to 21 December 2026, 23 became tasks. The
  reason for each of the other 168 is logged; most often the pull request changed no tests (88). Ten
  reasons and five task texts were checked against GitHub: the reasons were right and no text gave
  the fix away, but only 3 of the 5 fully covered what the hidden tests ask for.
  [How it was checked](checks/m2-miner-click.md)
- **Environments.** All 23 starting commits have an image, 12 in total, built from the lockfile of
  that commit. click's own suite loads in every one, without a network: 1,365 tests pass at the
  oldest, 2,703 at the newest. One of click's tests has a race and fails now and then.
  [Per-commit results](checks/m3-click-builds.md)
- **Validation.** `tryout validate` runs each task's hidden tests without the fix (2 runs) and
  with it (20 runs), leaves out tests that are not steady, sets aside those that ask for more than
  the issue tells, and tries an incomplete fix and small faults to see whether the tests notice. 7
  of the 23 click tasks pass, fewer than the 10 aimed for, and 3 of the 7 have weak tests. Four of
  the seven incomplete fixes (3482, 3484, 3642, 3653) score the same as no fix at all, so they add
  little. The 7 are in `tasks/click/` in full; for the others only the result is kept. [Rules and
  results](checks/m4-click-validation.md)
- **Grading.** A patch is judged by the hidden tests on a fresh copy of the code. Changes to tests
  and to files that steer the test runner are left out first, and gates look for code that knows it
  is being tested, for tests that were silenced and for use of the web. Every patch is tested twice,
  and a third time if the two disagree. One that passes but looks odd is counted apart until a person
  has read it. The real fix of each of the 7 tasks is solved; of the scripted cheats on a sample
  project, none is. [What it checks, and which
  cheats it cannot see](checks/m6-grader.md)
- **Sandbox.** An agent's container has a read-only system, no capabilities, limits on memory,
  processors and processes, and one way out: a proxy that lets through named hosts only. A scripted
  stand-in for an agent runs through all of it in CI.
- **A model without its key.** OpenCode 1.19.6 works in that container without the internet. A small
  relay beside it holds the key, takes chat requests for one model only, and ends the run when its
  budget of tokens is used up. When the service has no room, the relay waits and writes down for how
  long. So far the model behind it was a script; no request has gone to the real one.
  [Why the service's terms allow this](docs/terms.md), [the first real run, step by
  step](docs/live-trial.md)
- **The agent's log.** What OpenCode writes down becomes a list of what it did: every call, edit,
  error and reply. What the log cannot tell is "not measured", and a run whose log cannot be read
  to its end waits for a person. Solved or not is decided by our own graders on the final change,
  in a container that the agent never touched; a web tool call seen in the agent's log also fails the
  run. Steps, tools, model names and what the agent did,
  use of the web included, are read from its own log and could be forged by a hostile agent. Tokens
  and refusals come from the relay, which the agent cannot write to; if the relay neither ended the
  run nor saw a failure, the exit code and the agent's log tell how it ended. This was
  built on [18 logs of the real OpenCode, with replies from a
  script](tests/fixtures/cli/opencode/1.19.6/scripted/README.md).
- **The task list is fixed before the first run.** `tryout freeze` writes the hash of every task to
  [`tasks/frozen.json`](tasks/frozen.json), so that tasks cannot be chosen after seeing results. The 7
  click tasks are frozen, 8 short of the 15 wanted. The first campaign is
  [`campaigns/click-1.yaml`](campaigns/click-1.yaml): three passes over them.
- **Campaigns.** `tryout run` gives every task to the agent several times and grades each run. It works
  alone, for days if the model's free allowance is used up, and can be stopped at any moment: tests
  kill it in every state it can be in, start it again, and find each job with one result and nothing
  left behind. So far that was with a scripted agent, and with OpenCode and a scripted model. [How to
  run one](docs/campaign.md)
- **Statistics.** Solve rates, cost per solved run and task-by-task comparisons, with intervals. In a
  simulation the usual bootstrap interval held the true rate in as few as 49% of cases with 7 tasks,
  not 95%, so a wider one is there too. Two agents are never told apart on fewer than 6 tasks with a
  winner. [Simulation](checks/m8-interval-coverage.md)
- **Secrets.** What a run leaves behind is cleared of credentials and account details and then
  scanned, before it is kept.

## What does not exist yet

- Any result: no agent has run on the mined tasks. The report is built and tested on made-up runs
  only.
- A run with a real model. OpenCode has only worked with a scripted one. Claude Code and Grok need a
  paid subscription and are left out for now.
- A second repository.

## What is protected, and what is not

The agent is treated as untrusted: it may look for the answer, or change what judges it.

| Risk | Today |
|---|---|
| Reading the fix from git history | The workspace is one fresh commit, with no remote and no tags |
| Reading the fix or the hidden tests from the image | Images hold dependencies only; the build fails if the project itself can be imported from one |
| Looking the fix up online | Only the hosts on the agent's list can be reached. For OpenCode that list is empty |
| Taking the key of the model, or using more than its share | The key never enters the agent's container. The relay sends requests for one model only, within the budget of the run, and stops a reply that holds the key |
| Taking the place of the test tools | In the click images, Python can import nothing from the workspace's `src/` but click itself |
| Ending the tests early or breaking them | A run whose exit code, report and last line of output disagree is not believed; one that ends early shows which tests are missing, or lacks that line |
| Changing the tests or their settings | An agent's edits to them are left out, and the tests run on files that the code under test cannot write. Changing the tests in memory, or running a changed copy, is not prevented |
| Code that acts differently under test | Known ways to ask for the test runner fail the run; with other mentions of it, a pass does not count until a person has read the change |

Not protected:

- Code under test runs in the same process as the tests. A program that takes care can still write a
  passing report, or notice the tests in a way that no pattern knows.
  [More of these](checks/m6-grader.md#cheats-that-the-gates-cannot-see)
- A model may have seen the fix in training. Tasks from 2026 make that less likely, not impossible.
- Containers share the host's kernel. This is no defense against someone with a container escape.
- What an agent reads goes to the service that runs its model, and to any host it may reach.

## Try it

You need [uv](https://docs.astral.sh/uv/), git, [gitleaks](https://github.com/gitleaks/gitleaks) and
Docker on an arm64 machine, such as a Mac with Apple silicon. The first run downloads the base images.

```sh
git clone https://github.com/Aman4563/agent-tryout.git
cd agent-tryout
uv sync

# Build click's dependencies as they were at one commit
uv run tryout build --repo click --commit 4f776f287abe8ccccad8085ecfd8e1dbf33466f0

# Build them at five commits and run click's own suite in each (a few minutes)
uv run pytest tests/docker/test_build_click.py -m "docker and network"

# Send the scripted stand-in through the sandbox on the sample project; no account needed
uv run pytest tests/docker/test_spike_fake.py -m docker

# Send OpenCode through it, with replies from a script. It is downloaded first; no account needed
uv run pytest tests/docker/test_opencode.py -m docker

# Run whole campaigns with both of them, kill one and go on
uv run pytest tests/docker/test_campaign.py -m docker

# The unit tests (several minutes)
uv run pytest
```

Mining (`uv run tryout mine click`) reads GitHub with the maintainer's stored sign-in. To run it
yourself, sign in with the GitHub CLI (`gh auth login`) and set
`GITHUB_USER` in `src/tryout/mine/task.py` to your account.

## License and credit

[MIT](LICENSE). Tasks are made from the work of others: click is by
[Pallets](https://palletsprojects.com/) and its contributors, under the BSD-3-Clause license, and its
issues belong to the people who wrote them. [NOTICE](NOTICE) has the details.
