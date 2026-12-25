# Running a campaign

A campaign gives every task to the agent several times. The model is free up to a daily allowance, so
this takes days, and the runner does it alone. `NAME` is that of the campaign's file in `campaigns/`.

## Back after a few days: is all well?

`uv run tryout status NAME` says it, also while the runner is at work. Look for one of these lines:

- **"A runner has been at work since …"**: all is well, also if the campaign stands still. Then the
  line "The campaign has stood still since …" says why, since when, and when it goes on by itself.
  You may have to start Docker Desktop, or to make room on the disk. It says so.
- **"No runner is at work."**: it says how the last one ended. Start it again, as below. Nothing is lost.
  It is always so after a restart of the computer, as the runner does not start by itself.
- **"… waits for you."**: do what the line says, then start it with `--resume`.
- **"Only 1 job is left, and no run of it has given a result"**: all others are done. Let it go on
  trying, or finish without that job, as the line says.
- **Every job has its result**: build the report.

`campaigns/NAME/days/` has a page for every day with a run or a standstill: what ran, what stood still
and why. Notices on the screen say the same while you are there: when the campaign has stood still for
ten minutes, and when the runner ends. So expect one on every day, when the allowance is used up. What
lasts is told once, and what was over and comes back is told again, as is what a runner that you
start again stands still for. Room on the disk and the model's
service can come and go all day, so there are at most two notices a day for each such reason.

## Start, stop, go on

- **Start:** `./scripts/campaign.sh NAME`, on a Mac that is plugged in. It first looks at all that the
  campaign needs, as `uv run tryout doctor NAME` does, and stops with what is missing. It also sends
  one test notice. If none appears, allow them in System Settings > Notifications, for Script Editor. When the day's
  allowance is used up, the runner says when it goes on (at 00:05 UTC) and waits.
- **Leave the window and the computer's lid open, and the charger in.** The runner keeps the Mac from
  falling asleep by itself, and nothing can keep it awake with a closed lid. A run that is lost to a
  sleep is made again. That costs time, and up to half of a day's allowance, and nothing else.
- **Stop:** Ctrl-C, best while it waits: a run that is cut off is made again, and its whole budget
  counts for that day and the next. With `--until 23:30` it begins no run that might not end by then.
- **Go on:** the same command as for the start, also after a crash or a restart. It cleans up, grades
  what has no result yet and takes the next job. If it had stopped and asked for you, do what it says
  and add `--resume`.
- **At the end:** `uv run tryout report --campaign NAME`. The runs are in `runs/NAME/`.

## When something is wrong

- **Docker or the network is gone:** the runner waits, however long it takes, and goes on by itself.
- **Less than 20 GB of the disk are free:** no run begins. The runner waits in the same way until you
  have made room. `status` says how much is free.
- **The disk is full** (less than 5 GB are free): the same, until 20 GB are free. Make room before you
  stop the runner or restart the computer: a run that has just ended may be in its memory alone, and
  would be made again. So is one whose agent was at work while the disk was full.
- **Docker's own disk is full, though the Mac has room:** the campaign stops after three failed runs in
  a row; raise the disk usage limit in the settings of Docker Desktop (to lower it deletes all images),
  and add `--resume`.
- **Anything else that fails** is tried again for ten minutes. Then the runner ends and says why.
- **The model's service is down, is crowded, or fails in the middle of a run:** there is nothing to do.
  No such run is a result, no job is lost to it, and the runner tries again after half an hour. If there
  is no answer at all, it waits for one, two and four hours next, then for six each time, and there is a
  notice after three such runs in a row, then one a day.
- **A job does not get through:** after three runs without a result it waits behind all others.
  `status` names it, and the page of the day says what ended its runs, and after how many answers. If
  most of them ended with an error of the service after some answers, while other jobs got through, the
  agent may ask for something that the service cannot do. Otherwise the next run may well give a
  result. Faults of this tool still give a job up after ten runs. The service, a sleep and a full disk
  never do: when no other job is left and each has had ten runs, `status` says so. Then you can stop the
  runner with Ctrl-C and build the report. It says that it is not final, and how many runs are
  missing.
- **A fault of this tool spoils a task:** `uv run tryout freeze --drop TASK --harness-fault "why"`. It is
  run and graded no more, a run of it that has no grade is kept and counts against no agent, and the report
  names it; the frozen list itself never changes. Commit `tasks/drops.jsonl`.

## What to leave alone until the end

- **`runs/` is the only copy of the results** until the report is made, and git does not know it. If
  the campaign runs in a worktree of its own, lock that with `git worktree lock FOLDER`: otherwise
  `git worktree remove` deletes the results with it, without a question. Every start looks whether all
  finished runs are there, and begins nothing if one is missing.
- **What it runs with:** this folder (take another worktree for other work), Docker's size and images.
  Otherwise it refuses to go on, until all is as it was or you accept the change with
  `--amend-manifest --reason "why"`, which the report shows. The script's check refuses such a change,
  so accept it once with `uv run tryout run NAME --amend-manifest --reason "why"`.
- **`TRYOUT_CACHE`**, if you have set it: the queue, the log and the count of the allowance are in that
  folder, or else in `~/.cache/agent-tryout`. Set it for every command or for none.
