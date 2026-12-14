"""Token and server web search usage and its USD cost, from the `[pricing]` table in config/settings.toml.

Prices are per million tokens; the table's comment records the date they were checked.
An unpriced model raises: a cost is never silently 0.
"""

from __future__ import annotations

from collections.abc import Mapping

from pydantic import BaseModel, ConfigDict, Field

from nychotels.settings import TokenPrices


class UnknownModelPriceError(KeyError):
    """The model has no row in `[pricing]`."""


class Usage(BaseModel):
    """Token counts for one or more API calls. `input_tokens` excludes cached tokens."""

    model_config = ConfigDict(frozen=True)

    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cache_read_tokens: int = Field(default=0, ge=0)
    cache_write_tokens: int = Field(default=0, ge=0)
    web_search_requests: int = Field(default=0, ge=0)  # server tool, billed per request

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cache_read_tokens=self.cache_read_tokens + other.cache_read_tokens,
            cache_write_tokens=self.cache_write_tokens + other.cache_write_tokens,
            web_search_requests=self.web_search_requests + other.web_search_requests,
        )


def cost_usd(model: str, usage: Usage, pricing: Mapping[str, TokenPrices]) -> float:
    try:
        p = pricing[model]
    except KeyError:
        raise UnknownModelPriceError(f"no [pricing] entry for model {model!r}") from None
    total = (
        usage.input_tokens * p.input
        + usage.output_tokens * p.output
        + usage.cache_read_tokens * p.cache_read
        + usage.cache_write_tokens * p.cache_write
    )
    return total / 1_000_000 + usage.web_search_requests * p.web_search_per_1k / 1000
