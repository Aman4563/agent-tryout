import base64
import hashlib
import secrets as pysecrets
import subprocess
from typing import Any

import pytest
from typer.testing import CliRunner

from tests.unit.tokens import FAKE_OAUTH
from tryout.cli import app
from tryout.secrets import keychain


class RunSpy:
    def __init__(self, stdout: bytes = b"", returncode: int = 0) -> None:
        self.calls: list[dict[str, Any]] = []
        self.stdout = stdout
        self.returncode = returncode

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        self.calls.append({"argv": list(argv), **kwargs})
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, b"")


class StoreSpy(RunSpy):
    """Answers find-generic-password -w with a given value."""

    def __init__(self, stored: bytes) -> None:
        super().__init__(stdout=base64.b64encode(stored) + b"\n")


def test_put_verifies_by_reading_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(keychain.subprocess, "run", StoreSpy(b"old credential"))
    with pytest.raises(keychain.KeychainError):
        keychain.put("grok-credentials", b"new credential")
    monkeypatch.setattr(keychain.subprocess, "run", StoreSpy(b"new credential"))
    keychain.put("grok-credentials", b"new credential")


class FakeSecurity:
    """An in-memory stand-in for /usr/bin/security that, like the real tool, refuses
    interactive input lines longer than 4096 characters."""

    LINE_LIMIT = 4096

    def __init__(self) -> None:
        self.items: dict[str, str] = {}
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        self.calls.append(list(argv))
        args = argv[1:]
        if args == ["-i"]:
            line = kwargs["input"].decode()
            if len(line.rstrip("\n")) >= self.LINE_LIMIT:
                return subprocess.CompletedProcess(argv, 1, b"", b"line too long")
            words = line.split()
            assert words[0] == "add-generic-password" and "-U" in words
            self.items[words[words.index("-a") + 1]] = words[words.index("-w") + 1]
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        account = args[args.index("-a") + 1]
        if account not in self.items:
            return subprocess.CompletedProcess(argv, 44, b"", b"")
        if args[0] == "delete-generic-password":
            del self.items[account]
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        out = (self.items[account] + "\n").encode() if "-w" in args else b"attrs"
        return subprocess.CompletedProcess(argv, 0, out, b"")


@pytest.mark.parametrize("size", [1, 2000, 3000, 3100, 8192, 40000])
def test_large_values_round_trip(monkeypatch: pytest.MonkeyPatch, size: int) -> None:
    fake = FakeSecurity()
    monkeypatch.setattr(keychain.subprocess, "run", fake)
    value = pysecrets.token_bytes(size)
    keychain.put("grok-credentials", value)
    assert keychain.has("grok-credentials")
    assert keychain.get("grok-credentials") == value
    keychain.delete("grok-credentials")
    assert fake.items == {}, "every part is deleted"


def test_overwrite_replaces_parts_and_leaves_no_strays(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeSecurity()
    monkeypatch.setattr(keychain.subprocess, "run", fake)
    keychain.put("grok-credentials", pysecrets.token_bytes(20000))
    keychain.put("grok-credentials", pysecrets.token_bytes(9000))
    small = b"small credential"
    big = pysecrets.token_bytes(12000)
    keychain.put("grok-credentials", big)
    assert keychain.get("grok-credentials") == big
    parts = [a for a in fake.items if a != "grok-credentials"]
    assert len(parts) == -(-len(base64.b64encode(big)) // 3000)
    keychain.put("grok-credentials", small)
    assert fake.items == {"grok-credentials": base64.b64encode(small).decode()}


def test_chunked_value_with_a_bad_part_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeSecurity()
    monkeypatch.setattr(keychain.subprocess, "run", fake)
    keychain.put("grok-credentials", pysecrets.token_bytes(9000))
    part = next(a for a in fake.items if a != "grok-credentials")
    fake.items[part] = base64.b64encode(b"x" * 2250).decode()
    with pytest.raises(keychain.KeychainError):
        keychain.get("grok-credentials")
    del fake.items[part]
    with pytest.raises(keychain.KeychainError):
        keychain.get("grok-credentials")


def test_chunked_put_never_puts_secret_on_argv(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeSecurity()
    monkeypatch.setattr(keychain.subprocess, "run", fake)
    value = pysecrets.token_bytes(9000)
    keychain.put("grok-credentials", value)
    b64 = base64.b64encode(value).decode()
    for argv in fake.calls:
        for arg in argv:
            assert len(arg) < 200 and arg not in b64


def test_put_never_puts_secret_on_argv(monkeypatch: pytest.MonkeyPatch) -> None:
    spy = StoreSpy(FAKE_OAUTH.encode())
    monkeypatch.setattr(keychain.subprocess, "run", spy)
    keychain.put("claude-oauth-token", FAKE_OAUTH.encode())
    b64 = base64.b64encode(FAKE_OAUTH.encode()).decode()
    assert spy.calls, "security was not called"
    for call in spy.calls:
        for arg in call["argv"]:
            assert b64 not in arg and FAKE_OAUTH not in arg
    sent = b"".join(call.get("input") or b"" for call in spy.calls)
    assert b64.encode() in sent
    assert ["/usr/bin/security", "-i"] in [call["argv"] for call in spy.calls]
    line = sent.decode()
    assert "add-generic-password -U -s agent-tryout -a claude-oauth-token" in line
    assert "-T /usr/bin/security -w " + b64 in line


def test_get_decodes_and_missing_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    b64 = base64.b64encode(b"value-bytes").decode()
    monkeypatch.setattr(keychain.subprocess, "run", RunSpy(stdout=(b64 + "\n").encode()))
    assert keychain.get("grok-credentials") == b"value-bytes"
    monkeypatch.setattr(keychain.subprocess, "run", RunSpy(returncode=44))
    with pytest.raises(KeyError):
        keychain.get("grok-credentials")
    assert keychain.has("grok-credentials") is False


def test_rejects_odd_names(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(keychain.subprocess, "run", RunSpy())
    for name in ("", "a b", "x;rm", "-U", "../x"):
        with pytest.raises(ValueError):
            keychain.put(name, b"v")


def test_cli_put_output_has_no_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    stored: dict[str, bytes] = {}
    monkeypatch.setattr(keychain, "put", lambda name, data: stored.__setitem__(name, data))
    result = CliRunner().invoke(
        app, ["secrets", "put", "claude-oauth-token", "--stdin"], input=FAKE_OAUTH + "\n"
    )
    assert result.exit_code == 0, result.output
    assert result.output.strip() == f"stored claude-oauth-token ({len(FAKE_OAUTH)} bytes)"
    assert FAKE_OAUTH not in result.output
    assert stored == {"claude-oauth-token": FAKE_OAUTH.encode()}


def test_cli_put_from_clipboard_clears_clipboard(monkeypatch: pytest.MonkeyPatch) -> None:
    stored: dict[str, bytes] = {}
    monkeypatch.setattr(keychain, "put", lambda name, data: stored.__setitem__(name, data))
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(list(argv))
        out = FAKE_OAUTH.encode() if argv == ["pbpaste"] else b""
        return subprocess.CompletedProcess(argv, 0, out, b"")

    from tryout import cli

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    result = CliRunner().invoke(app, ["secrets", "put", "claude-oauth-token", "--from-clipboard"])
    assert result.exit_code == 0, result.output
    assert FAKE_OAUTH not in result.output
    assert calls == [["pbpaste"], ["pbcopy"]]
    assert stored["claude-oauth-token"] == FAKE_OAUTH.encode()


def test_cli_put_needs_exactly_one_source(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(keychain, "put", lambda name, data: None)
    result = CliRunner().invoke(app, ["secrets", "put", "claude-oauth-token"])
    assert result.exit_code != 0


def test_cli_check_prints_presence_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(keychain, "has", lambda name: name == "claude-oauth-token")
    result = CliRunner().invoke(app, ["secrets", "check"])
    assert result.exit_code == 0
    assert result.output.splitlines() == [
        "claude-oauth-token present",
        "grok-credentials missing",
        "opencode-credentials missing",
        "cloudflare-workers-ai missing",
    ]


@pytest.mark.live
@pytest.mark.parametrize("size", [40, 8192])
def test_keychain_round_trip(size: int) -> None:
    name = "selftest-" + pysecrets.token_hex(6)
    value = pysecrets.token_bytes(size)
    try:
        keychain.put(name, value)
        assert keychain.has(name)
        assert keychain.get(name) == value
    finally:
        keychain.delete(name)
    assert not keychain.has(name)
    sha12 = hashlib.sha256(value).hexdigest()[:12]
    assert not any(keychain.has(f"{name}--{sha12}-{i}") for i in range(1, 6))
