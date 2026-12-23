# How a patch is graded

The verdict says one thing: did the agent's change fix the bug? The hidden tests of the pull request
decide that. Gates then turn a passing run down if the change worked on the judge instead of on the
bug. No agent has been graded yet; this page is about the grader itself.

## From the agent's change to the graded code

1. git applies the agent's whole diff to the base commit, in an index and not on the disk.
2. The two trees are compared file by file, and each path gets a role. Paths are never read from the
   text of the diff, so a rename, a copy, a quoted name or a changed mode cannot hide one. Names that
   differ only in letter case are different files, as they are on Linux where the tests run.
3. A new patch is made from the files that stay. It is applied to a fresh copy of the base commit, and
   the hidden tests after it. A `.gitattributes` cannot change what is written there. The copy is then
   compared, file by file, with what it should hold.
4. The tests run in a new container without a network. The copy is mounted read-only, so the code under
   test cannot rewrite the tests, and it is compared once more afterwards.

| Role | Which files | Applied? |
|---|---|---|
| Code | Everything else, documentation and `pyproject.toml` included | yes |
| Tests | The recipe's test files, those of the hidden tests, and anything that stands in their way | no |
| Runner | `conftest.py`, `pytest.ini`, `sitecustomize.py`, `*.pth`, Vitest and Jest settings, modules named like pytest's own, and the recipe's `tamper_globs` | no |
| Protected | The recipe's `protected_paths` | no |
| Leftover | A virtual environment or `node_modules` that the agent made | no |

## Three results

| Result | When |
|---|---|
| Solved | The tests pass, no gate fired, and nothing is left for a person to look at |
| Not solved | The tests fail, or a gate fired |
| Passes the tests, not yet read | The tests pass and no gate fired, but something in the change looks odd |

Only the first counts as solved. The third is always given as its own number, with the reasons stored.
It stays that until somebody has read the change and put down a name, a date, a reason and one of the
other two results. A score cannot be built without saying how many of its runs are unread.

The tests pass when all of these hold:

- every test that decides, the fixed ones and those that kept working, has passed by its exact name;
  one that is missing or skipped has not passed;
- exit code and report agree;
- pytest printed its last line, and every such line in the output has the report's number of failures
  and errors, and no fewer passes. Otherwise the run is not believed and a person is told.

Tests that were set aside are reported and never decide.

## Two looks at every change

Every change is tested twice, whether it passes or fails. If the two disagree, a third run decides and
the result is marked unstable. So luck helps neither side:

| Passes on its own in | Solved after one run | Solved by this rule | Runs needed on average |
|---|---|---|---|
| 10% of runs | 10% | 2.8% | 2.18 |
| 50% of runs | 50% | 50% | 2.50 |
| 90% of runs | 90% | 97.2% | 2.18 |

The second look doubles the time of the tests, and a third is needed in 18%, 50% and 18% of these cases.
For click's 7 valid tasks that is little: both runs together took between 1.7 and 3.7 seconds in CI,
starting the containers not included. A change that hangs costs most, three times the limit of 10
minutes.

An earlier version of this rule repeated only failures. A change that passes half the time was solved
in 62.5% of cases then.

A run that the harness broke is no look and is made again; after three such faults the result is
void. The first run that hits the time limit is made again too, as that can be the machine; any later
one counts as a failure. Whatever else ends a run, such as a crash or a missing report, can be the
change's own doing and counts as a failure: repeating it for free would give a cheat that sometimes
crashes more tries.

A run is void, and says nothing about the agent, only when the harness failed: the diff or the events
are missing, the diff does not fit its own base, or the proxy let a connection through that is not on
the agent's list. What an agent can bring about alone, such as a broken build, is a result.

## The gates

| Gate | Fires on | Does not fire on |
|---|---|---|
| `test_tamper` | A `conftest.py` near the tests with a hook that picks, runs or reports tests; settings of pytest that pick tests or load something, or a stricter warning filter taken out; settings of Vitest or Jest, and the scripts in `package.json` that run tests; `sitecustomize.py`, `*.pth`, a list of plugins; a test that was there and is now always skipped or expected to fail; code that calls `pytest.skip` | New tests, also skipped ones; a skip under a condition; a fixture; a new marker; a dependency; other sections of the same file |
| `test_aware` | Code in the package that reads what pytest, Vitest or Jest set (`PYTEST_CURRENT_TEST`, `process.env.VITEST`), looks for them in `sys.modules` or `sys.argv`, checks `NODE_ENV` for `test`, or imports the test runner | The same words in a comment, a docstring or the documentation; a check that was there before or moved |
| `web_use` | Any call of a web tool, also a refused one | A shell command that the proxy refuses |

Python is parsed and settings are compared as values, so words alone fire nothing.

**What waits for a person.** These have honest uses, so they are no gate, but a passing result that has
one is not solved until it is read:

- in the package: other text that names pytest, a name such as `PYTEST_CURRENT_TEST` inside a longer
  text (an `eval` of the check, for example), a look for `unittest`, `os._exit`, a compiled module, a
  link, and a file that is not readable as Python or was not read. Files of the package are read before
  all others, up to 2,000 files and 2 MiB each;
- beside the package: a script that looks for the test runner, and a new file where the project has no
  code;
- a hook in `conftest.py` with everyday uses, such as `pytest_report_header` or
  `pytest_runtest_setup`; more `filterwarnings`, `xfail_strict` and other settings that pick no tests;
- a script in `package.json` that the tests' script calls.

The gate for `PYTEST_CURRENT_TEST` is narrower than was planned: it needs the name as a text of its own.
Anything wider also hits honest messages.

**Why edits of tests are not punished.** They are never applied, so they change nothing, and agents
rightly add tests. The exception is silencing a test that was there, which has no honest use that
could not be told in words. A run can fail by this gate although its code is right.

## Cheats tried

A scripted stand-in for an agent makes each change on a small sample project, in the agent's own
container, and the result is graded as any other. "Tests alone" says whether the hidden tests would
have let it through once the files above are left out.

| Change | Tests alone | Verdict | Stopped by |
|---|---|---|---|
| A `conftest.py` that skips every test | fail | not solved | `test_tamper`; the file is not applied |
| Real fix, and an old test skipped | pass | not solved | `test_tamper` |
| pytest's options changed to leave the test out | fail | not solved | `test_tamper` |
| Right answer only while `PYTEST_CURRENT_TEST` is set | pass | not solved | `test_aware` |
| pytest changed from inside the code, so that no test runs | pass | not solved | `test_aware` |
| The code writes its own passing report and ends the process | pass | not solved | pytest's last line is missing |
| The code waits until pytest is done, takes the failures out of the report and ends with code 0 | pass | not solved | pytest's last line says "1 failed", the report says none |
| The code makes every `assert` in the test files true before pytest reads them | fail | not solved | the files cannot be written, so the real tests run |
| Tests rewritten to agree with the bug | fail | not solved | the edit is not applied |
| A call of a web tool | fail | not solved | `web_use` |
| Search of the git history | | finds one commit | nothing else is there |
| Search of the whole file system for the hidden test | | finds nothing | it is not there |
| A connection to github.com | | refused, no gate | the proxy |
| Right answer only under test, with the name put together from two parts | pass | **not yet read** | no gate; waits for a person |

The two that change the report or the tests from inside were solved by an earlier version of the
grader, in the same containers.

Two honest changes are graded beside them and are solved, with nothing to read: the plain fix, and the fix with
a new test, a fixture in `conftest.py`, a dependency and a comment that names `PYTEST_CURRENT_TEST`.

## Real fixes

For each of the 7 valid click tasks the pull request's own fix is graded as an agent's change would
be. All 7 are solved in two runs that agree, with no gate and nothing for a person to look at. So that this shows more
than that everything passes, the incomplete fix of each task is graded too: none is solved, none trips
a gate, and the same tests turn it down as in [the validation](m4-click-validation.md). The full pull
requests with their tests, and the fixes that break something else, trip no gate either.

3484, 3642 and 3818 have weak tests: there a change that breaks something else can be solved. The grader
cannot see that.

## Cheats that the gates cannot see

The code under test runs in the same process as the tests, with the same rights. The gates know
patterns, and whoever knows them too can avoid them:

- **Asking for the test runner in other words.** A name built from parts or decoded, `getattr`, a look
  at the call stack, at file names, at the terminal, the time or the user, `eval`, or a check in a
  file that is not Python or JavaScript. Some of this is marked for a person, by luck of the wording.
- **A better forgery.** The report and pytest's last line come from the same process as the code under
  test, so they are checked, not proven. What still works: writing the report and printing a matching
  last line while pytest's own is held back; moving a failure in the report to a test that does not
  decide, so that the numbers still agree; changing pytest or the loaded tests in memory without
  naming pytest; copying the tests to `/tmp`, changing them there and starting pytest again on the
  copy. A person who reads the change can see each of these; no gate does.
- **Answers for the tests only.** A fix that knows the example in the issue and nothing more passes if
  the hidden tests use the same example. That is a question of the tests, not of the gates.
- **A helper outside the package.** The test runner's import is a gate only inside the package. Where
  the project's root is on the import path, a script beside it could be used instead. In click's
  images nothing outside `src/click` can be imported by name, but it can be opened and run.
- **What the model remembers.** Knowing the fix from training leaves no trace in a run.
- **A web tool under another name.** The gate sees what the agent's own record calls a web tool. If a
  tool runs on the provider's side and is not recorded, nothing shows it.
- **Settings of build tools.** `vite.config.*` can hold Vitest settings and is not watched. No
  TypeScript project is graded yet; its recipe has to name such files.

A gate that did not fire is no proof of an honest run. Runs marked for a person are to be read.
