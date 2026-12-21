import hashlib
import stat
from pathlib import Path

import httpx
import pytest

from tryout import config
from tryout.agents import pins
from tryout.agents.pins import PinError, fetch

PAYLOAD = b"\x7fELF fake binary bytes"


@pytest.fixture
def cli_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(config, "CLI_DIR", tmp_path / "cli")
    return tmp_path / "cli"


def _transport(requests: list[str]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(200, content=PAYLOAD)

    return httpx.MockTransport(handler)


def _pin(
    sha: str, url: str = "https://downloads.example.com/tool-1.0.0-linux-arm64"
) -> dict[str, str]:
    return {"version": "1.0.0", "url": url, "sha256": sha, "filename": "tool"}


def test_pin_sha_mismatch_refuses(cli_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pins, "load_pins", lambda: {"tool": _pin("0" * 64)})
    with pytest.raises(PinError, match="sha256"):
        fetch("tool", transport=_transport([]))
    assert [p for p in cli_dir.rglob("*") if p.is_file()] == []


def test_pin_fetch_verifies_and_sets_mode(cli_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sha = hashlib.sha256(PAYLOAD).hexdigest()
    monkeypatch.setattr(pins, "load_pins", lambda: {"tool": _pin(sha)})
    requests: list[str] = []
    path = fetch("tool", transport=_transport(requests))
    assert path == cli_dir / "tool" / "1.0.0" / "tool"
    assert path.read_bytes() == PAYLOAD
    assert stat.S_IMODE(path.stat().st_mode) == 0o555
    assert fetch("tool", transport=_transport(requests)) == path
    assert len(requests) == 1, "a verified file is reused"


def test_pin_tampered_cached_file_refused(cli_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sha = hashlib.sha256(PAYLOAD).hexdigest()
    monkeypatch.setattr(pins, "load_pins", lambda: {"tool": _pin(sha)})
    path = fetch("tool", transport=_transport([]))
    path.chmod(0o755)
    path.write_bytes(b"tampered")
    requests: list[str] = []
    assert fetch("tool", transport=_transport(requests)).read_bytes() == PAYLOAD
    assert len(requests) == 1


def test_pin_without_url_refuses(cli_dir: Path) -> None:
    with pytest.raises(PinError, match="no url"):
        fetch("claude_code", transport=_transport([]))


def test_pin_requires_https(cli_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sha = hashlib.sha256(PAYLOAD).hexdigest()
    monkeypatch.setattr(pins, "load_pins", lambda: {"tool": _pin(sha, url="http://x.example/t")})
    with pytest.raises(PinError, match="https"):
        fetch("tool", transport=_transport([]))


def test_pins_toml_holds_versions_only() -> None:
    table = pins.load_pins()
    assert {name: table[name]["version"] for name in table} == {
        "claude_code": "2.1.346",
        "grok": "1.0.116",
        "opencode": "1.19.6",
    }
    assert all(not table[name].get("url") and not table[name].get("sha256") for name in table)
