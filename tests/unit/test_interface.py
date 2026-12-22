"""Names that hidden tests need, read from what the tests print before the fix."""

from tryout.env.interface import interface_names

IMPORT = (
    "E   ImportError: cannot import name 'PowerShellComplete' from 'click.shell_completion' "
    "(/opt/venv/workspace/click/shell_completion.py)\n"
)
ATTRIBUTE = (
    "E   AttributeError: module 'click.utils' has no attribute '_LazyFile'\n"
    "FAILED tests/test_a.py::test_b - AttributeError: 'Option' object has no attribute 'spec'\n"
)
TSC = (
    "src/x.test.ts(3,10): error TS2305: Module '\"./x\"' has no exported member 'parseBody'.\n"
    "src/y.test.ts(3,10): error TS2724: '\"./y\"' has no exported member named 'getPath'. "
    "Did you mean 'getPaths'?\n"
    "src/z.test.ts(9,7): error TS2339: Property 'routePath' does not exist on type 'Context'.\n"
)


def test_interface_names_python() -> None:
    assert interface_names("python", ATTRIBUTE + IMPORT + ATTRIBUTE, None) == [
        "_LazyFile",
        "spec",
        "PowerShellComplete",
    ]


def test_interface_names_ts() -> None:
    assert interface_names("typescript", "", TSC) == ["parseBody", "getPath", "routePath"]


def test_each_language_reads_its_own_errors() -> None:
    assert interface_names("python", TSC, TSC) == []
    assert interface_names("typescript", IMPORT, None) == []


def test_at_most_twenty_names() -> None:
    text = "".join(f"has no attribute 'n{i}'\n" for i in range(30))
    assert interface_names("python", text, None) == [f"n{i}" for i in range(20)]
