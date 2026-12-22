"""Redact secrets from artifacts, then scan them before they leave staging.

A secret is matched as its literal and as its base64, base64url, URL-encoded and
JSON-escaped forms, including base64 runs of the secret inside a longer base64 blob.
Token patterns are redacted even when no secret is known, and account, organisation,
user and email fields in JSON are replaced with ``[REDACTED:id]``.

Account identifiers (the signed-in account's email, account and organisation UUIDs, user
ids) are matched by value, in any case and in every form a secret is: ``harvest_account_ids``
collects them, within fixed caps, from the credential files and the declared session files,
and they become ``[REDACTED:account_id]``. They are not credentials, so a diff compares them
with its base the way it compares token patterns.

Every regex here runs over agent-written text, so each is linear in it (no pattern can be
made to backtrack per start position), and redaction stops past a wall-clock deadline.

Values derived from files the agent can write (the credential file read back after the run,
the declared session files) are untrusted: allow-listed by field name, capped in number and
length, never parsed as whitespace tokens, and matched one value at a time with ``str.find``,
which is linear in the text whatever the value, never with a regex built from them.
"""

from __future__ import annotations

import base64
import binascii
import codecs
import hashlib
import importlib.resources
import json
import os
import re
import secrets as secrets_module
import shutil
import string
import subprocess
import tempfile
import time
import urllib.parse
from bisect import bisect_right
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

SECRET = "[REDACTED:secret]"  # noqa: S105 (a placeholder, not a password)
PATTERN = "[REDACTED:pattern]"
ID = "[REDACTED:id]"
RESIDUE = "[REDACTED:residue]"
ACCOUNT_ID = "[REDACTED:account_id]"
PLACEHOLDERS = (SECRET, PATTERN, ID, RESIDUE, ACCOUNT_ID)
# Known secret forms (the injected credentials, their encodings and prefixes). These always
# void a run, and one that survives redaction deletes the run's output.
KNOWN_KINDS = frozenset({"secret", "name:secret", "link:secret"})
# Account identifiers. A diff compares them with its base by value (one already there is not
# new); if one survives redaction in a kept file, the run keeps meta.json only.
ID_KINDS = frozenset({"account_id", "name:account_id", "link:account_id"})

# The custom rules of .gitleaks.toml (a unit test keeps the two in step).
GITLEAKS_CUSTOM_RULES: dict[str, str] = {
    "anthropic-oauth": r"sk-ant-oat01-[A-Za-z0-9_-]{20,}",
    "anthropic-api": r"sk-ant-api03-[A-Za-z0-9_-]{20,}",
    "xai-key": r"xai-[A-Za-z0-9]{20,}",
}
# Every pattern runs over agent-written text, so each must stay linear in it. The value a
# pattern redacts is its ``tok`` group when it has one (Bearer's whitespace is kept).
_PATTERNS: dict[str, re.Pattern[str]] = {
    **{name: re.compile(rx) for name, rx in GITLEAKS_CUSTOM_RULES.items()},
    "bearer": re.compile(r"(?<=Bearer)\s+(?P<tok>[A-Za-z0-9._~+/=-]{20,})"),
    # A match starts only where a [\w-] run starts; the atomic group finds the run's first
    # "eyJ" once and the possessive segments never give back, so a run of "eyJ" with no dots
    # is read once, not once per "eyJ". A JWT glued to a word is still matched from its "eyJ".
    "jwt": re.compile(
        r"(?<![\w-])(?>[\w-]*?(?=eyJ))(?P<tok>eyJ[\w-]{10,}+\.[\w-]{10,}+\.[\w-]{10,}+)"
    ),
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


# The credential file read back after the run is agent-writable: its secret values come only
# from the CLI's listed field names, at most 8 new ones of 16-512 bytes each.
MAX_READBACK_SECRETS = 8
MIN_READBACK_SECRET_BYTES = 16
MAX_READBACK_SECRET_BYTES = 512
# Values read back are matched as their own kind: one that survives redaction keeps meta.json
# only (it may be planted), while a surviving injected credential deletes the run.
READBACK_KINDS = frozenset({"readback_secret", "name:readback_secret", "link:readback_secret"})


@dataclass(frozen=True)
class ReadBack:
    """Secret values from a credential file read back after the run: the new ones (not already
    known), the cap the file went over, if any (a description, never a value: then only
    meta.json is kept), and how many values were ignored, by why (then the run is void)."""

    values: list[bytes]
    capped: str | None = None
    rejected: dict[str, int] = field(default_factory=dict)


def _unsafe_value(value: str) -> str | None:
    """Why an agent-writable value cannot be matched safely, or None: whitespace (its exact
    form could match a line redaction writes), or a piece of a placeholder (a bracket, part of
    one, or the word "redacted" in any case: it could match text redaction itself writes)."""
    if _WS.search(value):
        return "whitespace"
    if _placeholder_piece(value) or "redacted" in value.lower():
        return "placeholder"
    return None


def readback_secret_values(
    blob: bytes, fields: frozenset[str], known: Sequence[bytes] = ()
) -> ReadBack:
    """The secret values of a credential file read back after the run, which the agent can
    write: only string values of the listed ``fields`` (exact names, at any depth), never the
    whole file and never its whitespace tokens. Values already ``known`` (the injected
    credentials' values) are not new. A value under 16 bytes or one that cannot be matched
    safely (``_unsafe_value``) is ignored and counted; more than 8 new values, a value over
    512 bytes, or a file that is not JSON stops the read (``capped``)."""
    seen = {value for value in known if value}
    if not blob.strip() or blob in seen or blob.strip() in seen:
        return ReadBack([])
    try:
        doc: Any = json.loads(blob)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return ReadBack([], "the file is not a JSON credential file")
    values: list[bytes] = []
    rejected: Counter[str] = Counter()

    def take(leaf: str) -> str | None:
        raw = leaf.encode(_ENC, _ERRORS)
        if raw in seen:
            return None
        seen.add(raw)
        if len(raw) > MAX_READBACK_SECRET_BYTES:
            return f"a secret value over {MAX_READBACK_SECRET_BYTES} bytes"
        why = "length" if len(raw) < MIN_READBACK_SECRET_BYTES else _unsafe_value(leaf)
        if why is not None:
            rejected[why] += 1
            return None
        if len(values) >= MAX_READBACK_SECRETS:
            return f"more than {MAX_READBACK_SECRETS} new secret values"
        values.append(raw)
        return None

    stack: list[Any] = [doc]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            pairs: list[tuple[object, Any]] = list(node.items())
        elif isinstance(node, list):
            pairs = [(None, item) for item in node]
        else:
            continue
        children: list[Any] = []
        for key, value in pairs:
            if isinstance(key, str) and key in fields:
                for leaf in value if isinstance(value, list) else [value]:
                    if isinstance(leaf, str) and leaf and (cap := take(leaf)) is not None:
                        return ReadBack(values, cap, dict(rejected))
            if isinstance(value, (dict, list)):
                children.append(value)
        stack.extend(reversed(children))
    return ReadBack(values, None, dict(rejected))


# Field names (lower-cased, without "_", "-", "." or spaces; a plural "s" ignored) whose values
# are account identifiers: <prefix><suffix>, any name ending in email or emailaddress, and a
# bare id, uuid or guid under an account-like parent ("oauthAccount": {"uuid": ...}).
_ID_PREFIXES = (
    "account", "org", "organization", "organisation", "user", "team", "workspace", "tenant",
    "customer", "member", "owner", "profile", "subscriber", "billing",
)  # fmt: skip
_ID_SUFFIXES = ("id", "uuid", "guid")
_ID_PARENTS = _ID_PREFIXES[:-2]  # not "subscriber" or "billing": too generic for a bare id
_ID_FIELD = re.compile(
    rf"(?:{'|'.join(_ID_PREFIXES)})(?:{'|'.join(_ID_SUFFIXES)})|\w*email(?:address)?"
)
# Linear time (findall runs over agent-writable credential lines): a match starts only where a
# run of local-part characters starts, and every part is bounded by its RFC 5321 length.
_EMAIL = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63})+"
)
_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_JWT_SHAPE = re.compile(r"eyJ[\w-]{2,}\.[\w-]{2,}\.[\w-]*")
# A ``key = value`` or ``key: value`` line of a credential file that is not JSON.
_ID_LINE = re.compile(
    r"""^\s*["']?([A-Za-z][\w.-]*)["']?\s*[:=]\s*["']?([^"'\s,;]+)["']?\s*(?:,\s*)?$"""
)
# Shorter values (emails included: ``a@b.c`` would redact ``data@b.com``) match far too much.
MIN_ACCOUNT_ID_CHARS = 8

# The harvest reads files the agent could write, so it is bounded and fails closed: past any
# cap it stops, and the caller keeps meta.json only (``account_id_harvest_capped``).
MAX_ACCOUNT_IDS = 32
# Of those, values from agent-writable files (the declared session files and the credential
# read back after the run); a real account has 4-5. The injected credentials are not counted.
MAX_WRITABLE_ACCOUNT_IDS = 8
MAX_ACCOUNT_ID_BYTES = 320
ACCOUNT_ID_BUDGET = 8192  # bytes, all identifiers together
MAX_ACCOUNT_ID_FILE_BYTES = 16 << 20  # a declared session file larger than this is not read
ACCOUNT_ID_HARVEST_CAPPED = "account_id_harvest_capped"


class AccountIdCapError(ValueError):
    """An account identifier harvest went over a cap. The message names the cap, no value."""


def _placeholder_piece(value: str) -> bool:
    """Whether ``value`` could match text that redaction itself writes: a bracket (so a match
    could run into or out of a placeholder) or a piece of one, in any case."""
    folded = value.lower()
    return "[" in value or "]" in value or any(folded in p.lower() for p in PLACEHOLDERS)


class _Collector:
    """Unique identifiers in the order found (the first spelling of each, compared ignoring
    case), within the caps; ``writable`` marks values from agent-writable files."""

    def __init__(self, deadline: float | None = None) -> None:
        self.values: dict[str, str] = {}
        self.size = 0
        self.writable = False
        self.from_writable = 0
        self.rejected: set[str] = set()
        self.deadline = deadline
        self.ticks = 0

    def tick(self) -> None:
        """Called per JSON node and per line read: past the deadline, RedactionBudgetError."""
        self.ticks += 1
        due = self.ticks % 256 == 1 and self.deadline is not None
        if due and time.monotonic() > (self.deadline or 0.0):
            raise RedactionBudgetError("the account identifier harvest went over the budget")

    def add(self, value: str) -> None:
        key = value.lower()
        if key in self.values or len(value) < MIN_ACCOUNT_ID_CHARS:
            return
        if _placeholder_piece(value):
            self.rejected.add(key)
            return
        size = len(value.encode(_ENC, _ERRORS))
        if size > MAX_ACCOUNT_ID_BYTES:
            raise AccountIdCapError(f"an account identifier over {MAX_ACCOUNT_ID_BYTES} bytes")
        if len(self.values) >= MAX_ACCOUNT_IDS:
            raise AccountIdCapError(f"more than {MAX_ACCOUNT_IDS} account identifiers")
        if self.writable and self.from_writable >= MAX_WRITABLE_ACCOUNT_IDS:
            raise AccountIdCapError(
                f"more than {MAX_WRITABLE_ACCOUNT_IDS} account identifiers in agent-writable files"
            )
        if self.size + size > ACCOUNT_ID_BUDGET:
            raise AccountIdCapError(f"account identifiers over {ACCOUNT_ID_BUDGET} bytes")
        self.values[key] = value
        self.size += size
        self.from_writable += self.writable

    def ids(self) -> list[bytes]:
        return [value.encode(_ENC, _ERRORS) for value in self.values.values()]


def _norm_key(key: str) -> str:
    return re.sub(r"[\s_.-]", "", key.lower())


def _id_key(name: str, parent: str, *, claims: bool = False) -> bool:
    names = {name, name[:-1]} if name.endswith("s") else {name}
    parent = parent[:-1] if parent.endswith("s") else parent
    for key in names:
        if _ID_FIELD.fullmatch(key) or (claims and key == "sub"):
            return True
        if key in _ID_SUFFIXES and parent.endswith(_ID_PARENTS):
            return True
    return False


def _id_value(value: object) -> str | None:
    """The identifier in one field value, or None for what is too short or generic to match
    on: under 8 characters (emails too), booleans, placeholder words (``anonymous``), the nil
    UUID. Case is kept. Over-long values are returned: the collector's cap refuses them."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    text = str(value).strip()
    if len(text) < MIN_ACCOUNT_ID_CHARS or _WS.search(text):
        return None
    if _EMAIL.fullmatch(text):
        return text
    core = re.sub(r"[\W_]", "", text).lower()
    if len(set(core)) < 2 or (core.isalpha() and len(text) < 16):
        return None
    return text


def _jwt_claims(token: str) -> Any:
    payload = token.split(".")[1]
    try:
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (ValueError, binascii.Error, RecursionError):
        return None


def _walk_ids(doc: Any, out: _Collector, *, credential: bool, claims: bool = False) -> None:
    """Identifiers under ID-like keys of a parsed JSON document. String values are never
    parsed, so repo content a transcript echoes as text is not taken. In a credential file
    every email-shaped value is the account's too, and so are a JWT's identity claims."""
    stack: list[tuple[Any, str]] = [(doc, "")]
    while stack:
        out.tick()
        node, parent = stack.pop()
        if isinstance(node, dict):
            pairs = [(_norm_key(str(key)), value) for key, value in node.items()]
        elif isinstance(node, list):
            pairs = [(parent, value) for value in node]
        else:
            continue
        for name, value in pairs:
            if isinstance(node, dict) and _id_key(name, parent, claims=claims):
                for item in value if isinstance(value, list) else [value]:
                    if (found := _id_value(item)) is not None:
                        out.add(found)
            if isinstance(value, (dict, list)):
                stack.append((value, name))
            elif credential and isinstance(value, str):
                text = value.strip()
                if _EMAIL.fullmatch(text):
                    out.add(text)
                elif not claims and _JWT_SHAPE.fullmatch(text):
                    _walk_ids(_jwt_claims(text), out, credential=True, claims=True)


def _json_docs(data: bytes, tick: Callable[[], None]) -> tuple[list[Any], list[bytes]]:
    """(parsed documents, other non-empty lines): the whole text as one JSON document, else
    each line that parses as one."""
    try:
        return [json.loads(data)], []
    except (ValueError, RecursionError):
        pass
    docs: list[Any] = []
    rest: list[bytes] = []
    for line in data.splitlines():
        tick()
        stripped = line.strip()
        if stripped[:1] in (b"{", b"["):
            try:
                docs.append(json.loads(stripped))
                continue
            except (ValueError, RecursionError):
                pass
        if stripped:
            rest.append(stripped)
    return docs, rest


def _harvest_blob(blob: bytes, out: _Collector, *, credential: bool) -> None:
    docs, rest = _json_docs(blob, out.tick)
    for doc in docs:
        _walk_ids(doc, out, credential=credential)
    if not credential:
        return
    for line in rest:
        out.tick()
        text = line.decode(_ENC, _ERRORS)
        m = _ID_LINE.match(text)
        found = _id_value(m[2]) if m and _id_key(_norm_key(m[1]), "") else None
        if found is not None:
            out.add(found)
        for email in _EMAIL.findall(text):
            out.add(email)
        for word in text.split():
            if _JWT_SHAPE.fullmatch(word):
                _walk_ids(_jwt_claims(word), out, credential=True, claims=True)


def account_ids(blob: bytes, *, credential: bool = False) -> list[bytes]:
    """Account identifiers in one file: the values of ID-like fields (email, account,
    organisation, user, team or workspace id or UUID, and similar) in its JSON or NDJSON,
    case kept. With ``credential`` (a credential file the run injects or reads back),
    every email-shaped value and a JWT's identity claims count too, and a non-JSON file's
    ``key = value`` lines and bare JWTs are read. Raises AccountIdCapError past a cap."""
    out = _Collector()
    _harvest_blob(blob, out, credential=credential)
    return out.ids()


@dataclass(frozen=True)
class AccountIdHarvest:
    """Identifiers in the order found (injected credentials first), the cap that stopped the
    harvest, if any (a description, never a value: then only meta.json is kept), and how many
    values were refused because they could form part of a placeholder (then the run is void)."""

    ids: list[bytes]
    capped: str | None = None
    rejected: int = 0


def harvest_account_ids(
    credentials: Sequence[bytes],
    files: Sequence[Path],
    *,
    read_back: Sequence[bytes] = (),
    deadline: float | None = None,
) -> AccountIdHarvest:
    """Account identifiers from the injected credential blobs and the credentials read back
    after the run (every form ``account_ids`` reads with ``credential``), then from ``files``,
    the declared session files (ID-like JSON keys only).

    Bounded, because the agent can write the read-back credentials and the files: at most
    ``MAX_ACCOUNT_IDS`` unique values (``MAX_WRITABLE_ACCOUNT_IDS`` of them from those two) of
    ``MIN_ACCOUNT_ID_CHARS`` characters to ``MAX_ACCOUNT_ID_BYTES`` bytes, ``ACCOUNT_ID_BUDGET``
    bytes in all, and no file over ``MAX_ACCOUNT_ID_FILE_BYTES``. Past a cap the harvest stops
    and ``capped`` says which; the values taken until then are kept for redaction. A value
    that could form part of a placeholder is refused and counted (``rejected``). The harvest
    runs inside the redaction budget: past ``deadline``, RedactionBudgetError."""
    out = _Collector(deadline)
    out.tick()
    try:
        for blob in credentials:
            if blob:
                _harvest_blob(blob, out, credential=True)
        out.writable = True
        for blob in read_back:
            if blob:
                _harvest_blob(blob, out, credential=True)
        for path in files:
            with open(path, "rb") as source:
                data = source.read(MAX_ACCOUNT_ID_FILE_BYTES + 1)
            if len(data) > MAX_ACCOUNT_ID_FILE_BYTES:
                raise AccountIdCapError(f"a declared file over {MAX_ACCOUNT_ID_FILE_BYTES} bytes")
            _harvest_blob(data, out, credential=False)
    except AccountIdCapError as exc:
        return AccountIdHarvest(out.ids(), str(exc), len(out.rejected))
    return AccountIdHarvest(out.ids(), None, len(out.rejected))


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
# Text is matched one window at a time, and the deadline is checked before every matcher on
# every window, so no window can run far past it: at most _WINDOW characters, the held tail
# included. _STREAM_CHUNK is one read (tests make it small to exercise the cuts).
_WINDOW = 256 << 10
_STREAM_CHUNK = 240 << 10
_HOLD_SLACK = 4096  # extra look-ahead kept unemitted while streaming, for token patterns
_WS = re.compile(r"\s+")
_LONG_WS = re.compile(r"\s{5,}")  # more whitespace than a tolerated gap
_GAP = "￿"  # stands for a long whitespace run in a squeezed window: no form crosses it
_FOLD = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)  # keeps every length
_DIGITS = frozenset(string.digits)
_DIGIT_RUN = re.compile(r"[0-9]*")
# An untrusted value (an account identifier, a secret read back after the run) longer than
# this is matched as given only: no encodings, gaps or prefix.
_TOLERANT_VALUE_MAX = 128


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


Span = tuple[int, int, int]  # (start, end, rank): see Redactor


def _merge(found: list[Span]) -> list[Span]:
    """Overlapping spans merged into one, with the best (lowest) rank of its parts."""
    merged: list[Span] = []
    for start, end, rank in sorted(found):
        if merged and start < merged[-1][1]:
            first, last, best = merged[-1]
            merged[-1] = (first, max(last, end), min(best, rank))
        else:
            merged.append((start, end, rank))
    return merged


class _View:
    """One window as the value matchers read it: as given or ASCII case-folded, and squeezed
    (whitespace runs of up to 4 characters removed, a longer run replaced by one ``_GAP``), so
    a form with gaps of up to 4 whitespace characters is found by ``str.find`` in the squeezed
    text and mapped back. ``str.find`` is linear in the text whatever the form, so no planted
    value can make a window cost more than one pass per form."""

    def __init__(self, text: str) -> None:
        self.text = text
        self._folded: str | None = None
        self._squeezed: dict[bool, str] = {}
        self._gaps: list[int] | None = None
        self._shifts: list[int] = []

    def plain(self, fold: bool) -> str:
        if not fold:
            return self.text
        if self._folded is None:
            self._folded = self.text.translate(_FOLD)
        return self._folded

    def squeezed(self, fold: bool) -> str:
        if fold not in self._squeezed:
            self._squeezed[fold] = _WS.sub("", _LONG_WS.sub(_GAP, self.plain(fold)))
        return self._squeezed[fold]

    def span(self, start: int, end: int) -> tuple[int, int]:
        """The window's span of the squeezed span [start, end)."""
        if self._gaps is None:
            gaps: list[int] = []
            removed = 0
            for m in _WS.finditer(self.text):
                size = m.end() - m.start()
                kept = 1 if size >= 5 else 0
                gaps.append(m.start() - removed + kept)
                removed += size - kept
                self._shifts.append(removed)
            self._gaps = gaps
        return self._at(start), self._at(end - 1) + 1

    def _at(self, index: int) -> int:
        assert self._gaps is not None
        run = bisect_right(self._gaps, index) - 1
        return index + (self._shifts[run] if run >= 0 else 0)


def _find_all(text: str, needle: str, digits: bool = False) -> Iterator[tuple[int, int]]:
    """Non-overlapping occurrences of ``needle``, left to right, in one ``str.find`` pass. With
    ``digits``, only whole numbers: an occurrence inside a longer run of digits is skipped
    with the whole run (any other occurrence in it has a digit beside it too)."""
    at = text.find(needle)
    while at >= 0:
        end = at + len(needle)
        if digits and ((at and text[at - 1] in _DIGITS) or text[end : end + 1] in _DIGITS):
            run = _DIGIT_RUN.match(text, end)
            end = run.end() if run else end
        else:
            yield at, end
        at = text.find(needle, end)


@dataclass(frozen=True)
class _ValueMatcher:
    """One untrusted value (an account identifier, a secret read back after the run, or a
    value the scrub redacts): its forms, found with ``str.find``, never a regex built from
    the value, so matching it is linear in the window whatever the value is.

    ``exact`` forms are found in the window as given; ``tolerant`` forms (each with its rank)
    in the squeezed window, so with gaps; ``probes`` are the shortest of those, one of which
    is in any match (if none is in the window, nothing is searched). ``fold`` ignores ASCII
    case; ``digits`` matches whole numbers only. ``hold``: the longest span of a match."""

    kind: str
    rank: int
    fold: bool
    exact: tuple[str, ...]
    tolerant: tuple[tuple[str, int], ...] = ()
    probes: tuple[str, ...] = ()
    digits: bool = False
    hold: int = 0

    def spans(self, view: _View) -> list[Span]:
        found: list[Span] = []
        text = view.plain(self.fold)
        for needle in self.exact:
            found += [(*span, self.rank) for span in _find_all(text, needle, self.digits)]
        if self.tolerant:
            squeezed = view.squeezed(self.fold)
            if any(probe in squeezed for probe in self.probes):
                for needle, rank in self.tolerant:
                    for start, end in _find_all(squeezed, needle):
                        found.append((*view.span(start, end), rank))
        return _merge(found)


def _value_matcher(text: str, kind: str, *, literal: bool = False) -> _ValueMatcher:
    """The matcher of one value: an account identifier (``kind`` "account_id": ASCII case
    ignored, an all-digit one as a whole number only, a UUID also without its dashes) or a
    secret. ``literal`` values, and values over ``_TOLERANT_VALUE_MAX`` bytes, are matched as
    given only; others in every form a known secret is (encodings, gaps, prefix)."""
    fold = kind == "account_id"
    rank, prefix_rank = (3, 3) if fold else (0, 2)

    def folded(form: str) -> str:
        return form.translate(_FOLD) if fold else form

    if fold and text.isdigit():
        return _ValueMatcher(kind, rank, False, (text,), digits=True, hold=len(text) + 2)
    if literal or len(text.encode(_ENC, _ERRORS)) > _TOLERANT_VALUE_MAX:
        return _ValueMatcher(kind, rank, fold, (folded(text),), hold=len(text))
    variants = [text, text.lower()] if fold else [text]
    if fold and _UUID.fullmatch(text):
        variants += [text.replace("-", ""), text.replace("-", "").lower()]
    exact: set[str] = set()
    tolerant: dict[str, int] = {}
    for variant in dict.fromkeys(variants):
        more_exact, more_tolerant, prefixes = _forms(variant.encode(_ENC, _ERRORS))
        exact |= {folded(form) for form in more_exact}
        tolerant.update({folded(form): rank for form in more_tolerant})
        for form in prefixes:
            tolerant.setdefault(folded(form), prefix_rank)
    exact -= set(tolerant)
    probes: list[str] = []
    for form in sorted(tolerant, key=lambda f: (len(f), f)):
        if not any(probe in form for probe in probes):
            probes.append(form)
    hold = max([5 * len(f) for f in tolerant] + [len(f) for f in exact])
    ordered = tuple(sorted(tolerant.items(), key=lambda item: (-len(item[0]), item[0])))
    return _ValueMatcher(kind, rank, fold, tuple(sorted(exact)), ordered, tuple(probes), hold=hold)


def _id_matchers(ids: Sequence[bytes]) -> list[_ValueMatcher]:
    """One matcher per identifier, never one alternation over all of them, so the cost stays
    linear in the text times the (capped) number of identifiers. Values under the floor or
    that could form part of a placeholder are skipped, as the harvest does."""
    unique: dict[str, str] = {}
    for raw in ids:
        text = raw.decode(_ENC, _ERRORS).strip()
        if len(text) >= MIN_ACCOUNT_ID_CHARS and not _placeholder_piece(text):
            unique.setdefault(text.lower(), text)
    values = list(unique.values())
    if len(values) > MAX_ACCOUNT_IDS:
        raise ValueError(f"at most {MAX_ACCOUNT_IDS} account identifiers can be matched")
    if any(len(v.encode(_ENC, _ERRORS)) > MAX_ACCOUNT_ID_BYTES for v in values):
        raise ValueError(f"an account identifier over {MAX_ACCOUNT_ID_BYTES} bytes")
    return [_value_matcher(text, "account_id") for text in values]


def _untrusted_matchers(values: Sequence[bytes]) -> list[_ValueMatcher]:
    """One matcher per secret read back after the run (``readback_secret_values`` vetted them;
    the caps are checked again here, so no caller can pass more)."""
    unique = list(dict.fromkeys(v for v in values if v))
    if len(unique) > MAX_READBACK_SECRETS:
        raise ValueError(f"at most {MAX_READBACK_SECRETS} read-back secrets can be matched")
    if any(len(v) > MAX_READBACK_SECRET_BYTES for v in unique):
        raise ValueError(f"a read-back secret over {MAX_READBACK_SECRET_BYTES} bytes")
    return [_value_matcher(v.decode(_ENC, _ERRORS), "readback_secret") for v in unique]


class Redactor:
    """Replaces every known secret form, token patterns and account IDs.

    Redaction and scanning share one matcher. Files are processed in windows of at most
    ``_WINDOW`` characters, cut only where no match crosses, so a stream is never read whole.

    ``secrets`` are trusted (the injected credentials): every form, one regex alternation.
    ``patterns=False`` handles the known secret forms only (no token patterns, no IDs);
    ``literal=True`` takes each value as one exact string, with no encodings, gaps or prefix,
    found by ``str.find`` (the scrub's values come from agent-written text). ``ids`` are
    account identifiers (at most ``MAX_ACCOUNT_IDS``, each at most ``MAX_ACCOUNT_ID_BYTES``),
    replaced with ``[REDACTED:account_id]`` whatever ``patterns`` is; ``untrusted`` are secrets
    read back after the run (at most ``MAX_READBACK_SECRETS``), found as kind
    ``readback_secret``. Both are matched per value with ``str.find`` (``_ValueMatcher``).

    Every matcher runs on the original text; overlapping matches are merged and replaced once,
    ranked whole known form, token pattern, known prefix, account identifier (the first gives
    the placeholder). So no match can cut another open and leave a fragment of it, whatever
    values an agent planted. ``deadline`` (``time.monotonic()``) is checked while building
    and before every matcher on every window: past it, RedactionBudgetError.
    """

    def __init__(
        self,
        secrets: list[bytes],
        *,
        patterns: bool = True,
        placeholder: str = SECRET,
        literal: bool = False,
        ids: Sequence[bytes] = (),
        untrusted: Sequence[bytes] = (),
        deadline: float | None = None,
    ) -> None:
        self.deadline = deadline
        self.check_deadline()
        exact: set[str] = set()
        tolerant: set[str] = set()
        prefixes: set[str] = set()
        values: list[_ValueMatcher] = []
        for secret in dict.fromkeys(secrets):
            if not secret:
                continue
            if literal:
                if len(values) % 256 == 255:
                    self.check_deadline()
                values.append(_value_matcher(secret.decode(_ENC, _ERRORS), "secret", literal=True))
                continue
            more_exact, more_tolerant, more_prefixes = _forms(secret)
            exact |= more_exact
            tolerant |= more_tolerant
            prefixes |= more_prefixes
        exact -= tolerant
        prefixes -= exact | tolerant
        self._patterns = patterns
        self._placeholder = placeholder
        # Placeholders by rank: a merged span takes the first. A truncated token that still
        # matches a pattern is replaced whole, never cut after its first 24 characters.
        self._fill = (placeholder, PATTERN, placeholder, ACCOUNT_ID)
        self._full = _alternation(exact, tolerant)
        self._prefix = _alternation(set(), prefixes)
        self._secrets = _alternation(exact, tolerant | prefixes)
        self._exact = sorted(exact, key=len)
        self._needles = sorted(tolerant | prefixes, key=len)
        self.check_deadline()
        self._id_matchers = _id_matchers(ids)
        self._untrusted = _untrusted_matchers(untrusted)
        self._values = [*values, *self._untrusted, *self._id_matchers]
        self.check_deadline()
        longest = max(
            [5 * len(f) for f in tolerant | prefixes]
            + [len(f) for f in exact]
            + [m.hold for m in self._values]
            + [0]
        )
        self.hold = longest + _HOLD_SLACK

    def _may_hold_secret(self, view: _View) -> bool:
        """A cheap superset test before the gap-tolerant alternation runs."""
        if self._secrets is None:
            return False
        if any(form in view.text for form in self._exact):
            return True
        squeezed = view.squeezed(False)
        return any(form in squeezed for form in self._needles)

    def check_deadline(self) -> None:
        if self.deadline is not None and time.monotonic() > self.deadline:
            raise RedactionBudgetError("redaction and scanning went over their time budget")

    def _spans(self, s: str) -> list[Span]:
        """(start, end, rank) of every match in ``s``, overlaps merged (rank: see __init__)."""
        found: list[Span] = []
        view = _View(s)
        self.check_deadline()
        held = self._secrets is not None and self._may_hold_secret(view)
        if held and self._full is not None:
            self.check_deadline()
            found += [(m.start(), m.end(), 0) for m in self._full.finditer(s)]
        if self._patterns:
            for pattern in _PATTERNS.values():
                self.check_deadline()
                found += [(*_token_span(m), 1) for m in pattern.finditer(s)]
        if held and self._prefix is not None:
            self.check_deadline()
            found += [(m.start(), m.end(), 2) for m in self._prefix.finditer(s)]
        # A JWT or Bearer value whose payload carries the account's email base64-encoded is
        # one span with it, replaced whole as a token, never cut open at the email.
        for matcher in self._values:
            self.check_deadline()
            found += matcher.spans(view)
        return _merge(found)

    def redact_text(self, s: str) -> tuple[str, int]:
        spans = self._spans(s)
        total = len(spans)
        if spans:
            parts: list[str] = []
            last = 0
            for start, end, rank in spans:
                parts += [s[last:start], self._fill[rank]]
                last = end
            parts.append(s[last:])
            s = "".join(parts)
        if self._patterns:
            self.check_deadline()
            s, n = _ID_ESCAPED.subn(lambda m: m.group(1) + '\\"' + ID + '\\"', s)
            total += n
            s, n = _ID_PLAIN.subn(lambda m: m.group(1) + '"' + ID + '"', s)
            total += n
        return s, total

    def matches(self, text: str) -> Iterator[tuple[str, int, str]]:
        """(kind, offset, matched text) of every secret form, read-back secret, account
        identifier and token pattern in ``text``. Callers keep only a hash of the matched
        text (see ``Finding.fingerprint``)."""
        view = _View(text)
        self.check_deadline()
        if self._secrets is not None and self._may_hold_secret(view):
            self.check_deadline()
            for m in self._secrets.finditer(text):
                yield "secret", m.start(), m.group(0)
        for matcher in self._values:
            self.check_deadline()
            for start, end, _ in matcher.spans(view):
                yield matcher.kind, start, text[start:end]
        if self._patterns:
            for name, pattern in _PATTERNS.items():
                self.check_deadline()
                for m in pattern.finditer(text):
                    start, end = _token_span(m)
                    yield f"pattern:{name}", start, text[start:end]

    def find_secret(self, text: str) -> bool:
        return any(kind in ("secret", "readback_secret") for kind, _, _ in self.matches(text))

    def _cut_spans(self, s: str) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
        """(bounded, unbounded) spans in ``s`` a streaming cut must not fall inside. Bounded:
        known forms and untrusted values (no longer than ``hold``). Unbounded: token patterns
        with their context (a Bearer value with its "Bearer", a JWT with the word it is glued
        to) and identifier fields with their key, which a cut would hide from the match."""
        view = _View(s)
        self.check_deadline()
        bounded: list[tuple[int, int]] = []
        if self._secrets is not None and self._may_hold_secret(view):
            self.check_deadline()
            bounded += [m.span() for m in self._secrets.finditer(s)]
        for matcher in self._values:
            self.check_deadline()
            bounded += [(start, end) for start, end, _ in matcher.spans(view)]
        unbounded: list[tuple[int, int]] = []
        if self._patterns:
            for name, pattern in _PATTERNS.items():
                self.check_deadline()
                context = len("Bearer") if name == "bearer" else 0
                unbounded += [(max(m.start() - context, 0), m.end()) for m in pattern.finditer(s)]
            for rx in (_ID_ESCAPED, _ID_PLAIN):
                self.check_deadline()
                unbounded += [m.span() for m in rx.finditer(s)]
        return bounded, unbounded

    def _safe_cut(self, text: str, cut: int) -> int:
        """The cut point at or before ``cut``, after ``cut - hold``, that no match crosses.

        Matches are taken whole from ``2 * hold`` before ``cut`` and merged where they
        overlap, so a chain of matches is never cut open: the cut moves to the start of the
        merged span holding it. A token pattern longer than the window may still be cut, but
        never inside a known form or an untrusted value. If even that cannot be done (a chain
        of planted values longer than the window), RedactionWindowError."""
        floor = cut - self.hold
        base = max(0, floor - self.hold)
        bounded, unbounded = self._cut_spans(text[base:])
        for spans in (bounded + unbounded, bounded):
            at = cut - base
            for start, end, _ in _merge([(s, e, 0) for s, e in spans]):
                if start < at < end:
                    at = start
                    break
            if at + base > floor:
                return at + base
        raise RedactionWindowError("a chain of matches is longer than the streaming window")

    def segments(self, source: BinaryIO) -> Iterator[str]:
        """Decode ``source`` in bounded reads and yield windows no match crosses."""
        decoder = codecs.getincrementaldecoder(_ENC)(errors=_ERRORS)
        size = min(_STREAM_CHUNK, max(_WINDOW - 2 * self.hold, 4096))
        buf = ""
        while True:
            self.check_deadline()
            data = source.read(size)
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


class RedactionLimitError(RuntimeError):
    """Redaction could not be shown complete within a fixed limit; the caller keeps meta.json
    only, with ``code`` (a fixed reason code, never agent text)."""

    code = "redaction_limit"


class RedactionBudgetError(RedactionLimitError):
    """Redaction and scanning went over their time budget (the caller keeps meta.json only)."""

    code = "redaction_budget_exceeded"


class RedactionWindowError(RedactionLimitError):
    """No streaming cut was safe: a chain of overlapping matches longer than the window."""

    code = "redaction_window_exceeded"


class ScrubCapError(RedactionLimitError):
    """The scrub or a scan went over a cap (values to redact, hits to keep)."""

    code = "scrub_capped"


def _token_span(m: re.Match[str]) -> tuple[int, int]:
    return m.span("tok") if "tok" in m.re.groupindex else m.span()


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


def scan_tree(
    root: Path,
    secrets: list[bytes],
    *,
    ids: Sequence[bytes] = (),
    untrusted: Sequence[bytes] = (),
    deadline: float | None = None,
) -> list[Finding]:
    """Secret forms, read-back secrets (``untrusted``), account identifiers (``ids``) and
    token patterns in file contents (streamed), names and link targets, merged with
    ``gitleaks dir``. Fails closed without gitleaks. Every reported path is redacted, so a
    finding never carries the value. Duplicates are kept (one finding per match), so findings
    compare as a multiset. Raises RedactionBudgetError past ``deadline`` and ScrubCapError
    past ``MAX_SCAN_HITS``."""
    redactor = Redactor(secrets, ids=ids, untrusted=untrusted, deadline=deadline)
    return sorted(hit.finding for hit in _scan_hits(root, redactor))


# One scan keeps at most this many hits in memory (agent-written text can hold one token
# pattern every few dozen bytes); past it, ScrubCapError and the caller keeps meta.json only.
MAX_SCAN_HITS = 200_000


class _Shown:
    """Redacted relative paths, each computed once (a file can hold many hits)."""

    def __init__(self, redactor: Redactor) -> None:
        self.redactor = redactor
        self.paths: dict[str, str] = {}

    def __call__(self, rel: str) -> str:
        if rel not in self.paths:
            self.paths[rel] = self.redactor.redact_text(rel)[0]
        return self.paths[rel]


def _scan_hits(root: Path, redactor: Redactor) -> list[_Hit]:
    hits: list[_Hit] = []
    shown = _Shown(redactor)
    for path in _files(root):
        rel = path.relative_to(root).as_posix()
        line = 1
        with open(path, "rb") as source:
            for segment in redactor.segments(source):
                for kind, offset, text in redactor.matches(segment):
                    number = line + segment.count("\n", 0, offset)
                    finding = _finding(shown(rel), number, kind, text)
                    hits.append(_Hit(finding, rel, (text,), (number, number)))
                    if len(hits) > MAX_SCAN_HITS:
                        raise ScrubCapError(f"a scan found more than {MAX_SCAN_HITS} hits")
                line += segment.count("\n")
    hits += _name_hits(root, redactor, shown)
    hits += _gitleaks_hits(root, redactor)
    if len(hits) > MAX_SCAN_HITS:
        raise ScrubCapError(f"a scan found more than {MAX_SCAN_HITS} hits")
    return hits


def _fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode(_ENC, _ERRORS)).hexdigest()


def _finding(shown: str, line: int, kind: str, matched: str = "") -> Finding:
    """A finding with a redacted path (``shown``). Known secret forms and read-back secrets
    always void, so they carry no fingerprint; pattern hits carry the hash of the matched
    text, and account identifiers the hash of it lower-cased without whitespace (a change of
    case is the same identifier)."""
    if kind in ID_KINDS:
        matched = _WS.sub("", matched).lower()
    bare = kind in KNOWN_KINDS | READBACK_KINDS or not matched
    return Finding(shown, line, kind, "" if bare else _fingerprint(matched))


def _name_hits(root: Path, redactor: Redactor, shown: _Shown | None = None) -> Iterator[_Hit]:
    """Secrets in file or folder names and in symlink targets."""
    shown = shown or _Shown(redactor)
    for folder, dirs, names in os.walk(root, followlinks=False):
        dirs.sort()
        for name in sorted([*dirs, *names]):
            redactor.check_deadline()
            path = Path(folder) / name
            rel = path.relative_to(root).as_posix()
            for kind, _, text in redactor.matches(name):
                yield _Hit(_finding(shown(rel), 0, f"name:{kind}", text), rel, (text,))
            if path.is_symlink():
                for kind, _, text in redactor.matches(os.readlink(path)):
                    yield _Hit(_finding(shown(rel), 0, f"link:{kind}", text), rel, (text,))


def _gitleaks(root: Path, redactor: Redactor) -> list[Finding]:
    return [hit.finding for hit in _gitleaks_hits(root, redactor)]


def _gitleaks_hits(root: Path, redactor: Redactor, shown: _Shown | None = None) -> list[_Hit]:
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
    timeout: float = _GITLEAKS_TIMEOUT_S
    if redactor.deadline is not None:
        redactor.check_deadline()
        timeout = min(timeout, redactor.deadline - time.monotonic())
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
                timeout=max(timeout, 0.001),
            )
        except subprocess.TimeoutExpired:
            if timeout < _GITLEAKS_TIMEOUT_S:
                raise RedactionBudgetError("gitleaks ran past the time budget") from None
            raise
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
    if len(entries) > MAX_SCAN_HITS:
        raise ScrubCapError(f"gitleaks found more than {MAX_SCAN_HITS} hits")
    shown = shown or _Shown(redactor)
    found: list[_Hit] = []
    resolved = root.resolve()
    for entry in entries:
        redactor.check_deadline()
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
            shown(file.as_posix()),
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
# Values the scrub redacts come from agent-written text (gitleaks hits): at most this many,
# each found by ``str.find``; past it, ScrubCapError and the caller keeps meta.json only.
MAX_RESIDUE_VALUES = 256
# Kinds the scrub never redacts: if one is found, it reports them and changes nothing.
_UNTOUCHED_KINDS = KNOWN_KINDS | ID_KINDS | READBACK_KINDS


def scrub_tree(
    root: Path,
    secrets: list[bytes],
    *,
    ids: Sequence[bytes] = (),
    untrusted: Sequence[bytes] = (),
    exempt: frozenset[str] = frozenset(),
    ids_exempt: frozenset[str] = frozenset(),
    keep_names: frozenset[str] = frozenset(),
    deadline: float | None = None,
) -> tuple[list[Finding], list[Finding]]:
    """Redact in place what a scan still finds under ``root`` after ``Redactor.redact_tree``:
    gitleaks hits and token patterns in names and link targets. Returns (found, left): what
    the first scan found, and what is left at the end (redacted paths only, never values).

    Known secret forms, read-back secrets (``untrusted``) and account identifiers (``ids``)
    are not touched: if one is found, ``left`` lists them at once and nothing is changed. An
    identifier in an exempt file is not reported (``diff_trees`` compared it with the base);
    a known secret form is reported anywhere. Otherwise each round redacts, then
    scans again: (1) the matched values, as exact strings, in every file and name; (2)
    gitleaks' whole match; (3) the reported lines; (4) the reported file is replaced by a stub.
    Files in ``exempt`` (paths relative to ``root``) are neither changed nor reported for
    non-known hits; files in ``ids_exempt`` are not reported for account identifiers (a file
    the caller redacted value by value, whose fixed keys a planted value could match). Entries
    in ``keep_names`` are never renamed. Raises RedactionBudgetError past ``deadline`` and
    ScrubCapError past ``MAX_RESIDUE_VALUES`` values or ``MAX_SCAN_HITS`` hits.
    """
    redactor = Redactor(secrets, ids=ids, untrusted=untrusted, deadline=deadline)
    skip = frozenset(root / rel for rel in exempt)
    quiet = exempt | ids_exempt
    values: set[str] = set()
    found: list[Finding] = []
    for round_ in range(_SCRUB_ROUNDS + 1):
        hits = [
            h
            for h in _scan_hits(root, redactor)
            if h.finding.kind in KNOWN_KINDS
            or (h.rel not in exempt and not (h.finding.kind in ID_KINDS and h.rel in quiet))
        ]
        if round_ == 0:
            found = sorted(h.finding for h in hits)
        known = sorted(h.finding for h in hits if h.finding.kind in _UNTOUCHED_KINDS)
        if known:
            return found, known
        if not hits or round_ == _SCRUB_ROUNDS:
            return found, sorted(h.finding for h in hits)
        if round_ <= 1:
            values |= {h.values[min(round_, len(h.values) - 1)] for h in hits if h.values}
            if len(values) > MAX_RESIDUE_VALUES:
                raise ScrubCapError(
                    f"more than {MAX_RESIDUE_VALUES} token-shaped values were left after redaction"
                )
        residue = Redactor(
            [v.encode(_ENC, _ERRORS) for v in values], patterns=False, placeholder=RESIDUE,
            literal=True, deadline=deadline,
        )  # fmt: skip
        residue.redact_tree(root, skip)
        contents = sorted({(h.rel, h.lines) for h in hits if h.lines[0] > 0})
        if round_ == 2:
            for rel, (start, end) in contents:
                _redact_lines(root / rel, start, end)
        if round_ == 3:
            for rel in sorted({rel for rel, _ in contents}):
                _stub(root / rel)
        _redact_names(
            root, [redactor, residue], exempt | keep_names, drop=round_ == 3, fallback=RESIDUE
        )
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


_NAME_MAX = 255  # bytes in one file name (macOS and Linux)
_LINK_MAX = 1023  # bytes in a link target (macOS's limit, the smaller one)


def redact_id_names(
    root: Path,
    ids: Sequence[bytes],
    *,
    exempt: frozenset[str] = frozenset(),
    deadline: float | None = None,
) -> int:
    """Rename entries under ``root`` whose names hold an account identifier and re-point links
    whose targets do (``[REDACTED:account_id]``): what redacting a file does to its contents.
    Returns how many names or targets were too long once redacted and became the bare
    placeholder instead (with a counter if taken)."""
    if not ids:
        return 0
    redactor = Redactor([], patterns=False, ids=ids, deadline=deadline)
    return _redact_names(root, [redactor], exempt, drop=False, fallback=ACCOUNT_ID)


def redact_secret_names(
    root: Path,
    secrets: list[bytes],
    *,
    untrusted: Sequence[bytes] = (),
    exempt: frozenset[str] = frozenset(),
    deadline: float | None = None,
) -> int:
    """Rename entries whose names hold a known secret form or a read-back secret, and
    re-point links whose targets do (``[REDACTED:secret]``), as ``redact_id_names`` does for
    identifiers. Returns how many became the bare placeholder."""
    if not any(secrets) and not any(untrusted):
        return 0
    redactor = Redactor(secrets, patterns=False, untrusted=untrusted, deadline=deadline)
    return _redact_names(root, [redactor], exempt, drop=False, fallback=SECRET)


def _free_name(folder: Path, new: str, fallback: str) -> tuple[Path, bool]:
    """An unused name in ``folder``: ``new``, then ``new-1``, ``new-2``...; ``fallback`` (and
    its counters) instead once a name would go over ``_NAME_MAX`` bytes. (path, fell back)."""
    base, short = new, len(os.fsencode(new)) > _NAME_MAX
    if short:
        base = fallback
    dest, n = folder / base, 0
    while os.path.lexists(dest):
        n += 1
        name = f"{base}-{n}"
        if len(os.fsencode(name)) > _NAME_MAX and not short:
            base, short, n = fallback, True, 0
            dest = folder / base
            continue
        dest = folder / name
    return dest, short


def _redact_names(
    root: Path, redactors: list[Redactor], exempt: frozenset[str], *, drop: bool, fallback: str
) -> int:
    """Rename entries whose names match, and re-point links whose targets match (deepest
    first, so a folder is renamed after its contents). With ``drop``, such links are removed
    and such names replaced whole. A name or target too long once redacted becomes
    ``fallback``; returns how many did."""

    def clean(text: str) -> str:
        for redactor in redactors:
            text = redactor.redact_text(text)[0]
        return text

    shortened = 0
    for folder, dirs, names in os.walk(root, topdown=False, followlinks=False):
        for name in sorted([*dirs, *names]):
            redactors[0].check_deadline()
            path = Path(folder) / name
            if path.relative_to(root).as_posix() in exempt:
                continue
            if path.is_symlink():
                target = os.readlink(path)
                if (new_target := clean(target)) != target:
                    path.unlink()
                    if not drop:
                        if len(os.fsencode(new_target)) > _LINK_MAX:
                            new_target, shortened = fallback, shortened + 1
                        path.symlink_to(new_target)
            new = clean(name)
            if new != name and os.path.lexists(path):
                dest, short = _free_name(Path(folder), RESIDUE if drop else new, fallback)
                shortened += short
                os.rename(path, dest)
    return shortened
