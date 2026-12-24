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
    """The paths that a new build would change. Only what a build generates is compared, so
    other files under ``out`` are none of its business."""
    made = render_report(campaigns, runs_root, out, readme, allow_synthetic)
    expected = {out / name: data for name, data in made.files.items()}
    if readme is not None and made.readme is not None:
        expected[readme] = made.readme
    return sorted(
        str(path)
        for path, data in expected.items()
        if not path.is_file() or path.read_bytes() != data
    )
