"""Room facts in page text (spec 14): names, sizes, bed setups, occupancy, counts, years.

Each `parse_*` is a lenient-to-exact parser used as a pydantic BeforeValidator by the field
catalogue; `sizes_in`, `bed_words_found` and `number_in_quote` check a quote against a value.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

from nychotels.domain.models import BedConfig
from nychotels.domain.text import CARDINAL_WORDS, normalize_text


def parse_room_number(v: object) -> object:
    """'1,331 rooms' -> 1331. Exactly one number must be stated."""
    if not isinstance(v, str):
        return v
    numbers = re.findall(r"\d+", re.sub(r"(?<=\d),(?=\d{3}\b)", "", v))
    if len(numbers) != 1:
        raise ValueError(f"expected one room count in {v!r}")
    return int(numbers[0])


_ROOM_FILLER = frozenset({"the", "room"})


def normalize_room_name(s: str) -> str:
    """Room type name without filler: 'The Deluxe King Room' -> 'deluxe king'. A name made
    only of filler keeps its words."""
    words = normalize_text(s).split()
    return " ".join([w for w in words if w not in _ROOM_FILLER] or words)


SQ_FT_PER_SQ_M = 10.7639
_NUM = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?"
_IMPERIAL = r"sq\.?\s?(?:ft|feet|foot)\b\.?|square\s+(?:feet|foot)\b|sqft\b|ft\s?²|ft2\b"
_METRIC = r"m²|m2\b|sqm\b|sq\.?\s?m\b\.?|square\s+met(?:er|re)s?\b"
_SIZE = re.compile(
    rf"(?<![\w.,])(?P<a>{_NUM})(?:\s*(?:{_IMPERIAL}|{_METRIC}))?(?:\s*(?:-|\u2013|\u2014|to)\s*(?P<b>{_NUM}))?"
    rf"\s*(?:(?P<imp>{_IMPERIAL})|(?P<met>{_METRIC}))",
    re.IGNORECASE,
)


def _sq_ft(number: str, metric: bool) -> int:
    x = float(number.replace(",", ""))
    return round(x * SQ_FT_PER_SQ_M) if metric else round(x)


def sizes_in(text: str) -> list[tuple[int, int]]:
    """Every room size stated in `text`, in order, as (min, max) in sq ft. A single number
    gives min == max; metric converts (x 10.7639, rounded). A number with no unit is not a size,
    and a reversed range is skipped. '300 sq ft', '300-350 sq. ft.', '300 ft²', '28 m²',
    '26 to 30 sqm', '28 square meters'."""
    out: list[tuple[int, int]] = []
    for m in _SIZE.finditer(text):
        metric = m["met"] is not None
        low = _sq_ft(m["a"], metric)
        high = _sq_ft(m["b"], metric) if m["b"] else low
        if low <= high:
            out.append((low, high))
    return out


def parse_size_range(v: object) -> object:
    """Text as the page states it -> {min, max}. Exactly one size with a unit must be stated."""
    if not isinstance(v, str):
        return v
    found = sizes_in(v)
    if len(set(found)) != 1:
        raise ValueError(f"expected one size with a unit (sq ft or m²) in {v!r}")
    return {"min": found[0][0], "max": found[0][1]}


_BED_KIND = {"king": "king", "queen": "queen", "double": "double", "full": "double", "twin": "twin"}
_BED_COUNT = {"1": 1, "one": 1, "a": 1, "an": 1, "2": 2, "two": 2}
_BED = re.compile(
    r"^(?:(?P<n>1|one|a|an|2|two) )?(?P<kind>king|queen|double|full|twin)(?P<plural>s)?"
    r"(?: size| sized)?(?: bed(?P<beds>s)?)?$"
)
_BED_PLAIN = {"bunk": "bunk", "bunk bed": "bunk", "bunk beds": "bunk"}
_BED_OTHER = re.compile(r"\b(?:sofa|sofabed|murphy|sleeper|rollaway|pullout|other)\b")
_BED_TWO = {"king": None, "queen": "two_queens", "double": "two_doubles", "twin": "two_twins"}


def parse_bed(v: object) -> object:
    """Exact synonyms only: '1 King', 'King bed', '2 Queen Beds', 'Two Double', '2 Twin',
    'Full bed' (= double), 'bunk beds'. A sofa bed alone or mixed with another bed is `other`.
    Anything else is rejected, never guessed."""
    if not isinstance(v, str):
        return v
    text = normalize_text(v).replace("pull out", "pullout").replace("sofa bed", "sofa")
    if text in {e.value for e in BedConfig} or text.replace(" ", "_") in {
        e.value for e in BedConfig
    }:
        return text.replace(" ", "_")
    if text in _BED_PLAIN:
        return _BED_PLAIN[text]
    m = _BED.match(text)
    if m:
        kind = _BED_KIND[m["kind"]]
        count = _BED_COUNT.get(m["n"] or "", 0)
        plural = bool(m["plural"] or m["beds"])
        if count == 0 and plural:
            count = 2 if kind != "king" else 0  # 'twin beds' / 'queens': two; 'kings': unclear
        if kind == "king":
            if count == 2:
                raise ValueError(f"two king beds is not a supported bed configuration: {v!r}")
            return "king"
        return _BED_TWO[kind] if count == 2 else kind
    if _BED_OTHER.search(text):
        return "other"
    raise ValueError(f"not a known bed configuration: {v!r}")


# A bed in a quote: an optional count, the kind, an optional plural "s", an optional "beds".
# Count 2 = "2"/"two" before it, a plural kind ("queens") or plural "beds" after it.
_BED_MENTION = re.compile(
    r"\b(?:(?P<n>\d+|one|two|a|an)\s+)?(?P<kind>king|queen|double|full|twin)(?P<s>s?)\b"
    r"(?:\s+(?P<beds>beds?))?"
)
_BED_SETUP = {
    BedConfig.KING: ("king", 1),
    BedConfig.QUEEN: ("queen", 1),
    BedConfig.TWO_QUEENS: ("queen", 2),
    BedConfig.DOUBLE: ("double", 1),
    BedConfig.TWO_DOUBLES: ("double", 2),
    BedConfig.TWIN: ("twin", 1),
    BedConfig.TWO_TWINS: ("twin", 2),
}
_OTHER_BED = re.compile(r"\b(?:sofa|sofabed|murphy|sleeper|rollaway|pull\s?out|daybed|futon)\b")


def _beds_in(text: str) -> set[tuple[str, int]]:
    out: set[tuple[str, int]] = set()
    for m in _BED_MENTION.finditer(text):
        kind = "double" if m["kind"] == "full" else m["kind"]
        pair = m["s"] or (m["beds"] or "").endswith("s") or m["n"] in ("2", "two")
        out.add((kind, 2 if pair else 1))
    return out


def bed_words_found(bed: BedConfig, quote: str, room_name: str | None = None) -> bool:
    """The quote names this bed setup in the page's words (the key token of `bed_config`).
    The room's own name is removed first ("Deluxe King" says nothing about the beds), and a
    singular bed does not match a count of two or a plural ("2 Queen Beds" is not a queen)."""
    text = normalize_text(quote)
    if room_name:
        text = text.replace(normalize_text(room_name), " ")
    text = text.replace("sofa bed", "sofa")
    if bed is BedConfig.OTHER:
        return _OTHER_BED.search(text) is not None
    if bed is BedConfig.BUNK:
        return re.search(r"\bbunk\b", text) is not None
    return _BED_SETUP[bed] in _beds_in(text)


_NUMBER_WORDS = re.compile(r"\b(" + "|".join(CARDINAL_WORDS) + r")\b", re.IGNORECASE)


def _words_to_digits(text: str) -> str:
    """'sleeps Four' -> 'sleeps 4' (one to twelve); the rest of the text is kept as written."""
    return _NUMBER_WORDS.sub(lambda m: CARDINAL_WORDS[m[1].lower()], text)


def _whole_numbers(text: str) -> list[int]:
    """Integers in the text: not part of a longer number or a decimal ('4.5', '14')."""
    return [
        int(n) for n in re.findall(r"(?<!\d)(?<!\d\.)(\d+)(?!\d)(?!\.\d)", _words_to_digits(text))
    ]


def parse_occupancy(v: object) -> object:
    """'Sleeps 4', '4 guests', 'up to four' -> 4. Exactly one number must be stated."""
    if not isinstance(v, str):
        return v
    numbers = set(_whole_numbers(v))
    if len(numbers) != 1:
        raise ValueError(f"expected one occupancy number in {v!r}")
    return numbers.pop()


def number_in_quote(n: int, quote: str) -> bool:
    """The quote states `n`, as digits or as a word ('four')."""
    return n in _whole_numbers(quote)


def parse_year(v: object) -> object:
    """'reopened in 2025 after a renovation' -> 2025. Exactly one year must be stated."""
    if not isinstance(v, str):
        return v
    years = set(re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", v))
    if len(years) != 1:
        raise ValueError(f"expected one year in {v!r}")
    return int(years.pop())


def check_not_future(year: int) -> int:
    if year > datetime.now(UTC).year:
        raise ValueError(f"renovation year {year} is in the future")
    return year
