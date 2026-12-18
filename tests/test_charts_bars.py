"""Linked segmented bars (`render_bars`): widths, links, ids, escaping (spec 3, T6)."""

from __future__ import annotations

import re

from nychotels.review_ui.charts import BarRow, BarsChart, Seg, render_bars

SPAN = 640 - 150 - 24


def _widths(svg: str) -> list[float]:
    return [
        float(w) for w in re.findall(r'<rect class="s\d" [^>]*?width="([\d.]+)" height="18"', svg)
    ]


def _chart(share: bool = False, rows=None) -> BarsChart:
    rows = (
        rows
        if rows is not None
        else [
            BarRow("a", [Seg("x", 30, "/l?a=1", "x: 30"), Seg("y", 10, None, "y: 10")]),
            BarRow("b", [Seg("x", 20, "/l?b=1", "x: 20"), Seg("y", 0, "/l?b=2", "y: 0")]),
        ]
    )
    return BarsChart("T", "D", rows, share=share, series=("x", "y"))


def test_absolute_widths_scale_to_largest_row():
    w = _widths(render_bars(_chart(), "u"))
    assert [f"{v:.2f}" for v in w] == [f"{v / 40 * SPAN:.2f}" for v in (30, 10, 20)]


def test_share_rows_fill_100_percent():
    w = _widths(render_bars(_chart(share=True), "u"))
    assert abs(w[0] + w[1] - SPAN) < 0.02
    assert abs(w[2] - SPAN) < 0.02


def test_only_nonzero_segment_with_href_is_linked_and_zero_omitted():
    svg = render_bars(_chart(), "u")
    assert svg.count("<a ") == 2  # a/x and b/x; a/y has no href, b/y is zero
    assert 'href="/l?a=1"' in svg and "/l?b=2" not in svg
    assert "y: 0" not in svg
    assert "<title>x: 30</title>" in svg


def test_empty_draws_no_data():
    svg = render_bars(_chart(rows=[]), "u")
    assert "no data yet" in svg and "<title" in svg and "<desc" in svg


def test_escaping_and_no_script_or_external_url():
    ch = BarsChart(
        "<T&>", "<D>", [BarRow("<r>", [Seg("s", 1, '/x?a=1&b="2"', "<tip>")])], series=("<s>",)
    )
    svg = render_bars(ch, "u")
    assert "<r>" not in svg and "&lt;r&gt;" in svg
    assert "&lt;tip&gt;" in svg and "&amp;b=&quot;2&quot;" in svg
    assert "<script" not in svg and "http://" not in svg.replace("http://www.w3.org/2000/svg", "")


def test_two_charts_have_distinct_ids():
    a, b = render_bars(_chart(), "one"), render_bars(_chart(), "two")
    ids = re.findall(r'id="([^"]+)"', a) + re.findall(r'id="([^"]+)"', b)
    assert len(ids) == len(set(ids)) == 4
    assert 'aria-labelledby="one-t one-d"' in a


def test_title_and_desc_present_and_deterministic():
    svg = render_bars(_chart(), "u")
    assert '<title id="u-t">T</title>' in svg and '<desc id="u-d">D</desc>' in svg
    assert svg == render_bars(_chart(), "u")


SIX = ("accepted", "verified", "conflicted", "insufficient", "pending", "none")


def _six() -> BarsChart:
    segs = [Seg(n, 1, None, n) for n in SIX]
    return BarsChart("T", "D", [BarRow("a", segs)], series=SIX)


def test_six_series_distinct_classes_in_legend_and_segments() -> None:
    svg = render_bars(_six(), "u")
    legend = re.findall(r'<rect class="(s\d)" x="\d+" y="[\d.]+" width="12"', svg)
    segs = re.findall(r'<rect class="(s\d)" x="[\d.]+" y="[\d.]+" width="[\d.]+" height="18"', svg)
    assert legend == segs == [f"s{k}" for k in range(6)]


def test_six_series_legend_inside_viewbox() -> None:
    svg = render_bars(_six(), "u")
    m = re.search(r'viewBox="0 0 640 (\d+)"', svg)
    assert m
    height = int(m.group(1))
    for x, y, label in re.findall(
        r'<rect class="s\d" x="(\d+)" y="([\d.]+)" width="12" height="12"/><text [^>]*>([^<]+)<',
        svg,
    ):
        assert int(x) + 18 + 7 * len(label) < 640
        assert float(y) + 12 < height


def test_six_series_css_light_and_dark() -> None:
    from pathlib import Path

    css = (Path(__file__).parent.parent / "src/nychotels/review_ui/templates/base.html").read_text()
    for k in range(6):
        assert f"svg .s{k} " in css
    for k in range(5):
        assert f':root[data-theme="dark"] svg .s{k} ' in css
    assert ':root[data-theme="dark"] svg .s5 ' in css
