# SPDX-License-Identifier: Apache-2.0

"""Pluggable CalendarSource protocol and concrete adapters (Spec 01 §6)."""

from skafferi.calendar.caldav import (
    CalDavCalendarSource,
    build_caldav_transport_policy,
    parse_caldav_multistatus,
)
from skafferi.calendar.ha import HaCalendarSource, build_ha_calendar_transport_policy
from skafferi.calendar.ics import (
    IcsCalendarSource,
    build_ics_transport_policy,
    parse_icalendar_events,
)
from skafferi.calendar.models import (
    CALENDAR_DEFAULT_QUOTA,
    CalendarFetch,
    CalendarSource,
    CalendarUnavailable,
)
from skafferi.clock import Clock
from skafferi.presence.calendar import TimeWindow


class NullCalendarSource:
    """No-op calendar source returning an empty complete fetch without network I/O."""

    def __init__(self, clock: Clock) -> None:
        self._clock = clock

    @property
    def source_key(self) -> str:
        return "none"

    async def fetch(self, window: TimeWindow, /) -> CalendarFetch:
        del window
        return CalendarFetch(events=(), complete=True, fetched_at=self._clock.now())

    async def aclose(self) -> None:
        return None


__all__ = [
    "CALENDAR_DEFAULT_QUOTA",
    "CalDavCalendarSource",
    "CalendarFetch",
    "CalendarSource",
    "CalendarUnavailable",
    "HaCalendarSource",
    "IcsCalendarSource",
    "NullCalendarSource",
    "build_caldav_transport_policy",
    "build_ha_calendar_transport_policy",
    "build_ics_transport_policy",
    "parse_caldav_multistatus",
    "parse_icalendar_events",
]
