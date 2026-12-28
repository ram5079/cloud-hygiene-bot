"""Clock abstraction for deterministic grace-period and staleness evaluation."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Protocol


class Clock(Protocol):
    """Protocol returning the current timezone-aware UTC datetime."""

    def now(self) -> datetime:
        """Return current UTC datetime."""


class SystemClock:
    """Production clock using the system UTC time."""

    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class FakeClock:
    """Deterministic controllable clock for local demos and unit tests."""

    def __init__(self, initial_time: datetime) -> None:
        if initial_time.tzinfo is None:
            initial_time = initial_time.replace(tzinfo=timezone.utc)
        self._current = initial_time.astimezone(timezone.utc)

    def now(self) -> datetime:
        return self._current

    def advance(
        self,
        *,
        days: float = 0,
        hours: float = 0,
        minutes: float = 0,
        seconds: float = 0,
    ) -> datetime:
        """Advance the fake clock forward by the given duration."""
        self._current = self._current + timedelta(
            days=days, hours=hours, minutes=minutes, seconds=seconds
        )
        return self._current

    def set(self, new_time: datetime) -> datetime:
        """Jump the fake clock to an explicit UTC datetime."""
        if new_time.tzinfo is None:
            new_time = new_time.replace(tzinfo=timezone.utc)
        self._current = new_time.astimezone(timezone.utc)
        return self._current


def to_iso_utc(dt: datetime) -> str:
    """Format a datetime as ISO-8601 UTC string ending with Z."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_iso_utc(value: str) -> datetime:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC datetime."""
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)
