"""Redact secrets from artifacts, then scan them before they leave staging.

A secret is matched as its literal and as its base64, base64url, URL-encoded and
JSON-escaped forms, including base64 runs of the secret inside a longer base64 blob.
Token patterns are redacted even when no secret is known, and account, organisation,
user and email fields in JSON are replaced with ``[REDACTED:id]``.
"""

from __future__ import annotations

import base64
import importlib.resources
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.parse
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tryout.store import write_bytes_atomic

SECRET = "[REDACTED:secret]"  # noqa: S105 (a placeholder, not a password)
PATTERN = "[REDACTED:pattern]"
ID = "[REDACTED:id]"

# The custom rules of .gitleaks.toml (a unit test keeps the two in step).
GITLEAKS_CUSTOM_RULES: dict[str, str] = {
    "anthropic-oauth": r"sk-ant-oat01-[A-Za-z0-9_-]{20,}",
    "anthropic-api": r"sk-ant-api03-[A-Za-z0-9_-]{20,}",
    "xai-key": r"xai-[A-Za-z0-9]{20,}",
}
_PATTERNS: dict[str, re.Pattern[str]] = {
    **{name: re.compile(rx) for name, rx in GITLEAKS_CUSTOM_RULES.items()},
    "bearer": re.compile(r"(?<=Bearer)(\s+)[A-Za-z0-9._~+/=-]{20,}"),
    "jwt": re.compile(r"eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{10,}"),
}

_ID_KEY = r"(?i:(?:account|org|organization|user)[_-]?(?:id|uuid)|email(?:_address)?)"
_ID_ESCAPED = re.compile(r'(\\"' + _ID_KEY + r'\\"\s*:\s*)(?:\\"(?:(?!\\").)*\\"|-?\d+(?:\.\d+)?)')
_ID_PLAIN = re.compile(r'("' + _ID_KEY + r'"\s*:\s*)(?:"(?:[^"\\]|\\.)*"|-?\d+(?:\.\d+)?)')

_GITLEAKS_TIMEOUT_S = 600
_MIN_LEAF = 16
_MIN_CORE = 16
_ENC = "utf-8"
_ERRORS = "surrogateescape"


def secret_values(blob: bytes) -> list[bytes]:
    """The blob itself, plus its JSON string leaves (or whitespace tokens) of 16+ characters."""
    values: list[bytes] = []

    def add(value: bytes) -> None:
        if value and value not in values:
            values.append(value)

    add(blob)
    add(blob.strip())
    try:
        parsed: Any = json.loads(blob)
    except (ValueError, UnicodeDecodeError):
        for token in blob.split():
            if len(token) >= _MIN_LEAF:
                add(token)
        return values
    for leaf in _string_leaves(parsed):
        if len(leaf) >= _MIN_LEAF:
            add(leaf.encode(_ENC))
    return values


def _string_leaves(node: Any) -> Iterator[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            yield from _string_leaves(value)
    elif isinstance(node, list):
        for value in node:
            yield from _string_leaves(value)


def _base64_forms(raw: bytes) -> set[str]:
    forms: set[str] = set()
    for encode in (base64.b64encode, base64.urlsafe_b64encode):
        full = encode(raw).decode("ascii")
        forms.update({full, full.rstrip("=")})
        # The secret inside a longer blob, at each of the three byte alignments:
        # keep only the 4-character groups made entirely of the secret's bytes.
        for shift in range(3):
            encoded = encode(b"\0" * shift + raw).decode("ascii")
            first = 1 if shift else 0
            last = (shift + len(raw)) // 3
            core = encoded[first * 4 : last * 4]
            if len(core) >= _MIN_CORE:
                forms.add(core)
    return forms


def _forms(secret: bytes) -> set[str]:
    text = secret.decode(_ENC, _ERRORS)
    forms = {text}
    forms |= _base64_forms(secret)
    forms.add(urllib.parse.quote(secret, safe=""))
    forms.add(urllib.parse.quote_plus(secret, safe=""))
    forms.add(json.dumps(text)[1:-1])
    forms.add(json.dumps(text, ensure_ascii=False)[1:-1])
    return {form for form in forms if form}


class Redactor:
    def __init__(self, secrets: list[bytes]) -> None:
        forms: set[str] = set()
        for secret in secrets:
            if secret:
                forms |= _forms(secret)
        # Longest first, so a full encoding wins over its own core at the same position.
        ordered = sorted(forms, key=lambda form: (-len(form), form))
        self._secrets = re.compile("|".join(map(re.escape, ordered))) if ordered else None

    def redact_text(self, s: str) -> tuple[str, int]:
        total = 0
        if self._secrets is not None:
            s, n = self._secrets.subn(SECRET, s)
            total += n
        for name, pattern in _PATTERNS.items():
            replacement = r"\1" + PATTERN if name == "bearer" else PATTERN
            s, n = pattern.subn(replacement, s)
            total += n
        s, n = _ID_ESCAPED.subn(lambda m: m.group(1) + '\\"' + ID + '\\"', s)
        total += n
        s, n = _ID_PLAIN.subn(lambda m: m.group(1) + '"' + ID + '"', s)
        total += n
        return s, total

    def redact_file(self, path: Path) -> int:
        text = path.read_bytes().decode(_ENC, _ERRORS)
        redacted, count = self.redact_text(text)
        if count:
            write_bytes_atomic(path, redacted.encode(_ENC, _ERRORS))
        return count

    def redact_tree(self, root: Path) -> int:
        return sum(self.redact_file(path) for path in _files(root))

    def find_secret(self, line: str) -> bool:
        return self._secrets is not None and self._secrets.search(line) is not None


def _files(root: Path) -> Iterator[Path]:
    for folder, dirs, names in os.walk(root, followlinks=False):
        dirs.sort()
        for name in sorted(names):
            path = Path(folder) / name
            if path.is_file() and not path.is_symlink():
                yield path


@dataclass(frozen=True, order=True)
class Finding:
    """Where a secret was found. Never carries the value."""

    path: str
    line: int
    kind: str


def gitleaks_config() -> Path:
    packaged = importlib.resources.files("tryout.secrets") / "gitleaks.toml"
    if packaged.is_file():
        return Path(str(packaged))
    return Path(__file__).resolve().parents[3] / ".gitleaks.toml"


def scan_tree(root: Path, secrets: list[bytes]) -> list[Finding]:
    """Literal and pattern hits, merged with ``gitleaks dir``. Fails closed without gitleaks."""
    redactor = Redactor(secrets)
    findings: set[Finding] = set()
    for path in _files(root):
        rel = path.relative_to(root).as_posix()
        text = path.read_bytes().decode(_ENC, _ERRORS)
        for number, line in enumerate(text.splitlines(), start=1):
            if redactor.find_secret(line):
                findings.add(Finding(rel, number, "secret"))
            for name, pattern in _PATTERNS.items():
                if pattern.search(line):
                    findings.add(Finding(rel, number, f"pattern:{name}"))
    findings.update(_name_findings(root, redactor))
    findings.update(_gitleaks(root))
    return sorted(findings)


def _name_findings(root: Path, redactor: Redactor) -> Iterator[Finding]:
    """Secrets in file or folder names and in symlink targets. The reported path is
    itself redacted, so a finding never carries the value."""

    def hits(text: str) -> list[str]:
        kinds = ["secret"] if redactor.find_secret(text) else []
        return kinds + [f"pattern:{n}" for n, p in _PATTERNS.items() if p.search(text)]

    for folder, dirs, names in os.walk(root, followlinks=False):
        dirs.sort()
        for name in sorted([*dirs, *names]):
            path = Path(folder) / name
            rel = path.relative_to(root).as_posix()
            shown = redactor.redact_text(rel)[0]
            for kind in hits(name):
                yield Finding(shown, 0, f"name:{kind}")
            if path.is_symlink():
                for kind in hits(os.readlink(path)):
                    yield Finding(shown, 0, f"link:{kind}")


def _gitleaks(root: Path) -> list[Finding]:
    binary = shutil.which("gitleaks")
    if binary is None:
        raise RuntimeError("gitleaks is not installed; refusing to report a clean scan")
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "report.json"
        result = subprocess.run(
            [
                binary,
                "dir",
                str(root),
                "--no-banner",
                "--redact",
                "-c",
                str(gitleaks_config()),
                "--report-format",
                "json",
                "--report-path",
                str(report),
                "--exit-code",
                "0",
            ],
            capture_output=True,
            timeout=_GITLEAKS_TIMEOUT_S,
        )
        if result.returncode != 0 or not report.is_file():
            raise RuntimeError(f"gitleaks failed with exit code {result.returncode}")
        entries = json.loads(report.read_text(encoding="utf-8") or "[]")
    found: list[Finding] = []
    resolved = root.resolve()
    for entry in entries:
        file = Path(entry["File"])
        if file.is_absolute():
            file = file.resolve().relative_to(resolved)
        elif file.parts[: len(root.parts)] == root.parts:
            file = Path(*file.parts[len(root.parts) :])
        found.append(
            Finding(file.as_posix(), int(entry["StartLine"]), f"gitleaks:{entry['RuleID']}")
        )
    return found
