# SPDX-License-Identifier: Apache-2.0

"""Shared Notifier protocol and notification DTOs (Spec 01 §7.1)."""

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Literal, Protocol, runtime_checkable

from skafferi.transport.policy import BudgetQuota

NOTIFY_TAG_RE: Final = re.compile(r"^skafferi-[a-z0-9-]{1,64}$")
MAX_NOTIFY_TITLE_LEN: Final[int] = 80
MAX_NOTIFY_BODY_LEN: Final[int] = 480
NOTIFY_DEFAULT_QUOTA: Final = BudgetQuota(per_minute=10, per_hour=60, per_day=200)

NotifyUrgency = Literal["normal", "time_sensitive"]


class NotificationCategory(StrEnum):
    ERROR = "error"
    DEADLINE = "deadline"
    BUDGET = "budget"
    QUESTION = "question"
    DINNER = "dinner"
    THAW = "thaw"
    LEARNED = "learned"
    SOLD_OUT = "sold_out"
    CART = "cart"


@dataclass(frozen=True, slots=True)
class Notification:
    """Self-contained notification payload emitted by NotifyGate."""

    tag: str
    fingerprint: str
    category: NotificationCategory
    title: str
    body: str
    link: str | None = None
    urgency: NotifyUrgency = "normal"

    def __post_init__(self) -> None:
        if not NOTIFY_TAG_RE.fullmatch(self.tag):
            raise ValueError(f"Invalid Notification.tag: {self.tag!r}")
        if not self.fingerprint or len(self.fingerprint) > 128:
            raise ValueError("Notification.fingerprint must be 1..128 chars")
        if len(self.title) > MAX_NOTIFY_TITLE_LEN:
            object.__setattr__(self, "title", self.title[:MAX_NOTIFY_TITLE_LEN])
        if len(self.body) > MAX_NOTIFY_BODY_LEN:
            object.__setattr__(self, "body", self.body[:MAX_NOTIFY_BODY_LEN])


@dataclass(frozen=True, slots=True)
class NotifyResult:
    """Outcome of a single Notifier.send() attempt (never raises on delivery failure)."""

    delivered: bool
    error_code: str | None = None


@runtime_checkable
class Notifier(Protocol):
    """Pluggable push notification adapter (ha | webhook | none)."""

    @property
    def name(self) -> str: ...
    @property
    def supports_replace(self) -> bool: ...
    async def send(self, notification: Notification, /) -> NotifyResult: ...
    async def aclose(self) -> None: ...
