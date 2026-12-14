"""Spec 18 aggregation (pure): counts, collapse reuse, own domains, the window, `describe()`."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from nychotels.domain import aspects
from nychotels.domain.aspects import AspectObservation, ThemeAspect, aggregate, describe
from nychotels.domain.collapse import collapse_sources
from nychotels.domain.models import Stance, Theme

NOW = datetime(2026, 12, 2, tzinfo=UTC)
WORDS_12 = "the front desk team at the hotel is attentive and remembers returning guests"
WORDS_11 = "the front desk team at the hotel is attentive and remembers"


def obs(
    domain: str,
    stance: Stance = Stance.POSITIVE,
    quote: str | None = None,
    theme: Theme = Theme.SERVICE,
    age_days: int = 0,
    tier: int = 2,
) -> AspectObservation:
    return AspectObservation(
        domain=domain,
        tier=tier,
        theme=theme,
        stance=stance,
        evidence_quote=quote or f"{domain} says something distinct about {theme.value}",
        observed_at=NOW - timedelta(days=age_days),
    )


def agg(items: list[AspectObservation], own: set[str] | None = None) -> list[ThemeAspect]:
    return aggregate(items, now=NOW, min_words=12, window_days=730, own_domains=own or set())


def only(items: list[AspectObservation], own: set[str] | None = None) -> ThemeAspect:
    (one,) = agg(items, own)
    return one


# ------------------------------------------------------------------ counts
def test_counts_per_stance_count_sources() -> None:
    a = only(
        [
            obs("a.example"),
            obs("b.example"),
            obs("c.example", Stance.NEUTRAL),
            obs("d.example", Stance.NEGATIVE),
        ]
    )
    assert (a.positive, a.negative, a.neutral, a.sources) == (2, 1, 1, 4)
    assert a.contested


def test_one_source_with_both_stances_counts_in_both() -> None:
    a = only(
        [
            obs("a.example", Stance.POSITIVE, "a likes the staff a lot"),
            obs("a.example", Stance.NEGATIVE, "a dislikes the desk wait"),
            obs("b.example", Stance.POSITIVE),
        ]
    )
    assert (a.positive, a.negative, a.sources) == (2, 1, 2)
    assert a.contested


def test_contested_needs_positive_and_negative_sources() -> None:
    assert not only([obs("a.example"), obs("b.example", Stance.NEUTRAL)]).contested
    assert not only([obs("a.example", Stance.NEGATIVE), obs("b.example", Stance.NEUTRAL)]).contested
    assert only([obs("a.example"), obs("b.example", Stance.NEGATIVE)]).contested


def test_a_theme_needs_two_sources() -> None:
    assert agg([obs("a.example")]) == []
    assert agg([obs("a.example"), obs("a.example", quote="a second remark on a")]) == []
    assert only([obs("a.example"), obs("b.example")]).sources == 2


def test_themes_come_out_in_theme_order() -> None:
    got = agg(
        [obs(d, theme=t) for t in (Theme.VALUE, Theme.LOCATION) for d in ("a.example", "b.example")]
    )
    assert [g.theme for g in got] == [Theme.LOCATION, Theme.VALUE]


# ------------------------------------------------------------------ collapse reuse
def test_twelve_identical_words_on_two_domains_are_one_source() -> None:
    assert agg([obs("a.example", quote=WORDS_12), obs("b.example", quote=WORDS_12)]) == []


def test_eleven_words_are_two_sources() -> None:
    assert only([obs("a.example", quote=WORDS_11), obs("b.example", quote=WORDS_11)]).sources == 2


def test_four_sources_one_a_syndicated_copy_give_three() -> None:
    a = only(
        [
            obs("a.example", quote=WORDS_12),
            obs("b.example", quote=WORDS_12),
            obs("c.example"),
            obs("d.example"),
        ]
    )
    assert (a.sources, a.positive) == (3, 3)


def test_aggregate_calls_the_shared_collapse(monkeypatch: pytest.MonkeyPatch) -> None:
    """No private reimplementation: replacing `collapse_sources` changes the answer."""
    seen: list[int] = []

    def one_group(items: list[tuple[str, int, str]], min_words: int):  # type: ignore[no-untyped-def]
        seen.append(min_words)
        return [{(d, t) for d, t, _ in items}]

    monkeypatch.setattr(aspects, "collapse_sources", one_group)
    assert agg([obs("a.example"), obs("b.example")]) == []
    assert seen == [12]
    assert collapse_sources([("a.example", 2, "x"), ("b.example", 2, "y")], 12) != []


# ------------------------------------------------------------------ own domains
def test_own_domain_never_counts() -> None:
    items = [obs("hotel.example"), obs("a.example")]
    assert agg(items, {"hotel.example"}) == []  # one outside source plus the hotel's own page
    assert only([*items, obs("b.example")], {"hotel.example"}).sources == 2


def test_own_observations_are_not_dropped_from_the_input() -> None:
    items = [obs("hotel.example"), obs("a.example"), obs("b.example")]
    agg(items, {"hotel.example"})
    assert len(items) == 3  # the caller (summarizer) still has them


# ------------------------------------------------------------------ window
@pytest.mark.parametrize(("days", "shown"), [(729, True), (730, True), (731, False)])
def test_window_boundary(days: int, shown: bool) -> None:
    got = agg([obs("a.example", age_days=days), obs("b.example")])
    assert bool(got) is shown


def test_in_window_is_inclusive() -> None:
    assert aspects.in_window(NOW - timedelta(days=730), NOW, 730)
    assert not aspects.in_window(NOW - timedelta(days=730, seconds=1), NOW, 730)


# ------------------------------------------------------------------ describe
def aspect(p: int, n: int, u: int, s: int, theme: Theme = Theme.SERVICE) -> ThemeAspect:
    return ThemeAspect(
        theme=theme, positive=p, negative=n, neutral=u, sources=s, contested=p > 0 and n > 0
    )


@pytest.mark.parametrize(
    ("counts", "text"),
    [
        (aspect(3, 0, 0, 4), "Reviewers mostly positive on service (3 of 4 sources)"),
        (aspect(0, 2, 1, 3), "Reviewers mostly negative on service (2 of 3 sources)"),
        (aspect(0, 0, 2, 2), "Reviewers mention service (2 of 2 sources)"),
        (
            aspect(1, 1, 1, 3),
            "Reviewers are mixed on service (1 positive, 1 negative, of 3 sources)",
        ),
        (aspect(2, 0, 2, 4), "Reviewers mention service (4 of 4 sources)"),  # tie for the top
        (
            aspect(2, 1, 0, 3),
            "Reviewers are mixed on service (2 positive, 1 negative, of 3 sources)",
        ),
    ],
)
def test_describe_each_form(counts: ThemeAspect, text: str) -> None:
    assert describe(counts) == text


def test_describe_uses_the_theme_label() -> None:
    assert describe(aspect(2, 0, 0, 2, Theme.CLEANLINESS)).endswith(
        "on cleanliness (2 of 2 sources)"
    )
