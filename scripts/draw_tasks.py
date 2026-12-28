"""Draw what became of every merged pull request, from the published counts.

    uv run python scripts/draw_tasks.py

It writes docs/images/tasks-light.svg and -dark.svg. A test holds both to the counts in
checks/m2-miner-click.md and tasks/click/*/validation.json.
"""

import json
import re
from collections.abc import Mapping
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WIDTH, HEIGHT, EDGE = 640, 372, 22
ROWS, STEP, SIZE, TOP = 8, 25, 21, 58
FONT = "-apple-system, 'Segoe UI', Helvetica, Arial, sans-serif"
LOOKS = {
    "light": {
        "page": "#ffffff",
        "ink": "#191919",
        "soft": "#5c5c5c",
        "out": "#d3d8de",
        "failed": "#8fbdf2",
        "usable": "#1f6fd0",
        "tick": "#ffffff",
    },
    "dark": {
        "page": "#0d1117",
        "ink": "#efefef",
        "soft": "#a5a5a5",
        "out": "#343b44",
        "failed": "#2c5f9c",
        "usable": "#5ba6f7",
        "tick": "#0d1117",
    },
}


def counts(root: Path = ROOT) -> dict[str, int]:
    """How many were merged, left out by the rules, turned down as tasks, and usable."""
    text = " ".join((root / "checks/m2-miner-click.md").read_text(encoding="utf-8").split())
    line = re.search(r"(\d+) merged, (\d+) kept, (\d+) dropped: (.+?)\. ", text)
    if line is None:
        raise ValueError("checks/m2-miner-click.md does not give the counts")
    merged, kept, dropped = (int(line[number]) for number in (1, 2, 3))
    reasons = {name: int(number) for name, number in re.findall(r"`(\w+)` (\d+)", line[4])}
    checked = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(root.glob("tasks/click/*/validation.json"))
    ]
    states = [task["status"] for task in checked]
    table = (root / "checks/m4-click-validation.md").read_text(encoding="utf-8")
    found = {
        "merged": merged,
        "out": dropped,
        "no_tests": reasons["no_tests"],
        "no_issue": reasons["no_closing_issue"],
        "failed": states.count("dropped"),
        "usable": states.count("valid"),
        "weak": len(re.findall(r"^\| .*\| valid \|.*weak tests", table, re.MULTILINE)),
    }
    if sum(reasons.values()) != dropped or found["failed"] + found["usable"] != kept:
        raise ValueError("the counts do not add up")
    if dropped + kept != merged:
        raise ValueError("the counts do not add up")
    return found


def text(x: int, y: int, words: str, colour: str, size: int = 15, more: str = "") -> str:
    return f'<text x="{x}" y="{y}" fill="{colour}" font-size="{size}"{more}>{words}</text>'


def square(x: int, y: int, kind: str, look: Mapping[str, str]) -> str:
    made = f'<rect x="{x}" y="{y}" width="{SIZE}" height="{SIZE}" rx="4" fill="{look[kind]}"/>'
    if kind == "usable":
        made += (
            f'<path d="M{x + 5.5} {y + 11}l3.5 3.5l6.5 -7.5" fill="none" stroke="{look["tick"]}"'
            ' stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>'
        )
    return made


def draw(look: Mapping[str, str], root: Path = ROOT) -> str:
    found = counts(root)
    title = f"{found['merged']} merged pull requests, {found['usable']} usable tasks"
    others = found["out"] - found["no_tests"] - found["no_issue"]
    kinds = [kind for kind in ("out", "failed", "usable") for _ in range(found[kind])]
    made = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {HEIGHT}" width="{WIDTH}"'
        f' height="{HEIGHT}" font-family="{FONT}" role="img">',
        f"<title>{title}</title>",
        f'<rect width="{WIDTH}" height="{HEIGHT}" fill="{look["page"]}"/>',
        text(EDGE, 34, title, look["ink"], 20, ' font-weight="600"'),
    ]
    made += [
        square(EDGE + number // ROWS * STEP, TOP + number % ROWS * STEP, kind, look)
        for number, kind in enumerate(kinds)
    ]
    legend = {
        "out": f"left out: {found['no_tests']} change no tests, {found['no_issue']} close no issue,"
        f" {others} for other reasons",
        "failed": "became tasks, but were dropped after a closer check",
        "usable": f"kept as tasks for an agent, {found['weak']} of them with weak tests",
    }
    for number, (kind, words) in enumerate(legend.items()):
        y = TOP + ROWS * STEP + 14 + number * 31
        made += [
            square(EDGE, y, kind, look),
            text(
                EDGE + 64,
                y + 16,
                str(found[kind]),
                look["ink"],
                16,
                ' text-anchor="end" font-weight="600"',
            ),
            text(EDGE + 74, y + 16, words, look["ink"]),
        ]
    return "\n".join([*made, "</svg>"]) + "\n"


def main() -> None:
    for name, look in LOOKS.items():
        path = ROOT / f"docs/images/tasks-{name}.svg"
        path.parent.mkdir(exist_ok=True)
        path.write_text(draw(look), encoding="utf-8")


if __name__ == "__main__":
    main()
