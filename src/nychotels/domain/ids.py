"""Deterministic identifiers: URL slugs, hotel dedupe keys, canonical JSON and content hashes.

Same input -> same output on every machine, so re-runs and cassettes are stable.
"""

from __future__ import annotations

import hashlib
import json

from pydantic import BaseModel

from nychotels.domain.text import normalize_address, normalize_text


def slug(name: str) -> str:
    """'The Plaza Hotel & Spa' -> 'the-plaza-hotel-and-spa'."""
    s = normalize_text(name).replace(" ", "-")
    if not s:
        raise ValueError(f"cannot slug {name!r}")
    return s


def street_line(address: str) -> str:
    """First comma-separated part of a full address: '228 W 47th St, New York, NY' -> '228 W 47th St'."""
    return address.split(",", 1)[0].strip()


def dedupe_key(name: str, address: str) -> str:
    """Normalized 'name|street' used to detect the same hotel twice."""
    return f"{normalize_text(name)}|{normalize_address(street_line(address))}"


def canonical_json(value: object) -> str:
    """Sorted keys, no whitespace, UTF-8. Accepts JSON-native values and pydantic models."""
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def content_hash(data: bytes | str) -> str:
    """sha256 hex digest; str is encoded as UTF-8."""
    raw = data.encode() if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()
