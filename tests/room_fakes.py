"""Builders for spec 14 tests: fictional `*.example` hotels published through the real recorder
and gate, room facts written the way the room runner and verifier write them, and the source
tiers those hosts need (like `evals/fixtures/sources.yaml`)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from pathlib import Path

from evidence_fakes import RoutedLLM
from harness_fakes import final, tool_turn
from pydantic import JsonValue
from refresh_fakes import gate_deps, published_hotel, start
from sqlalchemy import Engine

from nychotels.agents.common.scout import ScoutOutput, ScoutPage
from nychotels.agents.room.gather import RoomExtraction
from nychotels.domain.models import AgentRole, EntityType, NewClaim, SeedHotel
from nychotels.evidence.record import Recorder, Rejected
from nychotels.pipeline import gate
from nychotels.settings import DomainRule, SourcesConfig, load_settings
from nychotels.settings import load_sources as base_sources
from nychotels.sources.snapshots import SnapshotStore
from nychotels.store.hotel_repo import RoomTypeRepo

OTA = "roomfinder.example"
GUIDE = "cityguidenews.example"


def overlay(*official_hosts: str) -> SourcesConfig:
    """Production tiers plus the fictional hosts: official sites tier 1, OTA and guide tier 2."""
    base = base_sources()
    rules = {h: {"source_type": "official_site", "tier": 1} for h in official_hosts}
    rules |= {OTA: {"source_type": "ota", "tier": 2}, GUIDE: {"source_type": "news", "tier": 2}}
    extra = {h: DomainRule.model_validate(r) for h, r in rules.items()}
    return base.model_copy(update={"domains": {**base.domains, **extra}})


@dataclass(frozen=True)
class FakeHotel:
    slug: str
    name: str
    street: str
    host: str  # the hotel's own site (registrable domain)

    @property
    def seed(self) -> SeedHotel:
        return SeedHotel(name=self.name, address=f"{self.street}, New York, NY 10001")

    @property
    def identity(self) -> str:
        return f"{self.name}, {self.street}, New York, NY 10001."

    @property
    def site(self) -> str:
        return f"https://www.{self.host}/"

    @property
    def rooms_url(self) -> str:
        return f"https://www.{self.host}/rooms"

    @property
    def home(self) -> str:
        return (
            f"<html><body><h1>{self.name}</h1><p>{self.identity}</p>"
            f"<p>Visit www.{self.host} to book.</p></body></html>"
        )

    @property
    def ota_url(self) -> str:
        return f"https://www.{OTA}/hotels/{self.slug}"

    @property
    def guide_url(self) -> str:
        return f"https://www.{GUIDE}/stay/{self.slug}"


def publish(
    engine: Engine,
    tmp_path: Path,
    hotel: FakeHotel,
    sources: SourcesConfig,
    *,
    official_url: bool = True,
    geo_point: tuple[float, float] | None = None,
) -> uuid.UUID:
    """A really published hotel (name, address and, unless `official_url` is False, its
    accepted official URL), with the explorer's task finished long ago."""
    quotes: dict[str, tuple[JsonValue, str]] = {
        "name": (hotel.name, hotel.identity),
        "address_line1": (hotel.street, hotel.identity),
    }
    if official_url:
        quotes["official_url"] = (hotel.site, f"Visit www.{hotel.host} to book.")
    hid, _ = published_hotel(
        engine,
        tmp_path,
        seed=hotel.seed,
        page=hotel.home,
        quotes=quotes,
        own=hotel.site,
        checks_at=(hotel.ota_url, hotel.guide_url),
        sources=sources,
        geo_point=geo_point,
    )
    return hid


type Fact = tuple[
    str, str | None, JsonValue, str
]  # attribute, room name (None: hotel), value, quote


def add_room_facts(
    engine: Engine,
    tmp_path: Path,
    hotel_id: uuid.UUID,
    own: str,
    facts: list[Fact],
    *,
    supported: bool = True,
    sources: SourcesConfig,
) -> dict[tuple[str, str | None], uuid.UUID]:
    """Room claims (a `room` run, the page at `own`) with two supporting checks from the OTA and
    the guide when `supported`. Returns claim ids by (attribute, room name)."""
    ids: dict[tuple[str, str | None], uuid.UUID] = {}
    with engine.begin() as conn:
        store = SnapshotStore(conn, sources, base_dir=tmp_path)
        rec = Recorder.from_session(conn, store.text, load_settings())
        body = "<html><body>" + "".join(f"<p>{q}</p>" for *_, q in facts) + "</body></html>"
        claim_snap = store.put(own, body, "html", robots_allowed=True).id
        checks = [
            store.put(
                f"https://www.{h}/rooms-{uuid.uuid4().hex[:6]}", body, "html", robots_allowed=True
            ).id
            for h in (OTA, GUIDE)
        ]
        run = start(conn, AgentRole.ROOM, hotel_id)
        verifier = start(conn, AgentRole.VERIFIER, hotel_id)
        for attribute, room, value, quote in facts:
            if room is None:
                entity_type, entity_id = EntityType.HOTEL, hotel_id
            else:
                entity_type = EntityType.ROOM_TYPE
                entity_id = RoomTypeRepo(conn).add_candidate(hotel_id, room)
            out = rec.record_claim(
                NewClaim(
                    hotel_id=hotel_id,
                    entity_type=entity_type,
                    entity_id=entity_id,
                    attribute=attribute,
                    value=value,
                    snapshot_id=claim_snap,
                    evidence_excerpt=quote,
                    agent_run_id=run,
                )
            )
            assert not isinstance(out, Rejected), out
            ids[(attribute, room)] = out.id
            if supported:
                for snap in checks:
                    rec.record_check(out.id, verifier, value, quote, snap, "states it")
    return ids


def evaluate(engine: Engine, sources: SourcesConfig) -> gate.GateResult:
    from sqlalchemy import text

    with engine.connect() as c:
        hid = c.execute(text("SELECT id FROM core.hotels ORDER BY slug LIMIT 1")).scalar_one()
    return gate.evaluate(hid, gate_deps(engine, sources))


def room_llm(pages: dict[str, RoomExtraction]) -> RoutedLLM:
    """A room scout that fetches each page then lists them in order, and an extractor answering
    with the given extraction per page, in the same order."""
    urls = list(pages)
    return RoutedLLM(
        {
            "room_scout": [
                tool_turn(*[("fetch_page", {"url": u}) for u in urls]),
                final(ScoutOutput(pages=[ScoutPage(url=u) for u in urls])),
            ],
            "room_extract": [final(e) for e in pages.values()],
        }
    )
