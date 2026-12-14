"""Review aspects (spec 18, pure): counts per theme from stored editorial observations.

Input is a hotel's observations with their source (`domain`, `tier`), `stance`, `evidence_quote`
and `observed_at`. Code, never a model, decides everything:

0. observations from the hotel's own domains are dropped (not independent);
1. observations older than the window at `now` are dropped;
2. per theme, observations are grouped into independent sources with
   `domain/collapse.py::collapse_sources` (the function scoring and the summarizer use);
3. a source's stances are the stances of its observations; `positive`/`negative`/`neutral` count
   sources showing that stance (a source can count in two), `contested` = both positive and
   negative;
4. a theme is shown only with at least `MIN_SOURCES` (2) sources.

`describe()` renders the stored counts as display text. The quote is only used to collapse
syndicated copies and is never returned. No I/O.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import datetime, timedelta

from pydantic import Field

from nychotels.domain.base import FrozenModel
from nychotels.domain.collapse import collapse_sources
from nychotels.domain.models import Stance, Theme

MIN_QUOTE_CHARS = 8  # an observation's quote is at least this long (also a table CHECK)
MIN_SOURCES = 2  # a theme is shown only with this many independent sources (not configurable)


class CoveredPage(FrozenModel):
    """A page (domain, URL) with an in-window observation: a pass must not repeat it."""

    domain: str
    url: str


class AspectObservation(FrozenModel):
    """What aggregation needs of a stored observation. The quote stays private to this
    function: it only identifies syndicated copies."""

    domain: str
    tier: int
    theme: Theme
    stance: Stance
    evidence_quote: str = Field(repr=False)
    observed_at: datetime


class ThemeAspect(FrozenModel):
    """One shown theme: the stored counts (`content.review_aspects`)."""

    theme: Theme
    positive: int
    negative: int
    neutral: int
    sources: int
    contested: bool


def in_window(observed_at: datetime, now: datetime, window_days: int) -> bool:
    """The window is `window_days` back from `now`, inclusive."""
    return observed_at >= now - timedelta(days=window_days)


def aggregate(
    observations: Sequence[AspectObservation],
    *,
    now: datetime,
    min_words: int,
    window_days: int,
    own_domains: Collection[str] = (),
) -> list[ThemeAspect]:
    """Shown themes, in theme order."""
    own = set(own_domains)
    counted = [
        o
        for o in observations
        if o.domain not in own and in_window(o.observed_at, now, window_days)
    ]
    shown: list[ThemeAspect] = []
    for theme in Theme:
        mine = [o for o in counted if o.theme is theme]
        if not mine:
            continue
        groups = collapse_sources([(o.domain, o.tier, o.evidence_quote) for o in mine], min_words)
        stance_sets: list[set[Stance]] = []
        for group in groups:
            domains = {domain for domain, _tier in group}
            stance_sets.append({o.stance for o in mine if o.domain in domains})
        sources = len(stance_sets)
        if sources < MIN_SOURCES:
            continue
        positive = sum(Stance.POSITIVE in s for s in stance_sets)
        negative = sum(Stance.NEGATIVE in s for s in stance_sets)
        neutral = sum(Stance.NEUTRAL in s for s in stance_sets)
        shown.append(
            ThemeAspect(
                theme=theme,
                positive=positive,
                negative=negative,
                neutral=neutral,
                sources=sources,
                contested=positive > 0 and negative > 0,
            )
        )
    return shown


def describe(aspect: ThemeAspect) -> str:
    """Display text from the stored counts (pure; never stored, never a model)."""
    label = aspect.theme.value
    if aspect.contested:
        return (
            f"Reviewers are mixed on {label} ({aspect.positive} positive, "
            f"{aspect.negative} negative, of {aspect.sources} sources)"
        )
    counts = {
        Stance.POSITIVE: aspect.positive,
        Stance.NEGATIVE: aspect.negative,
        Stance.NEUTRAL: aspect.neutral,
    }
    top = max(counts.values())
    leaders = [s for s, n in counts.items() if n == top]
    if len(leaders) > 1:  # a tie for the top count
        return f"Reviewers mention {label} ({aspect.sources} of {aspect.sources} sources)"
    leader = leaders[0]
    if leader is Stance.NEUTRAL:
        return f"Reviewers mention {label} ({top} of {aspect.sources} sources)"
    return f"Reviewers mostly {leader.value} on {label} ({top} of {aspect.sources} sources)"
