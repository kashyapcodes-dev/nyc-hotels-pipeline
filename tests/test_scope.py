"""`Scope.apply`: `--hotel` then `--limit`, order kept."""

from __future__ import annotations

from nychotels.domain.scope import Scope

SLUGS = ["a", "b", "c"]


def test_scope_narrows_by_slug_then_limit() -> None:
    assert Scope().apply(SLUGS, lambda s: s) == SLUGS
    assert Scope(hotel="b").apply(SLUGS, lambda s: s) == ["b"]
    assert Scope(limit=2).apply(SLUGS, lambda s: s) == ["a", "b"]
    assert Scope(hotel="x", limit=2).apply(SLUGS, lambda s: s) == []
