"""Is the committed report what the runs give?"""

from __future__ import annotations

from pathlib import Path

from tryout.report.build import render_report


def check_report(
    campaigns: list[str],
    runs_root: Path,
    out: Path,
    readme: Path | None,
    allow_synthetic: bool = False,
) -> list[str]:
    """The paths that a new build would change, and pages it would not make at all in the folders
    that are its own. Other files under ``out`` are none of its business."""
    made = render_report(campaigns, runs_root, out, readme, allow_synthetic)
    expected = {out / name: data for name, data in made.files.items()}
    if readme is not None and made.readme is not None:
        expected[readme] = made.readme
    own = [out / "tasks", out / "figures", out / "runs"]
    extra = {
        path
        for folder in own
        for path in folder.rglob("*")
        if not path.is_dir() and not path.name.startswith(".")
    }
    return sorted(
        str(path)
        for path in expected.keys() | extra
        if path not in expected or not path.is_file() or path.read_bytes() != expected[path]
    )
