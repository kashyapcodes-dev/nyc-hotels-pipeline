"""Spec 18 settings, the guest-review exclusion, `hotels explain` and the layering rule."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path

from aspects_fakes import AMENITIES, DESK_FINDER, DESK_GUIDE, FINDER, GUIDE, ReviewLLM, context
from helpers import make_hotel
from sqlalchemy import Connection

from nychotels.obs.explain import explain, render
from nychotels.pipeline.aspects import Identity, collect
from nychotels.settings import load_settings, load_sources


def test_reviews_settings_defaults() -> None:
    r = load_settings().reviews
    assert (r.max_pages, r.ttl_days, r.window_days) == (8, 180, 730)


def test_guest_review_platforms_are_excluded_without_touching_the_ota_tiers() -> None:
    sources = load_sources()
    assert {"google.com", "tripadvisor.com", "yelp.com", "booking.com"} <= set(
        sources.guest_review_domains
    )
    assert "booking.com" in sources.domains  # still a tier-2 OTA for fact evidence


def test_explain_prints_counts_and_domains_but_no_text(db: Connection, tmp_path: Path) -> None:
    hid: uuid.UUID = make_hotel(db, "explained", "published")
    ctx = context(db, tmp_path, ReviewLLM([GUIDE, FINDER]))
    asyncio.run(collect(hid, "explained", Identity("Brindle Court Hotel", None), ctx))
    out = render(explain(db, "explained"))
    assert "review aspects" in out and "service" in out
    assert "cityguidenews.example" in out and "roomfinder.example" in out
    assert "Reviewers mostly positive on service (2 of 2 sources)" in out
    for text in (DESK_GUIDE, DESK_FINDER, AMENITIES):
        assert text not in out
