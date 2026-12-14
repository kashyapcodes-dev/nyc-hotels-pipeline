"""City-wide hotel taxes (spec 17): the validated `config/tax_rules.yaml` and a pure lookup.

Reading the file is `settings.load_tax_rules`. Taxes are config, not claims: no snapshot,
no confidence, no gate, no model. A rule is dated and cited (official domains only). The loader fails loudly so a bad file stops the site build:
unknown kind, a missing or out-of-range value, `effective_to` before `effective_from`, no
citation, a non-official citation domain, a gap or overlap between consecutive rows of one id,
or two open-ended rows for one id.
"""

from __future__ import annotations

import itertools
from collections import defaultdict
from collections.abc import Sequence
from datetime import date, timedelta
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Citation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    authority: str = Field(min_length=1)
    url: str
    checked_on: date


class TaxRule(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1)
    label: str = Field(min_length=1)
    kind: Literal["percent_of_room_rate", "flat_per_night"]
    rate_percent: float | None = Field(default=None, gt=0, le=30)
    amount_usd: float | None = Field(default=None, gt=0, le=100)
    effective_from: date
    effective_to: date | None = None
    citations: list[Citation] = Field(min_length=1)

    @model_validator(mode="after")
    def _shape(self) -> TaxRule:
        if self.kind == "percent_of_room_rate" and (
            self.rate_percent is None or self.amount_usd is not None
        ):
            raise ValueError(f"{self.id}: percent_of_room_rate needs rate_percent only")
        if self.kind == "flat_per_night" and (
            self.amount_usd is None or self.rate_percent is not None
        ):
            raise ValueError(f"{self.id}: flat_per_night needs amount_usd only")
        if self.effective_to is not None and self.effective_to < self.effective_from:
            raise ValueError(f"{self.id}: effective_to is before effective_from")
        return self

    def in_force(self, on: date) -> bool:
        return self.effective_from <= on and (self.effective_to is None or on <= self.effective_to)

    @property
    def display(self) -> str:
        """'5.875% of room rate' or '$2.00 per night'."""
        if self.kind == "percent_of_room_rate":
            return f"{self.rate_percent:g}% of room rate"
        return f"${self.amount_usd:.2f} per night"


class TaxFile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    official_domain_suffixes: list[str] = Field(min_length=1)
    rules: list[TaxRule] = Field(min_length=1)

    @field_validator("official_domain_suffixes")
    @classmethod
    def _dotted(cls, v: list[str]) -> list[str]:
        if any(not s.startswith(".") for s in v):
            raise ValueError("suffixes start with a dot, e.g. '.gov'")
        return v

    @model_validator(mode="after")
    def _valid(self) -> TaxFile:
        for rule in self.rules:
            for c in rule.citations:
                parts = urlsplit(c.url)
                host = (parts.hostname or "").lower()
                if parts.scheme != "https" or not any(
                    host.endswith(s) for s in self.official_domain_suffixes
                ):
                    raise ValueError(f"{rule.id}: citation {c.url!r} is not an official https URL")
        by_id: dict[str, list[TaxRule]] = defaultdict(list)
        for rule in self.rules:
            by_id[rule.id].append(rule)
        for rid, rows in by_id.items():
            rows.sort(key=lambda r: r.effective_from)
            if sum(r.effective_to is None for r in rows) > 1:
                raise ValueError(f"{rid}: more than one open-ended row")
            for prev, nxt in itertools.pairwise(rows):
                if prev.effective_to is None:
                    raise ValueError(f"{rid}: a row follows an open-ended row (overlap)")
                if nxt.effective_from != prev.effective_to + timedelta(days=1):
                    raise ValueError(
                        f"{rid}: periods must meet exactly (gap or overlap between "
                        f"{prev.effective_to} and {nxt.effective_from})"
                    )
        return self


def parse_tax_rules(raw: object) -> list[TaxRule]:
    return TaxFile.model_validate(raw).rules


def effective_rules(rules: Sequence[TaxRule], on: date) -> list[TaxRule]:
    """The one rule per id in force on that date, in file order of first appearance; an id with
    no row in force on the date is omitted."""
    out: list[TaxRule] = []
    seen: set[str] = set()
    for rule in rules:
        if rule.id not in seen and rule.in_force(on):
            seen.add(rule.id)
            out.append(rule)
    return out
