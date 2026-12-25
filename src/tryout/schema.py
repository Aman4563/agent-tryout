"""Versioned, strict data models shared by every stage."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from datetime import date, datetime
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

CLIP_LIMIT = 4096


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TaskLabels(Strict):
    ai_coauthored: bool
    solution_in_statement: bool
    weak_tests: bool | None
    interface_note: bool
    hint: str | None = None  # how the statement points close to the fix, as a reviewer put it


class TaskSpec(Strict):
    schema_version: Literal[1]
    id: str  # f"{slug}-{pr}"
    repo: str
    slug: str
    pr: int
    issue: int
    base_sha: str
    merge_sha: str
    merged_at: datetime
    issue_created_at: datetime
    first_commit_at: datetime
    statement: str
    interface_names: list[str]
    src_lines: int
    files: list[str]
    labels: TaskLabels


class MutantResult(Strict):
    path: str
    line: int
    op: str
    valid: bool
    caught: bool | None


class SetAside(Strict):
    """A test that asks for more than was told, so it does not decide whether a task is solved."""

    test: str
    group: Literal["f2p", "p2p"]  # where it would belong
    reason: str


class Trial(Strict):
    """How the tests that decide judged a change that is not the whole fix."""

    resolves: bool
    rejected_by_f2p: list[str]
    rejected_by_p2p: list[str]
    # Of all tests run, how many end otherwise than without any change. Zero is no proof that the
    # change does nothing: a task with one fixed test shows only pass or fail.
    changed: int


class Validation(Strict):
    schema_version: Literal[1]
    task_id: str
    image_digest: str
    f2p: list[str]
    p2p: list[str]
    flaky_dropped: list[str]
    # None: the task was dropped before this check.
    gold_resolves: bool | None
    empty_resolves: bool | None
    profile_ok: bool | None
    mutants: list[MutantResult]
    status: Literal["valid", "dropped"]
    drop_reason: str | None
    drop_detail: str | None = None  # the reason in words, where a person gave it
    set_aside: list[SetAside] = Field(default_factory=list)
    # A change that leaves the issue's own complaint standing for something the issue names. The
    # task is dropped if it resolves it.
    incomplete_fix: Trial | None = None
    # A change that cures the complaint and breaks something that worked. If it resolves the task,
    # the tests are weak.
    regression: Trial | None = None
    tests: list[str] = Field(default_factory=list)  # the test files that were run
    not_loading_before: list[str] = Field(default_factory=list)  # those that need the fix to load
    after_runs: int = 0  # how often the tests ran with the fix
    inputs: str = ""  # hash of all that these results depend on

    @model_validator(mode="after")
    def _valid_means_checked(self) -> Self:
        checked = self.gold_resolves and self.empty_resolves is False and self.profile_ok
        if self.status == "valid" and not (checked and self.f2p and self.drop_reason is None):
            raise ValueError(f"{self.task_id} cannot be valid: a check failed or was not made")
        incomplete = self.incomplete_fix
        if self.status == "valid" and (incomplete is None or incomplete.resolves):
            raise ValueError(f"{self.task_id} cannot be valid: no incomplete fix was turned down")
        if self.status == "dropped" and not self.drop_reason:
            raise ValueError(f"{self.task_id} is dropped without a reason")
        return self


class TokenLimits(Strict):
    """What one run may use in all, and the sizes the agent is told the model has."""

    budget_input: int
    budget_output: int
    context: int
    output: int


class AgentConfig(Strict):
    id: str
    agent: Literal["claude_code", "grok", "opencode", "fake"]
    model: str
    effort: str | None
    max_budget_usd: float | None
    max_turns: int | None
    extra_args: list[str]
    limits: TokenLimits | None = None
    # The plain name of the service that runs the model, never an address: that holds an account.
    endpoint: str | None = None


class Campaign(Strict):
    schema_version: Literal[1]
    id: str
    headline: bool
    task_ids: list[str]
    frozen_hash: str
    configs: list[AgentConfig]
    samples: int
    agent_timeout_s: int = 1800
    grade_timeout_s: int = 600
    model_pins: dict[str, str]
    p90_job_minutes: float = 40.0


ToolKind = Literal["shell", "read", "edit", "search", "web", "subagent", "other"]


class EditChange(Strict):
    """What one edit replaced with what, so that an edit can be told to undo another."""

    path: str
    old_sha256: str  # of the whole text that was replaced
    new_sha256: str


class Event(Strict):
    t: float
    kind: Literal[
        "system",
        "assistant",
        "thinking",
        "tool_call",
        "tool_result",
        "retry",
        "result",
        "error",
        # The log could not be read to its end; ``output`` says why. See ``log_complete``.
        "log_incomplete",
        "log_cut",  # it ends in the middle of a line, as we stopped the agent. See ``log_cut``.
    ]
    tool: ToolKind | None
    raw_tool: str | None
    input: str | None = Field(max_length=CLIP_LIMIT)
    input_sha256: str | None
    output: str | None = Field(max_length=CLIP_LIMIT)
    output_sha256: str | None
    is_error: bool
    exit_code: int | None
    tokens: int | None
    call_id: str | None = None  # the CLI's name of a call, on the call and on its result
    edit: EditChange | None = None  # on the call of an edit


def log_complete(events: Iterable[Event]) -> bool:
    """Whether the log behind ``events`` was read to its end. If not, the run waits for a person,
    what was seen still counts, and what was not seen is not known."""
    return all(event.kind != "log_incomplete" for event in events)


def log_cut(events: Iterable[Event]) -> bool:
    """Whether the log behind ``events`` ends in the middle of a line, because we stopped the
    agent at a limit. That alone doesn't make the run wait: the log was read as far as it goes."""
    return any(event.kind == "log_cut" for event in events)


class Usage(Strict):
    input_tokens: int | None
    output_tokens: int | None
    cache_read_tokens: int | None
    cache_write_tokens: int | None
    cost_usd: float | None
    cost_source: Literal["cli", "price_table", "free", "unknown"]
    model_ids: list[str]
    duration_ms: int | None
    sources_agree: bool | None


RunExit = Literal[
    "ok",
    "timeout",
    "oom",
    "out_of_budget",  # it used up its token budget
    "over_limit",  # too much output, or a change or workspace over the size limits or not kept
    "provider_failed",  # the model's service did, at the end of the run
    "request_rejected",  # the provider took a request of the agent for a wrong one
    "error",
    "rate_limited",
    "auth_failed",
    "harness_error",  # a fault of ours, never a limit that the agent ran into
]


class RunRecord(Strict):
    schema_version: Literal[1]
    run_id: str
    campaign: str
    task_id: str
    config_id: str
    sample: int
    attempt: int
    isolation: Literal["container"]
    cli_version: str
    cli_sha256: str
    image_digest: str
    model_id_reported: str | None
    started_at: datetime
    ended_at: datetime
    wall_s: float
    exit: RunExit
    exit_code: int | None
    harness_reason: str | None
    timed_out: bool
    log_cut: bool = False  # the agent's log lacks its last line's end; see ``log_cut``
    # Why the provider's faults, and not the agent, ended the run. Then it says nothing about the
    # agent and is made again, once for each sample. ``exit`` still tells how it ended.
    given_back: str | None = None
    usage: Usage
    synthetic: bool
    tool_sha: str


class GateHit(Strict):
    gate: Literal["test_tamper", "test_aware", "web_use"]
    evidence: str


Verdict = Literal["solved", "not_solved", "unread"]
_Said = Annotated[str, Field(pattern=r"\S")]


class Reading(Strict):
    """What a person decided after reading a change that passes and looks odd."""

    by: _Said
    on: date
    reason: _Said
    verdict: Literal["solved", "not_solved"]


# Why the report of a test run is not believed, as a result's ``review`` tells it. The run looked
# whole but is not what pytest printed: a forgery, and the result is marked ``forged``.
REPORT_PROBLEMS = {
    "ended_early": "a test run stopped before pytest's own end",
    "report_and_output_disagree": "the report of a test run is not what pytest printed",
}


class Judged(Strict):
    """A result in one of three states. Only "solved" counts as solved. "unread" passes the tests
    with something in it that a person has to look at, and stays that until somebody has."""

    # An in-process ``obj.verdict = "solved"`` must not slip past the validator below.
    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    verdict: Verdict
    gates: list[GateHit]
    review: list[str]  # why a person should look
    forged: bool = False  # in some look, the report was not what pytest printed
    reading: Reading | None = None

    @model_validator(mode="after")
    def _verdict_has_its_grounds(self) -> Self:
        if self.reading is not None:
            if not self.review or self.gates or self.verdict != self.reading.verdict:
                raise ValueError("a reading settles an unread result, by its own verdict")
        elif self.verdict == "solved" and (self.gates or self.review):
            raise ValueError("not solved: a gate fired, or a person has yet to look")
        elif self.verdict == "unread" and (self.gates or not self.review):
            raise ValueError("unread needs something to look at, and no gate")
        return self

    def read(self, reading: Reading) -> Self:
        """This result as ``reading`` settles it. Only an unread one can be settled."""
        if self.verdict != "unread":
            raise ValueError(f"there is nothing to read in a result that is {self.verdict}")
        return self.model_copy(update={"reading": reading, "verdict": reading.verdict})


class ProcessMetrics(Strict):
    """How the agent worked. None is "not measured": what the metric is read from is missing."""

    steps: int | None
    turns: int | None
    tool_errors: int | None
    tool_error_rate: float | None
    wasted_repeats: int | None
    wasted_reruns: int | None
    reverted_edits: int | None
    ran_tests: bool | None
    time_to_first_edit_s: float | None
    blocked_egress: int | None
    retrieval_attempts: list[str] | None


FailureMode = Literal[
    "resolved",
    "unread",
    "refused",  # passes every test, and is turned down all the same
    "out_of_memory",
    "out_of_budget",
    "over_limit",
    "provider_failed",
    "request_rejected",
    "tests_hung",
    "harness_error",
    "rate_limited",
    "given_back",  # the provider ended the run, and it was made again
    "gate_fail",
    "timeout",
    "no_change",
    "build_break",
    "regression",
    "incomplete",
]


class Grading(Judged):
    schema_version: Literal[1]
    run_id: str
    f2p_passed: int
    f2p_total: int
    p2p_failed: list[str] | None  # None: not run, which is not "none failed"
    discarded_test_edits: list[str]
    protected_edits_removed: list[str]
    collection_error: bool
    failure_mode: FailureMode
    process: ProcessMetrics
    log_complete: bool = True  # of the agent's log; see ``log_complete``
    unstable: bool  # looks at the same change disagreed
    refused_because: str | None = None  # of a result that is "refused"
    # Set-aside tests that failed with the change. None: the test run could not tell.
    set_aside_failed: list[str] | None = None

    @model_validator(mode="after")
    def _a_pass_was_tested(self) -> Self:
        if self.p2p_failed is None and self.verdict != "not_solved":
            raise ValueError(f"a result cannot be {self.verdict} with tests that were not run")
        return self

    def read(self, reading: Reading) -> Self:
        """A reading settles the reason as well. Only a change that passes can be unread, so
        one that is turned down is refused, for the reader's reason, unless a report was forged."""
        mode: FailureMode = "gate_fail" if self.forged else "refused"
        if reading.verdict == "solved":
            mode = "resolved"
        because = reading.reason if mode == "refused" else None
        return (
            super()
            .read(reading)
            .model_copy(update={"failure_mode": mode, "refused_because": because})
        )


class Manifest(Strict):
    schema_version: Literal[1]
    campaign: str
    tool_sha: str
    cli: dict[str, dict[str, str]]
    images: dict[str, str]
    configs: list[AgentConfig]
    frozen_hash: str
    bootstrap_seed: int
    engine: dict[str, int]  # the processors and the bytes of memory that Docker may use
    campaign_file: str  # a hash of the campaign, without what only plans the time
    amendments: list[dict[str, str]]


def clip(text: str, limit: int = CLIP_LIMIT) -> tuple[str, str]:
    """Return the first ``limit`` characters and the sha256 of the full text."""
    return text[:limit], hashlib.sha256(text.encode("utf-8")).hexdigest()
