"""Build a repo's images: its base image, and its dependencies at one commit.

No source enters an image. The build context holds the recipe's dependency files only, and
every image is checked for the project itself, which an agent could read the fix from.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tempfile
from pathlib import Path

from tryout import config
from tryout.env.recipe import Recipe, deps_key
from tryout.sandbox import docker
from tryout.sandbox.workspace import mirror_path

DOCKER_DIR = Path(__file__).resolve().parents[3] / "docker"
_DEPS_DOCKERFILE = {"python": "deps-python.Dockerfile", "typescript": "deps-node.Dockerfile"}
_INPUTS = "tryout.inputs"  # label: what made the image, beyond what its tag's key covers
_SHA_RE = re.compile(r"[0-9a-f]{40}")
_VENV = "/opt/venv"

_FIND_CACHES = r"""find / -xdev \( -path '*/.cache/uv' -o -path '*/.cache/pip' \
    -o -path '*/.cache/pnpm' -o -name archive-v0 -o -name http-v2 -o -name _cacache \
    -o -name .pnpm-store -o -path '*/pnpm/store' \) -print"""
# RECORD lists the files of an installed package. A name and version without one is no
# installation: a recipe may leave them for tests that ask importlib.metadata.
_FIND_PYTHON = r"""find / -xdev \( -path "*/$1/__init__.py" -o -ipath "*/$1-*.dist-info/RECORD" \
    -o -iname "$1-*.egg-info" -o -iname "$1-*.whl" \) -print"""
_FIND_NODE = r"""find /deps/node_modules -path "*/$1/package.json" -print"""
_PYTHON_SPEC = """
import importlib.util, json, sys
spec = importlib.util.find_spec(sys.argv[1])
print(json.dumps([sys.prefix, None if spec is None else str(spec.origin)]))
"""


class BuildError(RuntimeError):
    """An image could not be built, or cannot be used."""


class BuildCheckError(BuildError):
    """An image was built but fails the check called ``name``."""

    def __init__(self, name: str, detail: str = "") -> None:
        super().__init__(f"{name}: {detail}" if detail else name)
        self.name = name


def _failure(what: str, error: subprocess.SubprocessError) -> BuildError:
    if isinstance(error, subprocess.TimeoutExpired):
        return BuildError(f"{what} timed out after {error.timeout:g} s")
    stderr = getattr(error, "stderr", None) or b""
    return BuildError(f"{what} failed: {stderr.decode('utf-8', 'replace')[-4000:].strip()}")


def build_base(recipe: Recipe) -> str:
    """The agent base image on the recipe's pinned toolchain image."""
    try:
        return docker.build(
            DOCKER_DIR / "base.Dockerfile",
            f"tryout/base-{recipe.slug}",
            {"BASE": recipe.base_image},
        )
    except subprocess.SubprocessError as error:
        raise _failure("the base image", error) from None


def _deps_files(recipe: Recipe, commit_sha: str) -> dict[str, bytes]:
    if not _SHA_RE.fullmatch(commit_sha):
        raise ValueError(f"not a full commit id: {commit_sha!r}")
    files: dict[str, bytes] = {}
    for path in recipe.deps_files:
        try:
            files[path] = subprocess.run(
                ["git", "-C", str(mirror_path(recipe.repo)), "show", f"{commit_sha}:{path}"],
                capture_output=True,
                check=True,
                timeout=config.GIT_TIMEOUT_S,
            ).stdout
        except subprocess.SubprocessError as error:
            raise _failure(f"reading {path} at {commit_sha}", error) from None
    return files


def build_deps(recipe: Recipe, commit_sha: str) -> str:
    """The image with the dependencies the repo locks at ``commit_sha``, checked.

    An image with the same tag is used again unless a Dockerfile changed since. One that
    fails a check is removed.
    """
    files = _deps_files(recipe, commit_sha)
    tag = f"tryout/deps-{recipe.slug}:{deps_key(recipe, files)}"
    base = build_base(recipe)
    dockerfile = DOCKER_DIR / _DEPS_DOCKERFILE[recipe.language]
    inputs = hashlib.sha256(base.encode() + b"\0" + dockerfile.read_bytes()).hexdigest()
    label = docker.run(
        ["image", "inspect", "--format", f'{{{{index .Config.Labels "{_INPUTS}"}}}}', tag],
        check=False,
    )
    if label.returncode != 0 or label.stdout.decode().strip() != inputs:
        with tempfile.TemporaryDirectory() as context:
            for path, data in files.items():
                target = Path(context) / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            args = ["--build-arg", f"BASE_IMAGE={base}"]
            args += ["--build-arg", "INSTALL=" + "\n".join(recipe.install)]
            args += ["--label", f"{_INPUTS}={inputs}"]
            try:
                docker.run(
                    ["build", "-q", "-t", tag, "-f", str(dockerfile), *args, context],
                    timeout=config.BUILD_TIMEOUT_S,
                )
            except subprocess.SubprocessError as error:
                raise _failure(f"the image {tag}", error) from None
    try:
        check_image(tag, recipe)
    except BuildCheckError:
        docker.run(["image", "rm", tag], check=False)
        raise
    return tag


def _inside(image: str, env: dict[str, str], argv: list[str]) -> str:
    """Run ``argv`` offline in ``image`` as a root that may read every file, no more."""
    env_args = [arg for key, value in env.items() for arg in ("-e", f"{key}={value}")]
    flags = ["--rm", "--network", "none", "--read-only", "--user", "0:0", "--cap-drop", "ALL"]
    flags += ["--cap-add", "DAC_READ_SEARCH", "--security-opt", "no-new-privileges"]
    try:
        done = docker.run(["run", *flags, *env_args, "-w", "/", image, *argv])
    except subprocess.SubprocessError as error:
        raise _failure(f"looking into {image}", error) from None
    return done.stdout.decode("utf-8", "replace").strip()


def check_image(ref: str, recipe: Recipe) -> None:
    """Raise BuildCheckError if the image has the wrong architecture, a package cache or the
    target package, and BuildError if that cannot be told."""
    arch = docker.run(["image", "inspect", "--format", "{{.Architecture}}", ref])
    if (found := arch.stdout.decode().strip()) != "arm64":
        raise BuildCheckError("arch_arm64", found)
    if found := _inside(ref, recipe.env, ["sh", "-c", _FIND_CACHES]):
        raise BuildCheckError("caches_deleted", found)
    target = recipe.target_package
    if recipe.language == "python":
        # -I: PYTHONPATH names the workspace, which is empty here and is not the image's.
        probe = ["python", "-I", "-c", _PYTHON_SPEC, target]
        prefix, origin = json.loads(_inside(ref, recipe.env, probe))
        if prefix != _VENV:
            raise BuildError(f"python in {ref} belongs to {prefix}, not {_VENV}")
        # The base image's own Python, and copies that no Python would import.
        system = ["/usr/local/bin/python3", *probe[1:]]
        origin = origin or json.loads(_inside(ref, recipe.env, system))[1]
        if origin is not None:
            raise BuildCheckError("target_not_installed", origin)
    find = _FIND_PYTHON if recipe.language == "python" else _FIND_NODE
    if found := _inside(ref, recipe.env, ["sh", "-c", find, "_", target]):
        raise BuildCheckError("target_not_installed", found)


def image_digest(ref: str) -> str:
    """The image's content id, ``sha256:...``."""
    return docker.run(["image", "inspect", "--format", "{{.Id}}", ref]).stdout.decode().strip()


def task_commits(slug: str) -> list[str]:
    """The base commits of the repo's mined tasks, each once, in order of merge date."""
    paths = (config.REPO_ROOT / "tasks" / slug).glob(f"{slug}-*/task.json")
    tasks = [json.loads(path.read_text(encoding="utf-8")) for path in paths]
    tasks.sort(key=lambda task: str(task["merged_at"]))
    return list(dict.fromkeys(str(task["base_sha"]) for task in tasks))
