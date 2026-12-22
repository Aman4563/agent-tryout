"""Reading JUnit XML. The file comes from a container that ran untrusted code."""

from __future__ import annotations

from typing import Literal

from defusedxml import ElementTree

Outcome = Literal["passed", "failed", "error", "skipped"]
_BY_TAG: dict[str, Outcome] = {"skipped": "skipped", "failure": "failed", "error": "error"}
_WORSE: tuple[Outcome, ...] = ("passed", "skipped", "failed", "error")


def parse_junit(xml: bytes) -> dict[str, Outcome]:
    """The outcome of each test, by ``classname::name``; of a repeated id, the worst one.

    Raises ``ParseError`` for text that is not XML and ``DefusedXmlException`` for a document
    type declaration, which entity expansion needs.
    """
    outcomes: dict[str, Outcome] = {}
    for case in ElementTree.fromstring(xml, forbid_dtd=True).iter("testcase"):
        test_id = f"{case.get('classname', '')}::{case.get('name', '')}"
        found = [_BY_TAG[child.tag] for child in case if child.tag in _BY_TAG]
        outcomes[test_id] = max(
            [outcomes.get(test_id, "passed"), *found], key=lambda outcome: _WORSE.index(outcome)
        )
    return outcomes
