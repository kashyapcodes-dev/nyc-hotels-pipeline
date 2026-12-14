"""Spec 13 details: brand catalogue and loader, brand-domain tiers, brand claims at write,
and the details runner (scout -> tool-less extractor -> record_claim) with a fake LLM."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from typing import Any

import pytest
import respx
import yaml
from evidence_fakes import EDISON, RoutedLLM, hotel, page, recorder, store
from harness_fakes import final, tool_turn
from helpers import make_run, q
from source_fakes import make_fetcher
from sqlalchemy import Connection

from nychotels.agents.common.extractor import make_extractor
from nychotels.agents.common.scout import ScoutOutput, ScoutPage
from nychotels.agents.details.gather import EXTRACTOR
from nychotels.domain.brands import BrandCatalog, BrandEntry, brand_key
from nychotels.domain.models import AgentRole, EntityType, Guidance, NewClaim
from nychotels.evidence.record import Rejected
from nychotels.pipeline.roles import DetailsRunner, RunnerContext, TaskInput, TaskOutcome
from nychotels.pipeline.taskqueue import payload
from nychotels.settings import (
    DEFAULT_CONFIG_DIR,
    load_brands,
    load_neighborhoods,
    load_settings,
    load_sources,
)
from nychotels.store.catalog_repo import BrandRepo
from nychotels.store.hotel_repo import HotelRepo

# --------------------------------------------------------------------------- #
# Catalogue
# --------------------------------------------------------------------------- #
CATALOG = load_brands()


@pytest.mark.parametrize(
    ("seen", "brand"),
    [
        ("Moxy", "Moxy"),
        ("MOXY HOTELS", "Moxy"),  # case, trailing "Hotels"
        ("Courtyard by Marriott", "Courtyard"),  # "by <parent>"
        ("Hôtel Riu Plaza", "Riu Plaza"),  # accent
        ("The St. Regis", "St. Regis"),  # leading "the", punctuation
        ("Marriott International", "Marriott"),
        ("Hilton Hotels & Resorts", "Hilton"),
        ("independent", "independent"),
        ("Independent boutique hotel", "independent"),
        ("Moxy NYC Times Square", None),  # a hotel name is not a brand
        ("Marriott Bonvoy", None),  # a loyalty program is not a brand
    ],
)
def test_brand_resolution(seen: str, brand: str | None) -> None:
    assert CATALOG.resolve(seen) == brand


def test_sub_brand_never_resolves_to_its_parent() -> None:
    assert CATALOG.resolve("Moxy") != CATALOG.resolve("Marriott")
    assert CATALOG.entries["Moxy"].parent == "Marriott"


def _entries(*rows: dict[str, Any]) -> list[BrandEntry]:
    return [BrandEntry.model_validate(r) for r in ({"name": "independent"}, *rows)]


@pytest.mark.parametrize(
    ("rows", "match"),
    [
        (({"name": "Moxy"}, {"name": "MOXY Hotels"}), "collides"),
        (({"name": "Moxy", "aliases": ["Hilton"]}, {"name": "Hilton"}), "collides"),
        (({"name": "Moxy", "parent": "Marriott"},), "parent 'Marriott' is not a brand"),
        (({"name": "A", "parent": "B"}, {"name": "B", "parent": "A"}), "cycle"),
        (({"name": "Moxy", "official_domains": ["www.moxy.com"]},), "registrable domain"),
    ],
)
def test_catalog_rejects_bad_rows(rows: tuple[dict[str, Any], ...], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        BrandCatalog(_entries(*rows))


def test_catalog_needs_independent() -> None:
    with pytest.raises(ValueError, match="independent"):
        BrandCatalog([BrandEntry(name="Moxy")])


def test_brand_key() -> None:
    assert brand_key("The Courtyard by Marriott Hotels") == "courtyard"
    assert brand_key("Hotel Indigo") == "hotel indigo"  # a leading "Hotel" is part of it


def _config(tmp_path: Path, brands: list[dict[str, Any]], **sources: Any) -> Path:
    base = yaml.safe_load((DEFAULT_CONFIG_DIR / "sources.yaml").read_text())
    for key, value in sources.items():
        base[key] = {**base.get(key, {}), **value} if isinstance(value, dict) else value
    (tmp_path / "sources.yaml").write_text(yaml.safe_dump(base))
    (tmp_path / "brands.yaml").write_text(yaml.safe_dump([{"name": "independent"}, *brands]))
    return tmp_path


def test_brand_domains_are_tier1_official_sites() -> None:
    sources = load_sources()
    assert sources.domains["moxy-hotels.com"].tier == 1
    assert sources.domains["marriott.com"].source_type == "official_site"
    assert sources.brand_domains["hilton.com"] == "Hilton"


def test_loader_refuses_a_brand_domain_on_never_official(tmp_path: Path) -> None:
    cfg = _config(tmp_path, [{"name": "Wiki", "official_domains": ["wikipedia.org"]}])
    with pytest.raises(ValueError, match="never_official"):
        load_sources(cfg)


def test_loader_refuses_a_brand_domain_on_the_ota_list(tmp_path: Path) -> None:
    cfg = _config(tmp_path, [{"name": "Booking", "official_domains": ["booking.com"]}])
    with pytest.raises(ValueError, match="OTA/news/map"):
        load_sources(cfg)


def test_loader_refuses_a_domain_listed_in_both_files(tmp_path: Path) -> None:
    cfg = _config(
        tmp_path,
        [{"name": "Moxy", "official_domains": ["moxy-hotels.com"]}],
        domains={"moxy-hotels.com": {"source_type": "official_site", "tier": 1}},
    )
    with pytest.raises(ValueError, match=r"also a domain in sources\.yaml"):
        load_sources(cfg)


def test_committed_files_share_no_domain() -> None:
    raw = yaml.safe_load((DEFAULT_CONFIG_DIR / "sources.yaml").read_text())
    assert not set(raw["domains"]) & set(CATALOG.domains())


def test_brand_load_is_idempotent_and_keeps_parents(db: Connection) -> None:
    repo = BrandRepo(db)
    before = q(db, "SELECT count(*) FROM core.brands").scalar_one()
    assert before == len(CATALOG.entries)  # loaded by init_db
    repo.upsert(CATALOG)
    assert q(db, "SELECT count(*) FROM core.brands").scalar_one() == before
    parent = q(
        db,
        "SELECT p.name FROM core.brands b JOIN core.brands p ON p.id = b.parent_id"
        " WHERE b.name = 'Moxy'",
    ).scalar_one()
    assert parent == "Marriott"
    assert repo.catalog().resolve("Moxy Hotels") == "Moxy"


def test_never_official_is_still_not_promotable() -> None:
    from nychotels.pipeline.gate_decide import _promotable  # pyright: ignore[reportPrivateUsage]

    assert "wikipedia.org" in load_sources().never_official
    assert _promotable([], {}, {}, load_sources()) is None


# --------------------------------------------------------------------------- #
# Brand claims at write
# --------------------------------------------------------------------------- #
BRAND_HTML = """<html><body><h1>Moxy NYC Times Square</h1>
<p>Moxy NYC Times Square is part of Moxy Hotels, a Marriott Bonvoy brand.</p>
<p>An independent sister hotel opens next year.</p></body></html>"""


def _brand_claim(db: Connection, tmp_path: Path, value: str, quote: str) -> Any:
    s = store(db, tmp_path)
    hid = hotel(db)
    snap = page(s, "https://www.example-guide.com/moxy", BRAND_HTML)
    return hid, recorder(db, s).record_claim(
        NewClaim(
            hotel_id=hid,
            entity_type=EntityType.HOTEL,
            entity_id=hid,
            attribute="brand",
            value=value,
            snapshot_id=snap.id,
            evidence_excerpt=quote,
            agent_run_id=make_run(db, "details", hid),
        )
    )


def test_brand_alias_is_stored_as_the_canonical_name(db: Connection, tmp_path: Path) -> None:
    quote = "Moxy NYC Times Square is part of Moxy Hotels, a Marriott Bonvoy brand."
    _hid, out = _brand_claim(db, tmp_path, "moxy hotels", quote)
    assert not isinstance(out, Rejected)
    stored = q(db, "SELECT value #>> '{}' FROM evidence.claims WHERE id = :c", c=out.id)
    assert stored.scalar_one() == "Moxy"


def test_unknown_brand_is_rejected_at_write(db: Connection, tmp_path: Path) -> None:
    quote = "Moxy NYC Times Square is part of Moxy Hotels, a Marriott Bonvoy brand."
    _, out = _brand_claim(db, tmp_path, "Marriott Bonvoy Collection", quote)
    assert isinstance(out, Rejected) and out.reason == "unknown_brand"


def test_independent_is_a_brand_value(db: Connection, tmp_path: Path) -> None:
    quote = "An independent sister hotel opens next year."
    _, out = _brand_claim(db, tmp_path, "independent", quote)
    assert not isinstance(out, Rejected)


def test_brand_quote_must_name_the_brand(db: Connection, tmp_path: Path) -> None:
    quote = "An independent sister hotel opens next year."
    _, out = _brand_claim(db, tmp_path, "Moxy", quote)
    assert isinstance(out, Rejected) and out.reason == "quote_missing_value"


def test_details_attribute_by_another_role_is_wrong_author(db: Connection, tmp_path: Path) -> None:
    s = store(db, tmp_path)
    hid = hotel(db)
    snap = page(s, "https://www.example-guide.com/rooms", "<p>The hotel has 1,331 rooms.</p>")
    out = recorder(db, s).record_claim(
        NewClaim(
            hotel_id=hid,
            entity_type=EntityType.HOTEL,
            entity_id=hid,
            attribute="room_count",
            value="1,331",
            snapshot_id=snap.id,
            evidence_excerpt="The hotel has 1,331 rooms.",
            agent_run_id=make_run(db, "explorer", hid),
        )
    )
    assert isinstance(out, Rejected) and out.reason == "wrong_author"


# --------------------------------------------------------------------------- #
# Details runner
# --------------------------------------------------------------------------- #
OFFICIAL = "https://www.edisonhotelnyc.com/policies"
GUIDE = "https://www.nyc-guide-test.com/hotel-edison"
HTML = {"content-type": "text/html; charset=utf-8"}
POLICY_HTML = """<html><body><h1>Hotel Edison policies</h1>
<p>Check-in time: 4:00 PM. Check-out time: 11:00 AM.</p>
<p>Pets: we welcome dogs under 25 lbs for a fee.</p>
<p>Hotel Edison has 810 rooms and suites.</p></body></html>"""
GUIDE_HTML = """<html><body><p>Hotel Edison (810 rooms) is an independent hotel in Times Square.</p>
<p>Check-out by 11 AM.</p></body></html>"""


def details_extraction(claims: list[dict[str, str]], not_found: list[str]) -> Any:
    return EXTRACTOR.output_model.model_validate({"claims": claims, "not_found": not_found})


def run_details(
    db: Connection, tmp_path: Path, llm: RoutedLLM, payload_: dict[str, Any] | None = None
) -> tuple[uuid.UUID, TaskOutcome]:
    hid = hotel(db)
    ctx = RunnerContext(
        conn=db,
        settings=load_settings(),
        neighborhoods=load_neighborhoods(),
        llm=llm,
        fetcher=(_f := make_fetcher(db, tmp_path)),
        snapshots=_f.store,
        search=None,
    )
    task = TaskInput(hotel_id=hid, agent_role=AgentRole.DETAILS, payload=payload_ or {})
    return hid, asyncio.run(DetailsRunner().run(task, ctx))


def scout(*urls: str) -> list[Any]:
    return [
        tool_turn(*[("fetch_page", {"url": u}) for u in urls]),
        final(ScoutOutput(pages=[ScoutPage(url=u) for u in urls])),
    ]


@respx.mock(assert_all_called=False)
def test_details_runner_records_quoted_claims(
    respx_mock: respx.MockRouter, db: Connection, tmp_path: Path
) -> None:
    for host in ("https://www.edisonhotelnyc.com", "https://www.nyc-guide-test.com"):
        respx_mock.get(f"{host}/robots.txt").respond(404)
    respx_mock.get(OFFICIAL).respond(200, text=POLICY_HTML, headers=HTML)
    respx_mock.get(GUIDE).respond(200, text=GUIDE_HTML, headers=HTML)
    llm = RoutedLLM(
        {
            "details_scout": scout(OFFICIAL, GUIDE),
            "details_extract": [
                final(
                    details_extraction(
                        [
                            {
                                "attribute": "check_in_time",
                                "value": "4:00 PM",
                                "evidence_quote": "Check-in time: 4:00 PM.",
                            },
                            {
                                "attribute": "check_out_time",
                                "value": "11:00 AM",
                                "evidence_quote": "Check-out time: 11:00 AM.",
                            },
                            {
                                "attribute": "pets_allowed",
                                "value": "yes",
                                "evidence_quote": "we welcome dogs under 25 lbs for a fee",
                            },
                            {
                                "attribute": "room_count",
                                "value": "810",
                                "evidence_quote": "Hotel Edison has 810 rooms and suites.",
                            },
                        ],
                        ["brand"],
                    )
                ),
                final(
                    details_extraction(
                        [
                            {
                                "attribute": "brand",
                                "value": "independent",
                                "evidence_quote": "is an independent hotel in Times Square",
                            },
                            {
                                "attribute": "brand",  # invented brand: rejected at write
                                "value": "Edison Collection",
                                "evidence_quote": "is an independent hotel in Times Square",
                            },
                        ],
                        ["room_count", "check_in_time", "check_out_time", "pets_allowed"],
                    )
                ),
            ],
        }
    )
    guidance = [Guidance(attribute="pets_allowed", note="REVIEWER-NOTE-XYZ: see the FAQ")]
    hid, out = run_details(
        db,
        tmp_path,
        llm,
        {
            "name": EDISON.name,
            "address": "228 West 47th Street",
            "official_url": "https://www.edisonhotelnyc.com/",
            "guidance": [g.model_dump(mode="json") for g in guidance],
        },
    )
    assert out.ok and out.claims_written == 5
    assert [r.reason for r in out.rejections] == ["unknown_brand"]
    rows = q(
        db,
        """SELECT c.attribute, c.value #>> '{}' AS v, ar.agent_role::text AS role
             FROM evidence.claims c JOIN pipeline.agent_runs ar ON ar.id = c.agent_run_id
            WHERE c.hotel_id = :h ORDER BY c.attribute""",
        h=hid,
    ).all()
    assert [tuple(r) for r in rows] == [
        ("brand", "independent", "details"),
        ("check_in_time", "16:00", "details"),
        ("check_out_time", "11:00", "details"),
        ("pets_allowed", "yes", "details"),
        ("room_count", "810", "details"),
    ]
    status = q(db, "SELECT status::text FROM core.hotels WHERE id = :h", h=hid).scalar_one()
    assert status == "discovered"  # details never moves a hotel's status

    # extractor: no tools, page text only inside the untrusted block, never the notes
    assert len(make_extractor(EXTRACTOR, untrusted_max_chars=10_000).tools) == 0
    for spec in llm.by_agent["details_extract"]:
        prompt = str(spec.messages[0].get("content"))
        assert list(spec.tools) == []
        assert "<<<UNTRUSTED-" in prompt and "REVIEWER-NOTE-XYZ" not in prompt
        before_block = prompt.split("<<<UNTRUSTED-")[0]
        assert "Check-in time" not in before_block and "810 rooms" not in before_block
    scout_prompt = str(llm.by_agent["details_scout"][0].messages[0].get("content"))
    assert "REVIEWER-NOTE-XYZ" in scout_prompt  # the scout sees the reviewer's notes
    assert "edisonhotelnyc.com" in scout_prompt.split("<<<UNTRUSTED-", 1)[1]  # URL is wrapped


@respx.mock(assert_all_called=False)
def test_details_refresh_task_keeps_only_its_fields(
    respx_mock: respx.MockRouter, db: Connection, tmp_path: Path
) -> None:
    respx_mock.get("https://www.edisonhotelnyc.com/robots.txt").respond(404)
    respx_mock.get(OFFICIAL).respond(200, text=POLICY_HTML, headers=HTML)
    llm = RoutedLLM(
        {
            "details_scout": scout(OFFICIAL),
            "details_extract": [
                final(
                    details_extraction(
                        [
                            {
                                "attribute": "check_in_time",
                                "value": "4:00 PM",
                                "evidence_quote": "Check-in time: 4:00 PM.",
                            },
                            {
                                "attribute": "room_count",
                                "value": "810",
                                "evidence_quote": "Hotel Edison has 810 rooms and suites.",
                            },
                        ],
                        [],
                    )
                )
            ],
        }
    )
    hid, out = run_details(
        db, tmp_path, llm, {"refresh": {"attributes": ["room_count"], "claim_ids": []}}
    )
    assert out.ok and out.claims_written == 1
    attrs = q(db, "SELECT attribute FROM evidence.claims WHERE hotel_id = :h", h=hid)
    assert attrs.scalars().all() == ["room_count"]


def test_details_payload_uses_accepted_or_claimed_identity(db: Connection) -> None:
    hid = hotel(db)
    row = HotelRepo(db).get(hid)
    body = payload(db, row, AgentRole.DETAILS)
    assert body == {
        "name": EDISON.name,
        "address": EDISON.address,  # nothing accepted yet: the seed hint
        "official_url": None,
        "guidance": [],
    }
