import hashlib
import io
import stat
import tarfile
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


def test_pin_without_url_refuses(cli_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pins, "load_pins", lambda: {"tool": {"version": "1.0.0"}})
    with pytest.raises(PinError, match="no url"):
        fetch("tool", transport=_transport([]))


def test_pin_requires_https(cli_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sha = hashlib.sha256(PAYLOAD).hexdigest()
    monkeypatch.setattr(pins, "load_pins", lambda: {"tool": _pin(sha, url="http://x.example/t")})
    with pytest.raises(PinError, match="https"):
        fetch("tool", transport=_transport([]))


def _archive(*members: tuple[str, bytes | str]) -> bytes:
    """A .tar.gz with these files; a text in place of the bytes makes a link to that name."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for name, data in members:
            info = tarfile.TarInfo(name)
            if isinstance(data, str):
                info.type, info.linkname = tarfile.SYMTYPE, data
                tar.addfile(info)
            else:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


def _packed(archive: bytes, member: str = "tool-1.0.0/tool") -> dict[str, str]:
    return {
        **_pin(hashlib.sha256(archive).hexdigest(), "https://downloads.example.com/tool.tar.gz"),
        "member": member,
        "member_sha256": hashlib.sha256(PAYLOAD).hexdigest(),
    }


def _serve(archive: bytes) -> httpx.MockTransport:
    return httpx.MockTransport(lambda request: httpx.Response(200, content=archive))


def test_one_file_is_taken_out_of_an_archive(
    cli_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = _archive(("tool-1.0.0/README", b"read me"), ("tool-1.0.0/tool", PAYLOAD))
    monkeypatch.setattr(pins, "load_pins", lambda: {"tool": _packed(archive)})
    path = fetch("tool", transport=_serve(archive))
    assert path == cli_dir / "tool" / "1.0.0" / "tool"
    assert path.read_bytes() == PAYLOAD and stat.S_IMODE(path.stat().st_mode) == 0o555
    assert [p for p in cli_dir.rglob("*") if p.is_file()] == [path], "and nothing else is kept"
    assert fetch("tool", transport=_serve(b"never asked")) == path, "a verified file is reused"
    path.chmod(0o755)
    path.write_bytes(b"tampered")
    assert fetch("tool", transport=_serve(archive)).read_bytes() == PAYLOAD


@pytest.mark.parametrize(
    "members",
    [
        [("tool-1.0.0/README", PAYLOAD)],
        [("tool-1.0.0/tool", b"another program")],
        [("tool-1.0.0/README", PAYLOAD), ("tool-1.0.0/tool", "README")],
    ],
    ids=["not in it", "another content", "a link"],
)
def test_an_archive_without_the_pinned_file_is_refused(
    cli_dir: Path, monkeypatch: pytest.MonkeyPatch, members: list[tuple[str, bytes | str]]
) -> None:
    archive = _archive(*members)
    monkeypatch.setattr(pins, "load_pins", lambda: {"tool": _packed(archive)})
    with pytest.raises(PinError):
        fetch("tool", transport=_serve(archive))
    assert [p for p in cli_dir.rglob("*") if p.is_file()] == []


def test_a_changed_archive_is_refused_before_it_is_opened(
    cli_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pinned = _archive(("tool-1.0.0/tool", PAYLOAD))
    monkeypatch.setattr(pins, "load_pins", lambda: {"tool": _packed(pinned)})
    monkeypatch.setattr(tarfile, "open", lambda *args, **kwargs: pytest.fail("opened"))
    with pytest.raises(PinError, match="sha256"):
        fetch("tool", transport=_serve(pinned + b"\0"))


def test_an_archive_needs_the_hash_of_its_file(
    cli_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = _archive(("tool-1.0.0/tool", PAYLOAD))
    pin = {**_packed(archive), "member_sha256": ""}
    monkeypatch.setattr(pins, "load_pins", lambda: {"tool": pin})
    with pytest.raises(PinError, match="member"):
        fetch("tool", transport=_serve(archive))


def test_pins_toml_is_complete_or_empty_per_cli() -> None:
    table = pins.load_pins()
    assert set(table) == {"claude_code", "grok", "opencode", "ripgrep"}
    for name, pin in table.items():
        assert pin["version"], name
        filled = [bool(pin.get(key)) for key in ("url", "sha256", "filename")]
        assert all(filled) or not any(filled), f"{name}: url, sha256 and filename go together"
        if all(filled):
            assert pin["url"].startswith("https://"), name
            assert len(pin["sha256"]) == 64 and "/" not in pin["filename"], name
            assert bool(pin.get("member")) == pin["url"].endswith(".tar.gz"), name
