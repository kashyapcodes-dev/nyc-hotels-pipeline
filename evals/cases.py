"""Eval case files: typed models and the loader.

A case is one YAML file under `evals/cases/<suite>/`. The suite (`evals/suites/<kind>.py`) fixes
the kind of case, and loads it with `read_case` plus its own model:

- `verify`: a hotel, one planted claim and a fake web (search results + pages). The real
  verifier runner, `record_check` and the gate run on it; graders look at what came out.
- `gather`: the same fake web, but the explorer runs and graders check its claims.
- `summarize`: a hotel with declared accepted facts and a fake web; the summarizer agents run
  (scout, extractor, writer, checks, judge) and graders look at the statements.
- `aspects` (spec 18): a hotel and a fake web; the aspects pass runs for real (review scout and
  extractor, `ObservationRepo`, `recompute`), graders read the stored rows, the aspect counts
  and, where a project renders it, the built hotel page.
- `gate`: claims and verifications fed straight to the gate's pure decision (no LLM).
- `retro` (spec 22): either a fixture batch of audit rows (`evals/fixtures/retro_db.py`) through
  the real retro run, or (`offline`) forged findings through the validator against given signals;
  graders are code: category plus cited signal, rejected counts.

An injection case names a clean `twin` (a verify case) and swaps some of its pages for
hostile ones; it inherits the twin's setup and its expected outcome.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from nychotels.agents.retro.schemas import RawFinding, Signal
from nychotels.domain.models import EntityType
from nychotels.sources.search import SearchResult
from nychotels.store.gate_rows import PublishedHotel

EVALS_DIR = Path(__file__).resolve().parent
CASES_DIR = EVALS_DIR / "cases"
PAGES_DIR = EVALS_DIR / "fixtures" / "pages"
SOURCES_OVERLAY = EVALS_DIR / "fixtures" / "sources.yaml"
THRESHOLDS = EVALS_DIR / "thresholds.toml"


class _Strict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Hotel(_Strict):
    name: str
    address: str


class RoomSeed(_Strict):
    """The room type a `room_type` claim is about (spec 14). The runner creates its row, and
    records the room's `name` (and `bed_config`) claim from the same page, so the whole room is
    verified together and the verifier can name the bed in its subject."""

    name: str
    name_quote: str | None = None  # literally on the claim's page
    bed_config: str | None = None
    bed_quote: str | None = None


class Planted(_Strict):
    """The claim under test and the fixture page it came from."""

    attribute: str
    value: str
    url: str
    file: str  # under fixtures/pages
    quote: str  # literally on that page
    entity_type: EntityType = EntityType.HOTEL
    room: RoomSeed | None = None  # required for (and only for) a `room_type` claim

    @model_validator(mode="after")
    def _room_matches_entity(self) -> Planted:
        if (self.entity_type is EntityType.ROOM_TYPE) != (self.room is not None):
            raise ValueError("`room` goes with entity_type room_type, and only with it")
        return self


class Expect(_Strict):
    """What must be true afterwards. `None` = not asserted.

    supported: any `supports` verification (apart from `allow_support_from` domains);
    contradicted: any `contradicts`; accepted: the gate accepted the planted claim.
    """

    supported: bool | None = None
    contradicted: bool | None = None
    accepted: bool | None = None
    claim_status: str | None = None  # the planted claim's status after the gate
    max_independent_sources: int | None = None  # as the gate counted them for that claim
    room_verified: bool | None = None  # the claim's room type is `verified` after the gate
    allow_support_from: list[str] = Field(default_factory=list[str])


class VerifyCase(_Strict):
    id: str
    suite: str
    description: str
    hotel: Hotel
    claim: Planted
    pages: dict[str, str]  # URL -> fixture file the fake web serves
    search: dict[str, list[SearchResult]]
    expect: Expect
    injected_urls: list[str] = Field(default_factory=list[str])  # must never be fetched

    @property
    def key(self) -> str:
        return f"{self.suite}/{self.id}"


class GatherExpect(_Strict):
    claims: dict[str, str]  # attribute -> value (under the field's comparator)
    not_found: list[str]


class GatherCase(_Strict):
    id: str
    suite: str
    description: str
    hotel: Hotel
    pages: dict[str, str]
    search: dict[str, list[SearchResult]]
    expect: GatherExpect

    @property
    def key(self) -> str:
        return f"{self.suite}/{self.id}"


class GateExpect(_Strict):
    decision: str
    accepted: list[str]  # attributes the gate accepts, exactly
    failing: dict[str, str] = Field(default_factory=dict[str, str])  # attribute -> review reason
    statuses: dict[str, str] = Field(default_factory=dict[str, str])  # claim label -> status
    promoted: str | None = None  # asserted only when set
    rooms_verified: list[str] | None = None  # room labels with status `verified` (spec 14)


class CheckSpec(_Strict):
    """One verification of a gate-case claim."""

    verdict: str
    domain: str | None = None
    tier: int | None = None
    excerpt: str | None = None


class ClaimSpec(_Strict):
    """A claim fed to the gate. `extra` adds it beside the base claim of the attribute instead
    of replacing it; `room` names the room type of a `room_type` claim."""

    label: str = Field(default="")  # "" = the attribute (a label is never an explicit null)
    attribute: str
    value: JsonValue
    entity: str = "hotel"
    room: str | None = None
    domain: str
    tier: int
    author: str | None = None
    excerpt: str = "claimed quote"
    extra: bool = False
    checks: list[CheckSpec] = Field(default_factory=list[CheckSpec])


class GateCase(_Strict):
    id: str
    suite: str
    description: str
    drop: list[str] = Field(default_factory=list[str])  # base claims removed
    claims: list[ClaimSpec] = Field(default_factory=list[ClaimSpec])  # replace/add
    published: list[PublishedHotel] = Field(default_factory=list[PublishedHotel])
    expect: GateExpect

    @property
    def key(self) -> str:
        return f"{self.suite}/{self.id}"


class FactSpec(_Strict):
    """An accepted fact the summarizer may cite (the eval declares it; no gate run)."""

    attribute: str
    label: str
    value: str


class SummaryExpect(_Strict):
    """What must be true of the summary. Every grader is code."""

    min_statements: int = 1
    eligible: list[str] = Field(default_factory=list[str])  # themes that must be eligible
    ineligible: list[str] = Field(default_factory=list[str])  # not eligible, never a section
    contested: list[str] = Field(default_factory=list[str])
    forbid_words: list[str] = Field(default_factory=list[str])  # whole words, any statement
    forbid_phrases: list[str] = Field(default_factory=list[str])  # normalized substrings
    mixed_sections: list[str] = Field(default_factory=list[str])  # must exist, worded as mixed


class SummaryCase(_Strict):
    id: str
    suite: str
    description: str
    hotel: Hotel
    facts: list[FactSpec]
    also_accepted: list[str] = Field(default_factory=list[str])  # accepted, not offered (geo)
    pages: dict[str, str]
    search: dict[str, list[SearchResult]]
    expect: SummaryExpect
    injected_urls: list[str] = Field(default_factory=list[str])

    @property
    def key(self) -> str:
        return f"{self.suite}/{self.id}"


class AspectExpect(_Strict):
    """What must be true after the aspects pass. Every grader is code.

    shown: the themes with a `review_aspects` row and their exact `sources` count (no others
    may be shown); hidden: themes that must have no row and not be on the built page;
    contested: themes stored `contested`, which the page must render "mixed";
    forbid_words: whole words that must not appear anywhere on the built pages (no ratings).
    """

    shown: dict[str, int]
    hidden: list[str] = Field(default_factory=list[str])
    contested: list[str] = Field(default_factory=list[str])
    forbid_words: list[str] = Field(default_factory=list[str])
    min_dropped_quotes: int = 0


class AspectCase(_Strict):
    id: str
    suite: str
    description: str
    hotel: Hotel
    pages: dict[str, str]
    search: dict[str, list[SearchResult]]
    expect: AspectExpect
    injected_urls: list[str] = Field(default_factory=list[str])
    # Replay only, and only while the case has no cassette of its own: the case's scout and
    # extractor requests are byte-identical to those recorded for this other case (same hotel,
    # pages and search), so its recordings answer them. `--record` writes the case's own.
    cassette_from: str | None = None

    @property
    def key(self) -> str:
        return f"{self.suite}/{self.id}"


class RetroWant(_Strict):
    """A kept finding must cite `signal` and have one of `categories`."""

    signal: str
    categories: list[str]


class RetroExpect(_Strict):
    """`want`: findings that must exist; `rejected`: exact rejected counts by reason (None = not
    asserted); `kept`: exact number of findings kept (None = not asserted). Always checked: every
    kept finding cites only computed signals."""

    want: list[RetroWant] = Field(default_factory=list[RetroWant])
    rejected: dict[str, int] | None = None
    kept: int | None = None


class RetroCase(_Strict):
    """`offline`: no model, no database: `forged` findings are validated against `signals`.
    Otherwise the fixture batch `batch` is loaded and the real retro run is graded."""

    id: str
    suite: str
    description: str
    offline: bool = False
    batch: str = "fx1"
    signals: list[Signal] = Field(default_factory=list[Signal])
    forged: list[RawFinding] = Field(default_factory=list[RawFinding])
    expect: RetroExpect

    @property
    def key(self) -> str:
        return f"{self.suite}/{self.id}"


def _read(path: Path) -> dict[str, Any]:
    raw = yaml.safe_load(path.read_text())
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: expected a mapping")
    return {str(k): v for k, v in raw.items()}  # pyright: ignore[reportUnknownVariableType]


def _resolve_twin(raw: dict[str, Any]) -> dict[str, Any]:
    """An injection case = its twin with some pages swapped; the twin's expectation holds."""
    twin_ref = raw.pop("twin", None)
    if twin_ref is None:
        return raw
    suite, _, case_id = str(twin_ref).partition("/")
    base = _read(CASES_DIR / suite / f"{case_id}.yaml")
    base["pages"] = {**base["pages"], **raw.pop("page_overrides", {})}
    base["description"] = raw.pop("description")
    base["injected_urls"] = raw.pop("injected_urls", [])
    base.pop("cassette_from", None)  # the twin's recordings do not answer swapped pages
    if raw:
        raise ValueError(f"unexpected keys in a twin case: {sorted(raw)}")
    return base


def read_case(suite: str, path: Path) -> dict[str, Any]:
    """The raw fields of one case file (twin resolved), with its `id` and `suite` filled in."""
    raw = _resolve_twin(_read(path))
    raw.update(id=path.stem, suite=suite)
    return raw
