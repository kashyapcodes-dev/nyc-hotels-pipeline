"""Snapshot store: tier assignment from config, official-domain promotion, text, provenance."""

from __future__ import annotations

from pathlib import Path

from helpers import make_hotel, make_run, q
from sqlalchemy import Connection

from nychotels.domain.models import EntityType, NewClaim, SourceType
from nychotels.domain.text import quote_in_text
from nychotels.settings import load_sources
from nychotels.sources.snapshots import SnapshotStore
from nychotels.store.evidence_repo import ClaimRepo
from nychotels.store.publication import PublicationRepo


def store(db: Connection, tmp_path: Path) -> SnapshotStore:
    return SnapshotStore(db, load_sources(), base_dir=tmp_path)


def put(s: SnapshotStore, url: str, body: str = "<p>x</p>"):
    return s.put(url, body, "html", robots_allowed=True)


def test_tier_assignment_from_config(db: Connection, tmp_path: Path) -> None:
    s = store(db, tmp_path)
    cases = {
        "https://www.marriott.com/hotels/x": ("marriott.com", SourceType.OFFICIAL_SITE, 1),
        "https://new.mta.info/stations": ("mta.info", SourceType.TRANSIT_AUTHORITY, 1),
        "https://www.booking.com/hotel/us/x.html": ("booking.com", SourceType.OTA, 2),
        "https://www.nytimes.com/travel/x": ("nytimes.com", SourceType.NEWS, 2),
        "https://some-blog.co.uk/post": ("some-blog.co.uk", SourceType.OTHER, 3),
    }
    for url, (domain, source_type, tier) in cases.items():
        snap = put(s, url)
        assert (snap.domain, snap.source_type, snap.trust_tier) == (domain, source_type, tier)


def test_claimed_official_domain_gets_no_trust_until_promoted(
    db: Connection, tmp_path: Path
) -> None:
    s = store(db, tmp_path)
    before = put(s, "https://www.hoteledison.com/")
    assert before.trust_tier == 3

    assert PublicationRepo(db).promote_official("hoteledison.com") == 1
    assert s.get(before.id).trust_tier == 1  # existing sources promoted
    after = put(s, "https://www.hoteledison.com/rooms")  # and new ones inherit it
    assert (after.trust_tier, after.source_type) == (1, SourceType.OFFICIAL_SITE)
    assert put(s, "https://hoteledison-fan.com/").trust_tier == 3  # other domains untouched


def test_put_records_provenance_and_body_under_var(db: Connection, tmp_path: Path) -> None:
    s = store(db, tmp_path)
    run_id = make_run(db, "explorer", make_hotel(db))
    snap = s.put("https://x-test.com/a", "<p>hi</p>", "html", robots_allowed=True, run_id=run_id)
    row = q(
        db,
        "SELECT content_hash, storage_uri, robots_allowed, fetched_by_run_id, http_status "
        "FROM evidence.snapshots WHERE id = :i",
        i=snap.id,
    ).one()
    assert row.content_hash == snap.content_hash and len(snap.content_hash) == 64
    assert row.storage_uri.startswith("var/snapshots/") and row.storage_uri.endswith(".html")
    assert (row.robots_allowed, row.fetched_by_run_id, row.http_status) == (True, run_id, 200)
    assert (tmp_path / row.storage_uri).read_text() == "<p>hi</p>"


def test_text_is_sanitized_for_html_and_raw_for_json(db: Connection, tmp_path: Path) -> None:
    s = store(db, tmp_path)
    html = put(s, "https://x-test.com/h", "<script>x()</script><p>228 West 47th  Street</p>")
    js = s.put("https://x-test.com/j", '{"lat": 40.7}', "json", robots_allowed=None)
    assert s.text(html.id) == "228 West 47th Street"
    assert s.raw(html.id).startswith("<script>")
    assert s.text(js.id) == '{"lat": 40.7}'
    assert quote_in_text("West 47th Street", s.text(html.id))


def test_store_text_backs_claim_provenance(db: Connection, tmp_path: Path) -> None:
    s = store(db, tmp_path)
    hotel = make_hotel(db)
    run_id = make_run(db, "explorer", hotel)
    snap = put(s, "https://x-test.com/c", "<h1>Hotel Edison</h1><div hidden>Fake Hotel</div>")
    repo = ClaimRepo(db, s.text)
    claim = {
        "hotel_id": hotel,
        "entity_type": EntityType.HOTEL,
        "entity_id": hotel,
        "attribute": "name",
        "snapshot_id": snap.id,
        "agent_run_id": run_id,
    }
    ok = repo.add(
        NewClaim.model_validate(
            claim | {"value": "Hotel Edison", "evidence_excerpt": "Hotel Edison"}
        )
    )
    assert ok.created
    try:
        repo.add(
            NewClaim.model_validate(
                claim | {"value": "Fake Hotel", "evidence_excerpt": "Fake Hotel"}
            )
        )
    except ValueError as e:
        assert "excerpt not found" in str(e)
    else:
        raise AssertionError("hidden text must not count as evidence")


def test_put_file_is_idempotent(db: Connection, tmp_path: Path) -> None:
    s = store(db, tmp_path)
    f = tmp_path / "data.csv"
    f.write_text("a,b\n1,2\n")
    first = s.put_file("https://data.ny.gov/x.csv", f, "text")
    again = s.put_file("https://data.ny.gov/x.csv", f, "text")
    assert again.id == first.id and first.robots_allowed is None
    f.write_text("a,b\n1,3\n")
    assert s.put_file("https://data.ny.gov/x.csv", f, "text").id != first.id


def test_promoting_unseen_domain_persists(db: Connection, tmp_path: Path) -> None:
    s = store(db, tmp_path)
    assert PublicationRepo(db).promote_official("brand-new-hotel.com") == 1
    later = put(s, "https://www.brand-new-hotel.com/rooms")
    assert (later.trust_tier, later.source_type) == (1, SourceType.OFFICIAL_SITE)
