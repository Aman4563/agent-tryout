from pathlib import Path

import pytest

from tests.unit.tokens import FAKE_OAUTH
from tryout import spike
from tryout.sandbox.collect import UnsafeTreeError
from tryout.spike import SpikeError


def _no_secret_renames(monkeypatch: pytest.MonkeyPatch) -> None:
    """A redactor bug: known secret forms in names are left as they are (redaction renames
    them, so a survivor needs a broken redactor, never agent input)."""
    monkeypatch.setattr(spike, "redact_secret_names", lambda *args, **kwargs: 0)


def test_redact_and_scan_error_names_no_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_secret_renames(monkeypatch)
    staging = tmp_path / "spike-run"
    staging.mkdir()
    (staging / f"cred-{FAKE_OAUTH}.txt").write_text(f"token {FAKE_OAUTH}\n")
    (staging / "native.ndjson").write_text('{"text": "' + FAKE_OAUTH + '"}\n')
    with pytest.raises(SpikeError) as caught:
        spike._redact_and_scan(staging, [FAKE_OAUTH.encode()])
    message = str(caught.value)
    assert "name:secret x1" in message and FAKE_OAUTH not in message
    assert FAKE_OAUTH[:24] not in message and "cred-" not in message, "kinds and counts only"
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


# --- The staging scan respects the base-aware diff and keeps evidence ---

import io  # noqa: E402
import json  # noqa: E402
import secrets as pysecrets  # noqa: E402
import subprocess  # noqa: E402
import tarfile  # noqa: E402

from tests.unit.gitutil import diff_trees  # noqa: E402
from tryout import config  # noqa: E402
from tryout.sandbox import collect  # noqa: E402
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
    # No character twice: gitleaks skips a key with many repeats, about 1 random key in 5,000.
    return "AKIA" + "".join(pysecrets.SystemRandom().sample("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567", 16))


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
    diff = diff_trees(base, final, secrets=[FAKE_OAUTH.encode()], ids=[])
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
        diff_trees(base, final, secrets=[], ids=[])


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
    # gitleaks' generic rule passes over the odd random value (about 1 in 300 when measured), so
    # the test holds the guarantee: whatever the scan flags is redacted, nothing is deleted.
    redacted = log.count("[REDACTED:residue]")
    assert len(log.splitlines()) == 40 and redacted >= 35
    assert sum(value in log for value in hexes) == 40 - redacted
    # The scrub changed proxy.jsonl, so the run is void for that too.
    assert reasons[0] == "redaction_touched_proxy_log: redaction changed the proxy log (the scrub)"
    assert len(reasons) == 2 and f"proxy.jsonl (gitleaks:generic-api-key x{redacted})" in reasons[1]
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


def test_known_token_surviving_redaction_still_deletes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_secret_renames(monkeypatch)
    staging = tmp_path / "run"
    staging.mkdir()
    (staging / f"cred-{FAKE_OAUTH}.txt").write_text("x\n")
    with pytest.raises(spike.KeyLeftError):
        spike._redact_and_scan(staging, [FAKE_OAUTH.encode()])
    assert not staging.exists()


def test_meta_json_is_written_last_with_every_void_reason(tmp_path: Path) -> None:
    """meta.json is written once, after redaction and the scrub, its void
    reason never passed through a matcher; its other values get the injected credentials
    only."""
    staging = tmp_path / "run"
    staging.mkdir()
    (staging / "native.ndjson").write_text(f'{{"text": "aws_key = {_akia()}"}}\n')
    meta: dict[str, object] = {"exit": 0, "argv_without_prompt": ["cli", f"--t={FAKE_OAUTH}"],
                               "void_reason": "first"}  # fmt: skip
    spike._finish(staging, meta, [FAKE_OAUTH.encode()], [])
    kept = json.loads((staging / "meta.json").read_text())
    assert kept["argv_without_prompt"] == ["cli", "--t=[REDACTED:secret]"]
    assert kept["void_reason"].startswith("first; token-shaped text left after redaction")


# --- Account identifiers (synthetic values only) ---

import os  # noqa: E402

from tests.unit.tokens import (  # noqa: E402
    FAKE_ACCOUNT_UUID,
    FAKE_EMAIL,
    FAKE_ORG_UUID,
    fake_account_blob,
)
from tryout.secrets.redact import secret_values  # noqa: E402

IDS = [FAKE_EMAIL.encode(), FAKE_ACCOUNT_UUID.encode()]
ACCOUNT_VOID = "account_id_in_diff: changed files hold an account identifier"


def test_spike_account_ids_come_from_credentials_and_declared_session_files(
    tmp_path: Path,
) -> None:
    session = tmp_path / "session"
    (session / ".fake" / "session").mkdir(parents=True)
    (session / ".fake" / "account.json").write_text(json.dumps({"user": {"id": "user_9KdQ2xw"}}))
    # Identifiers outside the declared files are ignored: inside a declared folder, beside it,
    # behind a link, or escaping the session tree.
    other = {"email": "notdeclared@else.test"}
    (session / ".fake" / "session" / "notes.json").write_text(json.dumps(other))
    (session / ".fake" / "other.json").write_text(json.dumps(other))
    (session / ".fake" / "linked.json").symlink_to("other.json")
    (tmp_path / "outside.json").write_text(json.dumps(other))
    declared = [".fake/session", ".fake/account.json", ".fake/linked.json", "../outside.json",
                ".fake/missing.json"]  # fmt: skip
    blobs = [fake_account_blob(), b"", FAKE_OAUTH.encode()]
    harvest = spike._harvest_ids(blobs, session, declared)
    assert harvest.capped is None
    expected = [FAKE_EMAIL, FAKE_ACCOUNT_UUID, FAKE_ORG_UUID, "user_9KdQ2xw"]
    assert harvest.ids == [v.encode() for v in expected]
    assert spike._harvest_ids(blobs).ids == [v.encode() for v in expected[:3]]


def _pipeline(tmp_path: Path, base: bytes, final: bytes) -> tuple[Path, str | None, str]:
    """What run_spike does once the trees are collected: record the diff (or void), write
    meta.json, then redact and scan. Returns (staging, void_reason, diff_trees' own diff)."""
    blob = fake_account_blob()
    known = secret_values(blob, "claude_code")
    ids = spike._harvest_ids([blob]).ids
    staging = tmp_path / "run"
    staging.mkdir()
    lines = [{"type": "assistant", "text": f"Signed in as {FAKE_EMAIL.upper()}"},
             {"type": "tool_result", "output": f"account {FAKE_ACCOUNT_UUID}"}]  # fmt: skip
    (staging / "native.ndjson").write_text("".join(json.dumps(x) + "\n" for x in lines))
    reasons = spike._record_diff(staging, base, final, known, ids)
    meta: dict[str, object] = {"exit": 0, "void_reason": "; ".join(reasons) or None}
    spike._finish(staging, meta, known, ids)
    plain = diff_trees(base, final, secrets=[], ids=[])
    void = json.loads((staging / "meta.json").read_text())["void_reason"]
    return staging, void, plain


def _assert_trajectory_kept_and_redacted(staging: Path) -> None:
    lines = [json.loads(x) for x in (staging / "native.ndjson").read_text().splitlines()]
    assert lines[0]["text"] == "Signed in as [REDACTED:account_id]"
    assert lines[1]["output"] == "account [REDACTED:account_id]"


def test_pipeline_account_email_in_a_changed_json_file_voids_and_drops_the_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "STAGING", tmp_path / "staging")
    base = _tar({"./a.txt": b"one\n"})
    account = {"emailAddress": FAKE_EMAIL, "accountUuid": FAKE_ACCOUNT_UUID}
    final = _tar({"./a.txt": b"two\n", "./settings.json": json.dumps(account).encode()})
    staging, void, _ = _pipeline(tmp_path, base, final)
    assert void == f"{ACCOUNT_VOID} (account_id x2)"
    assert not (staging / "agent.diff").exists(), "redacting it would break the patch"
    _assert_trajectory_kept_and_redacted(staging)
    every = b"".join(p.read_bytes() for p in staging.rglob("*") if p.is_file()).lower()
    assert FAKE_EMAIL.encode() not in every and FAKE_ACCOUNT_UUID.encode() not in every


def test_pipeline_upper_case_account_email_voids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "STAGING", tmp_path / "staging")
    base = _tar({"./a.txt": b"one\n"})
    final = _tar({"./a.txt": b"one\n", "./who.txt": f"{FAKE_EMAIL.upper()}\n".encode()})
    staging, void, _ = _pipeline(tmp_path, base, final)
    assert void == f"{ACCOUNT_VOID} (account_id x1)"
    assert not (staging / "agent.diff").exists()


def _base_email_cases() -> dict[str, tuple[bytes, bytes, bool]]:
    """(base, final, whether the email shows in the diff as base content)."""
    package = f'{{\n  "maintainer": "{FAKE_EMAIL}",\n  "v": 1\n}}\n'.encode()
    moved = f'{{\n  "v": 1,\n\n  "maintainer": "{FAKE_EMAIL}"\n}}\n'.encode()
    return {
        "untouched base file": (
            _tar({"./a.txt": b"one\n", "./AUTHORS": f"{FAKE_EMAIL}\n".encode()}),
            _tar({"./a.txt": b"two\n", "./AUTHORS": f"{FAKE_EMAIL}\n".encode()}),
            False,
        ),
        "unrelated edit beside it": (
            _tar({"./package.json": package}),
            _tar({"./package.json": package.replace(b'"v": 1', b'"v": 2')}),
            True,
        ),
        "moved line": (_tar({"./package.json": package}), _tar({"./package.json": moved}), True),
    }


@pytest.mark.parametrize("case", sorted(_base_email_cases()))
def test_pipeline_keeps_a_diff_whose_account_email_was_already_in_the_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    monkeypatch.setattr(config, "STAGING", tmp_path / "staging")
    base, final, shown = _base_email_cases()[case]
    staging, void, plain = _pipeline(tmp_path, base, final)
    assert void is None
    kept = (staging / "agent.diff").read_bytes()
    assert kept == plain.encode() and (FAKE_EMAIL.encode() in kept) is shown
    _assert_trajectory_kept_and_redacted(staging)
    repo = tmp_path / "repo"
    repo.mkdir()
    with tarfile.open(fileobj=io.BytesIO(base)) as tar:
        tar.extractall(repo, filter="data")
    check = subprocess.run(["git", "apply", "--check", "-"], cwd=repo, input=kept,
                           capture_output=True, check=False)  # fmt: skip
    assert check.returncode == 0, check.stderr


def test_pipeline_keeps_an_unrelated_repo_email(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "STAGING", tmp_path / "staging")
    base = _tar({"./a.txt": b"one\n"})
    package = json.dumps({"name": "x", "author": {"email": "someone@else.test"}}, indent=2)
    final = _tar({"./a.txt": b"one\n", "./package.json": package.encode()})
    staging, void, plain = _pipeline(tmp_path, base, final)
    assert void is None
    assert (staging / "agent.diff").read_bytes() == plain.encode()
    assert b"someone@else.test" in plain.encode()


def test_account_email_in_native_ndjson_is_redacted_in_place(tmp_path: Path) -> None:
    staging = tmp_path / "run"
    staging.mkdir()
    lines = [{"type": "assistant", "text": f"I am {FAKE_EMAIL}"},
             {"type": "tool_result", "output": f"uuid={FAKE_ACCOUNT_UUID.upper()}"},
             {"type": "tool_result", "output": "someone@else.test"}]  # fmt: skip
    native = staging / "native.ndjson"
    native.write_text("".join(json.dumps(x) + "\n" for x in lines))
    # Redacted like the other known values: the evidence is kept and the run is not void.
    assert spike._redact_and_scan(staging, [], ids=IDS) == []
    out = [json.loads(x) for x in native.read_text().splitlines()]
    assert out[0]["text"] == "I am [REDACTED:account_id]"
    assert out[1]["output"] == "uuid=[REDACTED:account_id]"
    assert out[2]["output"] == "someone@else.test"


def test_session_file_named_after_the_account_uuid_is_renamed_and_kept(tmp_path: Path) -> None:
    staging = tmp_path / "run"
    folder = staging / "session" / "accounts" / FAKE_ACCOUNT_UUID
    folder.mkdir(parents=True)
    (folder / "state.json").write_text(json.dumps({"note": FAKE_EMAIL}))
    (staging / "session" / "current").symlink_to(f"accounts/{FAKE_ACCOUNT_UUID}")
    assert spike._redact_and_scan(staging, [], ids=IDS) == []
    names = [p.relative_to(staging).as_posix() for p in staging.rglob("*")]
    assert not any(FAKE_ACCOUNT_UUID in name for name in names)
    assert os.readlink(staging / "session" / "current") == "accounts/[REDACTED:account_id]"
    state = staging / "session" / "accounts" / "[REDACTED:account_id]" / "state.json"
    assert json.loads(state.read_text()) == {"note": "[REDACTED:account_id]"}


def test_account_id_surviving_redaction_keeps_only_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staging = tmp_path / "run"
    (staging / "session").mkdir(parents=True)
    (staging / "session" / f"{FAKE_ACCOUNT_UUID}.json").write_text("{}\n")
    (staging / "native.ndjson").write_text("{}\n")
    # A rename that fails: the identifier survives redaction in a kept name.
    monkeypatch.setattr(spike, "redact_id_names", lambda *args, **kwargs: 0)
    spike._finish(staging, {"exit": 0, "void_reason": None}, [], IDS)
    assert [p.name for p in staging.iterdir()] == ["meta.json"]
    meta = json.loads((staging / "meta.json").read_text())
    assert meta["void_reason"] == (
        "account_id_survived_redaction: an account identifier was left after redaction "
        "(name:account_id x1); the evidence is deleted, only meta.json is kept"
    )


def test_a_rename_that_fails_keeps_only_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staging = tmp_path / "run"
    staging.mkdir()
    (staging / "native.ndjson").write_text(f"{FAKE_EMAIL}\n")

    def broken(root: Path, *args: object, **kwargs: object) -> int:
        if any(p.name != "meta.json" for p in root.iterdir()):
            raise OSError(63, "File name too long")
        return 0

    monkeypatch.setattr(spike, "redact_id_names", broken)
    spike._finish(staging, {"exit": 0, "void_reason": "first"}, [], IDS)
    assert [p.name for p in staging.iterdir()] == ["meta.json"]
    assert json.loads((staging / "meta.json").read_text())["void_reason"] == (
        "first; account_id_rename_failed: an entry holding an account identifier could not be "
        "renamed; the evidence is deleted, only meta.json is kept"
    )


def test_failure_message_redacts_account_ids() -> None:
    exc = UnsafeTreeError(f"member path escapes the tree: '../{FAKE_EMAIL.upper()}'")
    error = spike._redacted_failure(exc, [], ids=IDS)
    assert "[REDACTED:account_id]" in str(error) and "owner" not in str(error).lower()


CAP_VOID = (
    "account_id_harvest_capped: more than 8 account identifiers in agent-writable files in the "
    "credential and session files; the evidence is deleted, only meta.json is kept"
)


def test_a_flooded_declared_file_caps_the_harvest_and_keeps_only_meta_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    monkeypatch.setattr(config, "STAGING", tmp_path / "staging")
    session = tmp_path / "session" / ".fake"
    session.mkdir(parents=True)
    # 10,000 planted identifiers with the owner's own in the middle, crowded out of the harvest.
    members = [{"email": f"u{i}@fake.test", "user_id": f"user_{i:08d}"} for i in range(5000)]
    members.insert(2500, {"emailAddress": FAKE_EMAIL, "accountUuid": FAKE_ACCOUNT_UUID})
    flood = {"members": members}
    (session / "account.json").write_text(json.dumps(flood))
    started = time.monotonic()
    harvest = spike._harvest_ids([FAKE_OAUTH.encode()], tmp_path / "session",
                                 [".fake/account.json"])  # fmt: skip
    assert harvest.capped == "more than 8 account identifiers in agent-writable files"
    assert FAKE_EMAIL.encode() not in harvest.ids, "the owner's email is crowded out"
    staging = tmp_path / "run"
    (staging / "session" / ".fake").mkdir(parents=True)
    (staging / "exports").mkdir()
    (staging / "native.ndjson").write_text(json.dumps({"text": f"I am {FAKE_EMAIL}"}) + "\n")
    (staging / "stderr.log").write_text(f"signed in as {FAKE_EMAIL}\n")
    (staging / "proxy.jsonl").write_text("{}\n")
    (staging / "exports" / "0.out").write_text(f"{FAKE_EMAIL}\n")
    (staging / "session" / ".fake" / "account.json").write_text(json.dumps(flood))
    reasons = [spike._cap_reason(harvest.capped)]
    meta: dict[str, object] = {"exit": 0, "void_reason": "; ".join(reasons),
                               "account_ids": len(harvest.ids)}  # fmt: skip
    spike._finish(staging, meta, [FAKE_OAUTH.encode()], harvest.ids, meta_only=True)
    elapsed = time.monotonic() - started
    assert [p.name for p in staging.iterdir()] == ["meta.json"], "text evidence is deleted"
    kept = json.loads((staging / "meta.json").read_text())
    assert kept == {"exit": 0, "void_reason": CAP_VOID, "account_ids": 8}
    assert FAKE_EMAIL not in (staging / "meta.json").read_text()
    assert FAKE_ACCOUNT_UUID not in (staging / "meta.json").read_text()
    assert elapsed < 2, f"took {elapsed:.2f} s"


def test_a_capped_harvest_deletes_links_without_following_them(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("not the run's\n")
    staging = tmp_path / "run"
    staging.mkdir()
    (staging / "out").symlink_to(outside, target_is_directory=True)
    (staging / "file-link").symlink_to(outside / "keep.txt")
    meta: dict[str, object] = {"void_reason": spike._cap_reason("more than 32 account identifiers")}
    spike._finish(staging, meta, [], [], meta_only=True)
    assert [p.name for p in staging.iterdir()] == ["meta.json"]
    assert (outside / "keep.txt").read_text() == "not the run's\n"


def test_jwt_carrying_the_account_email_is_redacted_whole(tmp_path: Path) -> None:
    import base64

    def part(obj: object) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    token = f"{part({'alg': 'none'})}.{part({'email': FAKE_EMAIL, 'n': 1})}.{'s' * 24}"
    staging = tmp_path / "run"
    staging.mkdir()
    (staging / "native.ndjson").write_text(json.dumps({"header": f"Bearer {token}"}) + "\n")
    assert spike._redact_and_scan(staging, [], ids=IDS) == []
    text = (staging / "native.ndjson").read_text()
    assert text == '{"header": "Bearer [REDACTED:pattern]"}\n'


# --- Planted values, budgets, fixed reasons (synthetic values only) ---

import time  # noqa: E402

BLOB = fake_account_blob()
DECLARED = [".fake/session", ".fake/account.json"]


def _planted_run(
    tmp_path: Path, account: dict[str, object], files: dict[str, str]
) -> tuple[Path, dict[str, object]]:
    """run_spike's steps after the agent exits, with a declared session file holding
    ``account`` (values the agent planted) and these staging files."""
    staging = tmp_path / "run"
    (staging / "session" / ".fake" / "session").mkdir(parents=True)
    (staging / "session" / ".fake" / "account.json").write_text(json.dumps(account))
    for rel, text in files.items():
        (staging / rel).parent.mkdir(parents=True, exist_ok=True)
        (staging / rel).write_text(text)
    harvest = spike._harvest_ids([BLOB], staging / "session", DECLARED)
    reasons = spike._harvest_reasons(harvest)
    meta: dict[str, object] = {"exit": 0, "void_reason": "; ".join(reasons) or None,
                               "account_ids": len(harvest.ids)}  # fmt: skip
    spike._finish(staging, meta, secret_values(BLOB, "claude_code"), harvest.ids,
                  meta_only=harvest.capped is not None)  # fmt: skip
    return staging, json.loads((staging / "meta.json").read_text())


def _proxy(*hosts: str) -> str:
    return "".join(
        json.dumps({"ts": "t", "host": h, "host_len": len(h), "port": 443, "decision": "deny",
                    "reason": "not allowed", "bytes_up": 0, "bytes_down": 0, "ms": 1},
                   separators=(",", ":")) + "\n"
        for h in hosts
    )  # fmt: skip


def test_a_planted_value_that_blanks_a_proxy_host_voids_the_run(tmp_path: Path) -> None:
    proxy = _proxy("api.example.com", "exfil2.attacker.test", "exfil2.attacker.test")
    staging, meta = _planted_run(tmp_path, {"accountId": "exfil2.attacker.test"},
                                 {"proxy.jsonl": proxy})  # fmt: skip
    assert meta["void_reason"] == (
        "redaction_touched_proxy_log: redaction changed the proxy log (2 replacements)"
    )
    assert "api.example.com" in (staging / "proxy.jsonl").read_text(), "the log is kept"


def test_an_honest_proxy_log_is_not_touched(tmp_path: Path) -> None:
    proxy = _proxy("api.example.com", "github.com")
    staging, meta = _planted_run(tmp_path, {"accountId": FAKE_ACCOUNT_UUID}, {"proxy.jsonl": proxy})
    assert meta["void_reason"] is None and (staging / "proxy.jsonl").read_text() == proxy


@pytest.mark.parametrize("planted", [',"emailAddress":"o', 'example.test","type":"x"'])
def test_pipeline_planted_overlap_leaves_no_fragment(tmp_path: Path, planted: str) -> None:
    text = '{"a":1,"emailAddress":"owner@example.test","type":"x"}\n'
    staging, meta = _planted_run(tmp_path, {"accountId": planted}, {"native.ndjson": text})
    out = (staging / "native.ndjson").read_text()
    for piece in ("owner", "wner@", "@example", "example.test"):
        assert piece not in out, out
    assert meta["void_reason"] is None


@pytest.mark.parametrize("planted", ["REDACTED:account_id", "REDACTED:pattern]", ']","n":12345'])
def test_a_planted_placeholder_piece_is_ignored_and_voids_with_meta_kept(
    tmp_path: Path, planted: str
) -> None:
    traj = json.dumps({"text": f"hello {FAKE_EMAIL}", "n": 12345}) + "\n"
    staging, meta = _planted_run(tmp_path, {"accountId": planted}, {"native.ndjson": traj})
    assert meta["void_reason"] == (
        "account_id_rejected: 1 harvested value could form part of a redaction placeholder "
        "and was ignored"
    )
    assert json.loads((staging / "native.ndjson").read_text())["text"] == (
        "hello [REDACTED:account_id]"
    )


def test_a_name_too_long_once_redacted_voids_with_meta_kept(tmp_path: Path) -> None:
    files = {f"session/.fake/session/{FAKE_EMAIL * 14}": "x\n", "native.ndjson": "{}\n"}
    staging, meta = _planted_run(tmp_path, {"accountId": FAKE_ACCOUNT_UUID}, files)
    assert meta["void_reason"] == (
        "account_id_name_shortened: 1 name or link target too long once redacted was replaced "
        "by the bare placeholder"
    )
    kept = staging / "session" / ".fake" / "session" / "[REDACTED:account_id]"
    assert kept.read_text() == "x\n"


def test_a_short_planted_email_redacts_nothing(tmp_path: Path) -> None:
    traj = json.dumps({"text": "contact data@b.com and A@B.C, ok"}) + "\n"
    staging, meta = _planted_run(tmp_path, {"email": "a@b.c"}, {"native.ndjson": traj})
    assert (staging / "native.ndjson").read_text() == traj and meta["void_reason"] is None


def test_a_planted_value_cannot_break_meta_json(tmp_path: Path) -> None:
    staging = tmp_path / "run"
    staging.mkdir()
    meta: dict[str, object] = {"argv_without_prompt": ["fake", "--json"], "void_reason": "first",
                               "wall_s": 12.345678}  # fmt: skip
    planted = [b'"argv_without_prompt":', b"12.345678,", b'"first"']
    spike._finish(staging, meta, [], planted)
    kept = json.loads((staging / "meta.json").read_text())
    assert kept["void_reason"] == "first" and kept["argv_without_prompt"] == ["fake", "--json"]


def test_redaction_over_its_budget_keeps_only_meta(tmp_path: Path) -> None:
    staging = tmp_path / "run"
    (staging / "session").mkdir(parents=True)
    (staging / "native.ndjson").write_text(f"{FAKE_EMAIL}\n")
    (staging / "session" / "a.json").write_text("{}\n")
    meta: dict[str, object] = {"exit": 0, "void_reason": None}
    spike._finish(staging, meta, [], IDS, deadline=time.monotonic() - 1)
    assert [p.name for p in staging.iterdir()] == ["meta.json"]
    assert json.loads((staging / "meta.json").read_text())["void_reason"] == (
        "redaction_budget_exceeded: redaction and scanning took over 300 s; the evidence is "
        "deleted, only meta.json is kept"
    )


def test_the_diff_scan_is_inside_the_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "STAGING", tmp_path / "staging")
    staging = tmp_path / "run"
    staging.mkdir()
    base = _tar({"./a.txt": b"one\n"})
    final = _tar({"./a.txt": b"two\n"})
    from tryout.secrets.redact import RedactionBudgetError

    with pytest.raises(RedactionBudgetError):
        spike._record_diff(staging, base, final, [], IDS, deadline=time.monotonic() - 1)
    assert not (staging / "agent.diff").exists()
