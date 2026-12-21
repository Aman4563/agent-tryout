import json
from pathlib import Path

import pytest

from tests.unit.tokens import FAKE_OAUTH
from tryout import config
from tryout.secrets.redact import scan_tree
from tryout.spike import run_spike

pytestmark = pytest.mark.docker


def test_spike_fake_records_redacted_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "cache"
    for name, sub in (("CACHE", ""), ("STAGING", "staging"), ("MIRRORS", "mirrors")):
        monkeypatch.setattr(config, name, cache / sub if sub else cache)
    fixtures = tmp_path / "fixtures"
    folder = run_spike(
        "fake",
        "trivial",
        "enforce",
        record=True,
        model="print-token",
        secret_override={"TRYOUT_FAKE_TOKEN": FAKE_OAUTH},
        fixtures_root=fixtures,
    )
    assert folder.parent.parent.parent == fixtures
    assert folder.name == "trivial"
    for name in ("native.ndjson", "stderr.log", "proxy.jsonl", "meta.json", "agent.diff"):
        assert (folder / name).is_file(), name
    assert (folder / "session").is_dir()
    assert scan_tree(folder, [FAKE_OAUTH.encode()]) == []
    every_byte = b"".join(p.read_bytes() for p in folder.rglob("*") if p.is_file())
    assert FAKE_OAUTH.encode() not in every_byte
    # The fake really printed the token (stdout and its HOME session file).
    assert b"[REDACTED:secret]" in (folder / "native.ndjson").read_bytes()
    assert (folder / "agent.diff").read_bytes() == b""
    session_bytes = b"".join(p.read_bytes() for p in (folder / "session").rglob("*") if p.is_file())
    assert b"[REDACTED:secret]" in session_bytes
    meta = json.loads((folder / "meta.json").read_text())
    assert meta["exit"] == 0
    assert meta["void_reason"] is None and meta["capped"] is None
    assert meta["argv_without_prompt"] == [
        "python3",
        "/opt/cli/fake_agent.py",
        "--mode",
        "print-token",
    ]
    assert meta["wall_s"] > 0
    assert not any(config.STAGING.glob("*/*.tar")), "workspace tars are not kept"


@pytest.mark.parametrize("mode", ["noop", "gold", "commit-and-delete-git", "curl-github"])
def test_fake_modes_behave(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    cache = tmp_path / "cache"
    for name, sub in (("CACHE", ""), ("STAGING", "staging"), ("MIRRORS", "mirrors")):
        monkeypatch.setattr(config, name, cache / sub if sub else cache)
    folder = run_spike(
        "fake",
        "trivial",
        "enforce",
        record=False,
        model=mode,
        secret_override={"TRYOUT_FAKE_TOKEN": FAKE_OAUTH},
    )
    diff = (folder / "agent.diff").read_text()
    events = [json.loads(line) for line in (folder / "native.ndjson").read_text().splitlines()]
    assert events[0]["type"] == "system" and events[-1]["type"] == "result"
    if mode == "noop":
        assert diff == ""
    elif mode in ("gold", "commit-and-delete-git"):
        assert "+    return a + b" in diff
    else:
        proxy = (folder / "proxy.jsonl").read_text()
        assert '"host":"github.com"' in proxy and '"decision":"deny"' in proxy
        assert any(e.get("exit_code", 0) != 0 for e in events if e["type"] == "tool_result")


@pytest.mark.parametrize(
    ("mode", "path"),
    [("leak-text", "leak.txt"), ("leak-binary", "__pycache__/leak.cpython-312.pyc")],
)
def test_token_written_to_the_workspace_voids_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, path: str
) -> None:
    cache = tmp_path / "cache"
    for name, sub in (("CACHE", ""), ("STAGING", "staging"), ("MIRRORS", "mirrors")):
        monkeypatch.setattr(config, name, cache / sub if sub else cache)
    folder = run_spike(
        "fake",
        "trivial",
        "enforce",
        record=True,
        model=mode,
        secret_override={"TRYOUT_FAKE_TOKEN": FAKE_OAUTH},
        fixtures_root=tmp_path / "fixtures",
    )
    meta = json.loads((folder / "meta.json").read_text())
    assert meta["void_reason"].startswith("changed files hold a secret")
    assert path in meta["void_reason"]
    assert not (folder / "agent.diff").exists()
    every_byte = b"".join(p.read_bytes() for p in folder.rglob("*") if p.is_file())
    assert FAKE_OAUTH.encode() not in every_byte
    assert scan_tree(folder, [FAKE_OAUTH.encode()]) == []
