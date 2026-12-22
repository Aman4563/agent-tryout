"""Offline environments for pallets/click at five base commits, with its own suite as proof."""

from __future__ import annotations

import json
import math
import os
import secrets
import time
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import pytest

from tryout import config
from tryout.env import build
from tryout.env.recipe import load_recipe
from tryout.env.testrun import run_tests
from tryout.sandbox import docker
from tryout.sandbox.workspace import mirror, populate

# The base commits of the kept pull requests at these percentiles of merge date (nearest rank).
COMMITS = {
    0: "ae46cfd6bc997804893adc799589248eadcdbc29",  # 3225, merged 2026-03-01
    25: "c69643b60cf971cd5d8e5d3902632807ceab9b8f",  # 3126, merged 2026-04-29
    50: "8240d25bdbb8c081b745199620b8f2fe03b10579",  # 3507, merged 2026-05-27
    75: "8b44edfff7d9a6c895fa804148c16b3a0bc9efb5",  # 3769, merged 2026-08-15
    100: "4f776f287abe8ccccad8085ecfd8e1dbf33466f0",  # 3929, merged 2026-12-10
}
needs_docker_and_network = [pytest.mark.docker, pytest.mark.network]


@pytest.fixture(scope="module")
def click_mirror() -> Path:
    return mirror("pallets/click")


@pytest.fixture
def volume() -> Iterator[str]:
    name = "tryout-ws-test-" + secrets.token_hex(4)
    docker.volume_create(name, labels={"tryout.run": name})
    yield name
    docker.rm_by_label(name)


def test_the_five_commits_are_the_percentiles_of_the_kept_tasks() -> None:
    log = config.REPO_ROOT / "tasks" / "click" / "mine-log.jsonl"
    if not log.is_file():
        pytest.skip("the mined tasks are not in this checkout")
    kept = [row["pr"] for row in map(json.loads, log.read_text().splitlines()) if row["keep"]]
    tasks = sorted(
        (json.loads((log.parent / f"click-{pr}" / "task.json").read_text()) for pr in kept),
        key=lambda task: str(task["merged_at"]),
    )
    ranks = {p: max(math.ceil(p / 100 * len(tasks)), 1) - 1 for p in COMMITS}
    assert {p: tasks[rank]["base_sha"] for p, rank in ranks.items()} == COMMITS


@pytest.mark.docker
@pytest.mark.network
@pytest.mark.parametrize("percentile", COMMITS)
def test_build_click_at_five_commits(click_mirror: Path, volume: str, percentile: int) -> None:
    recipe, sha = load_recipe("click"), COMMITS[percentile]
    started = time.monotonic()
    image = build.build_deps(recipe, sha)
    built_s = time.monotonic() - started
    populate(volume, recipe.repo, sha, recipe.prepare, image, recipe.env)
    result = run_tests(image, volume, recipe, [], recipe.suite_timeout_s, [])
    counts = Counter(result.outcomes.values())
    record = {
        "percentile": percentile,
        "commit": sha,
        "image": image,
        "digest": build.image_digest(image),
        "bytes": int(docker.run(["image", "inspect", "--format", "{{.Size}}", image]).stdout),
        "build_s": round(built_s, 1),
        "suite_s": round(result.seconds, 1),
        "exit_code": result.exit_code,
        "counts": dict(counts),
        "not_passed": {k: v for k, v in sorted(result.outcomes.items()) if v != "passed"},
    }
    print(json.dumps(record))
    if out := os.environ.get("TRYOUT_BUILD_RESULTS"):
        with open(out, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
    assert not result.timed_out
    assert not result.collection_error, result.output_tail
    assert len(result.outcomes) >= 1
    assert counts["passed"] > 0, result.output_tail


@pytest.mark.docker
@pytest.mark.network
def test_target_package_not_in_deps_image(click_mirror: Path) -> None:
    recipe = load_recipe("click")
    image = build.build_deps(recipe, COMMITS[100])
    build.check_image(image, recipe)
    info = "/opt/venv/lib/python3.12/site-packages/click-9.0.0.dev0.dist-info"
    script = """
        find / -xdev \\( -iname 'click*' -o -name shell_completion.py -o -name uv.lock \\) -print
        ls -A /workspace /deps 2>/dev/null | grep -v :
        python -c 'import pytest, sys; print(sys.prefix)'
        python -c 'import click' 2>&1 | tail -n 1
        find /opt/venv -path '*/click-*/*'
        cat /opt/venv/lib/python3.12/site-packages/click-*/*
    """
    flags = ["--rm", "--network", "none", "--user", "0:0"]
    out = docker.run(["run", *flags, image, "bash", "-c", script]).stdout.decode()
    assert out.splitlines() == [
        info,
        "/opt/venv",
        "ModuleNotFoundError: No module named 'click'",
        f"{info}/METADATA",
        "Metadata-Version: 2.1",
        "Name: click",
        "Version: 9.0.0.dev0",
    ]


@pytest.mark.docker
@pytest.mark.network
def test_the_suite_imports_click_from_the_workspace(click_mirror: Path, volume: str) -> None:
    """The same check a hidden test makes: a change in the workspace changes the result."""
    recipe, sha = load_recipe("click"), COMMITS[100]
    image = build.build_deps(recipe, sha)
    populate(volume, recipe.repo, sha, recipe.prepare, image, recipe.env)
    probe = (
        "import pathlib\n\nimport click\n\n\n"
        "def test_origin():\n"
        "    assert click.__file__ == '/workspace/src/click/__init__.py'\n"
        "    assert click.PROBE == 1\n"
    )
    added = "".join(f"+{line}\n" for line in probe.splitlines())
    count = len(probe.splitlines())
    test_patch = (
        "diff --git a/tests/test_probe.py b/tests/test_probe.py\nnew file mode 100644\n"
        f"--- /dev/null\n+++ b/tests/test_probe.py\n@@ -0,0 +1,{count} @@\n{added}"
    )
    tests = ["tests/test_probe.py"]
    before = run_tests(image, volume, recipe, tests, 60, [test_patch])
    assert before.outcomes == {"tests.test_probe::test_origin": "failed"}, before.output_tail
    source = docker.run(
        ["run", "--rm", "--network", "none", "-v", f"{volume}:/workspace:ro", image,
         "cat", "/workspace/src/click/__init__.py"]
    ).stdout.decode()  # fmt: skip
    lines = source.splitlines()
    fix = (
        "diff --git a/src/click/__init__.py b/src/click/__init__.py\n"
        "--- a/src/click/__init__.py\n+++ b/src/click/__init__.py\n"
        f"@@ -{len(lines)} +{len(lines)},2 @@\n {lines[-1]}\n+PROBE = 1\n"
    )
    after = run_tests(image, volume, recipe, tests, 60, [fix])
    assert after.outcomes == {"tests.test_probe::test_origin": "passed"}, after.output_tail
