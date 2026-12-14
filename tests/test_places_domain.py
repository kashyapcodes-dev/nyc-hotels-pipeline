"""Spec 15, pure: names, the 75 m rule, the walk window, eligibility, selection, config."""

from __future__ import annotations

from datetime import date

import pytest
from places_fakes import AS_OF, HOTEL, Osm, R, S, W, World, at, cfg
from pydantic import ValidationError

from nychotels.domain.models import Geo, PlaceKind
from nychotels.domain.places import (
    PlacesConfig,
    Selection,
    build_index,
    months_before,
    normalize_place_name,
    osm_closed,
    place_named,
    select,
    valid_wikidata,
    walk_minutes,
    window_m,
)
from nychotels.settings import load_sources

PIZZA = {"amenity": "restaurant"}


def run(world: World, hotel: Geo = HOTEL, as_of: date = AS_OF) -> tuple[Selection, list[str]]:
    index = build_index(world.parse(), cfg(), as_of)
    return select(index, hotel, cfg()), [c.name for c in index.candidates]


def pair(
    n: int,
    name: str,
    geo: Geo,
    cuisine: str = "Pizza",
    *,
    amenity: str = "restaurant",
    gap: float = 5,
) -> tuple[R, Osm]:
    """A DOHMH place and its OSM twin `gap` metres away (two publishers)."""
    return (
        R(f"5{n:07d}", name.upper(), cuisine, geo),
        Osm(1000 + n, name, at(gap, origin=geo), {"amenity": amenity}),
    )


def world_of(*pairs: tuple[R, Osm], **rest: list) -> World:  # type: ignore[type-arg]
    return World(dohmh=[p[0] for p in pairs], food=[p[1] for p in pairs], **rest)


def shown(sel: Selection, kind: PlaceKind) -> list[str]:
    return [c.candidate.name for c in sel.chosen if c.candidate.kind is kind]


# ----------------------------------------------------------------------------- names
def test_name_normalization_ignores_case_punctuation_and_generic_words() -> None:
    same = [
        "Joe's Pizza",
        "JOE'S PIZZA",
        "joe\u2019s  pizza.",
        "The Joe's Pizza Restaurant",
        "Joes Pizza",
    ]
    assert len({normalize_place_name(n) for n in same}) == 1
    assert normalize_place_name("Black & White Cafe") == normalize_place_name("black and white")
    assert normalize_place_name("Cafe Luna NYC") == normalize_place_name("LUNA")
    assert normalize_place_name("Luna New York") == normalize_place_name("Luna")


def test_generic_words_never_empty_a_name() -> None:
    for name in ("The Bar", "Coffee", "The Grill Kitchen", "NYC"):
        assert normalize_place_name(name) != ""
    assert normalize_place_name("The Bar") != normalize_place_name("The Grill")


def test_different_names_do_not_match() -> None:
    assert normalize_place_name("Joe's Pizza") != normalize_place_name("Joe's Diner")
    assert not place_named("Joe's Pizza", "a record for Mario's Pizza")
    assert place_named("Joe's Pizza", '"dba":"JOE\'S PIZZA","street":"WEST 45"')


# ----------------------------------------------------------------------------- 75 m rule
@pytest.mark.parametrize(("gap", "matched"), [(74.0, True), (76.0, False)])
def test_name_match_needs_two_records_within_75_m(gap: float, matched: bool) -> None:
    d, o = pair(1, "Joe's Pizza", at(100), gap=gap)
    (cand,) = build_index(world_of((d, o)).parse(), cfg(), AS_OF).candidates
    assert (cand.check is not None) is matched


def test_nearest_osm_candidate_wins_then_lowest_id() -> None:
    d = R("50000001", "JOE'S PIZZA", "Pizza", at(100))
    near, far = (
        Osm(9, "Joe's Pizza", at(100 + 30), PIZZA),
        Osm(2, "Joe's Pizza", at(100 + 50), PIZZA),
    )
    (cand,) = build_index(World(dohmh=[d], food=[far, near]).parse(), cfg(), AS_OF).candidates
    assert cand.check is not None and '"id":9,' in cand.check.quote  # nearest, not lowest id
    north, south = Osm(7, "Joe's Pizza", at(140), PIZZA), Osm(3, "Joe's Pizza", at(60), PIZZA)
    (tied,) = build_index(World(dohmh=[d], food=[north, south]).parse(), cfg(), AS_OF).candidates
    assert tied.check is not None and '"id":3,' in tied.check.quote  # equally near: lowest id


def test_one_osm_element_serves_one_place() -> None:
    a = R("50000001", "JOE'S PIZZA", "Pizza", at(100))
    b = R("50000002", "JOE'S PIZZA", "Pizza", at(110))
    osm = Osm(1, "Joe's Pizza", at(104), PIZZA)
    got = build_index(World(dohmh=[a, b], food=[osm]).parse(), cfg(), AS_OF).candidates
    assert sorted(c.check is not None for c in got) == [False, True]
    nearest = next(c for c in got if c.check is not None)
    assert nearest.source_id == "50000001"  # 4 m beats 6 m


# ----------------------------------------------------------------------------- prefix match
def _dohmh_osm(dohmh_name: str, osm_name: str, gap: float, *, n: int = 1) -> tuple[R, Osm]:
    geo = at(100)
    return (
        R(f"5{n:07d}", dohmh_name, "Pizza", geo),
        Osm(1000 + n, osm_name, at(gap, origin=geo), PIZZA),
    )


@pytest.mark.parametrize(
    ("dohmh_name", "osm_name", "gap", "matched"),
    [
        ("CHIPOTLE MEXICAN GRILL", "Chipotle", 62.0, True),  # AC-1
        ("DIG INN", "Dig", 50.0, True),  # AC-2
        ("CHIPOTLE MEXICAN GRILL", "Chipotle", 80.0, False),  # AC-4
        ("DIG", "Digital Cafe", 30.0, False),  # AC-6
        ("DIGITAL CAFE", "Dig", 30.0, False),  # AC-6, other direction
    ],
)
def test_prefix_name_match(dohmh_name: str, osm_name: str, gap: float, matched: bool) -> None:
    d, o = _dohmh_osm(dohmh_name, osm_name, gap)
    (cand,) = build_index(World(dohmh=[d], food=[o]).parse(), cfg(), AS_OF).candidates
    assert (cand.check is not None) is matched


def test_exact_name_beats_a_nearer_prefix_name() -> None:  # AC-3
    d = R("50000001", "CHIPOTLE MEXICAN GRILL", "Pizza", at(100))
    prefix = Osm(1, "Chipotle", at(100 + 10), PIZZA)
    exact = Osm(2, "Chipotle Mexican Grill", at(100 + 40), PIZZA)
    (cand,) = build_index(World(dohmh=[d], food=[prefix, exact]).parse(), cfg(), AS_OF).candidates
    assert cand.check is not None and '"id":2,' in cand.check.quote


def test_one_osm_serves_the_nearer_of_two_prefix_places() -> None:  # AC-5
    a = R("50000001", "PURE THAI COOKHOUSE", "Thai", at(100))
    b = R("50000002", "PURE THAI COOKHOUSE", "Thai", at(112))
    osm = Osm(1, "Pure Thai", at(104), PIZZA)
    got = build_index(World(dohmh=[a, b], food=[osm]).parse(), cfg(), AS_OF).candidates
    assert sorted(c.check is not None for c in got) == [False, True]
    assert next(c for c in got if c.check is not None).source_id == "50000001"
    north, south = Osm(7, "Pure Thai", at(124), PIZZA), Osm(3, "Pure Thai", at(76), PIZZA)
    (tied,) = build_index(World(dohmh=[a], food=[north, south]).parse(), cfg(), AS_OF).candidates
    assert tied.check is not None and '"id":3,' in tied.check.quote  # equally near: lowest id


def test_prefix_match_check_is_set_through_build_index() -> None:  # AC-8
    d, o = _dohmh_osm("FICTIONAL SUSHI HOUSE", "Fictional Sushi", 20.0)
    (cand,) = build_index(World(dohmh=[d], food=[o]).parse(), cfg(), AS_OF).candidates
    assert cand.check is not None and cand.name == "Fictional Sushi"


def test_nys_grocery_prefix_match_shares_the_rule() -> None:
    shop = Osm(1, "Fictional Grocery Store", at(100), {"shop": "grocery"})
    world = World(grocery=[shop], nys=[S("700001", "FICTIONAL GROCERY", at(130))])
    (cand,) = build_index(world.parse(), cfg(), AS_OF).candidates
    assert cand.check is not None


# ----------------------------------------------------------------------------- walk window
def test_walk_window_boundary() -> None:
    assert window_m(10) == pytest.approx(615.38, abs=0.01)
    assert walk_minutes(615) == 10 and walk_minutes(616) == 11
    inside = pair(1, "Inside Pizza", at(615))
    outside = pair(2, "Outside Pizza", at(616), "Thai")
    sel, _ = run(world_of(inside, outside))
    assert shown(sel, PlaceKind.RESTAURANT) == ["Inside Pizza"]
    assert sel.counts[PlaceKind.RESTAURANT].found == 1


# ----------------------------------------------------------------------------- eligibility
def test_dohmh_inspection_age_boundary() -> None:
    def inspected(months: int) -> tuple[tuple[date, str, date | None], ...]:
        return ((months_before(AS_OF, months), "A", None),)

    places = [
        ("Eleven", inspected(11)),
        ("Twelve", inspected(12)),
        ("Thirteen", inspected(13)),
    ]
    pairs = []
    for i, (name, ins) in enumerate(places):
        d, o = pair(i + 1, f"{name} Pizza", at(100 + 50 * i), f"Cuisine{i}")
        pairs.append((R(d.camis, d.name, d.cuisine, d.geo, ins), o))
    index = build_index(world_of(*pairs).parse(), cfg(), AS_OF)
    assert sorted(c.name for c in index.candidates) == ["Eleven Pizza", "Twelve Pizza"]
    assert index.stats.not_operating == 1


def test_latest_graded_row_decides_the_grade() -> None:
    d1, o1 = pair(1, "Lapsed Pizza", at(100), "Pizza")
    d2, o2 = pair(2, "Slipped Pizza", at(120), "Thai")
    d3, o3 = pair(3, "Pending Cafe", at(140), "Coffee/Tea", amenity="cafe")
    lapsed = R(
        d1.camis,
        d1.name,
        d1.cuisine,
        d1.geo,
        ((date(2026, 1, 5), "A", None), (date(2026, 7, 1), "", None)),
    )
    slipped = R(
        d2.camis,
        d2.name,
        d2.cuisine,
        d2.geo,
        ((date(2026, 1, 5), "A", None), (date(2026, 7, 1), "B", None)),
    )
    cafe_row = R(d3.camis, d3.name, d3.cuisine, d3.geo, ((date(2026, 7, 1), "B", None),))
    index = build_index(world_of((lapsed, o1), (slipped, o2), (cafe_row, o3)).parse(), cfg(), AS_OF)
    by_name = {c.name: c for c in index.candidates}
    assert by_name["Lapsed Pizza"].grade == "A"  # the ungraded latest visit does not erase it
    assert by_name["Lapsed Pizza"].grade_date == date(2026, 1, 5)
    assert "Slipped Pizza" not in by_name  # restaurants need A
    assert by_name["Pending Cafe"].kind is PlaceKind.CAFE and by_name["Pending Cafe"].grade == "B"


def test_no_coordinates_are_dropped_and_counted() -> None:
    nowhere = R("50000009", "GHOST PIZZA", "Pizza", None)
    index = build_index(World(dohmh=[nowhere]).parse(), cfg(), AS_OF)
    assert index.candidates == [] and index.stats.no_coords == 1


def test_osm_closed_markers() -> None:
    keys = cfg().closed_keys
    assert osm_closed({"amenity": "bar", "disused:amenity": "pub"}, keys)
    assert osm_closed({"shop": "grocery", "was:shop": "grocery"}, keys)
    assert osm_closed({"amenity": "cafe", "opening_hours": "off"}, keys)
    assert osm_closed({"amenity": "cafe", "abandoned": "yes"}, keys)
    assert not osm_closed({"amenity": "cafe", "opening_hours": "Mo-Fr 08:00-17:00"}, keys)


def test_closed_osm_twin_is_dropped_and_counted() -> None:
    d, o = pair(1, "Old Pub", at(100), "American", amenity="pub")
    twin = Osm(o.id, o.name, o.geo, {**o.tags, "disused:amenity": "pub"})
    index = build_index(World(dohmh=[d], food=[twin]).parse(), cfg(), AS_OF)
    assert index.stats.osm_closed == 1
    (cand,) = index.candidates  # DOHMH still knows it, but one publisher only
    assert cand.check is None


@pytest.mark.parametrize("tag", ["Q42", "Q1", "Q9100"])
def test_wikidata_filter_accepts_item_ids(tag: str) -> None:
    assert valid_wikidata(tag)


@pytest.mark.parametrize("tag", [None, "", "q42", "Q0", "Q01", "foo", "Q4 2", " Q42"])
def test_wikidata_filter_rejects_the_rest(tag: str | None) -> None:
    assert not valid_wikidata(tag)


def test_attractions_need_wikidata_and_a_name() -> None:
    tags = {"tourism": "museum"}
    sights = [
        Osm(1, "Has Wikidata", at(100), {**tags, "wikidata": "Q1"}),
        Osm(2, "No Wikidata", at(110), tags),
        Osm(3, "Bad Wikidata", at(120), {**tags, "wikidata": "q3"}),
        Osm(4, None, at(130), {**tags, "wikidata": "Q4"}),
        Osm(5, "Wrong Kind", at(140), {"tourism": "hotel", "wikidata": "Q5"}),
    ]
    world = World(attractions=sights, wikidata=[W("Q1", "Has Wikidata", at(100))])
    index = build_index(world.parse(), cfg(), AS_OF)
    assert [c.name for c in index.candidates] == ["Has Wikidata"]
    assert index.stats.no_wikidata == 2 and index.stats.osm_unnamed == 1


# ----------------------------------------------------------------------------- selection
def test_caps_per_category() -> None:
    kinds = [
        ("restaurant", "restaurant", "Pizza"),
        ("cafe", "cafe", "Coffee/Tea"),
        ("bar", "bar", "American"),
    ]
    pairs = []
    n = 0
    for _, amenity, cuisine in kinds:
        for i in range(7):
            n += 1
            c = cuisine if amenity != "restaurant" else f"{cuisine}{i}"
            pairs.append(
                pair(
                    n, f"{amenity.title()} Spot {chr(65 + i)}", at(50 + 20 * n), c, amenity=amenity
                )
            )
    sights = [
        Osm(10 + i, f"Sight {i}", at(60 + 10 * i), {"tourism": "museum", "wikidata": f"Q{10 + i}"})
        for i in range(5)
    ]
    shops = [Osm(30 + i, f"Market {i}", at(70 + 10 * i), {"shop": "supermarket"}) for i in range(3)]
    world = world_of(
        *pairs,
        attractions=sights,
        grocery=shops,
        wikidata=[W(f"Q{10 + i}", f"Sight {i}", at(60 + 10 * i)) for i in range(5)],
        nys=[S(f"7{i}", f"Market {i}".upper(), at(70 + 10 * i)) for i in range(3)],
    )
    sel, _ = run(world)
    got = {k: len(shown(sel, k)) for k in sel.counts}
    assert got == {
        PlaceKind.RESTAURANT: 5,
        PlaceKind.CAFE: 3,
        PlaceKind.BAR: 2,
        PlaceKind.ATTRACTION: 3,
        PlaceKind.GROCERY: 1,
    }
    assert (
        sel.counts[PlaceKind.RESTAURANT].matched == 7
        and sel.counts[PlaceKind.RESTAURANT].shown == 5
    )
    assert shown(sel, PlaceKind.ATTRACTION) == ["Sight 0", "Sight 1", "Sight 2"]  # nearest first


def test_order_is_walk_then_distance_then_name_then_id() -> None:
    # two places at one point (same distance), a third a little nearer
    near = pair(1, "Zeta Pizza", at(200), "Pizza")
    tie_b = pair(2, "Beta Thai", at(300), "Thai")
    tie_a = pair(3, "Alpha Sushi", at(300), "Sushi")
    sel, _ = run(world_of(near, tie_b, tie_a))
    assert shown(sel, PlaceKind.RESTAURANT) == ["Zeta Pizza", "Alpha Sushi", "Beta Thai"]
    again, _ = run(world_of(tie_a, tie_b, near))  # input order does not matter
    assert shown(again, PlaceKind.RESTAURANT) == shown(sel, PlaceKind.RESTAURANT)


def test_one_restaurant_per_cuisine_keeps_the_nearest() -> None:
    cuisines = ["Pizza", "Thai", "Sushi", "Greek", "Indian", "Mexican"]
    pairs = [pair(i + 1, f"Place {i}", at(100 + 40 * i), c) for i, c in enumerate(cuisines)]
    twin = pair(9, "Second Pizza", at(70), "Pizza")  # nearer than Place 0 (100 m): wins Pizza
    sel, _ = run(world_of(*pairs, twin))
    names = shown(sel, PlaceKind.RESTAURANT)
    assert len(names) == 5 and names[0] == "Second Pizza"
    assert "Place 0" not in names and "Place 5" not in names  # 6 cuisines, 5 slots


def test_unmatched_places_are_never_chosen_and_are_counted() -> None:
    matched = pair(1, "Both Pizza", at(100))
    lonely = R("50000002", "LONELY THAI", "Thai", at(110))
    osm_only = Osm(77, "Osm Only Diner", at(120), PIZZA)
    world = World(
        dohmh=[matched[0], lonely],
        food=[matched[1], osm_only],
        attractions=[Osm(1, "No Match Museum", at(100), {"tourism": "museum", "wikidata": "Q1"})],
        grocery=[Osm(2, "Lone Grocery", at(100), {"shop": "grocery"})],
        wikidata=[W("Q1", "Different Label", at(100))],
    )
    sel, _ = run(world)
    r = sel.counts[PlaceKind.RESTAURANT]
    assert shown(sel, PlaceKind.RESTAURANT) == ["Both Pizza"]
    assert (r.found, r.matched, r.shown, r.single_source, r.osm_only) == (2, 1, 1, 1, 1)
    for kind in (PlaceKind.ATTRACTION, PlaceKind.GROCERY):
        c = sel.counts[kind]
        assert (c.found, c.matched, c.shown, c.single_source) == (1, 0, 0, 1)
    assert [c.candidate.name for c in sel.chosen] == ["Both Pizza"]


def test_a_chain_appears_once_at_its_nearest_branch() -> None:
    a = pair(1, "Chain Pizza", at(300), "Pizza")
    b = pair(2, "Chain Pizza", at(150), "Greek")  # same name, another cuisine, nearer
    sel, _ = run(world_of(a, b))
    (only,) = [c for c in sel.chosen if c.candidate.kind is PlaceKind.RESTAURANT]
    assert only.candidate.source_id == b[0].camis


@pytest.mark.parametrize(("gap", "matched"), [(149.0, True), (151.0, False)])
def test_wikidata_match_radius_is_150_m(gap: float, matched: bool) -> None:
    sight = Osm(1, "Fictional Museum", at(100), {"tourism": "museum", "wikidata": "Q1"})
    world = World(attractions=[sight], wikidata=[W("Q1", "Fictional Museum", at(100 + gap))])
    (cand,) = build_index(world.parse(), cfg(), AS_OF).candidates
    assert (cand.check is not None) is matched


def test_wikidata_label_or_coordinates_missing_is_no_match() -> None:
    sight = Osm(1, "Fictional Museum", at(100), {"tourism": "museum", "wikidata": "Q1"})
    for item in (
        W("Q1", None, at(100)),
        W("Q1", "Fictional Museum", None),
        W("Q1", "Other", at(100)),
    ):
        (cand,) = build_index(
            World(attractions=[sight], wikidata=[item]).parse(), cfg(), AS_OF
        ).candidates
        assert cand.check is None
    (absent,) = build_index(World(attractions=[sight]).parse(), cfg(), AS_OF).candidates
    assert absent.check is None  # item never downloaded


@pytest.mark.parametrize(("gap", "matched"), [(74.0, True), (76.0, False)])
def test_nys_grocery_match_is_75_m(gap: float, matched: bool) -> None:
    shop = Osm(1, "Fictional Grocery", at(100), {"shop": "grocery"})
    world = World(grocery=[shop], nys=[S("700001", "FICTIONAL GROCERY", at(100 + gap))])
    (cand,) = build_index(world.parse(), cfg(), AS_OF).candidates
    assert (cand.check is not None) is matched


# ----------------------------------------------------------------------------- config
def test_places_yaml_is_valid_and_caps_are_the_spec() -> None:
    c = cfg()
    assert c.window_minutes == 10 and c.match_radius_m == 75 and c.operating_months == 12
    assert {k: v.max for k, v in c.categories.items()} == {
        "restaurant": 5, "cafe": 3, "bar": 2, "attraction": 3, "grocery": 1,
    }  # fmt: skip
    assert c.category(PlaceKind.ATTRACTION).wikidata_radius_m == 150


def test_config_validation_rejects_bad_values() -> None:
    good = cfg().model_dump(mode="json")
    bad_cap = {
        **good,
        "categories": {**good["categories"], "bar": {**good["categories"]["bar"], "max": 0}},
    }
    with pytest.raises(ValidationError):
        PlacesConfig.model_validate(bad_cap)
    bad_tag = {**good, "categories": {**good["categories"]}}
    bad_tag["categories"]["grocery"] = {
        **good["categories"]["grocery"],
        "tags": {"leisure": ["park"]},
    }
    with pytest.raises(ValidationError):
        PlacesConfig.model_validate(bad_tag)
    with pytest.raises(ValidationError):
        PlacesConfig.model_validate({**good, "match_radius_m": 500})
    short = {**good, "categories": {k: v for k, v in good["categories"].items() if k != "bar"}}
    with pytest.raises(ValidationError):
        PlacesConfig.model_validate(short)


def test_sources_yaml_has_the_open_data_hosts() -> None:
    sources = load_sources()
    assert sources.domains["overpass-api.de"].tier == 2
    assert sources.domains["overpass-api.de"].source_type.value == "map_provider"
    apis = sources.apis
    assert apis["data.cityofnewyork.us"].interval_s == 1.0
    assert apis["data.ny.gov"].interval_s == 1.0
    assert apis["overpass-api.de"].interval_s == 10.0
    assert apis["www.wikidata.org"].interval_s == 1.0
    assert apis["overpass-api.de"].max_bytes and apis["data.cityofnewyork.us"].max_bytes
    assert apis["geosearch.planninglabs.nyc"].max_bytes is None  # default stays
