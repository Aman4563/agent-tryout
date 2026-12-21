import subprocess
from typing import Any

import pytest

from tryout.sandbox import container, docker
from tryout.sandbox.container import AgentSandbox


def _box() -> AgentSandbox:
    return AgentSandbox(
        run_id="unit-1",
        image="img",
        cli_path=None,
        cli_mount="/opt/cli/x",
        volume="vol",
        allow=frozenset(),
        egress_mode="enforce",
        egress="connect",
        env={},
        secret_env={"TOKEN_ENV": "value"},
    )


def test_failed_start_removes_the_containers(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(list(args))
        if args[:2] == ["run", "-d"] and "agent-unit-1" in args:
            raise subprocess.CalledProcessError(125, args)
        if args[:1] == ["logs"]:
            return subprocess.CompletedProcess(args, 0, b"", b"egress listening\n")
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(docker, "run", fake_run)
    monkeypatch.setattr(container, "egress_image", lambda: "egress:x")
    monkeypatch.setattr(docker, "network_create_internal", lambda name, labels: None)
    removed: list[str] = []
    monkeypatch.setattr(docker, "network_rm", lambda name: removed.append(name))
    with pytest.raises(subprocess.CalledProcessError):
        _box().start()
    assert ["rm", "-f", "agent-unit-1", "egress-unit-1"] in calls
    assert removed == ["tryout-int-unit-1"]


def test_internal_network_gets_no_host_address(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(list(args))
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(docker, "run", fake_run)
    docker.network_create_internal("tryout-int-x", labels={"tryout.run": "x"})
    argv = calls[0]
    assert argv[:3] == ["network", "create", "--internal"]
    # No IPv4 address on the host side of the bridge: a Linux host's services (sshd, the
    # docker API) stay unreachable through the network's would-be gateway.
    assert "com.docker.network.bridge.inhibit_ipv4=true" in argv
    assert argv[argv.index("com.docker.network.bridge.inhibit_ipv4=true") - 1] == "-o"
