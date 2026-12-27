# SPDX-License-Identifier: Apache-2.0

"""PresenceService: calendar sync state machine, classification, absence, and event headcount."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from skafferi.calendar.models import CalendarSource, CalendarUnavailable
from skafferi.config.model import CalendarConfig
from skafferi.identity.ids import HouseholdId
from skafferi.presence.calendar import ClassifiedBy, EventClassification, TimeWindow
from skafferi.presence.clock import SPECIAL_EVENT_WINDOW_DAYS, project_calendar_event_days
from skafferi.presence.models import CalendarEventInput, Occasion
from skafferi.services.cycles import stamp_special_event_orders
from skafferi.services.guards import ServiceError, ServiceGuards
from skafferi.store.db import Database
from skafferi.store.domain_repo import (
    classify_calendar_event,
    close_presence_slot,
    list_active_calendar_events,
    list_active_members,
    list_active_presence_slots,
    upsert_calendar_events,
    upsert_presence_slot,
)
from skafferi.store.poll_state import save_poll_state
from skafferi.transport.polling import PollingPhase, PollTaskState


@dataclass(frozen=True, slots=True)
class CalendarSyncSummary:
    source_key: str
    complete: bool
    fetched_count: int
    upserted_count: int
    reset_count: int
    tombstoned_count: int
    slots_updated: int
    error_code: str | None = None


class PresenceService:
    """Coordinates CalendarSource sync, event classification, and effective-dated presence_slots."""

    def __init__(
        self,
        *,
        db: Database,
        guards: ServiceGuards,
        calendar: CalendarSource,
        calendar_config: CalendarConfig,
    ) -> None:
        self._db = db
        self._guards = guards
        self._calendar = calendar
        self._calendar_config = calendar_config

    @property
    def household_id(self) -> HouseholdId:
        return self._guards.household_id

    @property
    def timezone(self) -> ZoneInfo:
        return self._guards.timezone

    def _baseline_counts(self) -> tuple[int, int]:
        members = list_active_members(self._db, self.household_id)
        adults = sum(1 for m in members if m["role"] == "adult")
        kids = sum(1 for m in members if m["role"] == "child")
        if adults == 0 and kids == 0:
            return 2, 0
        return adults, kids

    def _max_headcount(self) -> int:
        adults, kids = self._baseline_counts()
        household_size = adults + kids
        return max(household_size * 2, 12)

    def _window(self, on: date) -> TimeWindow:
        local_start = datetime.combine(on, time(0, 0), tzinfo=self.timezone)
        local_end = local_start + timedelta(days=self._calendar_config.window_days)
        return TimeWindow(start=local_start.astimezone(UTC), end=local_end.astimezone(UTC))

    def _recompute_calendar_presence(
        self,
        *,
        window: TimeWindow,
        now: datetime,
    ) -> int:
        events = list_active_calendar_events(
            self._db,
            household_id=self.household_id,
            source_key=self._calendar.source_key,
            window=window,
        )
        base_adults, base_kids = self._baseline_counts()
        by_day: dict[
            date, list[tuple[EventClassification, int, int, int | None, str, bool | None, float]]
        ] = {}

        seen: set[tuple[str, datetime, datetime]] = set()
        for ev in events:
            if ev.classification is None:
                continue
            # One dinner invitation often sits in both partners' calendars.
            same_event = (ev.summary_sha256, ev.starts_at, ev.ends_at)
            if same_event in seen:
                continue
            seen.add(same_event)
            ev_input = CalendarEventInput(
                household_id=self.household_id,
                uid=ev.uid,
                starts_at=ev.starts_at,
                ends_at=ev.ends_at,
                all_day=ev.all_day,
                classification=ev.classification.value,
                classified_by=ev.classified_by.value if ev.classified_by is not None else None,
                affects_dinner=ev.affects_dinner,
                guests_adults=ev.guests_adults,
                guests_children=ev.guests_children,
                summary_sha256=ev.summary_sha256,
            )
            for proj_day, proj_prep in project_calendar_event_days(ev_input, self.timezone):
                # Spec 03 §2.1: non-away all-day event MUST produce max_prep_minutes = None.
                max_prep: int | None = proj_prep
                if ev.classification is EventClassification.TIME_SQUEEZED and not ev.all_day:
                    max_prep = proj_prep if proj_prep is not None else 25
                if ev.max_prep_minutes is not None:
                    max_prep = ev.max_prep_minutes
                by_day.setdefault(proj_day, []).append(
                    (
                        ev.classification,
                        ev.guests_adults - ev.missing_adults,
                        ev.guests_children - ev.missing_children,
                        max_prep,
                        ev.uid,
                        ev.dinner_needed,
                        1.0 if ev.classified_by is ClassifiedBy.HUMAN else 0.8,
                    )
                )

        updated = 0
        priority: dict[EventClassification, int] = {
            EventClassification.AWAY: 6,
            EventClassification.COVERED: 5,
            EventClassification.EATING_OUT: 4,
            EventClassification.GUESTS: 3,
            EventClassification.EVENT: 2,
            EventClassification.TIME_SQUEEZED: 1,
            EventClassification.NORMAL: 0,
        }
        for day, entries in sorted(by_day.items()):
            entries.sort(key=lambda item: priority[item[0]], reverse=True)
            top_cls = entries[0][0]
            # A day can hold several events: every guest counts and the tightest limit applies.
            g_adults = sum(e[1] for e in entries)
            g_kids = sum(e[2] for e in entries)
            max_prep = min((e[3] for e in entries if e[3] is not None), default=None)
            dinner_needed = top_cls not in (
                EventClassification.AWAY,
                EventClassification.COVERED,
                EventClassification.EATING_OUT,
            )
            if entries[0][5] is not None:
                dinner_needed = entries[0][5]
            # One event somebody confirmed is enough to know that nobody eats at home.
            confidence = max(
                e[6]
                for e in entries
                if e is entries[0]
                or (
                    not dinner_needed
                    and e[5] is not True
                    and e[0]
                    in (
                        EventClassification.AWAY,
                        EventClassification.COVERED,
                        EventClassification.EATING_OUT,
                    )
                )
            )
            adults_home = (
                0 if top_cls is EventClassification.AWAY else max(0, base_adults + g_adults)
            )
            kids_home = 0 if top_cls is EventClassification.AWAY else max(0, base_kids + g_kids)
            upsert_presence_slot(
                self._db,
                household_id=self.household_id,
                slot_date=day,
                dinner_needed=dinner_needed,
                adults_home=adults_home,
                kids_home=kids_home,
                max_prep_minutes=max_prep,
                occasion=top_cls.value,
                confidence=confidence,
                evidence=[e[4] for e in entries],
                source="calendar",
                now=now,
            )
            updated += 1
        # Close obsolete calendar-sourced presence_slots within the synced window whose days
        # no longer have any active classified calendar event (never touching source='stated').
        window_start_day = window.start.astimezone(self.timezone).date()
        window_end_day = window.end.astimezone(self.timezone).date()
        existing_slots = list_active_presence_slots(
            self._db,
            household_id=self.household_id,
            start_on=window_start_day,
            end_on=window_end_day,
        )
        for slot in existing_slots:
            if slot["source"] != "calendar":
                continue
            slot_day = date.fromisoformat(str(slot["slot_date"]))
            if slot_day not in by_day:
                close_presence_slot(
                    self._db,
                    household_id=self.household_id,
                    slot_date=slot_day,
                    source="calendar",
                    now=now,
                )
                updated += 1
        self._stamp_orders(window_start_day, window_end_day, now=now)
        return updated

    def _stamp_orders(self, start_on: date, end_on: date, *, now: datetime) -> None:
        """Orders delivered just before a party do not count towards the usual rhythm."""
        stamp_special_event_orders(
            self._db,
            household_id=self.household_id,
            start_on=start_on - timedelta(days=SPECIAL_EVENT_WINDOW_DAYS),
            end_on=end_on,
            now=now,
        )

    async def sync_calendar(
        self,
        *,
        actor: Literal["mcp", "scheduler", "cli", "system"] = "scheduler",
        scope: str | None = None,
    ) -> CalendarSyncSummary:
        """Fetch calendar window and apply Spec 01 §6.4 state machine under turn lock."""

        async def _run(now: datetime, on: date, _limits: object) -> CalendarSyncSummary:
            window = self._window(on)
            try:
                fetched = await self._calendar.fetch(window)
            except CalendarUnavailable as exc:
                save_poll_state(
                    self._db,
                    household_id=self.household_id,
                    task_key="calendar",
                    ok=False,
                    now=now,
                    state=PollTaskState(phase=PollingPhase.PLANNING_OPEN, last_run_at=now),
                    error_code=exc.code,
                )
                return CalendarSyncSummary(
                    source_key=self._calendar.source_key,
                    complete=False,
                    fetched_count=0,
                    upserted_count=0,
                    reset_count=0,
                    tombstoned_count=0,
                    slots_updated=0,
                    error_code=exc.code,
                )

            upserted, reset_cnt, tombstoned = upsert_calendar_events(
                self._db,
                household_id=self.household_id,
                source_key=self._calendar.source_key,
                events=fetched.events,
                window=window,
                complete=fetched.complete,
                now=now,
            )
            slots_updated = self._recompute_calendar_presence(window=window, now=now)
            unknown_tzids = int(getattr(self._calendar, "last_unknown_tzid_count", 0))
            save_poll_state(
                self._db,
                household_id=self.household_id,
                task_key="calendar",
                ok=True,
                now=now,
                state=PollTaskState(
                    phase=PollingPhase.PLANNING_OPEN,
                    last_run_at=now,
                    extra={"calendar.unknown_tzid": unknown_tzids},
                ),
            )
            return CalendarSyncSummary(
                source_key=self._calendar.source_key,
                complete=fetched.complete,
                fetched_count=len(fetched.events),
                upserted_count=upserted,
                reset_count=reset_cnt,
                tombstoned_count=tombstoned,
                slots_updated=slots_updated,
            )

        return await self._guards.run_mutating(
            actor=actor,
            scope=scope,
            tool_or_job="sync_calendar",
            handler=_run,
            allow_when_kill_switched=True,
        )

    async def set_absence(
        self,
        *,
        start_on: date,
        end_on: date,
        kind: Literal["away", "covered", "normal"],
        actor: Literal["mcp", "scheduler", "cli", "system"] = "mcp",
        scope: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        """Record stated absence or covered days in presence_slots (always overrides calendar).

        `kind="normal"` takes an absence back: the household is home on those days after all.
        """
        if end_on < start_on:
            raise ServiceError("presence.invalid_range", "end_on must be >= start_on")
        if (end_on - start_on).days > 90:
            raise ServiceError("presence.range_too_large", "Absence range cannot exceed 90 days")

        async def _run(now: datetime, _on: date, _limits: object) -> dict[str, object]:
            base_adults, base_kids = self._baseline_counts()
            days_written: list[str] = []
            cur = start_on
            while cur <= end_on:
                upsert_presence_slot(
                    self._db,
                    household_id=self.household_id,
                    slot_date=cur,
                    dinner_needed=kind == "normal",
                    adults_home=0 if kind == "away" else base_adults,
                    kids_home=0 if kind == "away" else base_kids,
                    max_prep_minutes=None,
                    occasion=kind,
                    confidence=1.0,
                    evidence=[f"stated:{kind}"],
                    source="stated",
                    now=now,
                )
                days_written.append(cur.isoformat())
                cur += timedelta(days=1)
            self._stamp_orders(start_on, end_on, now=now)
            return {"kind": kind, "days": days_written, "count": len(days_written)}

        return await self._guards.run_mutating(
            actor=actor,
            scope=scope,
            tool_or_job="set_absence",
            handler=_run,
            args_for_hash={
                "start_on": start_on.isoformat(),
                "end_on": end_on.isoformat(),
                "kind": kind,
            },
            idempotency_key=idempotency_key,
        )

    async def mark_event(
        self,
        *,
        slot_date: date,
        occasion: Occasion,
        adults_home: int | None = None,
        kids_home: int | None = None,
        max_prep_minutes: int | None = None,
        dinner_needed: bool | None = None,
        calendar_uid: str | None = None,
        classified_by: ClassifiedBy = ClassifiedBy.MODEL,
        actor: Literal["mcp", "scheduler", "cli", "system"] = "mcp",
        scope: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        """Classify a calendar event and/or mark a stated presence_slot with headcount bounds."""
        base_adults, base_kids = self._baseline_counts() if occasion != "away" else (0, 0)
        resolved_adults = base_adults if adults_home is None else adults_home
        resolved_kids = base_kids if kids_home is None else kids_home
        max_headcount = self._max_headcount()
        if (
            resolved_adults < 0
            or resolved_kids < 0
            or (resolved_adults + resolved_kids) > max_headcount
        ):
            raise ServiceError(
                "presence.headcount_out_of_bounds",
                f"Total headcount must be in [0, {max_headcount}]",
                details={"max_headcount": max_headcount},
            )
        if max_prep_minutes is not None and max_prep_minutes < 0:
            raise ServiceError("presence.invalid_prep_minutes", "max_prep_minutes must be >= 0")

        async def _run(now: datetime, on: date, _limits: object) -> dict[str, object]:
            needed = (
                dinner_needed
                if dinner_needed is not None
                else occasion not in ("away", "covered", "eating_out")
            )
            classified = False
            if calendar_uid:
                classified = classify_calendar_event(
                    self._db,
                    household_id=self.household_id,
                    uid=calendar_uid,
                    classification=EventClassification(occasion),
                    classified_by=classified_by,
                    affects_dinner=occasion != "normal",
                    guests_adults=max(0, resolved_adults - base_adults),
                    guests_children=max(0, resolved_kids - base_kids),
                    confidence=1.0 if classified_by is ClassifiedBy.HUMAN else 0.85,
                    now=now,
                    max_prep_minutes=max_prep_minutes,
                    dinner_needed=dinner_needed,
                    missing_adults=max(0, base_adults - resolved_adults),
                    missing_children=max(0, base_kids - resolved_kids),
                )
                if classified:
                    # A trip spans several evenings; mark all of them now, not at the next sync.
                    self._recompute_calendar_presence(window=self._window(on), now=now)
            source: Literal["calendar", "stated"] = (
                # What came from an event goes away with the event, whoever classified it.
                "calendar" if classified else "stated"
            )
            combined = (
                next(
                    (
                        s
                        for s in self.get_slots_range(slot_date, slot_date)
                        if s["source"] == "calendar"
                    ),
                    None,
                )
                if classified
                else None
            )
            if combined is not None:
                # Other events on the same day already count towards this slot.
                return {
                    "slot_date": slot_date.isoformat(),
                    "occasion": combined["occasion"],
                    "adults_home": combined["adults_home"],
                    "kids_home": combined["kids_home"],
                    "dinner_needed": bool(combined["dinner_needed"]),
                    "calendar_classified": True,
                }
            upsert_presence_slot(
                self._db,
                household_id=self.household_id,
                slot_date=slot_date,
                dinner_needed=needed,
                adults_home=resolved_adults,
                kids_home=resolved_kids,
                max_prep_minutes=max_prep_minutes,
                occasion=occasion,
                confidence=1.0 if classified_by is ClassifiedBy.HUMAN else 0.85,
                evidence=[f"event:{calendar_uid or occasion}"],
                source=source,
                now=now,
            )
            self._stamp_orders(slot_date, slot_date, now=now)
            return {
                "slot_date": slot_date.isoformat(),
                "occasion": occasion,
                "adults_home": resolved_adults,
                "kids_home": resolved_kids,
                "dinner_needed": needed,
                "calendar_classified": classified,
            }

        return await self._guards.run_mutating(
            actor=actor,
            scope=scope,
            tool_or_job="mark_event",
            handler=_run,
            args_for_hash={
                "slot_date": slot_date.isoformat(),
                "occasion": occasion,
                "adults_home": resolved_adults,
                "kids_home": resolved_kids,
                "calendar_uid": calendar_uid,
                "max_prep_minutes": max_prep_minutes,
                "dinner_needed": dinner_needed,
            },
            idempotency_key=idempotency_key,
        )

    def get_slots_range(self, start_on: date, end_on: date) -> tuple[dict[str, object], ...]:
        return list_active_presence_slots(
            self._db,
            household_id=self.household_id,
            start_on=start_on,
            end_on=end_on,
        )
