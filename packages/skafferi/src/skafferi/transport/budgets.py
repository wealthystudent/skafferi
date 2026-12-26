# SPDX-License-Identifier: Apache-2.0

"""Transport budget ledger port, UTC window computation, and in-memory implementation."""

import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_FLOOR, Decimal
from typing import Literal, Protocol, runtime_checkable

from skafferi.transport.policy import BudgetLane, BudgetQuota

BudgetWindow = Literal["minute", "hour", "day"]


@dataclass(frozen=True, slots=True)
class BudgetDecision:
    allowed: bool
    window: str
    count: int
    limit: int
    retry_after_seconds: int


@runtime_checkable
class BudgetLedger(Protocol):
    """Consumer-owned port implemented by skafferi.store over SQLite transport_budgets."""

    def consume(
        self,
        *,
        budget_key: str,
        now: datetime,
        quota: BudgetQuota,
        lane: BudgetLane,
    ) -> BudgetDecision: ...


def compute_utc_windows(now: datetime) -> tuple[str, str, str]:
    """Return canonical UTC window keys: (minute, hour, day)."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    utc = now.astimezone(UTC)
    return (
        utc.strftime("%Y-%m-%dT%H:%MZ"),
        utc.strftime("%Y-%m-%dT%HZ"),
        utc.strftime("%Y-%m-%d"),
    )


def effective_limit(base_limit: int, lane: BudgetLane, reserve_share: float) -> int:
    """Compute effective limit for a lane; background stops at floor(limit * (1 - reserve))."""
    if lane == "interactive":
        return base_limit
    scaled = Decimal(base_limit) * (Decimal("1") - Decimal(str(reserve_share)))
    return int(scaled.to_integral_value(rounding=ROUND_FLOOR))


def _seconds_until_window_end(now: datetime, window: BudgetWindow) -> int:
    utc = now.astimezone(UTC)
    if window == "minute":
        return max(1, 60 - utc.second)
    if window == "hour":
        return max(1, 3600 - (utc.minute * 60 + utc.second))
    return max(1, 86400 - (utc.hour * 3600 + utc.minute * 60 + utc.second))


class InMemoryBudgetLedger:
    """In-process atomic check-and-increment BudgetLedger for tests and standalone clients."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: dict[tuple[str, BudgetWindow, str], int] = {}

    def consume(
        self,
        *,
        budget_key: str,
        now: datetime,
        quota: BudgetQuota,
        lane: BudgetLane,
    ) -> BudgetDecision:
        min_key, hour_key, day_key = compute_utc_windows(now)
        checks: tuple[tuple[BudgetWindow, str, int], ...] = (
            ("minute", min_key, quota.per_minute),
            (
                "hour",
                hour_key,
                effective_limit(quota.per_hour, lane, quota.background_reserve_share),
            ),
            (
                "day",
                day_key,
                effective_limit(quota.per_day, lane, quota.background_reserve_share),
            ),
        )

        with self._lock:
            exhausted: list[BudgetDecision] = []
            for window, window_key, limit in checks:
                current = self._counts.get((budget_key, window, window_key), 0)
                if current >= limit:
                    exhausted.append(
                        BudgetDecision(
                            allowed=False,
                            window=window,
                            count=current,
                            limit=limit,
                            retry_after_seconds=_seconds_until_window_end(now, window),
                        )
                    )
            if exhausted:
                return max(exhausted, key=lambda d: d.retry_after_seconds)

            new_minute_count = 0
            for window, window_key, _limit in checks:
                key = (budget_key, window, window_key)
                updated = self._counts.get(key, 0) + 1
                self._counts[key] = updated
                if window == "minute":
                    new_minute_count = updated

        return BudgetDecision(
            allowed=True,
            window="minute",
            count=new_minute_count,
            limit=quota.per_minute,
            retry_after_seconds=0,
        )
