"""The test container without Docker: its flags and the reading of its result."""

import io
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.unit.prs import recipe
from tryout.env import testrun
from tryout.sandbox import collect, container, docker

ONE = b'<testsuites><testsuite><testcase classname="t" name="a"/></testsuite></testsuites>'
NONE = b"<testsuites><testsuite/></testsuites>"


class FakeExec:
    def __init__(self, code: int | None, output: bytes) -> None:
        self.stdout = io.BytesIO(output)
        self.code = code
        self.killed = False

    def wait(self, timeout: float | None = None) -> int:
        if self.code is None and not self.killed:
            raise subprocess.TimeoutExpired("docker", timeout or 0)
        return self.code if self.code is not None else -9

    def kill(self) -> None:
        self.killed = True


class Harness:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[tuple[list[str], bytes | None]] = []
        self.command: list[str] = []
        self.code: int | None = 0
        self.output = b"out"
        self.xml: bytes | None = ONE
        self.running = b"true\n"
        self.failing_apply = False
        monkeypatch.setattr(docker, "run", self._run)
        monkeypatch.setattr(collect, "stream_to_file", self._stream)
        monkeypatch.setattr(testrun.subprocess, "Popen", self._popen)

    def _run(self, args: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
        self.calls.append((args, kw.get("input")))
        if "apply" in args and self.failing_apply:
            raise subprocess.CalledProcessError(1, args, stderr=b"does not apply")
        out = self.running if args[0] == "inspect" else b""
        return subprocess.CompletedProcess(args, 0, out, b"")

    def _popen(self, argv: list[str], **kw: Any) -> FakeExec:
        self.command = argv
        return FakeExec(self.code, self.output)

    def _stream(self, argv: list[str], dest: Path, **kw: Any) -> Path:
        if self.xml is None:
            raise collect.CollectError("exit 1: no such file")
        dest.write_bytes(self.xml)
        return dest

    def go(self, **changes: Any) -> testrun.TestRun:
        values: dict[str, Any] = {
            "image": "img", "volume": "vol", "recipe": recipe(env={"PYTHONPATH": "/workspace/src"}),
            "tests": [], "timeout_s": 5, "patches": [],
        }  # fmt: skip
        return testrun.run_tests(**{**values, **changes})


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> Harness:
    return Harness(monkeypatch)


def test_the_container_is_offline_and_hardened_like_the_agents(harness: Harness) -> None:
    result = harness.go()
    assert (result.outcomes, result.exit_code) == ({"t::a": "passed"}, 0)
    assert not result.collection_error and not result.timed_out
    argv = harness.calls[0][0]
    assert argv[:2] == ["run", "-d"]
    assert argv[argv.index("--network") + 1] == "none"
    assert argv.count("--network") == 1
    joined = "\0".join(argv)
    assert "\0".join(container.HARDENING) in joined
    assert "\0".join(container.NO_IPV6) in joined
    assert "PYTHONPATH=/workspace/src" in argv and "HOME=/home/agent" in argv
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "-v"] == ["vol:/workspace"]
    name = argv[argv.index("--name") + 1]
    assert harness.calls[-1][0] == ["rm", "-f", name]
    assert harness.command[:4] == ["docker", *docker.EXEC_AS_AGENT]


def test_patches_go_in_order_through_stdin_and_empty_ones_are_skipped(harness: Harness) -> None:
    harness.go(patches=["first", "", "caf\u00e9"])
    applied = [(args, data) for args, data in harness.calls if "apply" in args]
    assert [data for _, data in applied] == [b"first", "caf\u00e9".encode()]
    for args, _ in applied:
        assert args[-3:] == ["apply", "--binary", "-"]
        assert args[:3] == docker.EXEC_AS_AGENT and "-i" in args


def test_a_patch_that_does_not_apply_is_an_error_and_the_container_goes(harness: Harness) -> None:
    harness.failing_apply = True
    with pytest.raises(testrun.PatchError, match="does not apply"):
        harness.go(patches=["x"])
    assert harness.command == [], "no test ran"
    assert harness.calls[-1][0][:2] == ["rm", "-f"]


def test_test_names_are_quoted(harness: Harness) -> None:
    harness.go(tests=["tests/test_a.py::test_x[a b;$(id)]", "tests/{junit}.py"])
    assert harness.command[-1] == (
        "pytest --junitxml=/tmp/junit.xml 'tests/test_a.py::test_x[a b;$(id)]' 'tests/{junit}.py'"
    )


@pytest.mark.parametrize(
    ("code", "xml", "broken"),
    [
        (0, ONE, False),
        (1, ONE, False),
        (2, ONE, True),
        (4, NONE, True),
        (5, NONE, True),
        (0, NONE, True),
        (137, None, True),
        (1, b"<testsuites", True),
        (1, b"<!DOCTYPE t><testsuites/>", True),
    ],
)
def test_collection_error(harness: Harness, code: int, xml: bytes | None, broken: bool) -> None:
    harness.code, harness.xml = code, xml
    result = harness.go()
    assert result.collection_error is broken
    assert result.exit_code == code


def test_a_run_over_time_is_cut(harness: Harness) -> None:
    harness.code = None
    result = harness.go()
    assert result.timed_out and result.exit_code is None
    assert result.outcomes == {} and not result.collection_error
    assert harness.calls[-1][0][:2] == ["rm", "-f"]


def test_only_the_end_of_the_output_is_kept(harness: Harness) -> None:
    harness.output = b"start" + b"x" * 1_000_000 + b"\xffend"
    tail = harness.go().output_tail
    assert tail.endswith("\ufffdend") and "start" not in tail
    assert len(tail) <= testrun.TAIL_BYTES


def test_a_container_that_died_is_no_test_result(harness: Harness) -> None:
    harness.xml, harness.running = None, b"false\n"
    with pytest.raises(RuntimeError, match="container"):
        harness.go()
