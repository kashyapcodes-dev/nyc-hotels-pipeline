"""Syndication collapse: how many independent sources a set of excerpts really is.

Shared by `pipeline/scoring.py` (claim support) and the summarizer's eligibility (editorial
observations), so both count sources the same way. Pure.
"""

from __future__ import annotations

from collections.abc import Sequence

from nychotels.domain.text import normalize_text


def collapse_sources(
    evidence: Sequence[tuple[str, int, str]],
    min_words: int,
    *,
    own_domain: str | None = None,
    own_text: str = "",
) -> list[list[tuple[str, int]]]:
    """(domain, tier, excerpt) triples grouped into independent sources: one group per
    domain, except that domains showing one identical long excerpt (`min_words` or more
    words) share a group. Evidence from `own_domain`, or copying `own_text`, is dropped.
    Shared with the summarizer, which counts editorial domains the same way."""

    def long_text(excerpt: str) -> str:
        """The normalized excerpt when long enough to identify a copy, else ''."""
        normalized = normalize_text(excerpt)
        return normalized if len(normalized.split()) >= min_words else ""

    own = long_text(own_text)
    tiers: dict[str, int] = {}
    texts: dict[str, set[str]] = {}
    for domain, tier, excerpt in evidence:
        text = long_text(excerpt)
        if domain == own_domain or (text and text == own):
            continue
        tiers[domain] = min(tier, tiers.get(domain, tier))
        texts.setdefault(domain, set()).add(text)

    groups: dict[str, list[tuple[str, int]]] = {}
    for domain, tier in sorted(tiers.items()):
        # only a domain whose sole evidence is one long excerpt can be a copy of another
        only = next(iter(texts[domain])) if len(texts[domain]) == 1 else ""
        groups.setdefault(only or f"domain:{domain}", []).append((domain, tier))
    return list(groups.values())
