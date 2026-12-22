"""Task 6b: every value derived from an agent-writable file is untrusted (synthetic values only).

The reviewer's round-6 probes, each as a regression test with a wall-clock bound:
readback_known, readback_known2, readback_staged, worst_hex, overshoot, probe_known_plant,
probe_proxy_scrub, probe_meta_codes and probe_final.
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
import tarfile
import time
import urllib.parse
from pathlib import Path

import pytest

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


# --- Finding 1: values read back from the agent-writable credential file ---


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
    """readback_known.py, readback_known2.py, readback_staged.py: 16,000 tokens took 21.6 s per
    matcher build; 61,000 did not finish in 11 CPU-minutes."""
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
    """probe_known_plant.py: each case deleted the run with no meta.json."""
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


# --- Finding 2: every matcher pass inside the time budget; planted values linear ---

KIB = 1024


def _planted_ids(values: list[str]) -> list[bytes]:
    doc = json.dumps({"members": [{"user_id": v} for v in values]}).encode()
    harvest = harvest_account_ids([BLOB], [], read_back=[doc])
    assert harvest.capped is None and not harvest.rejected
    return harvest.ids


def _worst(kind: str, length: int) -> tuple[list[str], str, list[str]]:
    """worst_hex.py: planted values whose encoded forms are long period-1 runs."""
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
    """worst_hex.py: 8 planted 320-byte values cost 122-139 s/MiB (hex), 67-77 (URL)."""
    planted, filler, tails = _worst(kind, length)
    redactor = Redactor(KNOWN, ids=_planted_ids(planted))
    text = filler * (MIB // len(filler)) + " " + " ".join(tails)
    started = time.monotonic()
    out, _ = redactor.redact_text(text)
    elapsed = time.monotonic() - started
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


# --- Finding 3: no pass may change proxy.jsonl without voiding ---


def _proxy_line(host: str) -> str:
    record = {"ts": "t", "host": host, "host_len": len(host), "port": 443, "decision": "allow",
              "reason": "x", "bytes_up": 9000, "bytes_down": 1, "ms": 5}  # fmt: skip
    return json.dumps(record, separators=(",", ":"))


@pytest.mark.parametrize("traj", ["api_key: {host}", "password={host}"])
def test_the_scrub_changing_the_proxy_log_voids_the_run(tmp_path: Path, traj: str) -> None:
    """probe_proxy_scrub.py: the residue pass blanked an exfiltration host with no proxy void."""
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


# --- Finding 4: an agent-triggerable failure keeps meta.json ---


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
    """probe_final.py (c): extract_tree refusals on agent-made session trees deleted the run."""
    monkeypatch.setattr(collect, "home_tar", lambda container, paths: _tar(files, links))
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


# --- Finding 5: void reasons are fixed codes, written after redaction, never matched ---


def test_a_planted_value_cannot_erase_a_void_reason(tmp_path: Path) -> None:
    """probe_final.py (d) and probe_meta_codes.py: a void reason became [REDACTED:account_id]."""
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


# --- probe_final.py (a) and (b): the merged spans and the kept diff still hold ---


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
    diff = collect.diff_trees(_tar(dict(base)), _tar(dict(final)), secrets=KNOWN, ids=IDS)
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
