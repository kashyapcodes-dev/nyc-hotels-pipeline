"""Static SVG charts (spec 23): deterministic bytes, escaped labels, no script, empty figure."""

from __future__ import annotations

import re

from nychotels.review_ui.charts import (
    Chart,
    Datum,
    StackedChart,
    StackRow,
    render_bar,
    render_line,
    render_stacked,
)

DATA = [Datum("b2", 1.5, 2), Datum("seed20", 3.0, 0), Datum("b1", 2.25, 1)]


def figures(data: list[Datum]) -> list[str]:
    c = Chart("t", "d", data, unit="%")
    s = StackedChart(
        "t", "d", ("a", "b"), [StackRow(d.label, (d.value, 1.0), d.order) for d in data]
    )
    return [render_bar(c), render_line(c), render_stacked(s)]


def test_identical_across_calls_and_input_order() -> None:
    assert figures(DATA) == figures(DATA)
    assert figures(DATA) == figures(list(reversed(DATA)))


def test_order_field_puts_seed20_first_and_numbers_fixed() -> None:
    svg = render_line(Chart("t", "d", DATA))
    assert svg.index("seed20") < svg.index(">b1<") < svg.index(">b2<")
    assert "2.25" in svg and "3.00" in svg
    assert not re.search(r"\d\.\d{3,}", svg)


def test_no_script_no_external_url_and_labels_escaped() -> None:
    evil = [Datum('<script>alert("x")</script>', 1.0)]
    for svg in figures(evil):
        assert "<script" not in svg and "&lt;script&gt;" in svg
        assert "http://" not in svg.replace("http://www.w3.org/2000/svg", "")
        assert "https://" not in svg and "<title" in svg and "<desc" in svg


def test_empty_series_is_a_no_data_figure() -> None:
    for svg in [*figures([]), render_stacked(StackedChart("t", "d", ("a",), []))]:
        assert "no data yet" in svg and svg.endswith("</svg>")
