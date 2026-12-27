# SPDX-License-Identifier: Apache-2.0

"""Presence engine: home-days clock, stated > calendar precedence, and event tagging."""

from typing import Final

from skafferi.presence.calendar import (
    MAX_CALENDAR_SUMMARY_LEN,
    MAX_CALENDAR_UID_LEN,
    MAX_CALENDAR_WINDOW_DAYS,
    CalendarEvent,
    ClassifiedBy,
    EventClassification,
    TimeWindow,
)
from skafferi.presence.clock import (
    DEFAULT_ADULT_PORTION,
    DEFAULT_CHILD_PORTION,
    MAX_HOME_FACTOR,
    MIN_HOME_FACTOR,
    SPECIAL_EVENT_WINDOW_DAYS,
    PresenceCalendar,
    baseline_portions,
    is_cycle_skipped,
    is_effective_at,
    is_special_event_order,
    project_calendar_event_days,
    resolve_slot,
    should_preserve_affects_dinner,
)
from skafferi.presence.models import (
    CalendarEventInput,
    MemberPresence,
    MemberRole,
    Occasion,
    PresenceSlotRecord,
    ResolvedSlot,
    SlotSource,
)

REASON_CODES: Final[frozenset[str]] = frozenset(
    {
        "presence.away_clock_paused",
        "presence.covered_no_dinner",
        "presence.guest_headcount_scaled",
        "presence.partly_home",
        "presence.cycle_skipped",
        "presence.special_event_excluded",
    }
)

__all__ = [
    "DEFAULT_ADULT_PORTION",
    "DEFAULT_CHILD_PORTION",
    "MAX_CALENDAR_SUMMARY_LEN",
    "MAX_CALENDAR_UID_LEN",
    "MAX_CALENDAR_WINDOW_DAYS",
    "MAX_HOME_FACTOR",
    "MIN_HOME_FACTOR",
    "REASON_CODES",
    "SPECIAL_EVENT_WINDOW_DAYS",
    "CalendarEvent",
    "CalendarEventInput",
    "ClassifiedBy",
    "EventClassification",
    "MemberPresence",
    "MemberRole",
    "Occasion",
    "PresenceCalendar",
    "PresenceSlotRecord",
    "ResolvedSlot",
    "SlotSource",
    "TimeWindow",
    "baseline_portions",
    "is_cycle_skipped",
    "is_effective_at",
    "is_special_event_order",
    "project_calendar_event_days",
    "resolve_slot",
    "should_preserve_affects_dinner",
]
