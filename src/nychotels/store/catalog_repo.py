"""Catalog repositories: migrations, neighborhoods and brands (reference data the pipeline reads).

Each repository takes an open SQLAlchemy Connection; the caller owns the transaction.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import (
    Connection,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import insert

from nychotels.domain.brands import BrandCatalog, BrandEntry
from nychotels.store.models import (
    Brand,
    Neighborhood,
    SchemaMigration,
)


class MigrationRepo:
    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    def is_initialized(self) -> bool:
        reg = self.conn.execute(text("SELECT to_regclass('public.schema_migrations')")).scalar()
        return reg is not None

    def applied(self) -> set[str]:
        return set(self.conn.execute(select(SchemaMigration.version)).scalars())

    def record(self, version: str) -> None:
        self.conn.execute(insert(SchemaMigration).values(version=version))


# --------------------------------------------------------------------------- #
# Neighborhoods
# --------------------------------------------------------------------------- #
class NeighborhoodRepo:
    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    def upsert(self, slug: str, name: str, is_active: bool) -> int:
        """Insert or update by slug; returns the id."""
        stmt = insert(Neighborhood).values(slug=slug, name=name, is_active=is_active)
        stmt = stmt.on_conflict_do_update(
            index_elements=[Neighborhood.slug], set_={"name": name, "is_active": is_active}
        )
        return self.conn.execute(stmt.returning(Neighborhood.id)).scalar_one()

    def ids_by_slug(self) -> dict[str, int]:
        rows = self.conn.execute(select(Neighborhood.slug, Neighborhood.id))
        return {r.slug: r.id for r in rows}


# --------------------------------------------------------------------------- #
# Sources and snapshots
# --------------------------------------------------------------------------- #
class BrandRepo:
    """core.brands (spec 13): the catalogue a `brand` claim must resolve to."""

    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    def upsert(self, catalog: BrandCatalog) -> int:
        """Insert or update every row by name, parents first; returns rows written. Rows no
        longer in the file stay (a hotel may still point at one)."""
        ids = {r.name: r.id for r in self.conn.execute(select(Brand.name, Brand.id))}
        for e in catalog.ordered():
            values: dict[str, Any] = {
                "parent_id": None if e.parent is None else ids[e.parent],
                "loyalty_program": e.loyalty_program,
                "official_domains": [d.lower() for d in e.official_domains],
                "aliases": list(e.aliases),
            }
            stmt = (
                insert(Brand)
                .values(name=e.name, **values)
                .on_conflict_do_update(index_elements=["name"], set_=values)
                .returning(Brand.id)
            )
            ids[e.name] = self.conn.execute(stmt).scalar_one()
        return len(catalog.entries)

    def id_of(self, name: str) -> int:
        """The row id of a brand's canonical name; raises if it is not in the catalogue."""
        return self.conn.execute(select(Brand.id).where(Brand.name == name)).scalar_one()

    def catalog(self) -> BrandCatalog:
        """The stored rows as a catalogue (what claims resolve against)."""
        rows = self.conn.execute(
            select(
                Brand.id,
                Brand.name,
                Brand.parent_id,
                Brand.loyalty_program,
                Brand.official_domains,
                Brand.aliases,
            ).order_by(Brand.id)
        ).all()
        names = {r.id: r.name for r in rows}
        return BrandCatalog(
            BrandEntry(
                name=r.name,
                parent=None if r.parent_id is None else names[r.parent_id],
                loyalty_program=r.loyalty_program,
                official_domains=list(r.official_domains),
                aliases=list(r.aliases),
            )
            for r in rows
        )
