"""Spec 3 (AC-18, AC-19): the `/dashboard` overview graphs, built from the same `Overview`
the tables render, so a segment's number and link are the table cell's own."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from markupsafe import Markup

from nychotels.review_ui import charts, inventory
from nychotels.review_ui.charts import BarRow, BarsChart, Seg
from nychotels.review_ui.inventory import Count, EntityTable, Overview, State

Url = Callable[[inventory.Filter], str]
STAGES = ["loaded", "has claims", "has verifications", "gate decided", "published"]


def _seg(label: str, count: Count, url: Url) -> Seg:
    return Seg(label, count.n, url(count.filter) if count.n else None, f"{label}: {count.n}")


def _states() -> list[str]:
    return [s.value for s in State]


def funnel(o: Overview, url: Url) -> BarsChart:
    rows = [BarRow(STAGES[r.stage], [_seg(STAGES[r.stage], r.count, url)]) for r in o.funnel]
    return BarsChart("Funnel", "Hotels that reached each stage, from loaded to published.", rows)


def statuses(o: Overview, url: Url) -> BarsChart:
    segs = [_seg(s.value, c, url) for s, c in o.statuses.items()]
    return BarsChart(
        "Current status",
        "Hotels by current status, as one bar split by status.",
        [BarRow("hotels", segs)],
        series=[s.value for s in o.statuses],
    )


def hotel_states(o: Overview, url: Url) -> BarsChart:
    rows = [
        BarRow(r.attribute, [_seg(f"{r.attribute} {s.value}", r.cells[s], url) for s in State])
        for r in o.hotel_table
    ]
    return BarsChart(
        "Hotel attributes by best state",
        "Hotels per attribute, split by the best state of the attribute.",
        rows,
        series=_states(),
    )


def entity_states(table: EntityTable, noun: str) -> BarsChart:
    rows = [
        BarRow(
            r.attribute,
            [Seg(s.value, c, None, f"{r.attribute} {s.value}: {c}") for s, c in r.cells.items()],
        )
        for r in table.rows
    ]
    return BarsChart(
        f"{noun.capitalize()} attributes by best state",
        f"{noun.capitalize()} per attribute, split by the best state of the attribute.",
        rows,
        series=_states(),
    )


def figures(o: Overview, url: Url) -> dict[str, Markup]:
    """Rendered figures for `dashboard.html`, keyed by section."""
    built = {
        "funnel": funnel(o, url),
        "statuses": statuses(o, url),
        "hotel": hotel_states(o, url),
        "rooms": entity_states(o.room_table, "room"),
        "places": entity_states(o.place_table, "place"),
    }
    return {k: Markup(charts.render_bars(_blank_if_zero(v), f"fig-{k}")) for k, v in built.items()}


def _blank_if_zero(chart: BarsChart) -> BarsChart:
    """No segment has a number: draw "no data yet" instead of empty bars."""
    if any(s.value > 0 for r in chart.rows for s in r.segs):
        return chart
    return replace(chart, rows=())
