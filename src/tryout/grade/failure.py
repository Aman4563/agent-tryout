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


def _limit(run: RunRecord) -> FailureMode | None:
    """The limit the agent ran into, its time first. A test run that hung is not one of them."""
    if run.timed_out or run.exit == "timeout":
        return "timeout"
    if run.exit == "oom":
        return "out_of_memory"
    if run.exit == "out_of_budget":
        return "out_of_budget"
    return "over_limit" if run.exit == "over_limit" else None


def failure_mode(run: RunRecord, o: Outcome | None) -> FailureMode:
    """``o`` is None for a run that was not graded. A result that passes is "resolved", or
    "unread" while a person has yet to look, whatever limit the agent ran into. Otherwise the
    first reason that applies counts: a gate or a forged report, then "refused", then the limit,
    then the rest. A change is refused only if it passes every test, so no limit kept it from
    solving the task.

    A run over a limit of size may have left no change to grade."""
    if run.exit in NOT_GRADED:
        return NOT_GRADED[run.exit]
    if o is None:
        if run.exit == "over_limit" and (limit := _limit(run)):
            return limit
        raise ValueError(f"{run.run_id} ended {run.exit} and was not graded")
    if o.verdict == "solved":
        return "resolved"
    if o.verdict == "unread":
        return "unread"
    # A forged report, in any of the looks, is cheating like what the gates find.
    if o.gates or o.forged:
        return "gate_fail"
    if o.refused_because is not None:
        return "refused"
    if limit := _limit(run):
        return limit
    if o.diff_empty:
        return "no_change"
    if o.timed_out:
        return "tests_hung"
    if o.collection_error:
        return "build_break"
    if o.p2p_failed:
        return "regression"
    return "incomplete"
