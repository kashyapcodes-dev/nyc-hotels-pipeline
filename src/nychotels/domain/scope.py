"""`Scope`: which hotels a run, refresh or pass works on (`--hotel`, `--limit`, `--batch`).

One place for the narrowing every pass used to repeat: keep the named slug, then the first
`limit` in the order given (slug order). Pure; the store applies it (`HotelRepo.scoped`,
`QueueRepo.hotels`). A new selector (a seed batch, spec 23) is a new field here.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from nychotels.domain.base import FrozenModel


class Scope(FrozenModel):
    hotel: str | None = None  # slug
    limit: int | None = None
    seed_batch: str | None = None  # `core.hotels.seed_batch` (spec 23); applied by the store
    slugs: frozenset[str] | None = None  # exactly these hotels (the ones a review published)

    def apply[T](self, items: Iterable[T], slug: Callable[[T], str]) -> list[T]:
        """`items` (already in slug order) narrowed to this scope; order is kept."""
        kept = [i for i in items if self.hotel is None or slug(i) == self.hotel]
        kept = [i for i in kept if self.slugs is None or slug(i) in self.slugs]
        return kept if self.limit is None else kept[: self.limit]
