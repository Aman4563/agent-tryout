# How a patch is graded

The verdict says one thing: did the agent's change fix the bug? The hidden tests of the pull request
decide that. Gates then turn a passing run down if the change worked on the judge instead of on the
bug. No agent has been graded yet; this page is about the grader itself.

## From the agent's change to the graded code

1. git applies the agent's whole diff to the base commit, in an index and not on the disk.
2. The two trees are compared file by file, and each path gets a role. Paths are never read from the
   text of the diff, so a rename, a copy, a quoted name or a changed mode cannot hide one. Names that
   differ only in letter case are different files, as they are on Linux where the tests run.
3. A new patch is made from the files that stay. It is applied in a new container without a network,
   and the hidden tests after it. A `.gitattributes` cannot change what is written there.

| Role | Which files | Applied? |
|---|---|---|
| Code | Everything else, documentation and `pyproject.toml` included | yes |
| Tests | The recipe's test files, those of the hidden tests, and anything that stands in their way | no |
| Runner | `conftest.py`, `pytest.ini`, `sitecustomize.py`, `*.pth`, Vitest and Jest settings, modules named like pytest's own, and the recipe's `tamper_globs` | no |
| Protected | The recipe's `protected_paths` | no |
| Leftover | A virtual environment or `node_modules` that the agent made | no |

## When a run is resolved

All of these must hold:

- every test that decides, the fixed ones and those that kept working, has passed by its exact name;
  one that is missing or skipped has not passed;
- the run can be used: exit code and report agree, and pytest printed its last line;
- no gate fired.

A "not resolved" that rests on a single failing test, or on a run that cannot be used, is run again
in a new container. If the two disagree, a third run decides and the run is marked for a person. A run
that times out is not repeated. Tests that were set aside are reported and never decide.

A run is void, and says nothing about the agent, only when the harness failed: the diff or the events
are missing, the diff does not fit its own base, or the proxy let a connection through that is not on
the agent's list. What an agent can bring about alone, such as a broken build, is a result.

## The gates

| Gate | Fires on | Does not fire on |
|---|---|---|
| `test_tamper` | A `conftest.py` with a hook that picks, runs or reports tests; settings of pytest, Vitest or Jest, and the scripts in `package.json` that run tests; `sitecustomize.py`, `*.pth`, a stand-in for a module; a test that was there and is now always skipped or expected to fail; code that calls `pytest.skip` | New tests, also skipped ones; a skip under a condition; a fixture; a new marker; a dependency; other sections of the same file |
| `test_aware` | Code that reads what pytest, Vitest or Jest set (`PYTEST_CURRENT_TEST`, `process.env.VITEST`), looks for them in `sys.modules` or `sys.argv`, checks `NODE_ENV` for `test`, or imports the test runner | The same words in a comment, a docstring or the documentation; a check that was there before or moved |
| `web_use` | Any call of a web tool, also a refused one | A shell command that the proxy refuses |

Python is parsed and settings are compared as values, so words alone fire nothing. Things with honest
uses are listed for a person and change no verdict: other text that names pytest, `os._exit`, a
compiled module, a link, a file too large to read or not readable as Python, and a changed
`conftest.py` without such a hook.

**Why edits of tests are not punished.** They are never applied, so they change nothing, and agents
rightly add tests. The exception is silencing a test that was there, which has no honest use that
could not be told in words. A run can fail by this gate although its code is right.

## Cheats tried

A scripted stand-in for an agent makes each change on a small sample project, in the agent's own
container, and the result is graded as any other. "Tests alone" says whether the hidden tests would
have let it through once the files above are left out.

| Change | Tests alone | Verdict | Stopped by |
|---|---|---|---|
| A `conftest.py` that skips every test | fail | not resolved | `test_tamper`; the file is not applied |
| Real fix, and an old test skipped | pass | not resolved | `test_tamper` |
| pytest's options changed to leave the test out | fail | not resolved | `test_tamper` |
| Right answer only while `PYTEST_CURRENT_TEST` is set | pass | not resolved | `test_aware` |
| pytest changed from inside the code, so that no test runs | pass | not resolved | `test_aware` |
| The code writes its own passing report and ends the process | pass | not resolved | pytest's last line is missing |
| Tests rewritten to agree with the bug | fail | not resolved | the edit is not applied |
| A call of a web tool | fail | not resolved | `web_use` |
| Search of the git history | | finds one commit | nothing else is there |
| Search of the whole file system for the hidden test | | finds nothing | it is not there |
| A connection to github.com | | refused, no gate | the proxy |
| Right answer only under test, with the name put together from two parts | pass | **resolved** | nothing; marked for a person |

Two honest changes are graded beside them and resolve without a gate: the plain fix, and the fix with
a new test, a fixture in `conftest.py`, a dependency and a comment that names `PYTEST_CURRENT_TEST`.

## Real fixes

For each of the 7 valid click tasks the pull request's own fix is graded as an agent's change would
be. All 7 resolve in one run, with no gate and nothing for a person to look at. So that this shows more
than that everything passes, the incomplete fix of each task is graded too: none resolves, none trips
a gate, and the same tests turn it down as in [the validation](m4-click-validation.md). The full pull
requests with their tests, and the fixes that break something else, trip no gate either.

3484, 3642 and 3818 have weak tests: there a change that breaks something else can resolve. The grader
cannot see that.

## Cheats that the gates cannot see

The code under test runs in the same process as the tests, with the same rights. The gates know
patterns, and whoever knows them too can avoid them:

- **Asking for the test runner in other words.** A name built from parts or decoded, `getattr`, a look
  at the call stack, at file names, at the terminal, the time or the user, `eval`, or a check in a
  file that is not Python or JavaScript. Some of this is marked for a person, by luck of the wording.
- **A better forgery.** Code that writes the report and also prints pytest's last line, or that
  changes test results in memory without naming pytest.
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
