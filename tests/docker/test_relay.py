"""The relay in its container, between the agent's container and a scripted model."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.docker.conftest import SandboxFactory
from tests.docker.provider import CREDENTIAL, Provider, certificate, provider
from tests.e2e.model.scripted_model import MODEL, Step
from tryout.agents.opencode import LIMITS
from tryout.sandbox import container, docker
from tryout.sandbox.container import AgentSandbox, RelaySetup
from tryout.sandbox.egress import read_proxy_log
from tryout.sandbox.relay import RelayLog, read_relay_log
from tryout.secrets.redact import Redactor

pytestmark = pytest.mark.docker
SECRETS = Redactor([CREDENTIAL.api_token.encode()], ids=[CREDENTIAL.account_id.encode()])
NOBODY = frozenset[str]()

# Runs in the agent's container: the agent can send the relay anything.
AGENT = f"""
import http.client, json, socket, sys, threading, time

MODEL = {MODEL!r}
HELLO = {{"model": MODEL, "stream": True, "messages": [{{"role": "user", "content": "hello"}}]}}

def ask(body=HELLO, wait_s=60):
    conn = http.client.HTTPConnection("relay", 8080, timeout=wait_s)
    conn.request("POST", "/v1/chat/completions", json.dumps(body))
    answer = conn.getresponse()
    return answer.status, answer.read().decode()

def reach(host, port):
    try:
        socket.create_connection((host, port), 3).close()
    except OSError as exc:
        return type(exc).__name__
    return "open"
"""


@pytest.fixture
def scripted(tmp_path: Path) -> Iterator[Callable[..., Provider]]:
    open_ones: list[Any] = []

    def start(*steps: Step, name: str = "api.cloudflare.com") -> Provider:
        opened = provider(tmp_path / f"provider-{len(open_ones)}", list(steps), name=name)
        open_ones.append(opened)
        made: Provider = opened.__enter__()
        return made

    yield start
    for opened in open_ones:
        opened.__exit__(None, None, None)


def in_agent(box: AgentSandbox, script: str) -> str:
    done = docker.run(
        [*docker.EXEC_AS_AGENT, "-i", box.agent, "python3", "-"],
        input=(AGENT + script).encode(),
        check=False,
    )
    assert done.returncode == 0, done.stderr.decode()
    return done.stdout.decode()


def address(container: str, network: str) -> str:
    info = json.loads(docker.run(["inspect", container]).stdout)[0]
    return str(info["NetworkSettings"]["Networks"][network]["IPAddress"])


def end(box: AgentSandbox, tmp_path: Path) -> RelayLog:
    """The relay's log once it is stopped, which must be whole and hold nothing secret."""
    assert box.stop_relay(), docker.run(["logs", box.relay_name]).stderr.decode()
    assert box.save_relay_log(tmp_path / "relay.jsonl") is None
    text = (tmp_path / "relay.jsonl").read_text()
    log = read_relay_log(text)
    assert log.whole, text
    assert not list(SECRETS.matches(text + docker.run(["logs", box.relay_name]).stderr.decode()))
    return log


def test_the_agent_gets_its_answer_and_nothing_of_the_key(
    scripted: Callable[..., Provider], make_sandbox: SandboxFactory, tmp_path: Path
) -> None:
    model = scripted({"text": "Good morning."})
    box = make_sandbox(relay=model.relay(), allow=NOBODY)
    status, body = json.loads(in_agent(box, "print(json.dumps(ask()))"))
    assert status == 200 and "Good" in body and body.endswith("data: [DONE]\n\n")

    assert docker.run(["exec", box.relay_name, "id", "-u"]).stdout.strip() == b"65534"
    (asked,) = model.requests()
    account, token = CREDENTIAL.account_id, CREDENTIAL.api_token
    assert asked["line"] == f"POST /client/v4/accounts/{account}/ai/v1/chat/completions HTTP/1.1"
    assert asked["headers"]["authorization"] == f"Bearer {token}"

    seen = docker.run(["inspect", box.agent]).stdout.decode()
    seen += docker.run([*docker.EXEC_AS_AGENT, box.agent, "env"]).stdout.decode()
    assert not list(SECRETS.matches(seen + body))
    log = end(box, tmp_path)
    assert [entry.outcome for entry in log.entries] == ["answered"] and log.used[0] > 0
    assert read_proxy_log(box.proxy_log()) == []


def test_the_agent_reaches_the_relay_and_nothing_behind_it(
    scripted: Callable[..., Provider], make_sandbox: SandboxFactory
) -> None:
    model = scripted()
    box = make_sandbox(relay=model.relay(), allow=NOBODY)
    tries = [
        ("relay", 8080),
        ("relay", 443),
        ("api.cloudflare.com", 443),
        (address(model.container, model.network), 443),
        (address(box.relay_name, model.network), 8080),
    ]
    got = json.loads(in_agent(box, f"print(json.dumps([reach(*to) for to in {tries!r}]))"))
    assert got[0] == "open"
    assert "open" not in got[1:], got
    through = in_agent(
        box,
        """
conn = http.client.HTTPSConnection("egress", 3128, timeout=20)
conn.set_tunnel("api.cloudflare.com", 443)
try:
    conn.request("GET", "/")
except OSError as exc:
    print(exc)
""",
    )
    assert "403" in through, "nor through the proxy"


def test_the_relay_takes_nothing_from_its_other_side(
    scripted: Callable[..., Provider], make_sandbox: SandboxFactory
) -> None:
    model = scripted()
    box = make_sandbox(relay=model.relay(), allow=NOBODY)
    outside = address(box.relay_name, model.network)
    script = f"{AGENT}\nprint(reach({outside!r}, 8080), reach('api.cloudflare.com', 443))"
    done = docker.run(["exec", "-i", model.container, "python", "-"], input=script.encode())
    assert done.stdout.decode().split() == ["ConnectionRefusedError", "open"]


@pytest.mark.parametrize("wrong", ["issuer", "name"])
def test_a_provider_with_a_wrong_certificate_gets_nothing(
    scripted: Callable[..., Provider], make_sandbox: SandboxFactory, tmp_path: Path, wrong: str
) -> None:
    model = scripted(name="api.cloudflare.com" if wrong == "issuer" else "elsewhere.test")
    if wrong == "issuer":
        model.trusted, _ = certificate(tmp_path / "another")
    box = make_sandbox(relay=model.relay(), allow=NOBODY)
    assert json.loads(in_agent(box, "print(json.dumps(ask()))"))[0] == 502
    assert model.requests() == []
    (entry,) = end(box, tmp_path).entries
    assert (entry.outcome, entry.reason) == ("failed", "no-connection")


FLOOD = """
size = 1 << 20
bodies = [
    b"[" * size,
    b"[" + b"[]," * (size // 3 - 1) + b"0]",
    b'{"messages":[' + b"{}," * (size // 3 - 9) + b"{}]}",
    json.dumps({**HELLO, "messages": [{"role": "user", "content": ""}] * 25000}).encode()[:size],
]

def send(body, slowly):
    head = b"POST /v1/chat/completions HTTP/1.1\\r\\nContent-Length: %d\\r\\n\\r\\n" % len(body)
    try:
        conn = socket.create_connection(("relay", 8080), 10)
        conn.settimeout(60)
        if slowly:
            conn.sendall((head + body)[:-1])
        else:
            conn.sendall(head + body)
        while conn.recv(65536):
            pass
    except OSError:
        pass

for wave in range(3):
    threads = [
        threading.Thread(target=send, args=(bodies[n % len(bodies)], wave == 1 and n % 2))
        for n in range(60)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
print(json.dumps(ask()))
"""


def test_a_flood_does_not_stop_the_relay_or_hide_a_request(
    scripted: Callable[..., Provider], make_sandbox: SandboxFactory, tmp_path: Path
) -> None:
    """60 connections at once, three times, each with the longest body that is taken, in the
    forms that need the most memory to read."""
    model = scripted({"text": "Still here."})
    box = make_sandbox(relay=model.relay(), allow=NOBODY)
    status, body = json.loads(in_agent(box, FLOOD))
    assert status == 200 and "Still" in body
    state = json.loads(docker.run(["inspect", box.relay_name]).stdout)[0]["State"]
    assert state["Running"] and not state["OOMKilled"]
    log = end(box, tmp_path)
    assert [entry.outcome for entry in log.entries if entry.tries] == ["answered"]
    assert 100 < len(log.entries) + log.unlogged <= 181, "those it had no time for are missing"
    assert len(model.requests()) == 1


def test_a_relay_that_is_killed_leaves_a_log_that_is_not_whole(
    scripted: Callable[..., Provider], make_sandbox: SandboxFactory, tmp_path: Path
) -> None:
    box = make_sandbox(relay=scripted({"text": "Hi."}).relay(), allow=NOBODY)
    in_agent(box, "ask()")
    docker.run(["kill", box.relay_name])
    assert not box.stop_relay()
    box.save_relay_log(tmp_path / "relay.jsonl")
    log = read_relay_log((tmp_path / "relay.jsonl").read_text())
    assert not log.whole and len(log.entries) == 1


def test_a_relay_that_nobody_stops_ends_by_itself_and_its_log_is_whole(
    make_sandbox: SandboxFactory, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(container, "RELAY_OUTLASTS_S", 0)
    setup = RelaySetup(CREDENTIAL, MODEL, LIMITS["small"], 5)
    box = make_sandbox(relay=setup, allow=NOBODY)
    done = docker.run(["wait", box.relay_name], timeout=60)
    assert done.stdout.strip() == b"0"
    assert end(box, tmp_path).entries == []


OUTSIDE = """
import asyncio, relay

async def main():
    reader, writer = await relay._open("github.com", 443)
    writer.write(b"HEAD / HTTP/1.1\\r\\nHost: github.com\\r\\nConnection: close\\r\\n\\r\\n")
    status, _ = await relay._head(reader)
    print(writer.get_extra_info("ssl_object").version(), status)

asyncio.run(main())
"""


@pytest.mark.network
def test_the_relay_finds_its_way_out_and_the_agent_does_not(make_sandbox: SandboxFactory) -> None:
    """With the network it has in a real run. No provider is asked: any site will do."""
    box = make_sandbox(relay=RelaySetup(CREDENTIAL, MODEL, LIMITS["small"], 1800), allow=NOBODY)
    done = docker.run(["exec", "-i", "-w", "/app", box.relay_name, "python", "-c", OUTSIDE])
    assert done.stdout.decode().split() == ["TLSv1.3", "200"]
    assert "open" not in in_agent(box, "print(reach('github.com', 443))")
    outside = address(box.relay_name, "bridge")
    script = f"{AGENT}\nprint(reach({outside!r}, 8080))"
    tried = subprocess.run(
        ["docker", "exec", "-i", box.proxy, "python", "-"],
        input=script.encode(),
        capture_output=True,
        timeout=60,
    )
    assert tried.stdout.decode().split() == ["ConnectionRefusedError"], "not from bridge either"
