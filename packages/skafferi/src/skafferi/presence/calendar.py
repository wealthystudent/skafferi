# SPDX-License-Identifier: Apache-2.0

"""Pure domain calendar event types shared by presence, calendar, and store (Spec 01 §6.1)."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Final

MAX_CALENDAR_WINDOW_DAYS: Final[int] = 62
MAX_CALENDAR_UID_LEN: Final[int] = 512
MAX_CALENDAR_SUMMARY_LEN: Final[int] = 200


class EventClassification(StrEnum):
    """Canonical calendar event classification values matching calendar_events.classification."""

    NORMAL = "normal"
    EATING_OUT = "eating_out"
    GUESTS = "guests"
    TIME_SQUEEZED = "time_squeezed"
    AWAY = "away"
    COVERED = "covered"
    EVENT = "event"


class ClassifiedBy(StrEnum):
    """Who assigned a calendar_events.classification value."""

    MODEL = "model"
    HUMAN = "human"
    RULE = "rule"


@dataclass(frozen=True, slots=True)
class TimeWindow:
    """Half-open aware UTC window [start, end) bounded to at most 62 days."""

    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        if self.start.tzinfo is None or self.start.utcoffset() is None:
            raise ValueError("TimeWindow.start must be timezone-aware")
        if self.end.tzinfo is None or self.end.utcoffset() is None:
            raise ValueError("TimeWindow.end must be timezone-aware")
        delta = self.end - self.start
        if delta <= timedelta(0):
            raise ValueError("TimeWindow.end must be strictly after start")
        if delta > timedelta(days=MAX_CALENDAR_WINDOW_DAYS):
            raise ValueError(f"TimeWindow cannot exceed {MAX_CALENDAR_WINDOW_DAYS} days")


@dataclass(frozen=True, slots=True)
class CalendarEvent:
    """Normalized untrusted calendar occurrence emitted by CalendarSource adapters."""

    uid: str
    summary: str
    starts_at: datetime
    ends_at: datetime
    all_day: bool

    def __post_init__(self) -> None:
        if not self.uid or len(self.uid) > MAX_CALENDAR_UID_LEN:
            raise ValueError(f"CalendarEvent.uid must be 1..{MAX_CALENDAR_UID_LEN} chars")
        if len(self.summary) > MAX_CALENDAR_SUMMARY_LEN:
            object.__setattr__(self, "summary", self.summary[:MAX_CALENDAR_SUMMARY_LEN])
        if self.starts_at.tzinfo is None or self.starts_at.utcoffset() is None:
            raise ValueError("CalendarEvent.starts_at must be timezone-aware")
        if self.ends_at.tzinfo is None or self.ends_at.utcoffset() is None:
            raise ValueError("CalendarEvent.ends_at must be timezone-aware")
        if self.ends_at < self.starts_at:
            raise ValueError("CalendarEvent.ends_at must be >= starts_at")
