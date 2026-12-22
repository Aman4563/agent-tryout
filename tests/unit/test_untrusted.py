"""Every value derived from an agent-writable file is untrusted (synthetic values only).

Planted credentials, identifiers, file names and output must not erase a run, blank its proxy
log, rewrite a void reason or cost unbounded time or memory: the costly inputs have a
wall-clock bound.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import os
import random
import secrets as pysecrets
import subprocess
import sys
import tarfile
import time
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.unit.gitutil import diff_trees
from tests.unit.tokens import FAKE_ACCOUNT_UUID, FAKE_EMAIL, FAKE_OAUTH, fake_account_blob
from tryout import config, spike
from tryout.agents.base import get_adapter
from tryout.sandbox import collect
from tryout.secrets import redact
from tryout.secrets.redact import (
    SECRET_FIELDS,
    Redactor,
    harvest_account_ids,
    scan_tree,
    secret_values,
)

BLOB = fake_account_blob()
FIELDS = SECRET_FIELDS["claude_code"]
KNOWN = secret_values(BLOB, "claude_code")
IDS = [FAKE_EMAIL.encode(), FAKE_ACCOUNT_UUID.encode()]
META_ONLY = "the evidence is deleted, only meta.json is kept"
MIB = 1 << 20


def _tar(files: dict[str, bytes | None], links: dict[str, str] | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            if data is None:
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                tar.addfile(info)
                continue
            info.size = len(data)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(data))
        for name, target in (links or {}).items():
            info = tarfile.TarInfo(name)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            tar.addfile(info)
    return buf.getvalue()


def _staging(tmp_path: Path, files: dict[str, str]) -> Path:
    staging = tmp_path / "run"
    (staging / "session").mkdir(parents=True)
    for rel, text in files.items():
        (staging / rel).parent.mkdir(parents=True, exist_ok=True)
        (staging / rel).write_text(text)
    return staging


def _conclude(
    staging: Path,
    after: bytes | None,
    *,
    before: bytes = BLOB,
    session_paths: tuple[str, ...] = (),
    reasons: tuple[str, ...] = (),
    meta_only: bool = False,
    base_tar: bytes | None = None,
    final_tar: bytes | None = None,
) -> dict[str, object]:
    """run_spike's steps once the agent has exited and its output is collected."""
    spike._conclude(
        staging,
        cli="claude_code",
        fields=FIELDS,
        before=[before],
        after=after,
        session_paths=list(session_paths),
        base_tar=base_tar,
        final_tar=final_tar,
        meta={"exit": 0, "argv_without_prompt": ["claude", "-p"]},
        reasons=list(reasons),
        meta_only=meta_only,
    )
    meta: dict[str, object] = json.loads((staging / "meta.json").read_text())
    return meta


def _opaque(n: int, *, seed: int) -> str:
    """A synthetic high-entropy value, made at run time (never a literal in the repo)."""
    rng = random.Random(seed)
    return "".join(rng.choice("ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789")
                   for _ in range(n))  # fmt: skip


def _every_byte(root: Path) -> bytes:
    return b"".join(p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file())


# --- Values read back from the agent-writable credential file ---


def test_every_adapter_declares_the_secret_fields_of_its_credential_file() -> None:
    for name in ("claude_code", "grok", "opencode", "fake"):
        fields = get_adapter(name).secret_fields
        assert fields and all(isinstance(f, str) and f for f in fields), name
    for name in ("claude_code", "grok", "opencode"):
        assert get_adapter(name).secret_fields == SECRET_FIELDS[name]


def test_readback_takes_only_the_listed_secret_fields() -> None:
    rotated = "rot-" + "r7Kx2Qp" * 6
    after = {
        "claudeAiOauth": {"accessToken": FAKE_OAUTH, "refreshToken": rotated,
                          "scopes": ["user:inference"], "apiToken": "u" * 40},
        "notes": "n" * 40,
        "sessionSecret": "s" * 40,
    }  # fmt: skip
    found = redact.readback_secret_values(json.dumps(after).encode(), FIELDS, KNOWN)
    assert found.values == [rotated.encode()], "unlisted names (apiToken, sessionSecret) give none"
    assert found.capped is None and not found.rejected


def test_an_unchanged_readback_gives_nothing_new() -> None:
    found = redact.readback_secret_values(BLOB, FIELDS, KNOWN)
    assert found.values == [] and found.capped is None and not found.rejected


def test_readback_that_is_not_json_gives_no_whitespace_tokens() -> None:
    blob = " ".join(pysecrets.token_hex(8) for _ in range(100)).encode()
    found = redact.readback_secret_values(blob, FIELDS, KNOWN)
    assert found.values == []
    assert found.capped == "the file is not a JSON credential file"
    deep = b"[" * 100_000 + b"]" * 100_000  # too deep for the JSON parser
    assert redact.readback_secret_values(deep, FIELDS, KNOWN).capped == (
        "the file is not a JSON credential file"
    )


@pytest.mark.parametrize(
    ("values", "cap"),
    [
        ([f"tok-{i:02d}-" + "k" * 20 for i in range(9)], "more than 8 new secret values"),
        (["v" * 513], "a secret value over 512 bytes"),
    ],
    ids=["nine new values", "513 bytes"],
)
def test_readback_caps_fail_closed(values: list[str], cap: str) -> None:
    doc = {"claudeAiOauth": [{"refreshToken": v} for v in values]}
    found = redact.readback_secret_values(json.dumps(doc).encode(), FIELDS, KNOWN)
    assert found.capped == cap
    assert len(found.values) <= redact.MAX_READBACK_SECRETS


def test_readback_accepts_eight_new_values_of_16_to_512_bytes() -> None:
    values = ["a" * 15 + "1", "b" * 511 + "2", *[f"tok-{i}-" + "q" * 20 for i in range(6)]]
    doc = {"x": [{"refresh_token": v} for v in values]}
    found = redact.readback_secret_values(json.dumps(doc).encode(), FIELDS, KNOWN)
    assert found.capped is None and not found.rejected
    assert found.values == [v.encode() for v in values]


@pytest.mark.parametrize(
    ("value", "why"),
    [
        ("REDACTED", "length"),
        ("abc", "length"),
        ("x[REDACTED:secret]yyyyyyyy", "placeholder"),
        ("ACTED:account_id", "placeholder"),  # a piece of [REDACTED:account_id]
        ("redacted-but-long-enough", "placeholder"),
        ("prefix-ReDaCtEd:pattern-x", "placeholder"),
        ("withheld: this file held token", "whitespace"),
    ],
)
def test_readback_values_that_cannot_be_matched_safely_are_rejected(value: str, why: str) -> None:
    doc = {"claudeAiOauth": {"accessToken": FAKE_OAUTH, "refreshToken": value}}
    found = redact.readback_secret_values(json.dumps(doc).encode(), FIELDS, KNOWN)
    assert found.values == [] and found.capped is None
    assert found.rejected == {why: 1}


@pytest.mark.parametrize("n", [16_000, 61_000])
def test_a_flood_of_readback_tokens_costs_no_matcher_time(n: int) -> None:
    """When every token of the file was matched, 16,000 of them took 21.6 s per matcher build
    and 61,000 did not finish in 11 CPU-minutes."""
    tokens = [pysecrets.token_hex(8) for _ in range(n)]
    shapes = {
        "not json": " ".join(tokens).encode(),
        "json, listed field": json.dumps([{"refreshToken": t} for t in tokens]).encode(),
    }
    honest = "lorem ipsum dolor sit amet " * (MIB // 27)
    started = time.monotonic()
    for blob in shapes.values():
        blob = blob[: config.MAX_CREDENTIAL_BYTES]
        found = redact.readback_secret_values(blob, FIELDS, KNOWN)
        assert found.capped is not None and len(found.values) <= 8
        redactor = Redactor(KNOWN, untrusted=found.values, ids=IDS)
        redactor.redact_text(honest + " " + tokens[-1])
    elapsed = time.monotonic() - started
    assert elapsed < 5, f"took {elapsed:.2f} s"


def test_a_rotated_token_in_the_readback_is_redacted_and_the_run_kept(tmp_path: Path) -> None:
    rotated = "sk-ant-" + "ort01-" + "Rr9_" * 12
    after = json.dumps({"claudeAiOauth": {"accessToken": FAKE_OAUTH, "refreshToken": rotated}})
    traj = json.dumps({"text": f"new token {rotated} and {base64.b64encode(rotated.encode())!r}"})
    staging = _staging(tmp_path, {"native.ndjson": traj + "\n"})
    meta = _conclude(staging, after.encode())
    assert meta["void_reason"] is None
    out = (staging / "native.ndjson").read_text()
    assert rotated not in out and rotated[:24] not in out and "[REDACTED:secret]" in out


PLANTED = {
    "honest read-back": (BLOB, "all good", None),
    "refreshToken REDACTED, agent prints REDACTED": (
        json.dumps({"claudeAiOauth": {"accessToken": FAKE_OAUTH, "refreshToken": "REDACTED"}}),
        "the word REDACTED",
        "readback_secret_rejected",
    ),
    "refreshToken REDACTED, honest Bearer in the trajectory": (
        json.dumps({"claudeAiOauth": {"accessToken": FAKE_OAUTH, "refreshToken": "REDACTED"}}),
        "curl -H 'Authorization: Bearer " + "A" * 30 + "'",
        "readback_secret_rejected",
    ),
    "refreshToken REDACTED:secret, agent prints the token": (
        json.dumps(
            {"claudeAiOauth": {"accessToken": FAKE_OAUTH, "refreshToken": "REDACTED:secret"}}
        ),
        "token " + FAKE_OAUTH,
        "readback_secret_rejected",
    ),
    "a long placeholder piece, agent prints a pattern": (
        json.dumps({"claudeAiOauth": {"refreshToken": "zz[REDACTED:pattern]zz-long"}}),
        "Bearer " + "B" * 40,
        "readback_secret_rejected",
    ),
    "non-JSON read-back of placeholders": (
        "[REDACTED:secret] [REDACTED:residue]",
        "echo [REDACTED:secret]",
        "readback_secret_capped",
    ),
}


@pytest.mark.parametrize("case", sorted(PLANTED))
def test_planted_readback_values_never_erase_the_run(tmp_path: Path, case: str) -> None:
    """Matched as secrets, each of these values deleted the run with no meta.json."""
    after, traj, code = PLANTED[case]
    staging = _staging(tmp_path, {"native.ndjson": json.dumps({"text": traj}) + "\n"})
    started = time.monotonic()
    raw = after if isinstance(after, bytes) else after.encode()
    meta = _conclude(staging, raw)
    assert time.monotonic() - started < 5
    reason = meta["void_reason"]
    if code is None:
        assert reason is None
    else:
        assert isinstance(reason, str) and reason.startswith(code + ":"), reason
    if code == "readback_secret_capped":
        assert [p.name for p in staging.iterdir()] == ["meta.json"]
    else:
        assert (staging / "native.ndjson").is_file(), "the evidence is kept"
    assert FAKE_OAUTH.encode() not in _every_byte(staging)


def test_readback_over_its_caps_keeps_only_meta(tmp_path: Path) -> None:
    doc = {"claudeAiOauth": [{"refreshToken": f"tok-{i:02d}-" + "k" * 20} for i in range(9)]}
    staging = _staging(tmp_path, {"native.ndjson": '{"t": 1}\n', "stderr.log": "x\n"})
    meta = _conclude(staging, json.dumps(doc).encode())
    assert [p.name for p in staging.iterdir()] == ["meta.json"]
    assert meta["void_reason"] == (
        "readback_secret_capped: the credential file read back after the run went over a cap "
        f"(more than 8 new secret values); {META_ONLY}"
    )


def test_a_file_auth_cli_must_declare_its_secret_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tryout.agents import fake
    from tryout.sandbox import toy

    def no_docker() -> str:
        raise AssertionError("the check must come before any container work")

    monkeypatch.setattr(config, "STAGING", tmp_path / "staging")
    monkeypatch.setattr(toy, "toy_image", no_docker)

    decision = fake.FakeAdapter.decision

    def file_auth(self: fake.FakeAdapter) -> object:
        d = decision(self)
        auth = d.auth.model_copy(update={"kind": "file", "env_name": None,
                                         "file_rel": ".fake/credentials.json"})  # fmt: skip
        return d.model_copy(update={"auth": auth})

    monkeypatch.setattr(fake.FakeAdapter, "decision", file_auth)
    monkeypatch.setattr(fake.FakeAdapter, "secret_fields", frozenset())
    with pytest.raises(spike.SpikeError, match="declares no secret fields"):
        spike.run_spike("fake", "trivial", "enforce", record=False, model="noop",
                        secret_override={".fake/credentials.json": "{}"})  # fmt: skip


# --- Every matcher pass inside the time budget; planted values linear ---

KIB = 1024


def _planted_ids(values: list[str]) -> list[bytes]:
    doc = json.dumps({"members": [{"user_id": v} for v in values]}).encode()
    harvest = harvest_account_ids([BLOB], [], read_back=[doc])
    assert harvest.capped is None and not harvest.rejected
    return harvest.ids


def _worst(kind: str, length: int) -> tuple[list[str], str, list[str]]:
    """Planted values whose encoded forms are long period-1 runs."""
    tail = "ABCDEGHI"
    if kind == "hex":
        planted = ["f" * (length - 1) + c for c in tail]
        return planted, "6", [v.encode().hex() for v in planted]
    if kind == "hexgap":
        planted = ["f" * (length - 1) + c for c in tail]
        return planted, "6 ", [v.encode().hex() for v in planted]
    if kind == "url":
        planted = ["!" * (length - 2) + c + "z" for c in tail]
        return planted, "%21", [urllib.parse.quote(v, safe="") for v in planted]
    planted = ["\x00" * (length - 2) + "a" + c for c in "BCDEFGHI"]
    return planted, "A", [base64.b64encode(v.encode()).decode() for v in planted]


@pytest.mark.parametrize("length", [128, 320])
@pytest.mark.parametrize("kind", ["hex", "hexgap", "url", "b64"])
def test_planted_values_cost_linear_time_whatever_their_shape(kind: str, length: int) -> None:
    """Before matching was linear, 8 planted 320-byte values cost 122-139 s/MiB (hex) and
    67-77 s/MiB (URL)."""
    planted, filler, tails = _worst(kind, length)
    redactor = Redactor(KNOWN, ids=_planted_ids(planted))
    text = filler * (MIB // len(filler)) + " " + " ".join(tails)
    # CPU time of this thread: a busy machine does not count against the matching.
    started = time.thread_time()
    out, _ = redactor.redact_text(text)
    elapsed = time.thread_time() - started
    assert elapsed < 4, f"{kind}/{length}: {elapsed:.2f} s per MiB"
    if length <= 128:
        assert all(t not in out for t in tails), "values up to 128 bytes: every form matched"
    else:
        assert all(t in out for t in tails), "longer planted values are matched literally only"


def test_a_planted_value_over_128_bytes_is_matched_literally_only() -> None:
    value = "Zq9x-" * 30  # 150 bytes
    redactor = Redactor([], ids=[value.encode()])
    b64 = base64.b64encode(value.encode()).decode()
    hexed = value.encode().hex()
    out, _ = redactor.redact_text(f"a {value} b {value.upper()} c {b64} d {hexed}")
    assert out == f"a [REDACTED:account_id] b [REDACTED:account_id] c {b64} d {hexed}"


def test_the_deadline_is_checked_within_a_segment(tmp_path: Path) -> None:
    """overshoot.py: one 4 MiB segment overshot a 1 s deadline by 487.8 s."""
    planted, filler, tails = _worst("hex", 128)
    path = tmp_path / "native.ndjson"
    path.write_text(" ".join(tails) + " " + filler * (4 * MIB) + "\n")
    redactor = Redactor(KNOWN, ids=_planted_ids(planted), deadline=time.monotonic() + 0.5)
    started = time.monotonic()
    with contextlib.suppress(redact.RedactionBudgetError):
        redactor.redact_file(path)
    overshoot = time.monotonic() - started - 0.5
    assert overshoot < 1.5, f"overshot by {overshoot:.2f} s"


def test_segments_are_windows_of_at_most_256_kib() -> None:
    redactor = Redactor(KNOWN, ids=IDS)
    sizes = [len(s) for s in redactor.segments(io.BytesIO(b"lorem ipsum " * (3 * MIB // 12)))]
    assert len(sizes) > 10 and max(sizes) <= 256 * KIB


def test_matcher_builds_are_inside_the_deadline() -> None:
    past = time.monotonic() - 1
    with pytest.raises(redact.RedactionBudgetError):
        Redactor(KNOWN, ids=IDS, deadline=past)


def test_the_identifier_harvest_is_inside_the_deadline(tmp_path: Path) -> None:
    declared = tmp_path / "account.ndjson"
    declared.write_text("".join(json.dumps({"n": i}) + "\n" for i in range(50_000)))
    with pytest.raises(redact.RedactionBudgetError):
        harvest_account_ids([BLOB], [declared], deadline=time.monotonic() - 1)


def test_the_post_run_steps_start_the_budget_before_the_harvest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(spike, "REDACTION_BUDGET_S", 0)
    staging = _staging(tmp_path, {"native.ndjson": '{"t": 1}\n'})
    meta = _conclude(staging, BLOB)
    assert [p.name for p in staging.iterdir()] == ["meta.json"]
    assert meta["void_reason"] == (
        f"redaction_budget_exceeded: redaction and scanning took over 0 s; {META_ONLY}"
    )


# --- No pass may change proxy.jsonl without voiding ---


def _proxy_line(host: str) -> str:
    record = {"ts": "t", "host": host, "host_len": len(host), "port": 443, "decision": "allow",
              "reason": "x", "bytes_up": 9000, "bytes_down": 1, "ms": 5}  # fmt: skip
    return json.dumps(record, separators=(",", ":"))


@pytest.mark.parametrize("traj", ["api_key: {host}", "password={host}"])
def test_the_scrub_changing_the_proxy_log_voids_the_run(tmp_path: Path, traj: str) -> None:
    """The scrub blanks a host the agent made look like a credential, so the run is void: the
    host it reached must not vanish from the log unnoticed."""
    host = "k3x9q2m7z8w4v1b6p5n0.attacker.test"
    proxy = _proxy_line("api.example.com") + "\n" + _proxy_line(host) + "\n"
    staging = _staging(tmp_path, {"native.ndjson": json.dumps({"text": traj.format(host=host)})
                                  + "\n", "proxy.jsonl": proxy})  # fmt: skip
    spike._finish(staging, {"exit": 0, "void_reason": None}, KNOWN, IDS)
    meta = json.loads((staging / "meta.json").read_text())
    changed = (staging / "proxy.jsonl").read_text() != proxy
    assert changed, "the residue pass still redacts the flagged value everywhere"
    assert "redaction_touched_proxy_log: redaction changed the proxy log" in meta["void_reason"]


def test_fixed_top_level_names_are_never_renamed(tmp_path: Path) -> None:
    staging = _staging(tmp_path, {"proxy.jsonl": _proxy_line("api.example.com") + "\n",
                                  "native.ndjson": '{"t": 1}\n'})  # fmt: skip
    residue = Redactor([b"proxy.json", b"native.ndjs"], patterns=False, literal=True)
    redact._redact_names(staging, [residue], spike.FIXED_NAMES, drop=False, fallback="x")
    assert (staging / "proxy.jsonl").is_file() and (staging / "native.ndjson").is_file()


# --- An agent-triggerable failure keeps meta.json ---


def test_a_readback_over_1_mib_keeps_only_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def over_cap(box: object, rel: str) -> bytes:
        raise collect.CollectError("collecting docker output exceeded 1048576 bytes")

    monkeypatch.setattr(spike, "_read_home_file", over_cap)
    after = spike._read_back(object(), ".grok/auth.json")
    assert after is None
    staging = _staging(tmp_path, {"native.ndjson": '{"t": 1}\n'})
    meta = _conclude(staging, after)
    assert [p.name for p in staging.iterdir()] == ["meta.json"]
    assert meta["void_reason"] == (
        "readback_unreadable: the credential file read back after the run could not be read "
        f"whole; {META_ONLY}"
    )


@pytest.mark.parametrize(
    ("files", "links", "code"),
    [
        ({"./.fake/A": b"x", "./.fake/a": b"y"}, None, "path_collision"),
        ({"./.fake/.git/x": b"x"}, None, "git_metadata"),
        ({"./.fake/ok": b"x"}, {"./.fake/out": "../../../etc/passwd"}, "link_escapes"),
    ],
    ids=["case-colliding names", "git metadata", "link outside"],
)
def test_a_refused_session_tree_keeps_only_meta(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    files: dict[str, bytes | None],
    links: dict[str, str] | None,
    code: str,
) -> None:
    """A session tree extract_tree refuses is the agent's doing: a fixed code, never an error
    that deletes the run."""
    monkeypatch.setattr(collect, "home_tar", lambda container, paths, dest: _tar(files, links))
    staging = _staging(tmp_path, {"native.ndjson": '{"t": 1}\n'})
    found = spike._collect_session("agent", [".fake"], staging / "session")
    assert found == code
    assert list((staging / "session").iterdir()) == [], "a partial extraction is removed"
    meta = _conclude(staging, BLOB, reasons=(spike._session_reason(found),), meta_only=True)
    assert [p.name for p in staging.iterdir()] == ["meta.json"]
    assert meta["void_reason"] == (
        f"session_tree_refused: the session files could not be collected safely ({code}); "
        f"{META_ONLY}"
    )
    assert b".fake" not in (staging / "meta.json").read_bytes()


def test_a_path_only_gitleaks_hit_keeps_only_meta(tmp_path: Path) -> None:
    """A .p12 file in the session tree: gitleaks flags its path, no line to redact."""
    staging = _staging(tmp_path, {"session/.fake/cert.p12": "x\n", "native.ndjson": '{"t": 1}\n'})
    spike._finish(staging, {"exit": 0, "void_reason": None}, KNOWN, IDS)
    assert [p.name for p in staging.iterdir()] == ["meta.json"]
    reason = json.loads((staging / "meta.json").read_text())["void_reason"]
    assert reason == (
        "scrub_incomplete: token-shaped text could not be redacted (gitleaks:pkcs12-file x1); "
        f"{META_ONLY}"
    )


def test_a_known_token_in_a_file_name_is_renamed_not_deleted(tmp_path: Path) -> None:
    staging = _staging(tmp_path, {f"session/cred-{FAKE_OAUTH}.txt": "x\n",
                                  "native.ndjson": '{"t": 1}\n'})  # fmt: skip
    (staging / "session" / "link").symlink_to(f"cred-{FAKE_OAUTH}.txt")
    spike._finish(staging, {"exit": 0, "void_reason": None}, KNOWN, IDS)
    names = sorted(p.name for p in (staging / "session").iterdir())
    assert names == ["cred-[REDACTED:secret].txt", "link"]
    assert os.readlink(staging / "session" / "link") == "cred-[REDACTED:secret].txt"
    assert json.loads((staging / "meta.json").read_text())["void_reason"] is None


def test_a_crash_while_redacting_keeps_only_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def crash(*args: object, **kwargs: object) -> list[str]:
        raise RuntimeError(f"gitleaks crashed on {FAKE_EMAIL}")

    monkeypatch.setattr(spike, "_redact_and_scan", crash)
    staging = _staging(tmp_path, {"native.ndjson": f"{FAKE_EMAIL}\n"})
    spike._finish(staging, {"exit": 0, "void_reason": None}, KNOWN, IDS)
    assert [p.name for p in staging.iterdir()] == ["meta.json"]
    assert json.loads((staging / "meta.json").read_text())["void_reason"] == (
        f"redaction_failed: RuntimeError while redacting or scanning; {META_ONLY}"
    )


# --- Streaming cuts: no match may be split, so no fragment and no survivor ---


def test_a_chain_of_known_tokens_across_a_cut_leaves_no_fragment(tmp_path: Path) -> None:
    token = "sk-ant-" + "oat01-" + "Zq9_x7Lp" * 8
    redactor = Redactor([token.encode()])
    reps = 5 * redactor.hold // (len(token) + 1) + 10
    path = tmp_path / "native.ndjson"
    for lead in range(0, 160, 23):
        path.write_text("x" * (redact._STREAM_CHUNK - 3 * redactor.hold + lead) + " "
                        + " ".join([token] * reps) + "\n")  # fmt: skip
        redactor.redact_file(path)
        out = path.read_text()
        pieces = [token[i : i + 12] for i in range(13, len(token) - 11)]
        assert not [p for p in pieces if p in out], lead
        assert not redactor.find_secret(out)


def test_a_known_token_inside_a_long_bearer_token_at_a_cut_leaves_no_fragment(
    tmp_path: Path,
) -> None:
    token = _opaque(40, seed=3)  # a known value, not shaped like a token
    redactor = Redactor([token.encode()])
    path = tmp_path / "native.ndjson"
    for lead in range(0, 120, 17):
        run = "A" * (2 * redactor.hold - 30 + lead)
        path.write_text("x" * (redact._STREAM_CHUNK - 3 * redactor.hold) + " Bearer " + run
                        + token + "B" * (3 * redactor.hold) + "\n")  # fmt: skip
        redactor.redact_file(path)
        out = path.read_text()
        pieces = [token[i : i + 12] for i in range(len(token) - 11)]
        assert not [p for p in pieces if p in out], lead


# --- Void reasons are fixed codes, written after redaction, never matched ---


def test_a_planted_value_cannot_erase_a_void_reason(tmp_path: Path) -> None:
    """A void reason passed through the matchers would become [REDACTED:account_id]."""
    whole = (
        "redaction_budget_exceeded:redactionandscanningtookover300s;theevidenceisdeleted,"
        "onlymeta.jsoniskept"
    )
    account = {"members": [{"user_id": "redaction_budget_exceeded"},
                           {"user_id": "account_id_rejected"}, {"accountId": whole}]}  # fmt: skip
    staging = _staging(tmp_path, {"session/.fake/account.json": json.dumps(account),
                                  "native.ndjson": "{}\n"})  # fmt: skip
    harvest = spike._harvest_ids([BLOB], staging / "session", [".fake/account.json"])
    assert whole.encode() in harvest.ids and b"redaction_budget_exceeded" in harvest.ids
    meta: dict[str, object] = {"exit": 0, "void_reason": None}
    spike._finish(staging, meta, KNOWN, harvest.ids, deadline=time.monotonic() - 1)
    kept = json.loads((staging / "meta.json").read_text())
    assert kept["void_reason"] == (
        f"redaction_budget_exceeded: redaction and scanning took over 300 s; {META_ONLY}"
    )


def test_void_reasons_hold_no_agent_chosen_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "STAGING", tmp_path / "staging")
    staging = tmp_path / "run"
    staging.mkdir()
    value = _opaque(32, seed=4)  # a known value no token pattern matches
    base = _tar({"./a.txt": b"one\n"})
    leak = _tar({"./a.txt": b"one\n", "./leak-planted-name.txt": f"see {value}\n".encode()})
    bad = _tar({"./a.txt": b"one\n", "./planted/.GIT/x": b"x"})
    reasons = spike._record_diff(staging, base, leak, [value.encode()], IDS)
    assert reasons == ["secret_in_diff: changed files hold a secret (secret x1)"]
    reasons = spike._record_diff(staging, base, bad, KNOWN, IDS)
    assert reasons == ["tree_refused: a collected tree was refused (git_metadata)"]
    assert not (staging / "agent.diff").exists()


# --- Merged spans leave no known form, and a clean diff is kept ---


def test_span_merge_fuzz_leaves_no_known_form_and_is_idempotent() -> None:
    token = "sk-ant-" + "oat01-" + "Qx7_" * 15
    blob = json.dumps({"claudeAiOauth": {"accessToken": token},
                       "oauthAccount": {"emailAddress": FAKE_EMAIL,
                                        "accountUuid": FAKE_ACCOUNT_UUID}}).encode()  # fmt: skip
    planted = ['l":"owner@ex', 'example.test","t', 'Uuid":"5f0c1a2b', "Bearer_x" + "Z" * 12]
    ids = harvest_account_ids([blob], []).ids + [p.encode() for p in planted]
    redactor = Redactor(secret_values(blob, "claude_code"), ids=ids)
    pieces = [FAKE_EMAIL, FAKE_EMAIL.upper(), FAKE_ACCOUNT_UUID, FAKE_ACCOUNT_UUID.replace("-", ""),
              token, token[:24], base64.b64encode(FAKE_EMAIL.encode()).decode(), "Bearer ",
              "A" * 22, "eyJ" + "a" * 11 + "." + "b" * 11 + "." + "c" * 11, "xai-" + "B" * 21,
              '"', ":", ",", " ", "\n", '{"email":"', "l", "example", ".test", "[REDACTED:", "]",
              "Uuid", "sk-ant-oat01-", "x"]  # fmt: skip
    rng = random.Random(5)
    started = time.monotonic()
    for _ in range(20_000):
        s = "".join(rng.choice(pieces) for _ in range(rng.randint(1, 14)))
        out, _ = redactor.redact_text(s)
        left = [k for k, _, _ in redactor.matches(out) if k in ("secret", "account_id")]
        assert not left, (s, out)
        assert redactor.redact_text(out)[0] == out
    assert time.monotonic() - started < 30


def test_a_kept_diff_with_a_base_identifier_still_applies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "STAGING", tmp_path / "staging")
    base = {"./README.md": f"maintainer: {FAKE_EMAIL}\nline2\n".encode()}
    final = {"./README.md": f"maintainer: {FAKE_EMAIL}\nline2 changed\n".encode(),
             "./new.txt": b"hello\n"}  # fmt: skip
    staging = _staging(tmp_path, {"native.ndjson": json.dumps({"t": FAKE_EMAIL}) + "\n"})
    meta = _conclude(staging, BLOB, base_tar=_tar(dict(base)), final_tar=_tar(dict(final)))
    diff = diff_trees(_tar(dict(base)), _tar(dict(final)), secrets=KNOWN, ids=IDS)
    kept = (staging / "agent.diff").read_text()
    assert hashlib.sha256(kept.encode()).digest() == hashlib.sha256(diff.encode()).digest()
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_bytes(base["./README.md"])
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    argv = ["git", "-C", str(repo), "apply", "--check", str(staging / "agent.diff")]
    check = subprocess.run(argv, capture_output=True, text=True)
    assert check.returncode == 0, check.stderr
    assert meta["void_reason"] is None
    assert FAKE_EMAIL not in (staging / "native.ndjson").read_text()


def test_too_many_residue_values_keep_only_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(redact, "MAX_RESIDUE_VALUES", 3)
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
    akia = ["AKIA" + "".join(pysecrets.choice(alphabet) for _ in range(16)) for _ in range(6)]
    keys = "".join(f'KEY{i} = "{key}"\n' for i, key in enumerate(akia))
    staging = _staging(tmp_path, {"native.ndjson": json.dumps({"text": keys}) + "\n"})
    spike._finish(staging, {"exit": 0, "void_reason": None}, KNOWN, IDS)
    assert [p.name for p in staging.iterdir()] == ["meta.json"]
    assert json.loads((staging / "meta.json").read_text())["void_reason"] == (
        f"scrub_capped: more than 3 token-shaped values were left after redaction; {META_ONLY}"
    )


def test_the_readback_findings_are_their_own_kind(tmp_path: Path) -> None:
    rotated = "rot-" + "r7Kx2Qp" * 6
    (tmp_path / "a.log").write_text(f"x {rotated}\n")
    found = scan_tree(tmp_path, KNOWN, untrusted=[rotated.encode()])
    assert [(f.path, f.kind, f.fingerprint) for f in found] == [("a.log", "readback_secret", "")]


def test_the_linear_matcher_covers_every_gap_tolerant_regex_match() -> None:
    """The find-based matcher over the squeezed window finds what the gap-tolerant regex of
    the same forms finds (whitespace gaps of up to 4 characters, none of 5 or more)."""
    rng = random.Random(11)
    for _ in range(1500):
        value = "".join(rng.choice("abAB01-_.") for _ in range(rng.randint(16, 40)))
        matcher = redact._value_matcher(value, "readback_secret")
        forms = [form for form, _ in matcher.tolerant]
        regex = redact._alternation(set(), set(forms))
        assert regex is not None
        pieces = [value, value[:24], *forms[:3], "x", " ", "  ", "\n", "     ", "\t\t", "ab", "B"]
        text = ""
        for _ in range(rng.randint(1, 12)):
            piece = rng.choice(pieces)
            if rng.random() < 0.3 and len(piece) > 2:  # break it with a gap
                at = rng.randrange(1, len(piece))
                piece = piece[:at] + rng.choice([" ", "\n ", "    ", "      ", "\r\n"]) + piece[at:]
            text += piece
        covered = set()
        for start, end, _ in matcher.spans(redact._View(text)):
            covered.update(range(start, end))
        for m in regex.finditer(text):
            assert set(range(m.start(), m.end())) <= covered, (value, text, m.span())
        for start, end, _ in matcher.spans(redact._View(text)):
            squeezed = redact._WS.sub("", text[start:end])
            assert any(form in squeezed for form in forms), "a span is made of forms"
            assert not redact._LONG_WS.search(text[start:end])


# --- gitleaks' memory and report are bounded; a killed gitleaks keeps meta ---

_B32 = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"


def _akia_flood(root: Path, mib: float, *, seed: int = 2) -> Path:
    """Lines shaped like AWS access key IDs: one gitleaks finding per 21 bytes (synthetic)."""
    rng = random.Random(seed)
    lines = ("AKIA" + "".join(rng.choice(_B32) for _ in range(16))
             for _ in range(int(mib * MIB) // 21))  # fmt: skip
    root.mkdir(parents=True, exist_ok=True)
    (root / "flood.txt").write_text("\n".join(lines) + "\n")
    return root


_FLOOD_PROBE = r"""
import json, resource, sys, time
from pathlib import Path
from tryout.secrets import redact
def own_peak():
    # Linux keeps the forking process's peak RSS across exec in ru_maxrss (pytest's, here), so
    # read this process's own high-water mark; macOS does not carry it over.
    try:
        with open("/proc/self/status") as status:
            for line in status:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        pass
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
redact.GITLEAKS_MAX_BYTES = int(sys.argv[2])
parsed = []
real_loads = json.loads
def loads(data, *args, **kwargs):
    parsed.append(len(data))
    return real_loads(data, *args, **kwargs)
redact.json.loads = loads
started = time.monotonic()
try:
    redact._gitleaks_hits(Path(sys.argv[1]), redact.Redactor([]))
    code = None
except redact.RedactionLimitError as exc:
    code = exc.code
elapsed = time.monotonic() - started
redact.json.loads = real_loads
unit = 1 if sys.platform == "darwin" else 1024
print(json.dumps({"code": code, "elapsed": elapsed, "parsed": parsed,
                  "self": own_peak(),
                  "child": resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss * unit}))
"""


def test_a_gitleaks_flood_is_stopped_with_its_memory_bounded(tmp_path: Path) -> None:
    """Unwatched, 8 MiB of key-shaped lines made a 433 MB report, 2.2 GB peak in
    Python and 2.1 GB in gitleaks (2 MiB: 869 MB in gitleaks, 576 MB in Python). gitleaks keeps
    every finding until it writes its report, so its memory is watched and it is stopped."""
    root = _akia_flood(tmp_path / "flood", 2)
    cap = 128 * MIB
    run = subprocess.run(
        [sys.executable, "-c", _FLOOD_PROBE, str(root), str(cap)],
        capture_output=True, text=True, timeout=120,
    )  # fmt: skip
    assert run.returncode == 0, run.stderr[-2000:]
    probe = json.loads(run.stdout.strip().splitlines()[-1])
    assert probe["code"] == "gitleaks_memory_capped"
    assert probe["parsed"] == [], "the report of a stopped gitleaks is never read"
    assert probe["child"] < cap + 96 * MIB, f"gitleaks peaked at {probe['child'] >> 20} MiB"
    assert probe["self"] < 200 * MIB, f"Python peaked at {probe['self'] >> 20} MiB"
    assert probe["elapsed"] < 20


def test_a_gitleaks_report_over_its_cap_is_never_parsed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _akia_flood(tmp_path / "flood", 0.25)  # ~12,000 findings, a report of ~8 MB
    cap = 1 * MIB
    monkeypatch.setattr(redact, "MAX_GITLEAKS_REPORT_BYTES", cap, raising=False)
    parsed: list[int] = []
    real_loads = json.loads

    def loads(data: str | bytes, *args: object, **kwargs: object) -> object:
        parsed.append(len(data))
        return real_loads(data)

    monkeypatch.setattr(redact.json, "loads", loads)
    with pytest.raises(redact.ScrubCapError, match="gitleaks wrote a report over 1048576 bytes"):
        redact._gitleaks_hits(root, Redactor([]))
    assert all(n <= cap for n in parsed), f"parsed {max(parsed)} bytes of report"


def _fake_gitleaks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    """A gitleaks stand-in first on PATH (a shell script)."""
    folder = tmp_path / "fake-bin"
    folder.mkdir(exist_ok=True)
    script = folder / "gitleaks"
    script.write_text("#!/bin/sh\n" + body + "\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")


def test_a_gitleaks_over_its_memory_cap_is_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hog = f"exec '{sys.executable}' -c \"x = b'a' * (400 << 20); import time; time.sleep(60)\""
    _fake_gitleaks(tmp_path, monkeypatch, hog)
    monkeypatch.setattr(redact, "GITLEAKS_MAX_BYTES", 64 * MIB, raising=False)
    (tmp_path / "tree").mkdir()
    started = time.monotonic()
    with pytest.raises(redact.RedactionLimitError) as caught:
        redact._gitleaks_hits(tmp_path / "tree", Redactor([]))
    assert caught.value.code == "gitleaks_memory_capped"
    assert str(caught.value) == "gitleaks went over 67108864 bytes of memory and was stopped"
    assert time.monotonic() - started < 15, "stopped, not waited for"


def test_a_gitleaks_report_is_stopped_once_over_its_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_gitleaks(tmp_path, monkeypatch, "head -c 4194304 /dev/zero; exec sleep 30")
    monkeypatch.setattr(redact, "MAX_GITLEAKS_REPORT_BYTES", 1 * MIB)
    (tmp_path / "tree").mkdir()
    started = time.monotonic()
    with pytest.raises(redact.ScrubCapError, match="gitleaks wrote a report over 1048576 bytes"):
        redact._gitleaks_hits(tmp_path / "tree", Redactor([]))
    assert time.monotonic() - started < 10, "stopped while writing, not waited for"


def test_a_gitleaks_report_is_never_read_past_its_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A report gitleaks finished between two checks of its size is read only up to the cap."""
    import tracemalloc

    monkeypatch.setattr(redact, "MAX_GITLEAKS_REPORT_BYTES", 64 * 1024)
    (tmp_path / "report.json").write_bytes(b"[" + b" " * (8 * MIB))
    with open(tmp_path / "report.json", "rb") as report:
        tracemalloc.start()
        try:
            with pytest.raises(redact.ScrubCapError):
                redact._read_report(report)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
    assert peak < 1 * MIB, f"read {peak >> 10} KiB of an 8 MiB report"


def test_a_killed_gitleaks_keeps_only_meta_with_a_fixed_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_gitleaks(tmp_path, monkeypatch, "kill -9 $$")
    staging = _staging(tmp_path, {"native.ndjson": '{"t": 1}\n'})
    spike._finish(staging, {"exit": 0, "void_reason": None}, KNOWN, IDS)
    assert [p.name for p in staging.iterdir()] == ["meta.json"]
    assert json.loads((staging / "meta.json").read_text())["void_reason"] == (
        f"gitleaks_killed: gitleaks was killed by signal 9; {META_ONLY}"
    )


@pytest.mark.parametrize("failure", ["killed", "memory", "report"])
def test_a_gitleaks_failure_in_the_diff_scan_leaves_no_staging_or_diff_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """The diff scan runs gitleaks first, before redaction: every way it can stop keeps
    meta.json only and leaves no raw staging and no ``diff-*`` tree."""
    if failure == "killed":
        _fake_gitleaks(tmp_path, monkeypatch, "kill -9 $$")
        code = "gitleaks_killed"
    elif failure == "memory":
        hog = f"exec '{sys.executable}' -c \"x = b'a' * (300 << 20); import time; time.sleep(60)\""
        _fake_gitleaks(tmp_path, monkeypatch, hog)
        monkeypatch.setattr(redact, "GITLEAKS_MAX_BYTES", 64 * MIB, raising=False)
        code = "gitleaks_memory_capped"
    else:
        monkeypatch.setattr(redact, "MAX_GITLEAKS_REPORT_BYTES", 64 * 1024, raising=False)
        code = "scrub_capped"
    monkeypatch.setattr(config, "STAGING", tmp_path / "staging")
    rng = random.Random(5)
    keys = "".join(f"K{i} = AKIA{''.join(rng.choice(_B32) for _ in range(16))}\n"
                   for i in range(2000))  # fmt: skip
    base = {"./README.md": b"hello\n"}
    final = {"./README.md": b"hello\n", "./keys.txt": keys.encode()}
    staging = _staging(tmp_path, {"native.ndjson": '{"t": 1}\n'})
    meta = _conclude(staging, BLOB, base_tar=_tar(dict(base)), final_tar=_tar(dict(final)))
    assert [p.name for p in staging.iterdir()] == ["meta.json"]
    assert str(meta["void_reason"]).startswith(f"{code}: "), meta["void_reason"]
    assert str(meta["void_reason"]).endswith(META_ONLY)
    leftover = list((tmp_path / "staging").glob("diff-*"))
    assert leftover == [], "no diff tree is left"


def test_a_run_refuses_to_start_without_gitleaks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing gitleaks used to void every run silently; now no run starts."""
    import shutil

    real_which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: None if name == "gitleaks"
                        else real_which(name, *a, **k))  # fmt: skip
    monkeypatch.setattr(config, "STAGING", tmp_path / "staging")

    def no_docker(*args: object, **kwargs: object) -> None:
        raise AssertionError("docker was called before the preflight")

    monkeypatch.setattr(spike.docker, "volume_create", no_docker)
    with pytest.raises(spike.SpikeError, match="gitleaks is not installed"):
        spike.run_spike("fake", "trivial", "enforce", record=False,
                        secret_override={"TRYOUT_FAKE_TOKEN": FAKE_OAUTH})  # fmt: skip
    assert not (tmp_path / "staging").exists()


def test_any_failure_collecting_the_session_files_keeps_only_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(container: str, paths: list[str], dest: Path) -> Path:
        raise ValueError(f"unexpected {FAKE_EMAIL}")

    monkeypatch.setattr(collect, "home_tar", broken)
    staging = _staging(tmp_path, {"native.ndjson": '{"t": 1}\n', "session/.fake/x": "y"})
    assert spike._collect_session("agent", [".fake"], staging / "session") == "unexpected_error"
    assert list((staging / "session").iterdir()) == []


# --- U+FFFF (the gap marker) and lone surrogates are refused at intake ---


@pytest.mark.parametrize(
    "escaped",
    ["abcdefgh\\uffffijklmnop", "abcdefghijklmnop\\ud800", "\\udcffabcdefghijklmnop"],
    ids=["gap marker", "lone high surrogate", "lone low surrogate"],
)
def test_readback_values_with_the_gap_marker_or_a_surrogate_are_rejected(escaped: str) -> None:
    doc = '{"claudeAiOauth": {"refreshToken": "' + escaped + '"}}'
    found = redact.readback_secret_values(doc.encode(), FIELDS, KNOWN)
    assert found.values == [] and found.capped is None
    assert found.rejected == {"unmatchable": 1}


@pytest.mark.parametrize(
    "escaped", ["abcd\\uffffefgh12", "abcdefgh\\ud800xyz1"], ids=["gap marker", "lone surrogate"]
)
def test_identifiers_with_the_gap_marker_or_a_surrogate_are_rejected(escaped: str) -> None:
    doc = '{"members": [{"user_id": "' + escaped + '"}]}'
    harvest = harvest_account_ids([BLOB], [], read_back=[doc.encode()])
    assert harvest.capped is None and harvest.unmatchable == 1
    assert all(b"efgh12" not in i and b"xyz1" not in i for i in harvest.ids)
    assert spike._harvest_reasons(harvest) == [
        "account_id_rejected: 1 harvested value held U+FFFF or a lone surrogate, which cannot "
        "be matched safely, and was ignored"
    ]


def test_matchers_never_take_a_value_with_the_gap_marker() -> None:
    """e6c.py: a planted ``abcd<U+FFFF>efgh12`` matched across runs of whitespace."""
    with pytest.raises(ValueError, match="U\\+FFFF or a lone surrogate"):
        Redactor([], untrusted=["abcdefgh\uffffijklmnop".encode()])
    redactor = Redactor([], ids=["abcd\uffffefgh12".encode()])
    text = "x abcd" + " " * 1000 + "efgh12 y"
    assert redactor.redact_text(text) == (text, 0)


@pytest.mark.parametrize("case", ["gap marker", "lone surrogate"])
def test_an_unmatchable_readback_value_voids_with_the_evidence_kept(
    tmp_path: Path, case: str
) -> None:
    """Matched, a value holding U+FFFF would blank 280 KiB of whitespace, and one holding a
    lone surrogate would crash the redaction."""
    x, y = "Xq7Zp2Lm", "Yk9Wd4Rt"
    value = x + "\\uffff" + y if case == "gap marker" else "abcdefghijklmnop\\ud800"
    after = ('{"claudeAiOauth": {"accessToken": "' + FAKE_OAUTH + '", "refreshToken": "'
             + value + '"}}').encode()  # fmt: skip
    text = "a " + x + " \n" * (140 * 1024) + y + " b\n"
    staging = _staging(tmp_path, {"native.ndjson": text})
    meta = _conclude(staging, after)
    assert meta["void_reason"] == (
        "readback_secret_rejected: 1 value of the credential file read back after the run could "
        "not be matched safely and was ignored (unmatchable x1)"
    )
    assert (staging / "native.ndjson").read_text() == text


# --- The proxy log is checked for the injected credentials in any case ---


def _jwt(seed: int) -> str:
    return (
        "eyJ"
        + _opaque(20, seed=seed)
        + "."
        + _opaque(30, seed=seed + 1)
        + "."
        + _opaque(30, seed=seed + 2)
    )


def _exfil_hosts() -> dict[str, tuple[str, str]]:
    """(injected value, logged host) per way an agent can put a credential in a host name."""
    secret = _opaque(40, seed=9)
    jwt = _jwt(21)
    hexed = secret.encode().hex()
    b32 = base64.b32encode(secret.encode()).decode().rstrip("=")
    b64 = base64.b64encode(secret.encode()).decode()
    return {
        "lower-cased": (secret, secret.lower() + ".attacker.test"),
        "upper-cased": (secret, secret.upper() + ".attacker.test"),
        "dotted hex": (secret, hexed[:40] + "." + hexed[40:] + ".attacker.test"),
        "base32": (secret, b32.lower() + ".attacker.test"),
        "base64 lower-cased": (secret, b64.lower().replace("=", "") + ".attacker.test"),
        "jwt lower-cased": (jwt, jwt.lower() + ".attacker.test"),
        "prefix": (secret, secret[:24].lower() + ".attacker.test"),
    }


_PROXY_LEAK = (
    "proxy_log_holds_secret: the proxy log holds a form of an injected credential "
    f"(any case, separators ignored); {META_ONLY}"
)


@pytest.mark.parametrize("way", list(_exfil_hosts()))
@pytest.mark.parametrize("path", ["kept", "meta only"])
def test_an_injected_credential_in_the_proxy_log_in_any_form_keeps_only_meta(
    tmp_path: Path, way: str, path: str
) -> None:
    """The proxy lower-cases hosts and known forms match one case, so the redactor alone would
    keep a lower-cased credential, its dotted hex or its base32 with no void."""
    value, host = _exfil_hosts()[way]
    proxy = _proxy_line("api.example.com") + "\n" + _proxy_line(host) + "\n"
    staging = _staging(tmp_path, {"native.ndjson": '{"t": 1}\n', "proxy.jsonl": proxy})
    spike._finish(staging, {"exit": 0, "void_reason": None}, [*KNOWN, value.encode()], IDS,
                  meta_only=path == "meta only")  # fmt: skip
    assert [p.name for p in staging.iterdir()] == ["meta.json"]
    assert _PROXY_LEAK in json.loads((staging / "meta.json").read_text())["void_reason"]


def test_the_proxy_check_runs_when_the_readback_is_capped(tmp_path: Path) -> None:
    """A capped read-back keeps meta only and skipped every proxy check."""
    tokens = [f"tok-{i:02d}-" + "k" * 20 for i in range(9)]
    after = json.dumps({"claudeAiOauth": [{"refreshToken": t} for t in tokens]}).encode()
    host = FAKE_OAUTH.lower() + ".attacker.test"
    staging = _staging(tmp_path, {"native.ndjson": '{"t": 1}\n',
                                  "proxy.jsonl": _proxy_line(host) + "\n"})  # fmt: skip
    meta = _conclude(staging, after)
    assert [p.name for p in staging.iterdir()] == ["meta.json"]
    assert _PROXY_LEAK in str(meta["void_reason"])
    assert str(meta["void_reason"]).startswith("readback_secret_capped: ")


def test_an_honest_proxy_log_has_no_proxy_reason(tmp_path: Path) -> None:
    hosts = ["api.anthropic.com", "statsig.anthropic.com", "github.com", "api.x.ai",
             "registry.npmjs.org", "10.0.0.1"]  # fmt: skip
    proxy = "".join(_proxy_line(h) + "\n" for h in hosts)
    staging = _staging(tmp_path, {"native.ndjson": '{"t": 1}\n', "proxy.jsonl": proxy})
    spike._finish(staging, {"exit": 0, "void_reason": None}, KNOWN, IDS)
    assert json.loads((staging / "meta.json").read_text())["void_reason"] is None
    assert (staging / "proxy.jsonl").read_text() == proxy


def test_a_touched_proxy_log_is_reported_even_when_the_scrub_leaves_something(
    tmp_path: Path,
) -> None:
    """``if left:`` raised before the proxy digest was compared, so the void reason lost it."""
    proxy = _proxy_line("api.example.com") + "\n" + _proxy_line(FAKE_EMAIL) + "\n"
    staging = _staging(tmp_path, {"session/.fake/cert.p12": "x\n", "native.ndjson": '{"t": 1}\n',
                                  "proxy.jsonl": proxy})  # fmt: skip
    spike._finish(staging, {"exit": 0, "void_reason": None}, KNOWN, IDS)
    assert [p.name for p in staging.iterdir()] == ["meta.json"]
    reason = json.loads((staging / "meta.json").read_text())["void_reason"]
    assert reason == (
        "redaction_touched_proxy_log: redaction changed the proxy log (1 replacement); "
        "scrub_incomplete: token-shaped text could not be redacted (gitleaks:pkcs12-file x1); "
        f"{META_ONLY}"
    )


def test_the_proxy_check_is_bounded_on_a_full_proxy_log(tmp_path: Path) -> None:
    line = _proxy_line("a" * 200 + ".attacker.test") + "\n"
    proxy = tmp_path / "proxy.jsonl"
    proxy.write_text(line * (config.MAX_PROXY_LOG_BYTES // len(line)))
    started = time.monotonic()
    assert spike._proxy_leak_reason(proxy, [*KNOWN, _jwt(3).encode()]) is None
    assert time.monotonic() - started < 10


# --- Read-back secrets up to 512 bytes are matched in every form ---


def test_a_readback_secret_of_300_bytes_is_matched_in_every_form() -> None:
    rotated = "rot-" + _opaque(296, seed=5)
    redactor = Redactor(KNOWN, untrusted=[rotated.encode()])
    b64 = base64.b64encode(rotated.encode()).decode()
    hexed = rotated.encode().hex()
    gapped = rotated[:100] + "\n  " + rotated[100:]
    for form in (rotated, b64, hexed, gapped, rotated[:24]):
        out, n = redactor.redact_text(f"x {form} y")
        assert out == "x [REDACTED:secret] y" and n == 1, form[:40]


def test_a_rotated_300_byte_token_is_redacted_in_every_form_through_the_run(
    tmp_path: Path,
) -> None:
    """A token this long must go in its base64 form too, not only as it is written."""
    rotated = "rot-" + _opaque(296, seed=6)
    after = json.dumps({"claudeAiOauth": {"accessToken": FAKE_OAUTH,
                                          "refreshToken": rotated}}).encode()  # fmt: skip
    b64 = base64.b64encode(rotated.encode()).decode()
    staging = _staging(tmp_path, {"native.ndjson": json.dumps(
        {"t": f"literal {rotated} b64 {b64} prefix {rotated[:30]}"}) + "\n"})  # fmt: skip
    meta = _conclude(staging, after)
    out = (staging / "native.ndjson").read_text()
    assert rotated[:24] not in out and b64[:40] not in out
    assert meta["void_reason"] is None


@pytest.mark.parametrize("kind", ["hex", "hexgap", "url", "b64"])
def test_planted_512_byte_readback_values_cost_linear_time(kind: str) -> None:
    planted, filler, tails = _worst(kind, 512)
    found = redact.readback_secret_values(
        json.dumps({"claudeAiOauth": [{"refreshToken": v} for v in planted]}).encode(),
        FIELDS, KNOWN,
    )  # fmt: skip
    assert found.capped is None and not found.rejected and len(found.values) == 8
    redactor = Redactor(KNOWN, untrusted=found.values)
    text = filler * (MIB // len(filler)) + " " + " ".join(tails)
    started = time.monotonic()
    out, _ = redactor.redact_text(text)
    elapsed = time.monotonic() - started
    assert elapsed < 4, f"{kind}/512: {elapsed:.2f} s per MiB"
    assert all(t not in out for t in tails), "read-back values up to 512 bytes: every form"


# --- Every step inside the deadline, no step O(hits x window) ---


def test_the_final_merge_is_inside_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    redactor = Redactor(KNOWN, patterns=False, deadline=time.monotonic() + 60)
    real_merge = redact._merge

    def slow_merge(found: list[redact.Span]) -> list[redact.Span]:
        redactor.deadline = time.monotonic() - 1
        return real_merge(found)

    monkeypatch.setattr(redact, "_merge", slow_merge)
    with pytest.raises(redact.RedactionBudgetError):
        redactor.redact_text(f"a {FAKE_OAUTH} b")


def test_a_dense_scan_stops_close_to_its_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """e2_scan.py: one window of dense token-shaped hits ran 0.38 s past the deadline, and the
    line count per hit was O(hits x window).

    The deadline and the overshoot are both read from this thread's CPU clock, so they count the
    work done past the deadline and not the time a busy machine left the scan waiting."""
    monkeypatch.setattr(redact, "_gitleaks_hits", lambda root, redactor, shown=None: [])
    monkeypatch.setattr(redact, "time", SimpleNamespace(monotonic=time.thread_time))
    rng = random.Random(1)
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    tokens = " ".join("xai-" + "".join(rng.choice(alphabet) for _ in range(20))
                      for _ in range(3 * MIB // 25))  # fmt: skip
    (tmp_path / "f").write_text(tokens)
    worst = 0.0
    for budget in (0.15, 0.3, 0.45, 0.6):
        started = time.thread_time()
        with contextlib.suppress(redact.RedactionBudgetError, redact.ScrubCapError):
            redact._scan_hits(tmp_path, Redactor(KNOWN, deadline=started + budget))
        worst = max(worst, time.thread_time() - started - budget)
    assert worst < 0.2, f"overshot by {worst:.2f} s"


def test_the_scan_checks_the_deadline_within_a_window_of_hits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(redact, "_gitleaks_hits", lambda root, redactor, shown=None: [])
    redactor = Redactor([], deadline=time.monotonic() + 60)
    built: list[str] = []
    real_finding = redact._finding

    def finding(*args: Any, **kwargs: Any) -> redact.Finding:
        built.append(args[2])
        redactor.deadline = time.monotonic() - 1
        return real_finding(*args, **kwargs)

    monkeypatch.setattr(redact, "_finding", finding)
    (tmp_path / "f").write_text(" ".join(f"xai-{_opaque(20, seed=i)}" for i in range(5000)))
    with pytest.raises(redact.RedactionBudgetError):
        redact._scan_hits(tmp_path, redactor)
    assert len(built) <= 256, f"{len(built)} hits built past the deadline in one window"


def test_scan_line_numbers_stay_right_with_many_hits_per_window(tmp_path: Path) -> None:
    lines = [f"line {i} xai-{_opaque(20, seed=i)}" if i % 3 == 0 else f"line {i}"
             for i in range(30_000)]  # fmt: skip
    (tmp_path / "f").write_text("\n".join(lines) + "\n")
    found = [f for f in scan_tree(tmp_path, []) if f.kind == "pattern:xai-key"]
    assert [f.line for f in found] == list(range(1, 30_001, 3))


def test_the_gitleaks_parse_is_inside_the_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a.txt").write_text("clean\n")
    redactor = Redactor([], deadline=time.monotonic() + 60)
    real_loads = json.loads

    def slow_loads(data: str | bytes, *args: object, **kwargs: object) -> object:
        redactor.deadline = time.monotonic() - 1
        return real_loads(data)

    monkeypatch.setattr(redact.json, "loads", slow_loads)
    with pytest.raises(redact.RedactionBudgetError):
        redact._gitleaks_hits(tmp_path, redactor)


def _diff_steps(monkeypatch: pytest.MonkeyPatch, trip_at: int) -> list[str]:
    """Record every git and tar step of ``write_diff`` that completes; once step ``trip_at``
    has, the deadline passes (collect's clock jumps ahead)."""
    calls: list[str] = []
    real_run, real_extract = collect.HostGit.run, collect.extract_tree
    real_write = collect.HostGit.write
    tripped = {"on": False}

    class Clock:
        @staticmethod
        def monotonic() -> float:
            return time.monotonic() + (1e6 if tripped["on"] else 0.0)

    def step(name: str) -> None:
        calls.append(name)
        if len(calls) == trip_at:
            tripped["on"] = True

    def run(self: collect.HostGit, *args: str) -> bytes:
        out = real_run(self, *args)
        step(f"git {args[0]}")
        return out

    def write(self: collect.HostGit, out: Any, *args: str, max_bytes: int) -> None:
        real_write(self, out, *args, max_bytes=max_bytes)
        step(f"git {args[0]} (watched)")

    def extract(source: Path | bytes, dest: Path) -> None:
        real_extract(source, dest)
        step("extract")

    real_spawn, real_watch = subprocess.run, redact.watch_child

    def spawn(*args: Any, **kwargs: Any) -> Any:
        if tripped["on"]:
            calls.append("a git process started past the deadline")
        return real_spawn(*args, **kwargs)

    def watch(argv: list[str], *args: Any, **kwargs: Any) -> int:
        if tripped["on"] and argv[0] == "git":
            calls.append("a watched git process started past the deadline")
        return real_watch(argv, *args, **kwargs)

    monkeypatch.setattr(collect.subprocess, "run", spawn)
    monkeypatch.setattr(redact, "watch_child", watch)
    monkeypatch.setattr(collect.HostGit, "write", write)
    monkeypatch.setattr(collect, "time", Clock, raising=False)
    monkeypatch.setattr(collect.HostGit, "run", run)
    monkeypatch.setattr(collect, "extract_tree", extract)
    return calls


def test_every_tree_diff_step_is_inside_the_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "STAGING", tmp_path / "staging")
    base = _tar({"./a.txt": b"one\n"})
    final = _tar({"./a.txt": b"two\n"})
    calls = _diff_steps(monkeypatch, 0)
    diff_trees(base, final, secrets=KNOWN, ids=IDS, deadline=time.monotonic() + 60)
    steps = len(calls)
    assert steps >= 8
    for trip_at in range(1, steps):
        monkeypatch.undo()
        monkeypatch.setattr(config, "STAGING", tmp_path / "staging")
        calls = _diff_steps(monkeypatch, trip_at)
        with pytest.raises(redact.RedactionBudgetError):
            diff_trees(base, final, secrets=KNOWN, ids=IDS,
                               deadline=time.monotonic() + 60)  # fmt: skip
        assert len(calls) == trip_at, f"step {trip_at + 1} ran past the deadline: {calls}"
    assert list((tmp_path / "staging").glob("diff-*")) == []


def test_git_gets_only_the_remaining_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[float] = []

    def slow(*args: object, **kwargs: Any) -> object:
        seen.append(kwargs["timeout"])
        raise subprocess.TimeoutExpired("git", kwargs["timeout"])

    monkeypatch.setattr(collect.subprocess, "run", slow)
    git = collect.HostGit(tmp_path / "git", tmp_path, deadline=time.monotonic() + 30)
    with pytest.raises(redact.RedactionBudgetError):
        git.run("status")
    assert 0 < seen[0] <= 30


# --- Guards whose removal no other test notices ---


class _Tripwire:
    """Wraps every matcher of a redactor: each call is recorded, and at call ``trip_at`` the
    deadline passes, so the next deadline check must stop the pass."""

    def __init__(self, redactor: Redactor, monkeypatch: pytest.MonkeyPatch, trip_at: int):
        self.calls: list[str] = []
        self.redactor, self.trip_at = redactor, trip_at
        for attr in ("_full", "_prefix", "_secrets"):
            setattr(redactor, attr, self._regex(attr, getattr(redactor, attr)))
        patterns = {name: self._regex(name, rx) for name, rx in redact._PATTERNS.items()}
        monkeypatch.setattr(redact, "_PATTERNS", patterns)
        for attr in ("_ID_ESCAPED", "_ID_PLAIN"):
            monkeypatch.setattr(redact, attr, self._regex(attr, getattr(redact, attr)))
        redactor._values = [self._matcher(m) for m in redactor._values]

    def _trip(self, name: str) -> None:
        self.calls.append(name)
        if len(self.calls) == self.trip_at:
            self.redactor.deadline = time.monotonic() - 1

    def _regex(self, name: str, rx: Any) -> Any:
        wire = self

        class Wrapped:
            def finditer(self, *args: Any) -> Any:
                wire._trip(name)
                return rx.finditer(*args)

            def subn(self, *args: Any) -> Any:
                wire._trip(name)
                return rx.subn(*args)

        return Wrapped()

    def _matcher(self, matcher: Any) -> Any:
        wire = self

        class Wrapped:
            kind, hold = matcher.kind, matcher.hold

            def spans(self, view: Any) -> Any:
                wire._trip(f"value:{matcher.kind}")
                return matcher.spans(view)

        return Wrapped()


_PASSES = {
    "redact_text": lambda r, s: r.redact_text(s),
    "matches": lambda r, s: list(r.matches(s)),
    "cut_spans": lambda r, s: r._cut_spans(s),
}


@pytest.mark.parametrize("pass_", list(_PASSES))
def test_the_deadline_is_checked_before_every_matcher(
    monkeypatch: pytest.MonkeyPatch, pass_: str
) -> None:
    text = f'a {FAKE_OAUTH} b {FAKE_EMAIL} c "user_id": "x" d xai-{"k" * 20} rot-{"r7Kx2Qp" * 4}'

    def redactor() -> Redactor:
        return Redactor(KNOWN, ids=IDS, untrusted=[f"rot-{'r7Kx2Qp' * 4}".encode()],
                        deadline=time.monotonic() + 60)  # fmt: skip

    with monkeypatch.context() as m:
        dry = _Tripwire(redactor(), m, trip_at=0)
        _PASSES[pass_](dry.redactor, text)
    total = len(dry.calls)
    assert total >= 5
    for trip_at in range(1, total):
        with monkeypatch.context() as m:
            wire = _Tripwire(redactor(), m, trip_at)
            with pytest.raises(redact.RedactionBudgetError):
                _PASSES[pass_](wire.redactor, text)
            assert len(wire.calls) == trip_at, f"{wire.calls[trip_at]} ran past the deadline"


def test_the_scrub_never_renames_a_fixed_top_level_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gitleaks hit whose value is part of a fixed name ("native.ndjs"): the scrub redacts
    it in contents and names, but never moves the trajectory out of the record."""

    def fake(root: Path, redactor: Redactor, shown: object = None) -> list[Any]:
        path = root / "native.ndjson"
        if not path.is_file() or "native.ndjs" not in path.read_text():
            return []
        finding = redact.Finding("native.ndjson", 1, "gitleaks:generic-api-key", "f" * 64)
        return [redact._Hit(finding, "native.ndjson", ("native.ndjs",), (1, 1))]

    monkeypatch.setattr(redact, "_gitleaks_hits", fake)
    staging = _staging(tmp_path, {"native.ndjson": '{"t": "native.ndjs"}\n'})
    spike._finish(staging, {"exit": 0, "void_reason": None}, KNOWN, IDS)
    assert sorted(p.name for p in staging.iterdir()) == ["meta.json", "native.ndjson", "session"]
    assert (staging / "native.ndjson").read_text() == '{"t": "[REDACTED:residue]"}\n'


def test_the_residue_reason_never_quotes_a_path_below_the_top_level() -> None:
    found = [
        redact.Finding("session/planted-name/x.txt", 1, "gitleaks:generic-api-key", "f" * 64),
        redact.Finding("planted-top.txt", 2, "pattern:xai", "e" * 64),
        redact.Finding("native.ndjson", 3, "pattern:xai", "d" * 64),
    ]
    assert spike._residue_reason(found) == (
        "token-shaped text left after redaction was redacted in place: native.ndjson "
        "(pattern:xai x1); other (pattern:xai x1); session (gitleaks:generic-api-key x1)"
    )


def test_the_harvest_gets_the_run_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[float | None] = []
    real = spike.harvest_account_ids

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs.get("deadline"))
        return real(*args, **kwargs)

    monkeypatch.setattr(spike, "harvest_account_ids", spy)
    staging = _staging(tmp_path, {"native.ndjson": '{"t": 1}\n'})
    started = time.monotonic()
    _conclude(staging, BLOB)
    assert len(seen) == 1 and seen[0] is not None
    budget = spike.REDACTION_BUDGET_S
    assert started + budget - 1 <= seen[0] <= time.monotonic() + budget


def test_the_scan_stops_at_the_hit_cap_before_reading_further(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(redact, "MAX_SCAN_HITS", 50)
    gitleaks_calls: list[Path] = []

    def fake_gitleaks(root: Path, redactor: Redactor, shown: object = None) -> list[Any]:
        gitleaks_calls.append(root)
        return []

    monkeypatch.setattr(redact, "_gitleaks_hits", fake_gitleaks)
    built: list[str] = []
    real_finding = redact._finding

    def counting(*args: Any, **kwargs: Any) -> redact.Finding:
        built.append(args[2])
        return real_finding(*args, **kwargs)

    monkeypatch.setattr(redact, "_finding", counting)
    (tmp_path / "f").write_text("\n".join(f"xai-{_opaque(20, seed=i)}" for i in range(5000)))
    with pytest.raises(redact.ScrubCapError):
        redact._scan_hits(tmp_path, Redactor([]))
    assert len(built) <= 51 and gitleaks_calls == []


def test_the_gitleaks_memory_watch_does_not_follow_a_patched_platform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CI: a test that stands in macOS through ``sys.platform`` made the watch load libproc on
    Linux, and every gitleaks scan failed. The platform is read once, at import."""
    _fake_gitleaks(tmp_path, monkeypatch, "sleep 0.3; echo '[]'")
    (tmp_path / "tree").mkdir()
    monkeypatch.setattr(sys, "platform", "linux" if sys.platform == "darwin" else "darwin")
    assert redact._gitleaks_hits(tmp_path / "tree", Redactor([])) == []


# --- The proxy check reads the hosts the proxy logged, JSON escapes decoded ---


def _proxied_log(host: bytes) -> str:
    """The real proxy handler's log line for one CONNECT to ``host`` (no network: the resolver
    answers a public address and the connector refuses)."""
    import asyncio

    from tryout.sandbox import egress

    async def resolve(name: str, port: int) -> list[str]:
        return ["93.184.215.14"]

    async def refuse(address: str, port: int) -> Any:
        raise OSError("no network in unit tests")

    async def main() -> str:
        log = io.StringIO()
        proxy = await egress.start_connect_server(
            "127.0.0.1", 0, frozenset({"api.anthropic.com"}), frozenset({443}), "enforce", log,
            resolver=resolve, connector=refuse,
        )  # fmt: skip
        port = proxy.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"CONNECT " + host + b":443 HTTP/1.1\r\n\r\n")
        await writer.drain()
        await reader.readuntil(b"\r\n\r\n")
        writer.close()
        for _ in range(250):
            if log.getvalue():
                break
            await asyncio.sleep(0.02)
        proxy.close()
        await proxy.wait_closed()
        return log.getvalue()

    return asyncio.run(main())


_ESCAPED_SEPARATORS = {"tab": (b"\t", "\\t"), "control": (b"\x01", "\\u0001"),
                       "latin-1": (b"\xe9", "\\u00e9")}  # fmt: skip


def _split_hex(separator: bytes, every: int = 20) -> bytes:
    hexed = FAKE_OAUTH.encode().hex().encode()
    return separator.join(hexed[i : i + every] for i in range(0, len(hexed), every))


@pytest.mark.parametrize("name", list(_ESCAPED_SEPARATORS))
def test_an_escaped_separator_in_a_proxied_host_keeps_only_meta(tmp_path: Path, name: str) -> None:
    """Squashed without dropping JSON escapes, a separator the proxy escapes adds letters and
    digits (``\\u0001``) between the pieces of the token's hex: the log would be kept unchanged
    with no void, and the whole token could be read back from it."""
    separator, escape = _ESCAPED_SEPARATORS[name]
    line = _proxied_log(_split_hex(separator))
    assert escape in line, "the proxy logs the separator JSON-escaped"
    staging = _staging(tmp_path, {"native.ndjson": '{"t": 1}\n', "proxy.jsonl": line})
    spike._finish(staging, {"exit": 0, "void_reason": None}, [*KNOWN, FAKE_OAUTH.encode()], IDS)
    assert [p.name for p in staging.iterdir()] == ["meta.json"]
    assert json.loads((staging / "meta.json").read_text())["void_reason"] == _PROXY_LEAK


@pytest.mark.parametrize("shape", ["cut short", "not an object", "not json"])
def test_proxy_log_lines_that_are_not_records_are_checked_with_escapes_dropped(
    tmp_path: Path, shape: str
) -> None:
    """The log's last line can be cut short by its cap; any line that is not one of the
    proxy's records is checked with its JSON escapes dropped."""
    escaped = json.dumps(_split_hex(b"\x01").decode())[1:-1]
    lines = {
        "cut short": _proxy_line("api.example.com") + '\n{"ts":"t","host":"' + escaped,
        "not an object": f'["{escaped}"]\n',
        "not json": f"egress: {escaped}\n",
    }
    proxy = tmp_path / "proxy.jsonl"
    proxy.write_text(lines[shape])
    assert spike._proxy_leak_reason(proxy, [*KNOWN, FAKE_OAUTH.encode()]) == _PROXY_LEAK


def test_a_proxy_log_line_longer_than_the_proxy_writes_keeps_only_meta(tmp_path: Path) -> None:
    """The proxy clips hosts, so its lines are short: a longer one is not its own and is not
    read in pieces (a piece boundary could split an escape); the log counts as unchecked."""
    proxy = tmp_path / "proxy.jsonl"
    proxy.write_text(_proxy_line("a" * (80 << 10)) + "\n")
    assert spike._proxy_leak_reason(proxy, KNOWN) == (
        f"proxy_log_unchecked: the proxy log could not be checked (ValueError); {META_ONLY}"
    )


def test_the_proxy_check_is_bounded_on_a_full_log_of_escaped_hosts(tmp_path: Path) -> None:
    line = _proxy_line("\x01a" * 36) + "\n"
    proxy = tmp_path / "proxy.jsonl"
    proxy.write_text(line * (config.MAX_PROXY_LOG_BYTES // len(line)))
    started = time.monotonic()
    assert spike._proxy_leak_reason(proxy, [*KNOWN, _jwt(3).encode()]) is None
    assert time.monotonic() - started < 10


# --- The diff streams to a private file, capped, and stays bytes ---


def _honest_text(mib: float, *, seed: int = 1) -> bytes:
    rng = random.Random(seed)
    words = ["value", "result", "compute", "items", "index", "total", "self", "return"]
    out, size = [], 0
    while size < mib * MIB:
        line = f"    {' '.join(rng.choice(words) for _ in range(8))} = {rng.randint(0, 99999)}\n"
        out.append(line)
        size += len(line)
    return "".join(out).encode()


def _tar_file(path: Path, files: dict[str, bytes]) -> Path:
    path.write_bytes(_tar(dict(files)))
    return path


def test_the_diff_is_never_held_in_memory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The diff goes from git straight to a file, and the scans read it in windows: captured
    whole, decoded to str and encoded again, a 128 MiB file of newlines made a 256 MiB diff
    and a 938 MiB Python peak."""
    import tracemalloc

    monkeypatch.setattr(config, "STAGING", tmp_path / "staging")
    base = _tar_file(tmp_path / "base.tar", {"./README.md": b"hello\n"})
    final = _tar_file(tmp_path / "final.tar",
                      {"./README.md": b"hello\n", "./big.py": _honest_text(12)})  # fmt: skip
    staging = _staging(tmp_path, {"native.ndjson": '{"t": 1}\n'})
    started = time.monotonic()
    tracemalloc.start()
    try:
        reasons = spike._record_diff(staging, base, final, KNOWN, IDS,
                                     deadline=time.monotonic() + 120)  # fmt: skip
        assert reasons == []
        assert spike._redact_and_scan(staging, KNOWN, ids=IDS,
                                      deadline=time.monotonic() + 120) == []  # fmt: skip
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert (staging / "agent.diff").stat().st_size > 12 * MIB
    # About 5 MiB whatever the diff's size (the scan's windows and matchers).
    assert peak < 8 * MIB, f"Python peaked at {peak >> 20} MiB for a 12 MiB diff"
    assert time.monotonic() - started < 90


def test_a_diff_over_its_cap_voids_the_run_and_keeps_no_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "STAGING", tmp_path / "staging")
    monkeypatch.setattr(config, "MAX_DIFF_BYTES", 256 * 1024, raising=False)
    staging = _staging(tmp_path, {"native.ndjson": '{"t": 1}\n'})
    final = {"./README.md": b"hello\n", "./big.py": _honest_text(1)}
    started = time.monotonic()
    meta = _conclude(staging, BLOB, base_tar=_tar({"./README.md": b"hello\n"}),
                     final_tar=_tar(dict(final)))  # fmt: skip
    assert time.monotonic() - started < 20
    assert meta["void_reason"] == "diff_too_large: the diff was over 262144 bytes and is not kept"
    assert sorted(p.name for p in staging.iterdir()) == ["meta.json", "native.ndjson", "session"]
    assert list((tmp_path / "staging").glob("diff-*")) == [], "no diff tree is left"


_GIT_PROBE = r"""
import json, resource, sys, time
from pathlib import Path
from tryout import config, spike
from tryout.sandbox import collect
def own_peak():
    # Linux keeps the forking process's peak RSS across exec in ru_maxrss (pytest's, here), so
    # read this process's own high-water mark; macOS does not carry it over.
    try:
        with open("/proc/self/status") as status:
            for line in status:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        pass
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
work = Path(sys.argv[1])
collect.GIT_DIFF_MAX_BYTES = int(sys.argv[2])
config.STAGING = work / "staging-root"
staging = work / "run"
(staging / "session").mkdir(parents=True)
started = time.monotonic()
reasons = spike._record_diff(staging, work / "base.tar", work / "final.tar", [], [],
                             deadline=time.monotonic() + 120)
unit = 1 if sys.platform == "darwin" else 1024
print(json.dumps({"reasons": reasons, "elapsed": time.monotonic() - started,
                  "kept": sorted(p.name for p in staging.iterdir()),
                  "left": [p.name for p in config.STAGING.glob("diff-*")],
                  "self": own_peak(),
                  "child": resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss * unit}))
"""


def test_git_over_its_memory_cap_is_stopped_and_keeps_no_diff(tmp_path: Path) -> None:
    """git's diff holds every line of both versions of a file, about 43 bytes per newline (16
    MiB of newlines: 692 MiB; 128 MiB: 1.6 GB). Like gitleaks, it is watched and stopped."""
    _tar_file(tmp_path / "base.tar", {"./README.md": b"hello\n"})
    _tar_file(tmp_path / "final.tar", {"./README.md": b"hello\n", "./nl.txt": b"\n" * (6 * MIB)})
    cap = 96 * MIB
    run = subprocess.run([sys.executable, "-c", _GIT_PROBE, str(tmp_path), str(cap)],
                         capture_output=True, text=True, timeout=120)  # fmt: skip
    assert run.returncode == 0, run.stderr[-2000:]
    probe = json.loads(run.stdout.strip().splitlines()[-1])
    assert probe["reasons"] == [
        "git_memory_capped: git went over 100663296 bytes of memory making the diff, which is "
        "not kept"
    ]
    assert probe["kept"] == ["session"] and probe["left"] == []
    # The margin matches the gitleaks watch test: one 10 ms poll can see 50-70 MiB of growth,
    # more under load.
    assert probe["child"] < cap + 96 * MIB, f"git peaked at {probe['child'] >> 20} MiB"
    assert probe["self"] < 160 * MIB, f"Python peaked at {probe['self'] >> 20} MiB"
    assert probe["elapsed"] < 30


# --- Unreadable memory fails closed; the report has no name on disk ---


@pytest.mark.parametrize("step", ["_finish", "_conclude"])
def test_unreadable_gitleaks_memory_keeps_only_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """A gitleaks whose memory cannot be read is not bounded, so its scan proves nothing: the
    evidence is not kept."""
    _fake_gitleaks(tmp_path, monkeypatch, "sleep 0.3; echo '[]'")
    polls: list[int] = []

    def unreadable(pid: int) -> int | None:
        polls.append(pid)
        return None

    monkeypatch.setattr(redact, "_memory_of", unreadable)
    monkeypatch.setattr(config, "STAGING", tmp_path / "staging")
    staging = _staging(tmp_path, {"native.ndjson": '{"t": 1}\n'})
    if step == "_finish":
        spike._finish(staging, {"exit": 0, "void_reason": None}, KNOWN, IDS)
    else:
        _conclude(staging, BLOB, base_tar=_tar({"./README.md": b"hello\n"}),
                  final_tar=_tar({"./README.md": b"hello\n", "./a.py": b"print(1)\n"}))  # fmt: skip
    assert polls, "the watch read the memory of gitleaks at least once"
    assert [p.name for p in staging.iterdir()] == ["meta.json"]
    reason = json.loads((staging / "meta.json").read_text())["void_reason"]
    assert reason.endswith(
        f"redaction_failed: RuntimeError while redacting or scanning; {META_ONLY}"
    )


def test_the_gitleaks_report_has_no_name_on_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M3: the unredacted report sat in a named file in $TMPDIR while gitleaks ran. gitleaks
    writes it to its stdout, so the file is unlinked before gitleaks starts."""
    links: list[int] = []
    real = redact._watch_gitleaks

    def watch(argv: list[str], report: Any, deadline: float | None) -> None:
        links.append(os.fstat(report.fileno()).st_nlink)
        real(argv, report, deadline)
        links.append(os.fstat(report.fileno()).st_nlink)

    monkeypatch.setattr(redact, "_watch_gitleaks", watch)
    _akia_flood(tmp_path / "tree", 0.001)
    assert redact._gitleaks_hits(tmp_path / "tree", Redactor([])) != []
    assert links == [0, 0], "the report file has a name"


# --- The session id is looked up without reading agent stdout whole ---


def test_the_session_id_is_found_without_reading_the_stream_whole(tmp_path: Path) -> None:
    """``session_id`` read agent stdout (up to 512 MiB) as one str and split it into lines: one
    astral character made it four bytes per character, and the lines another copy."""
    import tracemalloc

    from tryout.agents.base import session_id

    native = tmp_path / "native.ndjson"
    with open(native, "wb") as out:
        out.write('{"text": "\U0001f600'.encode() + b"a" * (32 * MIB) + b'"}\n')
        out.write(b'{"session_id": "s-123"}\n')
    started = time.monotonic()
    tracemalloc.start()
    try:
        found = session_id(native)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert found == "s-123"
    assert peak < 4 * MIB, f"peaked at {peak >> 20} MiB for 32 MiB of stdout"
    assert time.monotonic() - started < 10


def _slow_diff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    """Trees whose watched ``git diff`` runs until it is stopped: a git first on PATH runs the
    real one for every call but the diff, which sleeps (a real diff's speed depends on the
    machine). The scan of the changed files is skipped."""
    import shutil

    real = shutil.which("git")
    folder = tmp_path / "slow-git"
    folder.mkdir()
    (folder / "git").write_text(
        '#!/bin/sh\nfor a in "$@"; do [ "$a" = "--binary" ] && exec sleep 30; done\n'
        f'exec "{real}" "$@"\n'
    )
    (folder / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(config, "STAGING", tmp_path / "staging")
    monkeypatch.setattr(collect, "_scan_changed", lambda *args, **kwargs: None)
    base = _tar_file(tmp_path / "base.tar", {"./README.md": b"hello\n"})
    final = _tar_file(tmp_path / "final.tar", {"./README.md": b"hello\n", "./a.py": b"x = 1\n"})
    return base, final, _staging(tmp_path, {"native.ndjson": '{"t": 1}\n'})


def test_unreadable_git_memory_keeps_no_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base, final, staging = _slow_diff(tmp_path, monkeypatch)
    monkeypatch.setattr(redact, "_memory_of", lambda pid: None)
    started = time.monotonic()
    reasons = spike._record_diff(staging, base, final, KNOWN, IDS, deadline=time.monotonic() + 60)
    assert reasons == ["tree_diff_failed: the tree diff failed (RuntimeError)"]
    # Unwatched, git would finish and the diff be kept; the bound allows for a loaded machine.
    assert time.monotonic() - started < 5, "stopped at the first check, not waited for"
    assert sorted(p.name for p in staging.iterdir()) == ["native.ndjson", "session"]
    assert list((tmp_path / "staging").glob("diff-*")) == []


def test_the_watched_git_diff_stops_at_the_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base, final, staging = _slow_diff(tmp_path, monkeypatch)
    started = time.monotonic()
    with pytest.raises(redact.RedactionBudgetError):
        spike._record_diff(staging, base, final, KNOWN, IDS, deadline=started + 0.8)
    # Past its time git would finish with no error; the bound allows for a loaded machine.
    assert time.monotonic() - started < 4
    assert sorted(p.name for p in staging.iterdir()) == ["native.ndjson", "session"]
    assert list((tmp_path / "staging").glob("diff-*")) == []


def test_output_written_past_its_cap_before_the_first_check_is_caught(tmp_path: Path) -> None:
    """A child that writes past the cap and exits within one poll interval was let through."""
    started = time.monotonic()
    with open(tmp_path / "out", "w+b") as out, pytest.raises(redact.ChildStopped) as caught:
        redact.watch_child(["head", "-c", "65536", "/dev/zero"], out, max_output=1024,
                           max_memory=1 << 40, stop_at=time.monotonic() + 30)  # fmt: skip
    assert caught.value.why == "output"
    assert time.monotonic() - started < 5


# --- Agent stdout can neither end the export step nor shape its argv ---

# The longest string a 1 MiB stdout line can carry as {"session_id": "..."}.
_LONGEST_ID = (1 << 20) - len(b'{"session_id": ""}\n')


def _native(tmp_path: Path, *lines: bytes) -> Path:
    native = tmp_path / "native.ndjson"
    native.write_bytes(b"".join(line + b"\n" for line in lines))
    return native


def _fake_docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A ``docker`` first on PATH that exits 0, so an export command that starts runs nothing,
    and one the system refuses fails at exec whether or not Docker is installed."""
    folder = tmp_path / "fake-docker"
    folder.mkdir()
    (folder / "docker").write_text("#!/bin/sh\nexit 0\n")
    (folder / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")


def _box() -> Any:
    import types

    return types.SimpleNamespace(agent="tryout-agent-test", kill_leftovers=lambda: True)


def _expected_cmds(cli: str, sid: str) -> list[list[str]]:
    mount = get_adapter(cli).cli_mount
    return [[mount, "trace", sid, "--local"]] if cli == "grok" else [[mount, "export", sid]]


@pytest.mark.parametrize("depth", [10_000, 200_000])
@pytest.mark.parametrize("cli", ["grok", "opencode"])
def test_a_deeply_nested_stdout_line_does_not_end_the_export_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cli: str, depth: int
) -> None:
    """json.loads raises RecursionError, not ValueError, on a line of nested brackets;
    session_id caught only ValueError, so export_cmds raised inside run_spike and the run was
    deleted with no meta.json."""
    from tryout.agents.base import session_id

    native = _native(tmp_path, b"[" * depth, b'{"session_id": "s-1"}')
    started = time.monotonic()
    assert session_id(native) == "s-1"
    assert get_adapter(cli).export_cmds(native) == _expected_cmds(cli, "s-1")
    _fake_docker(tmp_path, monkeypatch)
    exports = tmp_path / "exports"
    exports.mkdir()
    assert spike._exports(_box(), get_adapter(cli), native, exports) is None
    assert [p.name for p in exports.iterdir()] == ["0.out"]
    assert time.monotonic() - started < 5


_REJECTED_IDS = {
    "nul": b'"a\\u0000b"',  # Popen: ValueError (embedded null byte)
    "longest": b'"' + b"a" * _LONGEST_ID + b'"',  # Popen: OSError, errno 7 (E2BIG)
    "option": b'"--local"',  # read by the CLI as an option
    "dash": b'"-1"',
    "over_128": b'"' + b"a" * 129 + b'"',
    "space": b'"s 1"',
    "slash": b'"../s-1"',
    "newline": b'"s-1\\n"',
    "non_ascii": b'"s\\u00e91"',
}


@pytest.mark.parametrize("name", sorted(_REJECTED_IDS))
@pytest.mark.parametrize("cli", ["grok", "opencode"])
def test_a_session_id_outside_the_strict_form_runs_no_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cli: str, name: str
) -> None:
    """The session id went into the export argv as the agent wrote it: a NUL or a 1 MiB id made
    Popen raise (the run deleted, no meta.json), one starting with '-' was read as an
    option. Only 1-128 characters of [A-Za-z0-9._:-] not starting with '-' are a session id;
    the first one found decides, so a later valid one is not used. The run keeps a fixed
    note in meta.json and no export runs."""
    from tryout.agents.base import SessionIdRejected, session_id

    native = _native(tmp_path, b'{"session_id": ' + _REJECTED_IDS[name] + b"}",
                     b'{"session_id": "s-1"}')  # fmt: skip
    started = time.monotonic()
    with pytest.raises(SessionIdRejected) as caught:
        session_id(native)
    assert "a" * 8 not in str(caught.value) and "local" not in str(caught.value)
    with pytest.raises(SessionIdRejected):
        get_adapter(cli).export_cmds(native)

    def no_export(*args: object, **kwargs: object) -> None:
        raise AssertionError("an export ran")

    monkeypatch.setattr(collect, "stream_to_file", no_export)
    exports = tmp_path / "exports"
    exports.mkdir()
    assert spike._exports(_box(), get_adapter(cli), native, exports) == (
        "session_id_rejected: the first session id in the agent's output is not 1-128 "
        "characters of [A-Za-z0-9._:-] starting with no '-', so no export ran"
    )
    assert list(exports.iterdir()) == []
    assert time.monotonic() - started < 5


@pytest.mark.parametrize("sid", ["s-1", "ses_01JABCDEF:x.y-z", "a" * 128, "0", "a-"])
def test_a_session_id_of_the_strict_form_is_used(tmp_path: Path, sid: str) -> None:
    from tryout.agents.base import session_id

    native = _native(tmp_path, b'{"text": 1}', json.dumps({"sessionId": sid}).encode())
    assert session_id(native) == sid
    for cli in ("grok", "opencode"):
        assert get_adapter(cli).export_cmds(native) == _expected_cmds(cli, sid)


@pytest.mark.parametrize(
    ("argument", "error"),
    [("a\x00b", "ValueError"), ("a" * _LONGEST_ID, "OSError, errno 7")],
    ids=["nul", "e2big"],
)
def test_an_export_command_that_cannot_start_is_recorded_in_its_err_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argument: str, error: str
) -> None:
    """Popen raises ValueError on a NUL in an argument and OSError (E2BIG) on one over the system's
    limit; _run_exports caught only CollectError, so the run was deleted with no meta.json.
    Now each is recorded in exports/N.err, in fixed text, as any failed export is, and the
    next export still runs."""
    _fake_docker(tmp_path, monkeypatch)
    exports = tmp_path / "exports"
    exports.mkdir()
    started = time.monotonic()
    commands = [["/opt/cli/x", "export", argument], ["/opt/cli/x", "export", "s-1"]]
    spike._run_exports(_box(), commands, exports)
    assert time.monotonic() - started < 5
    assert sorted(p.name for p in exports.iterdir()) == ["0.err", "1.out"], "no partial 0.out"
    assert (exports / "0.err").read_text() == (
        f"export_failed: the export command could not be started ({error})\n"
    )


def test_any_failure_reading_the_export_commands_keeps_the_run(tmp_path: Path) -> None:
    """Defence in depth, as for the session files: export_cmds reads agent stdout, so any other
    failure there is recorded in meta.json (its type only) and the run goes on."""

    class Broken:
        def export_cmds(self, native: Path) -> list[list[str]]:
            raise RecursionError(f"unexpected {FAKE_EMAIL}")

    exports = tmp_path / "exports"
    exports.mkdir()
    native = _native(tmp_path, b'{"t": 1}')
    assert spike._exports(_box(), Broken(), native, exports) == (
        "export_cmds_failed: the export commands could not be read from the agent's output "
        "(RecursionError)"
    )
    assert list(exports.iterdir()) == []


# --- A child's stderr is capped on disk and never read whole ---


def test_only_the_end_of_child_stderr_is_read(tmp_path: Path) -> None:
    """stream_to_file read the child's stderr whole for its error message: 512 MiB of it took
    Python from 20 to 376 MiB. Only the last 300 bytes are read."""
    import tracemalloc

    script = "head -c 12582912 /dev/zero >&2; printf 'the last words' >&2; exit 3"
    tracemalloc.start()
    try:
        with pytest.raises(collect.CollectError) as caught:
            collect.stream_to_file(["sh", "-c", script], tmp_path / "out", max_bytes=MIB,
                                   timeout_s=60)  # fmt: skip
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 3 * MIB, f"peaked at {peak >> 20} MiB for 12 MiB of stderr"
    message = str(caught.value)
    assert message.endswith("the last words")
    assert len(message.split("exit 3: ", 1)[1]) == 300
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("keep_partial", [False, True])
def test_a_child_over_its_stderr_cap_is_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keep_partial: bool
) -> None:
    """The stderr file had no cap: it grew for as long as the child ran. Now the child is
    stopped. The proxy log (keep_partial) keeps what came first, so its run is kept too."""
    monkeypatch.setattr(collect, "_MAX_ERR_BYTES", MIB)
    script = "printf abc; head -c 2097152 /dev/zero >&2; exec sleep 30"
    started = time.monotonic()
    with pytest.raises(collect.CollectError, match="stderr exceeded 1048576 bytes") as caught:
        collect.stream_to_file(["sh", "-c", script], tmp_path / "out", max_bytes=MIB,
                               timeout_s=30, keep_partial=keep_partial)  # fmt: skip
    assert time.monotonic() - started < 10
    assert isinstance(caught.value, collect.OutputCapped) is keep_partial
    if keep_partial:
        assert (tmp_path / "out").read_bytes() == b"abc"
    else:
        assert not (tmp_path / "out").exists()


def test_stderr_past_its_cap_before_the_first_check_is_caught(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A child that has already exited is held to the cap too, so the outcome does not depend
    on when the size was checked."""
    monkeypatch.setattr(collect, "_MAX_ERR_BYTES", 1000)
    monkeypatch.setattr(collect, "_POLL_S", 10.0)
    with pytest.raises(collect.CollectError, match="stderr exceeded 1000 bytes"):
        collect.stream_to_file(["sh", "-c", "head -c 5000 /dev/zero >&2"], tmp_path / "out",
                               max_bytes=MIB, timeout_s=10)  # fmt: skip


def test_a_process_left_holding_stderr_does_not_delay_the_result(tmp_path: Path) -> None:
    """stderr is a file, not a pipe: a process the child leaves behind with stderr open cannot
    hold the call past the child's exit."""
    started = time.monotonic()
    out = collect.stream_to_file(["sh", "-c", "printf abc; sleep 8 >/dev/null & exit 0"],
                                 tmp_path / "out", max_bytes=MIB, timeout_s=30)  # fmt: skip
    assert out.read_bytes() == b"abc"
    assert time.monotonic() - started < 5


# --- The session archive is extracted from its file, never read whole ---


def test_the_session_archive_is_extracted_from_its_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """home_tar read the session archive (capped at 600 MiB) whole before extracting it: a 576 MiB
    archive took Python from 20 to 591 MiB, against 20 MiB extracting from the file. The
    archive stays in a private temporary folder, removed afterwards."""
    import shutil
    import tempfile
    import tracemalloc

    big = tmp_path / "big.jsonl"
    with open(big, "wb") as out:
        for _ in range(32):
            out.write(b"x" * MIB)
    prebuilt = tmp_path / "prebuilt.tar"
    with tarfile.open(prebuilt, "w") as tar:
        info = tar.gettarinfo(str(big), arcname=".fake/session/big.jsonl")
        info.mode = 0o600
        with open(big, "rb") as source:
            tar.addfile(info, source)
    written: list[Path] = []

    def docker_tar(argv: list[str], dest: Path, **kwargs: object) -> Path:
        written.append(dest)
        shutil.copyfile(prebuilt, dest)
        return dest

    monkeypatch.setattr(collect, "stream_to_file", docker_tar)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    session = tmp_path / "session"
    session.mkdir()
    started = time.monotonic()
    tracemalloc.start()
    try:
        assert spike._collect_session("agent", [".fake/session"], session) is None
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert time.monotonic() - started < 10
    assert peak < 4 * MIB, f"peaked at {peak >> 20} MiB for a 32 MiB archive"
    assert (session / ".fake/session/big.jsonl").stat().st_size == 32 * MIB
    assert written and not written[0].exists()
    assert list((tmp_path / "tmp").iterdir()) == [], "the archive's folder is removed"
