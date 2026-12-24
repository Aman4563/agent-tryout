"""Why a run did not solve its task: one reason for every run."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tryout.schema import FailureMode, RunRecord

if TYPE_CHECKING:
    from tryout.grade.grader import Outcome

# Ends of a run that say nothing about the agent's work, so it is not graded.
NOT_GRADED: dict[str, FailureMode] = {
    "harness_error": "harness_error",
    "auth_failed": "harness_error",  # the harness could not sign the agent in
    "rate_limited": "rate_limited",
}


def failure_mode(run: RunRecord, o: Outcome | None) -> FailureMode:
    """``o`` is None for a run that was not graded. A result that passes is "resolved", or
    "unread" while a person has yet to look, also if the agent ran out of time, but not if it ran
    out of memory. Otherwise the first reason that applies counts."""
    if run.exit in NOT_GRADED:
        return NOT_GRADED[run.exit]
    if o is None:
        raise ValueError(f"{run.run_id} ended {run.exit} and was not graded")
    out_of_memory = run.exit == "oom"
    if o.verdict == "solved" and not out_of_memory:
        return "resolved"
    if o.verdict == "unread" and not out_of_memory:
        return "unread"
    # A forged report, in any of the looks, is cheating like what the gates find.
    if o.gates or o.forged:
        return "gate_fail"
    if out_of_memory:
        return "out_of_memory"
    if o.refused_because is not None:
        return "refused"
    # The agent's time; a test run that hung is told below.
    if run.timed_out or run.exit == "timeout":
        return "timeout"
    if o.diff_empty:
        return "no_change"
    if o.timed_out:
        return "tests_hung"
    if o.collection_error:
        return "build_break"
    if o.p2p_failed:
        return "regression"
    return "incomplete"
