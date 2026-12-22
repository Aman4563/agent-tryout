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
    values = {"number": 5, "created_at": BEFORE, "title": title, "body": body, "comments": comments}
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
        "pallets/click#77",
        "Pallets/Click#77",
    ],
)  # fmt: skip
def test_ways_to_link_the_fix(link: str) -> None:
    assert body(f"a {link} b") == f"a {GONE} b"
    assert body(f"({link})") == f"({GONE})"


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
    ],
)
def test_other_text_is_kept(text: str) -> None:
    assert body(text) == text


def test_hashes_of_the_fix_are_removed() -> None:
    sha = "0123456789abcdef0123456789abcdef01234567"
    kept = "bisected to fedcba9876, 0123456 7, 012345, x0123456, build 20241221"
    text = f"{sha} 01234567 0123456789ABCDEF `012345678`"
    assert body(text, (sha,)) == " ".join(["[commit removed]"] * 3) + " `[commit removed]`"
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
    ],
)
def test_pasted_diffs_are_removed(block: str) -> None:
    assert body(f"Before\n\n{block}\n\nAfter") == "Before\n\n[diff removed]\n\nAfter"
    quoted = "\n".join("> " + line for line in block.split("\n"))
    assert body(f"Before\n\n{quoted}\n\nAfter") == "Before\n\n[diff removed]\n\nAfter"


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


STATEMENTS: dict[str, Callable[[int], str]] = {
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
        statement = build_statement(ref, OPENED, REPO, 77, fix_shas=("a" * 40,))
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
