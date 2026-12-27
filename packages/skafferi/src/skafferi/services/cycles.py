# SPDX-License-Identifier: Apache-2.0

"""Which delivery cycle is active, how long it lasts, and which dinners it has to buy."""

import hashlib
import itertools
import json
import statistics
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Final, Literal, cast

from skafferi.clock import format_utc, order_time, parse_utc
from skafferi.identity.ids import HouseholdId, SkuId, StoreKey
from skafferi.meals.scaling import UNSEEN_CEILING
from skafferi.presence import PresenceCalendar, is_cycle_skipped
from skafferi.presence.clock import SPECIAL_EVENT_WINDOW_DAYS
from skafferi.presence.models import MemberPresence, MemberRole, Occasion, PresenceSlotRecord
from skafferi.store.db import Database
from skafferi.store.domain_repo import (
    StoredDinnerPlanRow,
    StoredRecipe,
    StoredScheduleOverride,
    get_active_schedule_override,
    get_latest_implicit_signal_by_anchor,
    list_active_members,
    list_active_presence_slots,
    list_dinner_plan_with_recipes_range,
    list_presence_slots_as_of,
)
from skafferi.store.sql import (
    SQL_CART_PROPOSAL_CYCLE_HORIZON,
    SQL_CART_PROPOSAL_LATEST_APPLIED,
    SQL_CART_PROPOSAL_SHARE_IN_ORDER,
    SQL_CART_PROPOSAL_STAPLES_OF_CYCLE,
    SQL_CART_WRITTEN_CYCLES_IN_WINDOW,
    SQL_DINNER_PLAN_CYCLES_IN_WINDOW,
    SQL_HOUSEHOLD_SETTING_AS_OF,
    SQL_HOUSEHOLD_SETTING_GET_ACTIVE,
    SQL_PURCHASE_EVENT_MAIN_ORDERS_FROM,
    SQL_PURCHASE_EVENT_SET_SPECIAL,
    SQL_PURCHASE_EVENT_STORE_ORDERS_IN_RANGE,
    SQL_PURCHASE_LINES_FOR_PURCHASES,
    SQL_PURCHASE_REMOVALS_FOR_PURCHASES,
)

SIGNAL_PROPOSAL_INPUTS: Final[str] = "proposal_inputs"
DEFAULT_HORIZON_DAYS: Final[int] = 7
MAX_HORIZON_DAYS: Final[int] = 21
# Cadences below this still plan by the week; a longer rhythm needs a longer cart.
_LONG_CADENCE_DAYS: Final[float] = 10.5
_MIN_CADENCE_GAPS: Final[int] = 4
# An order this much smaller than the usual big one is a top-up.
_TOP_UP_SHARE: Final[float] = 0.3
_ORDER_HISTORY_DAYS: Final[int] = 200
_FOLLOWED_LIST_SHARE: Final[float] = 0.9
EARLY_DELIVERY_DAYS: Final[int] = 3
# How long an unordered cycle stays current once a later one has been planned.
_MISSED_DELIVERY_GRACE_DAYS: Final[int] = 3

PlannedDinner = tuple[StoredDinnerPlanRow, StoredRecipe | None]


@dataclass(frozen=True, slots=True)
class CycleWindow:
    anchor_on: date
    horizon_days: int
    ordered: bool = False
    # Backed by planned dinners, a written cart or a schedule override, not just by today's date.
    planned: bool = False

    @property
    def cycle_id(self) -> str:
        return self.anchor_on.isoformat()

    @property
    def end_on(self) -> date:
        """First day the cycle no longer covers."""
        return self.anchor_on + timedelta(days=self.horizon_days)

    def covers(self, day: date) -> bool:
        return self.anchor_on <= day < self.end_on

    def is_waiting_for(self, delivery_on: date) -> bool:
        """Planned, not ordered, and starting soon enough for food that arrives on this day."""
        earliest = self.anchor_on - timedelta(days=EARLY_DELIVERY_DAYS)
        return self.planned and not self.ordered and earliest <= delivery_on < self.end_on


@dataclass(frozen=True, slots=True)
class MainOrder:
    purchase_id: int
    delivery_on: date | None
    ordered_at: datetime
    line_count: int = 0
    is_special: bool = False


def clamp_horizon(days: int) -> int:
    return max(1, min(days, MAX_HORIZON_DAYS))


def list_main_orders(
    db: Database, *, household_id: HouseholdId, store_key: StoreKey, since: date
) -> tuple[MainOrder, ...]:
    """Non-cancelled main orders delivered on or after `since`, plus undated open ones."""
    rows = db.connection.execute(
        SQL_PURCHASE_EVENT_MAIN_ORDERS_FROM,
        (str(household_id), str(store_key), since.isoformat()),
    ).fetchall()
    return tuple(
        MainOrder(
            purchase_id=int(r[2]),
            delivery_on=date.fromisoformat(str(r[0])) if r[0] is not None else None,
            ordered_at=order_time(str(r[1])),
            line_count=int(r[3]),
            is_special=bool(r[4]),
        )
        for r in rows
    )


def drop_top_ups(orders: tuple[MainOrder, ...]) -> tuple[MainOrder, ...]:
    """Leave out milk and bread runs: they neither buy a week nor set the rhythm."""
    sizes = sorted(o.line_count for o in orders if o.line_count > 0)
    if not sizes:
        return orders
    usual = sizes[(3 * (len(sizes) - 1) + 3) // 4]
    return tuple(o for o in orders if not 0 < o.line_count < _TOP_UP_SHARE * usual)


def order_cadence_days(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    on: date,
    orders: tuple[MainOrder, ...] | None = None,
) -> float:
    """Typical days between main orders: observed when there is enough history, else 7."""
    raw: object = None
    provenance = ""
    row = db.connection.execute(
        SQL_HOUSEHOLD_SETTING_GET_ACTIVE, (str(household_id), "order_cadence_days")
    ).fetchone()
    if row is not None:
        raw, provenance = json.loads(str(row[3])), str(row[4]).casefold()
    known = float(raw) if isinstance(raw, (int, float)) and raw > 0 else None
    if known is not None and provenance == "stated":
        return known
    if orders is None:
        orders = _load_order_history(db, household_id=household_id, store_key=store_key, on=on)
    days = sorted(
        {
            o.delivery_on
            for o in drop_top_ups(orders)
            if o.delivery_on is not None and o.delivery_on <= on and not o.is_special
        }
    )
    gaps = [(b - a).days for a, b in itertools.pairwise(days)][-12:]
    if len(gaps) >= _MIN_CADENCE_GAPS:
        return known if known is not None else float(statistics.median(gaps))
    # One long gap is a vacation, not a rhythm.
    if known is not None and known < _LONG_CADENCE_DAYS:
        return known
    return float(DEFAULT_HORIZON_DAYS)


def _load_order_history(
    db: Database, *, household_id: HouseholdId, store_key: StoreKey, on: date
) -> tuple[MainOrder, ...]:
    return list_main_orders(
        db,
        household_id=household_id,
        store_key=store_key,
        since=on - timedelta(days=_ORDER_HISTORY_DAYS),
    )


def default_horizon_days(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    on: date,
    orders: tuple[MainOrder, ...] | None = None,
) -> int:
    """A weekly cart, or whole weeks for households that order every two or three weeks."""
    cadence = order_cadence_days(
        db, household_id=household_id, store_key=store_key, on=on, orders=orders
    )
    if cadence < _LONG_CADENCE_DAYS:
        return DEFAULT_HORIZON_DAYS
    return clamp_horizon(7 * round(cadence / 7.0))


def _recorded_horizon(
    db: Database, *, household_id: HouseholdId, store_key: StoreKey, anchor: date
) -> int | None:
    row = db.connection.execute(
        SQL_CART_PROPOSAL_CYCLE_HORIZON,
        (str(household_id), str(store_key), anchor.isoformat()),
    ).fetchone()
    return int(row[0]) if row is not None else None


def list_live_cycles(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    on: date,
    default_horizon: int,
    orders: tuple[MainOrder, ...] | None = None,
) -> tuple[CycleWindow, ...]:
    """Cycles with planned dinners or an agent-written cart whose window has not ended."""
    window = (
        (on - timedelta(days=MAX_HORIZON_DAYS)).isoformat(),
        (on + timedelta(days=max(DEFAULT_HORIZON_DAYS, default_horizon))).isoformat(),
    )
    planned = db.connection.execute(
        SQL_DINNER_PLAN_CYCLES_IN_WINDOW,
        (on.isoformat(), on.isoformat(), str(household_id), *window),
    ).fetchall()
    dinners_left = {date.fromisoformat(str(r[0])): (int(r[3]), int(r[4])) for r in planned}
    last_dinner = {date.fromisoformat(str(r[0])): date.fromisoformat(str(r[1])) for r in planned}
    planned_at = {date.fromisoformat(str(r[0])): parse_utc(str(r[2])) for r in planned}
    written = {
        date.fromisoformat(str(r[0])): parse_utc(str(r[1]))
        for r in db.connection.execute(
            SQL_CART_WRITTEN_CYCLES_IN_WINDOW, (str(household_id), str(store_key), *window)
        ).fetchall()
    }
    if orders is None:
        orders = _load_order_history(db, household_id=household_id, store_key=store_key, on=on)
    weekly = drop_top_ups(orders)
    # An evening that was only skipped is no reason for a delivery of its own.
    last_wanted = max((a for a, (left, _own) in dinners_left.items() if left > 0), default=on)
    only_skipped = {
        anchor
        for anchor, (left, _own) in dinners_left.items()
        if left == 0 and anchor not in written and on <= anchor < last_wanted
    }
    cycles: list[CycleWindow] = []
    for anchor in sorted(last_dinner.keys() | written.keys()):
        horizon = _recorded_horizon(
            db, household_id=household_id, store_key=store_key, anchor=anchor
        ) or min(
            # Shop until the next planned delivery, if that comes sooner than usual.
            [
                default_horizon,
                *((a - anchor).days for a in last_dinner if a > anchor and a not in only_skipped),
            ]
        )
        last = last_dinner.get(anchor)
        if last is not None:
            if last == anchor < on and anchor not in written:
                # A dinner logged after the fact is not a delivery cycle.
                continue
            horizon = max(horizon, (last - anchor).days + 1)
        window_ = CycleWindow(anchor, clamp_horizon(horizon))
        if window_.end_on <= on:
            continue
        ordered = any(
            _is_order_for(o, window_)
            and _has_bought(
                db,
                o,
                window_,
                household_id=household_id,
                store_key=store_key,
                is_top_up=o not in weekly,
                is_before_cart=(
                    o.ordered_at < written[anchor]
                    if anchor in written
                    else o.delivery_on is None or o.delivery_on < anchor
                ),
            )
            for o in orders
        )
        if not ordered and last is not None:
            # An earlier, bigger shop may have bought these dinners already. Once a cart is made
            # for them, only one that was to last through all these days counts.
            since = tuple(
                o
                for o in orders
                if o.ordered_at >= planned_at[anchor]
                and (
                    anchor not in written
                    or (
                        (
                            cart := _bought_cart(
                                db, o, household_id=household_id, store_key=store_key
                            )
                        )
                        is not None
                        and cart.anchor_on < anchor
                        and window_.end_on <= cart.end_on
                    )
                )
            )
            ordered = (
                bool(since)
                and _share_bought(
                    db,
                    since,
                    CycleWindow(max(anchor, on), (window_.end_on - max(anchor, on)).days),
                    household_id=household_id,
                    store_key=store_key,
                    anchor=anchor,
                )
                == 1.0
            )
        if ordered and last is None:
            # Staples only and already ordered: the next cart starts fresh.
            continue
        cycles.append(CycleWindow(anchor, window_.horizon_days, ordered, planned=True))
    eaten_up = {anchor for anchor in last_dinner if dinners_left[anchor][0] == 0}
    return tuple(
        c
        for c in cycles
        if not any(
            _is_replaced_by(c, later, dinners_left)
            or (c.anchor_on in eaten_up and _is_up_next(c, later, dinners_left, on=on))
            or (
                c.anchor_on in only_skipped
                and not c.ordered
                and c.anchor_on < later.anchor_on
                and not later.ordered
                and dinners_left.get(later.anchor_on, (0, 0))[0] > 0
            )
            for later in cycles
        )
    )


def _is_up_next(
    cycle: CycleWindow, later: CycleWindow, dinners_left: dict[date, tuple[int, int]], *, on: date
) -> bool:
    """With every dinner of an unordered cycle past, the next one within reach takes over."""
    return (
        not cycle.ordered
        and not later.ordered
        and later.anchor_on > cycle.anchor_on
        and later.anchor_on - on <= timedelta(days=EARLY_DELIVERY_DAYS)
        and dinners_left.get(later.anchor_on, (0, 0))[0] > 0
    )


def _is_replaced_by(
    cycle: CycleWindow, later: CycleWindow, dinners_left: dict[date, tuple[int, int]]
) -> bool:
    """Has a delivery planned later taken the place of one that was only filled in for them?"""
    days_moved = (later.anchor_on - cycle.anchor_on).days
    if cycle.ordered or later.ordered or not 0 < days_moved < cycle.horizon_days:
        return False
    left, own = dinners_left.get(cycle.anchor_on, (0, 0))
    later_left, later_own = dinners_left.get(later.anchor_on, (0, 0))
    if left == 0:
        return later_left > 0
    # The household moved the delivery by a few days and picked its own dinners for it.
    return days_moved <= EARLY_DELIVERY_DAYS and own == 0 and later_own > 0 and later_left > left


def _bought_cart(
    db: Database, order: MainOrder, *, household_id: HouseholdId, store_key: StoreKey
) -> CycleWindow | None:
    """The cycle whose cart this order checked out, or None when it holds other things."""
    row = db.connection.execute(
        SQL_CART_PROPOSAL_SHARE_IN_ORDER,
        (order.purchase_id, str(household_id), str(store_key), format_utc(order.ordered_at)),
    ).fetchone()
    # A list we only drew up was followed when nearly all of it was bought.
    if row is None or int(row[3]) < int(row[2]) * (0.5 if row[4] else _FOLLOWED_LIST_SHARE):
        return None
    return CycleWindow(date.fromisoformat(str(row[0])), int(row[1]))


def _has_bought(
    db: Database,
    order: MainOrder,
    cycle: CycleWindow,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    is_top_up: bool,
    is_before_cart: bool,
) -> bool:
    """Did an order placed for these days really buy the cycle's cart, or most of its dinners?

    An order from before the cart was made did so only when it holds the dinners.
    """
    cart = _bought_cart(db, order, household_id=household_id, store_key=store_key)
    if not is_before_cart:
        if cart is None:
            return not is_top_up
        if cart.anchor_on == cycle.anchor_on:
            return True
    first_day = max(cycle.anchor_on, order.delivery_on or cycle.anchor_on)
    rest = CycleWindow(first_day, (cycle.end_on - first_day).days)
    share = _share_bought(
        db,
        (order,),
        rest,
        household_id=household_id,
        store_key=store_key,
        anchor=cycle.anchor_on,
    )
    if share is None:
        return cart is not None and not is_before_cart and cart.covers(first_day)
    return share >= 0.5


def _share_bought(
    db: Database,
    orders: tuple[MainOrder, ...],
    days: CycleWindow,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    anchor: date,
) -> float | None:
    """How many of the dinners planned for a cycle these orders bought; None without dinners."""
    dinners = [
        (row, rec)
        for row, rec in list_dinner_plan_with_recipes_range(
            db, household_id, days.anchor_on, days.end_on - timedelta(days=1)
        )
        if row.cycle_anchor_on == anchor
        and row.recipe_id is not None
        and row.status in ("proposed", "accepted")
    ]
    if not dinners:
        return None
    contents = _load_order_contents(db, orders, household_id=household_id, store_key=store_key)
    bought = [d for d in dinners if _find_order_for(*d, orders, contents) is not None]
    return len(bought) / len(dinners)


def list_weekly_orders(
    db: Database, *, household_id: HouseholdId, store_key: StoreKey, since: date
) -> tuple[MainOrder, ...]:
    """The big shops, and the small ones that bought a cart made for just a few days."""
    # What counts as big shows only over a longer stretch.
    history = list_main_orders(
        db,
        household_id=household_id,
        store_key=store_key,
        since=since - timedelta(days=_ORDER_HISTORY_DAYS),
    )
    big = drop_top_ups(history)
    return tuple(
        o
        for o in history
        if (o.delivery_on is None or o.delivery_on >= since)
        and (
            o in big
            or _bought_cart(db, o, household_id=household_id, store_key=store_key) is not None
        )
    )


def covered_until(
    db: Database, order: MainOrder, *, household_id: HouseholdId, store_key: StoreKey
) -> date | None:
    """The day the food from this order runs out, when it bought a cart made for known days."""
    cart = _bought_cart(db, order, household_id=household_id, store_key=store_key)
    return cart.end_on if cart is not None else None


def _is_order_for(order: MainOrder, cycle: CycleWindow) -> bool:
    """Does this order arrive in time for the cycle, and not for the one before?"""
    # Food for Monday's dinner may well arrive during the weekend.
    earliest = cycle.anchor_on - timedelta(days=EARLY_DELIVERY_DAYS)
    return order.delivery_on is None or earliest <= order.delivery_on < cycle.end_on


def is_delivery_for_cycle(delivery_on: date, anchor: date) -> bool:
    """Would a delivery on this day bring food for the week that starts at `anchor`?"""
    earliest = anchor - timedelta(days=EARLY_DELIVERY_DAYS)
    return earliest <= delivery_on < anchor + timedelta(days=DEFAULT_HORIZON_DAYS)


def pick_active_cycle(cycles: tuple[CycleWindow, ...], *, on: date) -> CycleWindow | None:
    """The cycle to shop for now: the nearest one not yet ordered, else the latest live one."""
    if not cycles:
        return None
    pending = [c for c in cycles if not c.ordered]
    if not pending:
        return cycles[-1]
    started = [c for c in pending if c.anchor_on <= on]
    upcoming = [c for c in pending if c.anchor_on > on]
    if not upcoming:
        return started[-1]
    if started and (on - started[-1].anchor_on).days <= _MISSED_DELIVERY_GRACE_DAYS:
        return started[-1]
    return upcoming[0]


def resolve_cycle_window(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    on: date,
    override: StoredScheduleOverride | None,
) -> CycleWindow:
    """Resolve the active cycle from the schedule override, planned dinners and written carts."""
    orders = _load_order_history(db, household_id=household_id, store_key=store_key, on=on)
    default = default_horizon_days(
        db, household_id=household_id, store_key=store_key, on=on, orders=orders
    )
    if override is not None:
        return CycleWindow(
            override.target_delivery_on,
            clamp_horizon(override.horizon_days or default),
            planned=True,
        )
    picked = pick_active_cycle(
        list_live_cycles(
            db,
            household_id=household_id,
            store_key=store_key,
            on=on,
            default_horizon=default,
            orders=orders,
        ),
        on=on,
    )
    return picked if picked is not None else CycleWindow(on, default)


def usual_cycle_days(
    db: Database, *, household_id: HouseholdId, store_key: StoreKey, anchor: date, on: date
) -> int:
    """How long a delivery on `anchor` lasts: as stated or already shopped for, else as usual."""
    default = default_horizon_days(db, household_id=household_id, store_key=store_key, on=on)
    override = get_active_schedule_override(db, household_id, on=on)
    if override is not None and override.target_delivery_on == anchor:
        return clamp_horizon(override.horizon_days or default)
    recorded = _recorded_horizon(db, household_id=household_id, store_key=store_key, anchor=anchor)
    return recorded or default


def list_declined_staples(
    db: Database, *, household_id: HouseholdId, store_key: StoreKey, cycle: CycleWindow
) -> frozenset[SkuId]:
    """Staples that were in this cycle's cart, but that the household left out when it paid."""
    orders = tuple(
        o
        for o in list_main_orders(
            db,
            household_id=household_id,
            store_key=store_key,
            since=cycle.anchor_on - timedelta(days=EARLY_DELIVERY_DAYS),
        )
        if (cart := _bought_cart(db, o, household_id=household_id, store_key=store_key)) is not None
        and cart.anchor_on == cycle.anchor_on
    )
    if not orders:
        return frozenset()
    contents = _load_order_contents(db, orders, household_id=household_id, store_key=store_key)
    if any(not c.ordered for c in contents.values()):
        return frozenset()
    bought = frozenset[int]().union(*(c.ordered for c in contents.values()))
    offered = db.connection.execute(
        SQL_CART_PROPOSAL_STAPLES_OF_CYCLE,
        (
            str(household_id),
            str(store_key),
            cycle.cycle_id,
            format_utc(max(o.ordered_at for o in orders)),
        ),
    ).fetchall()
    return frozenset(SkuId(int(r[0])) for r in offered if int(r[0]) not in bought)


def stated_delivery(
    db: Database, *, household_id: HouseholdId, store_key: StoreKey, cycle_id: str
) -> date | None:
    """The delivery day the cart was made for, when the household or its assistant named one."""
    row = db.connection.execute(
        SQL_CART_PROPOSAL_LATEST_APPLIED, (str(household_id), str(store_key), cycle_id)
    ).fetchone()
    if row is None:
        return None
    signal = get_latest_implicit_signal_by_anchor(
        db, household_id=household_id, kind=SIGNAL_PROPOSAL_INPUTS, anchor_id=str(row[0])
    )
    detail = signal.get("detail") if signal is not None else None
    if not isinstance(detail, dict) or detail.get("is_stated_delivery") is not True:
        return None
    return date.fromisoformat(str(detail["delivery_on"]))


def _took_whole_window(
    db: Database, order: MainOrder, household_id: HouseholdId, store_key: StoreKey
) -> bool:
    """Was the cart this order bought asked to last through later cycles too?"""
    row = db.connection.execute(
        SQL_CART_PROPOSAL_SHARE_IN_ORDER,
        (order.purchase_id, str(household_id), str(store_key), format_utc(order.ordered_at)),
    ).fetchone()
    signal = (
        get_latest_implicit_signal_by_anchor(
            db, household_id=household_id, kind=SIGNAL_PROPOSAL_INPUTS, anchor_id=str(row[5])
        )
        if row is not None
        else None
    )
    detail = signal.get("detail") if signal is not None else None
    return isinstance(detail, dict) and detail.get("is_whole_window") is True


def list_not_in_order(
    db: Database,
    order: MainOrder,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    now: datetime,
) -> tuple[PlannedDinner, ...]:
    """Dinners planned for the days a checked-out cart should last, but not (all) in the order."""
    cart = _bought_cart(db, order, household_id=household_id, store_key=store_key)
    if cart is None or order.delivery_on is None:
        return ()
    return tuple(
        (row, rec)
        for row, rec in list_cycle_dinners(
            db,
            household_id=household_id,
            store_key=store_key,
            cycle=cart,
            now=now,
            is_whole_window=_took_whole_window(db, order, household_id, store_key),
        )
        if row.plan_date >= order.delivery_on and rec is not None and _needed_skus(rec)
    )


def next_cycle_to_feed(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    window: CycleWindow,
    delivery_on: date,
    calendar: PresenceCalendar,
    on: date,
    now: datetime,
) -> CycleWindow | None:
    """The cycle after `window`, when a delivery comes too late for every dinner left in it.

    Without one within reach, a new round starts with the delivery and lasts until the next one.
    """

    def _dinner_days(cycle: CycleWindow) -> list[date]:
        return [
            row.plan_date
            for row, _rec in list_cycle_dinners(
                db, household_id=household_id, store_key=store_key, cycle=cycle, now=now
            )
            if is_dinner_wanted(row, calendar)
            or (row.status == "cooked" and row.recipe_id is not None)
        ]

    def _has_dinners(cycle: CycleWindow) -> bool:
        return any(day >= delivery_on for day in _dinner_days(cycle))

    if not window.anchor_on < delivery_on < window.end_on or _has_dinners(window):
        return None
    default = default_horizon_days(db, household_id=household_id, store_key=store_key, on=on)
    live = list_live_cycles(
        db, household_id=household_id, store_key=store_key, on=on, default_horizon=default
    )
    later = [c for c in live if c.anchor_on > window.anchor_on and _has_dinners(c)]
    for cycle in later:
        if cycle.is_waiting_for(delivery_on):
            return cycle
    if not _dinner_days(window):
        return None
    days = [(c.anchor_on - delivery_on).days for c in later if c.anchor_on > delivery_on]
    return CycleWindow(delivery_on, min([default, *days]), planned=True)


def holds_the_dinners(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    cycle: CycleWindow,
    calendar: PresenceCalendar,
    in_cart: frozenset[int],
    now: datetime,
) -> bool:
    """Does a cart somebody filled by hand hold what the dinners of this cycle need?"""
    return all(
        _is_bought_by(rec, in_cart)
        for row, rec in list_cycle_dinners(
            db, household_id=household_id, store_key=store_key, cycle=cycle, now=now
        )
        if is_dinner_wanted(row, calendar)
    )


def cycle_for_dinner(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    active: CycleWindow,
    plan_date: date,
    on: date,
) -> date:
    """Anchor for a newly planned dinner, without starting a cycle that hides the active one."""
    if active.covers(plan_date):
        return active.anchor_on
    live = list_live_cycles(
        db,
        household_id=household_id,
        store_key=store_key,
        on=on,
        default_horizon=active.horizon_days,
    )
    for cycle in reversed(live):
        if cycle.covers(plan_date):
            return cycle.anchor_on
    if plan_date < active.anchor_on:
        return plan_date
    later = (plan_date - active.end_on).days // active.horizon_days
    return active.end_on + timedelta(days=later * active.horizon_days)


def load_presence_calendar(
    db: Database,
    *,
    household_id: HouseholdId,
    start_on: date,
    end_on: date,
    now: datetime,
    is_past: bool = False,
) -> PresenceCalendar:
    """Who is home when. `is_past` answers with what was known at that earlier moment."""
    slots = (
        list_presence_slots_as_of(
            db, household_id=household_id, start_on=start_on, end_on=end_on, at=now
        )
        if is_past
        else list_active_presence_slots(
            db, household_id=household_id, start_on=start_on, end_on=end_on
        )
    )
    return PresenceCalendar(
        tuple(
            PresenceSlotRecord(
                slot_date=date.fromisoformat(str(s["slot_date"])),
                dinner_needed=bool(s["dinner_needed"]),
                adults_home=int(str(s["adults_home"])),
                kids_home=int(str(s["kids_home"])),
                occasion=cast(Occasion, str(s["occasion"])),
                source=cast(Literal["calendar", "stated"], str(s["source"])),
                effective_from=now,
                effective_until=None,
                max_prep_minutes=(
                    int(str(s["max_prep_minutes"])) if s["max_prep_minutes"] is not None else None
                ),
                confidence=float(str(s["confidence"])),
            )
            for s in slots
        ),
        tuple(
            MemberPresence(
                member_id=str(m["member_id"]),
                role=cast(MemberRole, str(m["role"])),
                portion_factor=float(str(m["portion_factor"])),
                effective_from=now,
            )
            for m in list_active_members(db, household_id)
        ),
        at=now,
    )


def stamp_special_event_orders(
    db: Database, *, household_id: HouseholdId, start_on: date, end_on: date, now: datetime
) -> int:
    """Keep party orders out of the usual rhythm (Spec 03 §2.3) for orders in [start, end]."""
    orders = db.connection.execute(
        SQL_PURCHASE_EVENT_STORE_ORDERS_IN_RANGE,
        (str(household_id), start_on.isoformat(), end_on.isoformat()),
    ).fetchall()
    if not orders:
        return 0
    calendar = load_presence_calendar(
        db,
        household_id=household_id,
        start_on=start_on,
        end_on=end_on + timedelta(days=SPECIAL_EVENT_WINDOW_DAYS),
        now=now,
    )
    changed = 0
    with db.transaction() as conn:
        for purchase_id, occurred_on in orders:
            day = date.fromisoformat(str(occurred_on))
            special = int(
                any(
                    (slot := calendar.resolve(day + timedelta(days=k))).occasion == "event"
                    and slot.home_factor >= 1.0  # a quiet week is no party
                    for k in range(SPECIAL_EVENT_WINDOW_DAYS + 1)
                )
            )
            changed += conn.execute(
                SQL_PURCHASE_EVENT_SET_SPECIAL,
                (special, str(household_id), int(purchase_id), special),
            ).rowcount
    return changed


def is_window_skipped(calendar: PresenceCalendar, cycle: CycleWindow, *, on: date) -> bool:
    """True when nobody eats from this cart on any remaining day of the cycle."""
    start = max(cycle.anchor_on, on)
    return is_cycle_skipped(calendar, start, cycle.end_on)[0]


def list_cycle_dinners(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    cycle: CycleWindow,
    now: datetime,
    is_whole_window: bool = False,
) -> tuple[PlannedDinner, ...]:
    """Dinners this cycle's cart has to cover.

    Includes evenings planned under an earlier cycle (for example a dinner the household chose
    before the delivery moved), and leaves out what an order has already bought. When more
    people come to a dinner that is bought, or the store left something out, the rest remains.
    Evenings planned under a later cycle count only with `is_whole_window`.
    """
    in_window = list_dinner_plan_with_recipes_range(
        db, household_id, cycle.anchor_on, cycle.end_on - timedelta(days=1)
    )
    dinners = tuple(
        pair for pair in in_window if is_whole_window or pair[0].cycle_anchor_on <= cycle.anchor_on
    )
    if len(dinners) < len(in_window):
        override = get_active_schedule_override(db, household_id, on=cycle.anchor_on)
        if override is not None and override.target_delivery_on == cycle.anchor_on:
            # The household said which days this delivery has to last, whatever was planned before.
            dinners = tuple(in_window)
    if not dinners:
        return ()
    orders = list_main_orders(
        db,
        household_id=household_id,
        store_key=store_key,
        since=min(row.cycle_anchor_on for row, _rec in dinners) - timedelta(days=MAX_HORIZON_DAYS),
    )
    first_planned_at = min(row.updated_at for row, _rec in dinners)
    credits = {row.plan_date: _stated_credit(row) for row, _rec in dinners}
    credited = {credit.purchase_id for credit in credits.values() if credit is not None}
    known_orders = {o.purchase_id: o for o in orders}
    orders = tuple(
        o for o in orders if o.ordered_at >= first_planned_at or o.purchase_id in credited
    )
    if not orders and all(credit is None for credit in credits.values()):
        return dinners
    contents = _load_order_contents(db, orders, household_id=household_id, store_key=store_key)
    calendars: dict[datetime, PresenceCalendar] = {}
    usuals: dict[datetime, float | None] = {}

    def _portions(row: StoredDinnerPlanRow, rec: StoredRecipe | None, at: datetime) -> float:
        if at not in calendars:
            calendars[at] = load_presence_calendar(
                db,
                household_id=household_id,
                start_on=cycle.anchor_on,
                end_on=cycle.end_on - timedelta(days=1),
                now=at,
                is_past=at != now,
            )
        if at not in usuals:
            usuals[at] = usual_portions(db, household_id, at=at)
        return planned_portions(row, rec, calendars[at], usual=usuals[at]) or 0.0

    out: list[PlannedDinner] = []
    for row, rec in dinners:
        order = _find_order_for(row, rec, orders, contents)
        if order is not None:
            bought = _portions(row, rec, order.ordered_at)
        else:
            credit = credits[row.plan_date]
            if credit is None or (
                credit.purchase_id is not None
                and not _is_in_time(known_orders.get(credit.purchase_id), row.plan_date)
            ):
                # Never bought, or the order that did was cancelled or comes too late now.
                out.append((row, rec))
                continue
            bought = credit.portions
            order = known_orders.get(credit.purchase_id or -1)
        wanted = _portions(row, rec, now)
        extra = wanted - bought
        if extra < _EXTRA_PORTIONS_WORTH_BUYING:
            extra = 0.0
        missing: dict[int, float] = {}
        if order is not None:
            needed = _needed_skus(rec)
            in_time = [
                o
                for o in orders
                if (o is order or o.ordered_at >= row.updated_at)
                and (o.delivery_on is None or o.delivery_on <= row.plan_date)
            ]
            for o in sorted(in_time, key=lambda o: o.ordered_at):
                came = contents[o.purchase_id]
                for s in needed & came.ordered:
                    share = came.left_out.get(s, 0.0)
                    # What the store left out may come with a later order made for just that.
                    is_later = s in missing and o.ordered_at > order.ordered_at
                    if is_later and came.cart is not None and not came.cart.covers(row.plan_date):
                        continue  # the next cart, with what its own dinners need
                    missing[s] = min(missing[s], share) if is_later else share
            missing = {s: share for s, share in missing.items() if share > 0}
            in_orders = frozenset[int]().union(*(contents[o.purchase_id].ordered for o in in_time))
            not_ordered = needed - in_orders
            if not contents[order.purchase_id].ordered or (
                contents[order.purchase_id].cart is not None
            ):
                # What a checkout of our cart lacks, the household took out itself, except for
                # products it picked afterwards.
                not_ordered &= _swapped_skus(row) if order.ordered_at < row.updated_at else set()
            missing.update(dict.fromkeys(not_ordered, 1.0))
        if missing:
            out.append((row, _keep_missing(rec, missing, wanted=wanted, extra=extra)))
        elif extra:
            out.append((replace(row, portions=extra), rec))
    return tuple(out)


# Half a portion more is a bigger plate, not another trip through the shop.
_EXTRA_PORTIONS_WORTH_BUYING: Final[float] = 0.75
BOUGHT_PORTIONS_KEY: Final[str] = "bought_portions"
BOUGHT_BY_KEY: Final[str] = "bought_by"


@dataclass(frozen=True, slots=True)
class _OrderContents:
    ordered: frozenset[int]
    # The share of each product that the store did not deliver.
    left_out: dict[int, float]
    # The days the cart was made for, when the order checked out our cart.
    cart: CycleWindow | None


def _load_order_contents(
    db: Database, orders: tuple[MainOrder, ...], *, household_id: HouseholdId, store_key: StoreKey
) -> dict[int, _OrderContents]:
    ids = json.dumps(sorted(o.purchase_id for o in orders))
    by_id = {o.purchase_id: o for o in orders}
    quantity: dict[int, dict[int, int]] = {o.purchase_id: {} for o in orders}
    for line in db.connection.execute(SQL_PURCHASE_LINES_FOR_PURCHASES, (ids,)).fetchall():
        lines = quantity[int(line[0])]
        lines[int(line[1])] = lines.get(int(line[1]), 0) + int(line[2])
    removed = {
        (int(r[0]), int(r[1])): int(r[2])
        for r in db.connection.execute(SQL_PURCHASE_REMOVALS_FOR_PURCHASES, (ids,)).fetchall()
    }
    return {
        purchase_id: _OrderContents(
            ordered=frozenset(lines) | {s for p, s in removed if p == purchase_id},
            left_out={
                sku_id: min(1.0, gone / lines[sku_id]) if lines.get(sku_id, 0) > 0 else 1.0
                for (p, sku_id), gone in removed.items()
                if p == purchase_id and gone > 0
            },
            cart=_bought_cart(
                db, by_id[purchase_id], household_id=household_id, store_key=store_key
            ),
        )
        for purchase_id, lines in quantity.items()
    }


def _find_order_for(
    row: StoredDinnerPlanRow,
    rec: StoredRecipe | None,
    orders: tuple[MainOrder, ...],
    contents: dict[int, _OrderContents],
) -> MainOrder | None:
    """The latest order that bought this dinner as it is planned now, alone or with others."""
    in_time = [
        o
        for o in orders
        if o.ordered_at >= row.updated_at
        and (o.delivery_on is None or o.delivery_on <= row.plan_date)
        and _is_shop_for(o, row, contents[o.purchase_id].cart)
    ]
    whole = [o for o in in_time if _is_bought_by(rec, contents[o.purchase_id].ordered)]
    if not whole:
        together = frozenset[int]().union(*(contents[o.purchase_id].ordered for o in in_time))
        if not together or not _is_bought_by(rec, together):
            return None
        needed = _needed_skus(rec)
        whole = [o for o in in_time if needed & contents[o.purchase_id].ordered]
    return max(whole, key=lambda o: o.ordered_at, default=None)


def _is_in_time(order: MainOrder | None, plan_date: date) -> bool:
    return order is not None and (order.delivery_on is None or order.delivery_on <= plan_date)


def _is_shop_for(order: MainOrder, row: StoredDinnerPlanRow, cart: CycleWindow | None) -> bool:
    """Was this order meant for that evening, and not just full of the same everyday things?"""
    if cart is not None:
        return cart.covers(row.plan_date)
    earliest = row.cycle_anchor_on - timedelta(days=EARLY_DELIVERY_DAYS)
    return order.delivery_on is None or order.delivery_on >= earliest


def _swapped_skus(row: StoredDinnerPlanRow) -> set[int]:
    adjustments = json.loads(row.adjustments_json) if row.adjustments_json else {}
    swaps = adjustments.get("ingredient_swaps") if isinstance(adjustments, dict) else None
    return {
        sku_id
        for swap in (swaps.values() if isinstance(swaps, dict) else ())
        if isinstance(swap, dict) and isinstance(sku_id := swap.get("sku_id"), int)
    }


def _needed_skus(recipe: StoredRecipe | None) -> set[int]:
    return {
        sku_id
        for item in (recipe.ingredients if recipe is not None else ())
        if not item.get("is_basic") and isinstance((sku_id := item.get("sku_id")), int)
    }


def _is_bought_by(recipe: StoredRecipe | None, ordered_skus: frozenset[int]) -> bool:
    """True when an order holds at least half of what the dinner needs (Spec 03 §5.6).

    An order whose lines have not been read yet gets the benefit of the doubt.
    """
    needed = _needed_skus(recipe)
    return not ordered_skus or 2 * len(needed & ordered_skus) >= len(needed)


def _keep_missing(
    recipe: StoredRecipe | None, missing: dict[int, float], *, wanted: float, extra: float
) -> StoredRecipe | None:
    """The recipe with only what is still to buy: missing products, and more for more people."""
    if recipe is None or wanted <= 0:
        return recipe
    kept: list[dict[str, object]] = []
    for item in recipe.ingredients:
        sku_id = item.get("sku_id")
        if item.get("is_basic") or not isinstance(sku_id, int):
            continue
        share = (extra + missing.get(sku_id, 0.0) * (wanted - extra)) / wanted
        if share <= 0:
            continue
        if share < 1:
            raw = item.get("portion_quantity_milli")
            per_portion = float(raw) if isinstance(raw, (int, float)) and raw > 0 else 250.0
            if per_portion >= 1000 and recipe.source != "own":
                # Whole packs per portion are capped for the dinner, not per portion.
                per_portion = min(per_portion, UNSEEN_CEILING * 1000 / wanted)
            item = {**item, "portion_quantity_milli": max(1, round(per_portion * share))}
            if isinstance(measure := item.get("measure_per_portion_milli"), (int, float)):
                item["measure_per_portion_milli"] = max(1, round(measure * share))
        kept.append(item)
    return replace(recipe, ingredients=tuple(kept))


@dataclass(frozen=True, slots=True)
class BoughtCredit:
    """Portions of a dinner that an order had bought before the dinner was changed."""

    portions: float
    purchase_id: int | None = None


def _stated_credit(row: StoredDinnerPlanRow) -> BoughtCredit | None:
    adjustments = json.loads(row.adjustments_json) if row.adjustments_json else {}
    if not isinstance(adjustments, dict):
        return None
    raw, order = adjustments.get(BOUGHT_PORTIONS_KEY), adjustments.get(BOUGHT_BY_KEY)
    if not isinstance(raw, (int, float)):
        return None
    return BoughtCredit(float(raw), order if isinstance(order, int) else None)


def bought_portions(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    row: StoredDinnerPlanRow,
    recipe: StoredRecipe | None,
) -> BoughtCredit | None:
    """How many portions of a planned dinner an order has already bought, before it is edited."""
    known = _stated_credit(row)
    orders = list_main_orders(
        db,
        household_id=household_id,
        store_key=store_key,
        since=row.cycle_anchor_on - timedelta(days=MAX_HORIZON_DAYS),
    )
    if known is not None and known.purchase_id is not None:
        order = next((o for o in orders if o.purchase_id == known.purchase_id), None)
        if not _is_in_time(order, row.plan_date):
            known = None  # cancelled or moved past the dinner since
    if not orders:
        return known
    contents = _load_order_contents(db, orders, household_id=household_id, store_key=store_key)
    order = _find_order_for(row, recipe, orders, contents)
    if order is None:
        return known
    calendar = load_presence_calendar(
        db,
        household_id=household_id,
        start_on=row.plan_date,
        end_on=row.plan_date,
        now=order.ordered_at,
        is_past=True,
    )
    usual = usual_portions(db, household_id, at=order.ordered_at)
    portions = planned_portions(row, recipe, calendar, usual=usual)
    return BoughtCredit(portions, order.purchase_id) if portions is not None else known


def list_week_dinners(
    db: Database, *, household_id: HouseholdId, anchor: date, days: int | None = None
) -> tuple[PlannedDinner, ...]:
    """Every dinner on the table from `anchor`: `days` days, else a week or the whole cycle."""
    rows = list_dinner_plan_with_recipes_range(
        db, household_id, anchor, anchor + timedelta(days=(days or MAX_HORIZON_DAYS) - 1)
    )
    return tuple(
        (row, rec)
        for row, rec in rows
        if days is not None
        or row.cycle_anchor_on == anchor
        or row.plan_date < anchor + timedelta(days=DEFAULT_HORIZON_DAYS)
    )


def is_dinner_wanted(row: StoredDinnerPlanRow, calendar: PresenceCalendar) -> bool:
    """False for skipped dinners and for planner dinners on evenings nobody eats at home.

    A dinner the household picked itself wins over a calendar guess, but not over days it has
    said, or confirmed, that it is away.
    """
    if row.recipe_id is None or row.status not in ("proposed", "accepted"):
        return False
    slot = calendar.resolve(row.plan_date)
    if slot.dinner_needed:
        return True
    return row.chosen_by == "household" and slot.source == "calendar" and slot.confidence < 1.0


def usual_portions(
    db: Database, household_id: HouseholdId, *, at: datetime | None = None
) -> float | None:
    """The amount the household cooks for an ordinary dinner, when it has said so (by `at`)."""
    if at is None:
        row = db.connection.execute(
            SQL_HOUSEHOLD_SETTING_GET_ACTIVE, (str(household_id), "recipe_portions")
        ).fetchone()
    else:
        row = db.connection.execute(
            SQL_HOUSEHOLD_SETTING_AS_OF,
            (str(household_id), "recipe_portions", format_utc(at), format_utc(at)),
        ).fetchone()
    raw = json.loads(str(row[3])) if row is not None else None
    return float(raw) if isinstance(raw, (int, float)) and raw > 0 else None


def planned_portions(
    row: StoredDinnerPlanRow,
    recipe: StoredRecipe | None,
    calendar: PresenceCalendar,
    *,
    usual: float | None,
) -> float | None:
    """Stated portions, else the usual amount scaled to who is home that evening."""
    if row.portions is not None or recipe is None:
        return row.portions
    return calendar.dinner_portions(row.plan_date, usual or recipe.default_portions or 4.0)


def cycle_inputs_revision(
    dinners: tuple[PlannedDinner, ...],
    calendar: PresenceCalendar,
    *,
    shop_from: date,
    usual: float | None,
    hard_rules: tuple[int, ...] = (),
) -> str:
    """Digest of planned dinners and presence, so a stale proposal is never synced."""
    rows = [
        (
            row.plan_date.isoformat(),
            row.recipe_id,
            row.status not in ("proposed", "accepted"),
            row.portions,
            row.adjustments_json,
            [
                (i.get("sku_id"), i.get("portion_quantity_milli"))
                for i in (rec.ingredients if rec is not None else ())
            ],
        )
        for row, rec in dinners
    ]
    return hashlib.sha256(
        json.dumps(
            [rows, calendar.revision, shop_from.isoformat(), usual, hard_rules],
            sort_keys=True,
            default=str,
        ).encode("utf-8")
    ).hexdigest()[:24]
