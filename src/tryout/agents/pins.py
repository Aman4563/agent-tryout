"""Download a pinned build and verify its sha256 before it is ever mounted."""

from __future__ import annotations

import hashlib
import os
import shutil
import tarfile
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


def _download(url: str, dest: Path, transport: httpx.BaseTransport | None) -> None:
    with (
        open(dest, "wb") as out,
        httpx.Client(
            transport=transport, timeout=_DOWNLOAD_TIMEOUT_S, follow_redirects=True
        ) as client,
        client.stream("GET", url) as response,
    ):
        response.raise_for_status()
        for chunk in response.iter_bytes():
            out.write(chunk)


def _take_out(archive: Path, member: str, dest: Path) -> None:
    """Write the one regular file ``member`` of a .tar.gz to ``dest``."""
    with tarfile.open(archive, "r:gz") as tar:
        found = {info.name: info for info in tar.getmembers() if info.isreg()}
        source = tar.extractfile(found[member]) if member in found else None
        if source is None:
            raise PinError(f"the archive holds no file {member!r}")
        with open(dest, "wb") as out:
            shutil.copyfileobj(source, out)


def fetch(cli: str, *, transport: httpx.BaseTransport | None = None) -> Path:
    """Return ``CLI_DIR/<cli>/<version>/<filename>``, downloading it if needed.

    A pin with a ``member`` names one file of a .tar.gz. The download's sha256 is checked before
    anything else is done with it, and the sha256 of the file itself on every call; a mismatch
    deletes the file and raises PinError.
    """
    pins = load_pins()
    if cli not in pins:
        raise PinError(f"no pin for {cli!r}")
    pin = pins[cli]
    url = str(pin.get("url") or "")
    sha = str(pin.get("sha256") or "")
    filename = str(pin.get("filename") or "")
    member = str(pin.get("member") or "")
    file_sha = str(pin.get("member_sha256") or "") if member else sha
    version = str(pin["version"])
    if not url or not sha or not filename:
        raise PinError(f"pin for {cli} has no url, sha256 and filename yet")
    if not file_sha:
        raise PinError(f"pin for {cli} has no sha256 for its member")
    if not url.startswith("https://"):
        raise PinError(f"pin for {cli} must use an https URL")
    if "/" in filename or filename in (".", ".."):
        raise PinError(f"pin for {cli} has an unsafe filename")
    dest: Path = config.CLI_DIR / cli / version / filename
    if dest.is_file():
        if _sha256(dest) == file_sha:
            return dest
        dest.chmod(0o644)
        dest.unlink()
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=f".{filename}.") as folder:
        got = Path(folder) / "download"
        _download(url, got, transport)
        if _sha256(got) != sha:
            raise PinError(f"sha256 mismatch for {cli} {version}; download deleted")
        if member:
            archive, got = got, Path(folder) / "member"
            _take_out(archive, member, got)
            if _sha256(got) != file_sha:
                raise PinError(f"sha256 mismatch for the file in {cli} {version}; deleted")
        got.chmod(0o555)
        os.replace(got, dest)
    return dest
