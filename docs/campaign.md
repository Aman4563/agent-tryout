# Running a campaign

A campaign gives every task to the agent several times. The model is free up to a daily allowance, so
this takes days, and the runner does it alone. `NAME` is that of the campaign's file in `campaigns/`.

- **Check:** `uv run tryout doctor NAME` looks at all that a campaign needs and says what is missing.
- **Start:** `caffeinate -i uv run tryout run NAME`. Leave the window and the computer's lid open:
  `caffeinate` only keeps a Mac from falling asleep by itself. When the day's allowance is used up, the
  runner says when it goes on (at 00:05 UTC) and waits.
- **Watch:** `uv run tryout status NAME` in another window. `campaigns/NAME/days/` has a page for every
  day with a run, and a notice on the screen says when the runner has ended or needs you.
- **Stop:** Ctrl-C, best while it waits: a run that is cut off is made again, and its whole budget
  counts for that day and the next. With `--until 23:30` it begins no run that might not end by then.
- **Go on:** the same command, also after a crash or a restart. It cleans up, grades what has no result
  yet and takes the next job. If it had stopped and asked for you, do what it says and add `--resume`.
- **Change nothing it runs with:** this folder (take another worktree for other work), Docker's size and
  images. Otherwise it refuses to go on, until all is as it was or you accept the change with
  `--amend-manifest --reason "why"`, which the report shows.
- **At the end:** `uv run tryout report --campaign NAME`. The runs are in `runs/NAME/`.
