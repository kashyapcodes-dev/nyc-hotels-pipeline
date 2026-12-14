"""Static SVG charts for the local `/dashboard` (spec 23): pure functions from numbers to a string.

`render_bar`, `render_line` and `render_stacked` take frozen dataclasses of labels and numbers
and return one `<svg>`. No JS, no external URL, no timestamps or ids: the bytes depend only on
the data (inputs are sorted by `(order, label)`), numbers print as `{:.2f}`, colors are CSS
classes (`s0`..`s3`, `axis`, `grid`) that the page styles for light and dark. Every label is
escaped. An empty series draws a "no data yet" figure. Each figure has `<title>` and `<desc>`;
the page adds a data table beside it.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from html import escape

WIDTH = 640
PAD_L, PAD_R, PAD_T, PAD_B = 150, 24, 16, 36


@dataclass(frozen=True)
class Datum:
    label: str
    value: float
    order: int = 0  # sorts before the label; keeps `seed20` ahead of `b1`


@dataclass(frozen=True)
class Chart:
    title: str
    desc: str
    data: Sequence[Datum]
    unit: str = ""


@dataclass(frozen=True)
class StackRow:
    label: str
    parts: Sequence[float]  # one per series, in `StackedChart.series` order
    order: int = 0


@dataclass(frozen=True)
class StackedChart:
    title: str
    desc: str
    series: Sequence[str]
    rows: Sequence[StackRow]


def _n(x: float) -> str:
    return f"{x:.2f}"


def _open(chart_title: str, desc: str, height: int) -> str:
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" role="img" class="chart" '
        f'viewBox="0 0 {WIDTH} {height}" width="{WIDTH}" height="{height}" '
        f'aria-labelledby="t d"><title id="t">{escape(chart_title)}</title>'
        f'<desc id="d">{escape(desc)}</desc>'
    )


def _empty(title: str, desc: str) -> str:
    return (
        _open(title, desc, 80)
        + f'<text class="axis" x="{WIDTH // 2}" y="44" text-anchor="middle">no data yet</text></svg>'
    )


def _sorted[T: (Datum, StackRow)](items: Sequence[T]) -> list[T]:
    return sorted(items, key=lambda i: (i.order, i.label))


def _scale(top: float) -> float:
    return top if top > 0 else 1.0


def render_bar(chart: Chart) -> str:
    """Horizontal bars, one per datum; the value is printed at the bar's end."""
    data = _sorted(chart.data)
    if not data:
        return _empty(chart.title, chart.desc)
    row = 28
    height = PAD_T + row * len(data) + PAD_B // 2
    top = _scale(max(d.value for d in data))
    span = WIDTH - PAD_L - PAD_R - 60
    out = [_open(chart.title, chart.desc, height)]
    for i, d in enumerate(data):
        y = PAD_T + i * row
        w = max(d.value, 0.0) / top * span
        out.append(
            f'<text class="axis" x="{PAD_L - 8}" y="{_n(y + 15)}" text-anchor="end">{escape(d.label)}</text>'
            f'<rect class="s0" x="{PAD_L}" y="{_n(y + 3)}" width="{_n(w)}" height="18"/>'
            f'<text class="axis" x="{_n(PAD_L + w + 6)}" y="{_n(y + 16)}">'
            f"{_n(d.value)}{escape(chart.unit)}</text>"
        )
    return "".join(out) + "</svg>"


def render_stacked(chart: StackedChart) -> str:
    """Horizontal stacked bars: one row per label, one segment per series; a legend on top."""
    rows = _sorted(chart.rows)
    if not rows:
        return _empty(chart.title, chart.desc)
    row = 28
    height = PAD_T + 22 + row * len(rows) + PAD_B // 2
    top = _scale(max(sum(r.parts) for r in rows))
    span = WIDTH - PAD_L - PAD_R
    out = [_open(chart.title, chart.desc, height)]
    for k, name in enumerate(chart.series):
        x = PAD_L + k * 130
        out.append(
            f'<rect class="s{k % 4}" x="{x}" y="{PAD_T - 4}" width="12" height="12"/>'
            f'<text class="axis" x="{x + 18}" y="{PAD_T + 6}">{escape(name)}</text>'
        )
    for i, r in enumerate(rows):
        y = PAD_T + 22 + i * row
        out.append(
            f'<text class="axis" x="{PAD_L - 8}" y="{_n(y + 15)}" text-anchor="end">{escape(r.label)}</text>'
        )
        x = float(PAD_L)
        for k, v in enumerate(r.parts):
            w = max(v, 0.0) / top * span
            if w > 0:
                out.append(
                    f'<rect class="s{k % 4}" x="{_n(x)}" y="{_n(y + 3)}" width="{_n(w)}" height="18">'
                    f"<title>{escape(chart.series[k])}: {_n(v)}</title></rect>"
                )
            x += w
    return "".join(out) + "</svg>"


def render_line(chart: Chart) -> str:
    """One line over the data in `(order, label)` order, a dot and a value label per point."""
    data = _sorted(chart.data)
    if not data:
        return _empty(chart.title, chart.desc)
    height = 240
    plot_w = WIDTH - PAD_L - PAD_R
    plot_h = height - PAD_T - PAD_B - 8
    top = _scale(max(d.value for d in data))
    step = plot_w / max(len(data) - 1, 1)
    pts = [
        (
            PAD_L + (i * step if len(data) > 1 else plot_w / 2),
            PAD_T + 8 + plot_h * (1 - max(d.value, 0.0) / top),
        )
        for i, d in enumerate(data)
    ]
    base = PAD_T + 8 + plot_h
    out = [_open(chart.title, chart.desc, height)]
    out.append(
        f'<line class="grid" x1="{PAD_L}" y1="{_n(base)}" x2="{WIDTH - PAD_R}" y2="{_n(base)}"/>'
    )
    out.append(f'<text class="axis" x="{PAD_L - 8}" y="{_n(base)}" text-anchor="end">0</text>')
    out.append(
        f'<text class="axis" x="{PAD_L - 8}" y="{_n(PAD_T + 12)}" text-anchor="end">{_n(top)}{escape(chart.unit)}</text>'
    )
    out.append(
        '<polyline class="s0 line" fill="none" points="'
        + " ".join(f"{_n(x)},{_n(y)}" for x, y in pts)
        + '"/>'
    )
    for d, (x, y) in zip(data, pts, strict=True):
        out.append(
            f'<circle class="s0" cx="{_n(x)}" cy="{_n(y)}" r="4"/>'
            f'<text class="axis" x="{_n(x)}" y="{_n(y - 8)}" text-anchor="middle">{_n(d.value)}</text>'
            f'<text class="axis" x="{_n(x)}" y="{_n(base + 18)}" text-anchor="middle">{escape(d.label)}</text>'
        )
    return "".join(out) + "</svg>"
