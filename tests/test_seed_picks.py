"""Which hotels the paid live scenarios 13 and 14 may work."""

from __future__ import annotations

from e2e.scenario_registry import published_seed_slugs
from sqlalchemy import Connection, text

from nychotels.domain.models import SeedHotel
from nychotels.store.hotel_repo import HotelRepo


def test_ac9_only_published_seed_batch_hotels_in_slug_order(db: Connection) -> None:
    for name, batch, status in (
        ("Zed Seed", "seed20", "published"),
        ("Able Seed", "seed20", "published"),
        ("Bulk Import", "b1", "published"),
        ("No Batch", None, "published"),
        ("Unpublished Seed", "seed20", "needs_review"),
    ):
        hotel = HotelRepo(db).add_seeded(
            SeedHotel(name=name, address=f"1 {name} Street, New York"), batch
        )
        db.execute(
            text("UPDATE core.hotels SET status = :s WHERE id = :i"), {"s": status, "i": hotel.id}
        )

    assert published_seed_slugs(db) == ["able-seed", "zed-seed"]
