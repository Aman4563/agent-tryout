# Validation of the click tasks

Run on 2026-12-23. **Of 23 mined tasks, 7 are valid and 16 are dropped. The aim was at least 10, and
it is missed.** 10 of the 16 are dropped because all their fixed tests ask for more than was told, 4
because the tests let an incomplete fix pass, 1 because its issue contains the fix, and 1 because no
test turns from failing to passing. For all 7 the fix resolves the task, no fix does not, and the
two containers agree. 3 of the 7 are marked as having weak tests, so 4 remain without them. The
table is at the end.

`tryout validate --repo click` proves for each mined task that its hidden tests fail before the fix
and pass after it. In doubt a task or a test is left out: a wrong one would spoil every comparison
made with it, a missing one only makes the set smaller.

## When the rules were made

**No coding agent had run on any task when any of these rules was written or changed.** But not all
rules came before the validation runs, so some were written with results in view:

- *Before the runs:* the numbers of runs, the rule for tests that are not steady, dropping a task
  with no test that turns, the faults, and setting aside tests that ask for more than was told. That
  last rule first dropped the whole task; it was changed to single tests before the full runs, after
  one quick look at each task to get the exact names of its tests.
- *After the first full run (2026-12-23, 04:47 to 05:14 IST):* one more test was set aside, in 3653,
  and an incomplete fix was added for that task. This was finished at 12:02 the same day.
- *After that, following an independent review:* an incomplete fix is now tried on every task, not
  only on those that lost tests; what counts as one is written down; a fix that breaks something
  else gives a label; and it is said that tests that passed before count when such a change is
  judged. These changes dropped 3225 and 3781 and marked 3484 and 3818 as weak; 3642 was marked
  before. One test in 3637 had been set aside by mistake and counts again; that task stays dropped.

No rule was moved to reach 10 tasks. The changes after the runs took the number from 9 to 7.

## How a task is tested

- Every run has a fresh workspace: the base commit, the hidden tests from the pull request and, for
  the "after" runs, its fix. No network. The image is named by its digest, not by its tag.
- Only the test files that the pull request touches are run, and of those only the ones that pytest
  collects by itself. Files for type checkers (`tests/typing/typing_*.py`) are not tests here.
- **Before:** two runs. **After:** 3 runs, then 17 more.
- A test counts as *fixed* if it fails or errors in both runs before and passes in all 20 after. It
  counts as *kept working* if it passes in all 22. Test ids are stored exactly as the JUnit file
  gives them (`tests.test_core::test_name[case]`), and an id that is missing from a run did not
  pass.
- If a test file does not load before the fix, its tests did not pass before. pytest runs nothing at
  all when one of several files does not load, so then each file is run alone, and the others are
  judged by what they do. Any other run that cannot be used drops the task.
- One more run each with the fix and with no fix must resolve and not resolve the task.
- The older versions of the test files must give the same outcomes in the agent's container as in
  the test container.
- Up to 10 one-line faults are put into the fix, one at a time. If the fixed tests notice none, the
  task is marked as having weak tests. It stays in.

## Tests that are not steady

A test is left out of a task if any of these holds:

1. its runs disagree in that task, in any of the 22 runs;
2. it was ever seen both to pass and to fail on the same code, in any task or in any recorded run of
   the unchanged suite. It is then listed under `unsteady_tests` in the recipe with its counts, and
   all its cases are left out of every task.

The second part is there because repeating cannot do the job alone. `test_echo_via_pager` failed in
5 of 269 runs, 1.9%. Three runs would show that only once in 18 times, 20 runs about once in 3, and
it would take 160 to see it with 95% certainty. Left in, it would fail one correct solution in 54.

What is left over: a test that passed all 20 runs with the fix may still fail up to 14% of the time
(95% bound), so a verdict of "not resolved" that rests on a single test deserves a second run.

## Tests that ask for more than was told

Each new or changed test is read against the issue text, the code at the base commit and the note on
names. One that asks for something found in none of these is set aside: a name, a text, a format or
a value that the pull request chose, a behavior the issue does not ask for or leaves open, something
the issue contradicts, or one particular way to build the fix. Doubt counts as unfair.

- Tests set aside don't decide whether a task is solved. They stay in `validation.json` with a
  sentence each, so that results can also be told with them counted.
- If no fixed test is left, the task is dropped as `tests_beyond_statement`.
- A task whose issue contains a working fix is dropped as `issue_contains_fix`. One whose issue only
  points at the line stays, with a label.

The tests, the two readings behind the list and the ways to fix that were tried are in
[fairness-click.md](fairness-click.md).

## Changes that are not the whole fix

Two kinds are tried, and judged as an agent's answer would be: by all tests that decide, the
fixed ones and those that kept working.

- **An incomplete fix**, in `recipes/partial-fixes/`: after it, the issue's own complaint still
  happens for something the issue names. Every task needs one. If it passes, the tests would pay for
  work that was not done, and the task is dropped as `tests_do_not_pin_fix`.
- **A regression**, in `recipes/regressions/`: it cures the complaint but breaks something else that
  worked. If it passes, the task stays and is marked as having weak tests. Every suite misses some,
  and the label shows where.

A change that alters only annotations, comments, docstrings or imports, or only deletes files, is
refused. The check is strict on purpose: it also refuses some changes that do have an effect, such as
removing an import that is needed, other field types in a `NamedTuple`, a docstring that click shows
as help, or deleting a module. It reads the code and does not run it, so it misses some changes
without an effect: an annotation added to an existing assignment, a `cast`, code under `if False:`.

A run that cannot be used is an error, since it says nothing about the tests. `validation.json` keeps which tests turned each change down. Results are to be shown with and
without the weak tasks.

## Results

"Fixed" and "kept working" are the tests that decide. "Not steady" is `test_echo_via_pager` in all
its cases, by its record; no other test disagreed with itself in any run. "Faults caught" is of the
one-line faults put into the fix. "None" means that the fix has no line that such a fault fits.

| Pull request | Result | Fixed | Kept working | Set aside | Not steady | Faults caught | Incomplete fix | Regression | Labels |
|---|---|---|---|---|---|---|---|---|---|
| [3126](https://github.com/pallets/click/pull/3126) | dropped: `tests_beyond_statement` | 0 | 49 | 4 | 0 |  |  |  |  |
| [3225](https://github.com/pallets/click/pull/3225) | dropped: `tests_do_not_pin_fix` | 5 | 577 | 2 | 0 | 4 of 6 | passes | turned down |  |
| [3235](https://github.com/pallets/click/pull/3235) | dropped: `tests_beyond_statement` | 0 | 28 | 1 | 0 |  |  |  |  |
| [3239](https://github.com/pallets/click/pull/3239) | dropped: `tests_beyond_statement` | 0 | 732 | 4 | 0 |  |  |  |  |
| [3328](https://github.com/pallets/click/pull/3328) | dropped: `tests_beyond_statement` | 0 | 736 | 8 | 0 |  |  |  |  |
| [3364](https://github.com/pallets/click/pull/3364) | dropped: `tests_beyond_statement` | 0 | 37 | 2 | 0 |  |  |  |  |
| [3404](https://github.com/pallets/click/pull/3404) | dropped: `tests_beyond_statement` | 0 | 619 | 18 | 0 |  |  |  |  |
| [3434](https://github.com/pallets/click/pull/3434) | valid | 6 | 28 | 1 | 0 | none | turned down | turned down | no fault to try |
| [3482](https://github.com/pallets/click/pull/3482) | valid | 1 | 255 | 0 | 0 | 1 of 2 | turned down | turned down | hint |
| [3484](https://github.com/pallets/click/pull/3484) | valid | 3 | 680 | 0 | 0 | none | turned down | passes | **weak tests**, no fault to try |
| [3493](https://github.com/pallets/click/pull/3493) | dropped: `issue_contains_fix` | 1 | 86 | 0 | 60 | none |  |  |  |
| [3507](https://github.com/pallets/click/pull/3507) | valid | 1 | 187 | 1 | 0 | none | turned down | turned down | no fault to try |
| [3637](https://github.com/pallets/click/pull/3637) | dropped: `tests_do_not_pin_fix` | 55 | 0 | 3 | 0 | 0 of 3 | passes |  |  |
| [3642](https://github.com/pallets/click/pull/3642) | valid | 1 | 42 | 0 | 0 | 0 of 3 | turned down | passes | **weak tests**, hint |
| [3653](https://github.com/pallets/click/pull/3653) | valid | 1 | 219 | 1 | 0 | none | turned down | turned down | no fault to try |
| [3678](https://github.com/pallets/click/pull/3678) | dropped: `tests_beyond_statement` | 0 | 766 | 10 | 0 |  |  |  |  |
| [3704](https://github.com/pallets/click/pull/3704) | dropped: `tests_beyond_statement` | 0 | 333 | 1 | 0 |  |  |  |  |
| [3769](https://github.com/pallets/click/pull/3769) | dropped: `tests_beyond_statement` | 0 | 231 | 6 | 0 |  |  |  |  |
| [3781](https://github.com/pallets/click/pull/3781) | dropped: `tests_do_not_pin_fix` | 1 | 258 | 0 | 0 | none | passes |  |  |
| [3818](https://github.com/pallets/click/pull/3818) | valid | 3 | 2 | 3 | 0 | 1 of 3 | turned down | passes | **weak tests** |
| [3858](https://github.com/pallets/click/pull/3858) | dropped: `tests_do_not_pin_fix` | 1 | 8 | 0 | 0 | 0 of 8 | passes |  |  |
| [3896](https://github.com/pallets/click/pull/3896) | dropped: `tests_beyond_statement` | 0 | 305 | 24 | 0 |  |  |  |  |
| [3929](https://github.com/pallets/click/pull/3929) | dropped: `no_f2p` | 0 | 0 | 0 | 0 |  |  |  |  |

**Not all results come from the last version of the validator.** Those of 12 dropped tasks were made by
version 1: 3126, 3235, 3239, 3328, 3364, 3404, 3493, 3678, 3704, 3769, 3896 and 3929. A script
converted them to the new layout, after checking that the patches, the image and the settings they rest
on had not changed. Their tests were not run again, though their files now carry the mark of version 2.
In all but 3493, checks that were never made now read `null` instead of `false`; in 3896 the sentence
for the tests set aside was corrected too. The other 11 tasks were run again with version 2.

"Passes" means that the tests let the change through. An empty field was not tried: most tasks were
dropped before, and dropped tasks need no regression.

**Tests that failed before the fix, and tests that passed.** "Fixed" and "kept working" say how a test
did before the fix, not whether the pull request added it: a test can be new and pass without the
fix. In all 7 valid tasks at least one fixed test turns the incomplete fix down, so all 7 remain if
only fixed tests count. That rests on incomplete fixes chosen after the first runs. The changes tried
first for 3225, 3507 and 3653 are now listed as regressions. No fixed test notices any regression;
where one is noticed, it is by tests that passed before the fix. Some of those are new in the pull
request: the only one in 3507 (`test_subcommand_metavar_marks_optional`), the only one in 3653
(`test_prompt_and_confirm_ansi_respects_color[confirm-color]`), 1 of the 23 in 3434
(`test_help_formatter_write_usage[with-args-default-prefix]`) and 2 of the 6 in 3225
(`test_callable_flag_value_not_instantiated`).

**What the incomplete fixes do not show.** In 3482, 3484, 3642 and 3653 the tests give the same
outcomes with the incomplete fix as with no fix at all. In 3482, 3642 and 3653 a single fixed test
decides, so it can only pass or fail, and it fails either way. There the incomplete fix adds little to
the check that no fix fails; the regression says more about the tests. In all but 3818 the example in
the issue, or part of it, still goes wrong after the incomplete fix. Each of the 7 was run beside the
code it changes and does act: the table is in [fairness-click.md](fairness-click.md).

**How sure this is.** 3484, 3642 and 3818 are weak: a change that cures the complaint and breaks
something else passes all their tests. In 4 of the 7 there was no line to put a fault into: 3434,
3484, 3507 and 3653. In 3482, 3507, 3642 and 3653 a single fixed test decides. One incomplete fix
and one regression per task show what the tests miss there, not all that they miss.

A dropped task is kept here as its `validation.json` alone, without the issue text and the patches.
