"""Run a repo's tests in a container that is offline and as locked down as the agent's."""

from __future__ import annotations

import contextlib
import secrets
import shlex
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, ClassVar

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import ParseError

from tryout import config
from tryout.env.junit import Outcome, parse_junit
from tryout.env.recipe import Recipe
from tryout.sandbox import collect, docker
from tryout.sandbox.container import HARDENING, HOME, NO_IPV6, WORKSPACE

JUNIT = "/tmp/junit.xml"  # noqa: S108 (a tmpfs inside the container)
TAIL_BYTES = 16 * 1024
_CHUNK = 1 << 16


class PatchError(RuntimeError):
    """A patch does not apply to the workspace; no test ran."""


@dataclass(frozen=True)
class TestRun:
    __test__: ClassVar[bool] = False  # not a test class, whatever pytest makes of its name

    outcomes: dict[str, Outcome]
    exit_code: int | None  # None when the run was cut
    seconds: float  # the test command alone
    collection_error: bool  # no usable result: the tests did not load, or none ran
    timed_out: bool
    output_tail: str


def _apply(container: str, patch: str) -> None:
    argv = [*docker.EXEC_AS_AGENT, "-i", "-w", WORKSPACE, container]
    try:
        docker.run([*argv, "git", "apply", "--binary", "-"], input=patch.encode())
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or b"").decode("utf-8", "replace").strip()
        raise PatchError(f"git apply: {detail}") from None


def _execute(container: str, command: str, timeout_s: int) -> tuple[int | None, float, str]:
    """The exit code (None if cut), the seconds and the end of the output of ``command``."""
    proc = subprocess.Popen(
        ["docker", *docker.EXEC_AS_AGENT, "-w", WORKSPACE, container, "bash", "-c", command],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    assert proc.stdout is not None
    source: BinaryIO = proc.stdout  # type: ignore[assignment]
    tail = bytearray()

    def pump() -> None:
        while chunk := source.read1(_CHUNK):  # type: ignore[attr-defined]
            tail.extend(chunk)
            del tail[:-TAIL_BYTES]

    reader = threading.Thread(target=pump, daemon=True)
    started = time.monotonic()
    reader.start()
    code: int | None
    try:
        code = proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        # Only the docker client: the caller removes the container, and the tests with it.
        proc.kill()
        proc.wait()
        code = None
    seconds = time.monotonic() - started
    reader.join(timeout=10)
    return code, seconds, bytes(tail).decode("utf-8", "replace")


def _read_junit(container: str) -> dict[str, Outcome]:
    """The outcomes, or none if the tests left no JUnit file that can be read."""
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "junit.xml"
        try:
            collect.stream_to_file(
                ["docker", *docker.EXEC_AS_AGENT, container, "cat", JUNIT],
                dest,
                max_bytes=config.MAX_JUNIT_BYTES,
                timeout_s=config.DOCKER_TIMEOUT_S,
            )
            return parse_junit(dest.read_bytes())
        except collect.CollectError:
            state = docker.run(["inspect", "--format", "{{.State.Running}}", container])
            if state.stdout.strip() != b"true":
                raise RuntimeError(f"the test container {container} stopped by itself") from None
        except (ParseError, DefusedXmlException):
            pass
    return {}


def run_tests(
    image: str,
    volume: str,
    recipe: Recipe,
    tests: list[str],
    timeout_s: int,
    patches: list[str],
) -> TestRun:
    """Apply ``patches`` (their text, in order; an empty one is skipped) to the workspace in
    ``volume``, then run ``tests``, or the whole suite if there are none.

    The patches stay applied. Raises PatchError if one does not apply.
    """
    name = "tests-" + secrets.token_hex(6)
    env_args: list[str] = []
    for key, value in {**recipe.env, "HOME": HOME}.items():
        env_args += ["-e", f"{key}={value}"]
    command = recipe.test_cmd.replace("{junit}", JUNIT).replace("{tests}", shlex.join(tests))
    try:
        docker.run(
            [
                "run",
                "-d",
                "--name",
                name,
                "--label",
                f"tryout.run={name}",
                *HARDENING,
                *NO_IPV6,
                "--network",
                "none",
                *env_args,
                "-v",
                f"{volume}:{WORKSPACE}",
                "-w",
                "/",
                image,
                "sleep",
                "infinity",
            ]
        )
        for patch in patches:
            if patch:
                _apply(name, patch)
        code, seconds, tail = _execute(name, command, timeout_s)
        outcomes = _read_junit(name) if code is not None else {}
    finally:
        with contextlib.suppress(subprocess.SubprocessError, OSError):
            docker.run(["rm", "-f", name], check=False)
    return TestRun(
        outcomes=outcomes,
        exit_code=code,
        seconds=seconds,
        # pytest: 2 is an interrupted run (a test file that does not load), 4 a usage error.
        collection_error=code is not None and (code in (2, 4) or not outcomes),
        timed_out=code is None,
        output_tail=tail,
    )
