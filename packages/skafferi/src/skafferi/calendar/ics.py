# SPDX-License-Identifier: Apache-2.0

"""ICS calendar normalization and IcsCalendarSource over skafferi.transport (Spec 01 §6.2-§6.3)."""

import hashlib
import posixpath
import urllib.parse
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import icalendar
import recurring_ical_events

from skafferi.calendar.models import CALENDAR_DEFAULT_QUOTA, CalendarFetch, CalendarUnavailable
from skafferi.clock import Clock, format_utc
from skafferi.presence.calendar import (
    MAX_CALENDAR_SUMMARY_LEN,
    MAX_CALENDAR_UID_LEN,
    CalendarEvent,
    TimeWindow,
)
from skafferi.transport.client import TransportClient
from skafferi.transport.errors import AuthFailedError, TransportError, TransportHttpError
from skafferi.transport.policy import BudgetQuota, TransportPolicy


def build_ics_transport_policy(
    *,
    household_id: str,
    allowed_hosts: tuple[str, ...],
    ics_url: str | None = None,
    contact: str = "",
    quota: BudgetQuota | None = None,
    allow_private_ips: bool = False,
    allow_loopback_http: bool = False,
) -> TransportPolicy:
    """Build TransportPolicy for ICS calendar fetches."""
    hosts = frozenset(h.strip().lower() for h in allowed_hosts if h.strip())
    allowed_origins: frozenset[tuple[str, str, int]] = frozenset()
    allowed_read_paths: tuple[str, ...] = ()
    max_get_redirects = 5
    if ics_url is not None:
        try:
            parsed = urllib.parse.urlsplit(ics_url)
            port = parsed.port
        except ValueError as exc:
            raise ValueError("Invalid ICS calendar URL: malformed URL") from exc
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower()
        if (
            not host
            or scheme not in ("https", "http")
            or parsed.username is not None
            or parsed.password is not None
            or (port is not None and not (1 <= port <= 65535))
        ):
            raise ValueError("Invalid ICS calendar URL: missing scheme/host or contains userinfo")
        if hosts and host not in hosts:
            raise ValueError("ICS calendar host is not in calendar.ics.allowed_hosts")
        if not hosts:
            hosts = frozenset({host})
        if len(hosts) == 1:
            effective_port = port if port is not None else (443 if scheme == "https" else 80)
            allowed_origins = frozenset({(scheme, host, effective_port)})
            raw_path = urllib.parse.unquote(parsed.path or "/")
            norm_path = posixpath.normpath("/" + raw_path.lstrip("/")).rstrip("/") or "/"
            escaped = "".join(f"\\{ch}" if ch in r"\.^$*+?{}[]|()" else ch for ch in norm_path)
            allowed_read_paths = (f"^{escaped}$",)
            max_get_redirects = 0
    return TransportPolicy(
        budget_key=f"calendar:{household_id}",
        allowed_hosts=hosts,
        allowed_origins=allowed_origins,
        allowed_mutations=(),
        allowed_read_paths=allowed_read_paths,
        allow_private_ips=allow_private_ips,
        allow_loopback_http=allow_loopback_http,
        max_get_redirects=max_get_redirects,
        quota=quota if quota is not None else CALENDAR_DEFAULT_QUOTA,
        honor_etag=True,
        use_cookies=False,
        contact=contact,
        allow_unauthorized_retry=False,
    )


def _normalize_dt_value(
    raw: object,
    *,
    tz: ZoneInfo,
    tzid_hint: str | None = None,
) -> tuple[datetime, bool, bool]:
    """Return (aware_utc_dt, is_all_day, had_unknown_tzid)."""
    unknown_tzid = False
    if isinstance(raw, datetime):
        if raw.tzinfo is not None and raw.utcoffset() is not None:
            return raw.astimezone(UTC), False, False
        effective_tz = tz
        if tzid_hint:
            try:
                effective_tz = ZoneInfo(tzid_hint)
            except ZoneInfoNotFoundError:
                unknown_tzid = True
                effective_tz = tz
        return raw.replace(tzinfo=effective_tz).astimezone(UTC), False, unknown_tzid
    if isinstance(raw, date):
        local_midnight = datetime.combine(raw, time(0, 0), tzinfo=tz)
        return local_midnight.astimezone(UTC), True, False
    raise CalendarUnavailable(
        "calendar.parse_error", f"Unsupported iCalendar date type: {type(raw)}"
    )


def _component_prop_dt(
    component: icalendar.Component,
    prop_name: str,
    *,
    tz: ZoneInfo,
) -> tuple[datetime, bool, bool] | None:
    prop = component.get(prop_name)
    if prop is None:
        return None
    tzid_hint: str | None = None
    params = getattr(prop, "params", None)
    if params is not None:
        raw_tzid = params.get("TZID")
        if isinstance(raw_tzid, str) and raw_tzid.strip():
            tzid_hint = raw_tzid.strip()
    dt_val = getattr(prop, "dt", prop)
    return _normalize_dt_value(dt_val, tz=tz, tzid_hint=tzid_hint)


def _make_event_uid(
    raw_uid: str | None,
    *,
    summary: str,
    starts_at: datetime,
    recurrence_id: datetime | None,
    is_recurring: bool,
) -> str:
    start_iso = format_utc(starts_at)
    cleaned = (raw_uid or "").strip()
    if not cleaned:
        digest = hashlib.sha256(f"{summary}\x1f{start_iso}".encode()).hexdigest()[:24]
        return f"anon-{digest}"
    if recurrence_id is not None:
        candidate = f"{cleaned}#{format_utc(recurrence_id)}"
    elif is_recurring:
        candidate = f"{cleaned}#{start_iso}"
    else:
        candidate = cleaned
    if len(candidate) > MAX_CALENDAR_UID_LEN:
        digest = hashlib.sha256(candidate.encode()).hexdigest()[:24]
        return f"{candidate[: MAX_CALENDAR_UID_LEN - 25]}#{digest}"
    return candidate


def _parse_icalendar_events_with_completeness(
    raw_ics: bytes,
    *,
    window: TimeWindow,
    tz: ZoneInfo,
) -> tuple[tuple[CalendarEvent, ...], int, bool]:
    """Parse VCALENDAR bytes and expand recurrences inside window.

    Returns (sorted_events, unknown_tzid_count, complete). Attendees, descriptions,
    locations, and organisers are discarded at the adapter boundary.
    """
    try:
        cal = icalendar.Calendar.from_ical(raw_ics)
    except Exception as exc:
        raise CalendarUnavailable("calendar.parse_error", f"Invalid iCalendar: {exc}") from exc

    complete = not bool(getattr(cal, "errors", None))
    recurring_uids: set[str] = set()
    for comp in cal.walk("VEVENT"):
        if getattr(comp, "errors", None):
            complete = False
        if comp.get("RRULE") is not None or comp.get("RDATE") is not None:
            uid_val = comp.get("UID")
            if uid_val is not None:
                recurring_uids.add(str(uid_val).strip())

    try:
        expanded = recurring_ical_events.of(cal).between(window.start, window.end)
    except Exception as exc:
        raise CalendarUnavailable(
            "calendar.parse_error", f"Failed expanding iCalendar recurrences: {exc}"
        ) from exc

    events: list[CalendarEvent] = []
    seen_uids: set[str] = set()
    unknown_tzid_count = 0

    for comp in expanded:
        if comp.name != "VEVENT":
            continue
        if getattr(comp, "errors", None):
            complete = False
        status_raw = str(comp.get("STATUS", "")).strip().upper()
        if status_raw == "CANCELLED":
            continue

        start_info = _component_prop_dt(comp, "DTSTART", tz=tz)
        if start_info is None:
            complete = False
            continue
        starts_at, all_day, unk_start = start_info
        if unk_start:
            unknown_tzid_count += 1

        end_info = _component_prop_dt(comp, "DTEND", tz=tz)
        if end_info is not None:
            ends_at, _end_all_day, unk_end = end_info
            if unk_end:
                unknown_tzid_count += 1
        else:
            dur_prop = comp.get("DURATION")
            dur_val = getattr(dur_prop, "dt", None) if dur_prop is not None else None
            if isinstance(dur_val, timedelta) and dur_val >= timedelta(0):
                ends_at = starts_at + dur_val
            elif all_day:
                local_next = starts_at.astimezone(tz).date() + timedelta(days=1)
                ends_at = datetime.combine(local_next, time(0, 0), tzinfo=tz).astimezone(UTC)
            else:
                ends_at = starts_at

        if ends_at < starts_at:
            ends_at = starts_at

        # Half-open window overlap filter: starts_at < window.end and ends_at > window.start
        # (for zero-duration point events, include iff window.start <= starts_at < window.end).
        if ends_at == starts_at:
            if not (window.start <= starts_at < window.end):
                continue
        elif not (starts_at < window.end and ends_at > window.start):
            continue

        summary_raw = str(comp.get("SUMMARY", "")).strip()
        summary = summary_raw[:MAX_CALENDAR_SUMMARY_LEN]

        raw_uid_prop = comp.get("UID")
        raw_uid = str(raw_uid_prop).strip() if raw_uid_prop is not None else None

        rec_id_info = _component_prop_dt(comp, "RECURRENCE-ID", tz=tz)
        rec_id_dt = rec_id_info[0] if rec_id_info is not None else None
        is_recurring = bool(
            (raw_uid and raw_uid in recurring_uids)
            or comp.get("RRULE") is not None
            or comp.get("RDATE") is not None
            or rec_id_dt is not None
        )
        uid = _make_event_uid(
            raw_uid,
            summary=summary,
            starts_at=starts_at,
            recurrence_id=rec_id_dt,
            is_recurring=is_recurring,
        )
        if uid in seen_uids:
            continue
        seen_uids.add(uid)
        events.append(
            CalendarEvent(
                uid=uid,
                summary=summary,
                starts_at=starts_at,
                ends_at=ends_at,
                all_day=all_day,
            )
        )

    events.sort(key=lambda ev: (ev.starts_at, ev.uid))
    return tuple(events), unknown_tzid_count, complete


def parse_icalendar_events(
    raw_ics: bytes,
    *,
    window: TimeWindow,
    tz: ZoneInfo,
) -> tuple[tuple[CalendarEvent, ...], int]:
    """Parse VCALENDAR bytes and expand recurrences inside window."""
    events, unknown_tzids, _complete = _parse_icalendar_events_with_completeness(
        raw_ics, window=window, tz=tz
    )
    return events, unknown_tzids


class IcsCalendarSource:
    """Fetches and expands a private/public ICS calendar over skafferi.transport."""

    def __init__(
        self,
        *,
        slug: str,
        url: str,
        transport: TransportClient,
        clock: Clock,
        timezone: ZoneInfo,
    ) -> None:
        try:
            parsed = urllib.parse.urlsplit(url)
        except ValueError as exc:
            raise ValueError("ICS calendar URL is malformed") from exc
        if not parsed.scheme or not parsed.hostname:
            raise ValueError("ICS calendar URL must include scheme and hostname")
        self._source_key = f"ics:{slug}"
        self._url = url
        self._transport = transport
        self._clock = clock
        self._timezone = timezone
        self.last_unknown_tzid_count: int = 0

    @property
    def source_key(self) -> str:
        return self._source_key

    async def fetch(self, window: TimeWindow, /) -> CalendarFetch:
        try:
            resp = await self._transport.request("GET", self._url, lane="background")
        except AuthFailedError as exc:
            raise CalendarUnavailable(f"calendar.http_{exc.status_code}") from exc
        except TransportHttpError as exc:
            raise CalendarUnavailable(f"calendar.http_{exc.status_code}") from exc
        except TransportError as exc:
            raise CalendarUnavailable("calendar.transport_error", str(exc)) from exc

        if not (200 <= resp.status_code < 300):
            raise CalendarUnavailable(f"calendar.http_{resp.status_code}")

        events, unknown_tzids, complete = _parse_icalendar_events_with_completeness(
            resp.body, window=window, tz=self._timezone
        )
        self.last_unknown_tzid_count = unknown_tzids
        return CalendarFetch(
            events=events,
            complete=complete,
            fetched_at=self._clock.now(),
        )

    async def aclose(self) -> None:
        return None
