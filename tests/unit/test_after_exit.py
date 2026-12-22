"""Every docker call between the agent's exit and meta.json may stall or fail: the run is kept
and void with the reason, never deleted. The docker CLI is faked; the sandbox code is real."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tarfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests.unit.tokens import fake_account_blob
from tryout import config, spike
from tryout.agents import fake
from tryout.sandbox import collect, container, docker, toy

META_ONLY = "the evidence is deleted, only meta.json is kept"
CREDENTIAL = ".fake/credentials.json"
_REAL_STREAM = collect.stream_to_file  # before any test replaces it


def _is_kill(args: list[str]) -> bool:
    return args[0] == "run" and "--pid" in args


def _is_look(args: list[str]) -> bool:
    return args[0] == "exec" and spike._LOOK_SCRIPT in args


def _is_logs(args: list[str]) -> bool:
    return args[0] == "logs"


def _is_final_tar(args: list[str]) -> bool:
    return args[0] == "run" and "tar" in args


def _empty_tar() -> bytes:
    buf = io.BytesIO()
    tarfile.open(fileobj=buf, mode="w").close()
    return buf.getvalue()


class FakeDocker:
    """Answers each docker call as a healthy engine would, unless ``stalls`` or
    ``fails`` says otherwise once the agent has started (``agent_ran``)."""

    def __init__(self) -> None:
        self.agent_ran = False
        self.calls: list[list[str]] = []
        self.stalls: Callable[[list[str]], bool] = lambda args: False
        self.fails: Callable[[list[str]], bool] = lambda args: False
        self.stderr = b"Error response from daemon: container is not running"

    def run(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        self.calls.append(list(args))
        if self.agent_ran and self.stalls(args):
            raise subprocess.TimeoutExpired(["docker", *args], 1)
        if self.agent_ran and self.fails(args):
            return subprocess.CompletedProcess(args, 1, b"", self.stderr)
        out = b""
        if _is_kill(args):
            out = b"stopped\n"
        elif _is_look(args):
            out = b"file\n"
        return subprocess.CompletedProcess(args, 0, out, b"")

    def stream(
        self, argv: list[str], dest: Path, *, max_bytes: int, timeout_s: float,
        keep_partial: bool = False,
    ) -> Path:  # fmt: skip
        args = argv[1:]
        self.calls.append(args)
        if self.agent_ran and (self.stalls(args) or self.fails(args)):
            raise collect.CollectError("collecting docker output timed out after 1 s")
        if "cat" in args:
            dest.write_bytes(fake_account_blob())
        else:
            dest.write_bytes(_empty_tar() if "tar" in args else b"")
        return dest


@pytest.fixture
def engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    engine = FakeDocker()
    # The agent itself: exec_agent starts the docker CLI, here a script that exits 0.
    folder = tmp_path / "bin"
    folder.mkdir()
    (folder / "docker").write_text("#!/bin/sh\necho '{\"t\": 1}'\n")
    (folder / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(config, "STAGING", tmp_path / "staging")
    monkeypatch.setattr(docker, "run", engine.run)
    monkeypatch.setattr(collect, "stream_to_file", engine.stream)
    monkeypatch.setattr(container, "egress_image", lambda: "egress:x")
    monkeypatch.setattr(container.AgentSandbox, "start", lambda self: None)
    monkeypatch.setattr(toy, "toy_image", lambda: "toy:x")
    monkeypatch.setattr(toy, "toy_mirror", lambda: "0" * 40)
    monkeypatch.setattr(spike, "populate", lambda *args: None)
    real_exec, real_decision = container.AgentSandbox.exec_agent, fake.FakeAdapter.decision

    def exec_agent(self: container.AgentSandbox, *args: Any, **kwargs: Any) -> Any:
        engine.agent_ran = True
        return real_exec(self, *args, **kwargs)

    def decision(self: fake.FakeAdapter) -> Any:
        d = real_decision(self)
        update = {"kind": "file", "env_name": None, "file_rel": CREDENTIAL}
        return d.model_copy(update={"auth": d.auth.model_copy(update=update)})

    monkeypatch.setattr(container.AgentSandbox, "exec_agent", exec_agent)
    monkeypatch.setattr(fake.FakeAdapter, "decision", decision)
    return engine


def _run() -> tuple[Path, dict[str, Any]]:
    override = {CREDENTIAL: fake_account_blob().decode()}
    folder = spike.run_spike(
        "fake", "trivial", "enforce", record=False, model="noop", secret_override=override
    )
    meta: dict[str, Any] = json.loads((folder / "meta.json").read_text())
    return folder, meta


def test_a_healthy_engine_gives_a_run_that_is_not_void(engine: FakeDocker) -> None:
    folder, meta = _run()
    assert meta["void_reason"] is None and meta["exit"] == 0
    assert (folder / "native.ndjson").is_file() and (folder / "agent.diff").is_file()


UNREADABLE = (
    "readback_unreadable: the credential file read back after the run could not be read whole; "
    + META_ONLY
)
CLEANUP = (
    "agent_cleanup_failed: stopping every agent process could not be confirmed, so the "
    f"credential file could still change after it was read; {META_ONLY}"
)
PROXY = f"proxy_log_unreadable: the proxy log could not be read (CollectError); {META_ONLY}"
SESSION = (
    "session_tree_refused: the session files could not be collected safely (collect_failed); "
    + META_ONLY
)
REMOVED = (
    "sandbox_not_removed: the agent container could not be removed, so the workspace may have "
    "changed while it was collected"
)
TREE = "tree_unreadable: the final workspace could not be collected (CollectError)"


@pytest.mark.parametrize("how", ["stalls", "fails"])
@pytest.mark.parametrize(
    ("call", "reason", "kept"),
    [
        (_is_kill, CLEANUP, False),
        (_is_look, UNREADABLE, False),
        (lambda args: "cat" in args, UNREADABLE, False),
        (_is_logs, PROXY, False),
        (lambda args: args[0] == "exec" and "tar" in args, SESSION, False),
        (lambda args: args[:2] == ["rm", "-f"], REMOVED, True),
        (lambda args: args[:2] == ["network", "rm"], None, True),
        (_is_final_tar, TREE, True),
        # The collector that failed is then removed: a stall there must not replace its error.
        (lambda args: _is_final_tar(args) or "collect-" in args[-1], TREE, True),
    ],
    ids=["kill", "look", "cat", "logs", "session", "rm", "network-rm", "tree", "tree-and-rm"],
)
def test_a_docker_call_that_stalls_or_fails_keeps_the_run(
    engine: FakeDocker,
    call: Callable[[list[str]], bool],
    reason: str | None,
    kept: bool,
    how: str,
) -> None:
    setattr(engine, how, call)
    folder, meta = _run()
    assert meta["void_reason"] == reason
    assert (folder / "native.ndjson").is_file() is kept


def test_everything_stalling_at_once_keeps_the_run_with_every_reason(
    engine: FakeDocker, capsys: pytest.CaptureFixture[str]
) -> None:
    engine.stalls = lambda args: True
    folder, meta = _run()
    assert [p.name for p in folder.iterdir()] == ["meta.json"]
    assert meta["void_reason"] == "; ".join([CLEANUP, PROXY, REMOVED, SESSION, UNREADABLE])
    warning = capsys.readouterr().err
    assert "could not remove the containers" in warning and folder.name in warning


def test_a_final_cleanup_that_fails_does_not_hide_the_run(
    engine: FakeDocker, capsys: pytest.CaptureFixture[str]
) -> None:
    """Listing the run's containers stalls after meta.json is written: the folder is still
    returned, and the warning names the run, whose containers hold its credentials."""
    engine.stalls = lambda args: args[0] == "ps"
    folder, meta = _run()
    assert meta["void_reason"] is None
    assert f"label=tryout.run={folder.name}" in capsys.readouterr().err


def test_a_failed_cleanup_with_no_credential_file_keeps_the_evidence(
    engine: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    decision = fake.FakeAdapter.decision

    def no_auth(self: fake.FakeAdapter) -> Any:
        d = decision(self)
        update = {"kind": "none", "file_rel": None}
        return d.model_copy(update={"auth": d.auth.model_copy(update=update)})

    monkeypatch.setattr(fake.FakeAdapter, "decision", no_auth)
    engine.stalls = _is_kill
    folder, meta = _run()
    assert meta["void_reason"] == (
        "agent_cleanup_failed: stopping every agent process could not be confirmed"
    )
    assert (folder / "native.ndjson").is_file()


def test_any_other_failure_while_collecting_keeps_the_run(
    engine: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object) -> None:
        raise RuntimeError("an agent-chosen name")

    monkeypatch.setattr(spike, "_exports", broken)
    folder, meta = _run()
    assert [p.name for p in folder.iterdir()] == ["meta.json"]
    assert meta["void_reason"] == (
        f"collection_failed: RuntimeError while collecting the run; {META_ONLY}"
    )


def test_what_an_export_leaves_running_is_killed_before_anything_is_collected(
    engine: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands = [["cli", "export", "1"], ["cli", "export", "2"]]
    monkeypatch.setattr(fake.FakeAdapter, "export_cmds", lambda self, native: commands)
    _run()
    steps = ["export" if "export" in args else "kill" if _is_kill(args) else "session"
             for args in engine.calls
             if "export" in args or _is_kill(args) or (args[0] == "exec" and "tar" in args)
             ]  # fmt: skip
    assert steps == ["kill", "export", "kill", "export", "kill", "session"]


def test_an_export_whose_cleanup_fails_voids_the_run(
    engine: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cleanup after the agent works and the one after its export does not."""
    monkeypatch.setattr(fake.FakeAdapter, "export_cmds", lambda self, native: [["cli", "x"]])
    kills: list[bool] = []

    def second_kill(args: list[str]) -> bool:
        kills.extend([True] * _is_kill(args))
        return _is_kill(args) and len(kills) == 2

    engine.stalls = second_kill
    assert _run()[1]["void_reason"] == CLEANUP


@pytest.mark.parametrize("stdout", [b"", b"left\n", b"signalled\n"])
def test_a_cleanup_without_its_confirmation_is_a_failure(
    monkeypatch: pytest.MonkeyPatch, engine: FakeDocker, stdout: bytes
) -> None:
    real = engine.run

    def unconfirmed(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        done = real(args, **kwargs)
        return subprocess.CompletedProcess(args, 0, stdout, b"") if _is_kill(args) else done

    monkeypatch.setattr(docker, "run", unconfirmed)
    assert _run()[1]["void_reason"] == CLEANUP


@pytest.mark.parametrize(("code", "stdout"), [(0, b""), (1, b"absent"), (3, b""), (126, b"")])
def test_a_look_that_does_not_say_absent_is_not_an_absent_file(
    monkeypatch: pytest.MonkeyPatch, code: int, stdout: bytes
) -> None:
    """docker exec exits 1 for a stopped or missing container too, so an exit code alone never
    means the credential file is gone."""
    monkeypatch.setattr(docker, "run", lambda args, **kwargs: subprocess.CompletedProcess(
        args, code, stdout, b"Error response from daemon"))  # fmt: skip
    box: Any = type("Box", (), {"agent": "a"})()
    assert spike._read_back(box, CREDENTIAL) is None


def test_an_absent_credential_file_reads_back_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(docker, "run", lambda args, **kwargs: subprocess.CompletedProcess(
        args, 0, b"absent\n", b""))  # fmt: skip
    box: Any = type("Box", (), {"agent": "a"})()
    assert spike._read_back(box, CREDENTIAL) == b""


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_the_reason_names_the_cap_that_cut_the_proxy_log(
    engine: FakeDocker, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stream: str
) -> None:
    """The proxy's stderr has a cap of its own: passing it must not be reported as the log's."""
    monkeypatch.setattr(collect, "_MAX_ERR_BYTES", 1000)
    monkeypatch.setattr(config, "MAX_PROXY_LOG_BYTES", 2000)
    redirect = " >&2" if stream == "stderr" else ""

    def stream_to_file(argv: list[str], dest: Path, **kwargs: Any) -> Path:
        if argv[1] == "logs":
            return _REAL_STREAM(["sh", "-c", f"head -c 5000 /dev/zero{redirect}"], dest, **kwargs)
        return engine.stream(argv, dest, **kwargs)

    monkeypatch.setattr(collect, "stream_to_file", stream_to_file)
    _, meta = _run()
    assert meta["proxy_log_capped"] is (stream == "stdout")
    assert (
        meta["void_reason"].split("; ")[0]
        == {
            "stdout": "proxy log went over its cap of 2000 bytes, first part kept",
            "stderr": "proxy stderr went over its cap of 1000 bytes, so the proxy log may be cut "
            "short, first part kept",
        }[stream]
    )
