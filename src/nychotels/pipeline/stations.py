"""A hotel's closest subway stations: rows, claims, cross-checks and retirement.

The stations are the `STATION_COUNT` closest complexes of the stations dataset
(`sources/subway.py`). A station's row is identified by its complex, so a rerun reuses it.
A station that left the set keeps its row without a distance, and its claims are superseded.
Rank is not stored: it is the order of `distance_m`.

The system step records them as it locates a hotel (`record_stations`); `backfill` gives hotels
published before that their 2nd and 3rd station without a model or a network request.
"""

from __future__ import annotations

import csv
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import JsonValue
from sqlalchemy import Connection

from nychotels.domain.models import (
    AgentRole,
    AgentRunEnd,
    AgentRunStart,
    EntityType,
    Geo,
    HotelStatus,
    NewClaim,
    RunStatus,
)
from nychotels.evidence.record import Recorder
from nychotels.harness.agent import NO_TRACE
from nychotels.harness.tracing import current_span_id, current_trace_id, span
from nychotels.paths import PROJECT_ROOT
from nychotels.pipeline import gate
from nychotels.pipeline.claim_tally import ClaimTally
from nychotels.sources.snapshots import SnapshotStore
from nychotels.sources.subway import Candidate, Dataset, register_datasets, station_candidates
from nychotels.store.evidence_repo import ClaimReader, ClaimWriter
from nychotels.store.hotel_repo import HotelRepo, NearbyPlaceRepo
from nychotels.store.pipeline_repo import AgentRunRepo

STATION_COUNT = 3
BACKFILL_VERSION = "stations-backfill-1"


def record_stations(
    conn: Connection,
    store: SnapshotStore,
    hotel_id: uuid.UUID,
    point: Geo,
    tally: ClaimTally,
    *,
    keep_closest_claims: bool = False,
) -> None:
    """Make the stations closest to `point` the hotel's stations and claim each one's
    `walk_minutes` and `lines`, cross-checked against the GTFS dataset. With
    `keep_closest_claims`, the closest station's row is synced but nothing is claimed or
    checked for it, so what is already published about it stays as it is."""
    snaps = register_datasets(store)
    candidates = station_candidates(point, STATION_COUNT)
    ids, departed = NearbyPlaceRepo(conn).sync_stations(
        hotel_id,
        [(c.station.complex_id, c.station.name, c.station.distance_m) for c in candidates],
    )
    ClaimWriter(conn).supersede_entities(departed)
    bodies = {ds: store.raw(snap.id) for ds, snap in snaps.items()}
    for rank, (place_id, candidate) in enumerate(zip(ids, candidates, strict=True)):
        if rank == 0 and keep_closest_claims:
            continue
        station, other = candidate
        quote = csv_record(bodies[Dataset.STATIONS], station.geo)
        quote2 = csv_record(bodies[Dataset.GTFS], other.geo)
        why = _rationale(candidate)
        facts: list[tuple[str, JsonValue, JsonValue]] = [
            ("walk_minutes", station.walk_minutes, other.walk_minutes),
            ("lines", list(station.lines), list(other.lines)),
        ]
        for attribute, value, observed in facts:
            claim_id = tally.claim(
                NewClaim(
                    hotel_id=hotel_id,
                    entity_type=EntityType.NEARBY_PLACE,
                    entity_id=place_id,
                    attribute=attribute,
                    value=value,
                    snapshot_id=snaps[Dataset.STATIONS].id,
                    evidence_excerpt=quote or "(no station record)",
                    agent_run_id=tally.run_id,
                )
            )
            tally.check(claim_id, observed, quote2, snaps[Dataset.GTFS].id, why)


@dataclass
class BackfillReport:
    """What the backfill did with each published hotel, by slug."""

    recorded: list[str] = field(default_factory=list[str])  # gained its stations
    skipped: list[str] = field(default_factory=list[str])  # already had exactly these
    left: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])  # and why


class _Left(Exception):
    """Why a hotel stays as it is; raised inside its transaction, which rolls back."""


def backfill(deps: gate.GateDeps, *, snapshot_dir: Path = PROJECT_ROOT) -> BackfillReport:
    """Record the stations of every published hotel from its accepted point, in slug order,
    one transaction each, through the additive gate. What is published about the closest
    station is not touched; a hotel where that cannot be kept is left and reported."""
    with deps.engine.connect() as conn:
        hotels = [h for h in HotelRepo(conn).all() if h.status is HotelStatus.PUBLISHED]
    report = BackfillReport()
    for hotel in hotels:
        try:
            traced = span("stage.backfill_stations", hotel_id=str(hotel.id))
            with traced, deps.engine.begin() as conn:
                store = SnapshotStore(conn, deps.sources, base_dir=snapshot_dir)
                added = _backfill_hotel(conn, store, hotel.id, deps)
        except (_Left, gate.GateRefused) as e:
            why = f"gate refused: {e}" if isinstance(e, gate.GateRefused) else str(e)
            report.left.append((hotel.slug, why))
        else:
            (report.recorded if added else report.skipped).append(hotel.slug)
    return report


def _backfill_hotel(
    conn: Connection, store: SnapshotStore, hotel_id: uuid.UUID, deps: gate.GateDeps
) -> bool:
    """False when the hotel already has exactly its candidates (nothing is written)."""
    point = HotelRepo(conn).point(hotel_id)
    if point is None:
        raise _Left("no accepted location")
    candidates = station_candidates(point, STATION_COUNT)
    wanted = {c.station.complex_id for c in candidates}
    if NearbyPlaceRepo(conn).current_complexes(hotel_id) == wanted:
        return False
    if not _published_on(conn, store, hotel_id, candidates[0]):
        raise _Left("the published station is not the computed closest")
    runs = AgentRunRepo(conn)
    run_id = runs.start(
        AgentRunStart(
            agent_role=AgentRole.SYSTEM,
            agent_version=BACKFILL_VERSION,
            prompt_version="none",
            model="none",
            trace_id=current_trace_id() or NO_TRACE,
            span_id=current_span_id(),
            hotel_id=hotel_id,
        )
    )
    tally = ClaimTally(Recorder(conn, store.text, deps.scoring), run_id=run_id)
    record_stations(conn, store, hotel_id, point, tally, keep_closest_claims=True)
    runs.finish(run_id, AgentRunEnd(status=RunStatus.SUCCEEDED, output_summary=tally.summary()))
    gate.evaluate(hotel_id, deps, additive_to=conn)
    return True


def _published_on(
    conn: Connection, store: SnapshotStore, hotel_id: uuid.UUID, closest: Candidate
) -> bool:
    """Whether the hotel's current station is `closest`: a live system claim on it quotes
    exactly that stop's record. Names are not enough (same-named complexes exist)."""
    place = NearbyPlaceRepo(conn).closest_station(hotel_id)
    stations = register_datasets(store)[Dataset.STATIONS]
    record = csv_record(store.raw(stations.id), closest.station.geo)
    return any(
        c.entity_id == place and c.author_role is AgentRole.SYSTEM and c.evidence_excerpt == record
        for c in ClaimReader(conn).live_for_hotel(hotel_id)
    )


def csv_record(body: str, point: Geo) -> str | None:
    """The CSV line whose fields include exactly this stop's latitude and longitude."""
    for line in body.splitlines():
        numbers: set[float] = set()
        for cell in next(csv.reader([line]), []):
            try:
                numbers.add(float(cell))
            except ValueError:
                continue
        if point.lat in numbers and point.lng in numbers:
            return line
    return None


def _rationale(candidate: Candidate) -> str:
    other = candidate.check
    return (
        f"GTFS {other.name}, {other.distance_m:.0f} m "
        "(same publisher as the stations dataset: a consistency check)"
    )
