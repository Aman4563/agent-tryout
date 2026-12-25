"""A campaign: every task several times, unattended, until each run has its result.

One runner works through the queue, one run after the other. It can be stopped, killed or put to
sleep at any moment, because nothing it needs is only in its memory. What is true is on the disk,
in this order: a folder in ``runs/``, then the queue. ``tests/unit/test_campaign_crash.py`` kills
the runner in each of the states below and starts it again.

**A job** is one task, one agent and one pass. It may take several runs, each with its own name.

1. Waiting: ``queued``, or ``retry`` after a run that did not count. Nothing else of it exists. The
   jobs are made one whole pass after the other. Only one that has had three runs
   (``behind_after``) waits behind all that have had fewer.
2. At work: ``running`` in the queue, under the name of its run. There are containers, a volume and
   output that may hold secrets, all under that name, and a lock on it that dies with the runner.
   *After a crash* the next start removes all of it and says so, and the job waits again. That is no
   attempt of the agent's, but it is one of the runs a job can have (``max_runs``). What the run
   used of the day's allowance is not known, so its booking stands.
   This is the one state in which something is only in memory: on a full disk a run that has just
   ended waits here until it can be kept. *After a crash* it is made again like any other.
3. Kept: its folder is in ``runs/``, moved there in one step, cleared of secrets, with ``run.json``.
   *After a crash* the next start grades it. The agent does not run again.
4. Graded: ``grading.json`` is in the folder. *After a crash* the next start closes the job.
5. Closed: ``done``, or ``dropped`` with a line in ``drops.jsonl``, or back to 1.

A run that says nothing about the agent goes from 3 to 5 and is never graded: a fault of ours, a key
that is refused, no allowance left, a sleep of the computer, a full disk, or a service that gave no
answer, had no room or failed. Its folder stays, and the report counts it apart. What follows from
such a run, a pause or a stop, is read from its folder, so a crash before 5 does not lose it.

Ten faults of ours, and the job is given up. The service, a sleep and a full disk cost a job
nothing, so it can be made again without an end. It waits behind the others then, and keeps none
from its turn. The page of the day says what ended each of its runs: an agent can bring that about
itself, and only a person can tell. If nothing else is left, that person says when it is enough.

**A campaign** is one of these.

- Not started: there is a campaign file and no manifest.
- Started: ``manifest.json`` says what every run is made with. It is written before the first job is
  queued. *After a crash* in between, the next start compares it and adds the jobs that are missing.
- Running: one process holds the runner's lock. A second one is refused. *After a crash* the lock is
  free. A start looks first whether the folder of every finished run is there. If one is missing, as
  in the wrong worktree, it is refused, as the queue alone is no result.
- Waiting: for the next day's allowance, for a model that answers nothing, for Docker, for the
  network or for room on the disk. The first two are a pause in the queue, so *after a crash* the
  next start waits as well, or goes on if the time has come. No pause is longer than a day
  (``max_pause_hours``), whatever the clock showed when it was stored. How long an outage has
  lasted, and so how long its pauses are, is counted from the folders of the runs. The others are
  looked at again before every run. A step that fails on a full disk waits for room as well, for as
  long as it takes.
- Failing: a step of the runner's own fails for another reason, and may pass. It is tried again for
  ten minutes, by a clock that sleeps with the computer. A claim of which nothing came is taken
  back, so that all the tries cost a job none of its runs. *After a crash* the ten minutes begin
  anew.
- Stopped for a person: the queue says why, and it stays so over every restart, until the owner
  starts it with ``--resume``.
- Finished: every job is ``done`` or ``dropped``. Another start changes nothing.

**A standstill** of more than ten minutes, whatever the reason, is told on the screen, in
``status`` and on the page of the day. ``stills.py`` keeps it in a file beside the queue: why, since
when, until when, whether the owner has heard of it, and when it was over: if it comes back, or a
new runner stands still for it, it is told again. *After a crash* the next runner goes on with it if
the reason is still there. It is told first and written down as told then, so a crash in between
tells it twice, and never not at all. A runner that ends leaves its reason in the same file. One
that is cut off cannot, so the next one writes down how long nobody was at work, by the last sign of
life.
"""
