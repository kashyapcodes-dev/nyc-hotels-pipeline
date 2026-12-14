"""Review item page: a geo claim quoted from GeoJSON carries a note that lng comes first there."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from jinja2 import ChainableUndefined, Environment, FileSystemLoader, select_autoescape

from nychotels.review_ui.app import TEMPLATES


def _render(value: Any, excerpt: str) -> str:
    env = Environment(
        loader=FileSystemLoader(TEMPLATES),
        undefined=ChainableUndefined,
        autoescape=select_autoescape(default=True),
    )
    env.filters["json"] = lambda x: str(x)
    env.filters["age"] = lambda x: str(x)
    env.globals["trace_link"] = lambda _: None
    env.globals["reason_tags"] = []
    claim = SimpleNamespace(
        value=value, excerpt=excerpt, trace_id=None, checks=[], status="pending"
    )
    v = SimpleNamespace(claims=[claim], item=SimpleNamespace(detail={}))
    return env.get_template("item.html").render(v=v, csrf_token="t", reviewer="r")


def test_geojson_excerpt_gets_the_order_note() -> None:
    page = _render({"lat": 40.76, "lng": -73.98}, '"coordinates":[-73.98,40.76]')
    assert "GeoJSON lists coordinates as [lng, lat]" in page
    assert "lat 40.76, lng -73.98" in page


def test_other_claims_get_no_note() -> None:
    assert "GeoJSON" not in _render("Hotel Edison", "Welcome to Hotel Edison.")
