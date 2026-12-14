"""Fees (spec 17): the value model of `mandatory_fee` and `pet_fee`, the pure text parser, the
comparator and the quote checks (key tokens) that `evidence/record.py` applies.

A fee is `{kind: none | per_night | per_stay, amount_usd, name}`; `amount_usd` is the TOTAL of
all named mandatory fees with the same period. Shapes the model cannot hold (percent, range,
capped, per person, per pet count, mixed period, no period) are rejected with
`unsupported fee shape: <code>` so the run summary can count them. `none` needs a quote that
itself says no such fee exists: silence proves nothing.

Pure: no database, no clock, no network. Self-contained so `domain/fields.py` can import it.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, cast

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from nychotels.domain.models import FeeKind

FEE_ATTRIBUTES = frozenset({"mandatory_fee", "pet_fee"})
SEGMENT_SEP = "\n"  # an excerpt of several component quotes: one quote per line
SHAPE_PREFIX = "unsupported fee shape: "
SHAPES = ("percent", "range", "capped", "per_person", "per_pet_count", "mixed_period", "no_period")
MIN_FEE, MAX_FEE = Decimal("0.01"), Decimal("1000.00")
_CENT = Decimal("0.01")


class FeeShapeError(ValueError):
    """A fee the model deliberately does not hold; `shape` is one of `SHAPES`."""

    def __init__(self, shape: str) -> None:
        super().__init__(f"{SHAPE_PREFIX}{shape}")
        self.shape = shape


def shape_of(message: str) -> str | None:
    """The shape code inside a validation message, if it is an unsupported-shape rejection."""
    i = message.find(SHAPE_PREFIX)
    if i < 0:
        return None
    code = message[i + len(SHAPE_PREFIX) :].split()[0].strip(".,;:()'\"")
    return code if code in SHAPES else None


# --------------------------------------------------------------------------- #
# Text parser
# --------------------------------------------------------------------------- #
_AMOUNT = re.compile(
    r"(?:\$|\busd\s?)\s?(?P<a>\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)"
    r"|(?P<b>\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)\s*(?:dollars?|usd)\b",
    re.IGNORECASE,
)
_NIGHT = re.compile(
    r"per[\s-]+night|\bnightly\b|\ba night\b|/\s?night|\beach night\b|\bper day\b|\bdaily\b"
    r"|\ba day\b|/\s?day|\bper room per night\b",
    re.IGNORECASE,
)
_STAY = re.compile(
    r"per[\s-]+stay|per[\s-]+visit|one[\s-]?time|per[\s-]+reservation|\bper booking\b"
    r"|\bonce per stay\b|/\s?stay",
    re.IGNORECASE,
)
_PERCENT = re.compile(r"%|\bpercent\b", re.IGNORECASE)
_RANGE = re.compile(r"\d\s*(?:-|\u2013|\u2014|\bto\b)\s*\$?\s*\d", re.IGNORECASE)
_CAPPED = re.compile(
    r"\bmax(?:imum)?\b|\bcapped\b|\bup to\b|\bnot to exceed\b|\bfirst \d+ nights?\b"
    r"|\blimited to \d+ nights?\b|\bat most\b",
    re.IGNORECASE,
)
_PER_PERSON = re.compile(
    r"per[\s-]+(?:person|guest|adult|occupant|child)\b|\beach (?:guest|adult|person)\b",
    re.IGNORECASE,
)
_PER_PET_COUNT = re.compile(
    r"\b(?:additional|second|third|first|extra)\s+(?:pet|dog|cat|animal)s?\b"
    r"|\beach additional\b|\bper additional\b",
    re.IGNORECASE,
)


def dollar_amounts(text: str) -> list[Decimal]:
    """Every dollar amount stated in the text, in order ('$35', 'USD 35', '35 dollars')."""
    out: list[Decimal] = []
    for m in _AMOUNT.finditer(text):
        out.append(Decimal((m["a"] or m["b"]).replace(",", "")))
    return out


def _amount(value: object) -> Decimal:
    """A dict value's amount: a number, or text with one amount ('$35.00')."""
    if isinstance(value, bool):
        raise ValueError(f"not an amount: {value!r}")
    if isinstance(value, int | float | Decimal):
        return Decimal(str(value))
    if isinstance(value, str):
        found = dollar_amounts(value)
        if len(set(found)) == 1:
            return found[0]
        try:
            return Decimal(value.strip().replace(",", ""))
        except InvalidOperation:
            pass
    raise ValueError(f"not a dollar amount: {value!r}")


def _period(text: str) -> FeeKind | None:
    """The period a text states; mixed periods are an unsupported shape."""
    night, stay = bool(_NIGHT.search(text)), bool(_STAY.search(text))
    if night and stay:
        raise FeeShapeError("mixed_period")
    return FeeKind.PER_NIGHT if night else FeeKind.PER_STAY if stay else None


def parse_fee_text(text: str) -> tuple[FeeKind, Decimal]:
    """'$35 per night', 'USD 35 per stay', '35 dollars nightly', 'one-time $50' -> (kind, amount).
    Raises FeeShapeError for a shape the model does not hold, ValueError for anything else."""
    if _PERCENT.search(text):
        raise FeeShapeError("percent")
    if _PER_PERSON.search(text):
        raise FeeShapeError("per_person")
    if _PER_PET_COUNT.search(text):
        raise FeeShapeError("per_pet_count")
    if _CAPPED.search(text):
        raise FeeShapeError("capped")
    kind = _period(text)
    amounts = dollar_amounts(text)
    if not amounts:
        raise ValueError(f"no dollar amount in {text!r}")
    if len(set(amounts)) > 1 or _RANGE.search(text):
        raise FeeShapeError("range")
    if kind is None:
        raise FeeShapeError("no_period")
    return kind, amounts[0]


# --------------------------------------------------------------------------- #
# Value model
# --------------------------------------------------------------------------- #
def _components(raw: dict[str, Any]) -> dict[str, Any]:
    """`components: [{name, amount_usd, period}]` -> kind, total and name. One period only; a
    stated total must equal the sum."""
    items = raw["components"]
    if not isinstance(items, list) or not items:
        raise ValueError("components must be a non-empty list")
    items = cast(list[object], items)
    kinds: set[FeeKind] = set()
    total = Decimal(0)
    names: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("a component is an object")
        item = cast(dict[str, Any], item)
        period = _period(str(item.get("period", "")))
        if period is None:
            if str(item.get("period", "")).strip() in {"per_night", "per_stay"}:
                period = FeeKind(str(item["period"]).strip())
            else:
                raise FeeShapeError("no_period")
        kinds.add(period)
        total += _amount(item.get("amount_usd"))
        if item.get("name"):
            names.append(str(item["name"]).strip())
    if len(kinds) > 1:
        raise FeeShapeError("mixed_period")
    out = {k: v for k, v in raw.items() if k != "components"}
    stated = out.get("amount_usd")
    if stated is not None and abs(_amount(stated) - total) > Decimal("0.005"):
        raise ValueError(f"components sum to {total}, not {stated}")
    out["kind"], out["amount_usd"] = kinds.pop(), total
    out.setdefault("name", " + ".join(names) or None)
    return out


def _fee(v: object) -> object:
    """Text ('$35 per night', 'none', a JSON object) or a dict -> the model's fields."""
    if isinstance(v, str):
        text = v.strip()
        if text.startswith("{"):
            try:
                v = json.loads(text)
            except json.JSONDecodeError as e:
                raise ValueError(f"not a JSON fee object: {e.msg}") from None
        elif text.casefold() in {"none", "no fee", "no fees"}:
            return {"kind": FeeKind.NONE}
        else:
            kind, amount = parse_fee_text(text)
            return {"kind": kind, "amount_usd": amount}
    if isinstance(v, dict):
        raw = dict(cast(dict[str, Any], v))
        if "components" in raw:
            raw = _components(raw)
        if raw.get("amount_usd") is not None:
            raw["amount_usd"] = _amount(raw["amount_usd"])
        return raw
    return v


class Fee(BaseModel):
    """Value of `mandatory_fee` and `pet_fee`. Projects to `<attribute>_kind`,
    `<attribute>_amount_usd` and `<attribute>_name`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: FeeKind
    amount_usd: Decimal | None = None
    name: Annotated[str, Field(min_length=1, max_length=120)] | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Fee:
        if self.kind is FeeKind.NONE:
            if self.amount_usd is not None:
                raise ValueError("a fee of kind none has no amount")
            return self
        if self.amount_usd is None:
            raise ValueError(f"a {self.kind.value} fee needs an amount")
        amount = self.amount_usd.quantize(_CENT)
        if not MIN_FEE <= amount <= MAX_FEE:
            raise ValueError(f"fee amount {amount} is outside {MIN_FEE}..{MAX_FEE}")
        object.__setattr__(self, "amount_usd", amount)
        return self


FeeValue = Annotated[Fee, BeforeValidator(_fee)]


def fee_close(a: Fee, b: Fee) -> bool:
    """Same kind and, for a charged fee, totals within $1.00. `name` is never compared."""
    if a.kind is not b.kind:
        return False
    if a.kind is FeeKind.NONE:
        return True
    assert a.amount_usd is not None and b.amount_usd is not None
    return abs(a.amount_usd - b.amount_usd) <= Decimal("1.00")


# --------------------------------------------------------------------------- #
# Quote checks (the key tokens)
# --------------------------------------------------------------------------- #
_PET_WORD = re.compile(r"\b(?:pets?|dogs?|cats?|animals?)\b", re.IGNORECASE)
_FEE_WORD = re.compile(r"\b(?:fees?|charges?|surcharges?)\b", re.IGNORECASE)
_Q = r"(?:mandatory|resort|destination|amenity|amenities|facility|facilities|hidden|additional|extra|daily|required|service)"
_QS = rf"(?:{_Q}(?:\s*,\s*|\s+(?:or|and)\s+|\s+))+"
_MANDATORY_NONE = [
    re.compile(rf"\bno {_QS}(?:fees?|charges?|surcharges?)\b"),
    re.compile(
        rf"\b(?:do|does|will) not (?:ever )?charge (?:a |an |any )?(?:{_QS})?(?:{_Q}) (?:fees?|charges?)\b"
    ),
    re.compile(rf"\bnever charges? (?:a |an |any )?{_QS}(?:fees?|charges?)\b"),
    re.compile(rf"\bfree of (?:any )?{_QS}(?:fees?|charges?)\b"),
    re.compile(rf"\bwithout (?:a |an |any )?{_QS}(?:fees?|charges?)\b"),
]
_PET_NONE = [
    re.compile(r"\bno (?:additional |extra )?pet (?:fees?|charges?)\b"),
    re.compile(
        r"\b(?:pets|dogs|cats|animals)\s+(?:(?:stay|stays|are|is|welcome|allowed|accepted)\s+){0,3}"
        r"(?:for\s+)?free\b"
    ),
    re.compile(
        r"\bno (?:additional |extra )?(?:fees?|charges?) (?:for|to bring|if you bring)"
        r" (?:your |a |any )?(?:pets?|dogs?|cats?|animals?)\b"
    ),
    re.compile(
        r"\b(?:do|does|will) not charge (?:a |an |any )?(?:(?:pet|additional|extra) )*(?:fees?|charges?)"
        r"(?: for (?:pets?|dogs?|cats?|animals?))?\b"
    ),
    re.compile(r"\bno charge for (?:your |a |any )?(?:pets?|dogs?|cats?|animals?)\b"),
]
_PET_BAN = re.compile(r"\bno pets\b|\bnot allowed\b|\bprohibited\b|\bnot permitted\b")
_SENTENCE = re.compile(r"[.!?;\n]+")


def _plain(text: str) -> str:
    t = text.casefold().replace("\u2019", "'")
    for short, long in (("doesn't", "does not"), ("don't", "do not"), ("won't", "will not")):
        t = t.replace(short, long)
    return t


def none_phrase(attribute: str, quote: str) -> str | None:
    """The phrase in `quote` that says no such fee exists, or None. A fee word and a negation
    must sit in one sentence; a quote that states any dollar amount is not a statement of no
    fee. This is the key token of a `none` fee."""
    if dollar_amounts(quote):
        return None
    patterns = _MANDATORY_NONE if attribute == "mandatory_fee" else _PET_NONE
    for sentence in _SENTENCE.split(_plain(quote)):
        if attribute == "pet_fee" and (not _PET_WORD.search(sentence) or _PET_BAN.search(sentence)):
            continue
        for p in patterns:
            m = p.search(sentence)
            if m:
                return m.group(0)
    return None


_NOT_MANDATORY = re.compile(
    r"\b(?:optional|optionally|voluntary|upon request|on request|parking|self[\s-]?park\w*|valet|"
    r"garage|breakfast|brunch|dining|restaurant|food|wi-?fi|internet|spa|laundry|late check[\s-]?out|"
    r"early check[\s-]?in|cancell?ation|deposit|incidentals?|taxes?|tax|gratuity|tips?|"
    r"rollaway|roll-away|crib|extra (?:guest|person|adult)|minibar|room service|shuttle|bike|"
    r"rental|upgrade)\b",
    re.IGNORECASE,
)
# Qualifier clauses that describe the fee itself, not a separate charge ("plus tax",
# "includes Wi-Fi"); removed from a line before the _NOT_MANDATORY check only.
_QUALIFIER = re.compile(
    r"(?:\bplus|\+)\s*(?:all\s+)?(?:applicable\s+)?(?:local\s+)?tax(?:es)?\b"
    r"|\(\s*(?:includes?|including|inclusive of)\b[^)]*\)"
    r"|\b(?:includes?|including|inclusive of)\b[^.;]*",
    re.IGNORECASE,
)


def fee_quote_ok(attribute: str, fee: Fee, quote: str) -> bool:
    """The quote supports this fee value. `none`: an explicit no-fee phrase. Otherwise each
    line of the quote is one component (all lines on one page): the distinct dollar amounts
    of every line sum to the total (so an unrelated number in a line fails), the period words
    are those of the kind and no other, each line names a fee, carries exactly one amount and no
    optional or unrelated-charge word (parking, breakfast, optional, ...), a fee word is present, a pet word is present for a
    pet fee and absent for a mandatory fee."""
    if fee.kind is FeeKind.NONE:
        return none_phrase(attribute, quote) is not None
    assert fee.amount_usd is not None
    lines = [ln for ln in quote.split(SEGMENT_SEP) if ln.strip()]
    if not lines or not _FEE_WORD.search(quote):
        return False
    pets = bool(_PET_WORD.search(quote))
    if pets != (attribute == "pet_fee"):
        return False
    total = Decimal(0)
    for ln in lines:
        amounts = set(dollar_amounts(ln))
        if len(amounts) != 1:
            return False  # one amount per component line: none proves nothing, two are ambiguous
        if not _FEE_WORD.search(ln) or _NOT_MANDATORY.search(_QUALIFIER.sub(" ", ln)):
            return False  # the line must name a fee and not be an optional or unrelated charge
        total += next(iter(amounts))
    if total != fee.amount_usd:
        return False
    night, stay = bool(_NIGHT.search(quote)), bool(_STAY.search(quote))
    if fee.kind is FeeKind.PER_NIGHT:
        return night and not stay
    return stay and not night


def fee_text(fee: Fee) -> str:
    """The fee as text a fee value parses back from ('$35.00 per night', 'none')."""
    if fee.kind is FeeKind.NONE:
        return "none"
    return f"${fee.amount_usd} {'per night' if fee.kind is FeeKind.PER_NIGHT else 'per stay'}"
