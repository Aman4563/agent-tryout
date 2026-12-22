# Miner check: pallets/click

Checked on 2026-12-22, in two parts: the keep-or-drop reason of the 10 most recently merged pull
requests in the recipe's window (2026-01-01 to 2026-12-21), and the statement of the 5 most
recently merged ones that are kept.

Result: all 10 reasons match. All 5 statements hold the issue's text faithfully and completely,
and none gives the fix away. 3 of the 5 cover what the tests check, 3818 does so in part and 3637
does not.

Second opinion: pending. A separate reader fills in the last columns with
[miner-check.md](templates/miner-check.md).

## Keep or drop

The expected reasons were written down from the pull request data before the task writer's
first run. An earlier run of the filters alone had already shown that 3929 and 3902 pass them, so
those two were not blind. The rules for several issues and for used issues came later; the reason
of 3902 was then judged again from its two issues. For each of the 10, the changed files and line
counts equal those of the public `.diff` on github.com.

| PR | Expected | Miner | Why | Second opinion |
|---|---|---|---|---|
| [3929](https://github.com/pallets/click/pull/3929) | `ambiguous_split` | same | Passes the filters: 230 source lines in 4 files, issue 3156 opened a year earlier. `src/click/testing.py` and `docs/testing.md` need a person | pending |
| [3924](https://github.com/pallets/click/pull/3924) | `size` | same | A parser rewrite, over 1,300 source lines | pending |
| [3921](https://github.com/pallets/click/pull/3921) | `no_closing_issue` | same | Source and tests, but it closes no issue | pending |
| [3919](https://github.com/pallets/click/pull/3919) | `no_source` | same | One test file, workflow, docs and `pyproject.toml` | pending |
| [3917](https://github.com/pallets/click/pull/3917) | `no_tests` | same | Only `docs/testing.md` | pending |
| [3920](https://github.com/pallets/click/pull/3920) | `lockfile_or_manifest` | same | Changes `pyproject.toml` and `uv.lock` | pending |
| [3918](https://github.com/pallets/click/pull/3918) | `no_tests` | same | One docs file | pending |
| [3902](https://github.com/pallets/click/pull/3902) | `several_issues` | same | Closes issues 231 (2014) and 3362 (April 2026), both opened before its first commit | pending |
| [3912](https://github.com/pallets/click/pull/3912) | `no_tests` | same | Only the changelog | pending |
| [3911](https://github.com/pallets/click/pull/3911) | `no_tests` | same | A branch merge without a test file | pending |

3929 closes two issues, but 3930 was opened after its first commit, so only 3156 counts. Its split:

| Code | Test | Ambiguous |
|---|---|---|
| `CHANGES.md`, 6 other files in `docs/`, `src/click/__init__.py`, `src/click/core.py`, `src/click/utils.py` | `tests/test_deprecations.py`, `tests/test_testing.py` | `docs/testing.md`, `src/click/testing.py` |

No task is written for it until the two paths are settled in the recipe.

## Statements

Each statement was compared line by line with the issue's page on github.com, and read against the
code patch and the test patch. The changed lines of both patches together equal the public `.diff`.

| PR | Issue | Text faithful and complete | Gives the fix away | Covers what the tests check | Second opinion |
|---|---|---|---|---|---|
| [3858](https://github.com/pallets/click/pull/3858) | [3822](https://github.com/pallets/click/issues/3822) | Yes: title, body, 3 of 4 comments; the fourth came later. One link to an earlier pull request is replaced | No | Yes. The runtime test checks that `click.Path` takes a type argument, which the title asks for; the rest is a typing file for type checkers | pending |
| [3818](https://github.com/pallets/click/pull/3818) | [3802](https://github.com/pallets/click/issues/3802) | Yes: title and body; both comments came later | No | **Partly.** The issue asks that a second Ctrl-C while aborting is handled. The tests also fix choices it does not state: an error keeps its own exit code, a finished run keeps code 0, and `sys.exit` is called again after an interrupt | pending |
| [3781](https://github.com/pallets/click/pull/3781) | [2869](https://github.com/pallets/click/issues/2869) | Yes: title and body; no comments | No | Yes for a single path. The tests also pass a list of paths, which the issue does not mention | pending |
| [3769](https://github.com/pallets/click/pull/3769) | [3571](https://github.com/pallets/click/issues/3571) | Yes: title, body and the one comment | No | Yes. The tests also drive the bar with `update()`, the same behavior | pending |
| [3637](https://github.com/pallets/click/pull/3637) | [2672](https://github.com/pallets/click/issues/2672) | Yes: title, body, 3 of 4 comments; the fourth came later | No. It names a separate package that does the same job | **No.** The issue asks for PowerShell completion in general. The tests need the class name `PowerShellComplete`, the shell name `powershell`, three lines per completion and `_` for missing help | pending |

The comment kept in 3769 says that the project does not accept AI generated pull requests. It is
part of what the author saw, but an agent may read it as a reason to stop.

## The whole window

191 merged, 21 kept, 170 dropped: `no_tests` 88, `no_closing_issue` 31, `no_source` 15,
`several_issues` 12, `size` 8, `lockfile_or_manifest` 5, `ambiguous_split` 4,
`issue_already_used` 3, `ai_coauthored` 2, `statement_edited` 2.

For all 21, the code patch and the test patch each apply to the base commit alone, and together
they give exactly the merge commit's tree.

The three used issues:

| PR | Issue | Earlier fix |
|---|---|---|
| 3363 | 2012 | 3030, merged in August 2025; the issue was opened again the next day for the cases left |
| 3533 | 3449 | 3482, merged 12 days before and itself kept |
| 3578 | 1272 | 1273, merged in 2020 |

Two kept tasks use the title the issue had when the pull request was opened: 3211 and 3484. The
log marks them with `earlier_title`.
