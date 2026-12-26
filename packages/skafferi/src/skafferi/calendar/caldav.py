# SPDX-License-Identifier: Apache-2.0

"""CalDAV calendar adapter using defusedxml and skafferi.transport (Spec 01 §6.2)."""

import base64
import urllib.parse
from datetime import UTC
from typing import Final
from zoneinfo import ZoneInfo

import defusedxml.ElementTree as DefusedET

from skafferi.calendar.ics import parse_icalendar_events
from skafferi.calendar.models import CALENDAR_DEFAULT_QUOTA, CalendarFetch, CalendarUnavailable
from skafferi.clock import Clock
from skafferi.presence.calendar import CalendarEvent, TimeWindow
from skafferi.transport.client import TransportClient
from skafferi.transport.errors import AuthFailedError, TransportError, TransportHttpError
from skafferi.transport.policy import BudgetQuota, TransportPolicy

_CALDAV_NS: Final = "urn:ietf:params:xml:ns:caldav"
_CALENDAR_DATA_TAG: Final = f"{{{_CALDAV_NS}}}calendar-data"


def build_caldav_transport_policy(
    *,
    household_id: str,
    collection_url: str,
    contact: str = "",
    quota: BudgetQuota | None = None,
    allow_private_ips: bool = True,
    allow_loopback_http: bool = False,
) -> TransportPolicy:
    """Build TransportPolicy permitting only REPORT on the exact CalDAV collection path."""
    parsed = urllib.parse.urlsplit(collection_url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if not host or scheme not in ("https", "http"):
        raise ValueError(f"Invalid CalDAV collection URL: {collection_url!r}")
    port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    origin = f"{scheme}://{host}:{port}"
    path = (parsed.path or "/").rstrip("/") or "/"
    escaped_path = "".join(f"\\{ch}" if ch in r"\.^$*+?{}[]|()" else ch for ch in path)
    return TransportPolicy(
        budget_key=f"calendar:{household_id}",
        allowed_hosts=frozenset({host}),
        allowed_origins=frozenset({(scheme, host, port)}),
        allowed_mutations=(("REPORT", origin, f"^{escaped_path}$"),),
        allow_private_ips=allow_private_ips,
        allow_loopback_http=allow_loopback_http,
        quota=quota if quota is not None else CALENDAR_DEFAULT_QUOTA,
        honor_etag=False,
        use_cookies=False,
        contact=contact,
        allow_unauthorized_retry=False,
    )


def _caldav_report_xml(window: TimeWindow) -> bytes:
    start_str = window.start.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    end_str = window.end.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    return (
        '<?xml version="1.0" encoding="utf-8" ?>'
        '<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
        "<d:prop>"
        "<d:getetag/>"
        f'<c:calendar-data><c:expand start="{start_str}" end="{end_str}"/></c:calendar-data>'
        "</d:prop>"
        "<c:filter>"
        '<c:comp-filter name="VCALENDAR">'
        '<c:comp-filter name="VEVENT">'
        f'<c:time-range start="{start_str}" end="{end_str}"/>'
        "</c:comp-filter>"
        "</c:comp-filter>"
        "</c:filter>"
        "</c:calendar-query>"
    ).encode()


def _is_success_dav_status(status_text: str) -> bool:
    parts = status_text.strip().split()
    if len(parts) >= 2 and parts[1].isdigit():
        code = int(parts[1])
        return 200 <= code < 300
    return False


def parse_caldav_multistatus(
    xml_body: bytes,
    *,
    window: TimeWindow,
    tz: ZoneInfo,
) -> tuple[tuple[CalendarEvent, ...], int, bool]:
    """Parse a CalDAV multistatus XML response safely using defusedxml.

    Returns (events, unknown_tzids, complete). If the XML root is not DAV:multistatus,
    raises CalendarUnavailable. If any response/propstat reports a non-2xx DAV status,
    marks complete=False so callers never tombstone valid calendar events from a partial fetch.
    """
    try:
        root = DefusedET.fromstring(xml_body)
    except Exception as exc:
        raise CalendarUnavailable(
            "calendar.parse_error", f"Invalid CalDAV XML response: {exc}"
        ) from exc

    if root.tag != "{DAV:}multistatus" and not root.tag.endswith("}multistatus"):
        raise CalendarUnavailable(
            "calendar.parse_error",
            f"Unexpected CalDAV root element: {root.tag!r}",
        )

    all_events: list[CalendarEvent] = []
    seen_uids: set[str] = set()
    unknown_tzids = 0
    complete = True

    for resp_elem in root:
        if not resp_elem.tag.endswith("}response") and resp_elem.tag != "response":
            continue
        # Check response-level DAV:status (e.g., 403/500 error on a resource).
        for child in resp_elem:
            if (child.tag == "{DAV:}status" or child.tag.endswith("}status")) and not (
                _is_success_dav_status(child.text or "")
            ):
                complete = False
            if child.tag == "{DAV:}propstat" or child.tag.endswith("}propstat"):
                propstat_ok = True
                for ps_child in child:
                    if (
                        ps_child.tag == "{DAV:}status" or ps_child.tag.endswith("}status")
                    ) and not _is_success_dav_status(ps_child.text or ""):
                        propstat_ok = False
                        complete = False
                if not propstat_ok:
                    continue
                for elem in child.iter():
                    if elem.tag != _CALENDAR_DATA_TAG and not elem.tag.endswith("}calendar-data"):
                        continue
                    raw_text = (elem.text or "").strip()
                    if not raw_text:
                        continue
                    parsed_events, unk = parse_icalendar_events(
                        raw_text.encode("utf-8"),
                        window=window,
                        tz=tz,
                    )
                    unknown_tzids += unk
                    for ev in parsed_events:
                        if ev.uid not in seen_uids:
                            seen_uids.add(ev.uid)
                            all_events.append(ev)

    all_events.sort(key=lambda ev: (ev.starts_at, ev.uid))
    return tuple(all_events), unknown_tzids, complete


class CalDavCalendarSource:
    """CalDAV calendar-query adapter over skafferi.transport + defusedxml."""

    def __init__(
        self,
        *,
        slug: str,
        url: str,
        username: str,
        password: str,
        transport: TransportClient,
        clock: Clock,
        timezone: ZoneInfo,
    ) -> None:
        self._source_key = f"caldav:{slug}"
        self._url = url
        self._username = username
        self._password = password
        self._transport = transport
        self._clock = clock
        self._timezone = timezone
        self.last_unknown_tzid_count: int = 0

    @property
    def source_key(self) -> str:
        return self._source_key

    async def fetch(self, window: TimeWindow, /) -> CalendarFetch:
        creds = base64.b64encode(f"{self._username}:{self._password}".encode()).decode("ascii")
        headers = {
            "Authorization": f"Basic {creds}",
            "Content-Type": "application/xml; charset=utf-8",
            "Depth": "1",
        }
        try:
            resp = await self._transport.request(
                "REPORT",
                self._url,
                lane="background",
                headers=headers,
                content=_caldav_report_xml(window),
            )
        except AuthFailedError as exc:
            raise CalendarUnavailable(f"calendar.http_{exc.status_code}") from exc
        except TransportHttpError as exc:
            raise CalendarUnavailable(f"calendar.http_{exc.status_code}") from exc
        except TransportError as exc:
            raise CalendarUnavailable("calendar.transport_error", str(exc)) from exc

        events, unknown_tzids, complete = parse_caldav_multistatus(
            resp.body,
            window=window,
            tz=self._timezone,
        )
        self.last_unknown_tzid_count = unknown_tzids
        return CalendarFetch(
            events=events,
            complete=complete and resp.status_code in (200, 207),
            fetched_at=self._clock.now(),
        )

    async def aclose(self) -> None:
        return None
