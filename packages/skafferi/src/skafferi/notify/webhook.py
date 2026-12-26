# SPDX-License-Identifier: Apache-2.0

"""WebhookNotifier over skafferi.transport supporting json, ntfy, and pushover (Spec 01 §7.4)."""

import posixpath
import urllib.parse
from typing import Literal

from skafferi.notify.models import NOTIFY_DEFAULT_QUOTA, Notification, NotifyResult
from skafferi.transport.client import TransportClient
from skafferi.transport.errors import AuthFailedError, TransportError, TransportHttpError
from skafferi.transport.policy import BudgetLane, BudgetQuota, TransportPolicy

WebhookFormat = Literal["json", "ntfy", "pushover"]


def build_webhook_transport_policy(
    *,
    household_id: str,
    webhook_url: str,
    allowed_hosts: tuple[str, ...],
    contact: str = "",
    quota: BudgetQuota | None = None,
    allow_private_ips: bool = False,
    allow_loopback_http: bool = False,
) -> TransportPolicy:
    """Build TransportPolicy permitting POST strictly to the configured webhook origin & path."""
    try:
        parsed = urllib.parse.urlsplit(webhook_url)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid webhook URL: malformed URL") from exc
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if (
        not host
        or scheme not in ("https", "http")
        or parsed.username is not None
        or parsed.password is not None
        or (port is not None and not (1 <= port <= 65535))
    ):
        raise ValueError("Invalid webhook URL: missing scheme/host or contains userinfo")
    hosts = frozenset(h.strip().lower() for h in allowed_hosts if h.strip())
    if hosts and host not in hosts:
        raise ValueError("Webhook host is not in notify.webhook.allowed_hosts")
    effective_hosts = hosts if hosts else frozenset({host})
    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    origin = f"{scheme}://{host}:{effective_port}"
    raw_path = urllib.parse.unquote(parsed.path or "/")
    path = posixpath.normpath("/" + raw_path.lstrip("/")).rstrip("/") or "/"
    escaped = "".join(f"\\{ch}" if ch in r"\.^$*+?{}[]|()" else ch for ch in path)
    return TransportPolicy(
        budget_key=f"notify:{household_id}",
        allowed_hosts=effective_hosts,
        allowed_origins=frozenset({(scheme, host, effective_port)}),
        allowed_mutations=(("POST", origin, f"^{escaped}$"),),
        allow_private_ips=allow_private_ips,
        allow_loopback_http=allow_loopback_http,
        quota=quota if quota is not None else NOTIFY_DEFAULT_QUOTA,
        honor_etag=False,
        use_cookies=False,
        contact=contact,
        allow_unauthorized_retry=False,
    )


class WebhookNotifier:
    """Delivers push notifications via HTTPS webhook strictly through skafferi.transport."""

    def __init__(
        self,
        *,
        url: str,
        transport: TransportClient,
        fmt: WebhookFormat = "json",
        supports_replace: bool | None = None,
    ) -> None:
        if fmt not in ("json", "ntfy", "pushover"):
            raise ValueError(f"Unsupported webhook format: {fmt!r}")
        self._url = url
        self._transport = transport
        self._format: WebhookFormat = fmt
        self._supports_replace = (fmt == "ntfy") if supports_replace is None else supports_replace

    @property
    def name(self) -> str:
        return "webhook"

    @property
    def supports_replace(self) -> bool:
        return self._supports_replace

    async def send(self, notification: Notification, /) -> NotifyResult:
        lane: BudgetLane = (
            "interactive" if notification.urgency == "time_sensitive" else "background"
        )
        try:
            if self._format == "ntfy":
                headers: dict[str, str] = {
                    "Title": notification.title,
                    "Tags": notification.category.value,
                    "X-Tags": notification.tag,
                    "Priority": "high" if notification.urgency == "time_sensitive" else "default",
                }
                if notification.link is not None:
                    headers["Click"] = notification.link
                resp = await self._transport.request(
                    "POST",
                    self._url,
                    lane=lane,
                    headers=headers,
                    content=notification.body.encode("utf-8"),
                )
            elif self._format == "pushover":
                po_payload: dict[str, object] = {
                    "title": notification.title,
                    "message": notification.body,
                    "priority": 1 if notification.urgency == "time_sensitive" else 0,
                }
                if notification.link is not None:
                    po_payload["url"] = notification.link
                resp = await self._transport.request(
                    "POST",
                    self._url,
                    lane=lane,
                    headers={"Content-Type": "application/json"},
                    json=po_payload,
                )
            else:
                json_payload: dict[str, object] = {
                    "title": notification.title,
                    "body": notification.body,
                    "tag": notification.tag,
                    "category": notification.category.value,
                    "urgency": notification.urgency,
                    "link": notification.link,
                }
                resp = await self._transport.request(
                    "POST",
                    self._url,
                    lane=lane,
                    headers={"Content-Type": "application/json"},
                    json=json_payload,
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
