"""Each build check against an image that must fail it, and the test runner on the toy repo."""

from __future__ import annotations

import secrets
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from tests.unit.prs import recipe
from tryout.env import build
from tryout.env.testrun import TestRun, run_tests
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
    "/srv/uv/wheels-v5",
    "/srv/uv/simple-v18",
    "/srv/pip/http",
    "/srv/store/v10/files/0a",
    "/root/.local/share/uv/python",
    "/home/agent/.cache/node/corepack",
    "/root/.bun/install/cache",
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
    info = "/opt/venv/lib/python3.12/site-packages/click-8.3.3.dist-info"
    for command in (
        f"echo > {lib}/click.py",  # another Python than the environment's
        "mkdir -p /srv/_vendor/click && echo > /srv/_vendor/click/__init__.py",
        "mkdir -p /srv/click-8.3.3.dist-info && echo > /srv/click-8.3.3.dist-info/RECORD",
        "echo > /srv/click-8.3.3-py3-none-any.whl",
        "echo > /srv/click-8.3.3.tar.gz",
        "mkdir -p /srv/lib && echo > /srv/lib/click.py",
        "mkdir -p /srv/lib/click && echo > /srv/lib/click/core.py",
        f"mkdir -p {info} && echo > {info}/METADATA && echo > {info}/core.py",
        "mkdir -p /workspace/src && echo > /workspace/src/click.py",
        "mkdir -p /workspace/src && echo > /workspace/src/notes.txt",
    ):
        assert _failed(derived(command)) == "target_not_installed", command


def test_what_the_recipes_own_import_path_reaches_is_found(derived: Callable[[str], str]) -> None:
    """A folder that no search by name covers, since any folder is a package to Python."""
    image = derived("mkdir -p /srv/lib/click && echo > /srv/lib/click/data.txt")
    build.check_image(image, recipe(env=ENV))
    with pytest.raises(build.BuildCheckError, match="target_not_installed"):
        build.check_image(image, recipe(env={**ENV, "PYTHONPATH": "/srv/lib"}))


SITE = "/opt/venv/lib/python3.12/site-packages"


def test_a_folder_that_a_pth_file_adds_must_not_exist(derived: Callable[[str], str]) -> None:
    add = f"echo /workspace/src > {SITE}/w.pth"
    build.check_image(derived(add), recipe(env=ENV))
    assert _failed(derived(f"{add} && mkdir /workspace/src")) == "target_not_installed"
    elsewhere = f"echo /srv/code > {SITE}/w.pth"
    build.check_image(derived(elsewhere), recipe(env=ENV))
    assert _failed(derived(f"{elsewhere} && mkdir /srv/code")) == "target_not_installed"
    linked = f"{add} && ln -s /nowhere /workspace/src"
    assert _failed(derived(linked)) == "target_not_installed"


def test_a_folder_of_links_into_the_workspace_may_exist(derived: Callable[[str], str]) -> None:
    links = f"echo /srv/in > {SITE}/w.pth && mkdir /srv/in && ln -s /workspace/src/click /srv/in/"
    build.check_image(derived(links), recipe(env=ENV))
    for more in (
        "echo > /srv/in/other.py",
        "ln -s /srv/code /srv/in/other",
        "ln -s /workspace/../srv/code /srv/in/other",
        "ln -s ../code /srv/in/other",
    ):
        assert _failed(derived(f"{links} && {more}")) == "target_not_installed", more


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


PASS_AND_FAIL = ["def test_a():", "    pass", "def test_b():", "    assert False"]
FORGED = (
    "<testsuites><testsuite><testcase classname='tests.test_x' name='test_a'/>"
    "<testcase classname='tests.test_x' name='test_b'/></testsuite></testsuites>"
)


def _run_file(image: str, volume: str, *lines: str, conftest: str = "") -> TestRun:
    patches = [_new_file("tests/test_x.py", *lines)]
    if conftest:
        patches.append(_new_file("tests/conftest.py", *conftest.splitlines()))
    return run_tests(image, volume, TOY, ["tests/test_x.py"], 60, patches)


def test_a_crash_after_the_last_test_is_unusable(toy_image: str, toy_volume: str) -> None:
    crash = ["import atexit, os", "atexit.register(os.kill, os.getpid(), 11)"]
    result = _run_file(toy_image, toy_volume, *crash, "def test_a():", "    pass")
    assert (result.exit_code, result.unusable) == (139, "exit_code"), result.output_tail
    assert result.outcomes == {"tests.test_x::test_a": "passed"}, "the file itself looks fine"
    assert result.collection_error


def test_an_internal_error_is_unusable(toy_image: str, toy_volume: str) -> None:
    hook = "def pytest_runtest_logreport(report):\n    raise ValueError('hook')"
    result = _run_file(toy_image, toy_volume, "def test_a():", "    pass", conftest=hook)
    assert (result.exit_code, result.unusable) == (3, "exit_code"), result.output_tail


def test_a_junit_file_rewritten_at_exit_is_unusable(toy_image: str, toy_volume: str) -> None:
    forge = [
        "import atexit, pathlib",
        f'atexit.register(pathlib.Path("/tmp/junit.xml").write_text, "{FORGED}")',
    ]
    result = _run_file(toy_image, toy_volume, *forge, *PASS_AND_FAIL)
    assert (result.exit_code, result.unusable) == (1, "code_and_outcomes_disagree")


def test_a_run_ended_early_lacks_the_tests_it_did_not_reach(
    toy_image: str, toy_volume: str
) -> None:
    lines = [
        "import pytest",
        "def test_a():",
        "    pass",
        "def test_stop():",
        "    pytest.exit('enough', returncode=0)",
        "def test_b():",
        "    assert False",
    ]
    result = _run_file(toy_image, toy_volume, *lines)
    assert result.exit_code == 0
    assert "tests.test_x::test_b" not in result.outcomes
    assert result.outcomes.get("tests.test_x::test_stop") != "passed"


def test_a_run_that_forges_its_file_and_exits_is_not_seen_here(
    toy_image: str, toy_volume: str
) -> None:
    """The known limit in testrun's description. If this starts to fail, correct that text."""
    forge = [
        "import os, pathlib",
        "def test_a():",
        f'    pathlib.Path("/tmp/junit.xml").write_text("{FORGED}")',
        "    os._exit(0)",
        "def test_b():",
        "    assert False",
    ]
    result = _run_file(toy_image, toy_volume, *forge)
    assert result.unusable is None and set(result.outcomes.values()) == {"passed"}


def test_standard_error_is_in_the_output(toy_image: str, toy_volume: str) -> None:
    lines = ["import os", "def test_a():", "    pass", "os.write(2, b'on stderr')"]
    result = run_tests(
        toy_image,
        toy_volume,
        TOY.model_copy(update={"test_cmd": TOY.test_cmd.replace("pytest", "pytest -s", 1)}),
        ["tests/test_x.py"],
        60,
        [_new_file("tests/test_x.py", *lines)],
    )
    assert "on stderr" in result.output_tail
