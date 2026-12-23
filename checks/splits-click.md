# Split check: pallets/click

Each mined pull request is cut into a code patch, the fix to be found, and a test patch, which stays
hidden. This page checks that every file is on the right side, for all 23 mined pull requests.

Result of the first reading: every path is on the right side, and no further override is needed.

- Two paths could be read either way, and `split_overrides` in the recipe settles both as code:
  `src/click/testing.py` is the test runner click gives its users, `docs/testing.md` its manual.
  They occur in 3235, 3704, 3896 and 3929.
- `tests/typing/typing_edit.py` (3781) and `tests/typing/typing_path.py` (3858) are for type checkers.
  They are tests and stay hidden, but pytest does not collect them, so they decide nothing.
- No hidden file is needed for a fix to work, and no test patch touches a `conftest.py` or another
  support file.
- Settings files (`.gitignore`, `.pre-commit-config.yaml`, `docs/conf.py`) are code: they check nothing.

Second reading: a separate reader got the same 111 paths without this page or the current split, and
sorted them into code (28), test (40) and neither (43: changelog, documentation, settings). It found no
file that mixes code and tests, and no helper in a test file that a fix needs. The two readings have
no disagreement: all 40 are tests here, and the other 71 are code. Only two sides exist here, and the
reader puts "neither" with code then: it is kept from the agent, and it does not judge the agent's work.

What is kept from the agent includes the changelog and documentation of the pull request, which
describe the fix. The agent's workspace is an archive of the base commit in a repository with one
commit. Compared line by line, the base commits hold none of the lines (over 12 characters) that the pull requests add
to these files, apart from 12 general ones such as `@click.command()` that the old files have anyway.

The same two readers also judged whether the hidden tests ask for more than was told, and which issues
give the fix away: see [fairness-click.md](fairness-click.md).

| Pull request | Code | Of these neither, to the second reader | Test |
|---|---|---|---|
| [3126](https://github.com/pallets/click/pull/3126) | `.gitignore`, `CHANGES.rst`, `src/click/shell_completion.py` | `.gitignore`, `CHANGES.rst` | `tests/test_shell_completion.py` |
| [3225](https://github.com/pallets/click/pull/3225) | `CHANGES.rst`, `src/click/core.py` | `CHANGES.rst` | `tests/test_defaults.py`, `tests/test_options.py` |
| [3235](https://github.com/pallets/click/pull/3235) | `.pre-commit-config.yaml`, `CHANGES.rst`, `src/click/testing.py` | `.pre-commit-config.yaml`, `CHANGES.rst` | `tests/test_testing.py` |
| [3239](https://github.com/pallets/click/pull/3239) | `CHANGES.rst`, `docs/options.md`, `src/click/core.py` | `CHANGES.rst`, `docs/options.md` | `tests/test_options.py`, `tests/test_termui.py` |
| [3328](https://github.com/pallets/click/pull/3328) | `CHANGES.rst`, `src/click/core.py`, `src/click/termui.py` | `CHANGES.rst` | `tests/test_options.py`, `tests/test_termui.py` |
| [3364](https://github.com/pallets/click/pull/3364) | `CHANGES.rst`, `docs/commands.md`, `docs/conf.py`, `src/click/core.py` | `CHANGES.rst`, `docs/commands.md`, `docs/conf.py` | `tests/test_defaults.py` |
| [3404](https://github.com/pallets/click/pull/3404) | `CHANGES.rst`, `docs/options.md`, `src/click/core.py` | `CHANGES.rst`, `docs/options.md` | `tests/test_options.py` |
| [3434](https://github.com/pallets/click/pull/3434) | `CHANGES.rst`, `src/click/formatting.py` | `CHANGES.rst` | `tests/test_formatting.py` |
| [3482](https://github.com/pallets/click/pull/3482) | `CHANGES.rst`, `src/click/_termui_impl.py` | `CHANGES.rst` | `tests/test_termui.py`, `tests/test_testing.py` |
| [3484](https://github.com/pallets/click/pull/3484) | `CHANGES.rst`, `docs/advanced.md`, `src/click/core.py` | `CHANGES.rst`, `docs/advanced.md` | `tests/test_defaults.py`, `tests/test_options.py` |
| [3493](https://github.com/pallets/click/pull/3493) | `CHANGES.rst`, `src/click/utils.py` | `CHANGES.rst` | `tests/test_utils.py` |
| [3507](https://github.com/pallets/click/pull/3507) | `CHANGES.rst`, `docs/documentation.md`, `src/click/core.py` | `CHANGES.rst`, `docs/documentation.md` | `tests/test_arguments.py`, `tests/test_commands.py` |
| [3637](https://github.com/pallets/click/pull/3637) | `CHANGES.md`, `docs/shell-completion.md`, `src/click/shell_completion.py` | `CHANGES.md`, `docs/shell-completion.md` | `tests/test_shell_completion.py` |
| [3642](https://github.com/pallets/click/pull/3642) | `src/click/types.py` | none | `tests/test_types.py` |
| [3653](https://github.com/pallets/click/pull/3653) | `CHANGES.md`, `src/click/termui.py` | `CHANGES.md` | `tests/test_termui.py` |
| [3678](https://github.com/pallets/click/pull/3678) | `CHANGES.md`, `docs/documentation.md`, `src/click/core.py` | `CHANGES.md`, `docs/documentation.md` | `tests/test_basic.py`, `tests/test_info_dict.py`, `tests/test_options.py` |
| [3704](https://github.com/pallets/click/pull/3704) | `CHANGES.md`, `docs/testing.md`, `docs/upgrade-guides.md`, `src/click/testing.py` | `CHANGES.md`, `docs/testing.md`, `docs/upgrade-guides.md` | `tests/test_arguments.py`, `tests/test_basic.py`, `tests/test_deprecations.py`, `tests/test_shell_completion.py`, `tests/test_testing.py`, `tests/test_utils/test_open_file.py` |
| [3769](https://github.com/pallets/click/pull/3769) | `CHANGES.md`, `src/click/_termui_impl.py` | `CHANGES.md` | `tests/test_termui.py` |
| [3781](https://github.com/pallets/click/pull/3781) | `CHANGES.md`, `src/click/_termui_impl.py`, `src/click/termui.py` | `CHANGES.md` | `tests/test_termui.py`, `tests/typing/typing_edit.py` |
| [3818](https://github.com/pallets/click/pull/3818) | `CHANGES.md`, `docs/exceptions.md`, `src/click/core.py` | `CHANGES.md`, `docs/exceptions.md` | `tests/test_abort_interrupt.py` |
| [3858](https://github.com/pallets/click/pull/3858) | `CHANGES.md`, `src/click/types.py` | `CHANGES.md` | `tests/test_types/test_Path.py`, `tests/typing/typing_path.py` |
| [3896](https://github.com/pallets/click/pull/3896) | `CHANGES.md`, `docs/testing.md`, `src/click/testing.py` | `CHANGES.md`, `docs/testing.md` | `tests/test_termui.py`, `tests/test_testing.py` |
| [3929](https://github.com/pallets/click/pull/3929) | `CHANGES.md`, `docs/api.md`, `docs/arguments.md`, `docs/conf.py`, `docs/handling-files.md`, `docs/testing.md`, `docs/upgrade-guides.md`, `docs/wincmd.md`, `src/click/__init__.py`, `src/click/core.py`, `src/click/testing.py`, `src/click/utils.py` | `CHANGES.md`, `docs/api.md`, `docs/arguments.md`, `docs/conf.py`, `docs/handling-files.md`, `docs/testing.md`, `docs/upgrade-guides.md`, `docs/wincmd.md` | `tests/test_deprecations.py`, `tests/test_testing.py` |
