"""Text primitives: normalizers, URL host reduction and the quote-provenance check.

Pure and dependency-free (besides `fees` for the multi-quote excerpt rule). Everything that
compares or keys on names, addresses and domains builds on these.
"""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache
from urllib.parse import urlsplit

import tldextract

from nychotels.domain.fees import FEE_ATTRIBUTES, SEGMENT_SEP


def normalize_text(s: str) -> str:
    """Accent-, case-, punctuation- and whitespace-insensitive form. '&' reads as 'and'."""
    decomposed = unicodedata.normalize("NFKD", s)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    lowered = stripped.casefold().replace("&", " and ")
    lowered = re.sub("['\\u2019]", "", lowered)  # apostrophes: "Macy's" == "Macys"
    return " ".join(re.sub(r"[^0-9a-z]+", " ", lowered).split())


def normalize_whitespace(s: str) -> str:
    return " ".join(s.split())


@lru_cache(maxsize=4)
def _normalized_body(text: str) -> str:
    """Whitespace-normalized text, kept for the last few bodies: a run that quotes many records
    of one multi-megabyte snapshot (spec 15) normalizes it once."""
    return normalize_whitespace(text)


def quote_in_text(quote: str, text: str) -> bool:
    """Provenance check: the quote appears literally in the text, whitespace-normalized."""
    q = normalize_whitespace(quote)
    return bool(q) and q in _normalized_body(text)


def excerpt_in_text(attribute: str, excerpt: str, text: str) -> bool:
    """Provenance check for a claim's excerpt. A fee excerpt may hold several component quotes,
    one per line (spec 17): each must appear literally. Every other excerpt is one quote."""
    if attribute in FEE_ATTRIBUTES:
        parts = [p for p in excerpt.split(SEGMENT_SEP) if p.strip()]
        return bool(parts) and all(quote_in_text(p, text) for p in parts)
    return quote_in_text(excerpt, text)


_ADDRESS_PHRASES = {"avenue of the americas": "6 ave"}
_ADDRESS_TOKENS = {
    "street": "st",
    "avenue": "ave",
    "av": "ave",
    "west": "w",
    "east": "e",
    "north": "n",
    "south": "s",
    "boulevard": "blvd",
    "place": "pl",
    "square": "sq",
    "road": "rd",
    "drive": "dr",
    "lane": "ln",
}
_UNIT_ORDINALS = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7,
    "eighth": 8, "ninth": 9, "tenth": 10, "eleventh": 11, "twelfth": 12, "thirteenth": 13,
    "fourteenth": 14, "fifteenth": 15, "sixteenth": 16, "seventeenth": 17, "eighteenth": 18,
    "nineteenth": 19,
}  # fmt: skip
_TEEN_CARDINALS = {
    "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19,
}  # fmt: skip
_TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}  # fmt: skip
_TENS_ORDINALS = {
    "twentieth": 20, "thirtieth": 30, "fortieth": 40, "fiftieth": 50,
    "sixtieth": 60, "seventieth": 70, "eightieth": 80, "ninetieth": 90,
}  # fmt: skip
# spelled house numbers: 'Two E 55th St' == '2 E 55th St'
CARDINAL_WORDS = {
    "one": "1",
    "two": "2",
    "three": "3",
    "four": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "nine": "9",
    "ten": "10",
    "eleven": "11",
    "twelve": "12",
}
# words that do not change which hotel a name means: 'The Knickerbocker Hotel'
_NAME_FILLER = frozenset({"the", "hotel"})
_NUMERIC_ORDINAL = re.compile(r"^(\d+)(st|nd|rd|th)$")


def _word_value(tok: str) -> int | None:
    """Value of one number word (cardinal or ordinal, 1-99), else None."""
    if tok in CARDINAL_WORDS:
        return int(CARDINAL_WORDS[tok])
    return (
        _TEEN_CARDINALS.get(tok)
        or _UNIT_ORDINALS.get(tok)
        or _TENS.get(tok)
        or _TENS_ORDINALS.get(tok)
    )


def _number_words_to_digits(tokens: list[str]) -> list[str]:
    """Spelled numbers become digits: 'fifty fourth' -> '54', 'one hundred twenty fifth' -> '125',
    'second' -> '2'. Compounds are a tens word then a unit word (the hyphen is already a space)."""
    out: list[str] = []
    i = 0
    while i < len(tokens):
        tok, nxt = tokens[i], tokens[i + 1] if i + 1 < len(tokens) else ""
        hundreds = 0
        if tok in CARDINAL_WORDS and nxt == "hundred" and len(CARDINAL_WORDS[tok]) == 1:
            hundreds, i = int(CARDINAL_WORDS[tok]) * 100, i + 2
            if i >= len(tokens) or _word_value(tokens[i]) is None:
                out.append(str(hundreds))
                continue
            tok, nxt = tokens[i], tokens[i + 1] if i + 1 < len(tokens) else ""
        value = _word_value(tok)
        if value is None:
            out.append(tok)
        else:
            unit = _word_value(nxt) if tok in _TENS else None
            if unit is not None and unit < 10:
                value, i = value + unit, i + 1
            out.append(str(hundreds + value))
        i += 1
    return out


def normalize_address(s: str) -> str:
    """Street line in canonical form: '151 West 54th Street' -> '151 w 54 st'. Spelled numbers
    read as digits: 'One Hundred Twenty-Fifth Street' -> '125 st'."""
    text = normalize_text(s)
    for phrase, repl in _ADDRESS_PHRASES.items():
        text = text.replace(phrase, repl)
    out: list[str] = []
    for tok in _number_words_to_digits(text.split()):
        m = _NUMERIC_ORDINAL.match(tok)
        out.append(m.group(1) if m else _ADDRESS_TOKENS.get(tok, tok))
    return " ".join(out)


def normalize_name(s: str) -> str:
    """Hotel name without filler words: 'The Plaza Hotel' -> 'plaza'. A name made only of
    filler keeps its words."""
    words = normalize_text(s).split()
    return " ".join([w for w in words if w not in _NAME_FILLER] or words)


# Bundled list, no network. `example` (RFC 2606, reserved: never a real site) counts as a suffix
# so eval fixtures on `*.example` hosts have registrable domains (spec 08).
_TLD = tldextract.TLDExtract(suffix_list_urls=(), cache_dir=None, extra_suffixes=("example",))


def registrable_domain(url_or_host: str) -> str | None:
    """eTLD+1 of a URL or host ('https://www.hilton.com/x' -> 'hilton.com'); None if none."""
    host = urlsplit(url_or_host).hostname if "//" in url_or_host else url_or_host
    if not host:
        return None
    ext = _TLD(host)
    if not ext.domain or not ext.suffix:
        return None
    return f"{ext.domain}.{ext.suffix}".lower()
