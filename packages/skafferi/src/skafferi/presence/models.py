# SPDX-License-Identifier: Apache-2.0

"""Pure domain models for presence slots, members, and calendar projections."""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

from skafferi.identity.ids import HouseholdId
from skafferi.identity.reason import Reason

Occasion = Literal[
    "normal",
    "eating_out",
    "guests",
    "time_squeezed",
    "away",
    "covered",
    "event",
]
SlotSource = Literal["calendar", "stated"]
MemberRole = Literal["adult", "child", "guest"]


@dataclass(frozen=True, slots=True)
class MemberPresence:
    """Effective-dated household member record used for baseline and headcount scaling."""

    member_id: str
    role: MemberRole
    portion_factor: float
    effective_from: datetime
    effective_until: datetime | None = None

    def __post_init__(self) -> None:
        if self.portion_factor <= 0.0:
            raise ValueError(f"portion_factor must be > 0.0, got {self.portion_factor}")
        if self.effective_from.tzinfo is None or self.effective_from.utcoffset() is None:
            raise ValueError("effective_from must be timezone-aware")
        if self.effective_until is not None and (
            self.effective_until.tzinfo is None or self.effective_until.utcoffset() is None
        ):
            raise ValueError("effective_until must be timezone-aware")


@dataclass(frozen=True, slots=True)
class PresenceSlotRecord:
    """Effective-dated presence slot row matching the presence_slots schema."""

    slot_date: date
    dinner_needed: bool
    adults_home: int
    kids_home: int
    occasion: Occasion
    source: SlotSource
    effective_from: datetime
    effective_until: datetime | None = None
    max_prep_minutes: int | None = None
    confidence: float = 1.0
    explicit_home_factor: float | None = None

    def __post_init__(self) -> None:
        if self.adults_home < 0 or self.kids_home < 0:
            raise ValueError("adults_home and kids_home must be >= 0")
        if self.max_prep_minutes is not None and self.max_prep_minutes < 0:
            raise ValueError("max_prep_minutes must be >= 0")
        if not (0.0 <= self.confidence <= 1.0):
            raise ValueError("confidence must be in [0.0, 1.0]")
        if self.explicit_home_factor is not None and self.explicit_home_factor < 0.0:
            raise ValueError("explicit_home_factor must be >= 0.0")
        if self.effective_from.tzinfo is None or self.effective_from.utcoffset() is None:
            raise ValueError("effective_from must be timezone-aware")
        if self.effective_until is not None and (
            self.effective_until.tzinfo is None or self.effective_until.utcoffset() is None
        ):
            raise ValueError("effective_until must be timezone-aware")


@dataclass(frozen=True, slots=True)
class ResolvedSlot:
    """Resolved presence state for one calendar day after stated > calendar precedence."""

    slot_date: date
    dinner_needed: bool
    adults_home: int
    kids_home: int
    max_prep_minutes: int | None
    occasion: Occasion
    confidence: float
    source: SlotSource | Literal["default"]
    home_factor: float
    reason: Reason | None = None


@dataclass(frozen=True, slots=True)
class CalendarEventInput:
    """Normalized calendar event for local-day projection (Spec 03 §2.1)."""

    household_id: HouseholdId
    uid: str
    starts_at: datetime
    ends_at: datetime
    all_day: bool
    classification: Occasion | None = None
    classified_by: Literal["model", "human", "rule"] | None = None
    affects_dinner: bool = False
    guests_adults: int = 0
    guests_children: int = 0
    max_prep_minutes: int | None = None
    summary_sha256: str = ""
