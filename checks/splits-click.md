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

Second reading: a separate reader gets the same paths without this page or the current split. Its
answers are not in yet.

| Pull request | Code | Test | Second reading |
|---|---|---|---|
| [3126](https://github.com/pallets/click/pull/3126) | `.gitignore`, `CHANGES.rst`, `src/click/shell_completion.py` | `tests/test_shell_completion.py` | pending |
| [3225](https://github.com/pallets/click/pull/3225) | `CHANGES.rst`, `src/click/core.py` | `tests/test_defaults.py`, `tests/test_options.py` | pending |
| [3235](https://github.com/pallets/click/pull/3235) | `.pre-commit-config.yaml`, `CHANGES.rst`, `src/click/testing.py` | `tests/test_testing.py` | pending |
| [3239](https://github.com/pallets/click/pull/3239) | `CHANGES.rst`, `docs/options.md`, `src/click/core.py` | `tests/test_options.py`, `tests/test_termui.py` | pending |
| [3328](https://github.com/pallets/click/pull/3328) | `CHANGES.rst`, `src/click/core.py`, `src/click/termui.py` | `tests/test_options.py`, `tests/test_termui.py` | pending |
| [3364](https://github.com/pallets/click/pull/3364) | `CHANGES.rst`, `docs/commands.md`, `docs/conf.py`, `src/click/core.py` | `tests/test_defaults.py` | pending |
| [3404](https://github.com/pallets/click/pull/3404) | `CHANGES.rst`, `docs/options.md`, `src/click/core.py` | `tests/test_options.py` | pending |
| [3434](https://github.com/pallets/click/pull/3434) | `CHANGES.rst`, `src/click/formatting.py` | `tests/test_formatting.py` | pending |
| [3482](https://github.com/pallets/click/pull/3482) | `CHANGES.rst`, `src/click/_termui_impl.py` | `tests/test_termui.py`, `tests/test_testing.py` | pending |
| [3484](https://github.com/pallets/click/pull/3484) | `CHANGES.rst`, `docs/advanced.md`, `src/click/core.py` | `tests/test_defaults.py`, `tests/test_options.py` | pending |
| [3493](https://github.com/pallets/click/pull/3493) | `CHANGES.rst`, `src/click/utils.py` | `tests/test_utils.py` | pending |
| [3507](https://github.com/pallets/click/pull/3507) | `CHANGES.rst`, `docs/documentation.md`, `src/click/core.py` | `tests/test_arguments.py`, `tests/test_commands.py` | pending |
| [3637](https://github.com/pallets/click/pull/3637) | `CHANGES.md`, `docs/shell-completion.md`, `src/click/shell_completion.py` | `tests/test_shell_completion.py` | pending |
| [3642](https://github.com/pallets/click/pull/3642) | `src/click/types.py` | `tests/test_types.py` | pending |
| [3653](https://github.com/pallets/click/pull/3653) | `CHANGES.md`, `src/click/termui.py` | `tests/test_termui.py` | pending |
| [3678](https://github.com/pallets/click/pull/3678) | `CHANGES.md`, `docs/documentation.md`, `src/click/core.py` | `tests/test_basic.py`, `tests/test_info_dict.py`, `tests/test_options.py` | pending |
| [3704](https://github.com/pallets/click/pull/3704) | `CHANGES.md`, `docs/testing.md`, `docs/upgrade-guides.md`, `src/click/testing.py` | `tests/test_arguments.py`, `tests/test_basic.py`, `tests/test_deprecations.py`, `tests/test_shell_completion.py`, `tests/test_testing.py`, `tests/test_utils/test_open_file.py` | pending |
| [3769](https://github.com/pallets/click/pull/3769) | `CHANGES.md`, `src/click/_termui_impl.py` | `tests/test_termui.py` | pending |
| [3781](https://github.com/pallets/click/pull/3781) | `CHANGES.md`, `src/click/_termui_impl.py`, `src/click/termui.py` | `tests/test_termui.py`, `tests/typing/typing_edit.py` | pending |
| [3818](https://github.com/pallets/click/pull/3818) | `CHANGES.md`, `docs/exceptions.md`, `src/click/core.py` | `tests/test_abort_interrupt.py` | pending |
| [3858](https://github.com/pallets/click/pull/3858) | `CHANGES.md`, `src/click/types.py` | `tests/test_types/test_Path.py`, `tests/typing/typing_path.py` | pending |
| [3896](https://github.com/pallets/click/pull/3896) | `CHANGES.md`, `docs/testing.md`, `src/click/testing.py` | `tests/test_termui.py`, `tests/test_testing.py` | pending |
| [3929](https://github.com/pallets/click/pull/3929) | `CHANGES.md`, `docs/api.md`, `docs/arguments.md`, `docs/conf.py`, `docs/handling-files.md`, `docs/testing.md`, `docs/upgrade-guides.md`, `docs/wincmd.md`, `src/click/__init__.py`, `src/click/core.py`, `src/click/testing.py`, `src/click/utils.py` | `tests/test_deprecations.py`, `tests/test_testing.py` | pending |
