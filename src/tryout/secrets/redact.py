"""Redact secrets from artifacts, then scan them before they leave staging.

A secret is matched as its literal and as its base64, base64url, URL-encoded and
JSON-escaped forms, including base64 runs of the secret inside a longer base64 blob.
Token patterns are redacted even when no secret is known, and account, organisation,
user and email fields in JSON are replaced with ``[REDACTED:id]``.
"""

from __future__ import annotations

import base64
import codecs
import hashlib
import importlib.resources
import json
import os
import re
import secrets as secrets_module
import shutil
import subprocess
import tempfile
import urllib.parse
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

SECRET = "[REDACTED:secret]"  # noqa: S105 (a placeholder, not a password)
PATTERN = "[REDACTED:pattern]"
ID = "[REDACTED:id]"
RESIDUE = "[REDACTED:residue]"
# Known secret forms (the injected credentials, their encodings and prefixes). These always
# void a run, and one that survives redaction deletes the run's output.
KNOWN_KINDS = frozenset({"secret", "name:secret", "link:secret"})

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

_ID_KEY = r"(?i:(?:account|org|organization|user)[_-]?(?:id|uuid)|email(?:[_-]?address)?)"
_ID_ESCAPED = re.compile(r'(\\"' + _ID_KEY + r'\\"\s*:\s*)(?:\\"(?:(?!\\").)*\\"|-?\d+(?:\.\d+)?)')
_ID_PLAIN = re.compile(r'("' + _ID_KEY + r'"\s*:\s*)(?:"(?:[^"\\]|\\.)*"|-?\d+(?:\.\d+)?)')

_GITLEAKS_TIMEOUT_S = 600
_MIN_LEAF = 16
_MIN_CORE = 16
_ENC = "utf-8"
_ERRORS = "surrogateescape"


# Fields of each CLI's credential file that hold secrets. Everything else (scopes, tiers,
# expiry, token types) is public and must not be redacted or void a run.
SECRET_FIELDS: dict[str, frozenset[str]] = {
    "claude_code": frozenset({"accessToken", "refreshToken", "access_token", "refresh_token"}),
    "grok": frozenset(
        {"access_token", "refresh_token", "id_token", "session_token", "api_key", "apiKey"}
    ),
    "opencode": frozenset({"access", "refresh", "key", "token"}),
}
_ALL_SECRET_FIELDS = frozenset().union(*SECRET_FIELDS.values())
# Fail-safe for fields not listed yet: names ending like these (lower-cased, "-" read as "_")
# are treated as secrets too.
_SECRET_SUFFIXES = (
    "token",
    "secret",
    "password",
    "apikey",
    "api_key",
    "privatekey",
    "private_key",
    "secretkey",
    "secret_key",
    "sessionkey",
    "session_key",
    "accesskey",
    "access_key",
    "credential",
    "credentials",
    "cookie",
    "jwt",
)
_MIN_FIELD = 8


def _is_secret_field(key: str, fields: frozenset[str]) -> bool:
    return key in fields or key.lower().replace("-", "_").endswith(_SECRET_SUFFIXES)


def secret_values(blob: bytes, cli: str | None = None) -> list[bytes]:
    """The blob itself, plus its secret fields if it is a JSON credential file (the fields
    listed for ``cli`` in ``SECRET_FIELDS``, all lists when ``cli`` is None, and any field
    whose name ends like a secret), or its whitespace tokens of 16+ characters otherwise."""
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
    fields = SECRET_FIELDS.get(cli, _ALL_SECRET_FIELDS) if cli else _ALL_SECRET_FIELDS
    for leaf in _secret_leaves(parsed, fields, inside=False):
        if len(leaf) >= _MIN_FIELD:
            add(leaf.encode(_ENC))
    return values


def _secret_leaves(node: Any, fields: frozenset[str], *, inside: bool) -> Iterator[str]:
    if isinstance(node, str):
        if inside:
            yield node
    elif isinstance(node, dict):
        for key, value in node.items():
            yield from _secret_leaves(value, fields, inside=inside or _is_secret_field(key, fields))
    elif isinstance(node, list):
        for value in node:
            yield from _secret_leaves(value, fields, inside=inside)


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


_SEP = r"\s{0,4}"  # a tolerated gap between characters: line wraps, CRLF, indentation
_TOLERANT_MAX = 1024  # longer forms (whole credential files) are matched exactly
_PREFIX = 24  # a truncated token still leaks: match the first 24 characters of a leaf value
_STREAM_CHUNK = 4 << 20
_HOLD_SLACK = 4096  # extra look-ahead kept unemitted while streaming, for token patterns
_CUT_SLACK = 16  # keep a lookbehind (``Bearer``) on the same side of a cut as its match
_WS = re.compile(r"\s+")


def _leaf_like(text: str) -> bool:
    return not _WS.search(text) and not text.startswith(("{", "["))


def _forms(secret: bytes) -> tuple[set[str], set[str], set[str]]:
    """(exact forms, gap-tolerant forms, prefix forms) of one secret."""
    text = secret.decode(_ENC, _ERRORS)
    forms = {text}
    forms |= _base64_forms(secret)
    forms.add(urllib.parse.quote(secret, safe=""))
    forms.add(urllib.parse.quote_plus(secret, safe=""))
    forms.add(json.dumps(text)[1:-1])
    forms.add(json.dumps(text, ensure_ascii=False)[1:-1])
    forms |= {secret.hex(), secret.hex().upper()}
    prefixes = {text[:_PREFIX]} if _leaf_like(text) and len(text) > _PREFIX else set()
    forms = {form for form in forms if form}
    tolerant = {f for f in forms if len(f) <= _TOLERANT_MAX and not _WS.search(f)}
    return forms - tolerant, tolerant, prefixes - forms


def _alternation(exact: set[str], tolerant: set[str]) -> re.Pattern[str] | None:
    pieces = [(f, re.escape(f)) for f in exact]
    pieces += [(f, _SEP.join(map(re.escape, f))) for f in tolerant]
    # Longest first, so a full encoding wins over its own core at the same position.
    pieces.sort(key=lambda piece: (-len(piece[0]), piece[0]))
    return re.compile("|".join(rx for _, rx in pieces)) if pieces else None


class Redactor:
    """Replaces every known secret form, token patterns and account IDs.

    Redaction and scanning share one matcher. Files are processed in bounded segments,
    cut only where no match crosses, so a stream is never read whole.

    ``patterns=False`` handles the known secret forms only (no token patterns, no IDs);
    ``literal=True`` takes each value as one exact string, with no encodings, gaps or prefix.
    """

    def __init__(
        self,
        secrets: list[bytes],
        *,
        patterns: bool = True,
        placeholder: str = SECRET,
        literal: bool = False,
    ) -> None:
        exact: set[str] = set()
        tolerant: set[str] = set()
        prefixes: set[str] = set()
        for secret in secrets:
            if not secret:
                continue
            if literal:
                exact.add(secret.decode(_ENC, _ERRORS))
                continue
            more_exact, more_tolerant, more_prefixes = _forms(secret)
            exact |= more_exact
            tolerant |= more_tolerant
            prefixes |= more_prefixes
        exact -= tolerant
        prefixes -= exact | tolerant
        self._patterns = patterns
        self._placeholder = placeholder
        # Whole forms first, then token patterns, then prefixes: a truncated token that still
        # matches a pattern is replaced whole, never cut after its first 24 characters.
        self._full = _alternation(exact, tolerant)
        self._prefix = _alternation(set(), prefixes)
        self._secrets = _alternation(exact, tolerant | prefixes)
        self._exact = sorted(exact, key=len)
        self._needles = sorted(tolerant | prefixes, key=len)
        longest = max([5 * len(f) for f in tolerant | prefixes] + [len(f) for f in exact] + [0])
        self.hold = longest + _HOLD_SLACK

    def _may_hold_secret(self, text: str) -> bool:
        """A cheap superset test before the gap-tolerant alternation runs."""
        if self._secrets is None:
            return False
        if any(form in text for form in self._exact):
            return True
        squeezed = _WS.sub("", text)
        return any(form in squeezed for form in self._needles)

    def redact_text(self, s: str) -> tuple[str, int]:
        total = 0
        held = self._secrets is not None and self._may_hold_secret(s)
        if held and self._full is not None:
            s, n = self._full.subn(self._placeholder, s)
            total += n
        if self._patterns:
            for name, pattern in _PATTERNS.items():
                replacement = r"\1" + PATTERN if name == "bearer" else PATTERN
                s, n = pattern.subn(replacement, s)
                total += n
        if held and self._prefix is not None:
            s, n = self._prefix.subn(self._placeholder, s)
            total += n
        if self._patterns:
            s, n = _ID_ESCAPED.subn(lambda m: m.group(1) + '\\"' + ID + '\\"', s)
            total += n
            s, n = _ID_PLAIN.subn(lambda m: m.group(1) + '"' + ID + '"', s)
            total += n
        return s, total

    def matches(self, text: str) -> Iterator[tuple[str, int, str]]:
        """(kind, offset, matched text) of every secret form and token pattern in ``text``.
        Callers keep only a hash of the matched text (see ``Finding.fingerprint``)."""
        if self._secrets is not None and self._may_hold_secret(text):
            for m in self._secrets.finditer(text):
                yield "secret", m.start(), m.group(0)
        if self._patterns:
            for name, pattern in _PATTERNS.items():
                for m in pattern.finditer(text):
                    yield f"pattern:{name}", m.start(), m.group(0).strip()

    def find_secret(self, text: str) -> bool:
        return any(kind == "secret" for kind, _, _ in self.matches(text))

    def _regexes(self) -> list[re.Pattern[str]]:
        found = [*_PATTERNS.values(), _ID_ESCAPED, _ID_PLAIN] if self._patterns else []
        return [self._secrets, *found] if self._secrets is not None else found

    def _safe_cut(self, text: str, cut: int) -> int:
        """Move ``cut`` left until no match (or its lookbehind) crosses it."""
        floor = max(0, cut - self.hold)
        for _ in range(64):
            starts = [
                m.start() - _CUT_SLACK
                for rx in self._regexes()
                for m in rx.finditer(text, floor)
                if m.start() - _CUT_SLACK < cut < m.end()
            ]
            if not starts:
                return cut
            moved = max(min(starts), floor)
            if moved <= floor:
                return cut  # a single match longer than the window: emit as is
            cut = moved
        return cut

    def segments(self, source: BinaryIO) -> Iterator[str]:
        """Decode ``source`` in bounded reads and yield pieces no match crosses."""
        decoder = codecs.getincrementaldecoder(_ENC)(errors=_ERRORS)
        buf = ""
        while True:
            data = source.read(_STREAM_CHUNK)
            buf += decoder.decode(data, final=not data)
            if not data:
                if buf:
                    yield buf
                return
            if len(buf) > 2 * self.hold:
                cut = self._safe_cut(buf, len(buf) - self.hold)
                yield buf[:cut]
                buf = buf[cut:]

    def redact_file(self, path: Path) -> int:
        """Redact ``path`` in place, streaming; rewritten only if something was replaced."""
        total = 0
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".redact-", suffix=".part")
        tmp = Path(tmp_name)
        try:
            with open(path, "rb") as source, os.fdopen(fd, "wb") as out:
                for segment in self.segments(source):
                    redacted, count = self.redact_text(segment)
                    total += count
                    out.write(redacted.encode(_ENC, _ERRORS))
            if total:
                shutil.copymode(path, tmp)
                os.replace(tmp, path)
            else:
                tmp.unlink()
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        return total

    def redact_tree(self, root: Path, skip: frozenset[Path] = frozenset()) -> int:
        return sum(self.redact_file(path) for path in _files(root) if path not in skip)


def _files(root: Path) -> Iterator[Path]:
    for folder, dirs, names in os.walk(root, followlinks=False):
        dirs.sort()
        for name in sorted(names):
            path = Path(folder) / name
            if path.is_file() and not path.is_symlink():
                yield path


@dataclass(frozen=True, order=True)
class Finding:
    """Where a secret was found. Never carries the value: ``path`` is redacted and
    ``fingerprint`` is the SHA-256 of the matched text (empty for known secret forms), so
    two findings can be compared by value without keeping it."""

    path: str
    line: int
    kind: str
    fingerprint: str = ""


def gitleaks_config() -> Path:
    packaged = importlib.resources.files("tryout.secrets") / "gitleaks.toml"
    if packaged.is_file():
        return Path(str(packaged))
    return Path(__file__).resolve().parents[3] / ".gitleaks.toml"


@dataclass(frozen=True)
class _Hit:
    """A finding plus what is needed to redact it in place: the real relative path and the
    matched text (then gitleaks' whole match). In memory only, never logged or raised."""

    finding: Finding
    rel: str = field(repr=False)
    values: tuple[str, ...] = field(repr=False)
    lines: tuple[int, int] = (0, 0)


def scan_tree(root: Path, secrets: list[bytes]) -> list[Finding]:
    """Secret forms and token patterns in file contents (streamed), names and link targets,
    merged with ``gitleaks dir``. Fails closed without gitleaks. Every reported path is
    redacted, so a finding never carries the value. Duplicates are kept (one finding per
    match), so findings compare as a multiset."""
    return sorted(hit.finding for hit in _scan_hits(root, Redactor(secrets)))


def _scan_hits(root: Path, redactor: Redactor) -> list[_Hit]:
    hits: list[_Hit] = []
    for path in _files(root):
        rel = path.relative_to(root).as_posix()
        line = 1
        with open(path, "rb") as source:
            for segment in redactor.segments(source):
                for kind, offset, text in redactor.matches(segment):
                    number = line + segment.count("\n", 0, offset)
                    finding = _finding(redactor, rel, number, kind, text)
                    hits.append(_Hit(finding, rel, (text,), (number, number)))
                line += segment.count("\n")
    hits += _name_hits(root, redactor)
    hits += _gitleaks_hits(root, redactor)
    return hits


def _fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode(_ENC, _ERRORS)).hexdigest()


def _finding(redactor: Redactor, rel: str, line: int, kind: str, matched: str = "") -> Finding:
    """A finding with a redacted path. Known secret forms always void, so they carry no
    fingerprint; pattern hits carry the hash of the matched text."""
    fingerprint = "" if kind in KNOWN_KINDS or not matched else _fingerprint(matched)
    return Finding(redactor.redact_text(rel)[0], line, kind, fingerprint)


def _name_hits(root: Path, redactor: Redactor) -> Iterator[_Hit]:
    """Secrets in file or folder names and in symlink targets."""
    for folder, dirs, names in os.walk(root, followlinks=False):
        dirs.sort()
        for name in sorted([*dirs, *names]):
            path = Path(folder) / name
            rel = path.relative_to(root).as_posix()
            for kind, _, text in redactor.matches(name):
                yield _Hit(_finding(redactor, rel, 0, f"name:{kind}", text), rel, (text,))
            if path.is_symlink():
                for kind, _, text in redactor.matches(os.readlink(path)):
                    yield _Hit(_finding(redactor, rel, 0, f"link:{kind}", text), rel, (text,))


def _gitleaks(root: Path, redactor: Redactor) -> list[Finding]:
    return [hit.finding for hit in _gitleaks_hits(root, redactor)]


def _gitleaks_hits(root: Path, redactor: Redactor) -> list[_Hit]:
    binary = shutil.which("gitleaks")
    if binary is None:
        raise RuntimeError("gitleaks is not installed; refusing to report a clean scan")
    # Suppressions never apply to our scans: ``gitleaks:allow`` comments are ignored, no
    # ``.gitleaksignore`` is read from the working directory (-i points at an empty folder),
    # and one at the scanned root (which gitleaks always reads, following a symlink) is moved
    # aside meanwhile, whatever it is unless a real directory.
    ignore_file = root / ".gitleaksignore"
    hidden = root / f".gitleaksignore.tryout-hidden-{os.getpid()}-{secrets_module.token_hex(4)}"
    moved = os.path.lexists(ignore_file) and not (
        ignore_file.is_dir() and not ignore_file.is_symlink()
    )
    # The JSON report goes to stdout, unredacted, so each finding's secret can be hashed (and
    # redacted in place by ``scrub_tree``) in memory; it is never written to disk or logged.
    with tempfile.TemporaryDirectory() as tmp:
        empty = Path(tmp) / "no-ignore-file"
        empty.mkdir()
        if moved:
            os.rename(ignore_file, hidden)
        try:
            result = subprocess.run(
                [
                    binary,
                    "dir",
                    str(root),
                    "--no-banner",
                    "--ignore-gitleaks-allow",
                    "--gitleaks-ignore-path",
                    str(empty),
                    "-c",
                    str(gitleaks_config()),
                    "--report-format",
                    "json",
                    "--report-path",
                    "-",
                    "--exit-code",
                    "0",
                ],
                capture_output=True,
                timeout=_GITLEAKS_TIMEOUT_S,
            )
        finally:
            if moved:
                os.rename(hidden, ignore_file)
    if result.returncode != 0:
        raise RuntimeError(f"gitleaks failed with exit code {result.returncode}")
    try:
        entries = json.loads(result.stdout or b"[]")
    except ValueError:
        raise RuntimeError("gitleaks wrote an unreadable report") from None
    del result
    found: list[_Hit] = []
    resolved = root.resolve()
    for entry in entries:
        file = Path(entry["File"])
        if file.name == hidden.name:
            file = file.with_name(ignore_file.name)
        if file.is_absolute():
            file = file.resolve().relative_to(resolved)
        elif file.parts[: len(root.parts)] == root.parts:
            file = Path(*file.parts[len(root.parts) :])
        secret = str(entry.get("Secret") or "")
        match = str(entry.get("Match") or "")
        start = int(entry["StartLine"])
        end = max(start, int(entry.get("EndLine") or start))
        finding = Finding(
            redactor.redact_text(file.as_posix())[0],
            start,
            f"gitleaks:{entry['RuleID']}",
            _fingerprint(secret or match),
        )
        values = tuple(v for v in (secret, match) if v)
        found.append(_Hit(finding, file.as_posix(), values, (start, end)))
    del entries
    return found


_SCRUB_ROUNDS = 4  # matched values, gitleaks' whole match, reported lines, a stub file
_STUB = f"{RESIDUE} withheld: this file held token-shaped text that could not be located\n"


def scrub_tree(
    root: Path, secrets: list[bytes], *, exempt: frozenset[str] = frozenset()
) -> tuple[list[Finding], list[Finding]]:
    """Redact in place what a scan still finds under ``root`` after ``Redactor.redact_tree``:
    gitleaks hits and token patterns in names and link targets. Returns (found, left): what
    the first scan found, and what is left at the end (redacted paths only, never values).

    Known secret forms are not touched: if one is found, ``left`` lists them at once and
    nothing is changed (the caller deletes the output). Otherwise each round redacts, then
    scans again: (1) the matched values, as exact strings, in every file and name; (2)
    gitleaks' whole match; (3) the reported lines; (4) the reported file is replaced by a stub.
    Files in ``exempt`` (paths relative to ``root``) are neither changed nor reported for
    non-known hits.
    """
    redactor = Redactor(secrets)
    skip = frozenset(root / rel for rel in exempt)
    values: set[str] = set()
    found: list[Finding] = []
    for round_ in range(_SCRUB_ROUNDS + 1):
        hits = [
            h
            for h in _scan_hits(root, redactor)
            if h.finding.kind in KNOWN_KINDS or h.rel not in exempt
        ]
        if round_ == 0:
            found = sorted(h.finding for h in hits)
        known = sorted(h.finding for h in hits if h.finding.kind in KNOWN_KINDS)
        if known:
            return found, known
        if not hits or round_ == _SCRUB_ROUNDS:
            return found, sorted(h.finding for h in hits)
        if round_ <= 1:
            values |= {h.values[min(round_, len(h.values) - 1)] for h in hits if h.values}
        residue = Redactor(
            [v.encode(_ENC, _ERRORS) for v in values], patterns=False, placeholder=RESIDUE,
            literal=True,
        )  # fmt: skip
        residue.redact_tree(root, skip)
        contents = sorted({(h.rel, h.lines) for h in hits if h.lines[0] > 0})
        if round_ == 2:
            for rel, (start, end) in contents:
                _redact_lines(root / rel, start, end)
        if round_ == 3:
            for rel in sorted({rel for rel, _ in contents}):
                _stub(root / rel)
        _redact_names(root, [redactor, residue], exempt, drop=round_ == 3)
    return found, []  # not reached: the last round returns


def _redact_lines(path: Path, start: int, end: int) -> None:
    if not path.is_file() or path.is_symlink():
        return
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".redact-", suffix=".part")
    tmp = Path(tmp_name)
    try:
        with open(path, "rb") as source, os.fdopen(fd, "wb") as out:
            for number, line in enumerate(source, 1):
                if start <= number <= end:
                    out.write(RESIDUE.encode() + (b"\n" if line.endswith(b"\n") else b""))
                else:
                    out.write(line)
        shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _stub(path: Path) -> None:
    if os.path.lexists(path):
        path.unlink()
        path.write_text(_STUB, encoding=_ENC)


def _redact_names(
    root: Path, redactors: list[Redactor], exempt: frozenset[str], *, drop: bool
) -> None:
    """Rename entries whose names match, and re-point links whose targets match (deepest
    first, so a folder is renamed after its contents). With ``drop``, such links are removed
    and such names replaced whole."""

    def clean(text: str) -> str:
        for redactor in redactors:
            text = redactor.redact_text(text)[0]
        return text

    for folder, dirs, names in os.walk(root, topdown=False, followlinks=False):
        for name in sorted([*dirs, *names]):
            path = Path(folder) / name
            if path.relative_to(root).as_posix() in exempt:
                continue
            if path.is_symlink():
                target = os.readlink(path)
                if clean(target) != target:
                    path.unlink()
                    if not drop:
                        path.symlink_to(clean(target))
            new = clean(name)
            if new != name and os.path.lexists(path):
                if drop:
                    new = RESIDUE
                dest = Path(folder) / new
                n = 0
                while os.path.lexists(dest):
                    n += 1
                    dest = Path(folder) / f"{new}-{n}"
                os.rename(path, dest)
