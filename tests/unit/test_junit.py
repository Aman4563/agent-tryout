from pathlib import Path

import pytest
from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import ParseError

from tryout.env.junit import UnnamedCaseError, parse_junit

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "junit" / "pytest-click.xml"


def _suite(*cases: str) -> bytes:
    return f"<testsuites><testsuite>{''.join(cases)}</testsuite></testsuites>".encode()


def _case(name: str, inner: str = "") -> str:
    return f'<testcase classname="tests.test_a" name="{name}">{inner}</testcase>'


def test_parse_junit_outcomes() -> None:
    xml = _suite(
        _case("ok", "<system-out>x</system-out>"),
        _case("bad", '<failure message="m">t</failure>'),
        _case("broken", '<error message="m">t</error>'),
        _case("left", '<skipped message="m">t</skipped>'),
    )
    assert parse_junit(xml) == {
        "tests.test_a::ok": "passed",
        "tests.test_a::bad": "failed",
        "tests.test_a::broken": "error",
        "tests.test_a::left": "skipped",
    }


FAILURE, ERROR, SKIPPED = "<failure/>", "<error/>", "<skipped/>"


@pytest.mark.parametrize(
    ("first", "second", "worst"),
    [
        ("", SKIPPED, "skipped"),
        (SKIPPED, FAILURE, "failed"),
        ("", FAILURE, "failed"),
        (FAILURE, ERROR, "error"),
    ],
)
def test_the_worst_outcome_of_a_repeated_id_wins(first: str, second: str, worst: str) -> None:
    for cases in ((first, second), (second, first)):
        assert parse_junit(_suite(*(_case("a", c) for c in cases))) == {"tests.test_a::a": worst}
    assert parse_junit(_suite(_case("a", first + second))) == {"tests.test_a::a": worst}


def test_no_cases() -> None:
    assert parse_junit(_suite()) == {}


def test_parse_junit_rejects_entity_expansion() -> None:
    entities = "".join(f'<!ENTITY l{i} "{f"&l{i - 1};" * 10 if i else "lol"}">' for i in range(10))
    xml = f"<!DOCTYPE t [{entities}]><testsuites>&l9;</testsuites>".encode()
    with pytest.raises(DefusedXmlException):
        parse_junit(xml)
    with pytest.raises(DefusedXmlException):
        parse_junit(b"<!DOCTYPE t><testsuites/>")


@pytest.mark.parametrize("encoding", ["shift_jis", "no-such-encoding", "utf-7"])
def test_an_encoding_the_parser_does_not_know_is_a_parse_error(encoding: str) -> None:
    with pytest.raises(ParseError):
        parse_junit(f'<?xml version="1.0" encoding="{encoding}"?><testsuites/>'.encode())


@pytest.mark.parametrize("attributes", ['classname="a"', 'classname="a" name=""', 'name="  "', ""])
def test_a_case_without_a_name_is_refused(attributes: str) -> None:
    with pytest.raises(UnnamedCaseError):
        parse_junit(_suite(_case("ok"), f"<testcase {attributes}/>"))


def test_parse_junit_pytest_fixture() -> None:
    """click's own suite at ae46cfd6, recorded in its offline container."""
    outcomes = parse_junit(FIXTURE.read_bytes())
    assert len(outcomes) == 1387
    assert list(outcomes.values()).count("skipped") == 22
    assert outcomes["tests.test_arguments::test_nargs_star"] == "passed"
    flag = "tests.test_options::test_flag_value_and_default[opt_params74-args74-True]"
    assert outcomes[flag] == "passed"
    assert outcomes["tests.test_termui::test_getchar_windows[True-h]"] == "skipped"
