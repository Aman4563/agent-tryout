"""Figures as plain SVG strings: 720 px wide, white, with a title on every mark.

Colours are those of a palette checked for colour-blind readers; its lighter ones need labels,
so every mark is named in text and every figure has a table beside it.
"""

from __future__ import annotations

import html
import math
from collections.abc import Sequence
from dataclasses import dataclass

WIDTH = 720
_LEFT, _RIGHT = 210, 170
_ROW = 34
_INK, _MUTED, _GRID = "#191919", "#666666", "#e4e4e4"
SERIES = (
    "#257de0",
    "#f47230",
    "#00b894",
    "#f2a600",
    "#ee7fac",
    "#008a17",
    "#6a4ce2",
    "#ec4647",
)
MADE_UP = "Made-up data. No agent was run."


@dataclass(frozen=True)
class Mark:
    label: str
    value: float | None  # None: nothing to draw, only ``note``
    lo: float | None
    hi: float | None
    note: str


@dataclass(frozen=True)
class Point:
    label: str
    x: float
    x_lo: float
    x_hi: float
    y: float
    y_lo: float
    y_hi: float
    note: str


def _e(text: str) -> str:
    return html.escape("".join(c for c in text if c.isprintable()), quote=True)


def _text(x: float, y: float, text: str, anchor: str = "start", colour: str = _INK) -> str:
    return f'<text x="{x:.1f}" y="{y:.1f}" text-anchor="{anchor}" fill="{colour}">{_e(text)}</text>'


def _line(x1: float, y1: float, x2: float, y2: float, colour: str, width: int = 1) -> str:
    return (
        f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
        f'stroke="{colour}" stroke-width="{width}"/>'
    )


def _titled(title: str, *shapes: str) -> str:
    return f"<g><title>{_e(title)}</title>{''.join(shapes)}</g>"


def _document(title: str, height: float, body: list[str], made_up: bool) -> str:
    head = [_text(0, 16, title)]
    if made_up:
        head.append(_text(WIDTH, 16, MADE_UP, "end", "#b3261e"))
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{height:.0f}" '
        f'viewBox="0 0 {WIDTH} {height:.0f}" '
        'font-family="-apple-system, BlinkMacSystemFont, Segoe UI, Helvetica, Arial, sans-serif" '
        f'font-size="12">\n<rect width="100%" height="100%" fill="#ffffff"/>\n'
        + "\n".join([*head, *body])
        + "\n</svg>\n"
    )


def _axis(lo: float, hi: float, top: float, bottom: float) -> tuple[list[str], float]:
    """Grid lines for shares from ``lo`` to ``hi``, and the pixels per unit."""
    scale = (WIDTH - _LEFT - _RIGHT) / (hi - lo)
    body = []
    for i in range(5):
        share = lo + (hi - lo) * i / 4
        x = _LEFT + (share - lo) * scale
        body.append(_line(x, top, x, bottom, _INK if share == 0 else _GRID))
        body.append(_text(x, bottom + 16, f"{share * 100:.0f}%", "middle", _MUTED))
    return body, scale


def _whisker(x1: float, x2: float, y: float) -> str:
    return "".join(
        [
            _line(x1, y, x2, y, _INK, 2),
            _line(x1, y - 5, x1, y + 5, _INK, 2),
            _line(x2, y - 5, x2, y + 5, _INK, 2),
        ]
    )


def bars_with_intervals(title: str, marks: Sequence[Mark], made_up: bool = False) -> str:
    """One bar per mark, for shares from 0 to 1, with its interval."""
    top = 34.0
    bottom = top + _ROW * max(len(marks), 1)
    body, scale = _axis(0, 1, top, bottom)
    for i, mark in enumerate(marks):
        y = top + _ROW * i + _ROW / 2
        body.append(_text(_LEFT - 8, y + 4, mark.label, "end"))
        body.append(_text(WIDTH - _RIGHT + 8, y + 4, mark.note, colour=_MUTED))
        if mark.value is None or mark.lo is None or mark.hi is None:
            continue
        end = _LEFT + mark.value * scale
        r = min(4.0, mark.value * scale)
        bar = (
            f'<path d="M{_LEFT} {y - 9:.1f}H{end - r:.1f}Q{end:.1f} {y - 9:.1f} {end:.1f} '
            f"{y - 9 + r:.1f}V{y + 9 - r:.1f}Q{end:.1f} {y + 9:.1f} {end - r:.1f} {y + 9:.1f}"
            f'H{_LEFT}Z" fill="{SERIES[0]}"/>'
        )
        whisker = _whisker(_LEFT + mark.lo * scale, _LEFT + mark.hi * scale, y)
        body.append(_titled(f"{mark.label}: {mark.note}", bar, whisker))
    return _document(title, bottom + 30, body, made_up)


def forest(title: str, marks: Sequence[Mark], made_up: bool = False) -> str:
    """Differences between -1 and 1 as points with intervals around a line at zero."""
    top = 34.0
    row = 44
    bottom = top + row * max(len(marks), 1)
    body, scale = _axis(-1, 1, top, bottom)
    for i, mark in enumerate(marks):
        y = top + row * i + row / 2 + 6
        body.append(_text(0, y - 16, mark.label))
        if mark.value is None or mark.lo is None or mark.hi is None:
            body.append(_text(WIDTH, y - 16, mark.note, "end", _MUTED))
            continue
        x1, x, x2 = (_LEFT + (v + 1) * scale for v in (mark.lo, mark.value, mark.hi))
        dot = (
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="5" fill="{SERIES[0]}" '
            'stroke="#ffffff" stroke-width="2"/>'
        )
        body.append(_titled(f"{mark.label}: {mark.note}", _whisker(x1, x2, y), dot))
        body.append(_text(WIDTH, y - 16, mark.note, "end", _MUTED))
    return _document(title, bottom + 30, body, made_up)


def scatter(
    title: str,
    points: Sequence[Point],
    x_label: str,
    left_out: Sequence[str] = (),
    made_up: bool = False,
) -> str:
    """Share solved (up) against cost (right). An interval end that is infinite has no cap."""
    left, right, top, bottom = 50.0, 690.0, 40.0, 340.0
    ends = [v for p in points for v in (p.x, p.x_hi) if math.isfinite(v)]
    widest = max(ends, default=0.0) * 1.1 or 1.0
    body: list[str] = []
    for i in range(5):
        y = bottom - (bottom - top) * i / 4
        x = left + (right - left) * i / 4
        body.append(_line(left, y, right, y, _GRID))
        body.append(_text(left - 8, y + 4, f"{i * 25}%", "end", _MUTED))
        body.append(_text(x, bottom + 16, f"${widest * i / 4:.2f}", "middle", _MUTED))
    body.append(_text((left + right) / 2, bottom + 34, x_label, "middle", _MUTED))
    for point in points:
        x, y = left + point.x / widest * (right - left), bottom - point.y * (bottom - top)
        x1 = left + point.x_lo / widest * (right - left)
        x2 = left + min(point.x_hi, widest) / widest * (right - left)
        y1, y2 = (bottom - v * (bottom - top) for v in (point.y_lo, point.y_hi))
        dot = (
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="5" fill="{SERIES[0]}" '
            'stroke="#ffffff" stroke-width="2"/>'
        )
        body.append(
            _titled(
                f"{point.label}: {point.note}",
                _line(x1, y, x2, y, _MUTED),
                _line(x, y1, x, y2, _MUTED),
                dot,
            )
        )
        anchor, shift = ("end", -8.0) if x > (left + right) / 2 else ("start", 8.0)
        body.append(_text(x + shift, y - 8, point.label, anchor))
    height = bottom + 48
    for name in left_out:
        body.append(_text(0, height, f"Not drawn: {name}", colour=_MUTED))
        height += 16
    return _document(title, height, body, made_up)


def stacked_bars(
    title: str,
    categories: Sequence[str],
    rows: Sequence[tuple[str, Sequence[int]]],
    made_up: bool = False,
) -> str:
    """One bar per row, split into counts by category, in the palette's fixed order."""
    if len(categories) > len(SERIES):
        raise ValueError(f"at most {len(SERIES)} categories")
    body: list[str] = []
    for i, name in enumerate(categories):
        column, line = (i % 4) * 180, 36 + (i // 4) * 18
        body.append(
            f'<rect x="{column}" y="{line - 9}" width="10" height="10" fill="{SERIES[i]}"/>'
        )
        body.append(_text(column + 15, line, name))
    top = 40.0 + 18 * ((len(categories) + 3) // 4)
    widest = max((sum(counts) for _, counts in rows), default=0) or 1
    scale = (WIDTH - _LEFT - 50) / widest
    for i, (label, counts) in enumerate(rows):
        y = top + _ROW * i
        body.append(_text(_LEFT - 8, y + 16, label, "end"))
        x = float(_LEFT)
        for k, (name, count) in enumerate(zip(categories, counts, strict=True)):
            if not count:
                continue
            w = max(count * scale - 2, 1.0)  # a white gap between segments
            rect = (
                f'<rect x="{x:.1f}" y="{y + 3:.1f}" width="{w:.1f}" height="18" '
                f'fill="{SERIES[k]}"/>'
            )
            body.append(_titled(f"{label}, {name}: {count}", rect))
            x += count * scale
        body.append(_text(x + 6, y + 16, str(sum(counts)), colour=_MUTED))
    return _document(title, top + _ROW * max(len(rows), 1) + 10, body, made_up)
