"""Bounded retry helper with exponential backoff and jitter for transient AWS errors."""

from __future__ import annotations

import random
import time
from typing import Callable, TypeVar

from botocore.exceptions import (
    ClientError,
    ConnectTimeoutError,
    ConnectionClosedError,
    EndpointConnectionError,
    ReadTimeoutError,
)

T = TypeVar("T")

TRANSIENT_ERROR_CODES = frozenset(
    {
        "Throttling",
        "ThrottlingException",
        "RequestLimitExceeded",
        "RequestThrottled",
        "SlowDown",
        "TooManyRequestsException",
        "ServiceUnavailable",
        "ServiceUnavailableException",
        "InternalError",
        "InternalFailure",
        "InternalServiceError",
        "ProvisionedThroughputExceededException",
        "PriorRequestNotComplete",
        "RequestTimeout",
        "RequestExpired",
    }
)


def is_transient_error(exc: BaseException) -> bool:
    """Return True if an exception represents a retryable transient AWS error."""
    if isinstance(
        exc,
        (
            EndpointConnectionError,
            ConnectTimeoutError,
            ReadTimeoutError,
            ConnectionClosedError,
        ),
    ):
        return True

    if isinstance(exc, ClientError):
        error = exc.response.get("Error", {})
        code = error.get("Code", "")
        http_status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
        if code in TRANSIENT_ERROR_CODES:
            return True
        if isinstance(http_status, int) and (http_status == 429 or http_status >= 500):
            return True
    return False


def call_with_retry(
    func: Callable[[], T],
    *,
    max_attempts: int = 3,
    base_delay_seconds: float = 0.5,
    max_delay_seconds: float = 4.0,
    jitter_ratio: float = 0.2,
    sleep_fn: Callable[[float], None] = time.sleep,
    rng_fn: Callable[[float, float], float] = random.uniform,
    on_retry: Callable[[int, BaseException, float], None] | None = None,
) -> T:
    """Execute ``func`` with bounded retries on transient errors only.

    Permanent errors (e.g., ``AccessDenied``, ``InvalidVolume.NotFound``) are
    raised immediately without sleeping or retrying.
    """
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")

    for attempt in range(1, max_attempts + 1):
        try:
            return func()
        except Exception as exc:
            if attempt >= max_attempts or not is_transient_error(exc):
                raise
            raw_delay = min(max_delay_seconds, base_delay_seconds * (2 ** (attempt - 1)))
            jitter = rng_fn(-jitter_ratio, jitter_ratio) * raw_delay if jitter_ratio > 0 else 0.0
            delay = max(0.0, raw_delay + jitter)
            if on_retry is not None:
                on_retry(attempt, exc, delay)
            if delay > 0:
                sleep_fn(delay)

    raise RuntimeError("Unreachable retry loop exit")
