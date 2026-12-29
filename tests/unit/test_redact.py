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


# --- Encoded secrets, paths in findings, streaming ---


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


# --- gitleaks suppressions never apply; credential fields ---


def _akia() -> str:
    # No character twice: gitleaks skips a key with many repeats, about 1 random key in 5,000.
    return "AKIA" + "".join(pysecrets.SystemRandom().sample("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567", 16))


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


# --- Symlinked ignore files, truncated tokens and more field names ---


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
    assert key in (tmp_path / "agent.diff").read_text(), "exempt: vetted by write_diff"
    assert key not in (tmp_path / "log.txt").read_text()
    (tmp_path / f"n-{FAKE_OAUTH}").write_text("x\n")
    before = (tmp_path / "log.txt").read_text()
    found, left = redact.scrub_tree(tmp_path, [FAKE_OAUTH.encode()])
    assert [f.kind for f in left] == ["name:secret"]
    assert (tmp_path / "log.txt").read_text() == before, "nothing touched when a known form is left"


# --- Account identifiers, matched by value (synthetic values only) ---

from tests.unit.tokens import (  # noqa: E402
    FAKE_ACCOUNT_UUID,
    FAKE_EMAIL,
    FAKE_ORG_UUID,
    fake_account_blob,
)

IDS = [FAKE_EMAIL.encode(), FAKE_ACCOUNT_UUID.encode()]


def _unsigned_jwt(claims: dict[str, object]) -> str:
    def part(obj: object) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{part({'alg': 'none'})}.{part(claims)}.{'s' * 24}"


def test_account_ids_from_a_credential_blob() -> None:
    assert sorted(redact.account_ids(fake_account_blob(), credential=True)) == sorted(
        [FAKE_EMAIL.encode(), FAKE_ACCOUNT_UUID.encode(), FAKE_ORG_UUID.encode()]
    )
    blob = json.dumps(
        {
            "tokens": {"access_token": FAKE_OAUTH, "token_type": "bearer"},
            "user": {"id": "user_7Hq2mZ9x", "login": "Second@Example.test"},
            "id_token": _unsigned_jwt({"sub": "auth0|5551234abc", "email": "third@example.test"}),
        }
    ).encode()
    # ID-like keys, an ``id`` under an account-like parent, every email-shaped value of the
    # credential file (case kept) and the identity claims of a JWT inside it.
    assert sorted(redact.account_ids(blob, credential=True)) == sorted(
        [b"user_7Hq2mZ9x", b"Second@Example.test", b"auth0|5551234abc", b"third@example.test"]
    )
    toml = f'access_token = "{FAKE_OAUTH}"\nemail = "{FAKE_EMAIL.upper()}"\n'.encode()
    assert redact.account_ids(toml, credential=True) == [FAKE_EMAIL.upper().encode()]


@pytest.mark.parametrize(
    "value",
    [42, 1234567, True, None, "", "anonymous", "personal", "short1", "--------",
     "00000000-0000-0000-0000-000000000000", "has space 12345678", "a@b.c", "ab@c.de"],
)  # fmt: skip
def test_account_id_floor_skips_placeholders_and_short_values(value: object) -> None:
    blob = json.dumps({"account": {"user_id": value, "id": value}, "email": value}).encode()
    assert redact.account_ids(blob, credential=True) == []


def test_an_over_long_account_id_is_a_cap_not_a_placeholder() -> None:
    blob = json.dumps({"account": {"user_id": "x1" * 200}}).encode()
    with pytest.raises(redact.AccountIdCapError, match="over 320 bytes"):
        redact.account_ids(blob, credential=True)


def test_account_ids_in_session_files_come_from_json_keys_only(tmp_path: Path) -> None:
    lines = [
        {"type": "system", "account": {"emailAddress": FAKE_EMAIL.upper()}},
        # Repo content echoed in tool output is a string: never parsed, never harvested.
        {"type": "tool_result", "output": json.dumps({"email": "someone@else.test",
                                                       "user_id": "u-123456789"})},
        {"type": "assistant", "text": "write to another@else.test", "sessionId": "s-123456789",
         "uuid": "1b4e28ba-2fa1-41d2-883f-0016d3cca427"},
    ]  # fmt: skip
    (tmp_path / "s.jsonl").write_text("\n".join(json.dumps(line) for line in lines) + "\n")
    profile = {"oauthAccount": {"accountUuid": FAKE_ACCOUNT_UUID}}
    (tmp_path / "profile.json").write_text(json.dumps(profile, indent=2))
    (tmp_path / "notes.toml").write_text('email = "toml@else.test"\n')
    files = [tmp_path / name for name in ("s.jsonl", "profile.json", "notes.toml")]
    harvest = redact.harvest_account_ids([], files)
    assert harvest.capped is None
    assert sorted(harvest.ids) == sorted([FAKE_EMAIL.upper().encode(), FAKE_ACCOUNT_UUID.encode()])


def test_numeric_account_id_matches_only_as_a_whole_number() -> None:
    blob = json.dumps({"user_id": 123456789}).encode()
    assert redact.account_ids(blob, credential=True) == [b"123456789"]
    out, count = Redactor([], ids=[b"123456789"]).redact_text("id 123456789; ts 91234567890")
    assert count == 1 and out == "id [REDACTED:account_id]; ts 91234567890"


def test_redactor_redacts_account_ids_in_any_case_and_encoding() -> None:
    forms = [
        FAKE_EMAIL,
        FAKE_EMAIL.upper(),
        "Owner@Example.Test",
        urllib.parse.quote(FAKE_EMAIL, safe=""),
        base64.b64encode(FAKE_EMAIL.encode()).decode(),
        FAKE_ACCOUNT_UUID.upper(),
    ]
    text = "".join(f"seen {form} here\n" for form in forms) + "keep someone@else.test\n"
    out, count = Redactor([], ids=IDS).redact_text(text)
    assert count == len(forms) and out.count("[REDACTED:account_id]") == len(forms)
    assert "someone@else.test" in out
    assert "owner" not in out.lower() and FAKE_ACCOUNT_UUID not in out.lower()
    assert Redactor([], ids=IDS, patterns=False).redact_text(FAKE_EMAIL) == (
        "[REDACTED:account_id]",
        1,
    )
    assert Redactor([FAKE_OAUTH.encode()], patterns=False).redact_text(FAKE_EMAIL) == (
        FAKE_EMAIL,
        0,
    ), "identifiers are only matched when given"


def test_account_id_findings_carry_a_case_folded_fingerprint(tmp_path: Path) -> None:
    (tmp_path / "a.json").write_text(json.dumps({"e": FAKE_EMAIL}))
    (tmp_path / "b.json").write_text(json.dumps({"e": FAKE_EMAIL.upper()}))
    (tmp_path / f"{FAKE_ACCOUNT_UUID}.json").write_text("{}")
    found = scan_tree(tmp_path, [], ids=IDS)
    contents = [f for f in found if f.kind == "account_id"]
    assert len(contents) == 2 and contents[0].fingerprint == contents[1].fingerprint != ""
    names = [f for f in found if f.kind == "name:account_id"]
    assert len(names) == 1 and names[0].path == "[REDACTED:account_id].json"
    assert names[0].fingerprint == redact._fingerprint(FAKE_ACCOUNT_UUID)
    assert not any(FAKE_EMAIL in f.path or FAKE_ACCOUNT_UUID in f.path for f in found)
    assert scan_tree(tmp_path, []) == [], "no identifiers given, no account_id findings"


def test_account_id_redaction_holds_across_streaming_cuts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(redact, "_STREAM_CHUNK", 97)
    monkeypatch.setattr(redact, "_HOLD_SLACK", 8)
    redactor = Redactor([], ids=IDS, patterns=False)
    pieces = [f"line {i} " + "x" * (i % 11) + "\n" for i in range(300)]
    pieces.insert(150, f"{FAKE_EMAIL.upper()} {FAKE_ACCOUNT_UUID}\n")
    text = "".join(pieces)
    for offset in range(0, 200, 7):
        path = tmp_path / f"f{offset}.log"
        path.write_text("y" * offset + text)
        assert redactor.redact_file(path) == 2
        assert "owner" not in path.read_text().lower()
        assert FAKE_ACCOUNT_UUID[:8] not in path.read_text()


def test_scrub_reports_a_surviving_account_id_and_ignores_it_in_exempt_files(
    tmp_path: Path,
) -> None:
    (tmp_path / "agent.diff").write_text(f' "maintainer": "{FAKE_EMAIL}",\n')
    found, left = redact.scrub_tree(tmp_path, [], ids=IDS, exempt=frozenset({"agent.diff"}))
    assert (found, left) == ([], []), "agent.diff was vetted against the base by write_diff"
    (tmp_path / f"{FAKE_ACCOUNT_UUID}.log").write_text("x\n")
    found, left = redact.scrub_tree(tmp_path, [], ids=IDS, exempt=frozenset({"agent.diff"}))
    assert [f.kind for f in left] == ["name:account_id"]
    assert (tmp_path / f"{FAKE_ACCOUNT_UUID}.log").exists(), "the caller decides: nothing touched"


def test_redact_id_names_renames_entries_and_repoints_links(tmp_path: Path) -> None:
    folder = tmp_path / "accounts" / FAKE_ACCOUNT_UUID
    folder.mkdir(parents=True)
    (folder / f"{FAKE_EMAIL.upper()}.json").write_text("{}\n")
    (tmp_path / "current").symlink_to(f"accounts/{FAKE_ACCOUNT_UUID}")
    (tmp_path / "agent.diff").write_text("kept\n")
    redact.redact_id_names(tmp_path, IDS, exempt=frozenset({"agent.diff"}))
    names = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))
    assert names == [
        "accounts",
        "accounts/[REDACTED:account_id]",
        "accounts/[REDACTED:account_id]/[REDACTED:account_id].json",
        "agent.diff",
        "current",
    ]
    import os

    assert os.readlink(tmp_path / "current") == "accounts/[REDACTED:account_id]"


def test_cli_scan_flags_account_ids_from_stored_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from tryout import cli
    from tryout.secrets import keychain

    # A stand-in Keychain holding one synthetic credential file: the real one is never read.
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    monkeypatch.setattr(keychain, "has", lambda name: name == "grok-credentials")
    monkeypatch.setattr(keychain, "get", lambda name: fake_account_blob())
    (tmp_path / "fixture.json").write_text(json.dumps({"who": FAKE_EMAIL.upper()}) + "\n")
    result = CliRunner().invoke(cli.app, ["secrets", "scan", str(tmp_path)])
    assert result.exit_code == 1
    assert result.output == "fixture.json:1:account_id\n"


# --- A bounded harvest and a per-value matcher ---


def test_identifier_pass_runs_after_token_patterns() -> None:
    # A JWT that is not a known secret but carries the account email: the email's base64 core
    # is inside its payload. Replacing that core first would break the JWT pattern and keep
    # the rest of the token readable; the whole token must go.
    token = _unsigned_jwt({"sub": "auth0|5551234abc", "email": FAKE_EMAIL})
    assert Redactor([], ids=IDS).redact_text(token) == ("[REDACTED:pattern]", 1)
    out, _ = Redactor([], ids=IDS).redact_text(f"Authorization: Bearer {token}")
    assert out == "Authorization: Bearer [REDACTED:pattern]"


def test_bare_jwt_credential_gives_its_identity_claims() -> None:
    token = _unsigned_jwt({"sub": "auth0|5551234abc", "email": FAKE_EMAIL.upper()})
    assert sorted(redact.account_ids(token.encode() + b"\n", credential=True)) == sorted(
        [b"auth0|5551234abc", FAKE_EMAIL.upper().encode()]
    )


def _emails(n: int, width: int = 0) -> list[str]:
    return [f"u{i:0{width}d}@fake.test" for i in range(n)]


@pytest.mark.parametrize(
    ("values", "reason"),
    [
        (_emails(33), "more than 32 account identifiers"),
        (["user_" + "7" * 316], "an account identifier over 320 bytes"),
        ([f"user_{i:02d}_" + "x" * 300 for i in range(27)], "account identifiers over 8192 bytes"),
    ],
    ids=["too many", "too long", "over the budget"],
)
def test_harvest_fails_closed_over_its_caps(tmp_path: Path, values: list[str], reason: str) -> None:
    # Injected credentials, so the agent-writable cap of 8 does not trip first.
    many = json.dumps({"members": [{"user_id": v} for v in values]}).encode()
    harvest = redact.harvest_account_ids([fake_account_blob(), many], [])
    assert harvest.capped == reason
    # What was taken before the cap stays usable, credentials first, within every cap.
    assert harvest.ids[:3] == [FAKE_EMAIL.encode(), FAKE_ACCOUNT_UUID.encode(),
                               FAKE_ORG_UUID.encode()]  # fmt: skip
    assert len(harvest.ids) <= 32 and sum(map(len, harvest.ids)) <= 8192
    assert all(8 <= len(v) <= 320 for v in harvest.ids)


def test_harvest_fails_closed_on_a_declared_file_over_its_size_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(redact, "MAX_ACCOUNT_ID_FILE_BYTES", 1024)
    path = tmp_path / "profile.json"
    path.write_text(json.dumps({"pad": "x" * 2000}))
    harvest = redact.harvest_account_ids([fake_account_blob()], [path])
    assert harvest.capped == "a declared file over 1024 bytes"
    assert len(harvest.ids) == 3


def test_a_normal_credential_blob_harvests_without_a_cap() -> None:
    harvest = redact.harvest_account_ids([fake_account_blob(), b"", FAKE_OAUTH.encode()], [])
    assert harvest.capped is None
    assert harvest.ids == [FAKE_EMAIL.encode(), FAKE_ACCOUNT_UUID.encode(), FAKE_ORG_UUID.encode()]


def test_redactor_builds_one_bounded_matcher_per_identifier() -> None:
    ids = [v.encode() for v in _emails(32, 2)]
    redactor = Redactor([], ids=ids)
    assert len(redactor._id_matchers) == 32, "no single alternation over every identifier"
    text = "".join(f"x {v} y\n" for v in _emails(32, 2))
    out, count = redactor.redact_text(text)
    assert count == 32 and "fake.test" not in out
    with pytest.raises(ValueError, match="at most 32"):
        Redactor([], ids=[*ids, b"another@fake.test"])
    with pytest.raises(ValueError, match="320 bytes"):
        Redactor([], ids=[b"user_" + b"7" * 316])


# --- Linear-time regexes, planted values, merged spans (synthetic values only) ---

import time  # noqa: E402

MIB = 1 << 20


@pytest.mark.parametrize(
    "line",
    ["a." * (MIB // 2), "a" * MIB, "a@" + "b" * (MIB - 3) + "@", "a=b" + " " * MIB + "x"],
    ids=["a.a.", "aaaa", "a@bbb@", "key=value then spaces"],
)
def test_harvest_of_a_1_mib_non_json_credential_line_is_linear(line: str) -> None:
    # The credential read back after the run is agent-writable and may be any text.
    started = time.monotonic()
    found = redact.account_ids(line.encode(), credential=True)
    elapsed = time.monotonic() - started
    assert found == [] and elapsed < 1, f"took {elapsed:.2f} s"


@pytest.mark.parametrize(
    "text",
    ["eyJ" * (MIB // 3), ("eyJ" + "a" * 12 + ".") * (MIB // 16), "Bearer" + " " * MIB],
    ids=["eyJ run", "two-part JWTs", "Bearer then spaces"],
)
def test_token_patterns_are_linear_on_a_1_mib_line(text: str) -> None:
    redactor = Redactor([], ids=IDS)
    started = time.monotonic()
    redactor.redact_text(text)
    list(redactor.matches(text))
    elapsed = time.monotonic() - started
    assert elapsed < 1, f"took {elapsed:.2f} s"


def test_a_jwt_glued_to_a_word_is_still_redacted_from_its_header() -> None:
    token = _unsigned_jwt({"sub": "auth0|5551234abc"})
    assert Redactor([]).redact_text(f"tok{token} x") == ("tok[REDACTED:pattern] x", 1)
    assert Redactor([]).redact_text(f"a.{token}") == ("a.[REDACTED:pattern]", 1)
    kinds = [(k, text) for k, _, text in Redactor([]).matches(f"tok{token}")]
    assert kinds == [("pattern:jwt", token)], "the fingerprinted text is the token alone"


def test_the_email_pattern_keeps_rfc_lengths() -> None:
    assert redact._EMAIL.fullmatch(FAKE_EMAIL)
    assert not redact._EMAIL.fullmatch("x" * 65 + "@example.test"), "local part over 64"
    assert redact._EMAIL.findall(f"to:{FAKE_EMAIL}, cc:Second@Example.test") == [
        FAKE_EMAIL, "Second@Example.test"
    ]  # fmt: skip


@pytest.mark.parametrize(
    "planted",
    [',"emailAddress":"o', 'example.test","type":"x"', 'Address":"owner@exa'],
)
def test_an_overlapping_planted_value_leaves_no_fragment_of_the_real_one(planted: str) -> None:
    text = '{"a":1,"emailAddress":"owner@example.test","type":"x"}'
    out, _ = Redactor([], ids=[planted.encode(), *IDS]).redact_text(text)
    for piece in ("owner", "wner@", "@example", "example.test", ".test"):
        assert piece not in out, out


def test_a_token_glued_to_an_email_is_redacted_whole() -> None:
    for token in ("sk-ant-oat01-" + "A" * 22, "xai-" + "B" * 22):
        out, _ = Redactor([], ids=IDS).redact_text(f"x {token}{FAKE_EMAIL} y")
        assert out == "x [REDACTED:pattern] y"
    # A known token that is also pattern-shaped runs into the email's letters: one span.
    out, _ = Redactor([FAKE_OAUTH.encode()], ids=IDS).redact_text(f"{FAKE_OAUTH}{FAKE_EMAIL}")
    assert out == "[REDACTED:secret]"
    opaque = "Zq9.opaque.credential.0001"  # no pattern: the two spans only touch
    out, _ = Redactor([opaque.encode()], ids=IDS).redact_text(f"{opaque}{FAKE_EMAIL}")
    assert out == "[REDACTED:secret][REDACTED:account_id]", "adjacent spans stay apart"


@pytest.mark.parametrize("value", ["a@b.c", "ab@c.de", "x@yz.io"])
def test_short_emails_are_below_the_floor(value: str) -> None:
    blob = json.dumps({"email": value, "user": {"emailAddress": value}}).encode()
    assert redact.account_ids(blob, credential=True) == []
    assert redact.account_ids(f"{value}\n".encode(), credential=True) == []


def test_emails_keep_their_case_and_dedup_ignoring_it(tmp_path: Path) -> None:
    blob = json.dumps({"oauthAccount": {"emailAddress": "Owner@Example.test"}}).encode()
    session = tmp_path / "account.json"
    session.write_text(json.dumps({"user": {"email": FAKE_EMAIL.upper()}}))
    harvest = redact.harvest_account_ids([blob], [session])
    assert harvest.ids == [b"Owner@Example.test"], "one identifier, first spelling kept"
    redactor = Redactor([], ids=harvest.ids)
    for form in ("Owner@Example.test", FAKE_EMAIL, base64.b64encode(b"Owner@Example.test").decode(),
                 base64.b64encode(FAKE_EMAIL.encode()).decode()):  # fmt: skip
        assert redactor.redact_text(f"x {form} y") == ("x [REDACTED:account_id] y", 1), form


def test_a_uuid_is_matched_without_its_dashes() -> None:
    redactor = Redactor([], ids=[FAKE_ACCOUNT_UUID.encode()])
    bare = FAKE_ACCOUNT_UUID.replace("-", "")
    for form in (bare, bare.upper(), base64.b64encode(bare.encode()).decode()):
        assert redactor.redact_text(f"id={form};") == ("id=[REDACTED:account_id];", 1), form


@pytest.mark.parametrize(
    "value",
    ["REDACTED:account_id", "redacted:pattern]", "[REDACTED:secret", ']","n":12345',
     "user_[12345678]", "ACCOUNT_ID]-1xyz"],
)  # fmt: skip
def test_values_that_could_form_a_placeholder_are_rejected(tmp_path: Path, value: str) -> None:
    session = tmp_path / "account.json"
    session.write_text(json.dumps({"accountId": value, "user_id": "user_9KdQ2xw"}))
    harvest = redact.harvest_account_ids([fake_account_blob()], [session])
    assert value.encode() not in harvest.ids and b"user_9KdQ2xw" in harvest.ids
    assert harvest.rejected == 1 and harvest.capped is None


def test_agent_writable_sources_give_at_most_8_identifiers(tmp_path: Path) -> None:
    many = json.dumps({"members": [{"user_id": f"user_{i:08d}"} for i in range(20)]}).encode()
    # The injected credentials are not agent-writable: outside the 8, within the 32.
    assert redact.harvest_account_ids([many], []).capped is None
    session = tmp_path / "account.json"
    eight = json.dumps({"members": [{"user_id": f"user_{i:08d}x"} for i in range(8)]})
    session.write_text(eight)
    harvest = redact.harvest_account_ids([many], [session])
    assert harvest.capped is None and len(harvest.ids) == 28
    nine = json.dumps({"members": [{"user_id": f"user_{i:08d}x"} for i in range(9)]})
    session.write_text(nine)
    capped = "more than 8 account identifiers in agent-writable files"
    assert redact.harvest_account_ids([many], [session]).capped == capped
    read_back = nine.encode()  # the credential file read back after the run
    assert redact.harvest_account_ids([many], [], read_back=[read_back]).capped == capped
    # Values the injected credentials already hold are not counted again.
    assert redact.harvest_account_ids([many], [], read_back=[many]).capped is None


def test_redaction_stops_past_its_deadline(tmp_path: Path) -> None:
    (tmp_path / "a.log").write_text(f"{FAKE_EMAIL}\n")
    past = time.monotonic() - 1
    with pytest.raises(redact.RedactionBudgetError):
        Redactor([], ids=IDS, deadline=past).redact_tree(tmp_path)
    with pytest.raises(redact.RedactionBudgetError):
        scan_tree(tmp_path, [], ids=IDS, deadline=past)
    with pytest.raises(redact.RedactionBudgetError):
        redact.scrub_tree(tmp_path, [], ids=IDS, deadline=past)
    assert (tmp_path / "a.log").read_text() == f"{FAKE_EMAIL}\n", "nothing half-done"


def test_gitleaks_gets_only_the_remaining_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "gitleaks").write_text("#!/bin/sh\nsleep 30\n")
    (fake / "gitleaks").chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake}{os.pathsep}{os.environ['PATH']}")
    (tmp_path / "tree").mkdir()
    (tmp_path / "tree" / "a.log").write_text("x\n")
    started = time.monotonic()
    with pytest.raises(redact.RedactionBudgetError):
        redact._gitleaks_hits(tmp_path / "tree", Redactor([], deadline=started + 0.5))
    assert time.monotonic() - started < 3, "stopped at the deadline, not waited for"


def test_names_too_long_once_redacted_fall_back_to_the_bare_placeholder(tmp_path: Path) -> None:
    long_name = FAKE_EMAIL * 14  # 252 bytes; 294 once each copy is replaced
    (tmp_path / long_name).write_text("a\n")
    (tmp_path / f"x{FAKE_EMAIL.upper() * 13}y").write_text("b\n")  # 275 once replaced
    (tmp_path / "link").symlink_to(FAKE_EMAIL * 50)  # 900 bytes; 1050 once replaced
    shortened = redact.redact_id_names(tmp_path, IDS)
    names = sorted(p.name for p in tmp_path.iterdir())
    assert names == ["[REDACTED:account_id]", "[REDACTED:account_id]-1", "link"]
    import os

    assert os.readlink(tmp_path / "link") == "[REDACTED:account_id]"
    assert shortened == 3
