# SPDX-License-Identifier: Apache-2.0

"""Home Assistant REST CalendarSource over skafferi.transport (Spec 01 §6.2)."""

import hashlib
import json
import posixpath
import re
import urllib.parse
from datetime import UTC, date, datetime, time, timedelta
from typing import Final
from zoneinfo import ZoneInfo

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

_ENTITY_ID_RE: Final = re.compile(r"^calendar\.[a-z0-9_]+$")


def build_ha_calendar_transport_policy(
    *,
    household_id: str,
    base_url: str,
    entity_id: str | None = None,
    contact: str = "",
    quota: BudgetQuota | None = None,
    allow_private_ips: bool = True,
    allow_loopback_http: bool = False,
) -> TransportPolicy:
    """Build TransportPolicy for Home Assistant REST calendar GET requests."""
    try:
        parsed = urllib.parse.urlsplit(base_url)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid HA base_url: malformed URL") from exc
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if (
        not host
        or scheme not in ("https", "http")
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or (port is not None and not (1 <= port <= 65535))
    ):
        raise ValueError("Invalid HA base_url")
    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    raw_base = urllib.parse.unquote(parsed.path or "")
    norm_base = posixpath.normpath("/" + raw_base.lstrip("/")) if raw_base else ""
    if norm_base == "/":
        norm_base = ""
    allowed_read_paths: tuple[str, ...] = ()
    if entity_id is not None:
        if not _ENTITY_ID_RE.fullmatch(entity_id):
            raise ValueError(f"Invalid HA calendar entity_id: {entity_id!r}")
        full_path = f"{norm_base}/api/calendars/{entity_id}"
        escaped = "".join(f"\\{ch}" if ch in r"\.^$*+?{}[]|()" else ch for ch in full_path)
        allowed_read_paths = (f"^{escaped}$",)
    return TransportPolicy(
        budget_key=f"calendar:{household_id}",
        allowed_hosts=frozenset({host}),
        allowed_origins=frozenset({(scheme, host, effective_port)}),
        allowed_mutations=(),
        allowed_read_paths=allowed_read_paths,
        allow_private_ips=allow_private_ips,
        allow_loopback_http=allow_loopback_http,
        max_get_redirects=0,
        quota=quota if quota is not None else CALENDAR_DEFAULT_QUOTA,
        honor_etag=True,
        use_cookies=False,
        contact=contact,
        allow_unauthorized_retry=False,
    )


def _parse_ha_boundary(raw: object, *, tz: ZoneInfo) -> tuple[datetime, bool]:
    if not isinstance(raw, dict):
        raise CalendarUnavailable("calendar.parse_error", "HA event start/end must be an object")
    if "dateTime" in raw and isinstance(raw["dateTime"], str):
        dt = datetime.fromisoformat(raw["dateTime"].replace("Z", "+00:00"))
        if dt.tzinfo is None or dt.utcoffset() is None:
            dt = dt.replace(tzinfo=tz)
        return dt.astimezone(UTC), False
    if "date" in raw and isinstance(raw["date"], str):
        day = date.fromisoformat(raw["date"])
        return datetime.combine(day, time(0, 0), tzinfo=tz).astimezone(UTC), True
    raise CalendarUnavailable("calendar.parse_error", "HA event boundary missing date/dateTime")


class HaCalendarSource:
    """Home Assistant REST API calendar source (explicit token, no supervisor fallback)."""

    def __init__(
        self,
        *,
        base_url: str,
        entity_id: str,
        token: str,
        transport: TransportClient,
        clock: Clock,
        timezone: ZoneInfo,
    ) -> None:
        if not _ENTITY_ID_RE.fullmatch(entity_id):
            raise ValueError(f"Invalid HA calendar entity_id: {entity_id!r}")
        self._source_key = f"ha:{entity_id}"
        self._base_url = base_url.rstrip("/")
        self._entity_id = entity_id
        self._token = token
        self._transport = transport
        self._clock = clock
        self._timezone = timezone

    @property
    def source_key(self) -> str:
        return self._source_key

    async def fetch(self, window: TimeWindow, /) -> CalendarFetch:
        params = urllib.parse.urlencode(
            {
                "start": format_utc(window.start),
                "end": format_utc(window.end),
            }
        )
        url = f"{self._base_url}/api/calendars/{self._entity_id}?{params}"
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json",
        }
        try:
            resp = await self._transport.request("GET", url, lane="background", headers=headers)
        except AuthFailedError as exc:
            raise CalendarUnavailable(f"calendar.http_{exc.status_code}") from exc
        except TransportHttpError as exc:
            raise CalendarUnavailable(f"calendar.http_{exc.status_code}") from exc
        except TransportError as exc:
            raise CalendarUnavailable("calendar.transport_error", str(exc)) from exc

        if not (200 <= resp.status_code < 300):
            raise CalendarUnavailable(f"calendar.http_{resp.status_code}")

        try:
            payload: object = json.loads(resp.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CalendarUnavailable("calendar.parse_error", f"Invalid HA JSON: {exc}") from exc

        if not isinstance(payload, list):
            raise CalendarUnavailable("calendar.parse_error", "Expected JSON array from HA")

        events: list[CalendarEvent] = []
        seen_uids: set[str] = set()
        complete = True
        for entry in payload:
            if not isinstance(entry, dict):
                complete = False
                continue
            try:
                starts_at, all_day = _parse_ha_boundary(entry.get("start"), tz=self._timezone)
                if entry.get("end") is not None:
                    ends_at, _ = _parse_ha_boundary(entry.get("end"), tz=self._timezone)
                elif all_day:
                    local_next = starts_at.astimezone(self._timezone).date() + timedelta(days=1)
                    local_end = datetime.combine(local_next, time(0, 0), tzinfo=self._timezone)
                    ends_at = local_end.astimezone(UTC)
                else:
                    ends_at = starts_at
            except (CalendarUnavailable, ValueError):
                complete = False
                continue
            if ends_at < starts_at:
                ends_at = starts_at

            summary = str(entry.get("summary") or "").strip()[:MAX_CALENDAR_SUMMARY_LEN]
            raw_uid = str(entry.get("uid") or "").strip()
            rec_id = str(entry.get("recurrence_id") or "").strip()
            if not raw_uid:
                digest = hashlib.sha256(
                    f"{summary}\x1f{format_utc(starts_at)}".encode()
                ).hexdigest()[:24]
                uid = f"anon-{digest}"
            elif rec_id:
                uid = f"{raw_uid}#{rec_id}"[:MAX_CALENDAR_UID_LEN]
            else:
                uid = raw_uid[:MAX_CALENDAR_UID_LEN]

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
        return CalendarFetch(
            events=tuple(events),
            complete=complete,
            fetched_at=self._clock.now(),
        )

    async def aclose(self) -> None:
        return None
