"""`normalize_address`: spelled-out and numeric street names and house numbers compare equal."""

from __future__ import annotations

import pytest

from nychotels.domain.text import normalize_address


@pytest.mark.parametrize(
    ("spelled", "numeric"),
    [
        ("151 West Fifty-Fourth Street", "151 W 54th St"),
        ("310 West Fortieth Street", "310 W 40 St"),
        ("1 East Twenty Third Street", "1 E 23rd St"),
        ("One Hundred Twenty-Fifth Street", "125th St"),
        ("Two Hundred West 55th Street", "200 W 55th St"),
        ("871 Seventh Avenue", "871 7th Ave"),
        ("Thirteenth Street", "13th St"),
        ("Ninetieth Street", "90th St"),
        ("Two E 55th St", "2 E 55th St"),
        ("One Penn Plaza", "1 Penn Plaza"),
    ],
)
def test_spelled_equals_numeric(spelled: str, numeric: str) -> None:
    assert normalize_address(spelled) == normalize_address(numeric)


def test_non_numbers_untouched() -> None:
    assert normalize_address("Second Home Hotel, 5 Onewall St") == "2 home hotel 5 onewall st"
