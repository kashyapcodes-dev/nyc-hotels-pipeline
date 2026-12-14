"""Brand catalogue (spec 13): the rows of `config/brands.yaml` / `core.brands`, and how a
seen brand string resolves to one of them. Pure: no I/O.

A brand claim's value is a row's canonical `name`. `resolve` matches a seen string (name or
alias) after `brand_key`: accents, case and punctuation dropped (`normalize_text`), a leading
"the", a trailing "by <anything>" ("Courtyard by Marriott") and trailing generic words
("Hotels", "Resorts", "International") removed. A sub-brand is its own row: "Moxy" never
resolves to "Marriott". `independent` is the row that says "no chain brand".
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from pydantic import BaseModel, ConfigDict, Field

from nychotels.domain.models import NonEmptyStr
from nychotels.domain.text import normalize_text, registrable_domain

INDEPENDENT = "independent"
_TRAILING_FILLER = frozenset(
    {"hotel", "hotels", "resort", "resorts", "and", "international", "worldwide", "inc"}
)


class BrandEntry(BaseModel):
    """One brand row. `parent` names another row (Moxy -> Marriott); the loyalty program is
    read through `hotels.brand_id`, never claimed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: NonEmptyStr
    parent: NonEmptyStr | None = None
    loyalty_program: NonEmptyStr | None = None
    official_domains: list[NonEmptyStr] = Field(default_factory=list[str])
    aliases: list[NonEmptyStr] = Field(default_factory=list[str])


def brand_key(s: str) -> str:
    """Matching form of a brand string: 'The Courtyard by Marriott Hotels' -> 'courtyard'."""
    words = normalize_text(s).split()
    if "by" in words[1:]:
        words = words[: words.index("by", 1)]
    if len(words) > 1 and words[0] == "the":
        words = words[1:]
    while len(words) > 1 and words[-1] in _TRAILING_FILLER:
        words = words[:-1]
    return " ".join(words)


class BrandCatalog:
    """Validated set of brand rows. Raises ValueError on a duplicate name or alias (after
    `brand_key`), a parent that is not a row, or a domain that is not a registrable domain."""

    def __init__(self, entries: Iterable[BrandEntry]) -> None:
        self.entries: dict[str, BrandEntry] = {}
        self._keys: dict[str, str] = {}
        for e in entries:
            if e.name in self.entries:
                raise ValueError(f"duplicate brand name {e.name!r}")
            self.entries[e.name] = e
            for label in (e.name, *e.aliases):
                key = brand_key(label)
                owner = self._keys.setdefault(key, e.name)
                if owner != e.name:
                    raise ValueError(f"brand {label!r} ({e.name}) collides with {owner!r}")
        for e in self.entries.values():
            if e.parent is not None and e.parent not in self.entries:
                raise ValueError(f"brand {e.name!r}: parent {e.parent!r} is not a brand")
            if e.parent == e.name:
                raise ValueError(f"brand {e.name!r} is its own parent")
            for d in e.official_domains:
                if registrable_domain(d) != d.lower():
                    raise ValueError(f"brand {e.name!r}: {d!r} is not a registrable domain")
        if INDEPENDENT not in self.entries:
            raise ValueError(f"the catalogue needs the {INDEPENDENT!r} row")
        self.ordered()  # rejects parent cycles

    def resolve(self, seen: str) -> str | None:
        """Canonical name of the brand `seen` names, or None when it names none."""
        return self._keys.get(brand_key(seen))

    def labels(self, name: str) -> list[str]:
        """The name and aliases of one row (what a quote may say)."""
        e = self.entries[name]
        return [e.name, *e.aliases]

    def domains(self) -> dict[str, str]:
        """Official domain -> brand name."""
        return {d.lower(): e.name for e in self.entries.values() for d in e.official_domains}

    def ordered(self) -> Sequence[BrandEntry]:
        """Parents before children (so a loader can insert parent ids first)."""
        done: list[BrandEntry] = []
        seen: set[str] = set()

        def visit(e: BrandEntry, path: tuple[str, ...] = ()) -> None:
            if e.name in path:
                raise ValueError(f"brand parents form a cycle: {' -> '.join((*path, e.name))}")
            if e.name in seen:
                return
            if e.parent is not None:
                visit(self.entries[e.parent], (*path, e.name))
            seen.add(e.name)
            done.append(e)

        for e in self.entries.values():
            visit(e)
        return done
