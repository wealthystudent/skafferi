# SPDX-License-Identifier: Apache-2.0

"""NotifyGate: dedup, stable tags, F2 error dedup, quiet hours, and deep links (Spec 01 §7-§8)."""

import re
import urllib.parse
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Final, Literal
from zoneinfo import ZoneInfo

from skafferi.config.model import NotifyConfig
from skafferi.identity.ids import HouseholdId
from skafferi.notify.models import Notification, NotificationCategory, Notifier, NotifyUrgency
from skafferi.store.db import Database
from skafferi.store.domain_repo import (
    StoredInboxItem,
    count_notifications_since,
    has_recent_error_notification,
    insert_message,
    mark_inbox_notified,
    upsert_inbox_item,
)
from skafferi.transport.polling import is_within_active_hours, parse_active_hours

_SLUG_CLEAN_RE: Final = re.compile(r"[^a-z0-9-]+")
_SHARED_TAGS: Final[dict[NotificationCategory, str]] = {
    NotificationCategory.BUDGET: "skafferi-budget",
    NotificationCategory.DINNER: "skafferi-dinner",
    NotificationCategory.THAW: "skafferi-thaw",
    NotificationCategory.DEADLINE: "skafferi-deadline",
}


def make_notify_tag(item_id: str, category: NotificationCategory) -> str:
    """Build a stable valid tag matching ^skafferi-[a-z0-9-]{1,64}$."""
    shared = _SHARED_TAGS.get(category)
    if shared is not None:
        return shared
    slug = _SLUG_CLEAN_RE.sub("-", item_id.lower()).strip("-")
    if not slug:
        slug = "item"
    return f"skafferi-{slug[:64]}"


def validate_provider_link(
    url: str | None,
    *,
    provider_links_enabled: bool,
    allowed_link_hosts: frozenset[str],
) -> str | None:
    """Accept a provider link only when enabled, https, no userinfo/port, and host allowlisted."""
    if not url or not provider_links_enabled:
        return None
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "https":
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    try:
        if parsed.port is not None and parsed.port != 443:
            return None
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if not host or host not in allowed_link_hosts:
        return None
    return url


def render_client_thread_link(
    *,
    template: str,
    thread_id: str | None,
    environment_id: str,
    allowed_schemes: tuple[str, ...],
) -> str | None:
    """Render client_url_template safely with percent-encoded thread_id and scheme check."""
    if not template or "{thread_id}" not in template or not thread_id:
        return None
    encoded_tid = urllib.parse.quote(thread_id, safe=":-_.")
    encoded_env = urllib.parse.quote(environment_id, safe=":-_.")
    rendered = template.replace("{thread_id}", encoded_tid).replace("{environment_id}", encoded_env)
    parsed = urllib.parse.urlsplit(rendered)
    scheme = parsed.scheme.lower()
    allowed = {s.lower() for s in allowed_schemes}
    if not scheme or scheme not in allowed:
        return None
    return rendered


@dataclass(frozen=True, slots=True)
class GateOutcome:
    pushed: bool
    reason: str
    error_code: str | None = None
    link_used: str | None = None


class NotifyGate:
    """Single notification gate and sole writer of inbox_items.notified_at (Spec 01 §7.2, §8)."""

    def __init__(
        self,
        *,
        db: Database,
        household_id: HouseholdId,
        config: NotifyConfig,
        notifier: Notifier,
        timezone: ZoneInfo,
        provider_link_hosts: frozenset[str] = frozenset(),
    ) -> None:
        self._db = db
        self._household_id = household_id
        self._config = config
        self._notifier = notifier
        self._timezone = timezone
        self._provider_link_hosts = provider_link_hosts

    def _in_quiet_hours(self, now: datetime) -> bool:
        if not self._config.quiet_hours:
            return False
        start_t, end_t = parse_active_hours(self._config.quiet_hours)
        local_t = now.astimezone(self._timezone).time()
        return is_within_active_hours(local_t, start_t, end_t)

    def _daily_cap_reached(self, now: datetime) -> bool:
        if self._config.max_per_day <= 0:
            return True
        local_now = now.astimezone(self._timezone)
        local_midnight = datetime.combine(local_now.date(), time(0, 0), tzinfo=self._timezone)
        sent_today = count_notifications_since(
            self._db,
            household_id=self._household_id,
            since=local_midnight.astimezone(UTC),
        )
        return sent_today >= self._config.max_per_day

    def _within_late_window(self, now: datetime, next_cutoff_at: datetime | None) -> bool:
        if next_cutoff_at is None:
            return False
        return now >= next_cutoff_at - timedelta(hours=self._config.late_hours)

    def _resolve_link(
        self,
        *,
        item: StoredInboxItem | None,
        provider_link: str | None,
    ) -> str | None:
        if self._config.link_mode == "client_url_template" and item is not None and item.thread_id:
            client_link = render_client_thread_link(
                template=self._config.client_url_template,
                thread_id=item.thread_id,
                environment_id=self._config.environment_id,
                allowed_schemes=self._config.allowed_link_schemes,
            )
            if client_link is not None:
                return client_link
        return validate_provider_link(
            provider_link,
            provider_links_enabled=self._config.provider_links,
            allowed_link_hosts=self._provider_link_hosts,
        )

    async def dispatch_inbox_item(
        self,
        item: StoredInboxItem,
        *,
        category: NotificationCategory,
        title: str,
        body: str,
        now: datetime,
        urgency: NotifyUrgency = "normal",
        provider_link: str | None = None,
        next_cutoff_at: datetime | None = None,
    ) -> GateOutcome:
        """Evaluate dedup, hold window, quiet hours, daily cap, persist message, and push."""
        if item.resolved_at is not None or item.ignored_at is not None:
            return GateOutcome(pushed=False, reason="closed")

        if item.notified_at is not None:
            return GateOutcome(pushed=False, reason="already_notified")

        # Non-replacing backends re-send changed fingerprints only for error/deadline categories.
        if (
            not self._notifier.supports_replace
            and item.claimed_at is not None
            and category not in (NotificationCategory.ERROR, NotificationCategory.DEADLINE)
        ):
            return GateOutcome(pushed=False, reason="no_replace_support")

        # F2 7-day per-cause error dedup.
        if (
            category is NotificationCategory.ERROR
            and item.error_code
            and has_recent_error_notification(
                self._db,
                household_id=self._household_id,
                error_code=item.error_code,
                now=now,
                days=7,
            )
        ):
            return GateOutcome(pushed=False, reason="error_dedup_7d")

        # Spec 01 §8.2: client_url_template 45-minute hold for error/question items unless late.
        if (
            self._config.link_mode == "client_url_template"
            and category in (NotificationCategory.ERROR, NotificationCategory.QUESTION)
            and item.thread_id is None
            and not self._within_late_window(now, next_cutoff_at)
        ):
            hold_until = item.first_seen_at + timedelta(minutes=self._config.hold_minutes)
            if now < hold_until:
                return GateOutcome(pushed=False, reason="holding_for_claim")

        # Quiet hours and daily cap (bypassed by time_sensitive urgency).
        if urgency != "time_sensitive":
            if self._in_quiet_hours(now):
                return GateOutcome(pushed=False, reason="quiet_hours")
            if self._daily_cap_reached(now):
                return GateOutcome(pushed=False, reason="daily_cap")

        link = self._resolve_link(item=item, provider_link=provider_link)
        notification = Notification(
            tag=item.notify_tag,
            fingerprint=item.fingerprint,
            category=category,
            title=title,
            body=body,
            link=link,
            urgency=urgency,
        )

        # Always persist into messages(channel='notification') before/regardless of push delivery.
        if self._db.mode == "rw":
            insert_message(
                self._db,
                household_id=self._household_id,
                role="agent",
                content=f"{notification.title}: {notification.body}",
                channel="notification",
                author=self._notifier.name,
                now=now,
            )

        result = await self._notifier.send(notification)
        if result.delivered and self._db.mode == "rw":
            mark_inbox_notified(
                self._db,
                household_id=self._household_id,
                item_id=item.item_id,
                fingerprint=item.fingerprint,
                now=now,
            )
            return GateOutcome(pushed=True, reason="delivered", link_used=link)

        return GateOutcome(
            pushed=False,
            reason="delivery_failed",
            error_code=result.error_code,
            link_used=link,
        )

    async def emit_and_dispatch(
        self,
        *,
        item_id: str,
        fingerprint: str,
        level: Literal["info", "warning", "error"],
        kind: str,
        category: NotificationCategory,
        title: str,
        body: str,
        now: datetime,
        error_code: str | None = None,
        urgency: NotifyUrgency = "normal",
        provider_link: str | None = None,
        next_cutoff_at: datetime | None = None,
    ) -> GateOutcome:
        """Upsert an inbox item and immediately run NotifyGate dispatch."""
        tag = make_notify_tag(item_id, category)
        item = upsert_inbox_item(
            self._db,
            household_id=self._household_id,
            item_id=item_id,
            fingerprint=fingerprint,
            level=level,
            kind=kind,
            notify_tag=tag,
            error_code=error_code,
            now=now,
        )
        return await self.dispatch_inbox_item(
            item,
            category=category,
            title=title,
            body=body,
            now=now,
            urgency=urgency,
            provider_link=provider_link,
            next_cutoff_at=next_cutoff_at,
        )
