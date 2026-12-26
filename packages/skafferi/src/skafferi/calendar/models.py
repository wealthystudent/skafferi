# SPDX-License-Identifier: Apache-2.0

"""Shared calendar adapter types and protocol (Spec 01 §6.2)."""

from dataclasses import dataclass
from datetime import datetime
from typing import Final, Protocol, runtime_checkable

from skafferi.presence.calendar import CalendarEvent, TimeWindow
from skafferi.transport.policy import BudgetQuota

CALENDAR_DEFAULT_QUOTA: Final = BudgetQuota(per_minute=10, per_hour=60, per_day=300)


@dataclass(frozen=True, slots=True)
class CalendarFetch:
    """Result of one CalendarSource.fetch(window) call."""

    events: tuple[CalendarEvent, ...]
    complete: bool
    fetched_at: datetime


class CalendarUnavailable(Exception):
    """Raised by CalendarSource adapters when a calendar cannot be fetched or parsed."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


@runtime_checkable
class CalendarSource(Protocol):
    """Protocol implemented by ICS, CalDAV, HA, and Null calendar adapters."""

    @property
    def source_key(self) -> str: ...
    async def fetch(self, window: TimeWindow, /) -> CalendarFetch: ...
    async def aclose(self) -> None: ...
