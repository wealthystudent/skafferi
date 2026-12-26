# SPDX-License-Identifier: Apache-2.0

"""Persistent SQLite implementation of skafferi.transport.budgets.BudgetLedger."""

from datetime import UTC, datetime

from skafferi.clock import format_utc
from skafferi.store.db import Database, DatabaseError
from skafferi.store.sql import SQL_TRANSPORT_BUDGETS_SELECT, SQL_TRANSPORT_BUDGETS_UPSERT
from skafferi.transport.budgets import (
    BudgetDecision,
    BudgetWindow,
    compute_utc_windows,
    effective_limit,
)
from skafferi.transport.policy import BudgetLane, BudgetQuota


def _seconds_until_window_end(now: datetime, window: BudgetWindow) -> int:
    utc = now.astimezone(UTC)
    if window == "minute":
        return max(1, 60 - utc.second)
    if window == "hour":
        return max(1, 3600 - (utc.minute * 60 + utc.second))
    return max(1, 86400 - (utc.hour * 3600 + utc.minute * 60 + utc.second))


class SqliteBudgetLedger:
    """Atomic BEGIN IMMEDIATE persistent BudgetLedger backed by transport_budgets."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def consume(
        self,
        *,
        budget_key: str,
        now: datetime,
        quota: BudgetQuota,
        lane: BudgetLane,
    ) -> BudgetDecision:
        min_key, hour_key, day_key = compute_utc_windows(now)
        minute_limit = quota.per_minute
        hour_limit = effective_limit(quota.per_hour, lane, quota.background_reserve_share)
        day_limit = effective_limit(quota.per_day, lane, quota.background_reserve_share)
        updated_at = format_utc(now)

        if self._db.connection.in_transaction:
            raise DatabaseError(
                "SqliteBudgetLedger.consume() must run outside any active SQLite transaction"
            )

        with self._db.transaction() as conn:
            row = conn.execute(SQL_TRANSPORT_BUDGETS_SELECT, (budget_key,)).fetchone()
            if row is None:
                min_count = 0
                hour_count = 0
                day_count = 0
            else:
                min_count = int(row[2]) if str(row[1]) == min_key else 0
                hour_count = int(row[4]) if str(row[3]) == hour_key else 0
                day_count = int(row[6]) if str(row[5]) == day_key else 0

            checks: tuple[tuple[BudgetWindow, int, int], ...] = (
                ("minute", min_count, minute_limit),
                ("hour", hour_count, hour_limit),
                ("day", day_count, day_limit),
            )
            exhausted = [
                BudgetDecision(
                    allowed=False,
                    window=window,
                    count=count,
                    limit=limit,
                    retry_after_seconds=_seconds_until_window_end(now, window),
                )
                for window, count, limit in checks
                if count >= limit
            ]
            if exhausted:
                return max(exhausted, key=lambda d: d.retry_after_seconds)

            new_min = min_count + 1
            new_hour = hour_count + 1
            new_day = day_count + 1
            conn.execute(
                SQL_TRANSPORT_BUDGETS_UPSERT,
                (
                    budget_key,
                    min_key,
                    new_min,
                    hour_key,
                    new_hour,
                    day_key,
                    new_day,
                    updated_at,
                ),
            )

        return BudgetDecision(
            allowed=True,
            window="minute",
            count=new_min,
            limit=minute_limit,
            retry_after_seconds=0,
        )
