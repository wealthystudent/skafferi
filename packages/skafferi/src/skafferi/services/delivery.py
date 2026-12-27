# SPDX-License-Identifier: Apache-2.0

"""Which delivery automation should prepare for next, and by when."""

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Final

from skafferi.identity.ids import HouseholdId, StoreKey
from skafferi.presence import PresenceCalendar
from skafferi.services.cycles import (
    MAX_HORIZON_DAYS,
    CycleWindow,
    covered_until,
    default_horizon_days,
    is_window_skipped,
    list_weekly_orders,
    load_presence_calendar,
    next_cycle_to_feed,
    order_cadence_days,
    resolve_cycle_window,
    stated_delivery,
)
from skafferi.services.stock_check import pick_slot_cutoff_from_cached
from skafferi.store.db import Database
from skafferi.store.domain_repo import get_active_schedule_override
from skafferi.store.poll_state import load_poll_record


@dataclass(frozen=True, slots=True)
class DeliveryTarget:
    """The cycle to fill, plus the delivery day and cutoff once the store offers one."""

    cycle: CycleWindow
    delivery_on: date | None
    cutoff_at: datetime | None
    # Nobody eats from this cart, so automation leaves it alone.
    skipped: bool = False


def _cached_slots(db: Database, household_id: HouseholdId, store_key: StoreKey) -> list[object]:
    record = load_poll_record(db, household_id, f"slots:{store_key}")
    if record is None:
        return []
    try:
        detail = json.loads(record.detail_json)
    except ValueError:
        return []
    raw = detail.get("slots") if isinstance(detail, dict) else None
    return list(raw) if isinstance(raw, list) else []


def _slot_days(raw_slots: list[object]) -> list[tuple[date, bool]]:
    out: list[tuple[date, bool]] = []
    for s in raw_slots:
        if not isinstance(s, dict):
            continue
        try:
            out.append(
                (date.fromisoformat(str(s.get("delivery_date"))), bool(s.get("is_selected")))
            )
        except ValueError:
            continue
    return out


def _next_order_due_on(
    db: Database, *, household_id: HouseholdId, store_key: StoreKey, on: date
) -> date:
    """The day the household would normally get its next main delivery (today when overdue)."""
    delivered = [
        (o.delivery_on, o)
        for o in list_weekly_orders(
            db,
            household_id=household_id,
            store_key=store_key,
            since=on - timedelta(days=2 * MAX_HORIZON_DAYS),
        )
        if o.delivery_on is not None
    ]
    if not delivered:
        return on
    delivered_on, last = max(delivered, key=lambda d: d[0])
    # A cart for ten days, or for the rest of the week, lasts exactly that long.
    until = covered_until(db, last, household_id=household_id, store_key=store_key)
    if until is not None and until > delivered_on:
        return max(on, until)
    cadence = order_cadence_days(db, household_id=household_id, store_key=store_key, on=on)
    return max(on, delivered_on + timedelta(days=max(1, round(cadence))))


def resolve_delivery_target(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    on: date,
    now: datetime,
) -> DeliveryTarget:
    """Pick the next delivery to prepare.

    A schedule override or a slot the household picked decides. Otherwise the delivery follows
    the planned cycle, or the usual rhythm, and never lands on a day nobody is home.
    """
    raw_slots = _cached_slots(db, household_id, store_key)
    open_days = sorted(
        {
            (day, selected)
            for day, selected in _slot_days(raw_slots)
            if day >= on
            and pick_slot_cutoff_from_cached(raw_slots, now=now, target_delivery_on=day) is not None
        }
    )
    override = get_active_schedule_override(db, household_id, on=on)
    window = resolve_cycle_window(
        db, household_id=household_id, store_key=store_key, on=on, override=override
    )
    calendar = load_presence_calendar(
        db,
        household_id=household_id,
        start_on=on - timedelta(days=MAX_HORIZON_DAYS),
        end_on=on + timedelta(days=3 * MAX_HORIZON_DAYS),
        now=now,
    )
    pending = window.planned and not window.ordered
    selected_on = next((day for day, selected in open_days if selected), None)

    if override is not None:
        delivery_on = next(
            (day for day, _sel in open_days if day == override.target_delivery_on), None
        )
    elif selected_on is not None:
        delivery_on = selected_on
    else:
        stated_on = (
            stated_delivery(
                db, household_id=household_id, store_key=store_key, cycle_id=window.cycle_id
            )
            if pending
            else None
        )
        is_stated = stated_on is not None and on <= stated_on < window.end_on
        # A cycle that has already started is only urgent when the usual rhythm says so too.
        wanted_on = (
            stated_on
            if stated_on is not None and is_stated
            else window.anchor_on
            if pending and window.anchor_on > on
            else _next_order_due_on(db, household_id=household_id, store_key=store_key, on=on)
        )
        delivery_on = _closest_delivery(
            [day for day, _sel in open_days],
            wanted_on,
            calendar,
            on=on,
            may_be_early=pending and not is_stated,
        )

    following = (
        next_cycle_to_feed(
            db,
            household_id=household_id,
            store_key=store_key,
            window=window,
            delivery_on=delivery_on,
            calendar=calendar,
            on=on,
            now=now,
        )
        if pending and delivery_on is not None and override is None
        else None
    )
    if following is not None:
        cycle = following
    elif pending and (delivery_on is None or delivery_on < window.end_on):
        cycle = window
    elif delivery_on is not None and (
        later := resolve_cycle_window(
            db, household_id=household_id, store_key=store_key, on=delivery_on, override=None
        )
    ).is_waiting_for(delivery_on):
        # The dinners planned for around that day are what this delivery is for.
        cycle = later
    else:
        cycle = CycleWindow(
            delivery_on or on,
            default_horizon_days(db, household_id=household_id, store_key=store_key, on=on),
        )
    return DeliveryTarget(
        cycle=cycle,
        delivery_on=delivery_on,
        cutoff_at=(
            pick_slot_cutoff_from_cached(raw_slots, now=now, target_delivery_on=delivery_on)
            if delivery_on is not None
            else None
        ),
        skipped=is_window_skipped(calendar, cycle, on=on),
    )


# A day this close with no slots is sold out, not too far ahead to be open yet.
_SLOTS_OPEN_DAYS: Final[int] = 2


def _closest_delivery(
    open_days: list[date],
    wanted_on: date,
    calendar: PresenceCalendar,
    *,
    on: date,
    may_be_early: bool,
) -> date | None:
    """The wanted day, else the day before it for planned dinners, else the first one after.

    None while the store has not opened slots that far ahead.
    """
    if not open_days:
        return None
    if open_days[-1] < wanted_on and (wanted_on - on).days > _SLOTS_OPEN_DAYS:
        return None
    home = [day for day in open_days if calendar.resolve(day).occasion not in ("away", "covered")]
    if wanted_on in home:
        return wanted_on
    if may_be_early and wanted_on - timedelta(days=1) in home:
        return wanted_on - timedelta(days=1)
    return next((day for day in home if day > wanted_on), None)
