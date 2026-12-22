"""Sign a CLI in inside a throwaway container and move its credential into the Keychain.

The owner signs in interactively; the credential file is then read by a separate
``--network none`` container, captured (never printed) and stored. The volume is removed.
"""

from __future__ import annotations

import secrets
from pathlib import Path, PurePosixPath

from tryout.sandbox import docker
from tryout.secrets import keychain

# The agent base image (docker/base.Dockerfile). The caller passes the built tag.
LOGIN_IMAGE = "tryout/agent-base:latest"
HOME = "/home/agent"
LOGIN_TIMEOUT_S = 3600.0  # the owner signs in by hand


class LoginError(RuntimeError):
    """Sign-in finished without a credential file."""


def _safe_rel(cred_rel: str) -> PurePosixPath:
    rel = PurePosixPath(cred_rel)
    if not cred_rel or rel.is_absolute() or ".." in rel.parts or rel == PurePosixPath("."):
        raise ValueError(f"credential path must stay inside HOME: {cred_rel!r}")
    return rel


def login(
    cli: str,
    cli_path: Path,
    cred_rel: str,
    keychain_name: str,
    login_argv: list[str],
    publish_port: int | None,
    *,
    image: str = LOGIN_IMAGE,
) -> int:
    rel = _safe_rel(cred_rel)
    volume = f"tryout-login-{cli}-{secrets.token_hex(4)}"
    docker.run(["volume", "create", "--label", f"tryout.login={cli}", volume])
    try:
        interactive = [
            "run",
            "--rm",
            "-it",
            "--network",
            "bridge",
            "--user",
            "1000:1000",
            "-e",
            f"HOME={HOME}",
            "-v",
            f"{volume}:{HOME}",
            "-v",
            f"{cli_path.resolve()}:/opt/cli/{cli_path.name}:ro",
        ]
        if publish_port is not None:
            interactive += ["-p", f"127.0.0.1:{publish_port}:{publish_port}"]
        docker.run(
            [*interactive, image, *login_argv],
            check=False,
            capture=False,
            timeout=LOGIN_TIMEOUT_S,
        )
        read = docker.run(
            [
                "run",
                "--rm",
                "--network",
                "none",
                "--read-only",
                "--cap-drop",
                "ALL",
                "--user",
                "1000:1000",
                "-v",
                f"{volume}:{HOME}:ro",
                image,
                "cat",
                f"{HOME}/{rel}",
            ],
            check=False,
        )
        if read.returncode != 0 or not read.stdout:
            raise LoginError(f"no credential at ~/{rel} after sign-in")
        keychain.put(keychain_name, read.stdout)
        return len(read.stdout)
    finally:
        docker.run(["volume", "rm", "-f", volume], check=False)
