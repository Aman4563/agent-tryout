"""Run a repo's tests in a container that is offline and as locked down as the agent's.

Known limit: the code under test runs in the same process as the tests and as the same user. It
can write a complete JUnit file itself and end the process with code 0, and that run looks like
any other. Whoever judges a run must ask for exact test ids and refuse edits to the files that
steer the tests (the recipe's ``tamper_globs``); this module cannot tell.
"""

from __future__ import annotations

import re
import secrets
import shlex
import subprocess
import tempfile
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, ClassVar, Literal

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import ParseError

from tryout import config
from tryout.env.junit import Outcome, UnnamedCaseError, read_report
from tryout.env.recipe import Recipe
from tryout.sandbox import collect, docker, leftovers
from tryout.sandbox.container import HARDENING, HOME, NO_IPV6, WORKSPACE

JUNIT = "/tmp/junit.xml"  # noqa: S108 (a tmpfs inside the container)
TAIL_BYTES = 16 * 1024
_CHUNK = 1 << 16
# pytest's last line. Programs can print more after it, or lines that look like it.
_SUMMARY = re.compile(
    rb"^(?:=+ )?\d+ [a-z]+(?: [a-z]+)*(?:, \d+ [a-z]+(?: [a-z]+)*)* in \d+\.\d+s\b"
)
_MAX_LINE = 4096
_MAX_SUMMARIES = 100
# A .gitattributes in the workspace could change what git writes: line ends, encodings. The diffs
# are made without attributes, so they are applied without them; this file outranks all others.
_APPLY = """
attributes='* !text !eol !crlf !ident !filter !working-tree-encoding'
mkdir -p .git/info && echo "$attributes" > .git/info/attributes || exit 125
exec git apply --binary -
"""


Unusable = Literal[
    "timed_out",
    "exit_code",  # anything but 0 (all passed) and 1 (some failed)
    "no_junit",
    "unreadable_junit",  # too large, not XML, or with a document type declaration
    "unnamed_case",
    "no_cases",
    "code_and_outcomes_disagree",  # 0 with a failure or an error, 1 without one
]


class PatchError(RuntimeError):
    """Patch ``number`` (from 1, in the order given) does not apply; no test ran."""

    def __init__(self, number: int, count: int, detail: str) -> None:
        super().__init__(f"patch {number} of {count} does not apply: {detail}")
        self.number = number


@dataclass(frozen=True)
class TestRun:
    """What the tests said, and whether that can be used.

    A test that is missing from ``outcomes`` never counts as passed: a run can end early, with
    code 0 and only passes in its file, and nothing here shows it.
    """

    __test__: ClassVar[bool] = False  # not a test class, whatever pytest makes of its name

    outcomes: dict[str, Outcome]
    exit_code: int | None  # None when the run was cut
    seconds: float  # the test command alone
    collection_error: bool  # the run ended but cannot be used; ``unusable`` says why
    timed_out: bool
    output_tail: str  # standard output and error together
    unusable: Unusable | None  # None: usable. Otherwise ``outcomes`` is no result
    left_behind: str | None  # the test container, if it could not be removed
    # Every line anywhere in the output that reads like pytest's last one, up to a limit.
    summaries: tuple[str, ...] = ()
    summaries_capped: bool = False  # more summary-like lines than were kept: see report_problem
    marks: Counter[str] = field(default_factory=Counter)  # see junit.read_report


def _require_running(container: str) -> None:
    state = docker.run(["inspect", "--format", "{{.State.Running}}", container], check=False)
    if state.stdout.strip() != b"true":
        raise RuntimeError(f"the test container {container} stopped by itself")


def _apply(container: str, patch: str, number: int, count: int) -> None:
    argv = [*docker.EXEC_AS_AGENT, "-i", "-w", WORKSPACE, container, "sh", "-c", _APPLY]
    data = patch.encode("utf-8", "surrogateescape")  # the way a diff's other bytes are read
    try:
        docker.run(argv, input=data)
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or b"").decode("utf-8", "replace").strip()
        _require_running(container)
        if error.returncode not in (1, 128):  # git's own codes
            raise RuntimeError(f"git apply ended with {error.returncode}: {detail}") from None
        raise PatchError(number, count, detail) from None


def _execute(
    container: str, command: str, timeout_s: int, tail_bytes: int
) -> tuple[int | None, float, str, tuple[str, ...], bool]:
    """The exit code (None if cut) and the seconds of ``command``, of its output the end and the
    lines that read like pytest's last one, and whether more such lines than were kept went by."""
    proc = subprocess.Popen(
        ["docker", *docker.EXEC_AS_AGENT, "-w", WORKSPACE, container, "bash", "-c", command],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    assert proc.stdout is not None
    source: BinaryIO = proc.stdout  # type: ignore[assignment]
    tail = bytearray()
    summaries: list[str] = []
    capped = False

    def keep_summary(line: bytes) -> None:
        nonlocal capped
        if _SUMMARY.match(line):
            if len(summaries) < _MAX_SUMMARIES:
                summaries.append(line.decode("utf-8", "replace").rstrip())
            else:
                capped = True

    def pump() -> None:
        line = b""  # the start of the line that is being read
        while chunk := source.read1(_CHUNK):  # type: ignore[attr-defined]
            tail.extend(chunk)
            del tail[:-tail_bytes]
            first, *others = chunk.split(b"\n")
            line = (line + first)[:_MAX_LINE]
            for other in others:
                keep_summary(line)
                line = other[:_MAX_LINE]
        keep_summary(line)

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
    return code, seconds, bytes(tail).decode("utf-8", "replace"), tuple(summaries), capped


def read_junit(container: str) -> tuple[dict[str, Outcome], Counter[str], Unusable | None]:
    """The outcomes and the report's counts, or none and the reason."""
    nothing: Counter[str] = Counter()
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "junit.xml"
        try:
            collect.stream_to_file(
                ["docker", *docker.EXEC_AS_AGENT, container, "cat", JUNIT],
                dest,
                max_bytes=config.MAX_JUNIT_BYTES,
                timeout_s=config.DOCKER_TIMEOUT_S,
                keep_partial=True,
            )
            outcomes, marks = read_report(dest.read_bytes())
        except collect.OutputCapped:
            return {}, nothing, "unreadable_junit"
        except collect.CollectError:
            _require_running(container)
            return {}, nothing, "no_junit"
        except UnnamedCaseError:
            return {}, nothing, "unnamed_case"
        except (ParseError, DefusedXmlException):
            return {}, nothing, "unreadable_junit"
    return outcomes, marks, None if outcomes else "no_cases"


def judge(
    code: int | None, outcomes: dict[str, Outcome], unread: Unusable | None
) -> Unusable | None:
    if code is None:
        return "timed_out"
    if code not in (0, 1):
        return "exit_code"
    if unread is not None:
        return unread
    failed = any(outcome in ("failed", "error") for outcome in outcomes.values())
    return None if failed == (code == 1) else "code_and_outcomes_disagree"


def _remove(container: str) -> bool:
    try:
        removed = docker.run(["rm", "-f", container], check=False).returncode == 0
    except (subprocess.SubprocessError, OSError):
        return False
    if removed:
        leftovers.forget(container)
    return removed


def test_command(recipe: Recipe, tests: list[str]) -> str:
    """The recipe's test command for ``tests``, with its JUnit file at ``JUNIT``."""
    return recipe.test_cmd.replace("{junit}", JUNIT).replace("{tests}", shlex.join(tests))


def _start(name: str, image: str, recipe: Recipe, mount: str) -> None:
    env_args: list[str] = []
    for key, value in {**recipe.env, "HOME": HOME}.items():
        env_args += ["-e", f"{key}={value}"]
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
            mount,
            "-w",
            "/",
            image,
            "sleep",
            "infinity",
        ]
    )


def apply_patches(image: str, volume: str, recipe: Recipe, patches: list[str]) -> None:
    """Apply ``patches`` to the workspace in ``volume``, in a container of its own that is gone
    afterwards. Raises PatchError if one does not apply."""
    name = "apply-" + secrets.token_hex(6)
    with leftovers.held(name):
        try:
            _start(name, image, recipe, f"{volume}:{WORKSPACE}")
            for number, patch in enumerate(patches, start=1):
                if patch:
                    _apply(name, patch, number, len(patches))
        except BaseException as error:
            if not _remove(name):
                error.add_note(f"the container {name} could not be removed")
            raise
        if not _remove(name):
            raise RuntimeError(f"the container {name} could not be removed")


def run_tests(
    image: str,
    volume: str,
    recipe: Recipe,
    tests: list[str],
    timeout_s: int,
    patches: list[str],
    tail_bytes: int = TAIL_BYTES,
    *,
    read_only: bool = False,
) -> TestRun:
    """Apply ``patches`` (their text, in order; an empty one is skipped) to the workspace in
    ``volume``, then run ``tests``, or the whole suite if there are none. The last
    ``tail_bytes`` of the output are kept. With ``read_only`` nothing in the container can change
    the workspace, and there can be no patches: see ``apply_patches``.

    The patches stay applied. Raises PatchError if one does not apply. A test id that is missing
    from the outcomes is never a pass, see TestRun.
    """
    if read_only and any(patches):
        raise ValueError("a read-only workspace takes no patches")
    name = "tests-" + secrets.token_hex(6)
    command = test_command(recipe, tests)
    marks: Counter[str] = Counter()
    with leftovers.held(name):
        try:
            _start(name, image, recipe, f"{volume}:{WORKSPACE}" + (":ro" if read_only else ""))
            for number, patch in enumerate(patches, start=1):
                if patch:
                    _apply(name, patch, number, len(patches))
            code, seconds, tail, summaries, capped = _execute(name, command, timeout_s, tail_bytes)
            outcomes: dict[str, Outcome] = {}
            unread: Unusable | None = None
            if code is not None:
                outcomes, marks, unread = read_junit(name)
        except BaseException as error:
            if not _remove(name):
                error.add_note(f"the container {name} could not be removed")
            raise
        removed = _remove(name)
    unusable = judge(code, outcomes, unread)
    return TestRun(
        outcomes=outcomes,
        exit_code=code,
        seconds=seconds,
        collection_error=unusable not in (None, "timed_out"),
        timed_out=code is None,
        output_tail=tail,
        unusable=unusable,
        left_behind=None if removed else name,
        summaries=summaries,
        summaries_capped=capped,
        marks=marks,
    )
