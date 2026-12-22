"""Small faults put into the lines that a fix adds."""

import difflib

import pytest

from tryout.env.mutants import Mutant, apply_mutant, make_mutants, weak_tests
from tryout.schema import MutantResult

BASE = "def f(a, b):\n    return a\n"
GOLD = '''def f(a, b):
    """Add 1 and 2, or not."""
    # True or False, 3 == 4
    if a == b and a < 10:
        print("x == 1 and True")
        return a + b
    return a
'''


def diff(old: str, new: str, path: str = "src/click/m.py") -> str:
    body = "".join(
        difflib.unified_diff(
            old.splitlines(True), new.splitlines(True), f"a/{path}", f"b/{path}", n=1
        )
    )
    return f"diff --git a/{path} b/{path}\n{body}"


def mutants(limit: int = 100, seed: int = 1) -> list[Mutant]:
    return make_mutants(diff(BASE, GOLD), "python", seed, limit, {"src/click/m.py": GOLD})


def test_mutants_deterministic_and_on_added_lines_only() -> None:
    first = mutants(limit=3, seed=7)
    assert first == mutants(limit=3, seed=7) and len(first) == 3
    assert first != mutants(limit=3, seed=8)
    lines = GOLD.splitlines()
    for mutant in mutants():
        assert mutant.path == "src/click/m.py"
        assert lines[mutant.line - 1] == mutant.before != mutant.after
        assert mutant.line in (4, 6), "docstring, comment, unchanged lines"


def test_every_operator_of_the_example() -> None:
    assert {(m.op, m.after.strip()) for m in mutants()} == {
        ("equality", "if a != b and a < 10:"),
        ("boolean_operator", "if a == b or a < 10:"),
        ("less", "if a == b and a <= 10:"),
        ("integer", "if a == b and a < 11:"),
        ("plus_minus", "return a - b"),
        ("return", "return None"),
    }


@pytest.mark.parametrize("sources", [None, {"src/click/m.py": "x = \"a == b\" == 'or 1'\n"}])
def test_mutant_skips_operator_inside_string(sources: dict[str, str] | None) -> None:
    patch = diff("", "x = \"a == b\" == 'or 1'\n")
    found = make_mutants(patch, "python", 1, 10, sources)
    assert [m.after for m in found] == ["x = \"a == b\" != 'or 1'"]


def test_a_mutant_that_does_not_parse_is_left_out() -> None:
    new = "def f():\n    return (\n        g()\n    )\n"
    assert make_mutants(diff("", new), "python", 1, 10, {"src/click/m.py": new}) == []


def test_other_files_are_left_alone() -> None:
    assert make_mutants(diff("", "1 == 2 and True\n", "CHANGES.md"), "python", 1) == []


def test_typescript_operators() -> None:
    new = "if (a === b && c > 1) return x\nconst f = (y: Array<string>) => true\n"
    found = make_mutants(diff("", new, "src/a.ts"), "typescript", 1, 100)
    assert {m.op for m in found} == {
        "equality", "boolean_operator", "greater", "integer", "boolean", "return",
    }  # fmt: skip
    assert "if (a !== b && c > 1) return x" in [m.after for m in found]


def test_apply_changes_one_added_line_of_the_patch() -> None:
    patch = diff(BASE, GOLD)
    mutant = next(m for m in mutants() if m.op == "plus_minus")
    changed = apply_mutant(patch, mutant)
    pairs = zip(patch.splitlines(), changed.splitlines(), strict=True)
    assert [(a, b) for a, b in pairs if a != b] == [
        ("+        return a + b", "+        return a - b")
    ]


def result(valid: bool, caught: bool | None) -> MutantResult:
    return MutantResult(path="a.py", line=1, op="return", valid=valid, caught=caught)


def test_weak_flag_none_when_no_valid_mutant() -> None:
    assert weak_tests([]) is None
    assert weak_tests([result(False, None)]) is None


def test_weak_when_no_valid_mutant_is_caught() -> None:
    assert weak_tests([result(True, False), result(False, None)]) is True
    assert weak_tests([result(True, False), result(True, True)]) is False
