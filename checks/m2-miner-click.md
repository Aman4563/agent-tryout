# Miner check: pallets/click

Checked on 2026-12-22, in two parts: the keep-or-drop reason of the 10 most recently merged pull
requests in the recipe's window (2026-01-01 to 2026-12-21), and the statement of the 5 most
recently merged ones that are kept.

Result: all 10 reasons match. All 5 statements hold the issue's text faithfully and completely,
and none gives the fix away. 3 of the 5 cover what the tests check, 3818 does so in part and 3637
does not.

Second opinion: a separate reader, who saw neither these verdicts nor the miner's log, judged 15
pull requests with [miner-check.md](templates/miner-check.md): the 10 below and the 5 with a
statement. All 15 reasons agree, and the reader found no text that gives a fix away. On the tests
the two differ for 3858: the reader says partly, because the removed link to #3407 is a loss to the
statement. #3407 introduced the problem and is not the fix; the miner removes the address of every
pull request of the repository, because it cannot tell the two apart.

Both checks were made before `src/click/testing.py` and `docs/testing.md` were settled as code.
Since then 3929 is kept, as noted in the table, and the statements of the 5 checked are unchanged.

## Keep or drop

The expected reasons were written down from the pull request data before the task writer's
first run. An earlier run of the filters alone had already shown that 3929 and 3902 pass them, so
those two were not blind. The rules for several issues and for used issues came later; the reason
of 3902 was then judged again from its two issues. For each of the 10, the changed files and line
counts equal those of the public `.diff` on github.com.

| PR | Expected | Miner | Why | Second opinion |
|---|---|---|---|---|
| [3929](https://github.com/pallets/click/pull/3929) | `ambiguous_split` | same | Passes the filters: 230 source lines in 4 files, issue 3156 opened a year earlier. `src/click/testing.py` and `docs/testing.md` need a person. **Now `ok`**: the recipe settles both as code | agrees |
| [3924](https://github.com/pallets/click/pull/3924) | `size` | same | A parser rewrite, over 1,300 source lines | agrees |
| [3921](https://github.com/pallets/click/pull/3921) | `no_closing_issue` | same | Source and tests, but it closes no issue | agrees |
| [3919](https://github.com/pallets/click/pull/3919) | `no_source` | same | One test file, workflow, docs and `pyproject.toml` | agrees |
| [3917](https://github.com/pallets/click/pull/3917) | `no_tests` | same | Only `docs/testing.md` | agrees |
| [3920](https://github.com/pallets/click/pull/3920) | `lockfile_or_manifest` | same | Changes `pyproject.toml` and `uv.lock` | agrees |
| [3918](https://github.com/pallets/click/pull/3918) | `no_tests` | same | One docs file | agrees |
| [3902](https://github.com/pallets/click/pull/3902) | `several_issues` | same | Closes issues 231 (2014) and 3362 (April 2026), both opened before its first commit | agrees |
| [3912](https://github.com/pallets/click/pull/3912) | `no_tests` | same | Only the changelog | agrees |
| [3911](https://github.com/pallets/click/pull/3911) | `no_tests` | same | A branch merge without a test file | agrees |

3929 closes two issues, but 3930 was opened after its first commit, so only 3156 counts. Its split:

| Code | Test | Ambiguous |
|---|---|---|
| `CHANGES.md`, 6 other files in `docs/`, `src/click/__init__.py`, `src/click/core.py`, `src/click/utils.py` | `tests/test_deprecations.py`, `tests/test_testing.py` | `docs/testing.md`, `src/click/testing.py` |

With the two paths settled, both files are code.

## Statements

Each statement was compared line by line with the issue's page on github.com, and read against the
code patch and the test patch. The changed lines of both patches together equal the public `.diff`.

| PR | Issue | Text faithful and complete | Gives the fix away | Covers what the tests check | Second opinion on the tests |
|---|---|---|---|---|---|
| [3858](https://github.com/pallets/click/pull/3858) | [3822](https://github.com/pallets/click/issues/3822) | Yes: title, body, 3 of 4 comments; the fourth came later. One link to an earlier pull request is replaced | No | Yes. The runtime test checks that `click.Path` takes a type argument, which the title asks for; the rest is a typing file for type checkers | Partly: the removed link to #3407 is a loss |
| [3818](https://github.com/pallets/click/pull/3818) | [3802](https://github.com/pallets/click/issues/3802) | Yes: title and body; both comments came later | No | **Partly.** The issue asks that a second Ctrl-C while aborting is handled. The tests also fix choices it does not state: an error keeps its own exit code, a finished run keeps code 0, and `sys.exit` is called again after an interrupt | Partly |
| [3781](https://github.com/pallets/click/pull/3781) | [2869](https://github.com/pallets/click/issues/2869) | Yes: title and body; no comments | No | Yes for a single path. The tests also pass a list of paths, which the issue does not mention | Yes |
| [3769](https://github.com/pallets/click/pull/3769) | [3571](https://github.com/pallets/click/issues/3571) | Yes: title, body and the one comment | No | Yes. The tests also drive the bar with `update()`, the same behavior | Yes |
| [3637](https://github.com/pallets/click/pull/3637) | [2672](https://github.com/pallets/click/issues/2672) | Yes: title, body, 3 of 4 comments; the fourth came later | No. It names a separate package that does the same job | **No.** The issue asks for PowerShell completion in general. The tests need the class name `PowerShellComplete`, the shell name `powershell`, three lines per completion and `_` for missing help | No |

The comment kept in 3769 says that the project does not accept AI generated pull requests. It is
part of what the author saw, but an agent may read it as a reason to stop.

## The whole window

191 merged, 23 kept, 168 dropped: `no_tests` 88, `no_closing_issue` 31, `no_source` 15,
`several_issues` 12, `size` 8, `lockfile_or_manifest` 5, `issue_already_used` 3, `ai_coauthored` 2,
`statement_edited` 2, `excluded_by_review` 2.

For all 23, the code patch and the test patch each apply to the base commit alone, and together
they give exactly the merge commit's tree. Compared with the text GitHub's API returns, the 23
statements differ only by earlier titles, removed links and one removed diff.

3235, 3704, 3896 and 3929 are kept since the recipe settles `src/click/testing.py` and
`docs/testing.md` as code: the first is the test runner that click gives its users, the second its
documentation. Two are excluded because the issue tells the fix: in 3466 a comment explains the
cause and says to write the script as bytes; in 3211 the issue holds the new method as plain code.

The three used issues:

| PR | Issue | Earlier fix |
|---|---|---|
| 3363 | 2012 | 3030, merged in August 2025; the issue was opened again the next day for the cases left |
| 3533 | 3449 | 3482, merged 12 days before and itself kept |
| 3578 | 1272 | 1273, merged in 2020 |

Two kept tasks use the title the issue had when the pull request was opened: 3235 and 3484.
The log marks them with `earlier_title`, and 3493, whose issue held a diff, with `diff_removed`.

## Fixes told in words

The miner removes pasted diffs and links, not explanations. The first reader read the statements
of the 23 kept and of 3211 against their code patches for this; nobody has repeated it.

- **Tells the fix, excluded:** 3211. The issue's body holds the new method as plain code, and a
  comment holds it again as a patch at run time.
- **Points close to it:** 3235 (comments replace the streams that `pdb` reads, the idea of the fix),
  3482 (a comment names the exact cause), 3493 (the diff is gone, but the line to change is still
  linked), 3642 (names the line and suggests converting the type), 3678 (a comment proposes a warning,
  one half of the fix), 3404 (a comment names the cause), 3126 (the issue names the cause).
- **Recorded as hinted:** 3235 and 3482, the closest of these. The recipe lists them under
  `hinted_prs` and the reason is in the task's `labels.hint`, so results can be told without them.
- **Tells the decision, not the code:** 3704 (comments agree to deprecate the function, which is what
  was done; the title asks for something else).
- **Nothing told:** 3225, 3239, 3328, 3364, 3434, 3484, 3507, 3637, 3653, 3769, 3781, 3818, 3858,
  3896, 3929.

The same reading found tests that the statement does not cover: 3328 (the tests want the text in
parentheses, the issue shows it without), 3896 (a new argument has to be called `context_settings`)
and 3929 (the issue does not list what has to be removed).
