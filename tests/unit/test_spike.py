from pathlib import Path

import pytest

from tests.unit.tokens import FAKE_OAUTH
from tryout import spike
from tryout.sandbox.collect import UnsafeTreeError
from tryout.spike import SpikeError


def test_redact_and_scan_error_names_no_secret(tmp_path: Path) -> None:
    staging = tmp_path / "spike-run"
    staging.mkdir()
    (staging / f"cred-{FAKE_OAUTH}.txt").write_text(f"token {FAKE_OAUTH}\n")
    (staging / "native.ndjson").write_text('{"text": "' + FAKE_OAUTH + '"}\n')
    with pytest.raises(SpikeError) as caught:
        spike._redact_and_scan(staging, [FAKE_OAUTH.encode()])
    message = str(caught.value)
    assert "name:" in message and FAKE_OAUTH not in message and FAKE_OAUTH[:24] not in message
    assert not staging.exists(), "the unredacted output is deleted"


def test_redact_and_scan_passes_clean_output(tmp_path: Path) -> None:
    staging = tmp_path / "spike-run"
    staging.mkdir()
    (staging / "native.ndjson").write_text('{"text": "' + FAKE_OAUTH + '"}\n')
    spike._redact_and_scan(staging, [FAKE_OAUTH.encode()])
    assert FAKE_OAUTH not in (staging / "native.ndjson").read_text()


def test_failure_message_is_redacted() -> None:
    error = spike._redacted_failure(
        UnsafeTreeError(f"member path escapes the tree: '../{FAKE_OAUTH}'"), [FAKE_OAUTH.encode()]
    )
    assert isinstance(error, SpikeError)
    assert "UnsafeTreeError" in str(error) and FAKE_OAUTH not in str(error)


# --- Fix round 3: the staging scan respects the base-aware diff and keeps evidence ---

import io  # noqa: E402
import json  # noqa: E402
import secrets as pysecrets  # noqa: E402
import subprocess  # noqa: E402
import tarfile  # noqa: E402

from tryout import config  # noqa: E402
from tryout.sandbox import collect  # noqa: E402
from tryout.sandbox.collect import diff_trees  # noqa: E402
from tryout.secrets.redact import scan_tree  # noqa: E402


def _tar(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _akia() -> str:
    return "AKIA" + "".join(pysecrets.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567") for _ in range(16))


def _fixture_cases() -> dict[str, tuple[bytes, bytes]]:
    key = _akia()
    oat = "sk-ant-" + "oat01-" + pysecrets.token_urlsafe(40)
    fx, fo = f'KEY = "{key}"\n', f'T = "{oat}"\n'
    return {
        "aws fixture + unrelated edit": (
            _tar({"./fx.py": fx.encode()}),
            _tar({"./fx.py": (fx + "X = 2\n").encode()}),
        ),
        "aws fixture moved a line": (
            _tar({"./fx.py": f'KEY = "{key}"\nX = 1\n'.encode()}),
            _tar({"./fx.py": f'X = 1\n\nKEY = "{key}"\n'.encode()}),
        ),
        "oauth-shaped fixture + unrelated edit": (
            _tar({"./fx.py": fo.encode(), "./cfg.json": b'{"email": "dev@example.com"}\n'}),
            _tar({"./fx.py": (fo + "X = 2\n").encode(), "./cfg.json": b'{"email": "x@y.z"}\n'}),
        ),
    }


@pytest.mark.parametrize("case", sorted(_fixture_cases()))
def test_pipeline_keeps_a_fixture_diff_byte_for_byte(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    monkeypatch.setattr(config, "STAGING", tmp_path / "staging")
    base, final = _fixture_cases()[case]
    diff = diff_trees(base, final, secrets=[FAKE_OAUTH.encode()])
    staging = tmp_path / "run"
    staging.mkdir()
    (staging / "agent.diff").write_bytes(diff.encode("utf-8", "surrogateescape"))
    (staging / "native.ndjson").write_text('{"type": "result"}\n')
    reasons = spike._redact_and_scan(staging, [FAKE_OAUTH.encode()])
    assert reasons == []
    assert (staging / "agent.diff").read_bytes() == diff.encode("utf-8", "surrogateescape")
    repo = tmp_path / "repo"
    repo.mkdir()
    with tarfile.open(fileobj=io.BytesIO(base)) as tar:
        tar.extractall(repo, filter="data")
    check = subprocess.run(
        ["git", "apply", "--check", "-"], cwd=repo, input=(staging / "agent.diff").read_bytes(),
        capture_output=True, check=False,
    )  # fmt: skip
    assert check.returncode == 0, check.stderr


def test_pipeline_new_value_still_voids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "STAGING", tmp_path / "staging")
    key = _akia()
    base = _tar({"./fx.py": f'KEY = "{key}"\n'.encode()})
    final = _tar({"./fx.py": f'KEY = "{key}"\nNEW = "{_akia()}"\n'.encode()})
    with pytest.raises(collect.SecretInTreeError):
        diff_trees(base, final, secrets=[])


def test_fixture_key_in_the_trajectory_is_redacted_and_kept(tmp_path: Path) -> None:
    key = _akia()
    staging = tmp_path / "run"
    staging.mkdir()
    (staging / "native.ndjson").write_text(
        json.dumps({"type": "tool_result", "text": f'KEY = "{key}"'}) + "\n"
    )
    reasons = spike._redact_and_scan(staging, [])
    text = (staging / "native.ndjson").read_text()
    assert key not in text and "[REDACTED:residue]" in text
    assert len(reasons) == 1 and "native.ndjson" in reasons[0] and key not in reasons[0]


def test_crafted_proxy_host_is_redacted_and_the_log_kept(tmp_path: Path) -> None:
    from tryout.sandbox.egress import _log_host

    staging = tmp_path / "run"
    staging.mkdir()
    lines = []
    hexes = [pysecrets.token_hex(32) for _ in range(40)]
    for value in hexes:
        host = f"api_key={value}"
        record = {"ts": "t", "host": _log_host(host), "host_len": len(host), "port": 443,
                  "decision": "deny", "reason": "invalid-host", "bytes_up": 0, "bytes_down": 0,
                  "ms": 1}  # fmt: skip
        lines.append(json.dumps(record, separators=(",", ":")))
    (staging / "proxy.jsonl").write_text("\n".join(lines) + "\n")
    reasons = spike._redact_and_scan(staging, [])
    log = (staging / "proxy.jsonl").read_text()
    # gitleaks' generic rule passes over the odd random value (about 1 in 300 in a probe), so
    # the test holds the guarantee: whatever the scan flags is redacted, nothing is deleted.
    redacted = log.count("[REDACTED:residue]")
    assert len(log.splitlines()) == 40 and redacted >= 35
    assert sum(value in log for value in hexes) == 40 - redacted
    assert len(reasons) == 1 and f"proxy.jsonl (gitleaks:generic-api-key x{redacted})" in reasons[0]
    assert scan_tree(staging, []) == []


def test_token_shaped_file_name_is_renamed_and_kept(tmp_path: Path) -> None:
    token = "sk-ant-" + "oat01-" + pysecrets.token_urlsafe(40)  # shaped like one, not known
    staging = tmp_path / "run"
    (staging / "session").mkdir(parents=True)
    (staging / "session" / f"cache-{token}.json").write_text("{}\n")
    (staging / "session" / "link").symlink_to(f"cache-{token}.json")
    reasons = spike._redact_and_scan(staging, [])
    names = sorted(p.name for p in (staging / "session").iterdir())
    assert len(names) == 2 and not any(token in name for name in names)
    import os

    assert token not in os.readlink(staging / "session" / "link")
    assert len(reasons) == 1 and "session" in reasons[0] and token not in reasons[0]


def test_known_token_surviving_redaction_still_deletes(tmp_path: Path) -> None:
    staging = tmp_path / "run"
    staging.mkdir()
    (staging / f"cred-{FAKE_OAUTH}.txt").write_text("x\n")
    with pytest.raises(SpikeError):
        spike._redact_and_scan(staging, [FAKE_OAUTH.encode()])
    assert not staging.exists()


def test_void_reasons_are_added_to_the_redacted_meta(tmp_path: Path) -> None:
    meta = tmp_path / "meta.json"
    meta.write_text(json.dumps({"exit": 0, "argv_without_prompt": ["[REDACTED:secret]"],
                                "void_reason": "first"}))  # fmt: skip
    spike._add_void_reasons(meta, ["second"])
    assert json.loads(meta.read_text()) == {
        "exit": 0, "argv_without_prompt": ["[REDACTED:secret]"], "void_reason": "first; second"
    }  # fmt: skip
    # A line replaced whole by the scrub can leave meta.json unreadable: the run is kept.
    meta.write_text('{\n[REDACTED:residue]\n  "exit": 0\n}\n')
    spike._add_void_reasons(meta, ["second"])
    assert json.loads(meta.read_text()) == {
        "void_reason": "second", "meta": "unreadable after redaction"
    }  # fmt: skip
