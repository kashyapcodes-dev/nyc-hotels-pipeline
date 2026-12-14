"""Extractor output schemas generated from `FieldSpec`s.

`extraction_model(fields)` returns a pydantic model used as the extractor's structured
output: `{claims: [{attribute, value, evidence_quote}], not_found: [attribute]}` where
`attribute` is an enum of exactly those fields. Values are the text as the page states it;
`evidence/record.py` parses them with the field's value model and checks the quote. No
validation of meaning here: a schema only constrains shape.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, create_model

from nychotels.domain.fields import FieldSpec


class ExtractedClaim(BaseModel):
    model_config = ConfigDict(frozen=True)

    attribute: str
    value: str
    evidence_quote: str


class Extraction(BaseModel):
    """Common shape of every generated model (what the pipeline reads)."""

    model_config = ConfigDict(frozen=True)

    claims: Sequence[ExtractedClaim]
    not_found: Sequence[str]


def extraction_model(fields: Sequence[FieldSpec], name: str = "Extraction") -> type[Extraction]:
    attrs = tuple(f.attribute for f in fields)
    if not attrs or len(set(attrs)) != len(attrs):
        raise ValueError(f"need distinct fields, got {attrs}")
    attr_type = cast(Any, Literal).__getitem__(attrs)
    claim = create_model(
        f"{name}Claim",
        __base__=ExtractedClaim,
        attribute=(attr_type, Field(description="Which field this value is for.")),
        value=(str, Field(description="The value exactly as the page states it.")),
        evidence_quote=(
            str,
            Field(description="A short verbatim passage from the page that states the value."),
        ),
    )
    claims: Any = list.__class_getitem__(claim)
    missing: Any = list.__class_getitem__(attr_type)
    return create_model(
        name,
        __base__=Extraction,
        claims=(claims, Field(description="One entry per field the page states.")),
        not_found=(missing, Field(description="Fields the page does not state.")),
    )
