import subprocess
from pathlib import Path
from typing import Any

import pytest

from tryout.sandbox import docker
from tryout.secrets import keychain, login


def test_login_never_prints_credential(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    credential = b'{"tokens":{"access":"' + b"L" * 40 + b'"}}'
    calls: list[list[str]] = []

    def spy(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(list(args))
        out = credential if "cat" in args else b""
        return subprocess.CompletedProcess(["docker", *args], 0, out, b"")

    stored: dict[str, bytes] = {}
    monkeypatch.setattr(docker, "run", spy)
    monkeypatch.setattr(keychain, "put", lambda name, data: stored.__setitem__(name, data))
    cli = tmp_path / "grok"
    cli.write_bytes(b"binary")

    count = login.login(
        "grok",
        cli,
        ".grok/auth.json",
        "grok-credentials",
        ["/opt/cli/grok", "login"],
        8765,
        image="tryout/base-test:x",
    )

    assert count == len(credential)
    assert stored == {"grok-credentials": credential}
    printed = capsys.readouterr()
    assert credential.decode() not in printed.out + printed.err
    assert "L" * 40 not in printed.out + printed.err
    interactive = next(c for c in calls if "-it" in c)
    assert "--network" in interactive and "bridge" in interactive
    assert "127.0.0.1:8765:8765" in interactive
    assert any(a.endswith(":/opt/cli/grok:ro") for a in interactive)
    reader = next(c for c in calls if "cat" in c)
    assert reader[reader.index("--network") + 1] == "none"
    volume_rm = [c for c in calls if c[:2] == ["volume", "rm"]]
    assert volume_rm, "the login volume must be removed"
    for c in calls:
        assert credential.decode() not in " ".join(c)


def test_login_rejects_escaping_credential_path(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        login.login("grok", tmp_path, "../etc/passwd", "grok-credentials", ["x"], None)
