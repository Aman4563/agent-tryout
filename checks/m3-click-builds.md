# Build check: pallets/click

Checked on 2026-12-22 and 23 on an Apple M1 Pro (arm64), Python 3.12.16. Each image is built from the
commit's own `pyproject.toml` and `uv.lock`; click's whole suite then runs in it, without a network,
in a container as locked down as the agent's.

Result: all five images build and pass their checks, and every suite loads. In the run below nothing
fails. One pager test fails now and then, see [A test that is not steady](#a-test-that-is-not-steady).

## Five commits

The base commits of the kept pull requests at five percentiles of merge date. There are 23, so
the 25th and 75th fall between two; the nearest rank is taken (the 6th and the 18th).

| Percentile | Pull request, merged | Base commit | Image tag | Build and checks | Suite | Passed | Failed | Errors | Skipped |
|---|---|---|---|---|---|---|---|---|---|
| 0 | [3225](https://github.com/pallets/click/pull/3225), 2026-03-01 | [ae46cfd6](https://github.com/pallets/click/commit/ae46cfd6bc997804893adc799589248eadcdbc29) | `bab30b02170c` | 10.3 s | 4.5 s | 1365 | 0 | 0 | 22 |
| 25 | [3126](https://github.com/pallets/click/pull/3126), 2026-04-29 | [c69643b6](https://github.com/pallets/click/commit/c69643b60cf971cd5d8e5d3902632807ceab9b8f) | `7b23d2c84d54` | 9.8 s | 5.7 s | 1488 | 0 | 0 | 24 |
| 50 | [3507](https://github.com/pallets/click/pull/3507), 2026-05-27 | [8240d25b](https://github.com/pallets/click/commit/8240d25bdbb8c081b745199620b8f2fe03b10579) | `12c07d4ee4f0` | 10.8 s | 5.0 s | 1640 | 0 | 0 | 25 |
| 75 | [3769](https://github.com/pallets/click/pull/3769), 2026-08-15 | [8b44edff](https://github.com/pallets/click/commit/8b44edfff7d9a6c895fa804148c16b3a0bc9efb5) | `ce61f47b60d5` | 12.8 s | 5.6 s | 1957 | 0 | 0 | 25 |
| 100 | [3929](https://github.com/pallets/click/pull/3929), 2026-12-10 | [4f776f28](https://github.com/pallets/click/commit/4f776f287abe8ccccad8085ecfd8e1dbf33466f0) | `1d0c42bb9c1f` | 11.0 s | 5.8 s | 2703 | 0 | 0 | 25 |

An image takes 367 MB on disk, of which 358 MB are the base image that all share. The build times
are with the base image in place.

Skipped are tests of Windows input, paths and errors, and `test_group_chaining`, which click
itself expects to fail.

CI builds the same five in the job `click-env`.

## All 23 base commits

Each suite ran twice in its final image. At 22 commits no outcome differed between the two runs. At
3619563d the unsteady test below failed in one. No test name differed.

| Pull request | Base commit | Image tag | Passed | Skipped | Slower run |
|---|---|---|---|---|---|
| 3225 | `ae46cfd6` | `bab30b02170c` | 1365 | 22 | 4.6 s |
| 3235 | `1339fd33` | `60a85605ee07` | 1396 | 24 | 4.7 s |
| 3239 | `60cad4ad` | `4c96b810d502` | 1421 | 24 | 4.6 s |
| 3328 | `8c95c73b` | `4c96b810d502` | 1427 | 24 | 4.9 s |
| 3364 | `8a2b4890` | `7b23d2c84d54` | 1436 | 24 | 4.6 s |
| 3126 | `c69643b6` | `7b23d2c84d54` | 1488 | 24 | 4.8 s |
| 3404 | `3619563d` | `7b23d2c84d54` | 1510 (1,509 in the other run) | 24 | 4.7 s |
| 3434 | `63274a79` | `7b23d2c84d54` | 1615 | 25 | 5.1 s |
| 3484 | `4b24a6c8` | `f6d3fac35204` | 1624 | 25 | 4.6 s |
| 3493 | `d42f15b7` | `f6d3fac35204` | 1631 | 25 | 5.5 s |
| 3482 | `a5f5aa6d` | `f6d3fac35204` | 1631 | 25 | 4.9 s |
| 3507 | `8240d25b` | `12c07d4ee4f0` | 1640 | 25 | 5.1 s |
| 3653 | `6ec99f89` | `79d1807b9c80` | 1677 | 25 | 5.5 s |
| 3642 | `fe3ad76e` | `79d1807b9c80` | 1681 | 25 | 8.7 s |
| 3678 | `8c1a0a7a` | `79d1807b9c80` | 1894 | 25 | 5.4 s |
| 3637 | `b551fe85` | `79d1807b9c80` | 1902 | 25 | 5.2 s |
| 3704 | `333c28d7` | `79d1807b9c80` | 1915 | 25 | 5.4 s |
| 3769 | `8b44edff` | `ce61f47b60d5` | 1957 | 25 | 5.1 s |
| 3781 | `2103e157` | `ce61f47b60d5` | 1989 | 25 | 5.4 s |
| 3818 | `b47c0529` | `1d12879de68d` | 2000 | 25 | 6.7 s |
| 3858 | `7944461a` | `84a1fb955a53` | 2059 | 25 | 5.9 s |
| 3896 | `dd149eb3` | `edf336e02ad6` | 2605 | 25 | 5.6 s |
| 3929 | `4f776f28` | `1d0c42bb9c1f` | 2703 | 25 | 6.2 s |

The 23 commits need 12 images.

## Where the versions come from

- All 23 commits have a `uv.lock`, so nothing had to be resolved by date. `uv sync --frozen` installs
  the locked versions and checks their hashes.
- Only the group `tests` is installed, as click's own tox does for its suite: pytest and what it needs.
- No package in that group needs click, at any of the 23 commits. In the lockfiles only
  `gha-update` and `uvicorn` do, for the workflow and documentation groups, which are left out.
- The Debian packages of the base image (git, ripgrep, less and a few more) are not pinned: a
  later rebuild may take newer ones.

## click is not in the image

- `import click` fails in the image alone. A `.pth` file in the environment adds one folder to the
  import path. It holds one link, `click`, to `/workspace/src/click`, which is not in the image; the
  check fails if such a folder holds anything but links into the workspace, or if the workspace is not
  empty. A test in the workspace imports the click there, and a change to it changes the result.
  Python processes that a test starts import the same copy, with an empty environment too.
- The image does hold click's name and version, in a `click-<version>.dist-info/METADATA` of
  three lines written from the commit's `pyproject.toml`. Since July 2026 `tests/test_deprecations.py`
  reads the installed version while it loads. Without it, pytest stops before the first test at the
  base commits of 6 pull requests: 3769, 3781, 3818, 3858, 3896 and 3929.
- The check for the target package asks three times whether Python finds `click`: the environment's
  Python by itself, the same with the recipe's settings, and the base image's Python. It then
  searches the whole image by name: `click.py`, Python or compiled files in any folder called
  `click`, click's wheels and source archives, and anything but `METADATA` in its dist-info folder.
  It goes by names: source kept under another name would not be found.

## What the workspace can and cannot change

The agent and the tests get the same environment, so plain `pytest` and the recipe's
`python -m pytest` agree.

- Of `src/`, Python can import `click` and nothing else. A `pytest.py` or `pluggy/` there does not
  take the place of the real one, and neither does a name that nothing installed has: `sitecustomize.py`,
  which Python looks for whenever it starts, or `msvcrt.py`, a module of Windows that Python's own
  `subprocess` looks for on every system.
- The workspace's root is not on the import path (`PYTHONSAFEPATH`), and a dist-info folder in `src/`
  cannot add a pytest plugin (`PYTEST_DISABLE_PLUGIN_AUTOLOAD`).
- The agent's user can write neither the `.pth` file nor anything else in the environment.
- No outcome at the five commits changed with any of this.
- pytest puts the `tests` folder on the import path when it loads the tests, so the files there must
  come from the pull request and not from the agent.
- As a second line, the recipe lists everything in `src/` but `src/click/` as tampering, and so the
  configuration files that pytest reads before `pyproject.toml`. None of the 23 fixes touches one.
- **Known limit:** the code under test runs in the tests' own process. It can write a complete JUnit
  file and end the process with code 0, and that run looks like any other. A run that ends early with
  code 0 looks usable too, but lacks the tests it did not reach. So a judgment must ask for exact
  test ids, take a missing one as not passed, and apply the tampering rules.

## Two faults of the first build

Both were faults of the environment, not of click, and are fixed.

| Seen | Cause | Now |
|---|---|---|
| `tests/test_deprecations.py` does not load at 8b44edff and 4f776f28 | No installed version of click to read | Name and version recorded, as above |
| 95 errors at c69643b6 and at 8240d25b, from the first pager test with `less` on | The image had no `less`, which click's CI machines have. In the fallback the test runner's capture was closed | `less` is in the base image. In the same image with `less` added: 1,488 passed, no errors |

## A test that is not steady

`test_echo_via_pager`, case "Exception in generator function argument", with `cat` or `less` as the
pager. The generator writes, then raises; click ends the pager, and the test expects that the pager
had written nothing by then. Sometimes it was quicker. This is a race in the test, not in the image.

- It failed in 5 of the 269 runs of the suite with `less`: once each at 8240d25b, 63274a79 (with both
  pagers), 4b24a6c8, d42f15b7 and 3619563d.
- The case is in the suite at the newest commit too, so it may fail at any of them.
- The tests of pull request 3493 change the same file, `tests/test_utils.py`, so that one needs several
  runs; d42f15b7 is its base commit. So does any comparison of the whole suite before and after a change.
