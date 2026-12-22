# Miner check: pallets/click

Checked on 2026-12-22: the 10 most recently merged pull requests in the recipe's window
(2026-01-01 to 2026-12-21), kept or not. The expected reasons were written down from the pull
request data before the task writer's first run, then compared with its log. An earlier run of the
filters alone had already shown that 3929 and 3902 pass them, so those two were not blind. For
each one, the changed files and
line counts were also compared with the public `.diff` on github.com; all 10 agree.

Result: all 10 reasons and both splits match; the one statement written is only partly
faithful (see below). Second opinion: pending. A separate reader fills in the last column with
[miner-check.md](templates/miner-check.md).

| PR | Expected | Miner | Why | Second opinion |
|---|---|---|---|---|
| [3929](https://github.com/pallets/click/pull/3929) | `ambiguous_split` | same | Passes the filters: 230 source lines in 4 files, issue 3156 opened a year earlier. `src/click/testing.py` and `docs/testing.md` need a person | pending |
| [3924](https://github.com/pallets/click/pull/3924) | `size` | same | A parser rewrite, over 1,300 source lines | pending |
| [3921](https://github.com/pallets/click/pull/3921) | `no_closing_issue` | same | Source and tests, but it closes no issue | pending |
| [3919](https://github.com/pallets/click/pull/3919) | `no_source` | same | One test file, workflow, docs and `pyproject.toml` | pending |
| [3917](https://github.com/pallets/click/pull/3917) | `no_tests` | same | Only `docs/testing.md` | pending |
| [3920](https://github.com/pallets/click/pull/3920) | `lockfile_or_manifest` | same | Changes `pyproject.toml` and `uv.lock` | pending |
| [3918](https://github.com/pallets/click/pull/3918) | `no_tests` | same | One docs file | pending |
| [3902](https://github.com/pallets/click/pull/3902) | `ok` | same | 113 source lines in 2 files, issue 231 opened in 2014 | pending |
| [3912](https://github.com/pallets/click/pull/3912) | `no_tests` | same | Only the changelog | pending |
| [3911](https://github.com/pallets/click/pull/3911) | `no_tests` | same | A branch merge without a test file | pending |

## Split

| PR | Code | Test | Ambiguous |
|---|---|---|---|
| 3902 | `CHANGES.md`, `docs/documentation.md`, `src/click/_textwrap.py`, `src/click/formatting.py` | `tests/test_compat.py`, `tests/test_formatting.py` | none |
| 3929 | `CHANGES.md`, 6 other files in `docs/`, `src/click/__init__.py`, `src/click/core.py`, `src/click/utils.py` | `tests/test_deprecations.py`, `tests/test_testing.py` | `docs/testing.md`, `src/click/testing.py` |

The changed lines of 3902's two patches equal those of its `.diff` on github.com. No task is
written for 3929 until the two paths are settled in the recipe. The other eight are dropped
before the split.

## Statement

- **3902: partly.** The text is issue 231 as it stood: its title, its body and its 13 comments, all
  from 2014 and 2015, with nothing removed. But the pull request also closes issue 3362, which it
  names in its description and changelog. Issue 231 is about long words cut into single letters.
  The changed tests check that, and also that a line never breaks at a hyphen, which only issue
  3362 asks for.
- 3929 would use issue 3156. Its title was changed on 2026-07-18, before the pull request.

## The whole window

191 merged, 34 kept, 157 dropped: `no_tests` 88, `no_closing_issue` 31, `no_source` 15, `size` 8,
`ambiguous_split` 6, `lockfile_or_manifest` 5, `ai_coauthored` 2, `statement_edited` 2.

For all 34, the code patch and the test patch each apply to the base commit alone, and together
they give exactly the merge commit's tree.

Of the 34, 10 close more than one issue opened before the work began, and the statement holds only
the first: 3228, 3473, 3504, 3508, 3534, 3582, 3695, 3764, 3777, 3902. For 3504 and 3508 this is
wrong in substance: they repair a regression reported in issue 3502, while the statement is issue
3043, which an earlier pull request had already addressed.
