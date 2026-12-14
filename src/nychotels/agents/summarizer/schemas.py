"""Typed values of the summarizer: observations, facts, writer and judge I/O.

`Theme` and `Stance` (spec 09's owner-approved enums) live in `domain/models.py` since spec 18
stores observations; they are re-exported here. Observations are read from `private.observations`
(spec 18). Only `paraphrase` ever reaches the writer; `evidence_quote` goes to the judge (inside
an untrusted block) and, privately, to `statement_citations.excerpt`.
"""

from __future__ import annotations

import uuid
from enum import StrEnum

from pydantic import Field

from nychotels.domain.base import FrozenModel
from nychotels.domain.models import Stance, Theme


class Section(StrEnum):
    """`summary_statements.section`: a theme, or `facts` for a statement of accepted facts only."""

    FACTS = "facts"
    LOCATION = "location"
    TRANSIT = "transit"
    ROOMS = "rooms"
    NOISE = "noise"
    SERVICE = "service"
    CLEANLINESS = "cleanliness"
    AMENITIES = "amenities"
    DINING = "dining"
    VIEWS = "views"
    VALUE = "value"
    ACCESSIBILITY = "accessibility"


class Check(StrEnum):
    CITATIONS = "citations"
    ORIGINALITY = "originality"
    NUMBERS = "numbers"
    GROUNDING = "grounding"


# --------------------------------------------------------------------------- #
# Facts (accepted claims, built by the pipeline from the database)
# --------------------------------------------------------------------------- #
class Fact(FrozenModel):
    id: str  # "F1": what the writer cites
    claim_id: uuid.UUID
    attribute: str
    label: str
    value: str


# --------------------------------------------------------------------------- #
# Writer
# --------------------------------------------------------------------------- #
class ThemeBrief(FrozenModel):
    theme: Theme
    contested: bool
    paraphrases: list[str]


class Rewrite(FrozenModel):
    section: Section
    previous: str
    reason: str


class WriterInput(FrozenModel):
    hotel_name: str
    facts: list[Fact]
    themes: list[ThemeBrief]
    keep: list[str] = Field(default_factory=list[str])  # statements already accepted
    rewrite: list[Rewrite] = Field(default_factory=list[Rewrite])


class WrittenStatement(FrozenModel):
    section: Section = Field(description="The theme it is about, or 'facts' for facts only.")
    text: str = Field(description="One sentence.")
    fact_ids: list[str] = Field(description="Ids of the facts the sentence uses (may be empty).")


class WriterOutput(FrozenModel):
    statements: list[WrittenStatement]


# --------------------------------------------------------------------------- #
# Judge
# --------------------------------------------------------------------------- #
class JudgeEvidence(FrozenModel):
    stance: Stance
    paraphrase: str
    evidence_quote: str


class JudgeItem(FrozenModel):
    index: int
    text: str
    section: Section
    contested: bool
    facts: list[str]  # "label: value"
    evidence: list[JudgeEvidence]


class JudgeInput(FrozenModel):
    hotel_name: str
    items: list[JudgeItem]


class JudgeVerdict(FrozenModel):
    index: int = Field(description="Index of the statement.")
    grounded: bool = Field(description="True only if every claim in it is supported.")
    reason: str = Field(description="One short sentence. Do not quote the evidence.")


class JudgeOutput(FrozenModel):
    verdicts: list[JudgeVerdict]


# --------------------------------------------------------------------------- #
# Result
# --------------------------------------------------------------------------- #
class EditorialCitation(FrozenModel):
    snapshot_id: int
    excerpt: str  # private: never in a published column, the site or a log


class FinalStatement(FrozenModel):
    position: int
    section: Section
    text: str
    claim_ids: list[uuid.UUID]
    editorial: list[EditorialCitation]
    checks: list[Check]  # every check it passed
