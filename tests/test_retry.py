"""Unit tests for bounded exponential backoff retry and tag/owner helpers."""

from __future__ import annotations

import pytest
from botocore.exceptions import ClientError

from utils.retry import call_with_retry, is_transient_error
from utils.tags import find_exclusion_reason, normalize_tags, resolve_owner


def _client_error(code: str, http_status: int = 400) -> ClientError:
    return ClientError(
        {
            "Error": {"Code": code, "Message": f"simulated {code}"},
            "ResponseMetadata": {"HTTPStatusCode": http_status},
        },
        "TestOperation",
    )


def test_transient_error_retries_and_succeeds() -> None:
    attempts = {"count": 0}
    sleeps: list[float] = []

    def flaky() -> str:
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise _client_error("Throttling", 400)
        return "ok"

    result = call_with_retry(
        flaky,
        max_attempts=3,
        base_delay_seconds=0.5,
        max_delay_seconds=4.0,
        jitter_ratio=0.0,
        sleep_fn=sleeps.append,
    )
    assert result == "ok"
    assert attempts["count"] == 3
    assert sleeps == [0.5, 1.0]


def test_transient_error_exhausts_bounded_attempts() -> None:
    attempts = {"count": 0}
    sleeps: list[float] = []

    def always_fails() -> None:
        attempts["count"] += 1
        raise _client_error("ServiceUnavailable", 503)

    with pytest.raises(ClientError):
        call_with_retry(
            always_fails,
            max_attempts=3,
            base_delay_seconds=0.25,
            jitter_ratio=0.0,
            sleep_fn=sleeps.append,
        )
    assert attempts["count"] == 3
    assert sleeps == [0.25, 0.5]


def test_permanent_error_is_not_retried() -> None:
    attempts = {"count": 0}
    sleeps: list[float] = []

    def denied() -> None:
        attempts["count"] += 1
        raise _client_error("AccessDenied", 403)

    with pytest.raises(ClientError):
        call_with_retry(denied, max_attempts=3, sleep_fn=sleeps.append)
    assert attempts["count"] == 1
    assert sleeps == []
    assert is_transient_error(_client_error("AccessDenied", 403)) is False


def test_tag_exclusion_and_owner_resolution() -> None:
    tags = normalize_tags(
        [
            {"Key": "DoNotDelete", "Value": "TRUE"},
            {"Key": "Team", "Value": "platform"},
        ]
    )
    reason = find_exclusion_reason(
        tags, {"DoNotDelete": ["true", "*"], "Environment": ["production"]}
    )
    assert reason == "excluded_by_tag:DoNotDelete=TRUE"

    owner = resolve_owner(
        {"Team": "platform"},
        ["Owner", "Team"],
        {"platform": "platform-team@example.com"},
    )
    assert owner == "platform-team@example.com"

    assert resolve_owner({}, ["Owner"], {}) is None
