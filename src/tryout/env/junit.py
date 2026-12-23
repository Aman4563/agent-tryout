"""Reading JUnit XML. The file comes from a container that ran untrusted code."""

from __future__ import annotations

from collections import Counter
from typing import Literal

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import ParseError

Outcome = Literal["passed", "failed", "error", "skipped"]
_BY_TAG: dict[str, Outcome] = {"skipped": "skipped", "failure": "failed", "error": "error"}
_WORSE: tuple[Outcome, ...] = ("passed", "skipped", "failed", "error")


class UnnamedCaseError(ParseError):
    """A test case has no name, so nobody can say which test it is."""


def parse_junit(xml: bytes) -> dict[str, Outcome]:
    """The outcome of each test, see ``read_report``."""
    return read_report(xml)[0]


def read_report(xml: bytes) -> tuple[dict[str, Outcome], Counter[str]]:
    """The outcome of each test, by ``classname::name``; of a repeated id, the worst one. And how
    often the file says "failure", "error" and "skipped", or none of these of a "clean" case.

    Raises ``ParseError`` for text that cannot be read as XML, whatever encoding it claims,
    ``UnnamedCaseError`` for a case without a name, and ``DefusedXmlException`` for a document
    type declaration, which entity expansion needs.
    """
    try:
        root = ElementTree.fromstring(xml, forbid_dtd=True)
    except DefusedXmlException:
        raise
    except (ValueError, LookupError) as error:  # an encoding expat or Python does not have
        raise ParseError(str(error)) from None
    outcomes: dict[str, Outcome] = {}
    marks: Counter[str] = Counter()
    for case in root.iter("testcase"):
        name = case.get("name", "")
        if not name.strip():
            raise UnnamedCaseError("a test case has no name")
        test_id = f"{case.get('classname', '')}::{name}"
        tags = [child.tag for child in case if child.tag in _BY_TAG]
        marks.update(tags or ["clean"])
        found = [_BY_TAG[tag] for tag in tags]
        outcomes[test_id] = max(
            [outcomes.get(test_id, "passed"), *found], key=lambda outcome: _WORSE.index(outcome)
        )
    return outcomes, marks
