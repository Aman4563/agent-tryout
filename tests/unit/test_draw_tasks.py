"""The picture in the README shows the published counts, and nothing else."""

import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("draw_tasks", ROOT / "scripts/draw_tasks.py")
assert SPEC is not None and SPEC.loader is not None
draw_tasks = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(draw_tasks)


@pytest.mark.parametrize("name", ["light", "dark"])
def test_the_picture_is_drawn_from_the_published_counts(name: str) -> None:
    kept = (ROOT / f"docs/images/tasks-{name}.svg").read_text(encoding="utf-8")
    assert kept == draw_tasks.draw(draw_tasks.LOOKS[name])


def test_one_square_for_every_pull_request() -> None:
    found, look = draw_tasks.counts(), draw_tasks.LOOKS["light"]
    drawn = draw_tasks.draw(look)
    for kind in ("out", "failed", "usable"):
        squares = len(re.findall(rf'<rect [^>]*rx="4" fill="{look[kind]}"', drawn))
        assert squares == found[kind] + 1, "the squares, and one in the legend"


def test_counts_that_do_not_add_up_are_not_drawn(tmp_path: Path) -> None:
    (tmp_path / "checks").mkdir()
    (tmp_path / "checks/m2-miner-click.md").write_text(
        "5 merged, 2 kept, 3 dropped: `no_tests` 2, `no_closing_issue` 1.\n\nMore.\n"
    )
    (tmp_path / "checks/m4-click-validation.md").write_text("No task yet.\n")
    with pytest.raises(ValueError, match="add up"):
        draw_tasks.counts(tmp_path)
