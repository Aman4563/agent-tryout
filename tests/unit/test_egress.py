import asyncio
import contextlib
import io
import json
import signal
import socket
import subprocess
import sys
from collections.abc import Awaitable, Callable

import pytest

from tryout.sandbox import egress
from tryout.sandbox.egress import ProxyEntry, decide, read_proxy_log

PUBLIC_IP = "93.184.215.14"


async def _echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while data := await reader.read(4096):
        writer.write(b"echo:" + data)
        await writer.drain()
    writer.close()


class FakeNet:
    """Resolves every name to fixed addresses and records where the proxy connects.

    Every connection really goes to the local echo server, whatever address was asked for.
    """

    def __init__(self, addresses: list[str]) -> None:
        self.addresses = addresses
        self.resolved: list[str] = []
        self.connected: list[tuple[str, int]] = []
        self.upstream_port = 0

    async def resolve(self, host: str, port: int) -> list[str]:
        self.resolved.append(host)
        return list(self.addresses)

    async def connect(
        self, host: str, port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        self.connected.append((host, port))
        return await asyncio.open_connection("127.0.0.1", self.upstream_port)


async def _with_proxy(
    allow: frozenset[str],
    ports: frozenset[int] | None,
    mode: str,
    client: Callable[[int, int], Awaitable[bytes]],
    net: FakeNet | None = None,
) -> tuple[bytes, list[ProxyEntry]]:
    net = net if net is not None else FakeNet([PUBLIC_IP])
    upstream = await asyncio.start_server(_echo, "127.0.0.1", 0)
    up_port = upstream.sockets[0].getsockname()[1]
    net.upstream_port = up_port
    log = io.StringIO()
    proxy = await egress.start_connect_server(
        "127.0.0.1",
        0,
        allow,
        ports if ports is not None else frozenset({up_port}),
        mode,  # type: ignore[arg-type]
        log,
        resolver=net.resolve,
        connector=net.connect,
    )
    proxy_port = proxy.sockets[0].getsockname()[1]
    try:
        reply = await asyncio.wait_for(client(proxy_port, up_port), 10)
        for _ in range(50):  # the log line is written when the proxy side closes
            if log.getvalue():
                break
            await asyncio.sleep(0.02)
    finally:
        proxy.close()
        upstream.close()
        await proxy.wait_closed()
        await upstream.wait_closed()
    return reply, read_proxy_log(log.getvalue())


def _connect(
    host: str, payload: bytes = b"hello", port: int | None = None
) -> Callable[[int, int], Awaitable[bytes]]:
    async def run(proxy_port: int, up_port: int) -> bytes:
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
        target = f"{host}:{port if port is not None else up_port}"
        # The payload follows the request at once, as a TLS ClientHello would.
        writer.write(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode() + payload)
        await writer.drain()
        head = await reader.readuntil(b"\r\n\r\n")
        body = b""
        if head.startswith(b"HTTP/1.1 200"):
            body = await reader.readexactly(len(b"echo:") + len(payload))
        writer.close()
        return head + body

    return run


def test_connect_allowed_host_splices_bytes() -> None:
    reply, log = asyncio.run(
        _with_proxy(frozenset({"localhost"}), None, "enforce", _connect("localhost"))
    )
    assert reply.startswith(b"HTTP/1.1 200 Connection established\r\n\r\n")
    assert reply.endswith(b"echo:hello")
    assert len(log) == 1
    entry = log[0]
    assert (entry.host, entry.decision, entry.reason) == ("localhost", "allow", "listed")
    assert entry.bytes_up == len(b"hello")
    assert entry.bytes_down == len(b"echo:hello")
    assert entry.ms >= 0


def test_connect_denied_host_403_and_logged() -> None:
    reply, log = asyncio.run(
        _with_proxy(
            frozenset({"example.com"}),
            frozenset({443}),
            "enforce",
            _connect("github.com", port=443),
        )
    )
    assert reply.startswith(b"HTTP/1.1 403")
    assert [(e.host, e.port, e.decision, e.reason) for e in log] == [
        ("github.com", 443, "deny", "not-listed")
    ]


def test_plain_http_get_405() -> None:
    async def get(proxy_port: int, up_port: int) -> bytes:
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
        writer.write(b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")
        await writer.drain()
        head = await reader.readuntil(b"\r\n\r\n")
        writer.close()
        return head

    reply, log = asyncio.run(_with_proxy(frozenset({"example.com"}), None, "enforce", get))
    assert reply.startswith(b"HTTP/1.1 405")
    assert log[0].decision == "deny"
    assert log[0].reason == "method-not-allowed"


def test_suffix_rule_matches_on_dot_boundary() -> None:
    allow = frozenset({"*.example.com"})
    ports = frozenset({443})
    assert decide("api.example.com", 443, allow, ports, "enforce") == ("allow", "listed")
    assert decide("a.b.example.com", 443, allow, ports, "enforce") == ("allow", "listed")
    assert decide("evilexample.com", 443, allow, ports, "enforce") == ("deny", "not-listed")
    assert decide("example.com", 443, allow, ports, "enforce") == ("deny", "not-listed")
    assert decide("API.Example.COM", 443, allow, ports, "enforce") == ("allow", "listed")


def test_exact_rule_is_exact() -> None:
    allow = frozenset({"api.example.com"})
    ports = frozenset({443})
    assert decide("api.example.com", 443, allow, ports, "enforce")[0] == "allow"
    assert decide("x.api.example.com", 443, allow, ports, "enforce")[0] == "deny"
    assert decide("api.example.com.evil.net", 443, allow, ports, "enforce")[0] == "deny"


def test_ip_literal_denied() -> None:
    ports = frozenset({443})
    assert decide("140.82.112.3", 443, frozenset({"github.com"}), ports, "enforce") == (
        "deny",
        "ip-literal",
    )
    assert decide("::1", 443, frozenset({"localhost"}), ports, "enforce") == ("deny", "ip-literal")
    assert decide("10.0.0.1", 443, frozenset({"10.0.0.1"}), ports, "enforce") == ("allow", "listed")
    reply, log = asyncio.run(
        _with_proxy(frozenset({"localhost"}), None, "enforce", _connect("127.0.0.1"))
    )
    assert reply.startswith(b"HTTP/1.1 403")
    assert log[0].reason == "ip-literal"


def test_port_not_in_ports_denied() -> None:
    reply, log = asyncio.run(
        _with_proxy(frozenset({"localhost"}), frozenset({443}), "enforce", _connect("localhost"))
    )
    assert reply.startswith(b"HTTP/1.1 403")
    assert log[0].decision == "deny"
    assert log[0].reason == "port-not-allowed"


def test_log_only_allows_and_marks_unlisted() -> None:
    reply, log = asyncio.run(_with_proxy(frozenset(), None, "log-only", _connect("localhost")))
    assert reply.endswith(b"echo:hello")
    assert (log[0].decision, log[0].reason) == ("allow", "log-only:not-listed")
    listed, _ = asyncio.run(
        _with_proxy(frozenset({"localhost"}), None, "log-only", _connect("localhost"))
    )
    assert listed.endswith(b"echo:hello")


def test_read_proxy_log_skips_non_json_lines() -> None:
    line = json.dumps(
        {
            "ts": "2026-12-21T00:00:00+00:00",
            "host": "github.com",
            "port": 443,
            "decision": "deny",
            "reason": "not-listed",
            "bytes_up": 0,
            "bytes_down": 0,
            "ms": 1,
        }
    )
    entries = read_proxy_log(f"egress listening on 0.0.0.0:3128\n{line}\n\n")
    assert entries == [
        ProxyEntry(
            "2026-12-21T00:00:00+00:00", "github.com", 443, "deny", "not-listed", 0, 0, 1, 10
        )
    ]


def test_bad_mode_rejected() -> None:
    with pytest.raises(ValueError):
        decide("a.com", 443, frozenset(), frozenset({443}), "open")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "address", ["127.0.0.1", "10.0.0.5", "169.254.169.254", "::1", "::ffff:127.0.0.1"]
)
def test_allowed_name_resolving_to_internal_address_blocked(address: str) -> None:
    net = FakeNet([address])
    reply, log = asyncio.run(
        _with_proxy(
            frozenset({"api.example.com"}), None, "enforce", _connect("api.example.com"), net
        )
    )
    assert reply.startswith(b"HTTP/1.1 403")
    assert net.connected == []
    assert log[0].decision == "deny"
    assert log[0].reason.startswith("blocked-address:")


def test_mixed_resolution_with_one_internal_address_blocked() -> None:
    net = FakeNet([PUBLIC_IP, "192.168.65.254"])
    reply, log = asyncio.run(
        _with_proxy(
            frozenset({"api.example.com"}), None, "enforce", _connect("api.example.com"), net
        )
    )
    assert reply.startswith(b"HTTP/1.1 403")
    assert net.connected == []
    assert log[0].reason == "blocked-address:private:192.168.65.254"


def test_public_address_connected_by_ip_not_name() -> None:
    net = FakeNet([PUBLIC_IP])
    reply, log = asyncio.run(
        _with_proxy(
            frozenset({"api.example.com"}), None, "enforce", _connect("api.example.com"), net
        )
    )
    assert reply.endswith(b"echo:hello")
    assert net.resolved == ["api.example.com"]
    assert [host for host, _ in net.connected] == [PUBLIC_IP]
    assert log[0].host == "api.example.com"
    assert (log[0].decision, log[0].reason) == ("allow", "listed")


def test_explicitly_listed_internal_ip_allowed() -> None:
    net = FakeNet(["10.0.0.5"])
    reply, _ = asyncio.run(
        _with_proxy(
            frozenset({"api.example.com", "10.0.0.5"}),
            None,
            "enforce",
            _connect("api.example.com"),
            net,
        )
    )
    assert reply.endswith(b"echo:hello")
    assert net.connected and net.connected[0][0] == "10.0.0.5"


def test_log_only_still_blocks_internal_addresses() -> None:
    net = FakeNet(["127.0.0.1"])
    reply, log = asyncio.run(
        _with_proxy(frozenset(), None, "log-only", _connect("anything.test"), net)
    )
    assert reply.startswith(b"HTTP/1.1 403")
    assert net.connected == []
    assert (log[0].decision, log[0].reason) == ("deny", "blocked-address:loopback:127.0.0.1")
    literal, log2 = asyncio.run(
        _with_proxy(frozenset(), None, "log-only", _connect("169.254.169.254"), FakeNet([]))
    )
    assert literal.startswith(b"HTTP/1.1 403")
    assert log2[0].reason.startswith("blocked-address:")


def test_address_block_categories() -> None:
    none: frozenset[str] = frozenset()
    assert egress.address_block("8.8.8.8", none) is None
    assert egress.address_block("2606:4700::1111", none) is None
    blocked = {
        "127.0.0.1": "loopback",
        "10.0.0.5": "private",
        "172.17.0.1": "private",
        "192.168.65.254": "private",
        "169.254.169.254": "link-local",
        "0.0.0.0": "unspecified",  # noqa: S104 (an address under test, not a bind)
        "224.0.0.1": "multicast",
        "240.0.0.1": "private",  # Python lists 240.0.0.0/4 as private
        "100.64.0.1": "non-global",
        "::": "unspecified",
        "::1": "loopback",
        "fe80::1": "link-local",
        "fec0::1": "site-local",
        "fd00::1": "private",
        "ff02::1": "multicast",
        "::ffff:10.0.0.1": "private",
        "::ffff:127.0.0.1": "loopback",
    }
    assert {a: egress.address_block(a, none) for a in blocked} == blocked
    assert egress.address_block("::ffff:127.0.0.1", frozenset({"127.0.0.1"})) is None


def _raw_connect(target: bytes) -> Callable[[int, int], Awaitable[bytes]]:
    async def run(proxy_port: int, up_port: int) -> bytes:
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
        writer.write(b"CONNECT " + target + b" HTTP/1.1\r\n\r\n")
        await writer.drain()
        head = await reader.readuntil(b"\r\n\r\n")
        writer.close()
        return head

    return run


@pytest.mark.parametrize("mode", ["enforce", "log-only"])
def test_nul_host_refused_before_resolving(mode: str) -> None:
    net = FakeNet(["8.8.8.8"])
    reply, log = asyncio.run(
        _with_proxy(
            frozenset({"*.example.com"}),
            frozenset({443}),
            mode,
            _raw_connect(b"8.8.8.8\x00.example.com:443"),
            net,
        )
    )
    assert reply.startswith(b"HTTP/1.1 400")
    assert net.resolved == [] and net.connected == []
    assert [(e.decision, e.reason) for e in log] == [("deny", "invalid-host")]


INVALID_HOSTS = [
    b"8.8.8.8\x00.example.com",
    b"a..example.com",
    b".example.com",
    b"-a.example.com",
    b"a-.example.com",
    b"a_b.example.com",
    b"a%2f.example.com",
    b"a%00.example.com",
    b"user@a.example.com",
    b"a\\b.example.com",
    b"a\tb.example.com",
    b"caf\xe9.example.com",
    b"x" * 64 + b".example.com",
    (b"a" * 60 + b".") * 4 + b"example.com",
    b"a.example.com.",
    b"1.2.3",
    b"010.0.0.1",
    b"0x7f.1",
]


@pytest.mark.parametrize("host", INVALID_HOSTS)
@pytest.mark.parametrize("mode", ["enforce", "log-only"])
def test_invalid_hostnames_refused_in_both_modes(host: bytes, mode: str) -> None:
    net = FakeNet([PUBLIC_IP])
    reply, log = asyncio.run(
        _with_proxy(
            frozenset({"*.example.com", "*.1.2.3", "a.example.com"}),
            frozenset({443}),
            mode,
            _raw_connect(host + b":443"),
            net,
        )
    )
    assert reply.startswith(b"HTTP/1.1 400")
    assert net.resolved == [] and net.connected == []
    assert [(e.decision, e.reason) for e in log] == [("deny", "invalid-host")]


def test_decide_refuses_invalid_host_even_in_log_only() -> None:
    for host in ("8.8.8.8\x00.example.com", "a_b.example.com", "caf\xe9.example.com"):
        assert decide(host, 443, frozenset({"*.example.com"}), frozenset({443}), "log-only") == (
            "deny",
            "invalid-host",
        )


def test_valid_hostnames() -> None:
    for host in ("api.example.com", "xn--bcher-kva.example.com", "a-b.c0.example.com", "x"):
        assert egress.valid_hostname(host), host
    assert egress.valid_hostname("a" * 63 + ".example.com")
    for host in ("", "A.example.com", "a..b", "a.b.", "1.2.3.4", "a.123", "\u00e9.com"):
        assert not egress.valid_hostname(host), host


def test_resolver_error_is_logged_as_deny() -> None:
    class BadNet(FakeNet):
        async def resolve(self, host: str, port: int) -> list[str]:
            self.resolved.append(host)
            raise UnicodeError("label empty or too long")

    net = BadNet([])
    reply, log = asyncio.run(
        _with_proxy(
            frozenset({"api.example.com"}), None, "enforce", _connect("api.example.com"), net
        )
    )
    assert reply.startswith(b"HTTP/1.1 502")
    assert net.connected == []
    assert log[0].decision == "deny"
    assert log[0].reason == "listed;dns-error:UnicodeError"


def test_unexpected_error_after_allow_is_logged_as_deny() -> None:
    class BrokenNet(FakeNet):
        async def connect(
            self, host: str, port: int
        ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
            raise RuntimeError("boom")

    reply, log = asyncio.run(
        _with_proxy(
            frozenset({"api.example.com"}),
            None,
            "enforce",
            _connect("api.example.com"),
            BrokenNet([PUBLIC_IP]),
        )
    )
    assert reply.startswith(b"HTTP/1.1 502")
    assert log[0].decision == "deny"
    assert log[0].reason == "listed;internal-error:RuntimeError"


def test_real_resolve_returns_each_address_once() -> None:
    addresses = asyncio.run(egress.resolve("localhost", 443))
    assert addresses and set(addresses) <= {"127.0.0.1", "::1"}
    assert len(addresses) == len(set(addresses))


# --- A logged line stays small whatever the client sends ---


@pytest.mark.parametrize(
    "request_line",
    [
        b"CONNECT " + b"a" * 15000 + b".example.com:443 HTTP/1.1",
        b"CONNECT " + b"b" * 300 + b":443 HTTP/1.1",
        b"GET http://" + b"c" * 15000 + b".example.com/ HTTP/1.1",
    ],
)
def test_logged_host_is_clipped_with_its_length(request_line: bytes) -> None:
    async def client(proxy_port: int, up_port: int) -> bytes:
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
        writer.write(request_line + b"\r\n\r\n")
        await writer.drain()
        head = await reader.readuntil(b"\r\n\r\n")
        writer.close()
        return head

    log = io.StringIO()

    async def run() -> None:
        proxy = await egress.start_connect_server(
            "127.0.0.1", 0, frozenset({"*.example.com"}), frozenset({443}), "enforce", log
        )
        port = proxy.sockets[0].getsockname()[1]
        try:
            await asyncio.wait_for(client(port, 0), 10)
            for _ in range(50):
                if log.getvalue():
                    break
                await asyncio.sleep(0.02)
        finally:
            proxy.close()
            await proxy.wait_closed()

    asyncio.run(run())
    line = log.getvalue().splitlines()[0]
    assert len(line.encode()) <= 1024
    entry = read_proxy_log(line)[0]
    assert len(entry.host) == 253
    assert entry.host_len > 253 and entry.decision == "deny"


def test_read_proxy_log_defaults_host_len_for_older_lines() -> None:
    line = (
        '{"ts":"t","host":"a.example.com","port":443,"decision":"allow","reason":"listed",'
        '"bytes_up":1,"bytes_down":2,"ms":3}'
    )
    assert read_proxy_log(line)[0].host_len == len("a.example.com")


# --- A connection still open when the proxy stops is logged ---

_SERVE = """
import asyncio, sys
from tryout.sandbox.egress import serve_connect
port, upstream = int(sys.argv[1]), int(sys.argv[2])
allow = frozenset({"127.0.0.1"})
asyncio.run(serve_connect("127.0.0.1", port, allow, frozenset({upstream}), "enforce", sys.stdout))
"""


@pytest.mark.parametrize("client", ["open", "gone", "sending more than is read"])
def test_a_tunnel_open_at_sigterm_is_logged(client: str) -> None:
    """The far end decides when a tunnel closes, so one that never does would keep its
    connection out of the log. SIGTERM logs it, with the bytes so far, and the proxy exits."""
    with socket.create_server(("127.0.0.1", 0)) as upstream, socket.socket() as spare:
        spare.bind(("127.0.0.1", 0))
        port, target = spare.getsockname()[1], upstream.getsockname()[1]
        spare.close()
        proc = subprocess.Popen(
            [sys.executable, "-c", _SERVE, str(port), str(target)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )  # fmt: skip
        try:
            assert proc.stderr is not None and "listening" in proc.stderr.readline()
            conn = socket.create_connection(("127.0.0.1", port), timeout=10)
            conn.sendall(f"CONNECT 127.0.0.1:{target} HTTP/1.1\r\n\r\n".encode())
            assert b"200" in conn.recv(256)
            far, _ = upstream.accept()
            conn.sendall(b"hello")
            assert far.recv(5) == b"hello"
            if client == "gone":
                conn.close()
                assert far.recv(1) == b""
            elif client != "open":
                conn.settimeout(1)
                with contextlib.suppress(TimeoutError):
                    while True:
                        conn.sendall(b"x" * 65536)
            proc.send_signal(signal.SIGTERM)
            out, _ = proc.communicate(timeout=20)
            conn.close()
            far.close()
        finally:
            proc.kill()
    assert proc.returncode == 0
    (entry,) = read_proxy_log(out)
    assert (entry.host, entry.port, entry.decision) == ("127.0.0.1", target, "allow")
    assert entry.reason.endswith(";open-at-stop")
    assert entry.bytes_up > 65536 if client.startswith("sending") else entry.bytes_up == 5


def test_bytes_are_counted_when_forwarded_not_when_the_far_end_reads_them() -> None:
    """A tunnel cut off while the far end is not reading still logs what was handed to it."""

    class Unread:
        def write(self, data: bytes) -> None:
            pass

        async def drain(self) -> None:
            await asyncio.sleep(3600)

        def can_write_eof(self) -> bool:
            return False

    async def scenario() -> int:
        reader = asyncio.StreamReader()
        reader.feed_data(b"hello")
        count = egress._Count()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(egress._pipe(reader, Unread(), count), 0.2)  # type: ignore[arg-type]
        return count.total

    assert asyncio.run(scenario()) == 5


# --- An agent cannot bring the proxy down ---


def test_no_more_connections_are_held_than_there_is_memory_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request that is not finished is held for half a minute, and some 8,000 of them took more
    memory than the proxy has. One that dies is a fault of ours: the run would be made again."""
    monkeypatch.setattr(egress, "MAX_CONNECTIONS", 3)

    Stream = tuple[asyncio.StreamReader, asyncio.StreamWriter]

    async def client(proxy_port: int, up_port: int) -> bytes:
        async def begin() -> Stream:
            reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
            writer.write(b"CONNECT evil.example.com:443 HTTP/1.1\r\n")
            return reader, writer

        async def answer(stream: Stream, rest: bytes = b"") -> bytes:
            reader, writer = stream
            writer.write(rest)
            said = await reader.read()
            writer.close()
            return said.split(b"\r\n")[0] + b"\n"

        held = [await begin() for _ in range(3)]
        said = await answer(await asyncio.open_connection("127.0.0.1", proxy_port))
        said += await answer(held.pop(), b"\r\n")
        held.append(await begin())  # there is room for one again
        for stream in held:
            said += await answer(stream, b"\r\n")
        return said

    reply, log = asyncio.run(_with_proxy(frozenset(), frozenset({443}), "enforce", client))
    assert reply.decode().splitlines() == [
        "HTTP/1.1 503 Service Unavailable", *["HTTP/1.1 403 Forbidden"] * 4,
    ]  # fmt: skip
    assert [(entry.host, entry.decision, entry.reason) for entry in log] == [
        ("", "deny", "too-many-connections"), *[("evil.example.com", "deny", "not-listed")] * 4,
    ]  # fmt: skip
