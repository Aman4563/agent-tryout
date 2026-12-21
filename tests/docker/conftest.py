"""Shared Docker fixtures: the toy image, a toy mirror and sandboxes on the toy repo."""

from __future__ import annotations

import secrets
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from tryout import config
from tryout.sandbox import docker, toy
from tryout.sandbox.container import AgentSandbox
from tryout.sandbox.workspace import populate

SandboxFactory = Callable[..., AgentSandbox]


@pytest.fixture(scope="session")
def toy_image() -> str:
    return toy.toy_image()


@pytest.fixture
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "cache"
    for name, sub in (("CACHE", ""), ("STAGING", "staging"), ("MIRRORS", "mirrors")):
        monkeypatch.setattr(config, name, root / sub if sub else root)
    return root


@pytest.fixture
def toy_sha(cache: Path, tmp_path: Path) -> str:
    return toy.toy_mirror(tmp_path / "toy-src")


@pytest.fixture
def fake_cli(tmp_path: Path) -> Path:
    cli = tmp_path / "fakecli"
    cli.write_text("#!/bin/sh\necho fake\n")
    cli.chmod(0o555)
    return cli


@pytest.fixture
def make_sandbox(toy_image: str, toy_sha: str, fake_cli: Path) -> Iterator[SandboxFactory]:
    made: list[AgentSandbox] = []

    def factory(**overrides: object) -> AgentSandbox:
        run_id = "test-" + secrets.token_hex(4)
        volume = f"tryout-ws-{run_id}"
        docker.volume_create(volume, labels={"tryout.run": run_id})
        populate(volume, toy.TOY_REPO, toy_sha, [], toy_image, {})
        fields: dict[str, object] = {
            "run_id": run_id,
            "image": toy_image,
            "cli_path": fake_cli,
            "cli_mount": "/opt/cli/fakecli",
            "volume": volume,
            "allow": frozenset({"example.com"}),
            "egress_mode": "enforce",
            "egress": "connect",
            "env": {},
            "secret_env": {},
        }
        fields.update(overrides)
        box = AgentSandbox(**fields)  # type: ignore[arg-type]
        made.append(box)
        box.start()
        return box

    yield factory
    for box in made:
        box.stop()
        docker.rm_by_label(box.run_id)
