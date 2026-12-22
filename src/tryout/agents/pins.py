"""Download a pinned CLI build and verify its sha256 before it is ever mounted."""

from __future__ import annotations

import contextlib
import hashlib
import os
import tempfile
import tomllib
from pathlib import Path
from typing import Any

import httpx

from tryout import config

PINS_FILE = Path(__file__).with_name("pins.toml")
_DOWNLOAD_TIMEOUT_S = 600.0


class PinError(RuntimeError):
    """A pin is incomplete, or a download does not match its pinned sha256."""


def load_pins() -> dict[str, dict[str, Any]]:
    return tomllib.loads(PINS_FILE.read_text(encoding="utf-8"))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def fetch(cli: str, *, transport: httpx.BaseTransport | None = None) -> Path:
    """Return ``CLI_DIR/<cli>/<version>/<filename>``, downloading it if needed.

    The sha256 is checked on every call; a mismatch deletes the file and raises PinError.
    """
    pins = load_pins()
    if cli not in pins:
        raise PinError(f"no pin for {cli!r}")
    pin = pins[cli]
    url = str(pin.get("url") or "")
    sha = str(pin.get("sha256") or "")
    filename = str(pin.get("filename") or "")
    version = str(pin["version"])
    if not url or not sha or not filename:
        raise PinError(f"pin for {cli} has no url, sha256 and filename yet")
    if not url.startswith("https://"):
        raise PinError(f"pin for {cli} must use an https URL")
    if "/" in filename or filename in (".", ".."):
        raise PinError(f"pin for {cli} has an unsafe filename")
    dest: Path = config.CLI_DIR / cli / version / filename
    if dest.is_file():
        if _sha256(dest) == sha:
            return dest
        dest.chmod(0o644)
        dest.unlink()
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=f".{filename}.", suffix=".part")
    tmp = Path(tmp_name)
    try:
        digest = hashlib.sha256()
        with (
            os.fdopen(fd, "wb") as out,
            httpx.Client(
                transport=transport, timeout=_DOWNLOAD_TIMEOUT_S, follow_redirects=True
            ) as client,
            client.stream("GET", url) as response,
        ):
            response.raise_for_status()
            for chunk in response.iter_bytes():
                digest.update(chunk)
                out.write(chunk)
        if digest.hexdigest() != sha:
            raise PinError(f"sha256 mismatch for {cli} {version}; download deleted")
        tmp.chmod(0o555)
        os.replace(tmp, dest)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
        raise
    return dest
