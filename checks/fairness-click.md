# Do the hidden tests ask for more than was told?

One test at a time: would a correct fix, made from the issue text in `task.json`, the code at the
base commit and the note on names, pass it? A test that needs something found in none of these is
unfair. This is the first reading. It was written down before a second reader's answers were opened
and before the tests were run for validation, so exact test ids and the effect on each task follow
later.

| Pull request | Unfair tests | Why |
|---|---|---|
| 3126 | the three `fish` cases of `test_full_complete`; `test_fish_multiline_help_complete` | They want one field per line and `_` for no help. The issue asks only that several lines of help work; escaping them in the old format does that too |
| 3225 | `test_callable_flag_value_get_default_override`, both `default=True` cases; `test_callable_flag_value_not_instantiated`, case `default=Class1` | The first want the attribute to stay `True`, one way to build the fix. The last wants a class given as the default to be called, while the issue complains that `default=Foo` is |
| 3235 | `test_pdb_uses_real_streams` | Wants exactly `sys.__stdin__` and `sys.__stdout__`. The issue leaves the way open and its workarounds use the streams from before the runner started |
| 3239 | every case that expects `True` for `default=True, flag_value=False` | The issue shows that result, but asks whether it should be an error instead, and the maintainers in the comments lean to an error and documentation |
| 3328 | every case that looks for `(custom)` with parentheses | The issue shows the wanted prompt without them: `Name [show_default]:` |
| 3364 | the two cases that split a text at spaces | The issue shows the old result, one item per character. Splitting like an environment variable is said nowhere |
| 3404 | the cases where both options carry a default; the one with the internal `UNSET` in `default_map` | The comments settle one explicit `default=True` among several options, not these |
| 3507 | the chain case with `invoke_without_command` | `[COMMAND1] [ARGS]... [COMMAND2 [ARGS]...]...` is one of several sensible forms; the issue shows the plain one only |
| 3637 | the `powershell` cases of `test_full_complete`; `test_powershell_format_completion` | Format, `_` for no help, and a newline as one space are free choices. The class name can come from the note |
| 3678 | `test_param_named_help`, `test_param_squatting_help_option_name`, the cases of `test_info_dict.py` with the help option, `test_argument_sharing_param_name_warning` | The stored name `_click_default_help` and the two warnings are told nowhere |
| 3704 | `test_isolated_filesystem_deprecated` | The issue is about threads; the comments move the deprecation to another issue |
| 3769 | `test_progressbar_lands_on_final_position` | Besides `20/20` it wants `bar.pos == 20`. The percentage, which the issue names as the example, is right because it looks at `finished`; the same fix for the position leaves `pos` at 14 |
| 3818 | `test_interrupt_while_reporting_error`; `test_interrupt_while_exiting_after_success` | Which exit code wins after a late interrupt is not said, nor that `sys.exit` is called twice |
| 3896 | every case that passes `context_settings` | The parameter's name is told nowhere |

Fair in all tests: 3434, 3482, 3484, 3493, 3642, 3653, 3781, 3858. Two of these go a little beyond the
words of the issue, but follow from the code: `prompt` shares the helper that `confirm` uses (3653),
and `edit` already takes a list of names (3781). 3929 is left to the runs.

Issue texts that hint at the fix: 3493 names the line and had a diff, which is removed from our text;
3642 points at the line.
