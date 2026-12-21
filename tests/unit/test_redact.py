import base64
import contextlib
import json
import re
import secrets as pysecrets
import textwrap
import tomllib
import urllib.parse
from pathlib import Path
from typing import Any

import pytest

from tests.unit.tokens import FAKE_OAUTH, fake_bearer_value, fake_jwt
from tryout.secrets import redact
from tryout.secrets.redact import Redactor, scan_tree, secret_values

ROOT = Path(__file__).resolve().parents[2]


def test_redacts_exact_value_and_encodings() -> None:
    token = FAKE_OAUTH
    b64 = base64.b64encode(token.encode()).decode()
    url = urllib.parse.quote(token, safe="")
    js = json.dumps(token)[1:-1]
    text = f"literal {token}\nbase64 {b64}\nurl {url}\njson {js}\n"
    out, count = Redactor([token.encode()]).redact_text(text)
    assert count == 4
    for form in (token, b64, url, js, b64.rstrip("=")):
        assert form not in out
    assert out.count("[REDACTED:secret]") == 4


def test_redacts_encodings_that_differ_from_literal() -> None:
    secret = 'p/a+s"s\\w~o rd-0123456789abcdef'
    forms = {
        "b64": base64.b64encode(secret.encode()).decode(),
        "b64url": base64.urlsafe_b64encode(secret.encode()).decode().rstrip("="),
        "url": urllib.parse.quote(secret, safe=""),
        "url_plus": urllib.parse.quote_plus(secret),
        "json": json.dumps(secret)[1:-1],
    }
    assert len(set(forms.values()) | {secret}) == 6
    text = " | ".join([secret, *forms.values()])
    out, count = Redactor([secret.encode()]).redact_text(text)
    assert count == 6
    for form in [secret, *forms.values()]:
        assert form not in out


def test_redacts_base64_of_secret_embedded_in_longer_blob() -> None:
    token = FAKE_OAUTH
    for prefix in (b"user:", b"us:", b"u:"):
        blob = base64.b64encode(prefix + token.encode() + b":tail").decode()
        out, count = Redactor([token.encode()]).redact_text(f"Authorization: Basic {blob}")
        assert count >= 1, prefix
        # Three Qs encode to "UVFR" at any alignment-free position inside the blob.
        assert "UVFRUVFRUVFR" not in out, prefix


def test_json_credential_leaves_redacted() -> None:
    access = "A" * 20 + "b" * 20
    refresh = "R" * 20 + "z" * 20
    blob = json.dumps({"tokens": {"access": access, "refresh": refresh}, "expires": 1}).encode()
    values = secret_values(blob)
    assert blob in values
    assert access.encode() in values and refresh.encode() in values
    out, count = Redactor(values).redact_text(f"got {access} then\n{refresh}\nexpires 1")
    assert access not in out and refresh not in out
    assert count == 2
    assert "expires 1" in out


def test_secret_values_plain_tokens() -> None:
    blob = b"short " + b"x" * 16 + b"\n" + b"y" * 15 + b"\n"
    values = secret_values(blob)
    assert b"x" * 16 in values
    assert b"y" * 15 not in values
    assert b"short" not in values


def test_pattern_redaction_without_known_secret() -> None:
    bearer = fake_bearer_value()
    jwt = fake_jwt()
    text = f"token={FAKE_OAUTH}\nAuthorization: Bearer {bearer}\nid_token: {jwt}\n"
    out, count = Redactor([]).redact_text(text)
    assert FAKE_OAUTH not in out
    assert bearer not in out
    assert jwt not in out
    assert count == 3
    assert "[REDACTED:pattern]" in out


def test_strips_account_and_org_ids() -> None:
    text = '{"account_uuid":"a1","organization_uuid":"o1","model":"m"}'
    out, count = Redactor([]).redact_text(text)
    data = json.loads(out)
    assert data == {
        "account_uuid": "[REDACTED:id]",
        "organization_uuid": "[REDACTED:id]",
        "model": "m",
    }
    assert count == 2


def test_strips_ids_in_escaped_json_and_numbers() -> None:
    inner = json.dumps({"user_id": 12345, "email": "someone@example.com", "org-id": "x"})
    text = json.dumps({"type": "tool_result", "content": inner})
    out, count = Redactor([]).redact_text(text)
    assert "12345" not in out
    assert "someone@example.com" not in out
    assert count == 3
    assert json.loads(json.loads(out)["content"])["user_id"] == "[REDACTED:id]"


def test_redact_file_and_tree(tmp_path: Path) -> None:
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "a" / "b" / "native.ndjson").write_text(json.dumps({"t": FAKE_OAUTH}) + "\n")
    (tmp_path / "bin.dat").write_bytes(b"\xff\xfe" + FAKE_OAUTH.encode() + b"\x00")
    (tmp_path / "clean.txt").write_text("nothing here\n")
    assert Redactor([FAKE_OAUTH.encode()]).redact_tree(tmp_path) == 2
    assert FAKE_OAUTH.encode() not in (tmp_path / "bin.dat").read_bytes()
    assert (tmp_path / "bin.dat").read_bytes().startswith(b"\xff\xfe")
    assert (tmp_path / "clean.txt").read_text() == "nothing here\n"


def test_scan_finds_nothing_after_redaction(tmp_path: Path) -> None:
    nested = tmp_path / "session" / "projects"
    nested.mkdir(parents=True)
    (nested / "log.jsonl").write_text(json.dumps({"auth": FAKE_OAUTH}) + "\n")
    (tmp_path / "stderr.log").write_text(f"debug: header x-api-key {FAKE_OAUTH}\n")
    secrets = [FAKE_OAUTH.encode()]
    before = scan_tree(tmp_path, secrets)
    assert len(before) >= 1
    assert all(FAKE_OAUTH not in repr(finding) for finding in before)
    Redactor(secrets).redact_tree(tmp_path)
    assert scan_tree(tmp_path, secrets) == []


def test_scan_reports_literal_hits_with_path_and_line(tmp_path: Path) -> None:
    secret = "plain-secret-value-1234567890"
    (tmp_path / "f.txt").write_text(f"one\ntwo {secret}\n")
    findings = scan_tree(tmp_path, [secret.encode()])
    assert any(f.path == "f.txt" and f.line == 2 and f.kind == "secret" for f in findings)


def test_patterns_match_gitleaks_custom_rules() -> None:
    rules = tomllib.loads((ROOT / ".gitleaks.toml").read_text())["rules"]
    from_toml = {rule["id"]: rule["regex"] for rule in rules}
    assert from_toml == redact.GITLEAKS_CUSTOM_RULES


def test_scan_tree_checks_names_and_link_targets(tmp_path: Path) -> None:
    from tryout.secrets.redact import scan_tree

    secret = "plain-credential-value-1234567890"
    (tmp_path / "session").mkdir()
    (tmp_path / "session" / f"cache-{secret}.json").write_text("{}\n")
    (tmp_path / f"dir-{FAKE_OAUTH}").mkdir()
    (tmp_path / "link").symlink_to(f"/home/agent/{secret}")
    findings = scan_tree(tmp_path, [secret.encode()])
    kinds = sorted(f.kind for f in findings)
    assert "name:secret" in kinds and "link:secret" in kinds
    assert "name:pattern:anthropic-oauth" in kinds
    for f in findings:
        assert secret not in f.path and FAKE_OAUTH not in f.path


# --- Fix round 1: encodings that slip through (S6), paths in findings (S4), streaming ---


def _opaque() -> str:
    """A non-periodic credential with no known pattern, built at runtime."""
    return "c" + pysecrets.token_urlsafe(45)[:59]


def _decoded_runs(text: str) -> bytes:
    """Every maximal base64 run in ``text`` (newlines removed), decoded at all alignments."""
    joined = text.replace("\r", "").replace("\n", "")
    out = b""
    for run in re.findall(r"[A-Za-z0-9+/=_-]{8,}", joined):
        for shift in range(4):
            piece = run[shift:]
            piece = piece[: len(piece) - len(piece) % 4]
            for decode in (base64.b64decode, base64.urlsafe_b64decode):
                with contextlib.suppress(ValueError):
                    out += decode(piece) + b"|"
    return out


@pytest.mark.parametrize("encode", [base64.b64encode, base64.urlsafe_b64encode])
def test_redacts_base64_wrapped_at_76_columns(encode: Any) -> None:
    secret = _opaque()
    blob = f"PATH=/usr/bin\nTOKEN={secret}\nHOME=/home/agent\nSHELL=/bin/sh\n".encode()
    wrapped = "\n".join(textwrap.wrap(encode(blob).decode(), 76))
    assert secret.encode()[:24] in _decoded_runs(wrapped), "the probe must hold the secret"
    out, count = Redactor([secret.encode()]).redact_text(wrapped)
    assert count >= 1
    assert secret.encode()[:24] not in _decoded_runs(out)
    assert secret.encode()[-24:] not in _decoded_runs(out)


@pytest.mark.parametrize("sep", ["\n", "\r\n", "\n  "])
def test_redacts_secret_split_across_lines(sep: str) -> None:
    secret = _opaque()
    out, count = Redactor([secret.encode()]).redact_text("tok=" + secret[:30] + sep + secret[30:])
    assert count == 1
    assert secret[:20] not in out and secret[-20:] not in out


def test_redacts_hex_encoding() -> None:
    secret = _opaque()
    hexed = secret.encode().hex()
    for text in (hexed, hexed.upper(), f"dump: {hexed}\n"):
        out, count = Redactor([secret.encode()]).redact_text(text)
        assert count == 1 and hexed[:32].lower() not in out.lower()


def test_redacts_24_character_prefix() -> None:
    secret = _opaque()
    redactor = Redactor([secret.encode()])
    out, count = redactor.redact_text("token=" + secret[:24] + "...")
    assert count == 1 and secret[:24] not in out
    assert redactor.redact_text("token=" + secret[:20] + "...")[1] == 0


def test_no_prefix_form_for_a_whole_json_blob() -> None:
    secret = _opaque()
    blob = json.dumps({"access_token": secret, "token_type": "Bearer"}).encode()
    redactor = Redactor(secret_values(blob))
    boilerplate = blob.decode()[:24]  # '{"access_token": "' plus 6 characters
    assert redactor.redact_text(boilerplate + "zzzz-unrelated")[1] == 0


def test_scan_finds_wrapped_and_split_forms(tmp_path: Path) -> None:
    secret = _opaque()
    blob = f"X=1\nTOKEN={secret}\n".encode()
    (tmp_path / "env.b64").write_text("\n".join(textwrap.wrap(base64.b64encode(blob).decode(), 76)))
    (tmp_path / "split.log").write_text("a\n" + secret[:30] + "\n" + secret[30:] + "\n")
    found = {(f.path, f.kind) for f in scan_tree(tmp_path, [secret.encode()])}
    assert ("env.b64", "secret") in found and ("split.log", "secret") in found


def test_redact_file_streams_and_handles_chunk_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(redact, "_STREAM_CHUNK", 97)
    monkeypatch.setattr(redact, "_HOLD_SLACK", 64)
    secret = _opaque()
    redactor = Redactor([secret.encode(), FAKE_OAUTH.encode()])
    wrapped = "\n".join(textwrap.wrap(base64.b64encode(b"K=" + secret.encode()).decode(), 76))
    pieces = [f"line {i} " + ("x" * (i % 13)) + "\n" for i in range(400)]
    for at, needle in ((37, secret), (120, wrapped), (211, FAKE_OAUTH), (300, secret[:24])):
        pieces.insert(at, needle + "\n")
    text = "".join(pieces) + '{"emailAddress": "a@b.c"}\n'
    for offset in range(0, 200, 7):  # move every needle across chunk boundaries
        path = tmp_path / f"f{offset}.log"
        path.write_text("y" * offset + text)
        expected = redactor.redact_text("y" * offset + text)
        assert redactor.redact_file(path) == expected[1]
        assert path.read_text() == expected[0]
        assert secret[:20] not in path.read_text()


def test_redact_file_does_not_read_whole_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sizes: list[int] = []
    real_open = open

    class Spy:
        def __init__(self, handle: Any) -> None:
            self.handle = handle

        def read(self, size: int = -1) -> bytes:
            sizes.append(size)
            return self.handle.read(size)

        def __enter__(self) -> "Spy":
            return self

        def __exit__(self, *exc: object) -> None:
            self.handle.close()

    def spy_open(path: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        handle = real_open(path, mode, *args, **kwargs)
        return Spy(handle) if mode == "rb" else handle

    path = tmp_path / "big.log"
    path.write_bytes(b"z" * (3 * redact._STREAM_CHUNK + 5))
    monkeypatch.setattr(redact, "open", spy_open, raising=False)
    Redactor([FAKE_OAUTH.encode()]).redact_file(path)
    assert sizes and all(0 < size <= redact._STREAM_CHUNK for size in sizes)


def test_findings_never_carry_the_secret_in_their_path(tmp_path: Path) -> None:
    secret = _opaque()
    for value in (secret, FAKE_OAUTH):
        (tmp_path / f"cred-{value}.txt").write_text(f"x {value}\n")
    (tmp_path / f"dir-{secret}").mkdir()
    (tmp_path / f"dir-{secret}" / "inner.txt").write_text(f"{FAKE_OAUTH}\n")
    findings = scan_tree(tmp_path, [secret.encode()])
    assert {f.kind for f in findings} >= {"secret", "name:secret", "pattern:anthropic-oauth"}
    for f in findings:
        assert secret not in f.path and FAKE_OAUTH not in f.path, f
        assert secret[:24] not in f.path


def test_cli_scan_prints_no_secret_from_a_file_name(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from tryout.cli import app

    (tmp_path / f"cred-{FAKE_OAUTH}.txt").write_text(f"{FAKE_OAUTH}\n")
    result = CliRunner().invoke(app, ["secrets", "scan", str(tmp_path), "--no-keychain"])
    assert result.exit_code == 1
    assert "pattern:anthropic-oauth" in result.output
    assert FAKE_OAUTH not in result.output and FAKE_OAUTH[:24] not in result.output


def test_email_address_key_is_redacted() -> None:
    out, count = Redactor([]).redact_text('{"emailAddress": "me@example.com", "x": 1}')
    assert count == 1 and "me@example.com" not in out


# --- Fix round 2: gitleaks suppressions never apply; credential fields ---


def _akia() -> str:
    return "AKIA" + "".join(pysecrets.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567") for _ in range(16))


def test_scan_ignores_gitleaksignore_files_and_allow_comments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "tree"
    root.mkdir()
    (root / "a.py").write_text(f'A = "{_akia()}"\n')
    (root / "b.py").write_text(f'B = "{_akia()}"  # gitleaks:allow\n')
    fingerprints = [f"{root.resolve()}/a.py:aws-access-token:1", f"{root}/a.py:aws-access-token:1"]
    (root / ".gitleaksignore").write_text("\n".join(fingerprints) + "\n")
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    (cwd / ".gitleaksignore").write_text("\n".join(fingerprints) + "\n")
    monkeypatch.chdir(cwd)
    found = {(f.path, f.kind) for f in scan_tree(root, [])}
    assert ("a.py", "gitleaks:aws-access-token") in found
    assert ("b.py", "gitleaks:aws-access-token") in found
    assert (root / ".gitleaksignore").is_file(), "the scanned tree is left as it was"
    assert sorted(p.name for p in root.iterdir()) == [".gitleaksignore", "a.py", "b.py"]


def _tok(prefix: str = "") -> str:
    return prefix + pysecrets.token_urlsafe(30)


def test_secret_values_takes_only_secret_fields_from_credential_files() -> None:
    access, refresh = _tok("sk-ant-oat01-"), _tok("sk-ant-ort01-")
    claude = json.dumps(
        {
            "claudeAiOauth": {
                "accessToken": access,
                "refreshToken": refresh,
                "expiresAt": 1798761600000,
                "scopes": ["user:inference", "user:profile", "user:sessions:claude_code"],
                "subscriptionType": "max",
                "rateLimitTier": "default_claude_max_20x",
            }
        }
    ).encode()
    values = secret_values(claude, "claude_code")
    assert {access.encode(), refresh.encode(), claude} <= set(values)
    for public in (b"default_claude_max_20x", b"user:sessions:claude_code", b"user:inference"):
        assert public not in values

    a, r, k = _tok(), _tok(), _tok("sk-")
    opencode = json.dumps(
        {
            "opencode": {"type": "oauth", "access": a, "refresh": r, "expires": 1},
            "anthropic": {"type": "api", "key": k},
            "provider-with-long-name": {"type": "wellknown-provider-type-name"},
        }
    ).encode()
    values = secret_values(opencode, "opencode")
    assert {a.encode(), r.encode(), k.encode()} <= set(values)
    assert b"wellknown-provider-type-name" not in values

    at, rt, it = _tok(), _tok(), fake_jwt()
    grok = json.dumps(
        {
            "access_token": at,
            "refresh_token": rt,
            "id_token": it,
            "token_type": "Bearer",
            "scope": "openid profile email offline_access api",
            "expires_in": 3600,
        }
    ).encode()
    values = secret_values(grok, "grok")
    assert {at.encode(), rt.encode(), it.encode()} <= set(values)
    assert b"openid profile email offline_access api" not in values


def test_secret_values_keeps_unknown_token_named_fields() -> None:
    hidden = _tok()
    blob = json.dumps({"session": {"weirdSessionToken": hidden, "plan": "supergrok-heavy-tier"}})
    values = secret_values(blob.encode(), "grok")
    assert hidden.encode() in values
    assert b"supergrok-heavy-tier" not in values


def test_findings_carry_a_value_fingerprint_never_the_value(tmp_path: Path) -> None:
    import hashlib

    key, other = _akia(), _akia()
    (tmp_path / "a.py").write_text(f'K = "{key}"\nT = "{FAKE_OAUTH}"\n')
    (tmp_path / "b.py").write_text(f'K = "{other}"\n')
    findings = scan_tree(tmp_path, [])
    by_kind = {(f.path, f.kind): f for f in findings}
    akia_a = by_kind[("a.py", "gitleaks:aws-access-token")]
    akia_b = by_kind[("b.py", "gitleaks:aws-access-token")]
    assert akia_a.fingerprint == hashlib.sha256(key.encode()).hexdigest()
    assert akia_a.fingerprint != akia_b.fingerprint
    oauth = by_kind[("a.py", "pattern:anthropic-oauth")]
    assert oauth.fingerprint == hashlib.sha256(FAKE_OAUTH.encode()).hexdigest()
    for f in findings:
        text = repr(f)
        assert key not in text and other not in text and FAKE_OAUTH not in text


# --- Fix round 3 ---


def test_symlinked_gitleaksignore_is_moved_aside_too(tmp_path: Path) -> None:
    import os

    root = (tmp_path / "tree").resolve()
    root.mkdir()
    (root / "a.py").write_text(f'A = "{_akia()}"\n')
    (root / "ignore.txt").write_text(f"{root}/a.py:aws-access-token:1\na.py:aws-access-token:1\n")
    os.symlink("ignore.txt", root / ".gitleaksignore")
    found = {(f.path, f.kind) for f in scan_tree(root, [])}
    assert ("a.py", "gitleaks:aws-access-token") in found
    assert (root / ".gitleaksignore").is_symlink(), "restored as it was"
    assert os.readlink(root / ".gitleaksignore") == "ignore.txt"


def test_truncated_known_token_leaves_no_tail() -> None:
    real = "sk-ant-" + "oat01-" + pysecrets.token_urlsafe(70)
    # From 33 characters on the token pattern matches the cut token whole; the prefix form
    # (24 characters) must not eat the pattern's head first and leave the tail behind.
    for cut in (33, 40, 53, 70):
        out, _ = Redactor([real.encode()]).redact_text(f'"host":"aaaaaaaaaa{real[:cut]}"')
        assert real[13:cut] not in out, cut
        assert real[:24] not in out
    out, _ = Redactor([real.encode()]).redact_text(f"x {real} y")
    assert out == "x [REDACTED:secret] y", "a whole known token keeps the secret label"


@pytest.mark.parametrize(
    "key",
    [
        "privateKey", "private_key", "secretKey", "secret_key", "sessionKey", "session_key",
        "accessKey", "access_key", "credential", "credentials", "cookie", "session_cookie",
        "jwt", "id_jwt",
    ],
)  # fmt: skip
def test_secret_values_fallback_field_names(key: str) -> None:
    value = _tok()
    blob = json.dumps({"x": {key: value, "tier": "some-public-tier-name"}}).encode()
    values = secret_values(blob, "grok")
    assert value.encode() in values
    assert b"some-public-tier-name" not in values


def test_redactor_without_patterns_keeps_fixtures_and_ids() -> None:
    text = f'K = "{FAKE_OAUTH}"\n{{"email": "a@b.c"}}\nJ = "{fake_jwt()}"\n'
    secret = _opaque()
    redactor = Redactor([secret.encode()], patterns=False)
    assert redactor.redact_text(text) == (text, 0)
    out, count = redactor.redact_text(text + secret)
    assert count == 1 and secret not in out and FAKE_OAUTH in out


def _fake_gitleaks(marker: str, line: int) -> Any:
    """A gitleaks stand-in that reports ``line`` of a.log while ``marker`` is in the file,
    with values that are not literally in the file (as for a decoded secret)."""

    def hits(root: Path, redactor: Redactor) -> list[Any]:
        path = root / "a.log"
        if not path.exists() or marker not in path.read_text():
            return []
        finding = redact.Finding("a.log", line, "gitleaks:generic-api-key", "f" * 64)
        return [redact._Hit(finding, "a.log", ("decoded-not-here", "match-not-here"), (line, line))]

    return hits


def test_scrub_falls_back_to_the_reported_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a.log").write_text("keep one\nhas MARK here\nkeep three\n")
    monkeypatch.setattr(redact, "_gitleaks_hits", _fake_gitleaks("MARK", 2))
    found, left = redact.scrub_tree(tmp_path, [])
    assert [f.kind for f in found] == ["gitleaks:generic-api-key"] and left == []
    assert (tmp_path / "a.log").read_text() == "keep one\n[REDACTED:residue]\nkeep three\n"


def test_scrub_stubs_a_file_whose_hit_it_cannot_locate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a.log").write_text("MARK\n")
    (tmp_path / "b.log").write_text("kept\n")
    monkeypatch.setattr(redact, "_gitleaks_hits", _fake_gitleaks("MARK", 99))
    found, left = redact.scrub_tree(tmp_path, [])
    assert found and left == []
    assert "MARK" not in (tmp_path / "a.log").read_text()
    assert (tmp_path / "a.log").read_text().startswith("[REDACTED:residue]")
    assert (tmp_path / "b.log").read_text() == "kept\n"


def test_scrub_leaves_known_forms_for_the_caller_and_exempt_files_alone(tmp_path: Path) -> None:
    key = _akia()
    (tmp_path / "agent.diff").write_text(f'+KEY = "{key}"\n')
    (tmp_path / "log.txt").write_text(f'KEY = "{key}"\n')
    found, left = redact.scrub_tree(tmp_path, [], exempt=frozenset({"agent.diff"}))
    assert left == [] and [f.path for f in found] == ["log.txt"]
    assert key in (tmp_path / "agent.diff").read_text(), "exempt: vetted by diff_trees"
    assert key not in (tmp_path / "log.txt").read_text()
    (tmp_path / f"n-{FAKE_OAUTH}").write_text("x\n")
    before = (tmp_path / "log.txt").read_text()
    found, left = redact.scrub_tree(tmp_path, [FAKE_OAUTH.encode()])
    assert [f.kind for f in left] == ["name:secret"]
    assert (tmp_path / "log.txt").read_text() == before, "nothing touched when a known form is left"
