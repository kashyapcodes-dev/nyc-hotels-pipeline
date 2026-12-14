"""Spec 17 taxes: the loader of `config/tax_rules.yaml` (what it refuses) and the pure lookup
by date, on fixtures and on the committed file."""

from __future__ import annotations

import copy
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from nychotels.domain.taxes import effective_rules, parse_tax_rules
from nychotels.settings import load_tax_rules

CITE = {
    "authority": "NYS Dept of Taxation and Finance",
    "url": "https://www.tax.ny.gov/pubs/x.htm",
    "checked_on": "2026-12-02",
}


def rule(**kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": "city_tax",
        "label": "City tax",
        "kind": "percent_of_room_rate",
        "rate_percent": 5.0,
        "effective_from": date(2025, 1, 1),
        "effective_to": None,
        "citations": [dict(CITE)],
    }
    return base | kw


def file(*rules: dict[str, Any]) -> dict[str, Any]:
    return {"official_domain_suffixes": [".gov", ".ny.us"], "rules": list(rules)}


def test_valid_file_loads() -> None:
    [r] = parse_tax_rules(file(rule()))
    assert (r.id, r.display) == ("city_tax", "5% of room rate")
    flat = parse_tax_rules(file(rule(kind="flat_per_night", rate_percent=None, amount_usd=2.0)))
    assert flat[0].display == "$2.00 per night"


@pytest.mark.parametrize(
    ("bad", "match"),
    [
        (rule(kind="per_room"), "kind"),
        (rule(rate_percent=None), "needs rate_percent"),
        (rule(kind="flat_per_night", rate_percent=None), "needs amount_usd"),
        (rule(kind="flat_per_night", amount_usd=2.0), "needs amount_usd"),
        (rule(rate_percent=0), "greater than 0"),
        (rule(rate_percent=31), "less than or equal"),
        (rule(kind="flat_per_night", rate_percent=None, amount_usd=500), "less than or equal"),
        (rule(effective_to=date(2024, 12, 31)), "before effective_from"),
        (rule(citations=[]), "at least 1"),
        (rule(citations=[{**CITE, "url": "https://www.taxfacts.com/nyc"}]), "not an official"),
        (rule(citations=[{**CITE, "url": "http://www.tax.ny.gov/x"}]), "not an official"),
        (rule(citations=[{**CITE, "url": "https://tax.ny.gov.evil.example/x"}]), "not an official"),
    ],
)
def test_loader_refuses(bad: dict[str, Any], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        parse_tax_rules(file(bad))


def test_consecutive_rows_must_meet_exactly() -> None:
    first = rule(effective_to=date(2025, 12, 31))
    ok = rule(effective_from=date(2026, 1, 1), rate_percent=6.0)
    assert len(parse_tax_rules(file(first, ok))) == 2
    with pytest.raises(ValidationError, match="gap or overlap"):  # a gap
        parse_tax_rules(file(first, rule(effective_from=date(2026, 1, 2))))
    with pytest.raises(ValidationError, match="gap or overlap"):  # an overlap
        parse_tax_rules(file(first, rule(effective_from=date(2025, 12, 31))))


def test_two_open_ended_rows_are_refused() -> None:
    with pytest.raises(ValidationError, match="open-ended"):
        parse_tax_rules(file(rule(), rule(effective_from=date(2026, 1, 1))))


def test_lookup_on_the_boundary_dates_of_a_two_row_fixture() -> None:
    rules = parse_tax_rules(
        file(
            rule(effective_from=date(2025, 1, 1), effective_to=date(2025, 12, 31)),
            rule(effective_from=date(2026, 1, 1), rate_percent=6.0),
            rule(id="other", label="Other", rate_percent=1.0),
        )
    )

    def rates(on: date) -> dict[str, float | None]:
        return {r.id: r.rate_percent for r in effective_rules(rules, on)}

    assert rates(date(2024, 12, 31)) == {}  # before the first effective_from
    assert rates(date(2025, 1, 1)) == {"city_tax": 5.0, "other": 1.0}
    assert rates(date(2025, 12, 31)) == {"city_tax": 5.0, "other": 1.0}
    assert rates(date(2026, 1, 1)) == {"city_tax": 6.0, "other": 1.0}


def test_an_id_with_no_row_in_force_is_omitted() -> None:
    rules = parse_tax_rules(file(rule(effective_to=date(2025, 6, 30))))
    assert effective_rules(rules, date(2025, 7, 1)) == []


def test_committed_file_today_has_the_four_current_rules() -> None:
    rules = load_tax_rules()
    now = effective_rules(rules, date(2026, 12, 2))
    assert [(r.id, r.display) for r in now] == [
        ("nys_nyc_sales_tax", "8.875% of room rate"),
        ("nyc_hotel_occupancy_tax", "5.875% of room rate"),
        ("nyc_hotel_room_fixed_tax", "$2.00 per night"),
        ("nys_hotel_unit_fee", "$1.50 per night"),
    ]
    assert all(
        r.citations and all(c.checked_on == date(2026, 12, 2) for c in r.citations) for r in now
    )


def test_committed_occupancy_rate_ends_with_the_official_period() -> None:
    by_id = {r.id: r for r in load_tax_rules()}
    occupancy = by_id["nyc_hotel_occupancy_tax"]
    assert occupancy.effective_to == date(2027, 11, 30)  # NYC-HTX 2026: before 2027-12-01
    after = {r.id for r in effective_rules(list(by_id.values()), date(2027, 12, 1))}
    assert "nyc_hotel_occupancy_tax" not in after  # an expired rule is never shown
    assert copy.deepcopy(after) == {
        "nys_nyc_sales_tax",
        "nyc_hotel_room_fixed_tax",
        "nys_hotel_unit_fee",
    }


def test_a_file_that_does_not_validate_stops_the_load(tmp_path: Path) -> None:
    """`hotels site build` loads the file when it starts, so a bad file fails the build."""
    bad = tmp_path / "tax_rules.yaml"
    bad.write_text("official_domain_suffixes: ['.gov']\nrules: []\n")
    with pytest.raises(ValidationError):
        load_tax_rules(bad)
