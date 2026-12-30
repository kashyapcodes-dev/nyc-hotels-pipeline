"""System step: geocode the claimed address, claim location facts, cross-check them in code."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from typing import Any

import pytest
import respx
from evidence_fakes import OFFICIAL_HTML, hotel, page, recorder
from harness_fakes import FakeLLM
from helpers import make_run, q
from source_fakes import make_fetcher
from sqlalchemy import Connection

from nychotels.domain.models import AgentRole, EntityType, Geo, NewClaim
from nychotels.pipeline.roles import RunnerContext, TaskInput, TaskOutcome
from nychotels.pipeline.stations import csv_record
from nychotels.pipeline.system_step import (
    SystemRunner,
    geosearch_fragment,
    nominatim_fragment,
    pick_address,
)
from nychotels.settings import load_neighborhoods, load_settings
from nychotels.sources.neighborhoods import seed_neighborhoods
from nychotels.store.evidence_repo import ClaimRef

JSON = {"content-type": "application/json"}
GEOSEARCH = '{"type":"FeatureCollection","features":[{"type":"Feature","geometry":{"type":"Point","coordinates":[-73.98612,40.75934]},"properties":{"label":"228 West 47 Street, Manhattan, New York, NY, USA","postalcode":"10036"}}]}'
NOMINATIM_NEAR = '[{"place_id":1,"lat":"40.7594740","lon":"-73.9862310","display_name":"Hotel Edison, 228, West 47th Street"}]'
NOMINATIM_FAR = (
    '[{"place_id":1,"lat":"40.7480000","lon":"-73.9850000","display_name":"Somewhere else"}]'
)


def _explorer_address(db: Connection, tmp_path: Path, hid: uuid.UUID) -> None:
    fetcher_store = make_fetcher(db, tmp_path).store
    snap = page(fetcher_store, "https://www.edisonhotelnyc.com/", OFFICIAL_HTML)
    run = make_run(db, "explorer", hid)
    for attribute, value, quote in [
        ("address_line1", "228 West 47th Street", "228 West 47th Street, New York"),
        ("postal_code", "10036", "New York, NY 10036"),
    ]:
        out = recorder(db, fetcher_store).record_claim(
            NewClaim(
                hotel_id=hid,
                entity_type=EntityType.HOTEL,
                entity_id=hid,
                attribute=attribute,
                value=value,
                snapshot_id=snap.id,
                evidence_excerpt=quote,
                agent_run_id=run,
            )
        )
        assert isinstance(out, ClaimRef)


def _run(
    respx_mock: respx.MockRouter, db: Connection, tmp_path: Path, nominatim: str
) -> tuple[uuid.UUID, TaskOutcome]:
    gs = respx_mock.get(url__startswith="https://geosearch.planninglabs.nyc/v2/search")
    gs.respond(200, text=GEOSEARCH, headers=JSON)
    respx_mock.get(url__startswith="https://nominatim.openstreetmap.org/search").respond(
        200, text=nominatim, headers=JSON
    )
    seed_neighborhoods(db)
    hid = hotel(db)
    _explorer_address(db, tmp_path, hid)
    ctx = RunnerContext(
        conn=db,
        settings=load_settings(),
        neighborhoods=load_neighborhoods(),
        llm=FakeLLM([]),  # the system step never calls it
        fetcher=(_f := make_fetcher(db, tmp_path)),
        snapshots=_f.store,
    )
    task = TaskInput(hotel_id=hid, agent_role=AgentRole.SYSTEM)
    out = asyncio.run(SystemRunner().run(task, ctx))
    assert "text=228+West+47th+Street%2C+New+York%2C+NY+10036" in str(gs.calls.last.request.url)
    return hid, out


def _facts(db: Connection, hid: uuid.UUID) -> dict[str, Any]:
    rows = q(
        db,
        """SELECT c.attribute, c.value, v.verdict::text AS verdict, cs.domain AS claim_domain,
                  vs.domain AS check_domain, ar.agent_role::text AS claim_role,
                  vr.agent_role::text AS check_role
             FROM evidence.claims c
             JOIN pipeline.agent_runs ar ON ar.id = c.agent_run_id
             JOIN evidence.snapshots csn ON csn.id = c.snapshot_id
             JOIN evidence.sources cs ON cs.id = csn.source_id
             LEFT JOIN evidence.verifications v ON v.claim_id = c.id
             LEFT JOIN pipeline.agent_runs vr ON vr.id = v.agent_run_id
             LEFT JOIN evidence.snapshots vsn ON vsn.id = v.evidence_snapshot_id
             LEFT JOIN evidence.sources vs ON vs.id = vsn.source_id
            WHERE c.hotel_id = :h AND ar.agent_role = 'system'""",
        h=hid,
    ).all()
    return {r.attribute: r for r in rows}  # station facts: any one of the three


@respx.mock(assert_all_called=False)
def test_agreeing_geocoders_claim_and_support(
    respx_mock: respx.MockRouter, db: Connection, tmp_path: Path
) -> None:
    hid, out = _run(respx_mock, db, tmp_path, NOMINATIM_NEAR)
    assert out.ok and out.claims_written == 8 and not out.rejections, out
    facts = _facts(db, hid)
    assert set(facts) == {"geo", "neighborhood_id", "walk_minutes", "lines"}
    assert facts["geo"].value == {"lat": 40.75934, "lng": -73.98612}
    verdicts = {a: f.verdict for a, f in facts.items()}
    assert verdicts == {
        "geo": "supports",
        "neighborhood_id": "supports",
        "walk_minutes": "supports",
        "lines": "supports",
    }
    closest = q(
        db,
        "SELECT c.value FROM evidence.claims c JOIN core.v_closest_station s"
        " ON s.place_id = c.entity_id WHERE c.hotel_id = :h AND c.attribute = 'lines'",
        h=hid,
    ).scalar_one()
    assert closest == ["N", "R", "W"]
    assert (
        {f.claim_role for f in facts.values()}
        == {f.check_role for f in facts.values()}
        == {"system"}
    )
    assert (facts["geo"].claim_domain, facts["geo"].check_domain) == (
        "planninglabs.nyc",
        "openstreetmap.org",
    )
    assert (facts["lines"].claim_domain, facts["lines"].check_domain) == ("ny.gov", "mta.info")
    assert (
        facts["neighborhood_id"].value
        == q(db, "SELECT id FROM core.neighborhoods WHERE slug = 'midtown'").scalar()
    )
    place = q(
        db,
        "SELECT kind::text, name, status::text, lines FROM core.nearby_places WHERE hotel_id = :h"
        " ORDER BY distance_m",
        h=hid,
    ).all()
    assert [(p.kind, p.status, p.lines) for p in place] == [
        ("subway_station", "candidate", None)
    ] * 3
    assert place[0].name == "49 St"
    run = q(
        db,
        "SELECT model, status::text, output_summary FROM pipeline.agent_runs WHERE hotel_id = :h AND agent_role = 'system'",
        h=hid,
    ).one()
    assert (run.model, run.status) == ("none", "succeeded")
    assert run.output_summary["claims_written"] == 8
    fetched_by = (
        q(
            db,
            """SELECT DISTINCT sn.fetched_by_run_id FROM evidence.snapshots sn
             JOIN evidence.sources s ON s.id = sn.source_id
            WHERE s.domain IN ('planninglabs.nyc', 'openstreetmap.org')""",
        )
        .scalars()
        .all()
    )
    system_run = q(
        db,
        "SELECT id FROM pipeline.agent_runs WHERE hotel_id = :h AND agent_role = 'system'",
        h=hid,
    ).scalar()
    assert fetched_by == [system_run]


@respx.mock(assert_all_called=False)
def test_disagreeing_geocoders_contradict(
    respx_mock: respx.MockRouter, db: Connection, tmp_path: Path
) -> None:
    hid, out = _run(respx_mock, db, tmp_path, NOMINATIM_FAR)  # ~1.3 km south
    assert out.ok
    assert _facts(db, hid)["geo"].verdict == "contradicts"


@respx.mock(assert_all_called=False)
def test_geosearch_outage_is_retryable(
    respx_mock: respx.MockRouter, db: Connection, tmp_path: Path
) -> None:
    respx_mock.get(url__startswith="https://geosearch.planninglabs.nyc/v2/search").respond(503)
    respx_mock.get(url__startswith="https://nominatim.openstreetmap.org/search").respond(
        200, text=NOMINATIM_NEAR, headers=JSON
    )
    hid = hotel(db)
    _explorer_address(db, tmp_path, hid)
    ctx = RunnerContext(
        conn=db,
        settings=load_settings(),
        neighborhoods=load_neighborhoods(),
        llm=FakeLLM([]),
        fetcher=(_f := make_fetcher(db, tmp_path)),
        snapshots=_f.store,
    )
    out = asyncio.run(SystemRunner().run(TaskInput(hotel_id=hid, agent_role=AgentRole.SYSTEM), ctx))
    assert not out.ok and out.retryable and out.error == "geosearch: http_status"


def test_no_address_claim_is_a_note_not_a_failure(db: Connection, tmp_path: Path) -> None:
    hid = hotel(db)
    ctx = RunnerContext(
        conn=db,
        settings=load_settings(),
        neighborhoods=load_neighborhoods(),
        llm=FakeLLM([]),
        fetcher=(_f := make_fetcher(db, tmp_path)),
        snapshots=_f.store,
    )
    out = asyncio.run(SystemRunner().run(TaskInput(hotel_id=hid, agent_role=AgentRole.SYSTEM), ctx))
    assert out.ok and out.claims_written == 0 and out.notes == ["no address_line1 claim to geocode"]


def test_fragments() -> None:
    assert geosearch_fragment(GEOSEARCH) == '"coordinates":[-73.98612,40.75934]'
    assert nominatim_fragment(NOMINATIM_NEAR) == '"lat":"40.7594740","lon":"-73.9862310"'
    assert nominatim_fragment("[]") is None
    body = "stop_id,stop_name,stop_lat,stop_lon,routes\n127,Times Sq-42 St,40.755290,-73.987495,1 2 3\n"
    assert (
        csv_record(body, Geo(lat=40.75529, lng=-73.987495))
        == "127,Times Sq-42 St,40.755290,-73.987495,1 2 3"
    )
    assert csv_record(body, Geo(lat=40.7553, lng=-73.987495)) is None


@pytest.mark.parametrize(
    ("values", "best"),
    [
        ([], None),
        (["228 West 47th Street"], "228 West 47th Street"),
        (["1 Fake St", "228 W 47th St", "228 West 47th Street"], "228 W 47th St"),
        (["228 W 47th St", "1 Fake St"], "228 W 47th St"),
    ],
)
def test_pick_address(values: list[str], best: str | None) -> None:
    assert pick_address(values) == best


def test_a_human_address_wins_over_the_most_claimed_one() -> None:
    claimed = ["228 W 47th St", "228 West 47th Street"]
    assert pick_address(claimed, human=["1 Times Sq"]) == "1 Times Sq"
    assert pick_address([], human=["1 Times Sq", "2 Times Sq"]) == "2 Times Sq"  # newest


@respx.mock(assert_all_called=False)
def test_system_step_geocodes_the_human_address(
    respx_mock: respx.MockRouter, db: Connection, tmp_path: Path
) -> None:
    gs = respx_mock.get(url__startswith="https://geosearch.planninglabs.nyc/v2/search")
    gs.respond(200, text=GEOSEARCH, headers=JSON)
    respx_mock.get(url__startswith="https://nominatim.openstreetmap.org/search").respond(
        200, text=NOMINATIM_NEAR, headers=JSON
    )
    seed_neighborhoods(db)
    hid = hotel(db)
    _explorer_address(db, tmp_path, hid)
    fetcher = make_fetcher(db, tmp_path)
    line = 'value: "228 W 47th St"'
    snap = fetcher.store.put_human("kp", f"checked on site\n{line}\n")
    out = recorder(db, fetcher.store).record_claim(
        NewClaim(
            hotel_id=hid,
            entity_type=EntityType.HOTEL,
            entity_id=hid,
            attribute="address_line1",
            value="228 W 47th St",
            snapshot_id=snap.id,
            evidence_excerpt=line,
            asserted_by="kp",
        )
    )
    assert isinstance(out, ClaimRef)
    ctx = RunnerContext(
        conn=db,
        settings=load_settings(),
        neighborhoods=load_neighborhoods(),
        llm=FakeLLM([]),
        fetcher=fetcher,
        snapshots=fetcher.store,
    )
    asyncio.run(SystemRunner().run(TaskInput(hotel_id=hid, agent_role=AgentRole.SYSTEM), ctx))
    assert "text=228+W+47th+St%2C+New+York" in str(gs.calls.last.request.url)
