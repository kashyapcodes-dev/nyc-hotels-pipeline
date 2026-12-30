"""Hotel repositories: hotels, their nearby places and room types (the `core` schema).

Each repository takes an open SQLAlchemy Connection; the caller owns the transaction.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Collection, Sequence
from typing import Any

from sqlalchemy import Connection, func, select, text, update
from sqlalchemy import column as sa_column
from sqlalchemy import table as sa_table
from sqlalchemy.dialects.postgresql import insert

from nychotels.domain.base import FrozenModel
from nychotels.domain.ids import dedupe_key, slug
from nychotels.domain.models import (
    SEED_BATCH_PATTERN,
    EntityStatus,
    Geo,
    HotelStatus,
    PlaceKind,
    SeedHotel,
    TaskStatus,
)
from nychotels.domain.parsing.rooms import normalize_room_name
from nychotels.domain.scope import Scope
from nychotels.store.claim_query import LIVE
from nychotels.store.models import (
    Claim,
    Hotel,
    NearbyPlace,
    RoomType,
    Snapshot,
    Source,
    Task,
    Verification,
    closest_station,
)


class HotelRef(FrozenModel):
    id: uuid.UUID
    slug: str
    created: bool


class HotelRow(FrozenModel):
    """Identity of a hotel as gatherers see it (seed hints, never projected columns)."""

    id: uuid.UUID
    slug: str
    name: str
    seed_address: str | None
    status: HotelStatus


class HotelIdentity(FrozenModel):
    """A hotel's name and projected point (None until the gate accepts `geo`)."""

    name: str
    geo: Geo | None


class HotelRepo:
    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    def get(self, hotel_id: uuid.UUID) -> HotelRow:
        row = self.conn.execute(
            select(Hotel.id, Hotel.slug, Hotel.name, Hotel.seed_address, Hotel.status).where(
                Hotel.id == hotel_id
            )
        ).one_or_none()
        if row is None:
            raise LookupError(f"hotel {hotel_id} not found")
        return HotelRow.model_validate(row._mapping)

    def get_by_slug(self, hotel_slug: str) -> HotelRow:
        hotel_id = self.conn.execute(
            select(Hotel.id).where(Hotel.slug == hotel_slug)
        ).scalar_one_or_none()
        if hotel_id is None:
            raise LookupError(f"hotel {hotel_slug!r} not found")
        return self.get(hotel_id)

    def mark_enriching(self, hotel_id: uuid.UUID) -> bool:
        """`discovered` -> `enriching`; True if the status changed."""
        return (
            self.conn.execute(
                update(Hotel)
                .where(Hotel.id == hotel_id, Hotel.status == HotelStatus.DISCOVERED)
                .values(status=HotelStatus.ENRICHING)
            ).rowcount
            == 1
        )

    def mark_verifying(self, hotel_id: uuid.UUID) -> None:
        """`discovered`/`enriching` -> `verifying`; other statuses are left alone."""
        self.conn.execute(
            update(Hotel)
            .where(
                Hotel.id == hotel_id,
                Hotel.status.in_([HotelStatus.DISCOVERED, HotelStatus.ENRICHING]),
            )
            .values(status=HotelStatus.VERIFYING)
        )

    def reopen(self, hotel_id: uuid.UUID, status: HotelStatus) -> None:
        """Put a hotel back to work (`requeue`). Only the gate sets an outcome status."""
        if status not in (HotelStatus.ENRICHING, HotelStatus.VERIFYING):
            raise ValueError(f"reopen cannot set {status}")
        self.conn.execute(update(Hotel).where(Hotel.id == hotel_id).values(status=status))

    def reject(self, hotel_id: uuid.UUID) -> None:
        """A reviewer rejects the hotel (review sets `rejected`; architecture §7)."""
        self.conn.execute(
            update(Hotel).where(Hotel.id == hotel_id).values(status=HotelStatus.REJECTED)
        )

    def workable(self, *, queued_only: bool = False) -> list[HotelRow]:
        """Hotels the pipeline may still act on (in progress, with a live task, or published
        with optional-field work in `v_queue_enrichment`), by slug; with `queued_only`, only
        those with a queued or running task. Never a rejected hotel."""
        live = select(Task.id).where(
            Task.hotel_id == Hotel.id, Task.status.in_([TaskStatus.QUEUED, TaskStatus.RUNNING])
        )
        if queued_only:
            return self._rows(live.exists(), Hotel.status != HotelStatus.REJECTED)
        in_progress = Hotel.status.in_(
            [HotelStatus.DISCOVERED, HotelStatus.ENRICHING, HotelStatus.VERIFYING]
        )
        # optional-field roles (spec 13) also work on published hotels
        queue = sa_table("v_queue_enrichment", sa_column("hotel_id"), schema="pipeline")
        optional = Hotel.id.in_(select(queue.c.hotel_id))
        return self._rows(
            in_progress | live.exists() | optional, Hotel.status != HotelStatus.REJECTED
        )

    def with_evidence_on(self, domain: str, *, excluding: uuid.UUID) -> list[HotelRow]:
        """Other non-rejected hotels with a claim, or a verification check, on a source of
        `domain`: the hotels a promotion of that domain can change."""
        claimed = (
            select(Claim.id)
            .join(Snapshot, Snapshot.id == Claim.snapshot_id)
            .join(Source, Source.id == Snapshot.source_id)
            .where(Claim.hotel_id == Hotel.id, Source.domain == domain)
        )
        checked = (
            select(Verification.id)
            .join(Claim, Claim.id == Verification.claim_id)
            .join(Snapshot, Snapshot.id == Verification.evidence_snapshot_id)
            .join(Source, Source.id == Snapshot.source_id)
            .where(Claim.hotel_id == Hotel.id, Source.domain == domain)
        )
        return self._rows(
            Hotel.id != excluding,
            Hotel.status != HotelStatus.REJECTED,
            claimed.exists() | checked.exists(),
        )

    def all(self) -> list[HotelRow]:
        return self._rows()

    def scoped(self, scope: Scope, only: Collection[uuid.UUID] | None = None) -> list[HotelRow]:
        """Hotels in slug order, limited to `only` (ids) when given, then narrowed by `scope`."""
        wanted = None if only is None else set(only)
        where = [] if scope.seed_batch is None else [Hotel.seed_batch == scope.seed_batch]
        rows = [h for h in self._rows(*where) if wanted is None or h.id in wanted]
        return scope.apply(rows, lambda h: h.slug)

    def in_batch(self, batch: str) -> set[uuid.UUID]:
        """Ids of the hotels loaded with `seed load --batch`."""
        return set(self.conn.execute(select(Hotel.id).where(Hotel.seed_batch == batch)).scalars())

    def _rows(self, *where: Any) -> list[HotelRow]:
        query = (
            select(Hotel.id, Hotel.slug, Hotel.name, Hotel.seed_address, Hotel.status)
            .where(*where)
            .order_by(Hotel.slug)
        )
        return [HotelRow.model_validate(r._mapping) for r in self.conn.execute(query)]

    def untouched(self) -> bool:
        """True when no claim and no task exists: a run from here can be replayed."""
        used = self.conn.execute(
            select(select(Claim.id).exists() | select(Task.id).exists())
        ).scalar_one()
        return not used

    def add_seeded(self, seed: SeedHotel, batch: str | None = None) -> HotelRef:
        """Insert a `discovered` hotel from the seed, tagged with `batch` (`seed_batch`);
        no-op if its dedupe_key exists (an existing hotel is never modified).
        `seed.seed_geo` is ignored: it is a convert-time dedupe hint only."""
        if batch is not None and not re.fullmatch(SEED_BATCH_PATTERN, batch):
            raise ValueError(f"seed batch {batch!r} must match {SEED_BATCH_PATTERN}")
        key = dedupe_key(seed.name, seed.address)
        existing = self.conn.execute(
            select(Hotel.id, Hotel.slug).where(Hotel.dedupe_key == key)
        ).one_or_none()
        if existing is not None:
            return HotelRef(id=existing.id, slug=existing.slug, created=False)
        hotel_slug = self._free_slug(slug(seed.name))
        row = self.conn.execute(
            insert(Hotel)
            .values(
                slug=hotel_slug,
                dedupe_key=key,
                name=seed.name,
                seed_address=seed.address,
                seed_batch=batch,
                status=HotelStatus.DISCOVERED,
            )
            .returning(Hotel.id)
        ).one()
        return HotelRef(id=row.id, slug=hotel_slug, created=True)

    def point(self, hotel_id: uuid.UUID) -> Geo | None:
        """The hotel's projected point, None until the gate accepts `geo`."""
        row = self.conn.execute(
            select(Hotel.lat, Hotel.lng).where(Hotel.id == hotel_id)
        ).one_or_none()
        if row is None or row.lat is None or row.lng is None:
            return None
        return Geo(lat=float(row.lat), lng=float(row.lng))

    def identities(self) -> list[HotelIdentity]:
        """Name and projected point of every hotel (bulk-import dedupe, spec 11)."""
        rows = self.conn.execute(select(Hotel.name, Hotel.lat, Hotel.lng).order_by(Hotel.slug))
        return [
            HotelIdentity(
                name=r.name,
                geo=None
                if r.lat is None or r.lng is None
                else Geo(lat=float(r.lat), lng=float(r.lng)),
            )
            for r in rows
        ]

    def _free_slug(self, base: str) -> str:
        taken = set(
            self.conn.execute(select(Hotel.slug).where(Hotel.slug.like(f"{base}%"))).scalars()
        )
        if base not in taken:
            return base
        n = 2
        while f"{base}-{n}" in taken:
            n += 1
        return f"{base}-{n}"

    def count(self) -> int:
        return self.conn.execute(select(func.count()).select_from(Hotel)).scalar_one()


class NearbyPlaceRepo:
    """core.nearby_places identity rows. Attribute columns are the gate's (projected)."""

    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    def add_candidate(self, hotel_id: uuid.UUID, kind: PlaceKind, name: str) -> uuid.UUID:
        """Insert a `candidate` row (identity only); returns the existing id if present.

        A station name can belong to several rows (one per complex): the closest one is returned.
        """
        existing = (
            select(NearbyPlace.id)
            .where(
                NearbyPlace.hotel_id == hotel_id, NearbyPlace.kind == kind, NearbyPlace.name == name
            )
            .order_by(NearbyPlace.distance_m.nulls_last(), NearbyPlace.mta_complex_id)
            .limit(1)
        )
        stmt = insert(NearbyPlace).values(hotel_id=hotel_id, kind=kind, name=name)
        if kind == PlaceKind.SUBWAY_STATION:
            found = self.conn.execute(existing).scalar_one_or_none()
            if found is not None:
                return found
        else:
            # literal predicate: a bound parameter cannot infer the partial index
            stmt = stmt.on_conflict_do_nothing(
                index_elements=["hotel_id", "kind", "name"],
                index_where=text("kind <> 'subway_station'"),
            )
        new_id = self.conn.execute(stmt.returning(NearbyPlace.id)).scalar_one_or_none()
        return new_id if new_id is not None else self.conn.execute(existing).scalar_one()

    def closest_station(self, hotel_id: uuid.UUID) -> uuid.UUID | None:
        """The station the hotel is judged on (`core.v_closest_station`); None when none."""
        v = closest_station.c
        return self.conn.execute(
            select(v.place_id).where(v.hotel_id == hotel_id)
        ).scalar_one_or_none()

    def current_complexes(self, hotel_id: uuid.UUID) -> set[str]:
        """Complex ids of the hotel's current subway rows (those with a distance)."""
        found = self.conn.execute(
            select(NearbyPlace.mta_complex_id).where(
                NearbyPlace.hotel_id == hotel_id,
                NearbyPlace.kind == PlaceKind.SUBWAY_STATION,
                NearbyPlace.distance_m.is_not(None),
            )
        ).scalars()
        return {c for c in found if c is not None}

    def station_at(self, hotel_id: uuid.UUID, rank: int) -> uuid.UUID | None:
        """The current station at this position (1 = closest) by distance, then complex id."""
        return self.conn.execute(
            select(NearbyPlace.id)
            .where(
                NearbyPlace.hotel_id == hotel_id,
                NearbyPlace.kind == PlaceKind.SUBWAY_STATION,
                NearbyPlace.distance_m.is_not(None),
            )
            .order_by(NearbyPlace.distance_m, NearbyPlace.mta_complex_id)
            .offset(rank - 1)
            .limit(1)
        ).scalar_one_or_none()

    def sync_stations(
        self, hotel_id: uuid.UUID, stations: Sequence[tuple[str, str, float]]
    ) -> tuple[list[uuid.UUID], list[uuid.UUID]]:
        """Make `stations` (complex id, name, distance in metres; nearest first, one per
        complex) the hotel's current subway rows. A row is matched by complex id, else a row
        without one (made before stations had ids) by name, else inserted. Every other subway
        row loses its distance. Returns the ids in the order of `stations`, and the other
        rows' ids."""
        rows = self.conn.execute(
            select(NearbyPlace.id, NearbyPlace.name, NearbyPlace.mta_complex_id)
            .where(NearbyPlace.hotel_id == hotel_id, NearbyPlace.kind == PlaceKind.SUBWAY_STATION)
            .order_by(NearbyPlace.created_at, NearbyPlace.id)
        ).all()
        by_complex = {r.mta_complex_id: r.id for r in rows if r.mta_complex_id is not None}
        unidentified = {r.name: r.id for r in rows if r.mta_complex_id is None}
        ids: list[uuid.UUID] = []
        for complex_id, name, distance_m in stations:
            values = {"name": name, "mta_complex_id": complex_id, "distance_m": distance_m}
            place_id = by_complex.get(complex_id) or unidentified.pop(name, None)
            if place_id is None:
                place_id = self.conn.execute(
                    insert(NearbyPlace)
                    .values(hotel_id=hotel_id, kind=PlaceKind.SUBWAY_STATION, **values)
                    .returning(NearbyPlace.id)
                ).scalar_one()
            else:
                self.conn.execute(
                    update(NearbyPlace).where(NearbyPlace.id == place_id).values(**values)
                )
            ids.append(place_id)
        others = [r.id for r in rows if r.id not in ids]
        if others:
            self.conn.execute(
                update(NearbyPlace).where(NearbyPlace.id.in_(others)).values(distance_m=None)
            )
        return ids, others

    def identity(self, place_id: uuid.UUID) -> tuple[PlaceKind, str]:
        """(kind, name) of a place row."""
        found = self.conn.execute(
            select(NearbyPlace.kind, NearbyPlace.name).where(NearbyPlace.id == place_id)
        ).one_or_none()
        if found is None:
            raise LookupError(f"nearby place {place_id} not found")
        return found.kind, found.name

    def local_places(self, hotel_id: uuid.UUID) -> list[PlaceRow]:
        """The hotel's non-subway place rows (spec 15), by kind then name."""
        rows = self.conn.execute(
            select(NearbyPlace.id, NearbyPlace.kind, NearbyPlace.name)
            .where(NearbyPlace.hotel_id == hotel_id, NearbyPlace.kind != PlaceKind.SUBWAY_STATION)
            .order_by(NearbyPlace.kind, NearbyPlace.name)
        )
        return [PlaceRow.model_validate(r._mapping) for r in rows]

    def with_live_claims(self, place_ids: Sequence[uuid.UUID]) -> set[uuid.UUID]:
        """Which of these places still have a live (not rejected or superseded) claim."""
        if not place_ids:
            return set()
        return set(
            self.conn.execute(
                select(Claim.entity_id)
                .where(
                    Claim.entity_id.in_(list(place_ids)),
                    LIVE,
                )
                .distinct()
            ).scalars()
        )


class PlaceRow(FrozenModel):
    id: uuid.UUID
    kind: PlaceKind
    name: str


class RoomTypeRow(FrozenModel):
    id: uuid.UUID
    name: str
    status: EntityStatus


class RoomTypeRepo:
    """core.room_types identity rows. Attribute columns and `status` are the gate's."""

    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    def for_hotel(self, hotel_id: uuid.UUID) -> list[RoomTypeRow]:
        rows = self.conn.execute(
            select(RoomType.id, RoomType.name, RoomType.status)
            .where(RoomType.hotel_id == hotel_id)
            .order_by(RoomType.created_at, RoomType.name)
        )
        return [RoomTypeRow.model_validate(r._mapping) for r in rows]

    def add_candidate(self, hotel_id: uuid.UUID, name: str) -> uuid.UUID:
        """The `candidate` row for this room type; an existing row with the same normalized
        name is reused (a re-run never duplicates a type)."""
        wanted = normalize_room_name(name)
        for row in self.for_hotel(hotel_id):
            if normalize_room_name(row.name) == wanted:
                return row.id
        return self.conn.execute(
            insert(RoomType).values(hotel_id=hotel_id, name=name).returning(RoomType.id)
        ).scalar_one()

    def identity(self, room_type_id: uuid.UUID) -> tuple[None, str]:
        """(no kind, name) of a room type: the same shape as `NearbyPlaceRepo.identity`."""
        return None, self.name(room_type_id)

    def name(self, room_type_id: uuid.UUID) -> str:
        found = self.conn.execute(
            select(RoomType.name).where(RoomType.id == room_type_id)
        ).scalar_one_or_none()
        if found is None:
            raise LookupError(f"room type {room_type_id} not found")
        return found
