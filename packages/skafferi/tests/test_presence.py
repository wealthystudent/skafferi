# SPDX-License-Identifier: Apache-2.0

"""Unit tests for skafferi.presence (Spec 03 §2)."""

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from skafferi.identity.ids import HouseholdId
from skafferi.presence import (
    MAX_HOME_FACTOR,
    MIN_HOME_FACTOR,
    CalendarEventInput,
    MemberPresence,
    PresenceCalendar,
    PresenceSlotRecord,
    baseline_portions,
    is_cycle_skipped,
    is_special_event_order,
    project_calendar_event_days,
    resolve_slot,
    should_preserve_affects_dinner,
)

_T0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
_T1 = datetime(2026, 2, 1, 0, 0, tzinfo=UTC)
_OSLO = ZoneInfo("Europe/Oslo")


def _members() -> tuple[MemberPresence, ...]:
    return (
        MemberPresence("a1", "adult", 1.0, _T0),
        MemberPresence("a2", "adult", 1.0, _T0),
        MemberPresence("c1", "child", 0.5, _T0),
        MemberPresence("c2", "child", 0.5, _T0),
    )


def test_stated_beats_calendar_beats_default() -> None:
    d = date(2026, 3, 10)
    cal_slot = PresenceSlotRecord(
        slot_date=d,
        dinner_needed=True,
        adults_home=2,
        kids_home=2,
        max_prep_minutes=20,
        occasion="time_squeezed",
        source="calendar",
        effective_from=_T0,
    )
    stated_slot = PresenceSlotRecord(
        slot_date=d,
        dinner_needed=False,
        adults_home=0,
        kids_home=0,
        occasion="away",
        source="stated",
        effective_from=_T0,
    )
    members = _members()
    resolved_default = resolve_slot(d, (), members, at=_T1)
    assert resolved_default.source == "default"
    assert resolved_default.dinner_needed is True
    assert resolved_default.home_factor == 1.0

    resolved_cal = resolve_slot(d, (cal_slot,), members, at=_T1)
    assert resolved_cal.source == "calendar"
    assert resolved_cal.max_prep_minutes == 20
    assert resolved_cal.occasion == "time_squeezed"

    resolved_stated = resolve_slot(d, (cal_slot, stated_slot), members, at=_T1)
    assert resolved_stated.source == "stated"
    assert resolved_stated.occasion == "away"
    assert resolved_stated.dinner_needed is False
    assert resolved_stated.home_factor == 0.0
    assert resolved_stated.reason is not None
    assert resolved_stated.reason.code == "presence.away_clock_paused"


def test_home_factor_scaling_and_clamping() -> None:
    members = _members()
    assert baseline_portions(members, at=_T1) == pytest.approx(3.0)

    d = date(2026, 3, 11)
    covered = PresenceSlotRecord(
        slot_date=d,
        dinner_needed=False,
        adults_home=2,
        kids_home=2,
        occasion="covered",
        source="stated",
        effective_from=_T0,
    )
    res_cov = resolve_slot(d, (covered,), members, at=_T1)
    assert res_cov.home_factor == 1.0
    assert res_cov.dinner_needed is False
    assert res_cov.reason is not None
    assert res_cov.reason.code == "presence.covered_no_dinner"

    guests = PresenceSlotRecord(
        slot_date=d,
        dinner_needed=True,
        adults_home=10,
        kids_home=10,
        occasion="guests",
        source="stated",
        effective_from=_T0,
    )
    res_g = resolve_slot(d, (guests,), members, at=_T1)
    assert res_g.home_factor == MAX_HOME_FACTOR
    assert res_g.reason is not None
    assert res_g.reason.code == "presence.guest_headcount_scaled"

    assert MIN_HOME_FACTOR == 0.25
    cal = PresenceCalendar(
        (
            PresenceSlotRecord(
                slot_date=date(2026, 3, 12),
                dinner_needed=True,
                adults_home=4,
                kids_home=2,
                occasion="guests",
                source="stated",
                effective_from=_T0,
            ),
        ),
        members,
        at=_T1,
    )
    # 5.0 / 3.0 = 1.666...
    assert cal.resolve(date(2026, 3, 12)).home_factor == pytest.approx(5.0 / 3.0)


def test_forward_backward_partition_additivity() -> None:
    d0 = date(2026, 3, 1)
    d1 = date(2026, 3, 6)
    d2 = date(2026, 3, 15)
    slots = (
        PresenceSlotRecord(date(2026, 3, 3), False, 0, 0, "away", "stated", _T0),
        PresenceSlotRecord(date(2026, 3, 4), False, 0, 0, "away", "stated", _T0),
        PresenceSlotRecord(date(2026, 3, 10), True, 4, 2, "guests", "stated", _T0),
    )
    cal = PresenceCalendar(slots, _members(), at=_T1)
    assert cal.home_days_forward(d0, d2) == pytest.approx(
        cal.home_days_forward(d0, d1) + cal.home_days_forward(d1, d2)
    )
    assert cal.home_days_backward(d0, d2) == pytest.approx(
        cal.home_days_backward(d0, d1) + cal.home_days_backward(d1, d2)
    )
    with pytest.raises(ValueError, match="cur"):
        cal.home_days_backward(d2, d0)
    with pytest.raises(ValueError, match="end"):
        cal.home_days_forward(d2, d0)
    # Away days pause the clock (0.0); 14 days = 11 normal + 2 away + 1 guest day (5/3)
    expected = 11.0 + (5.0 / 3.0)
    assert cal.home_days_backward(d0, d2) == pytest.approx(expected)


def test_cycle_skip_and_special_event_detection() -> None:
    slots = (
        PresenceSlotRecord(date(2026, 4, 1), False, 0, 0, "away", "stated", _T0),
        PresenceSlotRecord(date(2026, 4, 2), False, 0, 0, "away", "stated", _T0),
        PresenceSlotRecord(date(2026, 4, 3), False, 0, 0, "covered", "stated", _T0),
        PresenceSlotRecord(date(2026, 4, 10), True, 2, 2, "event", "stated", _T0),
    )
    cal = PresenceCalendar(slots, _members(), at=_T1)
    skipped, skip_reason = is_cycle_skipped(cal, date(2026, 4, 1), date(2026, 4, 4))
    assert skipped is True
    assert skip_reason is not None
    assert skip_reason.code == "presence.cycle_skipped"
    not_skipped, _ = is_cycle_skipped(cal, date(2026, 4, 1), date(2026, 4, 5))
    assert not_skipped is False
    # 2026-04-10 has occasion='event' within [slot_date - 2d, slot_date]
    ev_flag, ev_reason = is_special_event_order(date(2026, 4, 8), slots, at=_T1)
    assert ev_flag is True
    assert ev_reason is not None
    assert ev_reason.code == "presence.special_event_excluded"
    no_ev_flag, _ = is_special_event_order(date(2026, 4, 15), slots, at=_T1)
    assert no_ev_flag is False


def test_project_calendar_event_all_day_exclusive_and_max_prep_none() -> None:
    hh = HouseholdId("hh_test")
    ev = CalendarEventInput(
        household_id=hh,
        uid="ev-1",
        starts_at=datetime(2026, 5, 1, 0, 0, tzinfo=_OSLO),
        ends_at=datetime(2026, 5, 4, 0, 0, tzinfo=_OSLO),
        all_day=True,
        classification="time_squeezed",
        classified_by="rule",
        affects_dinner=True,
        max_prep_minutes=15,
    )
    projected = project_calendar_event_days(ev, _OSLO)
    assert [d for d, _ in projected] == [
        date(2026, 5, 1),
        date(2026, 5, 2),
        date(2026, 5, 3),
    ]
    assert all(prep is None for _, prep in projected)

    timed_midnight = CalendarEventInput(
        household_id=hh,
        uid="ev-2",
        starts_at=datetime(2026, 5, 10, 18, 0, tzinfo=_OSLO),
        ends_at=datetime(2026, 5, 11, 0, 0, tzinfo=_OSLO),
        all_day=False,
        classification="time_squeezed",
        classified_by="model",
        affects_dinner=True,
        max_prep_minutes=20,
    )
    proj_timed = project_calendar_event_days(timed_midnight, _OSLO)
    assert proj_timed == ((date(2026, 5, 10), 20),)


def test_should_preserve_affects_dinner() -> None:
    assert (
        should_preserve_affects_dinner(
            existing_affects_dinner=True,
            existing_classified_by="human",
            existing_summary_sha256="abc",
            incoming_summary_sha256="def",
        )
        is True
    )
    assert (
        should_preserve_affects_dinner(
            existing_affects_dinner=True,
            existing_classified_by="model",
            existing_summary_sha256="abc",
            incoming_summary_sha256="abc",
        )
        is True
    )
    assert (
        should_preserve_affects_dinner(
            existing_affects_dinner=True,
            existing_classified_by="model",
            existing_summary_sha256="abc",
            incoming_summary_sha256="def",
        )
        is False
    )
