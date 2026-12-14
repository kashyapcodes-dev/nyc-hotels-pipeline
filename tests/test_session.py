"""`hotels run` end to end, then `--replay`: real runners, real LLM client and cassette, a
mock API transport and mocked web. The replay runs in a throwaway database, so this proves
the recording does not depend on database ids or row order."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Iterator
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import httpx2
import pytest
import respx
from conftest import db_url_for_tests, flushed, recreate_database
from evidence_fakes import EDISON
from harness_fakes import api_message, mock_api, settings
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from source_fakes import FakeClock, fake_resolver
from sqlalchemy import Engine, text

from nychotels.domain.roles import DbRole
from nychotels.harness.llm import LLMClient
from nychotels.obs.explain import explain, render
from nychotels.pipeline import composition, session
from nychotels.pipeline.orchestrator import RunOptions
from nychotels.settings import FetchSettings, Settings, SourcesConfig
from nychotels.sources.fetcher import Fetcher
from nychotels.sources.neighborhoods import seed_neighborhoods
from nychotels.sources.snapshots import SnapshotStore
from nychotels.store.db import init_db
from nychotels.store.hotel_repo import HotelRepo

OFFICIAL = "https://www.edisonhotelnyc.com/"
OTHER = "https://www.guide-test.com/edison"
NEWS = "https://www.nytimes.com/edison-test"
ADDRESS = "Hotel Edison, 228 West 47th Street, New York, NY 10036"
PAGES = {
    OFFICIAL: f"<p>Welcome to Hotel Edison.</p><p>{ADDRESS}</p>",
    OTHER: "<p>Guide entry. Website edisonhotelnyc.com for bookings.</p>",
    NEWS: f"<p>Review. {ADDRESS}</p><p>Website edisonhotelnyc.com today.</p>",
}
GEOSEARCH = '{"type":"FeatureCollection","features":[{"type":"Feature","geometry":{"type":"Point","coordinates":[-73.98612,40.75934]},"properties":{"label":"228 West 47 Street, Manhattan, New York, NY, USA","postalcode":"10036"}}]}'
NOMINATIM = '[{"place_id":1,"lat":"40.7594740","lon":"-73.9862310","display_name":"Hotel Edison"}]'

SEEN = {  # what each extractor "reads"
    "name": ("Hotel Edison", ADDRESS),
    "address_line1": ("228 West 47th Street", ADDRESS),
    "official_url": ("https://edisonhotelnyc.com", "Website edisonhotelnyc.com"),
}


def _claim(attribute: str, value: str, quote: str) -> dict[str, str]:
    return {"attribute": attribute, "value": value, "evidence_quote": quote}


def _text(payload: dict[str, Any]) -> dict[str, Any]:
    return api_message([{"type": "text", "text": json.dumps(payload)}], "end_turn")


def model(body: dict[str, Any], n: int) -> dict[str, Any]:
    """Stands in for all four agents, answering from the request alone."""
    asked = json.dumps(body["messages"])
    tools = [t["name"] for t in body.get("tools", [])]
    if "fetch_page" in tools:  # a scout
        urls = [NEWS] if "Claims to check" in asked else [OFFICIAL, OTHER]
        if "tool_result" not in asked:
            use = [
                {"type": "tool_use", "id": f"toolu_{i}", "name": "fetch_page", "input": {"url": u}}
                for i, u in enumerate(urls)
            ]
            return api_message(use, "tool_use")
        return _text({"pages": [{"url": u} for u in urls]})
    if "Field: " in asked:  # verifier extractor
        field = asked.split("Field: ")[1].split(":")[0]
        value, quote = SEEN[field]
        return _text({"observed_value": value, "evidence_quote": quote, "rationale": "r"})
    if "guide-test.com" in asked:  # explorer extractor, one page each
        url = _claim("official_url", "https://www.edisonhotelnyc.com", "Website edisonhotelnyc.com")
        return _text({"claims": [url], "not_found": []})
    found = [_claim("name", *SEEN["name"]), _claim("address_line1", *SEEN["address_line1"])]
    return _text({"claims": found, "not_found": []})


def mocked_web_fetcher(
    store: SnapshotStore, settings: FetchSettings, sources: SourcesConfig
) -> Fetcher:
    return Fetcher(
        store,
        settings,
        sources,
        client=httpx.AsyncClient(),
        clock=FakeClock(),
        resolver=fake_resolver,
    )


@pytest.fixture
def database() -> Iterator[tuple[Engine, Settings]]:
    url = db_url_for_tests("_session")
    engine = recreate_database(url)
    init_db(engine)
    with engine.begin() as c:
        seed_neighborhoods(c)
        HotelRepo(c).add_seeded(EDISON)
    s = settings()
    runtime = s.runtime.model_copy(update={"db_urls": {DbRole.OWNER: url.render_as_string(False)}})
    yield engine, s.model_copy(update={"runtime": runtime})
    engine.dispose()


def serve(mock: respx.MockRouter) -> None:
    for url, html in PAGES.items():
        mock.get("/".join(url.split("/")[:3]) + "/robots.txt").respond(404)
        mock.get(url).respond(200, text=html, headers={"content-type": "text/html"})
    kind = {"content-type": "application/json"}
    mock.get(url__startswith="https://geosearch.planninglabs.nyc/").respond(
        200, text=GEOSEARCH, headers=kind
    )
    mock.get(url__startswith="https://nominatim.openstreetmap.org/").respond(
        200, text=NOMINATIM, headers=kind
    )


def assert_grouped(found: list[ReadableSpan], run_id: uuid.UUID, mode: str) -> None:
    """Every span of the run: one Langfuse session per run, one trace per hotel."""
    assert {"pipeline.run", "stage.gate", "anthropic.messages.create"} <= {s.name for s in found}
    for s in found:
        attrs = dict(s.attributes or {})
        assert attrs.get("langfuse.session.id") == str(run_id), s.name
        assert attrs.get("langfuse.trace.name") == "hotel-edison", s.name
        assert attrs.get("langfuse.trace.tags") == ("hotel:hotel-edison", mode, "env:dev"), s.name


def test_run_publishes_and_replays_in_a_throwaway_database(
    database: tuple[Engine, Settings],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    spans: InMemorySpanExporter,
) -> None:
    engine, cfg = database
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(composition, "SnapshotStore", partial(SnapshotStore, base_dir=tmp_path))
    monkeypatch.setattr(composition, "Fetcher", mocked_web_fetcher)
    transport, seen = mock_api(model)
    monkeypatch.setattr(
        composition,
        "LLMClient",
        lambda s, cassette: LLMClient(
            s,
            cassette=cassette,
            transport=transport if cassette.mode == "record" else httpx2.MockTransport(_never),
        ),
    )
    recording = tmp_path / "recording"
    flushed(spans)  # drain spans earlier tests left queued
    spans.clear()
    with respx.mock(assert_all_called=False) as web:
        serve(web)
        live = asyncio.run(session.run_live(cfg, RunOptions(), recording))

    assert live.recorded and live.summary.published == 1, live.summary
    assert_grouped(flushed(spans), live.summary.pipeline_run_id, "live")
    spans.clear()
    assert live.summary.cost_usd > 0
    with engine.connect() as c:
        hotel = c.execute(
            text("SELECT status::text, official_url, lat, confidence FROM core.hotels")
        ).one()
        assert hotel.status == "published" and hotel.lat is not None
        # the accepted URL made its domain tier 1
        tiers = c.execute(
            text("SELECT DISTINCT trust_tier FROM evidence.sources WHERE domain = :d"),
            {"d": "edisonhotelnyc.com"},
        ).scalars()
        assert list(tiers) == [1]
        assert c.execute(text("SELECT status::text FROM core.nearby_places")).scalar() == "verified"
        report = explain(c, "hotel-edison", "http://langfuse.test/project/p")
        assert report.decision is not None and report.trace_urls
        run_id = live.summary.pipeline_run_id
        assert report.decision_session_url == f"http://langfuse.test/project/p/sessions/{run_id}"
        assert f"session {report.decision_session_url}" in render(report)
        decisions = c.execute(text("SELECT count(*) FROM pipeline.onboarding_decisions")).scalar()
    calls = len(seen)

    with respx.mock():  # no web route: any request fails
        again = asyncio.run(session.replay(cfg, recording))
    assert again.differences == [] and again.summary.published == 1
    assert again.summary.cost_usd == 0 and len(seen) == calls
    assert_grouped(flushed(spans), again.summary.pipeline_run_id, "replay")
    with engine.connect() as c:  # the real database was not touched
        assert (
            c.execute(text("SELECT count(*) FROM pipeline.onboarding_decisions")).scalar()
            == decisions
        )

    # a second live run has nothing to do and must not overwrite the recording
    with respx.mock():
        rerun = asyncio.run(session.run_live(cfg, RunOptions(), recording))
    assert rerun.recorded is None and rerun.summary.decisions == []
    assert (recording / session.MANIFEST).is_file()


def _never(request: httpx2.Request) -> httpx2.Response:
    raise AssertionError("replay must not reach the API")
