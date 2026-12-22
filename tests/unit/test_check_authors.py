"""The commit-identity check, run against hermetic temp repos."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.unit.gitutil import git_env

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_authors.py"
OWNER = ("Aman4563", "amanyadavmhow2@gmail.com")
NOREPLY = ("Aman4563", "141989801+Aman4563@users.noreply.github.com")
GITHUB = ("GitHub", "noreply@github.com")
BANNED = "eth" + "ara"


def _commit(
    repo: Path,
    message: str,
    author: tuple[str, str] = OWNER,
    committer: tuple[str, str] = OWNER,
) -> None:
    env = git_env()
    env.update(
        {
            "GIT_AUTHOR_NAME": author[0],
            "GIT_AUTHOR_EMAIL": author[1],
            "GIT_COMMITTER_NAME": committer[0],
            "GIT_COMMITTER_EMAIL": committer[1],
        }
    )
    (repo / "f.txt").write_text(message)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=env)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "--no-gpg-sign", "-m", message],
        check=True,
        env=env,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True, env=git_env())
    return root


def _check(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in git_env().items() if not k.startswith(("GIT_AUTHOR", "GIT_COMMITTER"))}
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args], cwd=repo, env=env, capture_output=True, text=True
    )


def test_owner_commits_pass(repo: Path) -> None:
    _commit(repo, "First")
    _commit(repo, "Second", author=NOREPLY, committer=NOREPLY)
    _commit(repo, "Merged on GitHub", author=NOREPLY, committer=GITHUB)
    result = _check(repo)
    assert result.returncode == 0, result.stdout + result.stderr


def test_foreign_author_email_fails(repo: Path) -> None:
    _commit(repo, "First")
    _commit(repo, "Second", author=("Someone", "someone@example.com"))
    result = _check(repo)
    assert result.returncode == 1
    assert "author email" in result.stdout and "someone@example.com" in result.stdout


def test_foreign_committer_email_fails(repo: Path) -> None:
    _commit(repo, "First", committer=("Someone", "someone@example.com"))
    assert _check(repo).returncode == 1


def test_github_noreply_is_allowed_only_as_committer(repo: Path) -> None:
    _commit(repo, "First", author=GITHUB, committer=GITHUB)
    result = _check(repo)
    assert result.returncode == 1 and "author email" in result.stdout


@pytest.mark.parametrize(
    ("message", "author", "committer"),
    [
        (f"Fix the {BANNED.upper()} thing", OWNER, OWNER),
        (f"Fix\n\nCo-authored-by: X <x@{BANNED}.ai>", OWNER, OWNER),
        ("Fix", ("Aman Yadav " + BANNED.title(), OWNER[1]), OWNER),
        ("Fix", OWNER, (f"{BANNED}-bot", OWNER[1])),
    ],
)
def test_banned_word_anywhere_fails(
    repo: Path, message: str, author: tuple[str, str], committer: tuple[str, str]
) -> None:
    _commit(repo, "First")
    _commit(repo, message, author=author, committer=committer)
    result = _check(repo)
    assert result.returncode == 1, result.stdout
    assert "banned word" in result.stdout


def test_git_log_failure_exits_2(tmp_path: Path) -> None:
    not_a_repo = tmp_path / "plain"
    not_a_repo.mkdir()
    result = _check(not_a_repo)
    assert result.returncode == 2 and "git log failed" in result.stderr


def test_bad_revision_exits_2(repo: Path) -> None:
    _commit(repo, "First")
    assert _check(repo, "no-such-ref").returncode == 2


def test_empty_history_exits_2(repo: Path) -> None:
    assert _check(repo).returncode == 2


def test_this_repository_passes() -> None:
    root = SCRIPT.parents[1]
    if not (root / ".git").exists():
        pytest.skip("not a git checkout")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    # A pull-request checkout sits on GitHub's synthetic merge commit; check the PR head.
    second = subprocess.run(
        ["git", "rev-parse", "--verify", "-q", "HEAD^2"], cwd=root, env=env, capture_output=True
    )
    revision = "HEAD^2" if second.returncode == 0 else "HEAD"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), revision], cwd=root, env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout + result.stderr
