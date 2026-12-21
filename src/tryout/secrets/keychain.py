"""Subscription credentials in the macOS Keychain (service ``agent-tryout``).

Values are stored base64-encoded. They go to ``security`` on stdin, never on an argv, and
``-T /usr/bin/security`` lets the ``security`` tool read them back without a prompt at night.
"""

from __future__ import annotations

import base64
import binascii
import re
import subprocess

SERVICE = "agent-tryout"
SECURITY = "/usr/bin/security"
NAMES: tuple[str, ...] = ("claude-oauth-token", "grok-credentials", "opencode-credentials")
_NOT_FOUND = 44  # errSecItemNotFound, as the security tool's exit status
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_TIMEOUT_S = 60


class KeychainError(RuntimeError):
    """The Keychain refused an operation. Messages never include secret values."""


def _check_name(name: str) -> None:
    if not _NAME.fullmatch(name):
        raise ValueError(f"invalid credential name: {name!r}")


def put(name: str, data: bytes) -> None:
    _check_name(name)
    if not data:
        raise ValueError("refusing to store an empty credential")
    b64 = base64.b64encode(data).decode("ascii")
    command = f"add-generic-password -U -s {SERVICE} -a {name} -T {SECURITY} -w {b64}\n"
    # Output is captured and dropped: interactive mode may echo the command line.
    result = subprocess.run(
        [SECURITY, "-i"], input=command.encode("ascii"), capture_output=True, timeout=_TIMEOUT_S
    )
    if result.returncode != 0 or not has(name):
        raise KeychainError(f"could not store {name} in the Keychain")


def get(name: str) -> bytes:
    _check_name(name)
    result = subprocess.run(
        [SECURITY, "find-generic-password", "-s", SERVICE, "-a", name, "-w"],
        capture_output=True,
        timeout=_TIMEOUT_S,
    )
    if result.returncode == _NOT_FOUND:
        raise KeyError(name)
    if result.returncode != 0:
        raise KeychainError(f"could not read {name} from the Keychain")
    try:
        return base64.b64decode(result.stdout.strip(), validate=True)
    except binascii.Error:
        raise KeychainError(f"{name} in the Keychain is not base64") from None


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
    result = subprocess.run(
        [SECURITY, "delete-generic-password", "-s", SERVICE, "-a", name],
        capture_output=True,
        timeout=_TIMEOUT_S,
    )
    if result.returncode not in (0, _NOT_FOUND):
        raise KeychainError(f"could not delete {name} from the Keychain")
