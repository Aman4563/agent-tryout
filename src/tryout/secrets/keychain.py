"""Credentials in the macOS Keychain (service ``agent-tryout``).

Values are stored base64-encoded. They go to ``security`` on stdin, never on an argv, and
``-T /usr/bin/security`` lets the ``security`` tool read them back without a prompt at night.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import re
import subprocess

SERVICE = "agent-tryout"
SECURITY = "/usr/bin/security"
NAMES: tuple[str, ...] = (
    "claude-oauth-token",
    "grok-credentials",
    "opencode-credentials",
    "cloudflare-workers-ai",
)
# Whose list of secret fields (``redact.SECRET_FIELDS``) each credential follows.
NAME_CLI: dict[str, str] = dict(
    zip(NAMES, ("claude_code", "grok", "opencode", "cloudflare"), strict=True)
)
_NOT_FOUND = 44  # errSecItemNotFound, as the security tool's exit status
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_TIMEOUT_S = 60


class KeychainError(RuntimeError):
    """The Keychain refused an operation. Messages never include secret values."""


def _check_name(name: str) -> None:
    if not _NAME.fullmatch(name):
        raise ValueError(f"invalid credential name: {name!r}")


_CHUNK_B64 = 3000  # base64 chars per item; `security -i` refuses input lines of 4096+
_CHUNKED = "chunked:"  # head-item prefix; ':' never occurs in base64, so no ambiguity


def _raw_put(account: str, value: str) -> None:
    command = f"add-generic-password -U -s {SERVICE} -a {account} -T {SECURITY} -w {value}\n"
    # Output is captured and dropped: interactive mode may echo the command line.
    result = subprocess.run(
        [SECURITY, "-i"], input=command.encode("ascii"), capture_output=True, timeout=_TIMEOUT_S
    )
    if result.returncode != 0:
        raise KeychainError(f"could not store {account} in the Keychain")


def _raw_get(account: str) -> str:
    result = subprocess.run(
        [SECURITY, "find-generic-password", "-s", SERVICE, "-a", account, "-w"],
        capture_output=True,
        timeout=_TIMEOUT_S,
    )
    if result.returncode == _NOT_FOUND:
        raise KeyError(account)
    if result.returncode != 0:
        raise KeychainError(f"could not read {account} from the Keychain")
    return result.stdout.decode("ascii", "replace").strip()


def _raw_delete(account: str) -> None:
    result = subprocess.run(
        [SECURITY, "delete-generic-password", "-s", SERVICE, "-a", account],
        capture_output=True,
        timeout=_TIMEOUT_S,
    )
    if result.returncode not in (0, _NOT_FOUND):
        raise KeychainError(f"could not delete {account} from the Keychain")


def _parts(name: str, head: str) -> list[str]:
    """Part accounts named by a chunked head value (``chunked:<count>:<sha256>``)."""
    if not head.startswith(_CHUNKED):
        return []
    try:
        count_text, sha = head[len(_CHUNKED) :].split(":")
        count = int(count_text)
    except ValueError:
        raise KeychainError(f"{name} in the Keychain has a malformed head") from None
    if not re.fullmatch(r"[0-9a-f]{64}", sha) or not 0 < count <= 1000:
        raise KeychainError(f"{name} in the Keychain has a malformed head")
    return [f"{name}--{sha[:12]}-{index}" for index in range(1, count + 1)]


def _old_parts(name: str) -> list[str]:
    try:
        return _parts(name, _raw_get(name))
    except (KeyError, KeychainError):
        return []


def put(name: str, data: bytes) -> None:
    """Store ``data`` under ``name``. Values too long for one ``security -i`` line are split
    across part items; the head item is written last and names them by content hash, so a
    reader sees either the old value or the new one, never a mix."""
    _check_name(name)
    if not data:
        raise ValueError("refusing to store an empty credential")
    b64 = base64.b64encode(data).decode("ascii")
    old = _old_parts(name)
    if len(b64) <= _CHUNK_B64:
        _raw_put(name, b64)
    else:
        sha = hashlib.sha256(data).hexdigest()
        chunks = [b64[i : i + _CHUNK_B64] for i in range(0, len(b64), _CHUNK_B64)]
        head = f"{_CHUNKED}{len(chunks)}:{sha}"
        for account, chunk in zip(_parts(name, head), chunks, strict=True):
            _raw_put(account, chunk)
        _raw_put(name, head)
    # Read back rather than `has`: on an overwrite `has` is already true, so a dropped
    # command would silently keep the old credential.
    try:
        stored = get(name)
    except KeyError:
        stored = b""
    if not hmac.compare_digest(stored, data):
        raise KeychainError(f"could not store {name} in the Keychain (read-back differs)")
    current = set(_old_parts(name))
    for account in old:
        if account not in current:
            _raw_delete(account)


def get(name: str) -> bytes:
    _check_name(name)
    head = _raw_get(name)
    parts = _parts(name, head)
    try:
        if not parts:
            return base64.b64decode(head, validate=True)
        try:
            b64 = "".join(_raw_get(account) for account in parts)
        except KeyError:
            raise KeychainError(f"{name} in the Keychain is missing a part") from None
        data = base64.b64decode(b64, validate=True)
    except binascii.Error:
        raise KeychainError(f"{name} in the Keychain is not base64") from None
    if not hmac.compare_digest(hashlib.sha256(data).hexdigest(), head.rsplit(":", 1)[1]):
        raise KeychainError(f"{name} in the Keychain does not match its checksum")
    return data


def has(name: str) -> bool:
    _check_name(name)
    result = subprocess.run(
        [SECURITY, "find-generic-password", "-s", SERVICE, "-a", name],
        capture_output=True,
        timeout=_TIMEOUT_S,
    )
    return result.returncode == 0


def delete(name: str) -> None:
    _check_name(name)
    for account in _old_parts(name):
        _raw_delete(account)
    _raw_delete(name)
