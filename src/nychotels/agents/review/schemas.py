"""Typed values of the review agents: what the extractor reports from a page (structured output)
and the validated observation stored in `private.observations` (spec 18). Only `paraphrase` ever
reaches the summarizer's writer; `evidence_quote` goes to its judge (inside an untrusted block)
and, privately, to `statement_citations.excerpt`.
"""

from __future__ import annotations

from pydantic import Field

from nychotels.domain.base import FrozenModel
from nychotels.domain.models import Stance, Theme


class PageObservation(FrozenModel):
    """What the extractor reports from one page (structured output)."""

    theme: Theme = Field(description="Which theme this is about.")
    stance: Stance = Field(description="Whether the page is favorable, unfavorable or neutral.")
    paraphrase: str = Field(description="One short sentence in your own words.")
    evidence_quote: str = Field(description="The full sentence from the page, copied verbatim.")


class PageObservations(FrozenModel):
    observations: list[PageObservation]


class Observation(FrozenModel):
    """A validated observation with its source (quote literally on that snapshot)."""

    snapshot_id: int
    domain: str
    tier: int
    theme: Theme
    stance: Stance
    paraphrase: str = Field(repr=False)  # private: kept out of reprs and test output
    evidence_quote: str = Field(repr=False)
