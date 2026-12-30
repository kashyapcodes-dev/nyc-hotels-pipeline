"""The `system` role runner: deterministic location facts, no LLM (`model = 'none'`).

From the hotel's claimed street address (a reviewer's live `address_line1` if there is one,
else the explorer's; plus its ZIP if claimed), one system run:

1. geocodes with GeoSearch (primary) and Nominatim (cross-check), both through the fetcher,
   so each response is a snapshot;
2. claims `geo` and `neighborhood_id` from the GeoSearch snapshot (the quote is the matched
   coordinates fragment; the neighborhood is the NTA polygon containing that point);
3. records the three closest subway stations (`pipeline/stations.py`: rows, `walk_minutes`
   and `lines` claims from the stations dataset);
4. cross-checks each claim against the second source through `record_check`, which
   derives the verdict: `geo`/`neighborhood_id` from the Nominatim point, each station's
   facts from the GTFS dataset. Both subway datasets are MTA-published, so that check is
   consistency, not independence.

All writes go through `evidence/record.py`. The system run may verify only its own claims
(the `verifications_independent` trigger enforces it). The seed address is never used.
"""

from __future__ import annotations

import re
import uuid
from collections import Counter
from collections.abc import Sequence

from pydantic import JsonValue

from nychotels.domain.models import (
    AgentRole,
    EntityType,
    Geo,
    NewClaim,
)
from nychotels.domain.text import normalize_address
from nychotels.pipeline.claim_tally import ClaimTally
from nychotels.pipeline.code_runner import CodeRunner
from nychotels.pipeline.roles import RunnerContext, TaskInput
from nychotels.pipeline.stations import record_stations
from nychotels.sources.geocode import Geocode, GeocodeMiss, GeoSearch, Nominatim, distance_m
from nychotels.sources.neighborhoods import neighborhood_for
from nychotels.store.catalog_repo import NeighborhoodRepo
from nychotels.store.evidence_repo import ClaimRepo

SYSTEM_VERSION = "system-1"
RETRYABLE_MISSES = frozenset({"dns", "network", "http_status", "run_cap"})
MAX_FRAGMENT = 300  # chars; a quote is a record fragment, not a body


# --------------------------------------------------------------------------- #
# Quote fragments (pure)
# --------------------------------------------------------------------------- #
def geosearch_fragment(body: str) -> str | None:
    """`"coordinates": [lng, lat]` of the first feature, as written in the response."""
    m = re.search(r'"coordinates"\s*:\s*\[[^\]]*\]', body)
    return m.group(0) if m else None


def nominatim_fragment(body: str) -> str | None:
    """The first result's `"lat": "..."` through `"lon": "..."`, as written."""
    lat = re.search(r'"lat"\s*:\s*"[^"]*"', body)
    lon = re.search(r'"lon"\s*:\s*"[^"]*"', body)
    if lat is None or lon is None:
        return None
    start, end = min(lat.start(), lon.start()), max(lat.end(), lon.end())
    return body[start:end] if end - start <= MAX_FRAGMENT else None


def pick_address(values: Sequence[str], human: Sequence[str] = ()) -> str | None:
    """A live human claim wins (architecture §7; the newest of them). Otherwise the most
    claimed street line (normalized); ties go to the earliest claim."""
    if human:
        return human[-1]
    if not values:
        return None
    counts = Counter(normalize_address(v) for v in values)
    best = max(counts.values())
    return next(v for v in values if counts[normalize_address(v)] == best)


# --------------------------------------------------------------------------- #
# Runner
# --------------------------------------------------------------------------- #
class SystemRunner(CodeRunner):
    role = AgentRole.SYSTEM
    version = SYSTEM_VERSION
    retryable_failure = True

    def span_attrs(self, tally: ClaimTally) -> dict[str, str | int | None]:
        verdicts = ",".join(f"{k}={v}" for k, v in sorted(tally.verdicts.items())) or None
        return {**super().span_attrs(tally), "verdicts": verdicts}

    async def step(self, task: TaskInput, ctx: RunnerContext, t: ClaimTally) -> str | None:
        """Returns an error for a retryable failure; a missing fact is only a note."""
        claims = ClaimRepo(ctx.conn, ctx.snapshots.text)
        lines = claims.live_for(task.hotel_id, "address_line1")
        street = pick_address(
            [str(c.value) for c in lines if c.author_role is not None],
            human=[str(c.value) for c in lines if c.author_role is None],
        )
        if street is None:
            t.notes.append("no address_line1 claim to geocode")
            return None
        zips = claims.live_for(task.hotel_id, "postal_code")
        query = f"{street}, New York, NY {zips[0].value if zips else ''}".strip()

        primary = await GeoSearch(ctx.fetcher).geocode(query, run_id=t.run_id)
        second = await Nominatim(ctx.fetcher).geocode(query, run_id=t.run_id)
        if isinstance(primary, GeocodeMiss):
            if primary.reason in RETRYABLE_MISSES:
                return f"geosearch: {primary.reason}"
            t.notes.append(f"geosearch: {primary.reason}")
            return None
        if isinstance(second, GeocodeMiss):
            t.notes.append(f"nominatim: {second.reason}")

        geo_quote = geosearch_fragment(ctx.snapshots.raw(primary.snapshot_id))
        self._location(task, ctx, t, primary, second, geo_quote)
        record_stations(ctx.conn, ctx.fetcher.store, task.hotel_id, primary.geo, t)
        return None

    def _location(
        self,
        task: TaskInput,
        ctx: RunnerContext,
        t: ClaimTally,
        primary: Geocode,
        second: Geocode | GeocodeMiss,
        quote: str | None,
    ) -> None:
        def hotel_claim(attribute: str, value: JsonValue) -> uuid.UUID | None:
            return t.claim(
                NewClaim(
                    hotel_id=task.hotel_id,
                    entity_type=EntityType.HOTEL,
                    entity_id=task.hotel_id,
                    attribute=attribute,
                    value=value,
                    snapshot_id=primary.snapshot_id,
                    evidence_excerpt=quote or "(no coordinates fragment)",
                    agent_run_id=t.run_id,
                )
            )

        geo_id = hotel_claim("geo", primary.geo.model_dump())
        hood_id = None
        hood = self._neighborhood_id(ctx, primary.geo)
        if hood is None:
            t.notes.append("GeoSearch point is outside every configured neighborhood")
        else:
            hood_id = hotel_claim("neighborhood_id", hood)

        if isinstance(second, GeocodeMiss):
            why = f"Nominatim found nothing ({second.reason})"
            t.check(geo_id, None, None, None, why)
            t.check(hood_id, None, None, None, why)
            return
        q2 = nominatim_fragment(ctx.snapshots.raw(second.snapshot_id))
        apart = f"Nominatim point {distance_m(primary, second):.0f} m from GeoSearch"
        t.check(geo_id, second.geo.model_dump(), q2, second.snapshot_id, apart)
        hood2 = self._neighborhood_id(ctx, second.geo)
        t.check(hood_id, hood2, q2 if hood2 is not None else None, second.snapshot_id, apart)

    def _neighborhood_id(self, ctx: RunnerContext, point: Geo) -> int | None:
        match = neighborhood_for(point.lat, point.lng, ctx.neighborhoods)
        if match is None or match.slug is None:
            return None
        return NeighborhoodRepo(ctx.conn).ids_by_slug().get(match.slug)
