"""The `places` role runner: verified places within a 10-minute walk, no LLM (`model = 'none'`).

For a hotel with an accepted `geo` (spec 15), one places run:

1. loads the newest extracts that `hotels sources refresh-places` stored (`sources/places.py`),
   indexes them once per process (`domain.places.build_index`) and selects this hotel's places
   (`domain.places.select`: window, two publishers, caps);
2. for each selected place, finds or creates its `core.nearby_places` row and claims
   `walk_minutes` from the claim-source record, then cross-checks it with the other publisher's
   record through `record_check` (code compares the minutes). A restaurant also claims
   `category_detail` and `inspection_grade` from its DOHMH row; those have no second source and
   are scored by the authority-of-record rule;
3. retires the live claims of places that left the selection.

Places never change the hotel's status; every write goes through `evidence/record.py`. A place
found in one dataset only is counted (`single_source`), never claimed.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Final

from pydantic import JsonValue

from nychotels.domain.models import (
    AgentRole,
    EntityType,
    NewClaim,
    PlaceKind,
)
from nychotels.domain.places import (
    Chosen,
    PlacesConfig,
    PlacesIndex,
    Selection,
    build_index,
    select,
)
from nychotels.pipeline.claim_tally import ClaimTally
from nychotels.pipeline.code_runner import CodeRunner
from nychotels.pipeline.roles import RunnerContext, TaskInput
from nychotels.settings import load_places
from nychotels.sources.places import (
    PlacesSnapshots,
    SnapshotsMissing,
    find_snapshots,
)
from nychotels.sources.places import (
    load_places as load_extracts,
)
from nychotels.store.evidence_repo import ClaimRepo
from nychotels.store.hotel_repo import HotelRepo, NearbyPlaceRepo

PLACES_VERSION: Final = "places-1"
_CACHE_SIZE = 1  # one parsed set at a time: the extracts are large


class _IndexCache:
    """The parsed extracts of the current snapshot set, kept while the set (and date) is the
    same. Owned by one `PlacesRunner`, so there is no module-level state to reset."""

    def __init__(self) -> None:
        self._items: dict[tuple[frozenset[int], date], PlacesIndex] = {}

    def get(
        self, ctx: RunnerContext, cfg: PlacesConfig, snaps: PlacesSnapshots, as_of: date
    ) -> PlacesIndex:
        key = (snaps.ids, as_of)
        if key not in self._items:
            if len(self._items) >= _CACHE_SIZE:
                self._items.clear()
            data = load_extracts(ctx.fetcher.store, snaps)
            self._items[key] = build_index(data, cfg, as_of)
        return self._items[key]


def counts_summary(selection: Selection) -> dict[str, JsonValue]:
    """Per-category counts for the run row and reports (numbers only)."""
    return {
        str(kind): {
            "found": c.found,
            "matched": c.matched,
            "shown": c.shown,
            "single_source": c.single_source,
            "osm_only": c.osm_only,
        }
        for kind, c in selection.counts.items()
    }


class PlacesRunner(CodeRunner):
    role = AgentRole.PLACES
    version = PLACES_VERSION
    retryable_failure = False  # missing snapshots need `refresh-places`, not a retry

    def __init__(self, cfg: PlacesConfig | None = None, as_of: date | None = None) -> None:
        self._cfg = cfg
        self._as_of = as_of
        self._index = _IndexCache()

    @property
    def cfg(self) -> PlacesConfig:
        if self._cfg is None:
            self._cfg = load_places()
        return self._cfg

    async def step(self, task: TaskInput, ctx: RunnerContext, t: ClaimTally) -> str | None:
        point = HotelRepo(ctx.conn).point(task.hotel_id)
        if point is None:
            t.notes.append("no accepted geo")
            return None
        found = find_snapshots(ctx.fetcher.store, self.cfg, ctx.settings.places)
        if isinstance(found, SnapshotsMissing):
            return "places snapshots: " + "; ".join(found.problems)
        as_of = self._as_of or datetime.now(UTC).date()
        selection = select(self._index.get(ctx, self.cfg, found, as_of), point, self.cfg)
        t.extra["counts"] = counts_summary(selection)
        places = NearbyPlaceRepo(ctx.conn)
        kept: set[tuple[PlaceKind, str]] = set()
        for chosen in selection.chosen:
            c = chosen.candidate
            place_id = places.add_candidate(task.hotel_id, c.kind, c.name)
            kept.add((c.kind, c.name))
            self._claims(task, ctx, t, place_id, chosen)
        gone = [p.id for p in places.local_places(task.hotel_id) if (p.kind, p.name) not in kept]
        retired = ClaimRepo(ctx.conn, ctx.snapshots.text).supersede_entities(gone)
        t.extra["superseded_claims"] = retired
        return None

    def _claims(
        self,
        task: TaskInput,
        ctx: RunnerContext,
        t: ClaimTally,
        place_id: uuid.UUID,
        chosen: Chosen,
    ) -> None:
        c = chosen.candidate

        def claim(
            attribute: str, value: JsonValue, snapshot_id: int, quote: str
        ) -> uuid.UUID | None:
            return t.claim(
                NewClaim(
                    hotel_id=task.hotel_id,
                    entity_type=EntityType.NEARBY_PLACE,
                    entity_id=place_id,
                    attribute=attribute,
                    value=value,
                    snapshot_id=snapshot_id,
                    evidence_excerpt=quote,
                    agent_run_id=t.run_id,
                )
            )

        walk_id = claim("walk_minutes", chosen.walk_minutes, c.claim.snapshot_id, c.claim.quote)
        if c.check is not None:
            why = f"{c.check.geo.lat:.5f},{c.check.geo.lng:.5f}: second publisher's record, {chosen.check_walk_minutes} min"
            t.check(walk_id, chosen.check_walk_minutes, c.check.quote, c.check.snapshot_id, why)
        if (
            c.kind is PlaceKind.RESTAURANT
            and c.cuisine
            and c.grade
            and c.grade_date
            and c.grade_evidence
        ):
            claim("category_detail", c.cuisine, c.claim.snapshot_id, c.claim.quote)
            claim(
                "inspection_grade",
                {"grade": c.grade, "date": c.grade_date.isoformat()},
                c.grade_evidence.snapshot_id,
                c.grade_evidence.quote,
            )
