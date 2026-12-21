import base64
import json
import tomllib
import urllib.parse
from pathlib import Path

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
