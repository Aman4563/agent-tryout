"""The environment builder without Docker: what it asks Docker for, and what it refuses."""

import contextlib
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.unit.gitutil import commit_all, git
from tests.unit.prs import recipe
from tryout import config
from tryout.env import build
from tryout.env.recipe import deps_key
from tryout.sandbox import docker
from tryout.sandbox.workspace import mirror

FILES = {"pyproject.toml": b"[project]\n", "uv.lock": b"version = 1\n"}


@pytest.fixture
def sha(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(config, "MIRRORS", tmp_path / "mirrors")
    root = tmp_path / "src"
    (root / "src/click").mkdir(parents=True)
    git(root, "init", "-q", "-b", "main")
    for name, data in FILES.items():
        (root / name).write_bytes(data)
    (root / "src/click/core.py").write_text("source\n")
    commit_all(root, "base")
    head = git(root, "rev-parse", "HEAD").strip()
    (root / "uv.lock").write_text("later\n")
    commit_all(root, "later")
    mirror("pallets/click", str(root))
    return head


class FakeDocker:
    """Records builds with their context; knows the images it built and their labels."""

    def __init__(self) -> None:
        self.images: dict[str, str] = {}  # tag -> label
        self.ids: dict[str, str] = {}
        self.builds: list[tuple[list[str], dict[str, bytes], float | None]] = []
        self.removed: list[str] = []
        self.fail: BaseException | None = None
        self.rm_code = 0

    def run(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        out = b""
        if args[0] == "build":
            context = Path(args[-1])
            files = {
                str(p.relative_to(context)): p.read_bytes()
                for p in context.rglob("*")
                if p.is_file()
            }
            self.builds.append((args, files, kwargs.get("timeout")))
            if self.fail:
                raise self.fail
            labels = [args[i + 1] for i, a in enumerate(args) if a == "--label"]
            tag = args[args.index("-t") + 1]
            self.images[tag] = "".join(label.partition("=")[2] for label in labels)
            self.ids[tag] = f"sha256:{len(self.builds)}"
        elif args[:2] == ["image", "inspect"]:
            if args[-1] not in self.images:
                return subprocess.CompletedProcess(args, 1, b"", b"no such image")
            about = self.ids if "{{.Id}}" in args else self.images
            out = about[args[-1]].encode()
        elif args[:2] == ["image", "rm"]:
            self.removed.append(args[-1])
            if self.rm_code:
                return subprocess.CompletedProcess(args, self.rm_code, b"", b"in use")
            self.images.pop(args[-1])
        return subprocess.CompletedProcess(args, 0, out, b"")


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    made = FakeDocker()
    monkeypatch.setattr(docker, "run", made.run)
    monkeypatch.setattr(build, "check_image", lambda ref, recipe: None)
    return made


def test_the_context_holds_only_the_dependency_files_of_the_commit(
    fake: FakeDocker, sha: str
) -> None:
    ours = recipe(install=["one", "two"])
    tag = build.build_deps(ours, sha)
    assert tag == f"tryout/deps-click:{deps_key(ours, FILES)}"
    argv, files, timeout = fake.builds[-1]
    assert files == FILES
    assert timeout == 1200
    assert "INSTALL=one\ntwo" in argv
    assert any(arg.startswith("BASE_IMAGE=tryout/base-click:") for arg in argv)


def test_the_tag_is_reused_until_a_dockerfile_changes(
    fake: FakeDocker, sha: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def deps_builds() -> int:
        return sum(argv[argv.index("-t") + 1] == tag for argv, _, _ in fake.builds)

    tag = build.build_deps(recipe(), sha)
    assert build.build_deps(recipe(), sha) == tag
    assert deps_builds() == 1
    for name in ("base.Dockerfile", "deps-python.Dockerfile"):
        (tmp_path / name).write_bytes((build.DOCKER_DIR / name).read_bytes())
    monkeypatch.setattr(build, "DOCKER_DIR", tmp_path)
    assert build.build_deps(recipe(), sha) == tag
    assert deps_builds() == 1
    for count, name in enumerate(("deps-python.Dockerfile", "base.Dockerfile"), start=2):
        with (tmp_path / name).open("a") as handle:
            handle.write("# changed\n")
        assert build.build_deps(recipe(), sha) == tag
        assert deps_builds() == count, name


def test_a_base_built_anew_under_its_tag_rebuilds_the_dependencies(
    fake: FakeDocker, sha: str
) -> None:
    tag = build.build_deps(recipe(), sha)
    base = build.build_base(recipe())
    del fake.images[base]  # removed by hand; the packages it installs are newer by now
    assert build.build_deps(recipe(), sha) == tag
    tags = [argv[argv.index("-t") + 1] for argv, _, _ in fake.builds]
    assert tags == [base, tag, base, tag]


def test_an_image_that_fails_a_check_is_not_kept(
    fake: FakeDocker, sha: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(ref: str, recipe: object) -> None:
        raise build.BuildCheckError("caches_deleted")

    monkeypatch.setattr(build, "check_image", refuse)
    with pytest.raises(build.BuildCheckError, match="caches_deleted"):
        build.build_deps(recipe(), sha)
    assert [ref.partition(":")[0] for ref in fake.removed] == ["tryout/deps-click"]
    fake.rm_code = 1
    with pytest.raises(build.BuildCheckError) as caught:
        build.build_deps(recipe(), sha)
    assert "could not be removed" in "".join(caught.value.__notes__)


def test_a_reused_image_is_checked_too(
    fake: FakeDocker, sha: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []
    monkeypatch.setattr(build, "check_image", lambda ref, recipe: seen.append(ref))
    tag = build.build_deps(recipe(), sha)
    build.build_deps(recipe(), sha)
    assert seen == [tag, tag]


def test_a_failed_build_says_why(fake: FakeDocker, sha: str) -> None:
    build.build_base(recipe())
    fake.fail = subprocess.CalledProcessError(1, ["docker"], stderr=b"no such version\n")
    with pytest.raises(build.BuildError, match="no such version"):
        build.build_deps(recipe(), sha)
    fake.fail = subprocess.TimeoutExpired(["docker"], 1200)
    with pytest.raises(build.BuildError, match="1200 s"):
        build.build_deps(recipe(), sha)


def test_a_commit_without_a_dependency_file_is_refused(fake: FakeDocker, sha: str) -> None:
    with pytest.raises(build.BuildError, match=r"poetry\.lock"):
        build.build_deps(recipe(deps_files=["pyproject.toml", "poetry.lock"]), sha)
    assert fake.builds == []


@pytest.mark.parametrize("commit", ["main", "--help", "abc123", "A" * 40, "a" * 40 + "\n"])
def test_only_a_full_commit_id_is_built(fake: FakeDocker, commit: str) -> None:
    with pytest.raises(ValueError, match="full commit id"):
        build.build_deps(recipe(), commit)


def test_arch_must_be_arm64(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        docker, "run", lambda args, **kw: subprocess.CompletedProcess(args, 0, b"amd64\n", b"")
    )
    with pytest.raises(build.BuildCheckError) as caught:
        build.check_image("img", recipe())
    assert caught.value.name == "arch_arm64"


def test_the_image_checks_run_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    runs: list[list[str]] = []

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        if args[0] == "run":
            runs.append(args)
        out = b"arm64" if args[0] == "image" else b""
        if "-c" in args and "python" in args:
            out = b'["/opt/venv", null]'
        return subprocess.CompletedProcess(args, 0, out, b"")

    monkeypatch.setattr(docker, "run", run)
    with contextlib.suppress(ValueError):  # the base image's own Python answers nothing here
        build.check_image("img", recipe())
    assert len(runs) >= 3
    for argv in runs:
        flags = argv[: argv.index("img")]
        assert flags.count("--network") == 1
        assert flags[flags.index("--network") + 1] == "none"


def test_task_commits_are_unique_and_in_merge_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)
    assert build.task_commits("click") == []
    for number, day, sha in ((9, 1, "b"), (10, 3, "a"), (11, 2, "b")):
        folder = tmp_path / "tasks" / "click" / f"click-{number}"
        folder.mkdir(parents=True)
        record = {"merged_at": f"2026-01-0{day}T00:00:00Z", "base_sha": sha * 40}
        (folder / "task.json").write_text(json.dumps(record))
    assert build.task_commits("click") == ["b" * 40, "a" * 40]
