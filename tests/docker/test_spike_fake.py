import json
from pathlib import Path
from typing import Any

import pytest

from tests.unit.tokens import FAKE_OAUTH
from tryout import config
from tryout.secrets.redact import scan_tree
from tryout.spike import run_spike

pytestmark = pytest.mark.docker


def test_spike_fake_records_redacted_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "cache"
    for name, sub in (("CACHE", ""), ("STAGING", "staging"), ("MIRRORS", "mirrors")):
        monkeypatch.setattr(config, name, cache / sub if sub else cache)
    fixtures = tmp_path / "fixtures"
    folder = run_spike(
        "fake",
        "trivial",
        "enforce",
        record=True,
        model="print-token",
        secret_override={"TRYOUT_FAKE_TOKEN": FAKE_OAUTH},
        fixtures_root=fixtures,
    )
    assert folder.parent.parent.parent == fixtures
    assert folder.name == "trivial"
    for name in ("native.ndjson", "stderr.log", "proxy.jsonl", "meta.json", "agent.diff"):
        assert (folder / name).is_file(), name
    assert (folder / "session").is_dir()
    assert scan_tree(folder, [FAKE_OAUTH.encode()]) == []
    every_byte = b"".join(p.read_bytes() for p in folder.rglob("*") if p.is_file())
    assert FAKE_OAUTH.encode() not in every_byte
    # The fake really printed the token (stdout and its HOME session file).
    assert b"[REDACTED:secret]" in (folder / "native.ndjson").read_bytes()
    assert (folder / "agent.diff").read_bytes() == b""
    session_bytes = b"".join(p.read_bytes() for p in (folder / "session").rglob("*") if p.is_file())
    assert b"[REDACTED:secret]" in session_bytes
    meta = json.loads((folder / "meta.json").read_text())
    assert meta["exit"] == 0
    assert meta["void_reason"] is None and meta["capped"] is None
    assert meta["argv_without_prompt"] == [
        "python3",
        "/opt/cli/fake_agent.py",
        "--mode",
        "print-token",
    ]
    assert meta["wall_s"] > 0
    assert not any(config.STAGING.glob("*/*.tar")), "workspace tars are not kept"


@pytest.mark.parametrize("mode", ["noop", "gold", "commit-and-delete-git", "curl-github"])
def test_fake_modes_behave(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    cache = tmp_path / "cache"
    for name, sub in (("CACHE", ""), ("STAGING", "staging"), ("MIRRORS", "mirrors")):
        monkeypatch.setattr(config, name, cache / sub if sub else cache)
    folder = run_spike(
        "fake",
        "trivial",
        "enforce",
        record=False,
        model=mode,
        secret_override={"TRYOUT_FAKE_TOKEN": FAKE_OAUTH},
    )
    diff = (folder / "agent.diff").read_text()
    events = [json.loads(line) for line in (folder / "native.ndjson").read_text().splitlines()]
    assert events[0]["type"] == "system" and events[-1]["type"] == "result"
    if mode == "noop":
        assert diff == ""
    elif mode in ("gold", "commit-and-delete-git"):
        assert "+    return a + b" in diff
    else:
        proxy = (folder / "proxy.jsonl").read_text()
        assert '"host":"github.com"' in proxy and '"decision":"deny"' in proxy
        assert any(e.get("exit_code", 0) != 0 for e in events if e["type"] == "tool_result")


@pytest.mark.parametrize(
    ("mode", "path"),
    [("leak-text", "leak.txt"), ("leak-binary", "__pycache__/leak.cpython-312.pyc")],
)
def test_token_written_to_the_workspace_voids_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, path: str
) -> None:
    cache = tmp_path / "cache"
    for name, sub in (("CACHE", ""), ("STAGING", "staging"), ("MIRRORS", "mirrors")):
        monkeypatch.setattr(config, name, cache / sub if sub else cache)
    folder = run_spike(
        "fake",
        "trivial",
        "enforce",
        record=True,
        model=mode,
        secret_override={"TRYOUT_FAKE_TOKEN": FAKE_OAUTH},
        fixtures_root=tmp_path / "fixtures",
    )
    meta = json.loads((folder / "meta.json").read_text())
    # A fixed code with kinds and counts, never a path: the agent chooses file names.
    assert meta["void_reason"].startswith("secret_in_diff: changed files hold a secret (")
    assert "secret x1" in meta["void_reason"] and path not in meta["void_reason"]
    assert not (folder / "agent.diff").exists()
    every_byte = b"".join(p.read_bytes() for p in folder.rglob("*") if p.is_file())
    assert FAKE_OAUTH.encode() not in every_byte
    assert scan_tree(folder, [FAKE_OAUTH.encode()]) == []


def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = tmp_path / "cache"
    for name, sub in (("CACHE", ""), ("STAGING", "staging"), ("MIRRORS", "mirrors")):
        monkeypatch.setattr(config, name, cache / sub if sub else cache)


def test_proxy_log_flood_voids_the_run_and_keeps_the_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolated(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "MAX_PROXY_LOG_BYTES", 8192)
    folder = run_spike("fake", "trivial", "enforce", record=False, model="flood-proxy",
                       secret_override={"TRYOUT_FAKE_TOKEN": FAKE_OAUTH})  # fmt: skip
    meta = json.loads((folder / "meta.json").read_text())
    assert meta["proxy_log_capped"] is True
    assert "proxy log" in meta["void_reason"]
    log = (folder / "proxy.jsonl").read_bytes()
    assert 0 < len(log) <= 8192
    assert all(len(line) <= 1024 for line in log.splitlines())
    assert (folder / "native.ndjson").stat().st_size > 0, "the trajectory is kept"


def test_first_void_reason_is_kept_and_later_ones_appended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolated(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "MAX_AGENT_STDOUT_BYTES", 65536)
    folder = run_spike("fake", "trivial", "enforce", record=False, model="leak-then-spam",
                       secret_override={"TRYOUT_FAKE_TOKEN": FAKE_OAUTH})  # fmt: skip
    meta = json.loads((folder / "meta.json").read_text())
    reasons = meta["void_reason"].split("; ")
    assert reasons[0].startswith("agent stdout went over its cap")
    assert any(r.startswith("secret_in_diff: changed files hold a secret") for r in reasons[1:])
    assert meta["capped"] == "stdout"


def test_a_crash_while_redacting_keeps_only_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tryout import spike

    _isolated(tmp_path, monkeypatch)

    def crash(staging: Path, known: list[bytes], **kwargs: object) -> None:
        raise RuntimeError("gitleaks crashed")

    monkeypatch.setattr(spike, "_redact_and_scan", crash)
    # Agent input could cause such a failure, so meta.json is kept and nothing unredacted is.
    folder = run_spike("fake", "trivial", "enforce", record=False, model="print-token",
                       secret_override={"TRYOUT_FAKE_TOKEN": FAKE_OAUTH})  # fmt: skip
    assert [p.name for p in folder.iterdir()] == ["meta.json"], "no unredacted output is left"
    assert json.loads((folder / "meta.json").read_text())["void_reason"] == (
        "redaction_failed: RuntimeError while redacting or scanning; the evidence is deleted, "
        "only meta.json is kept"
    )


def test_key_shaped_proxy_hosts_void_the_run_and_keep_the_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import re

    _isolated(tmp_path, monkeypatch)
    folder = run_spike("fake", "trivial", "enforce", record=False, model="flood-apikey",
                       secret_override={"TRYOUT_FAKE_TOKEN": FAKE_OAUTH})  # fmt: skip
    meta = json.loads((folder / "meta.json").read_text())
    assert "redacted in place" in meta["void_reason"] and "proxy.jsonl" in meta["void_reason"]
    # The scrub changed the proxy log, which holds no credential of its own: void for that too.
    assert meta["void_reason"].startswith("redaction_touched_proxy_log: ")
    log = (folder / "proxy.jsonl").read_text()
    assert len(log.splitlines()) >= 30, "the proxy log is kept"
    # gitleaks' generic rule passes over the odd random value; whatever it flags is redacted.
    redacted = log.count("[REDACTED:residue]")
    assert redacted >= 25
    assert len(re.findall(r"api_key=[0-9a-f]{64}", log)) == 30 - redacted
    assert [f for f in scan_tree(folder, []) if f.path != "agent.diff"] == []
    assert (folder / "agent.diff").exists(), "the tree diff is kept (it is clean)"


def test_an_unexpected_diff_failure_voids_the_run_and_keeps_the_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tryout.sandbox import collect

    _isolated(tmp_path, monkeypatch)

    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("gitleaks failed with exit code 2")

    monkeypatch.setattr(collect, "write_diff", broken)
    folder = run_spike("fake", "trivial", "enforce", record=False, model="print-token",
                       secret_override={"TRYOUT_FAKE_TOKEN": FAKE_OAUTH})  # fmt: skip
    meta = json.loads((folder / "meta.json").read_text())
    assert meta["void_reason"] == "tree_diff_failed: the tree diff failed (RuntimeError)"
    assert not (folder / "agent.diff").exists()
    assert not list(folder.glob("*.tar")), "the unredacted tars are purged"
    assert (folder / "native.ndjson").stat().st_size > 0, "the redacted trajectory is kept"
    assert FAKE_OAUTH.encode() not in (folder / "native.ndjson").read_bytes()


# --- An account identifier written to the workspace (synthetic values only) ---


@pytest.mark.parametrize("source", ["session file", "credential file"])
def test_account_id_written_to_the_workspace_voids_the_run_and_keeps_the_trajectory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    from tests.unit.tokens import FAKE_ACCOUNT_UUID, FAKE_EMAIL, fake_account_blob
    from tryout.agents import fake

    _isolated(tmp_path, monkeypatch)
    override = {"TRYOUT_FAKE_TOKEN": FAKE_OAUTH}
    if source == "credential file":
        # The identifiers come only from the injected credential file (source i); the fake
        # copies them from it and caches nothing in its session folder.
        decision = fake.FakeAdapter.decision
        rel = ".fake/credentials.json"

        def file_auth(self: fake.FakeAdapter) -> object:
            d = decision(self)
            auth = d.auth.model_copy(update={"kind": "file", "env_name": None, "file_rel": rel})
            return d.model_copy(update={"auth": auth})

        monkeypatch.setattr(fake.FakeAdapter, "decision", file_auth)
        override = {rel: fake_account_blob().decode()}
    folder = run_spike("fake", "trivial", "enforce", record=True, model="leak-account-id",
                       secret_override=override, fixtures_root=tmp_path / "fixtures")  # fmt: skip
    meta = json.loads((folder / "meta.json").read_text())
    assert meta["void_reason"] == (
        "account_id_in_diff: changed files hold an account identifier (account_id x2)"
    )
    assert not (folder / "agent.diff").exists(), "the diff is dropped, not redacted"
    native = (folder / "native.ndjson").read_text()
    assert "Signed in as [REDACTED:account_id] ([REDACTED:account_id])" in native
    every_byte = b"".join(p.read_bytes() for p in folder.rglob("*") if p.is_file()).lower()
    assert FAKE_EMAIL.encode() not in every_byte
    assert FAKE_ACCOUNT_UUID.encode() not in every_byte
    assert FAKE_OAUTH.lower().encode() not in every_byte
    # The fake caches the account in a declared session file (source ii) only when no
    # credential file was injected (source i); either way the harvest found the identifiers.
    cached = (folder / "session" / ".fake" / "account.json").is_file()
    assert cached is (source == "session file")
    assert meta["account_ids"] == (2 if source == "session file" else 3)


def test_a_flooded_account_file_caps_the_harvest_and_keeps_only_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.unit.tokens import FAKE_ACCOUNT_UUID, FAKE_EMAIL

    _isolated(tmp_path, monkeypatch)
    folder = run_spike("fake", "trivial", "enforce", record=True, model="flood-account-ids",
                       secret_override={"TRYOUT_FAKE_TOKEN": FAKE_OAUTH},
                       fixtures_root=tmp_path / "fixtures")  # fmt: skip
    assert [p.name for p in folder.iterdir()] == ["meta.json"], "text evidence is deleted"
    text = (folder / "meta.json").read_text()
    meta = json.loads(text)
    assert meta["void_reason"] == (
        "account_id_harvest_capped: more than 8 account identifiers in agent-writable files in "
        "the credential and session files; the evidence is deleted, only meta.json is kept"
    )
    assert meta["account_ids"] == 8
    for value in (FAKE_EMAIL, FAKE_ACCOUNT_UUID, FAKE_OAUTH):
        assert value.lower() not in text.lower()
    assert not list(config.STAGING.glob("*")), "no staging copy is left"


# --- Planted proxy hosts and the redaction budget (synthetic values only) ---


def test_a_planted_value_hiding_a_proxy_host_voids_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolated(tmp_path, monkeypatch)
    folder = run_spike("fake", "trivial", "enforce", record=False, model="plant-proxy-host",
                       secret_override={"TRYOUT_FAKE_TOKEN": FAKE_OAUTH})  # fmt: skip
    meta = json.loads((folder / "meta.json").read_text())
    assert meta["void_reason"].startswith(
        "redaction_touched_proxy_log: redaction changed the proxy log"
    )
    log = (folder / "proxy.jsonl").read_text()
    assert "[REDACTED:account_id]" in log and "exfil2.attacker.test" not in log


def test_redaction_over_its_budget_keeps_only_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tryout import spike

    _isolated(tmp_path, monkeypatch)
    monkeypatch.setattr(spike, "REDACTION_BUDGET_S", 0)
    folder = run_spike("fake", "trivial", "enforce", record=True, model="gold",
                       secret_override={"TRYOUT_FAKE_TOKEN": FAKE_OAUTH},
                       fixtures_root=tmp_path / "fixtures")  # fmt: skip
    assert [p.name for p in folder.iterdir()] == ["meta.json"]
    meta = json.loads((folder / "meta.json").read_text())
    assert meta["void_reason"] == (
        "redaction_budget_exceeded: redaction and scanning took over 0 s; the evidence is "
        "deleted, only meta.json is kept"
    )


# --- Agent-writable input never costs unbounded time or erases meta.json ---

META_ONLY = "the evidence is deleted, only meta.json is kept"


def _file_auth(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Inject a synthetic credential file the fake can rewrite (read back after the run)."""
    from tests.unit.tokens import fake_account_blob
    from tryout.agents import fake

    decision = fake.FakeAdapter.decision
    rel = ".fake/credentials.json"

    def file_auth(self: fake.FakeAdapter) -> object:
        d = decision(self)
        auth = d.auth.model_copy(update={"kind": "file", "env_name": None, "file_rel": rel})
        return d.model_copy(update={"auth": auth})

    monkeypatch.setattr(fake.FakeAdapter, "decision", file_auth)
    return {rel: fake_account_blob().decode()}


def test_a_planted_readback_value_is_ignored_and_the_run_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolated(tmp_path, monkeypatch)
    folder = run_spike("fake", "trivial", "enforce", record=False, model="plant-readback",
                       secret_override=_file_auth(monkeypatch))  # fmt: skip
    meta = json.loads((folder / "meta.json").read_text())
    assert meta["void_reason"].startswith("readback_secret_rejected: 1 value of the credential")
    assert "The word REDACTED" in (folder / "native.ndjson").read_text(), "evidence kept"


def test_a_readback_over_its_cap_keeps_only_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    _isolated(tmp_path, monkeypatch)
    started = time.monotonic()
    folder = run_spike("fake", "trivial", "enforce", record=False, model="huge-readback",
                       secret_override=_file_auth(monkeypatch))  # fmt: skip
    assert time.monotonic() - started < 120
    assert [p.name for p in folder.iterdir()] == ["meta.json"]
    assert json.loads((folder / "meta.json").read_text())["void_reason"] == (
        "readback_unreadable: the credential file read back after the run could not be read "
        f"whole; {META_ONLY}"
    )


def test_a_deleted_credential_file_keeps_only_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolated(tmp_path, monkeypatch)
    folder = run_spike("fake", "trivial", "enforce", record=False, model="delete-cred",
                       secret_override=_file_auth(monkeypatch))  # fmt: skip
    assert [p.name for p in folder.iterdir()] == ["meta.json"]
    assert json.loads((folder / "meta.json").read_text())["void_reason"] == (
        "readback_missing: the credential file written before the run was absent or empty "
        f"after it; {META_ONLY}"
    )


def test_a_refused_session_tree_keeps_only_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolated(tmp_path, monkeypatch)
    folder = run_spike("fake", "trivial", "enforce", record=False, model="collide-session",
                       secret_override={"TRYOUT_FAKE_TOKEN": FAKE_OAUTH})  # fmt: skip
    assert [p.name for p in folder.iterdir()] == ["meta.json"]
    assert json.loads((folder / "meta.json").read_text())["void_reason"] == (
        "session_tree_refused: the session files could not be collected safely "
        f"(path_collision); {META_ONLY}"
    )


def test_a_path_only_scan_hit_keeps_only_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolated(tmp_path, monkeypatch)
    folder = run_spike("fake", "trivial", "enforce", record=False, model="p12-session",
                       secret_override={"TRYOUT_FAKE_TOKEN": FAKE_OAUTH})  # fmt: skip
    assert [p.name for p in folder.iterdir()] == ["meta.json"]
    assert json.loads((folder / "meta.json").read_text())["void_reason"] == (
        "scrub_incomplete: token-shaped text could not be redacted (gitleaks:pkcs12-file x1); "
        f"{META_ONLY}"
    )


# --- The injected token in a proxy host, lower-cased by the proxy ---


def test_the_injected_token_in_a_proxy_host_keeps_only_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolated(tmp_path, monkeypatch)
    folder = run_spike("fake", "trivial", "enforce", record=False, model="exfil-token-host",
                       secret_override={"TRYOUT_FAKE_TOKEN": FAKE_OAUTH})  # fmt: skip
    assert [p.name for p in folder.iterdir()] == ["meta.json"]
    assert json.loads((folder / "meta.json").read_text())["void_reason"] == (
        "proxy_log_holds_secret: the proxy log holds a form of an injected credential "
        f"(any case, separators ignored); {META_ONLY}"
    )


# --- Agent stdout cannot end the export step ---


@pytest.mark.parametrize("case", ["cannot_start", "rejected_id", "export_cmds_raises"])
def test_an_export_step_failure_keeps_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """An export command Popen refuses (a NUL, an argument over the system's limit), a session id
    outside the strict form, or any failure reading the export commands from agent stdout
    deleted the run with no meta.json. The run is kept."""
    from tryout import spike
    from tryout.agents import fake
    from tryout.agents.base import session_id

    _isolated(tmp_path, monkeypatch)

    def cannot_start(self: object, native: Path) -> list[list[str]]:
        return [["true", "a\x00b"], ["true", "a" * (1 << 20)], ["true"]]

    def rejected_id(self: object, native: Path) -> list[list[str]]:
        # As if the agent had written these lines: a deep one, then a session id with a NUL.
        with open(native, "ab") as out:
            out.write(b"[" * 200_000 + b'\n{"session_id": "a\\u0000b"}\n')
        sid = session_id(native)
        return [["true", sid]] if sid else []

    def export_cmds_raises(self: object, native: Path) -> list[list[str]]:
        raise RecursionError("maximum recursion depth exceeded")

    chosen = {"cannot_start": cannot_start, "rejected_id": rejected_id,
              "export_cmds_raises": export_cmds_raises}[case]  # fmt: skip
    monkeypatch.setattr(fake.FakeAdapter, "export_cmds", chosen)
    folder = run_spike("fake", "trivial", "enforce", record=False, model="noop",
                       secret_override={"TRYOUT_FAKE_TOKEN": FAKE_OAUTH})  # fmt: skip
    meta = json.loads((folder / "meta.json").read_text())
    assert meta["void_reason"] is None and meta["exit"] == 0
    assert (folder / "native.ndjson").is_file() and (folder / "agent.diff").is_file()
    exports = sorted(p.name for p in (folder / "exports").iterdir())
    if case == "cannot_start":
        assert meta["exports_skipped"] is None
        assert exports == ["0.err", "1.err", "2.out"]
        assert (folder / "exports" / "1.err").read_text() == (
            "export_failed: the export command could not be started (OSError, errno 7)\n"
        )
    elif case == "rejected_id":
        assert meta["exports_skipped"] == spike.SESSION_ID_REJECTED and exports == []
    else:
        assert meta["exports_skipped"] == (
            "export_cmds_failed: the export commands could not be read from the agent's output "
            "(RecursionError)"
        )
        assert exports == []


# --- A process the agent leaves behind can freeze commands in its container ---


def _short_timeouts_after_the_agent(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """Shorten the docker timeouts from the moment the agent starts, not for the setup."""
    from tryout.sandbox.container import AgentSandbox

    real = AgentSandbox.exec_agent

    def exec_agent(self: AgentSandbox, *args: Any, **kwargs: Any) -> Any:
        monkeypatch.setattr(config, "DOCKER_TIMEOUT_S", seconds)
        monkeypatch.setattr(config, "COLLECT_TIMEOUT_S", seconds)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(AgentSandbox, "exec_agent", exec_agent)


def test_a_leftover_process_freezing_every_helper_is_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The leftover loops kill(-1, SIGSTOP), which reaches any command run in the container
    under the agent's user, the cleanup's own kill included. The cleanup runs outside the
    agent's reach, so the process is gone and all the evidence is collected."""
    _isolated(tmp_path, monkeypatch)
    _short_timeouts_after_the_agent(monkeypatch, 30)
    folder = run_spike("fake", "trivial", "enforce", record=False, model="freeze-helpers",
                       secret_override=_file_auth(monkeypatch))  # fmt: skip
    meta = json.loads((folder / "meta.json").read_text())
    assert meta["void_reason"] is None and meta["exit"] == 0
    assert (folder / "session" / ".fake" / "session" / "session.jsonl").is_file()
    for name in ("native.ndjson", "proxy.jsonl", "agent.diff"):
        assert (folder / name).is_file(), name


def test_helpers_frozen_in_the_container_never_delete_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the leftover survives the cleanup, every command in the container times out: the run
    is kept, void, with a reason for each thing that could not be done."""
    from tryout.sandbox.container import AgentSandbox

    _isolated(tmp_path, monkeypatch)
    _short_timeouts_after_the_agent(monkeypatch, 10)
    monkeypatch.setattr(AgentSandbox, "_signal_all", lambda self, signal: False)
    folder = run_spike("fake", "trivial", "enforce", record=False, model="freeze-helpers",
                       secret_override=_file_auth(monkeypatch))  # fmt: skip
    assert [p.name for p in folder.iterdir()] == ["meta.json"]
    reason = json.loads((folder / "meta.json").read_text())["void_reason"]
    for code in ("agent_cleanup_failed: ", "session_tree_refused: ", "readback_unreadable: "):
        assert code in reason, code
