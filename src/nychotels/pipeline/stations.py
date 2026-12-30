"""A hotel's closest subway stations: rows, claims, cross-checks and retirement.

The stations are the `STATION_COUNT` closest complexes of the stations dataset
(`sources/subway.py`). A station's row is identified by its complex, so a rerun reuses it.
A station that left the set keeps its row without a distance, and its claims are superseded.
Rank is not stored: it is the order of `distance_m`.
"""

from __future__ import annotations

import csv
import uuid

from pydantic import JsonValue

from nychotels.domain.models import EntityType, Geo, NewClaim
from nychotels.pipeline.claim_tally import ClaimTally
from nychotels.pipeline.roles import RunnerContext
from nychotels.sources.subway import Candidate, Dataset, register_datasets, station_candidates
from nychotels.store.evidence_repo import ClaimWriter
from nychotels.store.hotel_repo import NearbyPlaceRepo

STATION_COUNT = 3


def record_stations(
    hotel_id: uuid.UUID,
    point: Geo,
    ctx: RunnerContext,
    tally: ClaimTally,
    *,
    keep_closest_claims: bool = False,
) -> None:
    """Make the stations closest to `point` the hotel's stations and claim each one's
    `walk_minutes` and `lines`, cross-checked against the GTFS dataset. With
    `keep_closest_claims`, the closest station's row is synced but nothing is claimed or
    checked for it, so what is already published about it stays as it is."""
    snaps = register_datasets(ctx.fetcher.store)
    candidates = station_candidates(point, STATION_COUNT)
    ids, departed = NearbyPlaceRepo(ctx.conn).sync_stations(
        hotel_id,
        [(c.station.complex_id, c.station.name, c.station.distance_m) for c in candidates],
    )
    ClaimWriter(ctx.conn).supersede_entities(departed)
    bodies = {ds: ctx.snapshots.raw(snap.id) for ds, snap in snaps.items()}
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
