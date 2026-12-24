import signal
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tryout import cli, config
from tryout.cli import app
from tryout.env import build
from tryout.sandbox import workspace

SUBCOMMANDS = (
    "mine",
    "build",
    "validate",
    "freeze",
    "run",
    "grade",
    "report",
    "status",
    "doctor",
    "secrets",
    "spike",
)

runner = CliRunner()


def test_help_lists_commands() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0, result.output
    for name in SUBCOMMANDS:
        assert name in result.output, name


def test_unimplemented_command_exits_2() -> None:
    result = runner.invoke(app, ["freeze"])
    assert result.exit_code == 2
    assert "not implemented yet" in result.output


RECIPES = Path(__file__).resolve().parents[2]
SHA_A, SHA_B = "a" * 40, "b" * 40


@pytest.fixture
def built(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The commits whose dependency image the command asks for; nothing is built."""
    commits: list[str] = []

    def build_deps(recipe: object, sha: str) -> str:
        commits.append(sha)
        return f"tryout/deps-click:{sha[:12]}"

    monkeypatch.setattr(config, "REPO_ROOT", RECIPES)
    monkeypatch.setattr(workspace, "mirror", lambda repo: Path())
    monkeypatch.setattr(build, "build_base", lambda recipe: "tryout/base-click:x")
    monkeypatch.setattr(build, "build_deps", build_deps)
    monkeypatch.setattr(build, "image_digest", lambda ref: "sha256:1")
    return commits


def test_build_one_commit(built: list[str]) -> None:
    result = runner.invoke(app, ["build", "--repo", "click", "--commit", SHA_A])
    assert result.exit_code == 0, result.output
    assert built == [SHA_A]
    assert "tryout/base-click:x" in result.output
    assert f"tryout/deps-click:{SHA_A[:12]} sha256:1" in result.output


def test_build_without_a_commit_covers_each_task_once(
    built: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(build, "task_commits", lambda slug: [SHA_A, SHA_B])
    result = runner.invoke(app, ["build", "--repo", "click"])
    assert result.exit_code == 0, result.output
    assert built == [SHA_A, SHA_B]


def test_a_failed_build_exits_1(built: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(recipe: object, sha: str) -> str:
        raise build.BuildCheckError("target_not_installed", "found click")

    monkeypatch.setattr(build, "build_deps", fail)
    result = runner.invoke(app, ["build", "--repo", "click", "--commit", SHA_A])
    assert result.exit_code == 1
    assert "target_not_installed: found click" in result.output


def test_a_hang_up_that_is_ignored_stays_ignored() -> None:
    """As under nohup: closing the window does not end the run."""
    hup = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    term = signal.getsignal(signal.SIGTERM)
    try:
        with cli._ending_as_on_ctrl_c():
            assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, hup)
        signal.signal(signal.SIGTERM, term)
