# SPDX-License-Identifier: Apache-2.0

"""Clock abstraction: the only module permitted to read wall or monotonic time."""

import math
import time
from datetime import UTC, datetime, timedelta
from typing import Protocol, runtime_checkable


@runtime_checkable
class Clock(Protocol):
    def now(self) -> datetime: ...
    def monotonic(self) -> float: ...


def order_time(raw: str) -> datetime:
    """When an order was placed, as late as the stored time allows.

    Stores round down to the minute, which would put an order before the cart it paid for.
    """
    at = parse_utc(raw)
    return at if at.second or at.microsecond else at + timedelta(seconds=59)


def format_utc(dt: datetime) -> str:
    """Format an aware datetime as canonical UTC ISO-8601 ending in 'Z'."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    utc = dt.astimezone(UTC).replace(microsecond=0)
    return utc.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(raw: str) -> datetime:
    """Parse a UTC ISO-8601 timestamp string into an aware UTC datetime."""
    text = raw.strip()
    parsed = datetime.fromisoformat(text)
    tz = parsed.tzinfo
    if tz is UTC:
        return parsed
    if tz is None or parsed.utcoffset() is None:
        raise ValueError(f"UTC timestamp must include timezone offset: {raw!r}")
    return parsed.astimezone(UTC)


class SystemClock:
    def __init__(self) -> None:
        pass

    def now(self) -> datetime:
        return datetime.now(UTC)

    def monotonic(self) -> float:
        return time.monotonic()


class FixedClock:
    def __init__(self, at: datetime, *, monotonic_start: float = 0.0) -> None:
        if at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("FixedClock requires a timezone-aware datetime")
        if not math.isfinite(monotonic_start):
            raise ValueError("monotonic_start must be finite")
        self._now = at.astimezone(UTC)
        self._monotonic = float(monotonic_start)

    def now(self) -> datetime:
        return self._now

    def monotonic(self) -> float:
        return self._monotonic

    def advance(self, seconds: float) -> None:
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError(f"seconds must be finite and >= 0, got {seconds!r}")
        self._now = self._now + timedelta(seconds=seconds)
        self._monotonic += seconds
