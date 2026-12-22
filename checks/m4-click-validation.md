# Validation of the click tasks

`tryout validate --repo click` proves for each mined task that its hidden tests fail before the
fix and pass after it. The rules below were written before the first task was run, and before any
coding agent saw one. In doubt a task or a test is left out: a wrong one would spoil every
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

Each fixed test is read against the issue, the code at the base commit and the note on names. The
question is whether a careful engineer who has only these would pass it. A task stays only if every
fixed test checks something that the issue asks for, or that follows from it in the code as it is. It
is dropped as `tests_beyond_statement` if one of them needs

- a name, a text, a format or a value that the pull request chose and that is told nowhere;
- a behavior that the issue does not ask for, or leaves open;
- something the issue contradicts;
- one particular way to build the fix, where another does what the issue asks.

One such test is enough, and doubt counts as yes. The rule is the same for all 23 tasks. The reasons
are in the recipe under `beyond_statement`.
