import json
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tests.unit.tokens import FAKE_CF_ACCOUNT, fake_cf_token
from tryout.sandbox import container, docker
from tryout.sandbox.container import AgentSandbox, RelaySetup
from tryout.schema import TokenLimits
from tryout.secrets.cloudflare import Credential

NO_GATEWAY = json.dumps([{"IPAM": {"Config": [{"Subnet": "172.30.0.0/16"}]}}]).encode()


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
        if args[:2] == ["network", "inspect"]:
            return subprocess.CompletedProcess(args, 0, NO_GATEWAY, b"")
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


def test_start_refuses_an_internal_network_with_a_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    with_gateway = json.dumps(
        [{"IPAM": {"Config": [{"Subnet": "172.30.0.0/16", "Gateway": "172.30.0.1"}]}}]
    ).encode()

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(list(args))
        if args[:2] == ["network", "inspect"]:
            return subprocess.CompletedProcess(args, 0, with_gateway, b"")
        return subprocess.CompletedProcess(args, 0, b"", b"egress listening\n")

    monkeypatch.setattr(docker, "run", fake_run)
    monkeypatch.setattr(container, "egress_image", lambda: "egress:x")
    monkeypatch.setattr(docker, "network_create_internal", lambda name, labels: None)
    monkeypatch.setattr(docker, "network_rm", lambda name: None)
    with pytest.raises(RuntimeError, match="gateway"):
        _box().start()
    assert not any(a[:2] == ["run", "-d"] for a in calls), "no container starts"
    assert ["rm", "-f", "agent-unit-1", "egress-unit-1"] in calls


def test_both_containers_start_with_ipv6_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(list(args))
        if args[:1] == ["logs"]:
            return subprocess.CompletedProcess(args, 0, b"", b"egress listening\n")
        if args[:2] == ["network", "inspect"]:
            return subprocess.CompletedProcess(args, 0, NO_GATEWAY, b"")
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(docker, "run", fake_run)
    monkeypatch.setattr(container, "egress_image", lambda: "egress:x")
    monkeypatch.setattr(docker, "network_create_internal", lambda name, labels: None)
    monkeypatch.setattr(container.AgentSandbox, "_wait_until_listening", lambda self, name: None)
    _box().start()
    started = [a for a in calls if a[:2] == ["run", "-d"]]
    assert len(started) == 2
    for argv in started:
        assert "net.ipv6.conf.all.disable_ipv6=1" in argv, argv[:4]
        assert argv[argv.index("net.ipv6.conf.all.disable_ipv6=1") - 1] == "--sysctl"
        image = argv.index("egress:x") if "egress:x" in argv else argv.index("img")
        assert argv.index("--sysctl") < image, "a docker option, not a container argument"


def test_other_files_are_mounted_read_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls = Calls(monkeypatch)
    replace(_box(), mounts={"/usr/local/bin/rg": tmp_path / "rg"}).start()
    _, agent, _ = calls.one("run", "agent-unit-1")
    assert f"{(tmp_path / 'rg').resolve()}:/usr/local/bin/rg:ro" in agent
    assert agent.index("-w") > agent.index("-v")


# --- The relay ---


CREDENTIAL = Credential(FAKE_CF_ACCOUNT, fake_cf_token())
SETUP = RelaySetup(
    CREDENTIAL,
    "@cf/maker/model",
    TokenLimits(budget_input=7, budget_output=5, context=3, output=2),
    time_limit_s=1800,
)


class Calls:
    """The docker calls of one start, each with what it put into docker's own environment."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, fail: str = "") -> None:
        self.made: list[tuple[list[str], dict[str, str]]] = []
        self.fail = fail
        monkeypatch.setattr(docker, "run", self._run)
        monkeypatch.setattr(container, "egress_image", lambda: "egress:x")
        monkeypatch.setattr(container, "relay_image", lambda: "relay:x")

    def _run(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        self.made.append((list(args), kwargs.get("env_extra") or {}))
        if self.fail and self.fail in args and args[0] == "run":
            raise subprocess.CalledProcessError(125, args)
        out = NO_GATEWAY if args[:2] == ["network", "inspect"] else b"0"
        return subprocess.CompletedProcess(args, 0, out, b"now listening\n")

    def one(self, *words: str) -> tuple[int, list[str], dict[str, str]]:
        """The one call that holds all ``words``, with its place in the order."""
        found = [(i, a, e) for i, (a, e) in enumerate(self.made) if set(words) <= set(a)]
        assert len(found) == 1, (words, [a[:4] for _, a, _ in found])
        return found[0]


def test_the_credential_goes_to_the_relay_only(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = Calls(monkeypatch)
    replace(_box(), relay=SETUP).start()
    values = (CREDENTIAL.account_id, CREDENTIAL.api_token)
    for args, _ in calls.made:
        assert not [arg for arg in args for value in values if value in arg], "never on an argv"
    holders = [args for args, env in calls.made if set(values) & set(env.values())]
    _, relay, env = calls.one("run", "relay-unit-1")
    assert holders == [relay]
    assert env == {
        "TRYOUT_RELAY_ACCOUNT_ID": CREDENTIAL.account_id,
        "TRYOUT_RELAY_API_TOKEN": CREDENTIAL.api_token,
    }
    for name in env:
        assert relay[relay.index(name) - 1] == "-e", "the name alone: docker takes the value"
    assert "TRYOUT_RELAY_MODEL=@cf/maker/model" in relay
    assert "TRYOUT_RELAY_LIMITS=7,5,2" in relay
    assert "TRYOUT_RELAY_LASTS_S=2100" in relay, "the run's time limit and five minutes"
    _, agent, _ = calls.one("run", "agent-unit-1")
    assert not [arg for arg in agent if "RELAY" in arg]


def test_the_relay_starts_on_the_runs_own_network_and_before_the_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It listens on the one address it has when it starts. The way out comes after that."""
    calls = Calls(monkeypatch)
    replace(_box(), relay=SETUP).start()
    first, relay, _ = calls.one("run", "relay-unit-1")
    assert relay[relay.index("--network") + 1] == "tryout-int-unit-1"
    assert relay[relay.index("--network-alias") + 1] == "relay"
    for option in ("--read-only", "ALL", "no-new-privileges", "net.ipv6.conf.all.disable_ipv6=1"):
        assert relay.index(option) < relay.index("relay:x")
    assert relay[-1] == "relay:x"
    second, connect, _ = calls.one("network", "connect", "relay-unit-1")
    assert connect == ["network", "connect", "bridge", "relay-unit-1"]
    ready, _, _ = calls.one("logs", "relay-unit-1")
    last, agent, _ = calls.one("run", "agent-unit-1")
    assert first < second < ready < last
    assert agent[agent.index("--network") + 1] == "tryout-int-unit-1"
    assert "NO_PROXY=localhost,127.0.0.1,::1,relay" in agent
    assert "no_proxy=localhost,127.0.0.1,::1,relay" in agent


def test_a_run_without_a_relay_starts_none(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = Calls(monkeypatch)
    _box().start()
    assert not [arg for args, _ in calls.made for arg in args if "relay" in arg.lower()]


@pytest.mark.parametrize("fail", ["relay:x", "img"])
def test_a_failed_start_removes_the_relay_too(monkeypatch: pytest.MonkeyPatch, fail: str) -> None:
    """Its environment holds the credential."""
    calls = Calls(monkeypatch, fail)
    with pytest.raises(subprocess.CalledProcessError):
        replace(_box(), relay=SETUP).start()
    calls.one("rm", "-f", "agent-unit-1", "egress-unit-1", "relay-unit-1")


def test_a_test_can_put_a_scripted_model_in_the_providers_place(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = Calls(monkeypatch)
    setup = replace(SETUP, uplink="other-net", ca_file=tmp_path / "ca.pem")
    replace(_box(), relay=setup).start()
    _, relay, _ = calls.one("run", "relay-unit-1")
    assert f"{(tmp_path / 'ca.pem').resolve()}:/relay-ca.pem:ro" in relay
    assert "SSL_CERT_FILE=/relay-ca.pem" in relay
    calls.one("network", "connect", "other-net", "relay-unit-1")


def test_the_relay_is_stopped_so_that_its_log_is_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = Calls(monkeypatch)
    box = replace(_box(), relay=SETUP)
    assert box.stop_relay()
    assert [args for args, _ in calls.made] == [
        ["stop", "-t", "10", "relay-unit-1"], ["wait", "relay-unit-1"],
    ]  # fmt: skip


def test_the_relay_has_memory_of_its_own_and_the_proxy_keeps_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deeply nested JSON took the relay to 114 of 128 MB."""
    calls = Calls(monkeypatch)
    replace(_box(), relay=SETUP).start()
    _, relay, _ = calls.one("run", "relay-unit-1")
    _, proxy, _ = calls.one("run", "egress-unit-1")
    assert relay[relay.index("--memory") + 1] == "256m"
    assert proxy[proxy.index("--memory") + 1] == "128m"


def test_the_relay_never_runs_as_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """The process that holds the key: neither its image nor its start makes it root."""
    calls = Calls(monkeypatch)
    replace(_box(), relay=SETUP).start()
    _, relay, _ = calls.one("run", "relay-unit-1")
    assert relay[relay.index("--user") + 1] == "65534:65534"
    assert relay.count("--user") + relay.count("-u") == 1 and "--privileged" not in relay
    dockerfile = Path(__file__).parents[2] / "docker" / "relay.Dockerfile"
    users = [line.split()[1] for line in dockerfile.read_text().splitlines()
             if line.startswith("USER ")]  # fmt: skip
    assert users[-1:] == ["65534:65534"]


def test_the_relay_opens_no_port_on_the_computer(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = Calls(monkeypatch)
    replace(_box(), relay=SETUP).start()
    _, relay, _ = calls.one("run", "relay-unit-1")
    assert not [arg for arg in relay if arg.startswith(("-p", "-P", "--publish"))]


def test_the_relay_starts_with_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = Calls(monkeypatch)
    replace(_box(), relay=SETUP).start()
    _, relay, _ = calls.one("run", "relay-unit-1")
    given = {option: relay[relay.index(option) + 1] for option in
             ("--memory", "--cpus", "--pids-limit", "--cap-drop", "--security-opt")}  # fmt: skip
    assert given == {
        "--memory": "256m", "--cpus": "0.5", "--pids-limit": "128", "--cap-drop": "ALL",
        "--security-opt": "no-new-privileges",
    }  # fmt: skip
    assert "--read-only" in relay and "--cap-add" not in relay
