"""Hand-built schema objects for unit tests."""

from __future__ import annotations

from datetime import UTC, datetime

from tryout.schema import (
    AgentConfig,
    Campaign,
    Event,
    GateHit,
    Grading,
    Manifest,
    MutantResult,
    ProcessMetrics,
    RunRecord,
    TaskLabels,
    TaskSpec,
    Trial,
    Usage,
    Validation,
)

T0 = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)


def labels() -> TaskLabels:
    return TaskLabels(
        ai_coauthored=False, solution_in_statement=False, weak_tests=None, interface_note=True
    )


def task(pr: int = 3012) -> TaskSpec:
    return TaskSpec(
        schema_version=1,
        id=f"click-{pr}",
        repo="pallets/click",
        slug="click",
        pr=pr,
        issue=3001,
        base_sha="a" * 40,
        merge_sha="b" * 40,
        merged_at=T0,
        issue_created_at=T0,
        first_commit_at=T0,
        statement="Option defaults are ignored when envvar is empty.",
        interface_names=["resolve_envvar"],
        src_lines=12,
        files=["src/click/core.py"],
        labels=labels(),
    )


def mutant() -> MutantResult:
    return MutantResult(
        path="src/click/core.py", line=10, op="flip-compare", valid=True, caught=None
    )


def validation(task_id: str = "click-3012") -> Validation:
    return Validation(
        schema_version=1,
        task_id=task_id,
        image_digest="sha256:" + "c" * 64,
        f2p=["tests/test_core.py::test_envvar"],
        p2p=["tests/test_core.py::test_other"],
        flaky_dropped=[],
        gold_resolves=True,
        empty_resolves=False,
        profile_ok=True,
        incomplete_fix=Trial(
            resolves=False,
            rejected_by_f2p=["tests/test_core.py::test_envvar"],
            rejected_by_p2p=[],
            changed=0,
        ),
        mutants=[mutant()],
        status="valid",
        drop_reason=None,
    )


def agent_config(config_id: str = "claude-sonnet-high", agent: str = "claude_code") -> AgentConfig:
    return AgentConfig.model_validate(
        {
            "id": config_id,
            "agent": agent,
            "model": "sonnet",
            "effort": "high",
            "max_budget_usd": 4.0,
            "max_turns": None,
            "extra_args": [],
        }
    )


def campaign() -> Campaign:
    return Campaign(
        schema_version=1,
        id="pilot",
        headline=False,
        task_ids=["click-3012"],
        frozen_hash="d" * 64,
        configs=[agent_config()],
        samples=1,
        model_pins={"claude-sonnet-high": "model-x-1"},
    )


def event() -> Event:
    return Event(
        t=1.5,
        kind="tool_call",
        tool="shell",
        raw_tool="Bash",
        input="pytest -q",
        input_sha256="e" * 64,
        output=None,
        output_sha256=None,
        is_error=False,
        exit_code=None,
        tokens=None,
    )


def usage() -> Usage:
    return Usage(
        input_tokens=100,
        output_tokens=20,
        cache_read_tokens=1000,
        cache_write_tokens=None,
        cost_usd=0.12,
        cost_source="cli",
        model_ids=["model-x-1"],
        duration_ms=60000,
        sources_agree=True,
    )


def run_record() -> RunRecord:
    return RunRecord(
        schema_version=1,
        run_id="click-3012.claude-sonnet-high.s1.a1",
        campaign="pilot",
        task_id="click-3012",
        config_id="claude-sonnet-high",
        sample=1,
        attempt=1,
        isolation="container",
        cli_version="1.0.0",
        cli_sha256="f" * 64,
        image_digest="sha256:" + "c" * 64,
        model_id_reported="model-x-1",
        started_at=T0,
        ended_at=T0,
        wall_s=61.0,
        exit="ok",
        exit_code=0,
        harness_reason=None,
        timed_out=False,
        usage=usage(),
        synthetic=False,
        tool_sha="0" * 64,
    )


def process() -> ProcessMetrics:
    return ProcessMetrics(
        steps=10,
        turns=4,
        tool_errors=1,
        tool_error_rate=0.1,
        wasted_repeats=0,
        wasted_reruns=0,
        reverted_edits=None,
        ran_tests=True,
        time_to_first_edit_s=12.0,
        blocked_egress=0,
        retrieval_attempts=[],
    )


def grading() -> Grading:
    return Grading(
        schema_version=1,
        run_id="click-3012.claude-sonnet-high.s1.a1",
        verdict="not_solved",
        review=[],
        f2p_passed=0,
        f2p_total=1,
        p2p_failed=[],
        gates=[GateHit(gate="web_use", evidence="WebFetch at t=3.0")],
        discarded_test_edits=[],
        protected_edits_removed=[],
        collection_error=False,
        failure_mode="gate_fail",
        process=process(),
        unstable=False,
    )


def manifest() -> Manifest:
    return Manifest(
        schema_version=1,
        campaign="pilot",
        tool_sha="0" * 64,
        cli={"claude_code": {"version": "1.0.0", "sha256": "f" * 64}},
        images={"click": "sha256:" + "c" * 64},
        configs=[agent_config()],
        frozen_hash="d" * 64,
        bootstrap_seed=4563,
        engine={"processors": 8, "memory_bytes": 16_000_000_000},
        campaign_file="e" * 64,
        amendments=[],
    )
