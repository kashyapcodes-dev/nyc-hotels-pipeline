"""Retries for API calls: exponential backoff with full jitter, retryable failures only.

Retryable: connection errors, timeouts (SDK or our per-attempt timeout), 408, 409, 429, 5xx.
Never retried: other 4xx (validation, auth, not found) and anything that is not an API error.
Each retry adds a `retry` event to the current span. Policy comes from `[harness.retry]`.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable

import anthropic
from opentelemetry import trace

from nychotels.settings import RetrySettings

__all__ = ["is_retryable", "with_retries"]

_RETRYABLE_STATUS = {408, 409, 429}


def is_retryable(e: BaseException) -> bool:
    # Most specific first: timeouts are a kind of connection error; status errors by code.
    if isinstance(e, anthropic.APITimeoutError | TimeoutError):
        return True
    if isinstance(e, anthropic.APIConnectionError):
        return True
    if isinstance(e, anthropic.RateLimitError | anthropic.InternalServerError):
        return True
    if isinstance(e, anthropic.APIStatusError):
        return e.status_code in _RETRYABLE_STATUS or e.status_code >= 500
    return False


def _retry_after_s(e: BaseException) -> float | None:
    if isinstance(e, anthropic.APIStatusError):
        raw = e.response.headers.get("retry-after")
        try:
            return float(raw) if raw is not None else None
        except ValueError:
            return None
    return None


def backoff_s(attempt: int, policy: RetrySettings, rand: Callable[[], float]) -> float:
    """Full jitter: uniform in [0, min(max_delay, base * 2**attempt)]. `attempt` starts at 0."""
    return rand() * min(policy.max_delay_s, policy.base_delay_s * 2**attempt)


async def with_retries[T](
    fn: Callable[[], Awaitable[T]],
    policy: RetrySettings,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    rand: Callable[[], float] = random.random,
) -> T:
    """Await `fn()` up to `policy.attempts` times, each bounded by `attempt_timeout_s`."""
    for attempt in range(policy.attempts):
        try:
            async with asyncio.timeout(policy.attempt_timeout_s):
                return await fn()
        except Exception as e:
            if not is_retryable(e) or attempt == policy.attempts - 1:
                raise
            delay = backoff_s(attempt, policy, rand)
            hint = _retry_after_s(e)
            if hint is not None:
                delay = min(max(delay, hint), policy.max_delay_s)
            trace.get_current_span().add_event(
                "retry",
                {
                    "nychotels.retry.attempt": attempt + 1,
                    "nychotels.retry.error": type(e).__name__,
                    "nychotels.retry.delay_s": delay,
                },
            )
            await sleep(delay)
    raise AssertionError("unreachable: attempts >= 1")
