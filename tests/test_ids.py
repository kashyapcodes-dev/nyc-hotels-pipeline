from __future__ import annotations

import pytest

from nychotels.domain.ids import canonical_json, content_hash, dedupe_key, slug, street_line
from nychotels.domain.models import Geo


def test_slug() -> None:
    assert slug("The Plaza Hotel & Spa") == "the-plaza-hotel-and-spa"
    assert slug("Hôtel  Édison!") == "hotel-edison"
    with pytest.raises(ValueError):
        slug("!!!")


def test_dedupe_key_ignores_formatting() -> None:
    a = dedupe_key("Hotel Edison", "228 W 47th St, New York, NY 10036")
    b = dedupe_key("HOTEL EDISON", "228 West 47th Street, NYC")
    assert a == b == "hotel edison|228 w 47 st"
    assert dedupe_key("Hotel Edison", "229 W 47th St") != a


def test_street_line() -> None:
    assert street_line("6 Times Square, New York, NY 10036") == "6 Times Square"


def test_canonical_json_is_stable() -> None:
    assert canonical_json({"b": 1, "a": [1, "é"]}) == '{"a":[1,"é"],"b":1}'
    assert canonical_json(Geo(lng=-73.9, lat=40.7)) == '{"lat":40.7,"lng":-73.9}'


def test_content_hash() -> None:
    assert content_hash("abc") == content_hash(b"abc")
    assert content_hash("abc") == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
