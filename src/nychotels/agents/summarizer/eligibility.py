"""Eligibility (spec 09, code): which themes the writer may use, and which are contested.

A theme needs observations from at least 2 independent sources, counted after the same
syndication collapse as `pipeline/scoring.py` (`domain/collapse.py`), or one source corroborated
by an accepted claim through a fixed map (transit <-> subway lines/walk time, location <->
neighborhood/geo). Code marks a theme contested when it has both positive and negative
observations. Pure; the writer is only ever shown eligible themes.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence

from pydantic import BaseModel, ConfigDict

from nychotels.agents.review.schemas import Observation
from nychotels.agents.summarizer.schemas import Stance, Theme
from nychotels.domain.collapse import collapse_sources

# theme -> accepted attributes (entity-agnostic) that corroborate a single source
CORROBORATION: dict[Theme, frozenset[str]] = {
    Theme.TRANSIT: frozenset({"lines", "walk_minutes"}),
    Theme.LOCATION: frozenset({"neighborhood_id", "geo"}),
}


class ThemeEvidence(BaseModel):
    model_config = ConfigDict(frozen=True)

    theme: Theme
    observations: list[Observation]
    sources: int  # independent sources after syndication collapse
    corroborated: bool
    contested: bool

    @property
    def eligible(self) -> bool:
        return self.sources >= 2 or (self.sources >= 1 and self.corroborated)


def assess(
    observations: Sequence[Observation], accepted_attributes: Collection[str], min_words: int
) -> list[ThemeEvidence]:
    """One entry per observed theme, in theme order (eligible or not)."""
    out: list[ThemeEvidence] = []
    for theme in Theme:
        mine = [o for o in observations if o.theme is theme]
        if not mine:
            continue
        groups = collapse_sources([(o.domain, o.tier, o.evidence_quote) for o in mine], min_words)
        stances = {o.stance for o in mine}
        out.append(
            ThemeEvidence(
                theme=theme,
                observations=mine,
                sources=len(groups),
                corroborated=bool(CORROBORATION.get(theme, frozenset()) & set(accepted_attributes)),
                contested=Stance.POSITIVE in stances and Stance.NEGATIVE in stances,
            )
        )
    return out
