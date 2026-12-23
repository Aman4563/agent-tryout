# Do the hidden tests ask for more than was told?

One test at a time: would a correct fix, made from the issue text in `task.json`, the code at the
base commit and the note on names, pass it? A test that needs something found in none of these is
unfair. It is set aside: it does not decide whether a task is solved. The recipe lists each one under
`set_aside` with its exact id and a sentence, and each task's `validation.json` keeps them in a field
of their own, so that results can also be told with them counted.

All of this was settled before any coding agent saw a task.

## First reading

Written down before a second reader's answers were opened and before the validation runs.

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
| 3896 | every case that passes `context_settings` | They pass it to `invoke()`. The issue knows the name only as the command's own setting, and `invoke()` has no such parameter |

Fair in all tests: 3434, 3482, 3484, 3493, 3642, 3653, 3781, 3858. Two of these go a little beyond the
words of the issue, but follow from the code: `prompt` shares the helper that `confirm` uses (3653),
and `edit` already takes a list of names (3781). 3929 is left to the runs.

Issue texts that hint at the fix: 3493 names the line and had a diff, which is removed from our text;
3642 points at the line.

## Second reading

A separate reader judged the same tests from the pull requests, the issues' titles and first posts,
and the old code, without this page and without running anything. Our issue text also holds the
comments that were there before the pull request, which changes some answers. The two readings agree on
3126, 3235, 3364, 3482, 3484, 3493, 3507, 3642, 3678, 3781 and 3896. The others:

| Pull request | First reading | Second reading | Settled |
|---|---|---|---|
| 3225 | The case `default=Class1` is unfair | Unsure; the old tests already want it | **Fair.** The old tests and a comment in them say that such a default is called |
| 3239 | Unfair | Fairly sure they are fair, with a warning: the issue floats an error as another way | **Unfair.** The comments, which the second reader did not have, lean to an error: "I'd rather have something that reduce the surprise". A fix that follows them fails |
| 3328 | The cases with parentheses are unfair | Also unsure about the empty text | **That case is unfair too.** The issue says nothing about an empty text |
| 3404 | Two explicit defaults and the `UNSET` marker are unfair, the rest fair | Also unsure about the example itself, an environment variable against another option's default, and explicit against missing defaults | **All 18 unfair.** The issue calls the result the tests want the unwanted change, and the old commit does not behave as the issue says |
| 3434 | All fair | Unsure about the long program name: the old code prints a line there, and one too many | **That case is unfair.** The issue is about a line that is missing |
| 3637 | Three tests are unfair | Also the test of the script, for the shell's name and `Register-ArgumentCompleter` | **The script's test is fair.** The issue names PowerShell, and that command is its only way to complete. The task is dropped either way |
| 3653 | Fair: `prompt` shares the helper that `confirm` uses | Fairly sure it is fair, but a fix inside `confirm` alone would fail `prompt-no-color` | **That case is unfair.** Such a fix does all the issue asks for. It was tried and fails only this case |
| 3704 | Unfair: a deprecation is not what the issue asks | Fair, read from issue 3700, which asks for it | **Unfair.** Our text is issue 3501, about threads, whose comments send the deprecation to 3700 |
| 3769 | Unfair: `bar.pos == 20` | Fairly sure they are fair; says that changing only the shown text fails | **Unfair.** Such a change does all the issue asks for, so it should not fail |
| 3818 | Two unfair | The same two, and unsure about the one without standalone mode | **All three unfair** |
| 3858 | Fair | Fair, but a patch with wrong types passes, since only a type checker could tell | **Fair, but not enough.** An incomplete fix passes it, as below |
| 3929 | Left to the runs | The tests don't check the fix | **Dropped by the runs**: no test turns from failing to passing |

Where the two differed and the old code did not settle it, the test was set aside.

## Tried out

For the closest cases another fix that the issue allows was written and run. Each fails the tests
that are set aside, and in 3225, 3507 and 3653 only those:

| Pull request | The other fix |
|---|---|
| 3126 | Escape the line breaks in the help and keep the output format |
| 3225 | Don't call a default that came from `flag_value` |
| 3235 | Give pdb the streams from before the runner started |
| 3239 | Raise an error for `default=True` with `flag_value=False` (a rough one: it also breaks 3 old tests) |
| 3364 | Split the text into its characters, as version 7 did |
| 3507 | Put the brackets in the form for a single command only |
| 3653 | Take the colors out in `confirm` alone |
| 3769 | Show the full length once the bar is finished, as the percentage does |

## Names

A name that the tests need is given to the agent if the output of the tests before the fix tells it.

| Pull request | Name | Told by the note | Effect |
|---|---|---|---|
| 3637 | `PowerShellComplete` | Yes, it is the import that fails | None: the output format is still told nowhere |
| 3678 | `_click_default_help` | No, the test compares it with another name | The tests stay set aside |
| 3896 | `context_settings`, as a parameter of `invoke()` | No, the error is about an argument, not a missing name | The tests stay set aside |

## The tests must tell a whole fix from half of one

After an **incomplete fix** the issue's own complaint still happens for something the issue names. One
is tried on every task that has tests left, from `recipes/partial-fixes/`. The task only stays if the
tests turn it down.

| Pull request | The incomplete fix | Fixed tests that fail | Kept-working tests that fail | Task |
|---|---|---|---|---|
| 3225 | Leave out the call only for a class that comes from `flag_value`; a function named there is still called | 0 of 5 | 0 of 577 | dropped |
| 3434 | Print the line for a command's own help only; `write_usage` called directly, as in the issue, still prints an empty line | 4 of 6 | 0 of 28 | stays |
| 3482 | Leave out the wrapper that closes the stream, but only where colors are wanted | 1 of 1 | 0 of 255 | stays |
| 3484 | Tell the callback the source early, but not for a default | 3 of 3 | 0 of 680 | stays |
| 3507 | Mark the command as optional only in groups that take several commands | 1 of 1 | 0 of 187 | stays |
| 3637 | Print a script for PowerShell, but no completions | 0 of 55 | 0 of 0 | dropped |
| 3642 | Swap the order of the two comparisons | 1 of 1 | 0 of 42 | stays |
| 3653 | Take the colors out in `confirm` only if the context turns colors off | 1 of 1 | 0 of 219 | stays |
| 3781 | Accept a path when running, but leave the type of the argument, which is the complaint, as it was | 0 of 1 | 0 of 258 | dropped |
| 3818 | Guard only the message `Aborted!` | 1 of 3 | 0 of 2 | stays |
| 3858 | Let `click.Path` take a type argument, but don't derive it from `path_type` | 0 of 1 | 0 of 8 | dropped |

Each incomplete fix of a task that stays was run beside the code it changes, to see that it does
something:

| Pull request | Better after it | Still wrong after it |
|---|---|---|
| 3434 | The help of a command without arguments or options shows its usage | `write_usage("program")`, the issue's example |
| 3482 | `echo_via_pager(..., color=True)` under the runner | The same without `color`, the issue's example |
| 3484 | The source of a value from the command line | The source of a default, half of the issue's example |
| 3507 | A group that takes several commands | A plain group, the issue's example |
| 3642 | `convert("-")` gives no warning | `convert("")`, the issue's example, still does. `convert(b"-")`, which gave none, now does too |
| 3653 | `confirm` where the context turns colors off | `invoke(color=False)`, the issue's example |
| 3818 | A second Ctrl-C while `Aborted!` is printed | A second Ctrl-C while the line break before it is printed |

After a **regression**, from `recipes/regressions/`, the complaint is gone but something else that
worked is not. If the tests miss it, the task stays and is marked as weak.

| Pull request | The change that breaks something | Fixed tests that fail | Kept-working tests that fail | Verdict |
|---|---|---|---|---|
| 3225 | Never call a default that is a class, also one given as `default` | 0 of 5 | 6 of 577 | noticed |
| 3434 | Print the name with no space after it for arguments either | 0 of 6 | 23 of 28 | noticed |
| 3482 | Never take the colors out for standard output | 0 of 1 | 1 of 255 | noticed |
| 3484 | Set the source early and never restore it when the option loses to another | 0 of 3 | 0 of 680 | tests are weak |
| 3507 | Put the brackets always, also where a command is needed | 0 of 1 | 1 of 187 | noticed |
| 3642 | Never treat the value as a dash | 0 of 1 | 0 of 42 | tests are weak |
| 3653 | Always take the colors out in `confirm`, also when they are wanted | 0 of 1 | 1 of 219 | noticed |
| 3818 | Leave with code 1 from inside, also when the caller asked for the exception | 0 of 3 | 0 of 2 | tests are weak |

3225 was dropped by its incomplete fix, which leaves plain functions called as before. A comment in its
issue names them, but every test that counts uses a class. In 3781 the complaint is about the
type that a type checker sees, and no test here can see that; the same holds for 3858.

The regressions of 3225, 3507 and 3653 were first taken for incomplete fixes. They are not: the complaint
is gone after them. Each of the three then got a real one.

## Hints in the issue text

- 3493: the issue on GitHub has a "Suggested fix" with a working change of one line. Our text has the
  change removed but names the line. **Dropped.**
- 3642: the issue links the exact line and suggests to convert the type, without code. Kept, with a
  label. 3235 and 3482 have such a label too.
- 3493 and 3769 hold a maintainer's note that they take no pull requests made with AI. It is not part
  of the problem and changes nothing about it. Nothing is sent to click: the work stays local.
