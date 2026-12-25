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


# What can have ended a run before the agent was done, besides its time.
_CUT_SHORT: dict[str, FailureMode] = {
    "oom": "out_of_memory",
    "out_of_budget": "out_of_budget",
    "over_limit": "over_limit",
    "provider_failed": "provider_failed",
    "request_rejected": "request_rejected",
}


def not_graded(run: RunRecord) -> FailureMode | None:
    """Why the run says nothing about the agent's work, or None if it does and is graded."""
    return "given_back" if run.given_back is not None else NOT_GRADED.get(run.exit)


def _limit(run: RunRecord) -> FailureMode | None:
    """What cut the run short, its time first, unless that went by while the model's service was
    down. A test run that hung is not one of them."""
    if run.exit != "provider_failed" and (run.timed_out or run.exit == "timeout"):
        return "timeout"
    return _CUT_SHORT.get(run.exit)


def failure_mode(run: RunRecord, o: Outcome | None) -> FailureMode:
    """``o`` is None for a run that was not graded. A result that passes is "resolved", or
    "unread" while a person has yet to look, whatever limit the agent ran into. Otherwise the
    first reason that applies counts: a gate or a forged report, then "refused", then the limit,
    then the rest. A change is refused only if it passes every test, so no limit kept it from
    solving the task.

    A run over a limit of size may have left no change to grade."""
    if mode := not_graded(run):
        return mode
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
