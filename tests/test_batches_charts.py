"""Spec 3 AC-21/22/24: readable human-claims and verification charts on /dashboard/batches."""

from __future__ import annotations

import re

from fastapi.testclient import TestClient
from test_scale_dashboard import client, engine  # noqa: F401  (fixtures)

from nychotels.review_ui import charts
from nychotels.review_ui.dashboard import Dashboard, KpiRow, VerificationRow


def dash(kpis: list[KpiRow], ver: list[VerificationRow]) -> Dashboard:
    return Dashboard([], kpis, ver, [], [], [])


def test_ac21_split_sums_to_published_and_unpublished_is_omitted() -> None:
    d = dash(
        [
            KpiRow("b1", 20, 7, 0.35, 0.65),
            KpiRow("b2", 0, 0, None, None),
            KpiRow("b3", 4, 0, 0.0, 1.0),
        ],
        [],
    )
    c = d.first_pass_split_chart()
    assert c.share is True
    assert [r.label for r in c.rows] == ["b1 (20 published)", "b3 (4 published)"]
    assert [[s.value for s in r.segs] for r in c.rows] == [[13, 7], [4, 0]]
    assert all(sum(s.value for s in r.segs) == p for r, p in zip(c.rows, (20, 4), strict=True))


def test_ac22_verification_sorted_by_trouble_share() -> None:
    v = [
        VerificationRow("b_attr", 8, 1, 1, 10),  # 0.2
        VerificationRow("a_attr", 8, 1, 1, 10),  # 0.2, tie -> attribute
        VerificationRow("zero", 0, 0, 0, 0),  # skipped
        VerificationRow("worst", 1, 2, 1, 4),  # 0.75
    ]
    c = dash([], v).verification_chart()
    assert c.share is True
    assert [r.label for r in c.rows] == ["worst (4)", "a_attr (10)", "b_attr (10)"]
    assert [s.label for s in c.rows[0].segs] == ["supports", "contradicts", "inconclusive"]


def test_ac24_charts_have_title_desc_and_page_keeps_tables(client: TestClient) -> None:  # noqa: F811
    d = dash([KpiRow("b1", 2, 1, 0.5, 0.5)], [VerificationRow("name", 3, 1, 0, 4)])
    for svg in (
        charts.render_bars(d.first_pass_split_chart(), "u1"),
        charts.render_bars(d.verification_chart(), "u2"),
    ):
        assert "<title" in svg and "<desc" in svg
    html = client.get("/dashboard/batches").text
    assert "Human claims per published hotel" not in html.split("<table>")[0].split("<h2>")[1]
    for h2 in re.findall(r"</h2>\s*(<[^>]+>)", html):
        assert h2 == '<p class="muted">'
    assert html.count("<h2>") == 6 and html.count("<table>") >= 5
    assert "<th>per published</th>" in html and "<th>supports</th>" in html
