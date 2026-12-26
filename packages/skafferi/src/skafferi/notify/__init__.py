# SPDX-License-Identifier: Apache-2.0

"""Pluggable Notifier protocol and concrete adapters (Spec 01 §7)."""

from skafferi.notify.ha import HaRestNotifier, build_ha_notify_transport_policy
from skafferi.notify.models import (
    MAX_NOTIFY_BODY_LEN,
    MAX_NOTIFY_TITLE_LEN,
    NOTIFY_DEFAULT_QUOTA,
    NOTIFY_TAG_RE,
    Notification,
    NotificationCategory,
    Notifier,
    NotifyResult,
    NotifyUrgency,
)
from skafferi.notify.webhook import WebhookFormat, WebhookNotifier, build_webhook_transport_policy


class NullNotifier:
    """No-op notifier: messages table serves as the delivery channel without HTTP I/O."""

    @property
    def name(self) -> str:
        return "none"

    @property
    def supports_replace(self) -> bool:
        return True

    async def send(self, notification: Notification, /) -> NotifyResult:
        del notification
        return NotifyResult(delivered=True, error_code=None)

    async def aclose(self) -> None:
        return None


__all__ = [
    "MAX_NOTIFY_BODY_LEN",
    "MAX_NOTIFY_TITLE_LEN",
    "NOTIFY_DEFAULT_QUOTA",
    "NOTIFY_TAG_RE",
    "HaRestNotifier",
    "Notification",
    "NotificationCategory",
    "Notifier",
    "NotifyResult",
    "NotifyUrgency",
    "NullNotifier",
    "WebhookFormat",
    "WebhookNotifier",
    "build_ha_notify_transport_policy",
    "build_webhook_transport_policy",
]
