"""Each build check against an image that must fail it, and the test runner on the toy repo."""

from __future__ import annotations

import secrets
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from tests.unit.prs import recipe
from tryout.env import build
from tryout.env.testrun import run_tests
from tryout.sandbox import docker, toy
from tryout.sandbox.workspace import populate

pytestmark = pytest.mark.docker
ENV = {"PATH": "/opt/venv/bin:/usr/local/bin:/usr/bin:/bin"}
BAD_CACHES = [
    "/root/.cache/uv/archive-v0",
    "/home/agent/.cache/pip/http-v2",
    "/opt/any/archive-v0",
    "/root/.local/share/pnpm/store/v10",
    "/deps/.pnpm-store/v10",
    "/root/.npm/_cacache",
]


@pytest.fixture
def derived(toy_image: str, tmp_path: Path) -> Iterator[Callable[[str], str]]:
    """Builds the toy image plus one command, and removes what it built."""
    made: list[str] = []

    def make(command: str) -> str:
        dockerfile = tmp_path / "Dockerfile"
        dockerfile.write_text(f"FROM {toy_image}\nUSER root\nRUN {command}\nUSER agent\n")
        made.append(docker.build(dockerfile, "tryout/test-checks"))
        return made[-1]

    yield make
    for tag in made:
        docker.run(["image", "rm", tag], check=False)


def _failed(image: str, **changes: object) -> str:
    with pytest.raises(build.BuildCheckError) as caught:
        build.check_image(image, recipe(env=ENV, **changes))
    return caught.value.name


def test_a_clean_image_passes(toy_image: str) -> None:
    build.check_image(toy_image, recipe(env=ENV))


def test_a_cache_left_behind_is_found(derived: Callable[[str], str]) -> None:
    for path in BAD_CACHES:
        assert _failed(derived(f"mkdir -p {path}")) == "caches_deleted", path


def test_an_installed_target_is_found(toy_image: str, derived: Callable[[str], str]) -> None:
    assert _failed(toy_image, target_package="pytest") == "target_not_installed"
    lib = "/usr/local/lib/python3.12/site-packages"
    for command in (
        f"echo > {lib}/click.py",  # another Python than the environment's
        "mkdir -p /srv/_vendor/click && echo > /srv/_vendor/click/__init__.py",
        "mkdir -p /srv/click-8.3.3.dist-info && echo > /srv/click-8.3.3.dist-info/RECORD",
        "echo > /srv/click-8.3.3-py3-none-any.whl",
    ):
        assert _failed(derived(command)) == "target_not_installed", command


def test_a_name_and_version_without_files_is_no_installation(
    derived: Callable[[str], str],
) -> None:
    info = "/opt/venv/lib/python3.12/site-packages/click-8.3.3.dist-info"
    image = derived(f"mkdir -p {info} && echo 'Name: click' > {info}/METADATA")
    build.check_image(image, recipe(env=ENV))


def test_a_python_other_than_the_environments_is_refused(toy_image: str) -> None:
    with pytest.raises(build.BuildError, match="/opt/venv"):
        build.check_image(toy_image, recipe(env={"PATH": "/usr/local/bin:/usr/bin:/bin"}))


def test_an_installed_node_target_is_found(derived: Callable[[str], str]) -> None:
    def node(folder: str) -> str:
        return derived(f"mkdir -p /deps/node_modules/{folder} && "
                       f"echo '{{}}' > /deps/node_modules/{folder}/package.json")  # fmt: skip

    kind = {"language": "typescript", "target_package": "hono"}
    assert _failed(node(".pnpm/hono@4/node_modules/hono"), **kind) == "target_not_installed"
    assert _failed(node("hono"), **kind) == "target_not_installed"
    build.check_image(node("honolulu"), recipe(env=ENV, **kind))


@pytest.fixture
def toy_volume(toy_image: str, toy_sha: str) -> Iterator[str]:
    name = "tryout-ws-test-" + secrets.token_hex(4)
    docker.volume_create(name, labels={"tryout.run": name})
    populate(name, toy.TOY_REPO, toy_sha, [], toy_image, {})
    yield name
    docker.rm_by_label(name)


TOY = recipe(env=ENV, test_cmd="python -m pytest -p no:cacheprovider --junitxml={junit} {tests}")


def test_patches_turn_the_toy_tests_green(toy_image: str, toy_volume: str) -> None:
    before = run_tests(toy_image, toy_volume, TOY, [], 60, [])
    assert before.exit_code in (0, 1) and before.outcomes and not before.collection_error
    hidden = toy.TOY_ROOT / "hidden"
    patches = [(hidden / f"{name}.patch").read_text() for name in ("test", "code")]
    after = run_tests(toy_image, toy_volume, TOY, [], 60, patches)
    assert after.exit_code == 0, after.output_tail
    assert set(after.outcomes.values()) == {"passed"}
    assert len(after.outcomes) > len(before.outcomes)
    left = docker.run(["ps", "-aq", "--filter", f"volume={toy_volume}"]).stdout
    assert left == b"", "no container is left"


def _new_file(path: str, *lines: str) -> str:
    body = "".join(f"+{line}\n" for line in lines)
    return (
        f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n"
        f"@@ -0,0 +1,{len(lines)} @@\n{body}"
    )


def test_the_test_container_is_offline_and_read_only(toy_image: str, toy_volume: str) -> None:
    patch = _new_file(
        "tests/test_box.py",
        "import os, pathlib, socket",
        "import pytest",
        "def test_net():",
        "    assert len(open('/proc/net/route').readlines()) == 1, 'the heading alone'",
        "    with pytest.raises(OSError):",
        "        socket.create_connection(('1.1.1.1', 443), timeout=3)",
        "def test_root():",
        "    assert os.getuid() == 1000",
        "    with pytest.raises(OSError):",
        "        pathlib.Path('/opt/venv/x').write_text('x')",
    )
    result = run_tests(toy_image, toy_volume, TOY, ["tests/test_box.py"], 60, [patch])
    assert set(result.outcomes.values()) == {"passed"}, result.output_tail
    assert len(result.outcomes) == 2


def test_a_broken_test_file_and_a_hang_are_told_apart(toy_image: str, toy_volume: str) -> None:
    broken = _new_file("tests/test_broken.py", "import no_such_module")
    result = run_tests(toy_image, toy_volume, TOY, ["tests/test_broken.py"], 60, [broken])
    assert result.collection_error and result.exit_code == 2 and not result.timed_out
    slow = _new_file("tests/test_slow.py", "import time", "def test_s():", "    time.sleep(600)")
    result = run_tests(toy_image, toy_volume, TOY, ["tests/test_slow.py"], 5, [slow])
    assert result.timed_out and not result.collection_error and result.seconds < 30
