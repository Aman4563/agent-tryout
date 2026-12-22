import time
from collections.abc import Callable
from datetime import datetime, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tests.unit.hostile import INPUTS, SIZES
from tests.unit.prs import T0
from tests.unit.test_split import section
from tryout.mine.github import Comment, IssueRef, TitleChange
from tryout.mine.statement import (
    StatementError,
    _found,
    build_statement,
    solution_in_statement,
    title_was_changed,
)

REPO = "pallets/click"
OPENED = T0
BEFORE = T0 - timedelta(days=1)
GONE = "[link removed]"


def issue(
    body: str = "b", title: str = "t", comments: tuple[Comment, ...] = (), **more: object
) -> IssueRef:
    values = {
        "number": 5,
        "repo": REPO,
        "created_at": BEFORE,
        "title": title,
        "body": body,
        "comments": comments,
    }
    return IssueRef.model_validate({**values, **more})


def said(body: str, at: datetime = BEFORE, **more: object) -> Comment:
    return Comment.model_validate(
        {"author": "ann", "created_at": at, "body": body, "hidden": False, **more}
    )


def body(text: str, fix_shas: tuple[str, ...] = ()) -> str:
    statement = build_statement(issue(text), OPENED, REPO, 77, fix_shas=fix_shas)
    assert statement.startswith("t\n\n")
    return statement[3:]


def test_statement_layout() -> None:
    statement = build_statement(issue(comments=(said("one"), said("two"))), OPENED, REPO, 77)
    assert statement == "t\n\nb\n\n---\nComment by @ann:\none\n\n---\nComment by @ann:\ntwo"


def test_statement_strips_images_and_fix_links() -> None:
    text = (
        "See ![shot](https://x.y/a.png) and <img width=1 src='a>b'> and <IMG src=x>.\n"
        "Fix: https://github.com/pallets/click/pull/77.\n"
        "Also https://github.com/pallets/click/commit/abc1234 and\n"
        "https://github.com/pallets/click/compare/main...fix, "
        "[my branch](https://github.com/pallets/click/pull/77/files#diff-1)"
    )
    assert body(text) == (f"See  and  and .\nFix: {GONE}.\nAlso {GONE} and\n{GONE}, {GONE}")


@pytest.mark.parametrize(
    "link",
    [
        "http://www.github.com/pallets/click/pull/9",
        "HTTPS://GitHub.com/Pallets/Click/pull/9?x=1",
        "github.com/pallets/click/pull/9",
        "<https://github.com/pallets/click/pull/9>",
        "https://redirect.github.com/pallets/click/pull/9",
        "https://api.github.com/repos/pallets/click/pulls/9",
        "https://github.com/pallets/click/issues/77",
        "https://github.com/pallets/click/issues/77#issuecomment-1",
        "https://github.com/ann/click/commit/abc",
        "https://github.com/ann/click/compare/main...ann:click:fix",
        "https://patch-diff.githubusercontent.com/raw/pallets/click/pull/9.diff",
        "[`a[0]` b](https://github.com/pallets/click/pull/9 \"title (x)\")",
        "[![alt [x]](https://x.y/a.png)](https://github.com/pallets/click/pull/9)",
        "#77",
        "GH-77",
        "PR#77",
        "PR #77",
        "PR-77",
        "PR 77",
        "pull/77",
        "refs/pull/77/head",
        "https://github.com:443/pallets/click/pull/9",
        "/pallets/click/pull/9",
        "pallets/click/commit/abc1234",
        "[a](../pull/9)",
        "[a](../../commit/abc1234)",
        "[a](/pallets/click/compare/a...b)",
        "[a](pull/9#issuecomment-1)",
        "[a](../issues/77)",
        "[a](<../pull/9>)",
        "https://github.com//pallets/click/pull/9",
        "https://github.dev/pallets/click/pull/9",
        "pallets/click#77",
        "Pallets/Click#77",
    ],
)  # fmt: skip
def test_ways_to_link_the_fix(link: str) -> None:
    assert body(f"a {link} b") == f"a {GONE} b"
    assert body(f"({link})") == f"({GONE})"


def test_an_emphasized_number_of_the_fix_is_removed() -> None:
    assert body("_#77_ **#77** _#770_ a#77") == f"_{GONE}_ **{GONE}** _#770_ a#77"


@pytest.mark.parametrize(
    "text",
    [
        "https://github.com/pallets/click/issues/770",
        "https://github.com/pallets/click/issues/76",
        "https://github.com/pallets/click/blob/main/src/click/core.py#L77",
        "https://github.com/pallets/flask/pull/77",
        "https://example.com/a#77",
        "https://notgithub.com/pallets/click/pull/9",
        "#770 #76 a#77 &#77; other/repo#77 pallets/click#770",
        "[text](https://x.y) [a][b]",
        "a ! [b] (c)",
        "PR#770 PR 7 SPR#77 pull/770 git fetch origin pull/9/head",
        "[a](../issues/9) [a](docs/pull/9x.md) pallets/flask/pull/9",
        "a/pallets/click/pull/9 http://x.y/pallets/click/pull/9",
    ],
)
def test_other_text_is_kept(text: str) -> None:
    assert body(text) == text


def test_hashes_of_the_fix_are_removed() -> None:
    sha = "0123456789abcdef0123456789abcdef01234567"
    kept = "bisected to fedcba9876, 0123456 7, 012345, x0123456, build 20241221"
    text = f"{sha} 01234567 0123456789ABCDEF `012345678`"
    assert body(text, (sha,)) == " ".join(["[commit removed]"] * 3) + " `[commit removed]`"
    assert body("8.2.dev3+g0123456 v8-5-g01234567", (sha,)) == (
        "8.2.dev3+[commit removed] v8-5-[commit removed]"
    )
    assert body("_0123456_ g012345 gg0123456", (sha,)) == "_[commit removed]_ g012345 gg0123456"
    assert body(f"fixed on main@{sha}", (sha,)) == "fixed on main@[commit removed]"
    assert body(kept.replace("0123456 7", "7654321 7"), (sha,)) == kept.replace(
        "0123456 7", "7654321 7"
    )
    assert body(text) == text


DIFF = "@@ -1,2 +1,2 @@ def f():\n a\n-b\n+c"


@pytest.mark.parametrize(
    "block",
    [
        "```diff\n- a\n+ b\n```",
        "```suggestion\nnew code\n```",
        "~~~~ patch\n```\n+ b\n~~~~~",
        f"```\n{DIFF}\n```",
        f"```python\ndiff --git a/x b/x\n{DIFF}\n```",
        DIFF,
        f"diff --git a/x b/x\nindex 1..2 100644\n--- a/x\n+++ b/x\n{DIFF}",
        f"--- a/x.py\n+++ b/x.py\n{DIFF}\n\\ No newline at end of file",
        "```diff-python\n+ b\n```",
        "``` .diff\n+ b\n```",
        "```{.diff}\n+ b\n```",
        "```Suggestion:-0+0\nnew\n```",
        f"{DIFF}\n+more\n-than\n+counted",
        '<pre lang="diff">\n-a\n\n+b\n</pre>',
        "<PRE class=x lang=diff>-a\n+b</PRE>",
        '<pre><code class="language-diff">-a\n+b</code></pre>',
    ],
)
def test_pasted_diffs_are_removed(block: str) -> None:
    assert body(f"Before\n\n{block}\n\nAfter") == "Before\n\n[diff removed]\n\nAfter"
    quoted = "\n".join("> " + line for line in block.split("\n"))
    assert body(f"Before\n\n{quoted}\n\nAfter") == "Before\n\n[diff removed]\n\nAfter"


INDENTED = [
    DIFF,
    f"diff --git a/x b/x\n--- a/x\n+++ b/x\n{DIFF}\n\n+more",
    "```diff\n- a\n\n+ b\n```",
    f"```\n{DIFF}\n```",
]


@pytest.mark.parametrize("block", INDENTED)
@pytest.mark.parametrize("indent", ["  ", "    ", "\t", "          "])
def test_an_indented_diff_is_removed(block: str, indent: str) -> None:
    inside = "\n".join(indent + line if line else line for line in block.split("\n"))
    for before, after in (("Before", "After"), ("- item", "- next"), ("1. item", "After")):
        text = body(f"{before}\n\n{inside}\n\n{after}")
        for trace in ("+c", "- a", "+ b", "-b", "@@", "+++", "+more"):
            assert trace not in text, trace
        assert text.startswith(before) and text.endswith(after)
        assert "[diff removed]" in text


@pytest.mark.parametrize("mark", ["- ", "* ", "1. ", "> - ", "- > "])
def test_a_diff_that_opens_a_list_item_is_removed(mark: str) -> None:
    pad = "".join(c if c == ">" else " " for c in mark)
    for block in INDENTED:
        lines = block.split("\n")
        inside = "\n".join([mark + lines[0], *(pad + line for line in lines[1:])])
        text = body(f"Before\n\n{inside}\n\nAfter")
        assert "+" not in text and text.startswith("Before\n\n") and text.endswith("\n\nAfter")


def test_images_in_code_samples_are_kept() -> None:
    sample = '<img src="a.png"> ![a](b)'
    kept = (
        f"```html\n{sample}\n```\n\n    {sample}\n\nUse `{sample}` or ``a ` {sample}``.\n\n"
        f"- x\n\n  ```\n  {sample}\n  ```"
    )
    assert body(kept) == kept
    assert body(f"a ` {sample} b\n\n` {sample}") == "a `   b\n\n`  "
    assert body(f"`a\\` {sample} `b`") == "`a\\`   `b`"
    assert body(f"\\``{sample}` and") == f"\\``{sample}` and"
    assert body(f"\\`{sample} and ![`x`](y)") == "\\`  and "


@pytest.mark.parametrize(
    "text",
    [
        "```python\n- a\n+ b\n```",
        "- a list\n+ of things\n- here",
        "---\nrule\n+++ b",
        "```\nunclosed\n- a",
        "@@ not a hunk @@",
    ],
)
def test_what_is_no_diff_is_kept(text: str) -> None:
    assert body(text) == text


def test_an_unclosed_diff_fence_keeps_the_text_after_it() -> None:
    assert body("```diff\n-a\n+b\n\nThe rest.") == "[diff removed]\n\nThe rest."


PATCH = "```diff\n-a\nfix without a mark\n\n+b\n```"
SUGGESTION = "```suggestion\nfix without a mark\n\n+b\n```"


def _indented(text: str, indent: str) -> str:
    return "\n".join(indent + line for line in text.split("\n"))


@pytest.mark.parametrize("block", [PATCH, SUGGESTION, PATCH.replace("```", "~~~~")])
@pytest.mark.parametrize(
    ("before", "indent", "after"),
    [
        ("<details>\n<summary>Patch</summary>\n", "", "\n</details>"),
        ("<details>\n", "  ", "\n</details>"),
        ("<!--\n", "", "\n-->"),
        ("Text\n\n", "    ", ""),
        ("", "> " * 20, ""),
        ("- a\n" + "".join("  " * k + "- a\n" for k in range(1, 20)), "  " * 20, ""),
    ],
)
def test_a_diff_fence_that_the_parser_does_not_see(
    block: str, before: str, indent: str, after: str
) -> None:
    end = f"{after}\n\nAfter\n\n```python\ncode\n```"
    for text in (before + _indented(block, indent) + end, before + _indented(block, indent)):
        said = body(text)
        assert said.startswith(before + "[diff removed]")
        assert "fix" not in said and "+b" not in said
    assert body(before + _indented(block, indent) + end) == f"{before}[diff removed]{end}"


def test_a_hidden_fence_that_holds_a_hunk_is_removed() -> None:
    block = f"```\n{DIFF}\nfix without a mark\n```"
    assert body(f"<details>\n{block}\n</details>") == "<details>\n[diff removed]\n</details>"
    kept = "<details>\n```py\n-a\n\n+b\n```\nText\n```\nlog\n```\n</details>"
    assert body(kept) == kept


def test_a_diff_after_a_hidden_fence_is_removed() -> None:
    before = "<details>\n```py\nx\n\ny\n```\n</details>\n\nText\n\n"
    assert body(f"{before}{PATCH}\n\nAfter") == f"{before}[diff removed]\n\nAfter"
    assert body(before.replace("```", "````") + PATCH) == (
        before.replace("```", "````") + "[diff removed]"
    )
    unclosed = f"Text\n\n    ```\n    {DIFF.replace(chr(10), chr(10) + '    ')}"
    assert body(unclosed) == "Text\n\n    ```\n[diff removed]"
    sample = f"````md\n{PATCH}\n````"
    assert body(sample) == sample


def test_a_text_that_takes_too_long_to_read_is_refused() -> None:
    text = "x\n> ```\n" * 2_000
    assert reason(issue(text)) == "statement_too_complex"
    assert reason(issue(comments=(said(text),))) == "statement_too_complex"
    build_statement(issue(comments=(said(text, OPENED),)), OPENED, REPO, 77)


def test_a_diff_after_a_hidden_block_with_longer_marks_is_removed() -> None:
    text = (
        "<b>\n````\n```diff\n-a\nq\n```\n\ny\n````\n\nText\n\n"
        "```diff\ndef f():\n-old\nNEWFIX\n\n+NEWFIX()\n```\n\n````\nlog\n````\nEnd"
    )
    assert body(text) == (
        "<b>\n````\n[diff removed]\n\ny\n````\n\nText\n\n[diff removed]\n\n````\nlog\n````\nEnd"
    )


def test_which_mark_ends_a_hidden_fence() -> None:
    later = "\n\nText\n\n> ```\n> code\n> ```"
    assert body(f"> <b>\n> ```diff\n> +a{later}") == f"> <b>\n[diff removed]{later}"
    longer = "<b>\n````diff\n-a\n```\nfix\n+b\n````\n</b>"
    assert body(longer) == "<b>\n[diff removed]\n</b>"
    inside = "<b>\n```\n```diff\n-a\nfix\n+b\n```\n</b>"
    assert body(inside) == "<b>\n```\n[diff removed]\n</b>"
    before, after = "<b>\n````\nx\n\ny\n````\n\n", "\n\n````\nlog\n````"
    assert body(f"{before}{PATCH}{after}") == f"{before}[diff removed]{after}"


def test_the_end_of_a_later_block_does_not_end_an_unclosed_diff() -> None:
    later = "\n</details>\n\nText\n\n```python\ncode\n```"
    assert body(f"<details>\n```diff\n-a\n+b{later}") == f"<details>\n[diff removed]{later}"
    twice = "<details>\n```diff\n+a\n\nText\n\n```diff\n+b\nfix\n```\nAfter"
    assert body(twice) == "<details>\n[diff removed]\n\nText\n\n[diff removed]\nAfter"
    # Not to be told apart: too much goes rather than too little.
    unclear = "<details>\n```diff\n+a\n\nText\n\n```\ncode\n```\nAfter"
    assert body(unclear) == "<details>\n[diff removed]\ncode\n```\nAfter"
    marked = "<details>\n```diff\n+a\n\nText\n+b\n\n```python\ncode\n```\nAfter"
    assert body(marked) == "<details>\n[diff removed]\nAfter"


def test_where_a_pasted_diff_ends() -> None:
    assert body(f"{DIFF}\n\n- a list\n- of things") == "[diff removed]\n\n- a list\n- of things"
    assert body(f"- x\n\n  {DIFF.replace(chr(10), chr(10) + '  ')}\n- next") == (
        "- x\n\n[diff removed]\n- next"
    )
    assert body("  @@ -1,2 +1,2 @@\n a\n-b\n+c\nAfter") == "[diff removed]\nAfter"


def test_a_pre_that_holds_no_diff_is_kept() -> None:
    kept = '<pre lang="python">a</pre> <pre>-a</pre> use `<pre lang="diff">` and </pre>'
    assert body(kept) == kept
    assert body('See <pre lang="diff">-a</pre>, or <pre>@@ -1 +1 @@\n-a</pre>.') == (
        "See [diff removed], or [diff removed]."
    )


def test_a_diff_fence_ends_with_the_quote_it_stands_in() -> None:
    assert body("> ```diff\n> +a\n\nText\n\n```\ncode\n```") == (
        "[diff removed]\n\nText\n\n```\ncode\n```"
    )


def test_statement_excludes_comments_after_pr_opened() -> None:
    comments = (said("early"), said("at", OPENED), said("late", OPENED + timedelta(1)))
    statement = build_statement(issue(comments=comments), OPENED, REPO, 77)
    assert "early" in statement
    assert "at" not in statement.split("early")[1] and "late" not in statement


def test_a_title_changed_later_is_read_as_it_was() -> None:
    changes = [
        TitleChange(at=OPENED + timedelta(2), previous="second"),
        TitleChange(at=OPENED + timedelta(1), previous="as opened"),
        TitleChange(at=BEFORE, previous="first"),
    ]
    renamed = issue(title="now", title_changes=changes)
    assert build_statement(renamed, OPENED, REPO, 77).startswith("as opened\n\n")
    early = issue(title="now", title_changes=changes[2:])
    assert build_statement(early, OPENED, REPO, 77).startswith("now\n\n")


def reason(ref: IssueRef) -> str:
    with pytest.raises(StatementError) as caught:
        build_statement(ref, OPENED, REPO, 77)
    return caught.value.reason


def test_text_edited_after_the_pr_opened_is_flagged() -> None:
    late = OPENED + timedelta(1)
    assert reason(issue(body_edited_at=late)) == "statement_edited"
    assert reason(issue(body_edited_at=OPENED)) == "statement_edited"
    assert reason(issue(comments=(said("x", last_edited_at=late),))) == "statement_edited"
    build_statement(issue(body_edited_at=BEFORE), OPENED, REPO, 77)
    unused = said("x", OPENED, last_edited_at=late)
    build_statement(issue(comments=(unused,)), OPENED, REPO, 77)


def test_hidden_comments_are_left_out() -> None:
    late = OPENED + timedelta(1)
    comments = (said("one"), said("secret", hidden=True, last_edited_at=late), said("two"))
    statement = build_statement(issue(comments=comments), OPENED, REPO, 77)
    assert "one" in statement and "two" in statement and "secret" not in statement
    # It still shows how far the list was read.
    read = issue(comments=(said("x"), said("y", OPENED, hidden=True)), comments_truncated=True)
    assert "x" in build_statement(read, OPENED, REPO, 77)


def test_a_comment_that_may_be_hidden_is_not_used() -> None:
    assert reason(issue(comments=(said("x", hidden=None),))) == "comment_visibility_unknown"
    build_statement(issue(comments=(said("x", OPENED, hidden=None),)), OPENED, REPO, 77)
    assert Comment(author="a", created_at=BEFORE, body="b").hidden is None


def test_an_earlier_title_is_told() -> None:
    changes = [TitleChange(at=OPENED + timedelta(1), previous="before")]
    assert title_was_changed(issue(title="now", title_changes=changes), OPENED)
    assert not title_was_changed(issue(title="before", title_changes=changes), OPENED)
    assert not title_was_changed(issue(), OPENED)


def test_a_cut_off_list_is_never_used_silently() -> None:
    assert reason(issue(comments=(said("x"),), comments_truncated=True)) == "statement_cut_off"
    assert reason(issue(title_changes_truncated=True)) == "statement_cut_off"
    # Comments come oldest first: one from after the opening shows every earlier one was read.
    whole = issue(comments=(said("x"), said("y", OPENED)), comments_truncated=True)
    assert "x" in build_statement(whole, OPENED, REPO, 77)


def test_text_that_would_break_a_file_or_an_argument_is_cleaned() -> None:
    assert body("a\r\nb\rc\x00\x1b[31m\ud800\td") == "a\nb\nc[31m\td"


def _patch(count: int, extra: tuple[str, ...] = ()) -> str:
    lines = [f"value_{i} = {i}" for i in range(count)]
    return section("a.py", "\n+".join([*lines, *extra]))


def test_solution_in_statement_threshold() -> None:
    lines = [f"value_{i} = {i}" for i in range(10)]
    patch = _patch(10, ("x = 1", "", "}", "------------", "    )      ]"))
    assert solution_in_statement("\n".join(lines[:6]), patch)
    assert not solution_in_statement("\n".join(lines[:5]), patch)
    assert not solution_in_statement("", patch)
    # Seven characters are too few, eight are enough.
    assert not solution_in_statement("abc = 12", section("a.py", "abc = 1"))
    assert solution_in_statement("abc = 12", section("a.py", "    abc = 12  "))
    # Found inside a line, as in a quote or a code span.
    assert solution_in_statement("> use `value_0 = 0` here", _patch(1))


def test_solution_in_statement_reads_added_lines_only() -> None:
    assert not solution_in_statement(
        "removed_line = 1", section("a.py").replace("-old", "-removed_line = 1")
    )
    assert not solution_in_statement("+++ b/a.py", section("a.py", "short"))


@given(st.sets(st.text("ab", min_size=8, max_size=12), max_size=8), st.text("ab", max_size=60))
def test_the_search_finds_what_a_plain_search_finds(needles: set[str], text: str) -> None:
    assert _found(needles, text) == {needle for needle in needles if needle in text}


def test_a_line_inside_another_line_is_found() -> None:
    patch = section("a.py", "\n+".join(["return abcdefgh(1)", "abcdefgh(1)", "not in there"]))
    assert solution_in_statement("so return abcdefgh(1) then", patch)


LINK = "[x](https://github.com/pallets/click/pull/"
STATEMENTS: dict[str, Callable[[int], str]] = {
    "escaped brackets": lambda n: "[\\" * (n // 2),
    "link without an end": lambda n: LINK + "a" * n,
    "link with stops": lambda n: LINK + "." * n,
    "links without an end": lambda n: LINK * (n // len(LINK)),
    "stops after a link": lambda n: LINK[4:] + ".a" * (n // 2) + ".",
    "relative links": lambda n: "[x](../" * (n // 7),
    "steps up": lambda n: "[x](" + "../" * (n // 3),
    "pre tags": lambda n: "<pre lang=diff>" * (n // 15),
    "pre attributes": lambda n: "<pre " + "lang=" * (n // 5),
    "pre code": lambda n: "<pre><code class=" * (n // 17),
    "indented hunks": lambda n: "    @@ -1 +1 @@\n" * (n // 16),
    "hunks that promise more": lambda n: "@@ -1,99999999 +1,99999999 @@\n" * (n // 31),
    "deep indents": lambda n: "".join(" " * k + "+a\n" for k in range(int((2 * n) ** 0.5))),
    "quotes before a long hunk": lambda n: (
        "> " * (n // 4) + "@@ -1,99999999 +1,99999999 @@" + "\n" * (n // 2)
    ),
    "indent before a diff fence": lambda n: " " * (n // 2) + "```diff" + "\n" * (n // 2),
    "blank lines after a hunk": lambda n: ("@@ -1 +1 @@\n-a\n+b" + "\n" * 50) * (n // 70),
    "images in code": lambda n: "`![`" * (n // 4),
    "image openers in code": lambda n: "`<img `" * (n // 7),
    "ticks of every length": lambda n: " ".join("`" * k for k in range(int((2 * n) ** 0.5))),
    "backslashes": lambda n: "\\" * n + "`",
    "quoted link texts": lambda n: "[x](https://github.com/pallets/click/pull/1(" * (n // 45),
    "bare repository paths": lambda n: "/pallets/click" * (n // 14),
    "pull request words": lambda n: "pull request " * (n // 13),
    "steps to a reference": lambda n: "[a]: " + "../" * (n // 3),
    "pre ends": lambda n: "<pre>" + "</pre " * (n // 6),
    "marked fences with deeper ends": lambda n: "<b>\n" + "- ```diff\n    ```\n" * (n // 18),
    "quotes that end after a line": lambda n: "x\n> ```\n" * (n // 8),
    "hidden unclosed diff fences": lambda n: "<b>\n" + "```diff\n" * (n // 8),
    "hidden fences closed too short": lambda n: "<b>\n" + "````diff\nx\n```\n" * (n // 15),
    "hidden fences, longer each time": lambda n: "<b>\n" + "".join(
        "`" * k + "\n" for k in range(3, int((2 * n) ** 0.5))
    ) + "```````diff\nx\n" * 9,
    "hidden fences with one end": lambda n: "<b>\n" + "```py\nx\n" * (n // 8) + "```",
    "hidden diff fences with one end": lambda n: "<b>\n" + "```diff\n+a\n\nx\n" * (n // 14) + "```",
    "quoted unclosed diff fences": lambda n: "> <b>\n" + "> ```diff\n" * (n // 10) + "\n```",
    "quotes that end": lambda n: "> <b>\n>> ```diff\n> x\n" * (n // 21) + "\n```",
    "code spans": lambda n: "`a` ``b `" * (n // 9),
    "nested images": lambda n: "![[a]" * (n // 5),
    "open images": lambda n: "![a](" * (n // 5),
    "image tags": lambda n: "<img " * (n // 5),
    "image tag quotes": lambda n: "<img a='\"" * (n // 9),
    "image tag attributes": lambda n: "<img " + "a" * n,
    "links": lambda n: "https://github.com/" * (n // 19),
    "long link": lambda n: "https://github.com/" + "a" * n,
    "slashes": lambda n: "github.com/a/" * (n // 13),
    "link text": lambda n: "[a [b] " * (n // 7),
    "link titles": lambda n: "[a](https://github.com/pallets/click/pull/1 (" * (n // 45),
    "hex": lambda n: "a" * n,
    "hex words": lambda n: "abcdef01 " * (n // 9),
    "hunks": lambda n: "@@ -1 +1 @@\n" * (n // 12),
    "diff fences": lambda n: "```diff\n" * (n // 8),
    "falling fences": lambda n: "".join(
        "`" * k + "diff\n" for k in range(int((2 * n) ** 0.5), 2, -1)
    ),
    "quoted lines": lambda n: "> " * (n // 2),
    "minus lines": lambda n: "--- a\n" * (n // 6),
    "owners": lambda n: "a/" * (n // 2) + "#77",
}  # fmt: skip


@pytest.mark.parametrize("name", [*STATEMENTS, *INPUTS])
def test_hostile_statements_are_fast_and_linear(name: str) -> None:
    took = []
    for size in SIZES:
        text = {**STATEMENTS, **INPUTS}[name](size)
        start = time.thread_time()
        ref = issue(text, title=text, comments=(said(text),))
        try:
            statement = build_statement(ref, OPENED, REPO, 77, fix_shas=("a" * 40,))
        except StatementError as error:
            assert error.reason == "statement_too_complex"
            statement = text
        solution_in_statement(statement, section("a.py", text.replace("\n", "\n+")))
        took.append(time.thread_time() - start)
    assert took[1] < 10.0
    assert took[1] < 3 * took[0] + 0.5


def test_searching_for_many_added_lines_is_linear() -> None:
    took = []
    for size in SIZES:
        lines = ["a" * 8 + "b" * (i % 50) + str(i) for i in range(size // 40)]
        start = time.thread_time()
        solution_in_statement("a" * size, section("a.py", "\n+".join(lines)))
        took.append(time.thread_time() - start)
    assert took[1] < 5.0
    assert took[1] < 3 * took[0] + 0.5
