# Running a campaign

A campaign gives every task to the agent several times. The model is free up to a daily allowance, so
this takes days. The runner does it alone, one run after the other. `NAME` is that of its file in
`campaigns/`.

- **Check:** `uv run tryout doctor NAME` looks at everything a campaign needs and says what is missing.
- **Start:** `caffeinate -i uv run tryout run NAME`, and leave the window open. `caffeinate` keeps a Mac
  from falling asleep. When the day's allowance is used up, the runner says when it goes on (at 00:05
  UTC) and waits.
- **Watch:** `uv run tryout status NAME` in another window. Every day with a run gets a page in
  `campaigns/NAME/days/`. A notice on the screen says when the runner has ended or needs you.
- **Stop:** Ctrl-C, best while it waits. A run that is cut off is made again, and its whole budget
  counts for that day and the next. With `--until 23:30`, it begins no run that might not end by then.
- **Go on:** the same command, also after a crash, a restart or `kill -9`. It removes what a dead run
  left, grades what has no result yet and takes the next job. Finished runs are never made again.
- **When it waits for you:** some things only a person can solve, such as a refused key or a full disk.
  It says what to do. After that, start it with `--resume`.
- **Until the end, change nothing it runs with:** this folder (use another worktree for other work),
  Docker's size and Docker's images. If something did change, it refuses to go on. Go back to what it
  was, or add `--amend-manifest --reason "why"`. The report shows the reason.
- **At the end:** `uv run tryout report --campaign NAME`. The runs are in `runs/NAME/`, and
  `~/.cache/agent-tryout/logs/NAME.jsonl` has every step.
