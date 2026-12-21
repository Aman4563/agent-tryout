import base64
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


def test_put_never_puts_secret_on_argv(monkeypatch: pytest.MonkeyPatch) -> None:
    spy = RunSpy()
    monkeypatch.setattr(keychain.subprocess, "run", spy)
    keychain.put("claude-oauth-token", FAKE_OAUTH.encode())
    b64 = base64.b64encode(FAKE_OAUTH.encode()).decode()
    assert spy.calls, "security was not called"
    for call in spy.calls:
        for arg in call["argv"]:
            assert b64 not in arg and FAKE_OAUTH not in arg
    sent = b"".join(call.get("input") or b"" for call in spy.calls)
    assert b64.encode() in sent
    assert spy.calls[0]["argv"] == ["/usr/bin/security", "-i"]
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
    ]


@pytest.mark.live
def test_keychain_round_trip() -> None:
    name = "selftest-" + pysecrets.token_hex(6)
    value = pysecrets.token_bytes(40)
    try:
        keychain.put(name, value)
        assert keychain.has(name)
        assert keychain.get(name) == value
    finally:
        keychain.delete(name)
    assert not keychain.has(name)
