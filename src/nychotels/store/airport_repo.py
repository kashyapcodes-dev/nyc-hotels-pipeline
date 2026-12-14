"""`core.hotel_airport_access` and the hotels it is computed for (spec 16). Written only by
`pipeline/airports.py`; never touches claims, tasks or any projected hotel column."""

from __future__ import annotations

import json
import uuid
from collections import defaultdict
from typing import Any

from pydantic import BaseModel, ConfigDict
from sqlalchemy import Connection, text

from nychotels.domain.models import AccessMode, Airport
from nychotels.domain.routing import AccessRow


class HotelPoint(BaseModel):
    """A published hotel with its accepted coordinates."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    slug: str
    lat: float
    lng: float


_ELIGIBLE = """
SELECT h.id, h.slug, h.lat::float AS lat, h.lng::float AS lng
  FROM core.hotels h
 WHERE h.status = 'published' AND h.lat IS NOT NULL AND h.lng IS NOT NULL
   AND EXISTS (SELECT 1 FROM evidence.claims c
                WHERE c.entity_type = 'hotel' AND c.entity_id = h.id
                  AND c.attribute = 'geo' AND c.status = 'accepted')
"""
_COLS = (
    "airport::text AS airport, mode::text AS mode, minutes, transfers, route_summary,"
    " geo_lat::float AS geo_lat, geo_lng::float AS geo_lng, computed_at, method_version,"
    " feed_versions, reference_departure"
)


class AirportAccessRepo:
    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    def eligible(self, slug: str | None = None) -> list[HotelPoint]:
        """Published hotels with accepted geo, by slug (one hotel with `slug`)."""
        sql = _ELIGIBLE + (" AND h.slug = :slug" if slug else "") + " ORDER BY h.slug"
        rows = self.conn.execute(text(sql), {"slug": slug} if slug else {})
        return [HotelPoint.model_validate(r._mapping) for r in rows]

    def status_of(self, slug: str) -> str | None:
        return self.conn.execute(
            text("SELECT status::text FROM core.hotels WHERE slug = :s"), {"s": slug}
        ).scalar_one_or_none()

    def rows_by_hotel(self) -> dict[uuid.UUID, list[AccessRow]]:
        out: dict[uuid.UUID, list[AccessRow]] = defaultdict(list)
        sql = f"SELECT hotel_id, {_COLS} FROM core.hotel_airport_access ORDER BY hotel_id, airport, mode"
        for r in self.conn.execute(text(sql)):
            m: dict[str, Any] = dict(r._mapping)
            out[m.pop("hotel_id")].append(AccessRow.model_validate(m))
        return out

    def rows(self, hotel_id: uuid.UUID) -> list[AccessRow]:
        return self.rows_by_hotel().get(hotel_id, [])

    def replace(self, hotel_id: uuid.UUID, rows: list[AccessRow]) -> None:
        """Swap all of a hotel's rows for `rows` in the caller's transaction."""
        self.conn.execute(
            text("DELETE FROM core.hotel_airport_access WHERE hotel_id = :h"), {"h": hotel_id}
        )
        for r in rows:
            self.conn.execute(
                text(
                    "INSERT INTO core.hotel_airport_access (hotel_id, airport, mode, minutes,"
                    " transfers, route_summary, geo_lat, geo_lng, computed_at, method_version,"
                    " feed_versions, reference_departure) VALUES (:h, CAST(:airport AS core.airport),"
                    " CAST(:mode AS core.access_mode), :minutes, :transfers, :route_summary,"
                    " :geo_lat, :geo_lng, :computed_at, :method_version,"
                    " CAST(:feed_versions AS jsonb), :reference_departure)"
                ),
                {
                    "h": hotel_id,
                    "airport": Airport(r.airport).value,
                    "mode": AccessMode(r.mode).value,
                    "minutes": r.minutes,
                    "transfers": r.transfers,
                    "route_summary": r.route_summary,
                    "geo_lat": r.geo_lat,
                    "geo_lng": r.geo_lng,
                    "computed_at": r.computed_at,
                    "method_version": r.method_version,
                    "feed_versions": _json(r.feed_versions),
                    "reference_departure": r.reference_departure,
                },
            )


def _json(value: dict[str, Any]) -> str:
    return json.dumps(value, sort_keys=True)
