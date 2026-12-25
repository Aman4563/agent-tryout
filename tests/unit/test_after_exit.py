"""Every docker call between the agent's exit and meta.json may stall or fail: the run is kept
and void with the reason, never deleted. The docker CLI is faked; the sandbox code is real."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tarfile
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tests.unit.tokens import FAKE_CF_ACCOUNT, FAKE_OAUTH, fake_account_blob, fake_cf_token
from tryout import config, spike
from tryout.agents import fake, pins
from tryout.agents.base import RawArtifacts
from tryout.sandbox import allowance, collect, container, docker, toy
from tryout.sandbox.relay import RelayEntry
from tryout.secrets import cloudflare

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
        self.interrupts: Callable[[list[str]], bool] = lambda args: False
        self.look = b"file\n"
        self.credential = fake_account_blob()
        # Names still listed after the final removal, by the first word of the listing call.
        self.remaining = {"ps": b"", "network": b"", "volume": b""}
        self.proxy_exit = b"0\n"
        self.relay_log = b""
        self.stderr = b"Error response from daemon: container is not running"

    def run(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        self.calls.append(list(args))
        if self.agent_ran and self.interrupts(args):
            raise KeyboardInterrupt
        if self.agent_ran and self.stalls(args):
            raise subprocess.TimeoutExpired(["docker", *args], 1)
        if self.agent_ran and self.fails(args):
            return subprocess.CompletedProcess(args, 1, b"", self.stderr)
        out = b""
        if _is_kill(args):
            out = b"stopped\n"
        elif _is_look(args):
            out = self.look
        elif args[0] == "wait":
            out = self.proxy_exit
        elif "--format" in args:
            out = self.remaining[args[0]]
        return subprocess.CompletedProcess(args, 0, out, b"")

    def stream(
        self, argv: list[str], dest: Path, *, max_bytes: int, timeout_s: float,
        keep_partial: bool = False,
    ) -> Path:  # fmt: skip
        args = argv[1:]
        self.calls.append(args)
        if self.agent_ran and self.interrupts(args):
            raise KeyboardInterrupt
        if self.agent_ran and (self.stalls(args) or self.fails(args)):
            raise collect.CollectError("collecting docker output timed out after 1 s")
        if "cat" in args:
            dest.write_bytes(self.credential)
        elif args[0] == "logs" and args[1].startswith("relay-"):
            dest.write_bytes(self.relay_log)
        else:
            dest.write_bytes(_empty_tar() if "tar" in args else b"")
        return dest


@pytest.fixture
def engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    engine = FakeDocker()
    # The agent itself: exec_agent starts the docker CLI, here a script that exits 0.
    folder = tmp_path / "bin"
    folder.mkdir()
    (folder / "docker").write_text(
        f"#!/bin/sh\necho \"$@\" > '{tmp_path}/agent-argv'\necho '{{\"t\": 1}}'\n"
    )
    (folder / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(config, "STAGING", tmp_path / "staging")
    monkeypatch.setattr(config, "CACHE", tmp_path / "cache")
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
    "sandbox_not_removed: the agent container could not be removed, so the workspace and the "
    "proxy log may have changed while they were collected"
)
NOT_STOPPED = (
    "proxy_not_stopped: the proxy did not stop cleanly, so connections may be missing from its log"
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
        (lambda args: args[0] == "stop", NOT_STOPPED, True),
        (lambda args: args[0] == "wait", NOT_STOPPED, True),
        (lambda args: args[0] == "exec" and "tar" in args, SESSION, False),
        (lambda args: args[:2] == ["rm", "-f"], REMOVED, True),
        (lambda args: args[:2] == ["network", "rm"], None, True),
        (_is_final_tar, TREE, True),
        # The collector that failed is then removed: a stall there must not replace its error.
        (lambda args: _is_final_tar(args) or "collect-" in args[-1], TREE, True),
    ],
    ids=[
        "kill",
        "look",
        "cat",
        "logs",
        "stop",
        "wait",
        "session",
        "rm",
        "network-rm",
        "tree",
        "tree-and-rm",
    ],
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


@pytest.mark.parametrize(
    ("which", "reason", "kept"),
    [
        (
            _is_final_tar,
            f"workspace_too_large: the final workspace was over {config.MAX_TAR_BYTES} bytes and "
            "is not kept",
            True,
        ),
        (lambda args: args[0] == "exec" and "tar" in args,
         SESSION.replace("collect_failed", "output_capped"), False),
    ],
    ids=["workspace", "session"],
)  # fmt: skip
def test_what_the_agent_made_too_large_is_told_from_what_could_not_be_read(
    engine: FakeDocker, monkeypatch: pytest.MonkeyPatch,
    which: Callable[[list[str]], bool], reason: str, kept: bool,
) -> None:  # fmt: skip
    """The first is a limit that the agent ran into, the second a fault of ours."""

    def stream(argv: list[str], dest: Path, *, max_bytes: int, **rest: Any) -> Path:
        if engine.agent_ran and which(argv[1:]):
            raise collect.OutputCapped("went over its cap", "stdout", max_bytes)
        return engine.stream(argv, dest, max_bytes=max_bytes, **rest)

    monkeypatch.setattr(collect, "stream_to_file", stream)
    folder, meta = _run()
    assert meta["void_reason"] == reason
    assert (folder / "native.ndjson").is_file() is kept
    assert not (folder / "agent.diff").exists()


def test_a_workspace_that_cannot_be_packed_is_what_the_agent_left(
    engine: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    def stream(argv: list[str], dest: Path, **rest: Any) -> Path:
        if engine.agent_ran and _is_final_tar(argv[1:]):
            raise collect.CollectError("collecting docker output exit 2: tar: no", 2)
        return engine.stream(argv, dest, **rest)

    monkeypatch.setattr(collect, "stream_to_file", stream)
    folder, meta = _run()
    assert meta["void_reason"] == "tree_refused: a collected tree was refused (not_packed)"
    assert (folder / "native.ndjson").is_file() and not (folder / "agent.diff").exists()


def test_everything_stalling_at_once_keeps_the_run_with_every_reason(
    engine: FakeDocker, capsys: pytest.CaptureFixture[str]
) -> None:
    engine.stalls = lambda args: True
    folder, meta = _run()
    assert [p.name for p in folder.iterdir()] == ["meta.json"]
    assert meta["void_reason"] == "; ".join(
        [CLEANUP, REMOVED, NOT_STOPPED, PROXY, SESSION, UNREADABLE]
    )
    warning = capsys.readouterr().err
    assert "could not remove everything" in warning and folder.name in warning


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


def test_every_command_in_the_agent_container_runs_as_the_agent(
    engine: FakeDocker, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The container's own user is PID 1's, which the agent must not share."""
    monkeypatch.setattr(fake.FakeAdapter, "export_cmds", lambda self, native: [["cli", "x"]])
    monkeypatch.setattr(fake.FakeAdapter, "prompt_via", "file")
    _run()
    execs = [args for args in engine.calls if args[0] == "exec"]
    execs.append((tmp_path / "agent-argv").read_text().split())
    assert len(execs) == 7, "credential, prompt, export, session, look, cat and the agent"
    for args in execs:
        assert args[:3] == ["exec", "--user", "1000:1000"], args
        # The container's own directory is PID 1's (/): a command that is not given only
        # absolute paths must name the workspace.
        if "cli" in args or "--mode" in args:
            assert args[args.index("-w") + 1] == "/workspace", args


@pytest.mark.parametrize("how", ["absent", "empty", "blank"])
def test_a_written_credential_file_that_is_gone_keeps_only_meta(
    engine: FakeDocker, how: str
) -> None:
    """The harness wrote it, so the agent removed it: what it held last is not known, and
    could not be redacted."""
    if how == "absent":
        engine.look = b"absent\n"
    engine.credential = b"" if how == "empty" else b" \n"
    folder, meta = _run()
    assert [p.name for p in folder.iterdir()] == ["meta.json"]
    assert meta["void_reason"] == (
        "readback_missing: the credential file written before the run was absent or empty "
        f"after it; {META_ONLY}"
    )


def test_the_proxy_log_is_read_once_the_agent_is_gone_and_the_proxy_stopped(
    engine: FakeDocker,
) -> None:
    """Nothing can reach the proxy any more, and stopping it makes it log the connections
    still open, so its log is read last."""
    _run()
    steps = [
        args
        for args in engine.calls
        if args[:2] == ["rm", "-f"] or args[0] in ("stop", "wait", "logs")
    ]
    assert steps[0][2:] == [a for a in steps[0] if a.startswith("agent-")]
    assert [args[0] for args in steps[1:4]] == ["stop", "wait", "logs"]
    assert any(name.startswith("egress-") for name in steps[4])


@pytest.mark.parametrize("error", [OSError("no docker"), RuntimeError("anything")])
def test_the_last_stop_never_raises_after_a_finished_run(
    engine: FakeDocker, monkeypatch: pytest.MonkeyPatch, error: Exception,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    def broken(self: container.AgentSandbox) -> None:
        if list(config.STAGING.glob("*/meta.json")):
            raise error

    monkeypatch.setattr(container.AgentSandbox, "stop", broken)
    folder, meta = _run()
    assert meta["void_reason"] is None
    assert folder.name in capsys.readouterr().err
    assert any(args[0] == "ps" for args in engine.calls), "the removal by label still runs"


def test_stop_does_not_raise_when_docker_cannot_start(
    engine: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = engine.run

    def no_docker(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        if engine.agent_ran and args[0] in ("rm", "network"):
            raise FileNotFoundError("docker")
        return real(args, **kwargs)

    monkeypatch.setattr(docker, "run", no_docker)
    folder, meta = _run()
    assert meta["void_reason"] == REMOVED and (folder / "native.ndjson").is_file()


@pytest.mark.parametrize("removal", ["works", "stalls"])
def test_containers_left_after_the_final_cleanup_are_named(
    engine: FakeDocker, capsys: pytest.CaptureFixture[str], removal: str
) -> None:
    """docker rm can fail with no error raised; a container left holds the run's credentials."""
    engine.remaining["ps"] = b"agent-x\negress-x\n"
    if removal == "stalls":
        engine.stalls = lambda args: args[0] in ("rm", "network", "volume")
    folder, _ = _run()
    warning = capsys.readouterr().err
    assert "container agent-x, container egress-x" in warning and folder.name in warning
    assert "credentials" in warning


def test_a_clean_final_cleanup_prints_nothing(
    engine: FakeDocker, capsys: pytest.CaptureFixture[str]
) -> None:
    _run()
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("at", ["session", "look", "rm", "logs", "tree", "redaction", "meta"])
def test_ctrl_c_while_collecting_leaves_a_void_record(
    engine: FakeDocker, monkeypatch: pytest.MonkeyPatch, at: str
) -> None:
    def interrupt(*args: object, **kwargs: object) -> None:
        raise KeyboardInterrupt

    calls: dict[str, Callable[[list[str]], bool]] = {
        "session": lambda args: args[0] == "exec" and "tar" in args,
        "look": _is_look,
        "rm": lambda args: args[0] == "rm" and args[2].startswith("agent-"),
        "logs": _is_logs,
        "tree": _is_final_tar,
    }
    if at in calls:
        fired: list[bool] = []

        def once(args: list[str]) -> bool:
            hit = not fired and calls[at](args)
            fired.extend([True] * hit)
            return hit

        engine.interrupts = once
    elif at == "redaction":
        monkeypatch.setattr(spike, "_redact_and_scan", interrupt)
    else:
        real, tried = spike._write_meta, []

        def first_write(staging: Path, meta: dict[str, object]) -> None:
            tried.append(True)
            if len(tried) == 1:
                raise KeyboardInterrupt
            real(staging, meta)

        monkeypatch.setattr(spike, "_write_meta", first_write)
    with pytest.raises(KeyboardInterrupt):
        _run()
    (folder,) = config.STAGING.iterdir()
    assert [p.name for p in folder.iterdir()] == ["meta.json"]
    meta = json.loads((folder / "meta.json").read_text())
    assert meta["void_reason"] == (
        f"interrupted: collecting the run was interrupted before it finished; {META_ONLY}"
    )
    assert meta["exit"] == 0
    assert any(args[0] == "ps" for args in engine.calls), "the sandbox is still removed"


@pytest.mark.parametrize("how", ["stalls", "fails"])
@pytest.mark.parametrize(("kind", "name"), [("network", "tryout-int-x"), ("volume", "tryout-ws-x")])
def test_a_network_or_volume_left_after_the_final_cleanup_is_named(
    engine: FakeDocker, capsys: pytest.CaptureFixture[str], kind: str, name: str, how: str
) -> None:
    """A workspace volume left behind may hold output that was never redacted."""
    engine.remaining[kind] = name.encode() + b"\n"
    setattr(engine, how, lambda args: args[:2] == [kind, "rm"])
    folder, _ = _run()
    warning = capsys.readouterr().err
    assert f"{kind} {name}" in warning and folder.name in warning
    assert "unredacted" in warning


@pytest.mark.parametrize("kind", ["ps", "network", "volume"])
def test_a_final_listing_that_stalls_is_a_warning_and_does_not_hide_the_others(
    engine: FakeDocker, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    engine.remaining = {key: f"{key}-left\n".encode() for key in engine.remaining}
    engine.stalls = lambda args: args[0] == kind and "--format" in args
    _run()
    warning = capsys.readouterr().err
    assert "could not be listed (TimeoutExpired)" in warning
    assert [f"{key}-left" in warning for key in engine.remaining] == [
        key != kind for key in engine.remaining
    ]


@pytest.mark.parametrize("code", [b"137\n", b"1\n", b""])
def test_a_proxy_that_did_not_stop_cleanly_voids_the_run(engine: FakeDocker, code: bytes) -> None:
    """Killed (docker stop's last resort, or out of memory), it logged no open connection."""
    engine.proxy_exit = code
    folder, meta = _run()
    assert meta["void_reason"] == NOT_STOPPED and (folder / "proxy.jsonl").is_file()


def test_a_credential_file_the_harness_did_not_write_may_be_absent(
    engine: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A CLI that takes its token from the environment may still name a file it could write."""
    decision = fake.FakeAdapter.decision

    def env_auth(self: fake.FakeAdapter) -> Any:
        d = decision(self)
        update = {"kind": "env", "env_name": fake.TOKEN_ENV}
        return d.model_copy(update={"auth": d.auth.model_copy(update=update)})

    monkeypatch.setattr(fake.FakeAdapter, "decision", env_auth)
    engine.look = b"absent\n"
    folder = spike.run_spike("fake", "trivial", "enforce", record=False, model="noop",
                             secret_override={fake.TOKEN_ENV: FAKE_OAUTH})  # fmt: skip
    assert json.loads((folder / "meta.json").read_text())["void_reason"] is None
    assert any(_is_look(args) for args in engine.calls), "still read back"


# --- A run whose model is reached through the relay ---


CREDENTIAL_PAIR = cloudflare.Credential(FAKE_CF_ACCOUNT, fake_cf_token())


def _relay_log(*outcomes: str, end: bool = True, by_itself: bool = False) -> bytes:
    """One request for each outcome, of 1,000 input and 10 output tokens."""
    entries = [
        RelayEntry("t", outcome, input_tokens=1000, output_tokens=10, counts="provider")  # type: ignore[arg-type]
        for outcome in outcomes
    ]
    text = "".join(json.dumps(vars(entry)) + "\n" for entry in entries)
    last = {"event": "end", "logged": len(entries), "unlogged": 0, "by_itself": by_itself}
    return (text + (json.dumps(last) + "\n") * end).encode()


@pytest.fixture
def relayed(
    engine: FakeDocker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[FakeDocker]:
    monkeypatch.setattr(config, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(pins, "fetch", lambda name: tmp_path / name)
    monkeypatch.setattr(cloudflare, "load", lambda: CREDENTIAL_PAIR)
    engine.relay_log = _relay_log("answered", "answered").replace(
        b'"held_ms": 0', b'"held_ms": 500', 1
    )
    yield engine


def _run_relayed() -> tuple[Path, dict[str, Any]]:
    folder = spike.run_spike("opencode", "trivial", "enforce", record=False)
    meta: dict[str, Any] = json.loads((folder / "meta.json").read_text())
    return folder, meta


def _left() -> int:
    return round(allowance.left())


def test_a_run_keeps_the_log_of_its_relay_and_says_what_it_used(relayed: FakeDocker) -> None:
    folder, meta = _run_relayed()
    assert meta["void_reason"] is None
    assert list((config.CACHE / "runs").iterdir()) == [], "nothing to look for later"
    assert (folder / "relay.jsonl").read_bytes() == relayed.relay_log
    assert meta["relay"] == {
        "requests": 2, "unlogged": 0, "input_tokens": 2000, "output_tokens": 20, "estimated": 0,
        "held_ms": 500, "ended_by": None,
    }  # fmt: skip
    assert meta["model"] == "@cf/zai-org/glm-4.7-flash"
    assert _left() == round(10_000 - 11 - 0.728)


def test_the_relay_is_stopped_as_soon_as_the_agent_has_exited(relayed: FakeDocker) -> None:
    folder, _ = _run_relayed()
    relay = f"relay-{folder.name}"
    after = relayed.calls[next(i for i, args in enumerate(relayed.calls) if _is_kill(args)) + 1 :]
    assert after[:3] == [["stop", "-t", "10", relay], ["wait", relay], ["logs", relay]]
    assert any(args[0] == "exec" for args in after), "the agent's files are read only then"
    assert any(args[:2] == ["rm", "-f"] and relay in args for args in after)


def test_an_agent_that_is_slow_to_collect_does_not_look_like_a_fault_of_the_relay(
    relayed: FakeDocker,
) -> None:
    """The relay ends by itself soon after the run's time is over. An agent that used all of it
    and made its files slow to read would else get a run that does not count."""

    def the_relay_ends_meanwhile(args: list[str]) -> bool:
        if args[0] == "exec":
            relayed.relay_log = _relay_log("answered", by_itself=True)
        return False

    relayed.stalls = the_relay_ends_meanwhile
    _, meta = _run_relayed()
    assert meta["void_reason"] is None and meta["relay"]["requests"] == 2


def test_a_run_whose_relay_reached_the_end_of_its_time_is_void(relayed: FakeDocker) -> None:
    """The agent lost its model in the middle, as after a long sleep of the computer."""
    relayed.relay_log = _relay_log("answered", by_itself=True)
    _, meta = _run_relayed()
    assert meta["void_reason"].startswith("relay_ended: ")
    assert meta["relay"] is not None, "the log is whole"


def test_a_run_that_was_removed_leaves_nothing_to_look_for(engine: FakeDocker) -> None:
    _run()
    assert list((config.CACHE / "runs").iterdir()) == []


def test_what_could_not_be_removed_is_looked_for_again(engine: FakeDocker) -> None:
    engine.remaining["ps"] = b"agent-still-here\n"
    folder, _ = _run()
    assert [path.name for path in (config.CACHE / "runs").iterdir()] == [f"{folder.name}.lock"]


INCOMPLETE = (
    "relay_log_incomplete: the relay did not stop cleanly or a line of its log is damaged, so "
    "requests may be missing from it"
)


@pytest.mark.parametrize(
    ("log", "exit_code", "reason"),
    [
        (_relay_log("answered", end=False), b"137\n", INCOMPLETE),
        (_relay_log("answered", end=False), b"0\n", INCOMPLETE),
        (b"", b"0\n", INCOMPLETE),
        (b"not a line of the relay\n", b"0\n", INCOMPLETE),
    ],
)
def test_a_run_without_the_whole_log_of_its_relay_is_void(
    relayed: FakeDocker, log: bytes, exit_code: bytes, reason: str
) -> None:
    relayed.relay_log = log
    relayed.proxy_exit = exit_code
    folder, meta = _run_relayed()
    assert meta["void_reason"].endswith(reason)
    assert (folder / "native.ndjson").is_file(), "the evidence is kept"
    assert meta["relay"] is None
    assert _left() == round(10_000 - 4_998.6), "what it used is not known, so its booking stands"


def test_a_log_of_the_relay_that_cannot_be_read_voids_the_run(relayed: FakeDocker) -> None:
    relayed.fails = lambda args: args[0] == "logs" and args[1].startswith("relay-")
    _, meta = _run_relayed()
    assert meta["void_reason"] == INCOMPLETE and meta["relay"] is None


def test_a_run_that_does_not_start_gives_its_booking_back(
    relayed: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(self: container.AgentSandbox) -> None:
        assert _left() == round(10_000 - 4_998.6)
        raise RuntimeError("no containers today")

    monkeypatch.setattr(container.AgentSandbox, "start", broken)
    with pytest.raises(spike.SpikeError, match="no containers today"):
        _run_relayed()
    assert _left() == 10_000


def test_no_run_starts_without_room_in_the_day(relayed: FakeDocker) -> None:
    from tryout.agents.opencode import LIMITS

    allowance.book("another", LIMITS["large"])
    with pytest.raises(spike.SpikeError, match=r"no room for this run until .* 00:00 UTC"):
        _run_relayed()
    assert not relayed.agent_ran and relayed.calls == []


def test_a_missing_key_names_the_command_that_stores_one(
    relayed: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing() -> cloudflare.Credential:
        raise KeyError(cloudflare.NAME)

    monkeypatch.setattr(cloudflare, "load", missing)
    with pytest.raises(spike.SpikeError, match="uv run tryout secrets cloudflare"):
        _run_relayed()
    assert not relayed.agent_ran and _left() == 10_000


def test_the_credential_of_the_relay_is_redacted_like_any_other(
    relayed: FakeDocker, tmp_path: Path
) -> None:
    """The agent never has it. Should it get out all the same, it is not kept."""
    script = tmp_path / "bin" / "docker"
    said = json.dumps({"t": 1, "a": CREDENTIAL_PAIR.account_id, "b": CREDENTIAL_PAIR.api_token})
    script.write_text(f"#!/bin/sh\necho '{said}'\n")
    folder, _ = _run_relayed()
    kept = b"".join(path.read_bytes() for path in folder.rglob("*") if path.is_file())
    assert b"[REDACTED:" in (folder / "native.ndjson").read_bytes()
    for value in (CREDENTIAL_PAIR.account_id, CREDENTIAL_PAIR.api_token):
        assert value.encode() not in kept


def test_the_relay_of_a_run_outlasts_the_agent_by_five_minutes(
    relayed: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[int] = []
    monkeypatch.setattr(
        container.AgentSandbox, "start", lambda box: seen.append(box.relay.time_limit_s)
    )
    _run_relayed()
    assert seen == [spike.AGENT_TIMEOUT_S]


def test_no_other_model_is_booked_at_the_price_of_this_one(relayed: FakeDocker) -> None:
    with pytest.raises(spike.SpikeError, match=r"only @cf/zai-org/glm-4\.7-flash"):
        spike.run_spike(
            "opencode", "trivial", "enforce", record=False,
            model="@cf/meta/llama-3.3-70b-instruct-fp8-fast",
        )  # fmt: skip
    assert _left() == 10_000 and relayed.calls == []


@pytest.mark.parametrize("call", [_is_kill, _is_final_tar], ids=["at once", "while collecting"])
def test_ctrl_c_once_the_agent_has_started_keeps_the_booking(
    relayed: FakeDocker, call: Callable[[list[str]], bool]
) -> None:
    """What the agent used is not known until its relay's log is read."""
    pressed: list[list[str]] = []

    def once(args: list[str]) -> bool:
        if call(args) and not pressed:
            pressed.append(args)
            return True
        return False

    relayed.interrupts = once
    with pytest.raises(KeyboardInterrupt):
        _run_relayed()
    assert _left() == 10_000 - 4_999


def test_a_run_outside_the_main_thread_still_cleans_up(engine: FakeDocker) -> None:
    """Signals can only be set in the main thread, where a campaign's runs may not be."""
    with ThreadPoolExecutor(1) as pool:
        meta = pool.submit(_run).result()[1]
    assert meta["void_reason"] is None
    assert ["rm", "-f"] in [args[:2] for args in engine.calls]


# --- An agent that was stopped for the disk ---


def _stopped(monkeypatch: pytest.MonkeyPatch, **changes: Any) -> None:
    real = container.AgentSandbox.exec_agent

    def exec_agent(self: container.AgentSandbox, *args: Any, **kwargs: Any) -> Any:
        return replace(real(self, *args, **kwargs), **changes)

    monkeypatch.setattr(container.AgentSandbox, "exec_agent", exec_agent)


def test_a_workspace_over_its_cap_is_not_kept_and_goes_before_anything_is_written(
    engine: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stopped(monkeypatch, capped="workspace")
    before: list[list[str]] = []
    real = spike._conclude

    def conclude(*args: Any, **kwargs: Any) -> None:
        before.extend(engine.calls)
        real(*args, **kwargs)

    monkeypatch.setattr(spike, "_conclude", conclude)
    folder, meta = _run()
    assert meta["capped"] == "workspace"
    assert meta["void_reason"] == (
        "workspace_over_cap: the workspace held more than 2 GiB or 200,000 files while the agent "
        "worked, so the agent was stopped, and its change is not kept"
    )
    assert (folder / "native.ndjson").is_file() and not (folder / "agent.diff").exists()
    name = folder.name
    agent, volume = (
        before.index(["rm", "-f", f"agent-{name}"]),
        before.index(["volume", "rm", "-f", f"tryout-ws-{name}"]),
    )
    assert agent < volume, "a volume in use cannot be removed"
    assert sum(map(_is_final_tar, engine.calls)) == 1, "only the one from before the agent"


def test_a_volume_that_cannot_be_removed_yet_changes_nothing(
    engine: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stopped(monkeypatch, capped="workspace")
    engine.stalls = lambda args: args[:2] == ["volume", "rm"]
    folder, meta = _run()
    assert meta["void_reason"].startswith("workspace_over_cap: ")
    assert "; " not in meta["void_reason"] and (folder / "native.ndjson").is_file()


def test_an_output_that_could_not_be_saved_is_told(
    engine: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stopped(monkeypatch, unwritten=True, disk_full=True)
    folder, meta = _run()
    assert meta["void_reason"] == (
        "output_not_saved: the agent's output could not be written to this computer's disk, so "
        "the agent was stopped"
    )
    assert meta["unwritten"] is meta["disk_full"] is True and meta["capped"] is None
    assert RawArtifacts.of(folder).stopped, "its log may end in the middle of a line"


def test_the_disk_takes_the_agents_output_without_a_buffer(
    engine: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What a buffer still holds fails to be written only when the file is closed, which was an
    error in the middle of the run instead of a run with its reason."""
    given: list[Any] = []
    real = container.AgentSandbox.exec_agent

    def exec_agent(self: container.AgentSandbox, *args: Any, **kwargs: Any) -> Any:
        given.extend(args[1:3])
        return real(self, *args, **kwargs)

    monkeypatch.setattr(container.AgentSandbox, "exec_agent", exec_agent)
    folder, _ = _run()
    assert len(given) == 2 and all(isinstance(sink, io.RawIOBase) for sink in given)
    assert (folder / "native.ndjson").stat().st_size > 0
