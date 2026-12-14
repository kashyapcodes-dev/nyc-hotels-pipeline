"""Repositories: claim provenance + dedupe, seed idempotency, db init idempotency."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
import yaml
from conftest import db_url_for_tests, recreate_database
from helpers import make_hotel, make_run, make_snapshot, q
from pydantic import TypeAdapter
from sqlalchemy import Connection

from nychotels.domain.models import (
    AgentRole,
    AgentRunEnd,
    AgentRunStart,
    EntityType,
    NewClaim,
    RunStatus,
    SeedHotel,
)
from nychotels.store.db import init_db
from nychotels.store.evidence_repo import ClaimRejectedError, ClaimRepo
from nychotels.store.hotel_repo import HotelRepo
from nychotels.store.pipeline_repo import AgentRunRepo

SEED = Path(__file__).resolve().parents[1] / "data" / "seed" / "hotels_20.yaml"
PAGE = "Hotel Edison\n228 West 47th Street,   New York\nLines: N Q R"


def texts(snapshot_id: int) -> str:
    return PAGE


def claim(hotel_id: uuid.UUID, snap: int, **kw: object) -> NewClaim:
    data: dict[str, object] = {
        "hotel_id": hotel_id,
        "entity_type": EntityType.HOTEL,
        "entity_id": hotel_id,
        "attribute": "address_line1",
        "value": "228 West 47th Street",
        "snapshot_id": snap,
        "evidence_excerpt": "228 West 47th Street, New York",
    }
    return NewClaim.model_validate(data | kw)


# --------------------------------------------------------------------------- #
# ClaimRepo
# --------------------------------------------------------------------------- #
def test_claim_requires_excerpt_in_snapshot(db: Connection) -> None:
    h = make_hotel(db)
    run = make_run(db, "explorer", h)
    snap = make_snapshot(db, "https://edison.example", "edison.example")
    repo = ClaimRepo(db, texts)

    with pytest.raises(ClaimRejectedError, match="excerpt not found"):
        repo.add(claim(h, snap, agent_run_id=run, evidence_excerpt="229 West 47th Street"))
    ref = repo.add(
        claim(h, snap, agent_run_id=run, evidence_excerpt="West 47th  Street,\nNew York")
    )
    assert ref.created  # whitespace-normalized match


def test_claim_rejects_unknown_field_and_bad_value(db: Connection) -> None:
    h = make_hotel(db)
    run = make_run(db, "explorer", h)
    snap = make_snapshot(db, "https://edison.example", "edison.example")
    repo = ClaimRepo(db, texts)
    with pytest.raises(ClaimRejectedError, match="invalid claim"):
        repo.add(claim(h, snap, agent_run_id=run, attribute="star_rating", value=4))
    with pytest.raises(ClaimRejectedError, match="invalid claim"):
        repo.add(claim(h, snap, agent_run_id=run, attribute="postal_code", value="NYC"))
    with pytest.raises(ClaimRejectedError, match="unknown agent run"):
        repo.add(claim(h, snap, agent_run_id=uuid.uuid4()))


def test_claim_needs_exactly_one_author() -> None:
    with pytest.raises(ValueError, match="exactly one author"):
        claim(uuid.uuid4(), 1)
    with pytest.raises(ValueError, match="exactly one author"):
        claim(uuid.uuid4(), 1, agent_run_id=uuid.uuid4(), asserted_by="me")


def test_claim_dedupe_by_entity_attribute_value_snapshot_role(db: Connection) -> None:
    h = make_hotel(db)
    explorer_a, explorer_b = make_run(db, "explorer", h), make_run(db, "explorer", h)
    system = make_run(db, "system", h)
    snap = make_snapshot(db, "https://edison.example", "edison.example")
    other_snap = make_snapshot(db, "https://edison.example/2", "edison.example")
    repo = ClaimRepo(db, texts)

    first = repo.add(claim(h, snap, agent_run_id=explorer_a))
    assert first.created
    # same role, different run -> no-op
    assert repo.add(claim(h, snap, agent_run_id=explorer_b)) == first.model_copy(
        update={"created": False}
    )
    # different author role, snapshot, or value -> new claim
    assert repo.add(claim(h, snap, agent_run_id=system)).created
    assert repo.add(claim(h, other_snap, agent_run_id=explorer_a)).created
    assert repo.add(claim(h, snap, agent_run_id=explorer_a, value="228 W 47th St")).created
    # humans dedupe among humans
    human = repo.add(claim(h, snap, asserted_by="reviewer-1"))
    assert human.created
    assert not repo.add(claim(h, snap, asserted_by="reviewer-2")).created

    count = q(db, "SELECT count(*) FROM evidence.claims WHERE hotel_id = :h", h=h).scalar_one()
    assert count == 5


def test_a_superseded_claim_does_not_block_a_rerun(db: Connection) -> None:
    h = make_hotel(db)
    system, rerun = make_run(db, "system", h), make_run(db, "system", h)
    snap = make_snapshot(db, "https://edison.example", "edison.example")
    repo = ClaimRepo(db, texts)
    first = repo.add(claim(h, snap, agent_run_id=system))
    repo.supersede_for_role(h, AgentRole.SYSTEM)  # `requeue` retires the role's claims
    again = repo.add(claim(h, snap, agent_run_id=rerun))
    assert again.created and again.id != first.id  # same value, but now live


def test_claim_value_stored_canonical(db: Connection) -> None:
    h = make_hotel(db)
    run = make_run(db, "system", h)
    snap = make_snapshot(db, "https://mta.example", "mta.example", "transit_authority")
    place = q(
        db,
        "INSERT INTO core.nearby_places (hotel_id, kind, name) VALUES (:h, 'subway_station', 'X') RETURNING id",
        h=h,
    ).scalar_one()
    repo = ClaimRepo(db, texts)
    nc = claim(
        h,
        snap,
        agent_run_id=run,
        entity_type=EntityType.NEARBY_PLACE,
        entity_id=place,
        attribute="lines",
        value=["r", "N", "Q", "N"],
        evidence_excerpt="Lines: N Q R",
    )
    ref = repo.add(nc)
    assert q(db, "SELECT value FROM evidence.claims WHERE id = :c", c=ref.id).scalar_one() == [
        "N",
        "Q",
        "R",
    ]
    assert not repo.add(nc.model_copy(update={"value": ["Q", "R", "N"]})).created


# --------------------------------------------------------------------------- #
# HotelRepo / seed
# --------------------------------------------------------------------------- #
def test_seed_file_is_valid_and_load_is_idempotent(db: Connection) -> None:
    seeds = TypeAdapter(list[SeedHotel]).validate_python(yaml.safe_load(SEED.read_text()))
    assert len(seeds) == 20
    repo = HotelRepo(db)
    first = [repo.add_seeded(s) for s in seeds]
    assert all(r.created for r in first)
    assert len({r.slug for r in first}) == 20
    second = [repo.add_seeded(s) for s in seeds]
    assert not any(r.created for r in second)
    assert [r.id for r in first] == [r.id for r in second]
    assert repo.count() == 20
    row = q(
        db,
        "SELECT status, name, seed_address, address_line1 FROM core.hotels WHERE slug = 'hotel-edison'",
    ).one()
    assert row.status == "discovered" and row.address_line1 is None  # gate projects later


def test_seed_slug_collision(db: Connection) -> None:
    repo = HotelRepo(db)
    a = repo.add_seeded(SeedHotel(name="Hotel X", address="1 A St"))
    b = repo.add_seeded(SeedHotel(name="Hotel X", address="2 B St"))
    assert (a.slug, b.slug) == ("hotel-x", "hotel-x-2")


# --------------------------------------------------------------------------- #
# init_db
# --------------------------------------------------------------------------- #
def test_init_db_is_idempotent_and_applies_migrations_once(tmp_path: Path) -> None:
    engine = recreate_database(db_url_for_tests("_test_init"))
    try:
        empty = tmp_path / "none"
        empty.mkdir()
        assert init_db(engine, migrations_dir=empty) == ["000_schema"]
        assert init_db(engine, migrations_dir=empty) == []

        mig = tmp_path / "mig"
        mig.mkdir()
        (mig / "001_probe.sql").write_text("CREATE TABLE public.probe (x int);")
        assert init_db(engine, migrations_dir=mig) == ["001_probe"]
        assert init_db(engine, migrations_dir=mig) == []
    finally:
        engine.dispose()


# --------------------------------------------------------------------------- #
# Agent runs (the store side of the harness RunLog)
# --------------------------------------------------------------------------- #
def test_agent_run_start_and_finish(db: Connection) -> None:
    hotel = make_hotel(db)
    repo = AgentRunRepo(db)
    run_id = repo.start(
        AgentRunStart(
            agent_role=AgentRole.EXPLORER,
            agent_version="v1",
            prompt_version="p1",
            model="claude-sonnet-5-5",
            trace_id="a" * 32,
            span_id="b" * 16,
            hotel_id=hotel,
        )
    )
    row = q(db, "SELECT status, ended_at FROM pipeline.agent_runs WHERE id = :id", id=run_id).one()
    assert row.status == "running" and row.ended_at is None

    end = AgentRunEnd(
        status=RunStatus.SUCCEEDED,
        input_tokens=10,
        output_tokens=5,
        cache_read_tokens=3,
        cache_write_tokens=2,
        tool_calls=1,
        web_search_requests=2,
        cost_usd=0.0123,
        output_summary={"replayed": True, "turns": 2},
    )
    repo.finish(run_id, end)
    row = q(db, "SELECT * FROM pipeline.agent_runs WHERE id = :id", id=run_id).one()
    assert row.status == "succeeded" and row.ended_at is not None and row.latency_ms >= 0
    assert (row.input_tokens, row.cache_read_tokens, row.tool_calls) == (10, 3, 1)
    assert row.web_search_requests == 2
    assert float(row.cost_usd) == 0.0123 and row.output_summary == {"replayed": True, "turns": 2}

    with pytest.raises(ValueError, match="not running"):
        repo.finish(run_id, end)  # exactly one finalization per run
