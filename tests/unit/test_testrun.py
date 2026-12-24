"""The test container without Docker: its flags and the reading of its result."""

import io
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.unit.prs import recipe
from tryout import config
from tryout.env import testrun
from tryout.sandbox import collect, container, docker, leftovers

ONE = b'<testsuites><testsuite><testcase classname="t" name="a"/></testsuite></testsuites>'
FAILED = ONE.replace(b"/></", b"><failure/></testcase></")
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
        self.apply_code = 0
        self.rm_code = 0
        self.stream: dict[str, Any] = {}
        self.capped = False
        self.popen: dict[str, Any] = {}
        self.held: list[bool] = []  # was the container's name locked when it came, or went?
        monkeypatch.setattr(docker, "run", self._run)
        monkeypatch.setattr(collect, "stream_to_file", self._stream)
        monkeypatch.setattr(testrun.subprocess, "Popen", self._popen)

    def _run(self, args: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
        self.calls.append((args, kw.get("input")))
        if args[0] in ("run", "rm"):
            name = args[args.index("--name") + 1] if args[0] == "run" else args[-1]
            lock = config.CACHE / "runs" / f"{name}.lock"
            self.held.append(lock.exists() and leftovers._locked(lock, 0) is None)
        if args[-1] == testrun._APPLY and self.apply_code and kw["input"] == b"bad":
            raise subprocess.CalledProcessError(self.apply_code, args, stderr=b"does not apply")
        if args[0] == "rm":
            return subprocess.CompletedProcess(args, self.rm_code, b"", b"")
        out = self.running if args[0] == "inspect" else b""
        return subprocess.CompletedProcess(args, 0, out, b"")

    def _popen(self, argv: list[str], **kw: Any) -> FakeExec:
        self.command, self.popen = argv, kw
        return FakeExec(self.code, self.output)

    def _stream(self, argv: list[str], dest: Path, **kw: Any) -> Path:
        self.stream = kw
        if self.capped:
            raise collect.OutputCapped("over", "stdout", 1)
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
def harness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Harness:
    monkeypatch.setattr(config, "CACHE", tmp_path / "cache")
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
    harness.go(patches=["first", "", "caf\u00e9", b"caf\xe9".decode("utf-8", "surrogateescape")])
    applied = [(args, data) for args, data in harness.calls if args[-1] == testrun._APPLY]
    assert [data for _, data in applied] == [b"first", "caf\u00e9".encode(), b"caf\xe9"]
    for args, _ in applied:
        assert args[-3:-1] == ["sh", "-c"]
        assert args[:3] == docker.EXEC_AS_AGENT and "-i" in args


def test_a_patch_that_does_not_apply_is_an_error_and_the_container_goes(harness: Harness) -> None:
    harness.apply_code = 1
    with pytest.raises(testrun.PatchError, match=r"patch 3 of 3.*does not apply") as caught:
        harness.go(patches=["good", "", "bad"])
    assert caught.value.number == 3
    assert harness.command == [], "no test ran"
    assert harness.calls[-1][0][:2] == ["rm", "-f"]


@pytest.mark.parametrize(("code", "running"), [(1, b"false\n"), (1, b""), (137, b"true\n")])
def test_a_dead_container_or_a_killed_git_is_no_patch_error(
    harness: Harness, code: int, running: bytes
) -> None:
    harness.apply_code, harness.running = code, running
    with pytest.raises(RuntimeError) as caught:
        harness.go(patches=["bad"])
    assert not isinstance(caught.value, testrun.PatchError)


def test_a_container_is_looked_for_at_the_next_start_until_it_is_gone(harness: Harness) -> None:
    """The computer can lose power while the tests run."""
    harness.go()
    testrun.apply_patches("img", "vol", recipe(), ["patch"])
    assert list((config.CACHE / "runs").iterdir()) == []
    assert all(harness.held) and len(harness.held) == 4, "for as long as it is there"
    harness.rm_code = 1
    name = harness.go().left_behind
    assert [path.name for path in (config.CACHE / "runs").iterdir()] == [f"{name}.lock"]


def test_a_container_that_cannot_be_removed_is_reported(harness: Harness) -> None:
    assert harness.go().left_behind is None
    harness.rm_code = 1
    name = harness.go().left_behind
    assert name is not None and name.startswith("tests-")
    harness.apply_code = 1
    with pytest.raises(testrun.PatchError) as caught:
        harness.go(patches=["bad"])
    assert "could not be removed" in "".join(caught.value.__notes__)


def test_the_junit_file_is_read_up_to_its_cap(harness: Harness) -> None:
    harness.go()
    assert harness.stream["max_bytes"] == config.MAX_JUNIT_BYTES == 16 * 1024 * 1024
    # Without it a file over the cap raises the same error as a missing one.
    assert harness.stream["keep_partial"] is True
    harness.capped = True
    assert harness.go().unusable == "unreadable_junit"


def test_the_output_holds_the_errors_too(harness: Harness) -> None:
    harness.go()
    assert harness.popen["stderr"] is subprocess.STDOUT


def test_test_names_are_quoted(harness: Harness) -> None:
    harness.go(tests=["tests/test_a.py::test_x[a b;$(id)]", "tests/{junit}.py"])
    assert harness.command[-1] == (
        "pytest --junitxml=/tmp/junit.xml 'tests/test_a.py::test_x[a b;$(id)]' 'tests/{junit}.py'"
    )


@pytest.mark.parametrize(
    ("code", "xml", "reason"),
    [
        (0, ONE, None),
        (1, FAILED, None),
        (2, ONE, "exit_code"),
        (3, FAILED, "exit_code"),
        (4, ONE, "exit_code"),
        (5, NONE, "exit_code"),
        (139, ONE, "exit_code"),
        (137, None, "exit_code"),
        (0, FAILED, "code_and_outcomes_disagree"),
        (0, ONE.replace(b"/></", b"><error/></testcase></"), "code_and_outcomes_disagree"),
        (1, ONE, "code_and_outcomes_disagree"),
        (0, NONE, "no_cases"),
        (1, NONE, "no_cases"),
        (0, ONE.replace(b' name="a"', b""), "unnamed_case"),
        (0, None, "no_junit"),
        (1, None, "no_junit"),
        (1, b"<testsuites", "unreadable_junit"),
        (1, b"<!DOCTYPE t><testsuites/>", "unreadable_junit"),
        (0, b'<?xml version="1.0" encoding="shift_jis"?>' + ONE, "unreadable_junit"),
        (0, b'<?xml version="1.0" encoding="nope"?>' + ONE, "unreadable_junit"),
    ],
)
def test_an_unusable_run_has_a_reason(
    harness: Harness, code: int, xml: bytes | None, reason: str | None
) -> None:
    harness.code, harness.xml = code, xml
    result = harness.go()
    assert result.unusable == reason
    assert result.collection_error is (reason is not None)
    assert result.exit_code == code


def test_a_run_over_time_is_cut(harness: Harness) -> None:
    harness.code = None
    result = harness.go()
    assert result.timed_out and result.exit_code is None
    assert result.outcomes == {} and not result.collection_error
    assert result.unusable == "timed_out"
    assert harness.calls[-1][0][:2] == ["rm", "-f"]


def test_only_the_end_of_the_output_is_kept(harness: Harness) -> None:
    harness.output = b"start" + b"x" * 1_000_000 + b"\xffend"
    tail = harness.go().output_tail
    assert tail.endswith("\ufffdend") and "start" not in tail
    assert len(tail) <= testrun.TAIL_BYTES


def test_pytests_last_line_is_found_anywhere_in_the_output(harness: Harness) -> None:
    end = b"==== 1 failed, 2 passed, 1 warning in 61.20s (0:01:01) ====\n"
    harness.output = b"x\n" + end + b"later\n" * 100_000 + b"3 passed in 0.03s"
    found = harness.go()
    assert found.summaries == (end.decode().strip(), "3 passed in 0.03s")
    assert "failed" not in found.output_tail
    assert found.marks == {"clean": 1}
    for other in (b"x 1 passed in 0.1s\n", b"5 passed\n", b"y" * 500_000 + b"1 passed in 0.1s"):
        harness.output = other
        assert harness.go().summaries == ()


def test_summary_like_lines_past_the_cap_are_flagged(harness: Harness) -> None:
    kept = [f"{i} failed in 0.1s".encode() for i in range(testrun._MAX_SUMMARIES)]
    harness.output = b"\n".join([*kept, b"3 passed in 0.03s"]) + b"\n"
    found = harness.go()
    assert len(found.summaries) == testrun._MAX_SUMMARIES
    assert found.summaries_capped and all("passed" not in line for line in found.summaries)
    # Within the cap nothing is flagged.
    harness.output = b"1 failed in 0.1s\n3 passed in 0.03s\n"
    kept_run = harness.go()
    assert not kept_run.summaries_capped and len(kept_run.summaries) == 2


def test_tests_on_a_read_only_workspace(harness: Harness) -> None:
    harness.go(read_only=True)
    argv = harness.calls[0][0]
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "-v"] == ["vol:/workspace:ro"]
    with pytest.raises(ValueError, match="read-only"):
        harness.go(read_only=True, patches=["x"])


def test_patches_are_applied_in_a_container_that_is_gone_before_the_tests(harness: Harness) -> None:
    testrun.apply_patches("img", "vol", recipe(), ["first", "", "second"])
    applied = [data for args, data in harness.calls if args[-1] == testrun._APPLY]
    assert applied == [b"first", b"second"] and harness.command == []
    assert harness.calls[0][0][:2] == ["run", "-d"] and harness.calls[-1][0][:2] == ["rm", "-f"]
    harness.rm_code = 1
    with pytest.raises(RuntimeError, match="could not be removed"):
        testrun.apply_patches("img", "vol", recipe(), [])


def test_a_container_that_died_is_no_test_result(harness: Harness) -> None:
    harness.xml, harness.running = None, b"false\n"
    with pytest.raises(RuntimeError, match="container"):
        harness.go()


def test_attributes_do_not_change_what_a_patch_writes(tmp_path: Path) -> None:
    """The script that applies a patch, on this machine's git."""
    git = ["git", "-c", "init.defaultBranch=main"]
    subprocess.run([*git, "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitattributes").write_text("* text eol=crlf working-tree-encoding=UTF-16\n")
    patch = (
        "diff --git a/x.py b/x.py\nnew file mode 100644\n--- /dev/null\n+++ b/x.py\n"
        "@@ -0,0 +1 @@\n+x = 1\n"
    )
    script = ["sh", "-c", testrun._APPLY]
    subprocess.run(script, cwd=tmp_path, input=patch.encode(), check=True)
    assert (tmp_path / "x.py").read_bytes() == b"x = 1\n"
