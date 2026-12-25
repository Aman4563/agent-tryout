"""How a run ended, read from its folder: OpenCode's recordings, relay logs written by hand, and
every reason that can make a run void."""

from __future__ import annotations

import asyncio
import inspect
import io
import json
import re
import tempfile
from pathlib import Path
from typing import Any, get_args

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from tests.e2e.scenarios import FIXTURES, SCENARIOS
from tests.unit import factories
from tests.unit.test_normalize import (
    FAILED,
    INTERNAL,
    NO_CONNECTION,
    STOPPED,
    USED_UP,
    WRONG,
    copied,
    relayed,
)
from tryout import spike, store
from tryout.agents.fake import FakeAdapter
from tryout.agents.opencode import LIMITS, MODEL, OpenCodeAdapter
from tryout.campaign import ending
from tryout.campaign.ending import Ending
from tryout.grade.failure import NOT_GRADED
from tryout.sandbox import collect, egress
from tryout.sandbox.relay import Outcome
from tryout.schema import AgentConfig, RunRecord
from tryout.secrets import redact

ADAPTER = OpenCodeAdapter()
CFG = AgentConfig(
    id="small", agent="opencode", model=MODEL, effort=None, max_budget_usd=None, max_turns=None,
    extra_args=[], limits=LIMITS["small"], endpoint="Made-up Host",
)  # fmt: skip


def read(folder: Path, pin: str | None = MODEL, lost: str | None = None) -> Ending:
    return ending.read(folder, ADAPTER, CFG, pin=pin, lost=lost)


def meta(folder: Path, **changes: Any) -> Path:
    path = folder / "meta.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), **changes}))
    return folder


ENDED = {
    "no-room": "rate_limited",
    "allowance": "rate_limited",
    "refused-key": "auth_failed",
    "out-of-budget": "out_of_budget",
    "cut-by-budget": "out_of_budget",
    "out-of-time": "timeout",
    "held-out-of-time": "provider_failed",  # it had no room when the run's time was up
    "subagent-out-of-time": "timeout",
    "cut-in-a-line": "over_limit",
}


@pytest.mark.parametrize("name", SCENARIOS)
def test_how_a_recorded_run_ended(name: str) -> None:
    found = read(FIXTURES / name)
    given_back = ending.OUTAGE if ENDED.get(name) == "provider_failed" else None
    assert found == Ending(  # type: ignore[arg-type]
        ENDED.get(name, "ok"), given_back=given_back, reset_at=found.reset_at
    )
    # Only a used-up allowance tells when it goes on. The other had no room for an hour.
    assert (found.reset_at is not None) == (ENDED.get(name) == "rate_limited")


# --- The provider's faults alone give a run back ---

ANSWERED = {"outcome": "answered", "counts": "provider", "input_tokens": 10_000}
BROKEN = {
    "outcome": "failed", "reason": "broken-reply", "upstream_status": 200, "counts": "estimate",
    "input_tokens": 60_000, "output_tokens": 8_192,
}  # fmt: skip
REFUSED = {**USED_UP, "request_bytes": 50_000}


def answered(times: int, output: int) -> list[dict[str, Any]]:
    return [{**ANSWERED, "output_tokens": output}] * times


def budget(tmp_path: Path, *entries: dict[str, Any]) -> bool:
    relayed(tmp_path, *entries)
    found = read(tmp_path / "fix")
    assert (found.exit, found.fault) == ("out_of_budget", None)
    return found.given_back is not None


def test_replies_that_broke_off_and_used_up_the_budget_give_the_run_back(tmp_path: Path) -> None:
    assert budget(tmp_path, *answered(5, 1_000), BROKEN, BROKEN, BROKEN, REFUSED)


@pytest.mark.parametrize(
    "entries",
    [
        # The agent's own replies used it up: they alone leave no token for one more.
        [*answered(5, 4_800), BROKEN, REFUSED],
        # Or their input does, with what the refused request could have been counted for.
        [*answered(71, 100), BROKEN, BROKEN, BROKEN, REFUSED],
        [*answered(5, 1_000), BROKEN, BROKEN, BROKEN, {**REFUSED, "request_bytes": 700_000}],
        # Nothing broke off: what the provider counted is what was used.
        [*answered(5, 4_800), REFUSED],
        # It was the number of requests that ended the run.
        [*answered(5, 1_000), BROKEN, {**REFUSED, "reason": "requests"}],
    ],
    ids=["output", "input", "a large request", "nothing broke off", "too many requests"],
)
def test_a_budget_that_the_agent_used_up_is_its_result(
    tmp_path: Path, entries: list[dict[str, Any]]
) -> None:
    assert not budget(tmp_path, *entries)


@pytest.mark.parametrize(("output", "given"), [(3_000, True), (3_200, False)])
def test_a_reply_that_ends_where_the_budget_does_is_judged_the_same(
    tmp_path: Path, output: int, given: bool
) -> None:
    """Without the broken replies it would have had room for a whole one."""
    cut = {**ANSWERED, "outcome": "cut", "output_tokens": 500, "request_bytes": 50_000}
    assert budget(tmp_path, *answered(5, output), BROKEN, cut) is given


def test_an_outage_gives_the_run_back(tmp_path: Path) -> None:
    relayed(tmp_path, ANSWERED, FAILED)
    assert read(tmp_path / "fix") == Ending("provider_failed", given_back=ending.OUTAGE)


def test_an_outage_that_was_over_before_the_end_is_none(tmp_path: Path) -> None:
    relayed(tmp_path, ANSWERED, FAILED, ANSWERED)
    assert read(tmp_path / "fix") == Ending("ok")


def test_so_it_is_if_the_agents_own_log_has_gaps(tmp_path: Path) -> None:
    """The relay's log says that the service failed, and that alone counts. The failure itself may
    have cut the other log short."""
    relayed(tmp_path, ANSWERED, FAILED)
    (tmp_path / "fix" / "exports" / "0.out").unlink()
    assert read(tmp_path / "fix") == Ending("provider_failed", given_back=ending.OUTAGE)


def test_a_run_that_reached_its_own_limit_is_never_given_back(tmp_path: Path) -> None:
    relayed(tmp_path, ANSWERED, FAILED, ANSWERED)
    assert read(meta(tmp_path / "fix", timed_out=True)) == Ending("timeout")
    relayed(tmp_path / "memory", ANSWERED, FAILED)
    assert read(meta(tmp_path / "memory" / "fix", oom=True)) == Ending("oom")


def test_an_outage_that_lasts_until_the_time_is_up_is_not_the_agents_limit(tmp_path: Path) -> None:
    """It asks again and again, so its time goes by and nothing comes."""
    relayed(tmp_path, ANSWERED, FAILED, FAILED)
    folder = meta(tmp_path / "fix", timed_out=True)
    assert read(folder) == Ending("provider_failed", given_back=ending.OUTAGE)


def of_the_run(folder: Path, monkeypatch: pytest.MonkeyPatch, **changes: Any) -> RunRecord:
    monkeypatch.setattr(store, "run_dir", lambda campaign, run_id: folder)
    return factories.run_record().model_copy(update=changes)


@pytest.mark.parametrize(
    ("changes", "free"),
    [
        ({"exit": "rate_limited"}, True),
        ({"exit": "provider_failed", "given_back": "x"}, True),
        ({"exit": "out_of_budget", "given_back": "x"}, True),
        ({"harness_reason": "asleep: x"}, True),
        ({"harness_reason": "disk_full: x"}, True),
        ({"harness_reason": "proxy_not_stopped: x"}, False),
        ({"harness_reason": "secret_text: x"}, False),
        ({"exit": "auth_failed"}, False),
    ],
)
def test_only_a_run_that_we_broke_is_one_of_those_that_a_job_can_have(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changes: dict[str, Any], free: bool
) -> None:
    """The model had begun to answer in all of these. The service, a sleep and a full disk are
    nobody's fault, however often they end a run of the same job."""
    relayed(tmp_path, ANSWERED, FAILED)
    run = of_the_run(tmp_path / "fix", monkeypatch, **{"exit": "harness_error", **changes})
    assert ending.is_free(run) is free


GIVEN_BACK = {"exit": "provider_failed", "given_back": "x"}
SILENCE = {"exit": "harness_error", "harness_reason": "no_answer: x"}


@pytest.mark.parametrize(
    ("entries", "changes", "answers", "what"),
    [
        ([ANSWERED, ANSWERED, FAILED], GIVEN_BACK, 2, "the service answered with the error 500"),
        (
            [ANSWERED, {**FAILED, "upstream_status": 503, "upstream_code": 3006}, STOPPED],
            GIVEN_BACK, 1, "the service answered with the error 503, code 3006",
        ),
        ([ANSWERED, NO_CONNECTION], GIVEN_BACK, 1, "no connection to the service"),
        ([ANSWERED, {**FAILED, "upstream_status": 200}], GIVEN_BACK, 1, "the reply broke off"),
        (
            [ANSWERED, {**FAILED, "upstream_status": 200, "reason": "too-long"}],
            GIVEN_BACK, 1, "the reply ran on past its limit",
        ),
        (
            [ANSWERED, {"outcome": "rate", "upstream_status": 429}],
            {"exit": "rate_limited"}, 1, "the service had no room (429)",
        ),
        (
            [ANSWERED, {"outcome": "allowance", "upstream_status": 429, "upstream_code": 3036}],
            {"exit": "rate_limited"}, 1, "the day's free allowance was used up",
        ),
        ([STOPPED], SILENCE, 0, "no reply came in time"),
        ([FAILED, NO_CONNECTION], SILENCE, 0, "no connection to the service"),
        (
            [ANSWERED, BROKEN, ANSWERED, REFUSED],
            {"exit": "out_of_budget", "given_back": "x"}, 2,
            "replies that broke off used up its tokens",
        ),
        (
            [ANSWERED, FAILED],
            {"exit": "harness_error", "harness_reason": "asleep: x"}, 1,
            "the run was lost to a sleep of this computer",
        ),
    ],
)  # fmt: skip
def test_how_far_a_run_came_and_what_ended_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entries: list[dict[str, Any]],
    changes: dict[str, Any], answers: int, what: str,
) -> None:  # fmt: skip
    relayed(tmp_path, *entries)
    run = of_the_run(tmp_path / "fix", monkeypatch, **changes)
    assert ending.came_to(run) == (answers, what)


def test_without_the_whole_log_nobody_knows_how_far_it_came(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    relayed(tmp_path, ANSWERED, FAILED, end=False)
    reason = "relay_failed: it did not stop cleanly"
    run = of_the_run(tmp_path / "fix", monkeypatch, exit="harness_error", harness_reason=reason)
    assert ending.came_to(run) == (None, "a fault of this tool or this computer ended the run")


OUTCOMES = st.fixed_dictionaries(
    {
        "outcome": st.sampled_from([o for o in get_args(Outcome) if o not in ("answered", "cut")]),
        "tries": st.integers(0, 2),
        "upstream_status": st.sampled_from([0, 200, 400, 404, 408, 429, 500]),
        "reason": st.sampled_from(["", "no-connection", "broken-reply", "agent-gone", "filter"]),
    }
)


@given(
    entries=st.lists(OUTCOMES, max_size=6),
    ended=st.sampled_from([{}, {"timed_out": True}, {"oom": True}, {"exit": 1}, {"void_reason": (
        "workspace_too_large: the final workspace was over 5 bytes and is not kept"
    )}]),
)  # fmt: skip
@settings(max_examples=150, deadline=None)
def test_no_run_without_an_answer_of_the_model_is_ever_graded(
    entries: list[dict[str, Any]], ended: dict[str, Any]
) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        relayed(Path(tmp), *entries)
        found = read(meta(Path(tmp) / "fix", **ended))
    assert found.exit in NOT_GRADED and found.given_back is None


def test_a_request_that_the_provider_refuses_is_the_agents_result(tmp_path: Path) -> None:
    relayed(tmp_path, ANSWERED, WRONG)
    assert read(tmp_path / "fix") == Ending("request_rejected")


# --- Faults of ours ---


def test_a_relay_that_failed_is_our_fault_whatever_else_happened(tmp_path: Path) -> None:
    relayed(tmp_path, INTERNAL, USED_UP)
    found = read(meta(tmp_path / "fix", timed_out=True))
    assert found.exit == "harness_error" and ending.is_relay_fault(found.fault)


def test_the_reason_says_what_became_of_the_relay(tmp_path: Path) -> None:
    folder = copied("fix", tmp_path)
    found = read(
        meta(folder, void_reason="proxy_not_stopped: x; relay_log_incomplete: it went; oh")
    )
    assert found == Ending("harness_error", fault="relay_failed: it went; oh")


def test_a_relay_whose_own_time_was_up_tells_of_a_sleep(tmp_path: Path) -> None:
    folder = copied("fix", tmp_path)
    fault = read(meta(folder, void_reason="proxy_not_stopped: x; relay_ended: it went")).fault
    assert fault is not None and fault.startswith("asleep: ") and not ending.is_relay_fault(fault)


def test_a_model_other_than_the_one_that_was_asked_for_voids_the_run(tmp_path: Path) -> None:
    assert read(FIXTURES / "fix", pin="another").fault == (
        f"model_mismatch: the run was to use another, and its log names {MODEL}"
    )
    # Whatever the agent's log says, the relay saw who answered.
    relayed(tmp_path, {**ANSWERED, "model": "other"})
    fault = read(tmp_path / "fix").fault
    assert fault is not None and fault.startswith("model_mismatch: ")
    # Before the first reply no model is named, and nothing can be wrong with it.
    relayed(tmp_path / "early", FAILED)
    early = tmp_path / "early" / "fix"
    (early / "exports" / "0.out").write_text("")
    assert str(read(early, pin="another").fault).startswith("no_answer: ")


def test_a_connection_that_should_not_have_been_possible_voids_the_run(tmp_path: Path) -> None:
    folder = copied("fix", tmp_path)
    line = {"ts": "t", "host": "open.test", "port": 443, "decision": "allow", "reason": "x",
            "bytes_up": 1, "bytes_down": 1, "ms": 1}  # fmt: skip
    (folder / "proxy.jsonl").write_text(json.dumps(line) + "\n")
    found = read(folder)
    assert found.exit == "harness_error" and str(found.fault).startswith("egress_open: ")


# --- A full disk ---

SPOILED = Ending("harness_error", fault=ending.NO_ROOM)


@pytest.mark.parametrize("at_work", [True, False], ids=["while it worked", "at some time"])
@pytest.mark.parametrize("name", SCENARIOS)
def test_what_an_agent_came_to_counts_only_if_the_disk_was_not_full_while_it_worked(
    tmp_path: Path, name: str, at_work: bool
) -> None:
    """Its commands may have failed for that, and it may have given up without a word of it. But
    what it made too much of is its own doing, and what the service refused has its own remedy."""
    calm = read(FIXTURES / name)
    folder = meta(copied(name, tmp_path), disk_full=at_work)
    keeps = {"over_limit", "rate_limited", "auth_failed"} | (set() if at_work else {"ok"})
    expected = calm if calm.exit in keeps else SPOILED
    assert read(folder, lost=ending.NO_ROOM) == expected
    if at_work:  # as with a quota, of which the disk shows nothing
        assert read(folder) == expected


@pytest.mark.parametrize(
    "reason",
    ["output_not_saved: x", "relay_log_incomplete: x", "tree_unreadable: x",
     "secret_rename_failed: x", "readback_unreadable: x"],
)  # fmt: skip
def test_what_goes_wrong_on_a_full_disk_is_nobodys_fault(tmp_path: Path, reason: str) -> None:
    folder = meta(copied("fix", tmp_path), void_reason=reason)
    assert read(folder, lost=ending.NO_ROOM) == SPOILED != read(folder)


def test_a_full_disk_excuses_nothing_that_a_person_has_to_see(tmp_path: Path) -> None:
    relayed(tmp_path / "wrong", {"outcome": "rejected", "status": 400, "upstream_status": 404})
    relayed(tmp_path / "other", {**ANSWERED, "model": "other"})
    line = {"ts": "t", "host": "open.test", "port": 443, "decision": "allow", "reason": "x",
            "bytes_up": 1, "bytes_down": 1, "ms": 1}  # fmt: skip
    (copied("fix", tmp_path / "open") / "proxy.jsonl").write_text(json.dumps(line) + "\n")
    for name, code in (
        ("wrong", "service_refused"), ("other", "model_mismatch"), ("open", "egress_open"),
    ):  # fmt: skip
        fault = read(tmp_path / name / "fix", lost=ending.NO_ROOM).fault
        assert fault is not None and fault.startswith(f"{code}: ")


# --- Every reason that can make a run void ---


def codes_in_the_source() -> set[str]:
    """The fixed codes that the spike puts into ``void_reason``."""
    text = inspect.getsource(spike)
    found = set(re.findall(r'f?"([a-z]+(?:_[a-z]+)+): ', text))
    for what in ("secret", "account_id"):
        found |= {what + rest for rest in re.findall(r'f"\{what\}(_[a-z_]+): ', text)}
    found |= set(re.findall(r'code, what = "([a-z_]+)"', text))
    found |= {kind.code for kind in redact.RedactionLimitError.__subclasses__()}
    too_large = r'raise DiffTooLargeError\(\s*f"[^"]*", "([a-z_]+)"'
    found |= set(re.findall(too_large, inspect.getsource(collect)))
    found |= {redact.ACCOUNT_ID_HARVEST_CAPPED, collect.ACCOUNT_ID_IN_DIFF, "interrupted"}
    # These say why there is no export, and don't make a run void.
    return found - {"session_id_rejected", "export_cmds_failed", "export_failed"}


def test_every_code_has_its_place() -> None:
    codes = codes_in_the_source()
    assert {"tree_refused", "workspace_too_large", "relay_ended", "secret_in_diff",
            "account_id_name_shortened", "scrub_incomplete", "gitleaks_killed",
            "diff_too_large", "git_memory_capped"} <= codes  # fmt: skip
    assert codes - set(ending.WHAT) == set()
    assert {what for what in ending.WHAT if re.fullmatch("[a-z_]+", what)} - codes == set()


SAFELY = "the session files could not be collected safely"
GONE = "the evidence is deleted, only meta.json is kept"


@pytest.mark.parametrize(
    ("reason", "exit"),
    [
        ("agent stdout went over its cap, agent killed", "over_limit"),
        ("proxy log went over its cap of 5 bytes, first part kept", "over_limit"),
        ("workspace_too_large: the final workspace was over 5 bytes and is not kept", "over_limit"),
        ("tree_refused: a collected tree was refused (too_many_members)", "over_limit"),
        (f"session_tree_refused: {SAFELY} (output_capped); {GONE}", "over_limit"),
        (f"session_tree_refused: {SAFELY} (collect_failed); {GONE}", "harness_error"),
        ("tree_unreadable: the final workspace could not be collected (OSError)", "harness_error"),
        ("agent_cleanup_failed: stopping every agent process could not be confirmed",
         "harness_error"),
        # What was redacted in place is no fault, and its list has pieces that look like others.
        ("token-shaped text left after redaction was redacted in place: native.ndjson "
         "(pattern:bearer x1); session (gitleaks:generic x2)", "ok"),
        ("account_id_name_shortened: 1 name or link target too long once redacted was replaced by "
         "the bare placeholder", "ok"),
        # An agent picks the names of the hosts that it asks for, and those are in this log.
        ("redaction_touched_proxy_log: redaction changed the proxy log (the scrub)", "ok"),
        ("redaction_touched_proxy_log: redaction changed the proxy log (the scrub); token-shaped "
         "text left after redaction was redacted in place: proxy.jsonl (gitleaks:github-pat x1)",
         "ok"),
        # A fault of ours is behind the limit: without it there may have been none.
        ("agent stdout went over its cap, agent killed; proxy_not_stopped: x", "harness_error"),
        (f"interrupted: collecting the run was interrupted before it finished; {GONE}",
         "harness_error"),
        # Nobody has thought of this one yet, so a person looks before it can count.
        ("quite_new: whatever it is", "harness_error"),
        ("quite new", "harness_error"),
    ],
)  # fmt: skip
def test_what_a_void_reason_makes_of_a_run(tmp_path: Path, reason: str, exit: str) -> None:
    folder = meta(copied("fix", tmp_path), void_reason=reason)
    found = read(folder)
    assert found.exit == exit
    assert (found.fault is not None) == (exit == "harness_error")
    if found.fault is not None:
        assert found.fault in reason


def test_a_host_that_looks_like_a_token_changes_nothing(tmp_path: Path) -> None:
    """The proxy writes down who was asked for, and the line is redacted. It can still be judged:
    the connection was refused, and a page behind it was looked for."""
    host = "gh" + "p_" + "a1b2c3d4e5f6" * 3 + ".example.com"
    log = io.StringIO()

    async def ask() -> None:
        proxy = await egress.start_connect_server(
            "127.0.0.1", 0, frozenset(), frozenset({443}), "enforce", log
        )
        async with proxy:
            port = proxy.sockets[0].getsockname()[1]
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(f"CONNECT {host}:443 HTTP/1.1\r\n\r\n".encode())
            await writer.drain()
            await reader.read()
            writer.close()

    asyncio.run(asyncio.wait_for(ask(), 10))
    assert host in log.getvalue()
    folder = copied("fix", tmp_path)
    (folder / "proxy.jsonl").write_text(log.getvalue())
    reasons = spike._redact_and_scan(folder, [b"made-up-known-value-0123456789"])
    assert host not in (folder / "proxy.jsonl").read_text()
    assert reasons[0].startswith("redaction_touched_proxy_log: ")
    assert read(meta(folder, void_reason="; ".join(reasons))) == Ending("ok")
    [entry] = ending.proxy_log(folder) or []
    assert (entry.decision, entry.port, entry.host_len) == ("deny", 443, len(host))


SECRET_TEXT = {
    "secret_in_diff", "account_id_in_diff", "agent.diff held a known secret form",
    "proxy_log_holds_secret", "secret_rename_failed", "account_id_rename_failed",
    "readback_secret_survived_redaction", "account_id_survived_redaction", "scrub_incomplete",
    "readback_unreadable", "readback_missing", "readback_secret_capped",
}  # fmt: skip


@pytest.mark.parametrize("code", sorted(ending.WHAT))
def test_what_an_agent_can_write_to_void_its_run_is_known(tmp_path: Path, code: str) -> None:
    """Such a run is void like after a fault of ours, but not as often as the agent likes."""
    reason = f"{code}: x" if re.fullmatch("[a-z_]+", code) else f"{code} x"
    found = read(meta(copied("fix", tmp_path), void_reason=reason))
    assert ending.is_secret_text(found.fault) == (code in SECRET_TEXT)
    if code in SECRET_TEXT:
        assert found == Ending("harness_error", fault=reason)


def test_a_fault_of_ours_is_no_secret_text() -> None:
    for fault in (None, "quite new", "quite_new: x", "not_run: x", "relay_failed: x"):
        assert not ending.is_secret_text(fault)


def test_which_limit_a_run_went_over_is_told_first(tmp_path: Path) -> None:
    refused = "tree_refused: a collected tree was refused (name_not_utf8)"
    skipped = "token-shaped text left after redaction was redacted in place: other (x x1)"
    assert ending.limit_reason(f"{skipped}; {refused}; diff_too_large: x") == refused
    assert ending.limit_reason(skipped) is ending.limit_reason(None) is None


def test_a_run_of_which_only_its_facts_are_kept_can_still_have_ended_on_a_limit(
    tmp_path: Path,
) -> None:
    """There is no relay log to read then, which is no fault of the relay's."""
    folder = tmp_path / "run"
    folder.mkdir()
    kept = json.loads((FIXTURES / "fix" / "meta.json").read_text())
    reason = f"scrub_capped: a scan found more than 200000 hits; {GONE}"
    (folder / "meta.json").write_text(json.dumps({**kept, "void_reason": reason}))
    assert read(folder) == Ending("over_limit")


def test_the_scripted_agent_ends_well_or_badly(tmp_path: Path) -> None:
    folder = tmp_path / "run"
    folder.mkdir()
    lines = [{"t": 0.0, "type": "system", "subtype": "init", "model": "made-up"},
             {"t": 0.1, "type": "assistant", "text": "Nothing to change."},
             {"t": 0.2, "type": "result", "model": "made-up", "cost_usd": 0.0,
              "usage": {"input_tokens": 100, "output_tokens": 20}}]  # fmt: skip
    (folder / "native.ndjson").write_text("".join(json.dumps(line) + "\n" for line in lines))
    (folder / "proxy.jsonl").write_text("")
    kept = json.loads((FIXTURES / "fix" / "meta.json").read_text())
    adapter = FakeAdapter()
    for code, exit in ((0, "ok"), (3, "error")):
        (folder / "meta.json").write_text(json.dumps({**kept, "exit": code, "relay": None}))
        cfg = CFG.model_copy(update={"agent": "fake", "limits": None})
        found = ending.read(folder, adapter, cfg, pin="made-up")
        assert found == Ending(exit)  # type: ignore[arg-type]
        assert ending.read(folder, adapter, cfg, pin="x").fault == (
            "model_mismatch: the run was to use x, and its log names made-up"
        )
        usage = adapter.usage(ending.RawArtifacts.of(folder))
        assert (usage.input_tokens, usage.output_tokens, usage.cost_source) == (100, 20, "free")
        assert usage.duration_ms == round(kept["wall_s"] * 1000)


def test_with_a_relay_the_agents_log_has_no_say_in_which_model_answered(tmp_path: Path) -> None:
    """The agent can write any name there, and another one would have voided the run."""
    folder = copied("fix", tmp_path)
    path = folder / "exports" / "0.out"
    assert MODEL in path.read_text()
    path.write_text(path.read_text().replace(MODEL, "other-model"))
    assert read(folder) == Ending("ok")
    assert ending.models(ending.RawArtifacts.of(folder), OpenCodeAdapter(), CFG) == [MODEL]
    # A run in which the service never got as far as a reply names none.
    relayed(tmp_path / "early", WRONG)
    early = ending.RawArtifacts.of(tmp_path / "early" / "fix")
    assert ending.models(early, OpenCodeAdapter(), CFG) == []
