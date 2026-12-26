# SPDX-License-Identifier: Apache-2.0

"""Home Assistant REST Notifier over skafferi.transport (Spec 01 §7.3)."""

import posixpath
import re
import urllib.parse
from typing import Final

from skafferi.notify.models import (
    NOTIFY_DEFAULT_QUOTA,
    Notification,
    NotificationCategory,
    NotifyResult,
)
from skafferi.transport.client import TransportClient
from skafferi.transport.errors import AuthFailedError, TransportError, TransportHttpError
from skafferi.transport.policy import BudgetLane, BudgetQuota, TransportPolicy

_HA_SERVICE_RE: Final = re.compile(r"^[a-z0-9_]+$")


def build_ha_notify_transport_policy(
    *,
    household_id: str,
    base_url: str,
    services: tuple[str, ...],
    contact: str = "",
    quota: BudgetQuota | None = None,
    allow_private_ips: bool = True,
    allow_loopback_http: bool = False,
) -> TransportPolicy:
    """Build TransportPolicy allowing POST only to configured /api/services/notify/<service>."""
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
    origin = f"{scheme}://{host}:{effective_port}"
    raw_base = urllib.parse.unquote(parsed.path or "")
    base_path = posixpath.normpath("/" + raw_base.lstrip("/")) if raw_base else ""
    if base_path == "/":
        base_path = ""

    mutations: list[tuple[str, str, str]] = []
    for svc in services:
        if not svc:
            continue
        if not _HA_SERVICE_RE.fullmatch(svc):
            raise ValueError(f"Invalid HA notify service name: {svc!r}")
        full_path = f"{base_path}/api/services/notify/{svc}"
        escaped = "".join(f"\\{ch}" if ch in r"\.^$*+?{}[]|()" else ch for ch in full_path)
        mutations.append(("POST", origin, f"^{escaped}$"))

    return TransportPolicy(
        budget_key=f"notify:{household_id}",
        allowed_hosts=frozenset({host}),
        allowed_origins=frozenset({(scheme, host, effective_port)}),
        allowed_mutations=tuple(mutations),
        allow_private_ips=allow_private_ips,
        allow_loopback_http=allow_loopback_http,
        quota=quota if quota is not None else NOTIFY_DEFAULT_QUOTA,
        honor_etag=False,
        use_cookies=False,
        contact=contact,
        allow_unauthorized_retry=False,
    )


class HaRestNotifier:
    """Delivers push notifications via Home Assistant REST notify service."""

    def __init__(
        self,
        *,
        base_url: str,
        service: str,
        token: str,
        transport: TransportClient,
        dinner_service: str = "",
    ) -> None:
        if not _HA_SERVICE_RE.fullmatch(service):
            raise ValueError(f"Invalid HA notify service name: {service!r}")
        if dinner_service and not _HA_SERVICE_RE.fullmatch(dinner_service):
            raise ValueError(f"Invalid HA dinner_service name: {dinner_service!r}")
        self._base_url = base_url.rstrip("/")
        self._service = service
        self._dinner_service = dinner_service
        self._token = token
        self._transport = transport

    @property
    def name(self) -> str:
        return "ha"

    @property
    def supports_replace(self) -> bool:
        return True

    async def send(self, notification: Notification, /) -> NotifyResult:
        target_service = self._service
        if notification.category in (NotificationCategory.DINNER, NotificationCategory.THAW):
            if not self._dinner_service:
                # Spec 01 §7.3: dinner_service="" suppresses dinner/thaw pushes cleanly.
                return NotifyResult(delivered=True, error_code=None)
            target_service = self._dinner_service

        data: dict[str, object] = {
            "tag": notification.tag,
            "group": "skafferi",
        }
        if notification.link is not None:
            data["url"] = notification.link
            data["clickAction"] = notification.link
        if notification.urgency == "time_sensitive":
            data["push"] = {"interruption-level": "time-sensitive"}

        payload: dict[str, object] = {
            "title": notification.title,
            "message": notification.body,
            "data": data,
        }
        url = f"{self._base_url}/api/services/notify/{target_service}"
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
        }
        lane: BudgetLane = (
            "interactive" if notification.urgency == "time_sensitive" else "background"
        )
        try:
            resp = await self._transport.request(
                "POST",
                url,
                lane=lane,
                headers=headers,
                json=payload,
            )
        except AuthFailedError as exc:
            return NotifyResult(delivered=False, error_code=f"notify.http_{exc.status_code}")
        except TransportHttpError as exc:
            return NotifyResult(delivered=False, error_code=f"notify.http_{exc.status_code}")
        except TransportError:
            return NotifyResult(delivered=False, error_code="notify.transport_error")
        if not (200 <= resp.status_code < 300):
            return NotifyResult(delivered=False, error_code=f"notify.http_{resp.status_code}")
        return NotifyResult(delivered=True, error_code=None)

    async def aclose(self) -> None:
        return None
