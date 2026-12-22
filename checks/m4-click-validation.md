# Validation of the click tasks

`tryout validate --repo click` proves for each mined task that its hidden tests fail before the
fix and pass after it. The rules below were written before the validation runs, and before any
coding agent saw a task. The first version dropped a whole task for one unfair test; that was changed,
also before the runs, to setting the single test aside. In doubt a task or a test is left out: a wrong one would spoil every
comparison made with it, a missing one only makes the set smaller.

## How a task is tested

- Every run has a fresh workspace: the base commit, the hidden tests from the pull request and, for
  the "after" runs, its fix. No network. The image is named by its digest, not by its tag.
- Only the test files that the pull request touches are run, and of those only the ones that pytest
  collects by itself. Files for type checkers (`tests/typing/typing_*.py`) are not tests here.
- **Before:** two runs. **After:** 3 runs, then 17 more.
- A test counts as *fixed* if it fails or errors in both runs before and passes in all 20 after. It
  counts as *kept working* if it passes in all 22. Test ids are stored exactly as the JUnit file
  gives them (`tests.test_core::test_name[case]`), and an id that is missing from a run did not pass.
- If a test file does not load before the fix, its tests did not pass before. pytest runs nothing
  at all when one of several files does not load, so then each file is run alone, and the others
  are judged by what they do. Any other run that cannot be used drops the task.
- One more run each with the fix and with no fix must resolve and not resolve the task.
- The older versions of the test files must give the same outcomes in the agent's container as in
  the test container.
- Up to 10 one-line faults are put into the fix, one at a time. If the fixed tests notice none, the
  task is marked as having weak tests. It stays in.

## Tests that are not steady

A test is left out of a task if any of these holds:

1. its runs disagree in that task, in any of the 22 runs;
2. it was ever seen both to pass and to fail on the same code, in any task or in any recorded run
   of the unchanged suite. It is then listed under `unsteady_tests` in the recipe with its counts,
   and all its cases are left out of every task.

The second part is there because repeating cannot do the job alone. `test_echo_via_pager` failed in
5 of 269 runs, 1.9%. Three runs would show that only once in 18 times, 20 runs about once in 3, and
it would take 160 to see it with 95% certainty. Left in, it would fail one correct solution in 54.

What is left over: a test that passed all 20 runs with the fix may still fail up to 14% of the time
(95% bound), so a verdict of "not resolved" that rests on a single test deserves a second run.

## Tests that ask for more than was told

Each new or changed test is read against the issue text, the code at the base commit and the note on
names. One that asks for something found in none of these is set aside: a name, a text, a format or a
value that the pull request chose, a behavior the issue does not ask for or leaves open, something the
issue contradicts, or one particular way to build the fix. Doubt counts as unfair.

- Tests set aside don't decide whether a task is solved. They stay in `validation.json` with a sentence
  each, so that results can also be told with them counted.
- If no fixed test is left, the task is dropped as `tests_beyond_statement`.
- If some are left, or a test file for type checkers is not run, the rest must still tell a whole fix from half of one: the most obvious incomplete fix,
  in `recipes/partial-fixes/`, must not resolve the task. If it does, the task is dropped as
  `tests_do_not_pin_fix`.
- A task whose issue contains a working fix is dropped as `issue_contains_fix`. One whose issue only
  points at the line stays, with a label.

The tests, the two readings behind the list and the ways to fix that were tried are in
[fairness-click.md](fairness-click.md).
