# SPDX-License-Identifier: Apache-2.0

"""Home-days clock, stated > calendar precedence, cycle skips, and special events."""

from collections.abc import Sequence
from datetime import date, datetime, timedelta
from typing import Final, Literal
from zoneinfo import ZoneInfo

from skafferi.identity.reason import Reason
from skafferi.presence.models import (
    CalendarEventInput,
    MemberPresence,
    Occasion,
    PresenceSlotRecord,
    ResolvedSlot,
)

DEFAULT_ADULT_PORTION: Final[float] = 1.0
DEFAULT_CHILD_PORTION: Final[float] = 0.6
MIN_HOME_FACTOR: Final[float] = 0.25
MAX_HOME_FACTOR: Final[float] = 3.0
SPECIAL_EVENT_WINDOW_DAYS: Final[int] = 2
_NEXT_DINNER_HOUR: Final[int] = 12


def is_effective_at(
    effective_from: datetime,
    effective_until: datetime | None,
    at: datetime,
) -> bool:
    """Return True iff the effective-dated interval contains UTC instant `at`."""
    return effective_from <= at and (effective_until is None or effective_until > at)


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _active_members(members: Sequence[MemberPresence], at: datetime) -> list[MemberPresence]:
    return [m for m in members if is_effective_at(m.effective_from, m.effective_until, at)]


def baseline_portions(members: Sequence[MemberPresence], *, at: datetime) -> float:
    """Baseline non-guest portion sum B_home >= 1.0 at instant `at`."""
    active = _active_members(members, at)
    non_guest = [m for m in active if m.role != "guest"]
    if not non_guest:
        adults, kids = _default_counts(members, at=at)
        return max(1.0, adults * DEFAULT_ADULT_PORTION + kids * DEFAULT_CHILD_PORTION)
    return max(1.0, sum(m.portion_factor for m in non_guest))


def _avg_portion_factors(
    members: Sequence[MemberPresence],
    *,
    at: datetime,
) -> tuple[float, float]:
    active = _active_members(members, at)
    adults = [m.portion_factor for m in active if m.role == "adult"]
    children = [m.portion_factor for m in active if m.role == "child"]
    adult_pf = sum(adults) / len(adults) if adults else DEFAULT_ADULT_PORTION
    child_pf = sum(children) / len(children) if children else DEFAULT_CHILD_PORTION
    return adult_pf, child_pf


def _default_counts(members: Sequence[MemberPresence], *, at: datetime) -> tuple[int, int]:
    active = _active_members(members, at)
    adults = sum(1 for m in active if m.role == "adult")
    kids = sum(1 for m in active if m.role == "child")
    if adults == 0 and kids == 0:
        return 2, 0
    return adults, kids


def _compute_home_factor(
    occasion: Occasion,
    adults_home: int,
    kids_home: int,
    members: Sequence[MemberPresence],
    *,
    at: datetime,
    explicit_home_factor: float | None = None,
) -> tuple[float, Reason | None]:
    if occasion == "away":
        return 0.0, Reason("presence.away_clock_paused")
    if occasion in ("guests", "event"):
        if explicit_home_factor is not None:
            factor = _clamp(explicit_home_factor, MIN_HOME_FACTOR, MAX_HOME_FACTOR)
        else:
            b_home = baseline_portions(members, at=at)
            adult_pf, child_pf = _avg_portion_factors(members, at=at)
            present = adults_home * adult_pf + kids_home * child_pf
            factor = _clamp(present / b_home, MIN_HOME_FACTOR, MAX_HOME_FACTOR)
        return factor, Reason(
            "presence.guest_headcount_scaled",
            {"headcount": adults_home + kids_home},
        )
    if occasion == "covered":
        return 1.0, Reason("presence.covered_no_dinner")
    usual_adults, usual_kids = _default_counts(members, at=at)
    if (adults_home, kids_home) != (usual_adults, usual_kids):
        adult_pf, child_pf = _avg_portion_factors(members, at=at)
        present = adults_home * adult_pf + kids_home * child_pf
        baseline = baseline_portions(members, at=at)
        if present < baseline:
            # Part of the household is away, so the rest uses less.
            return _clamp(present / baseline, MIN_HOME_FACTOR, 1.0), Reason(
                "presence.partly_home", {"headcount": adults_home + kids_home}
            )
    return 1.0, None


def resolve_slot(
    day: date,
    slots: Sequence[PresenceSlotRecord],
    members: Sequence[MemberPresence],
    *,
    at: datetime,
) -> ResolvedSlot:
    """Resolve one day's presence with strict stated > calendar > default precedence."""
    active_stated: PresenceSlotRecord | None = None
    active_calendar: PresenceSlotRecord | None = None

    for slot in slots:
        if slot.slot_date != day:
            continue
        if not is_effective_at(slot.effective_from, slot.effective_until, at):
            continue
        if slot.source == "stated":
            if active_stated is None or slot.effective_from >= active_stated.effective_from:
                active_stated = slot
        elif active_calendar is None or slot.effective_from >= active_calendar.effective_from:
            active_calendar = slot

    chosen = active_stated if active_stated is not None else active_calendar
    if chosen is not None:
        factor, reason = _compute_home_factor(
            chosen.occasion,
            chosen.adults_home,
            chosen.kids_home,
            members,
            at=at,
            explicit_home_factor=chosen.explicit_home_factor,
        )
        return ResolvedSlot(
            slot_date=day,
            dinner_needed=chosen.dinner_needed,
            adults_home=chosen.adults_home,
            kids_home=chosen.kids_home,
            max_prep_minutes=chosen.max_prep_minutes,
            occasion=chosen.occasion,
            confidence=chosen.confidence,
            source=chosen.source,
            home_factor=factor,
            reason=reason,
        )

    adults, kids = _default_counts(members, at=at)
    return ResolvedSlot(
        slot_date=day,
        dinner_needed=True,
        adults_home=adults,
        kids_home=kids,
        max_prep_minutes=None,
        occasion="normal",
        confidence=1.0,
        source="default",
        home_factor=1.0,
        reason=None,
    )


class PresenceCalendar:
    """Immutable home-days clock over effective-dated presence slots and members."""

    def __init__(
        self,
        slots: Sequence[PresenceSlotRecord] = (),
        members: Sequence[MemberPresence] = (),
        *,
        at: datetime,
    ) -> None:
        if at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("at must be timezone-aware")
        self._at = at
        self._members = tuple(members)
        self._slots_by_date: dict[date, list[PresenceSlotRecord]] = {}
        for slot in slots:
            if is_effective_at(slot.effective_from, slot.effective_until, at):
                self._slots_by_date.setdefault(slot.slot_date, []).append(slot)
        self._default_counts = _default_counts(self._members, at=at)
        self._resolved_cache: dict[date, ResolvedSlot] = {}
        self._bwd_cache: dict[tuple[date, date], float] = {}

    @property
    def at(self) -> datetime:
        return self._at

    @property
    def members(self) -> tuple[MemberPresence, ...]:
        return self._members

    @property
    def revision(self) -> tuple[tuple[str, bool, int, int, str], ...]:
        """Comparable snapshot of every marked day."""
        return tuple(
            (
                day.isoformat(),
                (slot := self.resolve(day)).dinner_needed,
                slot.adults_home,
                slot.kids_home,
                slot.occasion,
            )
            for day in sorted(self._slots_by_date)
        )

    @property
    def baseline_portions(self) -> float:
        return baseline_portions(self._members, at=self._at)

    def resolve(self, day: date) -> ResolvedSlot:
        cached = self._resolved_cache.get(day)
        if cached is not None:
            return cached
        day_slots = self._slots_by_date.get(day, ())
        if not day_slots:
            adults, kids = self._default_counts
            resolved = ResolvedSlot(
                slot_date=day,
                dinner_needed=True,
                adults_home=adults,
                kids_home=kids,
                max_prep_minutes=None,
                occasion="normal",
                confidence=1.0,
                source="default",
                home_factor=1.0,
                reason=None,
            )
        else:
            resolved = resolve_slot(day, day_slots, self._members, at=self._at)
        self._resolved_cache[day] = resolved
        return resolved

    def home_factor(self, day: date) -> float:
        return self.resolve(day).home_factor

    def home_days_forward(self, start: date, end: date) -> float:
        """Forward coverage integral H_fwd(start, end) over [start, end)."""
        if end < start:
            raise ValueError(f"end ({end}) must be >= start ({start})")
        span = (end - start).days
        if span == 0:
            return 0.0
        if not self._slots_by_date:
            return float(span)
        return sum(self.home_factor(start + timedelta(days=k)) for k in range(span))

    def home_days_backward(self, prev: date, cur: date) -> float:
        """Backward elapsed integral H_bwd(prev, cur) over (prev, cur]."""
        if cur < prev:
            raise ValueError(f"cur ({cur}) must be >= prev ({prev})")
        span = (cur - prev).days
        if span == 0:
            return 0.0
        if not self._slots_by_date:
            return float(span)
        key = (prev, cur)
        cached = self._bwd_cache.get(key)
        if cached is not None:
            return cached
        val = sum(self.home_factor(prev + timedelta(days=k)) for k in range(1, span + 1))
        self._bwd_cache[key] = val
        return val

    def present_portions(self, day: date) -> float:
        """Portion sum P_present(day) for dinner scaling (Spec 03 §2.2, §5.3)."""
        slot = self.resolve(day)
        adult_pf, child_pf = _avg_portion_factors(self._members, at=self._at)
        return slot.adults_home * adult_pf + slot.kids_home * child_pf

    def dinner_portions(self, day: date, usual: float) -> float:
        """Scale the household's usual dinner portions to who is home on `day`.

        Extra guests never shrink a household that already cooks more than one portion each,
        and a half-empty table scales the usual amount down proportionally.
        """
        slot = self.resolve(day)
        if (slot.adults_home, slot.kids_home) == self._default_counts:
            return usual
        present = self.present_portions(day)
        baseline = self.baseline_portions
        if present >= baseline:
            return max(usual, present)
        return max(1.0, usual * present / baseline)


def is_cycle_skipped(
    calendar: PresenceCalendar,
    delivery_on: date,
    next_on: date,
) -> tuple[bool, Reason | None]:
    """True iff every day in [delivery_on, next_on) has an active away/covered non-dinner slot."""
    span = (next_on - delivery_on).days
    if span <= 0:
        return False, None
    for k in range(span):
        slot = calendar.resolve(delivery_on + timedelta(days=k))
        if slot.source == "default":
            return False, None
        if slot.dinner_needed or slot.occasion not in ("away", "covered"):
            return False, None
    return True, Reason("presence.cycle_skipped")


def is_special_event_order(
    occurred_on: date,
    slots: Sequence[PresenceSlotRecord],
    *,
    at: datetime,
) -> tuple[bool, Reason | None]:
    """True iff occurred_on falls in [slot_date - 2d, slot_date] of an active event slot."""
    for slot in slots:
        if slot.occasion != "event":
            continue
        if not is_effective_at(slot.effective_from, slot.effective_until, at):
            continue
        window_start = slot.slot_date - timedelta(days=SPECIAL_EVENT_WINDOW_DAYS)
        if window_start <= occurred_on <= slot.slot_date:
            return True, Reason("presence.special_event_excluded")
    return False, None


def project_calendar_event_days(
    event: CalendarEventInput,
    tz: ZoneInfo,
) -> tuple[tuple[date, int | None], ...]:
    """Project a calendar event to local dates with exclusive ends_at for all-day events.

    Non-away all-day events always produce max_prep_minutes = None (never 0).
    """
    local_start = event.starts_at.astimezone(tz)
    local_end = event.ends_at.astimezone(tz)
    if local_end <= local_start:
        return ()

    if event.all_day:
        start_day = local_start.date()
        end_day = local_end.date()
        if local_end.time().hour > 0 or local_end.time().minute > 0 or local_end.time().second > 0:
            end_day = end_day + timedelta(days=1)
        if end_day <= start_day:
            end_day = start_day + timedelta(days=1)
        span = (end_day - start_day).days
        prep = None
        return tuple((start_day + timedelta(days=k), prep) for k in range(span))

    start_day = local_start.date()
    end_day = local_end.date()
    if (
        local_end.hour == 0
        and local_end.minute == 0
        and local_end.second == 0
        and local_end.date() > start_day
    ):
        end_day = local_end.date() - timedelta(days=1)
    elif end_day > start_day and local_end.hour < _NEXT_DINNER_HOUR:
        # A party that ends after midnight, or a trip that ends in the morning, leaves the
        # last day free for dinner at home.
        end_day = end_day - timedelta(days=1)
    span = (end_day - start_day).days + 1
    return tuple((start_day + timedelta(days=k), event.max_prep_minutes) for k in range(span))


def should_preserve_affects_dinner(
    *,
    existing_affects_dinner: bool,
    existing_classified_by: Literal["model", "human", "rule"] | None,
    existing_summary_sha256: str,
    incoming_summary_sha256: str,
) -> bool:
    """True when calendar sync MUST keep affects_dinner=1 (Spec 03 §2.1)."""
    if not existing_affects_dinner:
        return False
    if existing_classified_by == "human":
        return True
    return existing_summary_sha256 == incoming_summary_sha256
