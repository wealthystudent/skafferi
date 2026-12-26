# SPDX-License-Identifier: Apache-2.0

"""Pantry absorption, non-double-counting decay, F13 residuals, and stocktake selection."""

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Literal

from skafferi.identity.cart_contract import PantryResidual
from skafferi.identity.ids import SkuId
from skafferi.identity.purchases import PurchaseStatus
from skafferi.identity.quantity import Dimension, Measure, UsageRate
from skafferi.identity.reason import Reason
from skafferi.identity.taxonomy import Dept, Storage
from skafferi.inventory.models import (
    InventoryParams,
    InventorySku,
    PantryEntry,
    PantryProjection,
    PantryUsage,
    ResidualAction,
    StockStatus,
    StocktakeCandidate,
)
from skafferi.presence import PresenceCalendar

_SEMI_DURABLE_DEPTS = frozenset({Dept.DAIRY, Dept.DRY_GOODS, Dept.PRODUCE})
_PERISHABLE_STOCKTAKE_DEPTS = frozenset({Dept.FISH, Dept.MEAT, Dept.PRODUCE, Dept.BAKERY})
_EPS_RATE = 1e-4


def is_f13_semi_durable(
    sku: InventorySku,
    *,
    median_gap_days: float | None = None,
    single_meal_ratio: float | None = None,
) -> bool:
    """Return True if SKU qualifies for F13 residual-pack carryover (Spec 03 §4.1 item 6)."""
    if sku.quantity is None:
        return False
    if sku.storage in (Storage.AMBIENT, Storage.FROZEN):
        return True
    if sku.dept in _SEMI_DURABLE_DEPTS:
        if median_gap_days is not None and median_gap_days > 14.0:
            return True
        if single_meal_ratio is not None and single_meal_ratio >= 2.5:
            return True
    return False


def absorb_purchase(
    pantry: Mapping[str, PantryEntry],
    lines: Sequence[tuple[InventorySku, int]],
    *,
    status: PurchaseStatus,
    pantry_absorbed_at: datetime | None,
    absorbed_at: datetime,
    median_gaps: Mapping[SkuId, float] | None = None,
    params: InventoryParams | None = None,
) -> tuple[dict[str, PantryEntry], bool]:
    """Absorb settled/delivered purchases into pantry exactly once (Spec 03 §4.1 items 1, 5, 6).

    Returns (updated_pantry, did_absorb).
    """
    cfg = params if params is not None else InventoryParams()
    updated = dict(pantry)
    if pantry_absorbed_at is not None:
        return updated, False
    if status not in (PurchaseStatus.DELIVERED, PurchaseStatus.SETTLED):
        return updated, False

    for sku, quantity_milli in lines:
        if quantity_milli <= 0:
            continue
        concept = sku.concept_key
        existing = updated.get(concept)
        prev_units = existing.estimated_units_milli if existing is not None else 0
        new_units = prev_units + quantity_milli

        res_dim = existing.residual_dimension if existing is not None else None
        res_amt = existing.residual_amount_milli if existing is not None else None
        if existing is not None and res_amt is not None and res_dim is not None:
            age_days = max(0, (absorbed_at.date() - existing.updated_at.date()).days)
            max_days = (
                cfg.chilled_residual_max_days
                if sku.storage is Storage.CHILLED
                else cfg.max_stale_after_days
            )
            if age_days > max_days:
                res_dim = None
                res_amt = None
        med_gap = median_gaps.get(sku.sku_id) if median_gaps is not None else None
        if sku.quantity is not None and is_f13_semi_durable(sku, median_gap_days=med_gap):
            added_measure = sku.quantity.for_units(quantity_milli)
            if res_dim is None or res_amt is None:
                res_dim = added_measure.dimension
                res_amt = added_measure.amount_milli
            elif res_dim is added_measure.dimension:
                res_amt += added_measure.amount_milli
            # Never mix mismatched dimensions (MASS vs VOLUME).

        updated[concept] = PantryEntry(
            concept_key=concept,
            estimated_units_milli=new_units,
            confidence=cfg.confidence_delivered,
            updated_at=absorbed_at,
            item_id=sku.item_id
            if sku.item_id is not None
            else (existing.item_id if existing is not None else None),
            residual_dimension=res_dim,
            residual_amount_milli=res_amt,
            last_confirmed_at=existing.last_confirmed_at if existing is not None else None,
            confirmed_units_milli=existing.confirmed_units_milli if existing is not None else None,
        )
    return updated, True


def project_pantry(
    entry: PantryEntry,
    calendar: PresenceCalendar,
    *,
    on: date,
    usage_rate: UsageRate | None = None,
    slow_staple_weeks_per_unit: float | None = None,
    pantry_usage: PantryUsage | None = None,
    planned_dinner_units: float = 0.0,
    planned_dinner_measure: Measure | None = None,
    storage: Storage | None = None,
    params: InventoryParams | None = None,
) -> PantryProjection:
    """Project one tracked pantry concept to `on` without double-counting (Spec 03 §4.1)."""
    cfg = params if params is not None else InventoryParams()
    start_day = entry.updated_at.date()
    cal_days = max(0, (on - start_day).days)
    home_weeks = calendar.home_days_backward(start_day, on) / 7.0 if on > start_day else 0.0

    # Explicit confirmation of 0 after latest update takes priority (fact > forecast).
    if (
        entry.confirmed_units_milli is not None
        and entry.confirmed_units_milli == 0
        and entry.last_confirmed_at is not None
        and entry.last_confirmed_at >= entry.updated_at
    ):
        return PantryProjection(
            concept_key=entry.concept_key,
            projected_units_milli=0,
            status="confirmed_empty",
            stale_after_days=cfg.stale_after_days,
            confidence=entry.confidence,
            should_restock=True,
            reason=Reason("inventory.pantry_confirmed_empty"),
            residual_dimension=entry.residual_dimension,
            residual_amount_milli=0 if entry.residual_dimension is not None else None,
        )

    if slow_staple_weeks_per_unit is not None and slow_staple_weeks_per_unit > 0.0:
        burn_per_week = 1.0 / slow_staple_weeks_per_unit
        observations = max(
            pantry_usage.observations if pantry_usage is not None else 0,
            cfg.min_observations_for_decay,
        )
    elif usage_rate is not None:
        burn_per_week = (usage_rate.units_per_home_day_milli * 7.0) / 1000.0
        observations = usage_rate.observations
    else:
        burn_per_week = 0.0
        observations = pantry_usage.observations if pantry_usage is not None else 0

    dinner_factor = pantry_usage.dinner_factor if pantry_usage is not None else 1.0
    per_week_offset = (pantry_usage.per_week_milli / 1000.0) if pantry_usage is not None else 0.0

    base_units = entry.estimated_units_milli / 1000.0
    stale_days = max(
        cfg.stale_after_days,
        min(
            cfg.max_stale_after_days,
            (base_units / max(burn_per_week, _EPS_RATE)) * 7.0 * 1.5,
        ),
    )

    if observations < cfg.min_observations_for_decay:
        time_used = 0.0
        dinner_used = 0.0
        used = 0.0
    else:
        time_used = burn_per_week * home_weeks
        dinner_used = dinner_factor * max(0.0, planned_dinner_units)
        used = max(0.0, max(time_used, dinner_used) + per_week_offset * home_weeks)

    projected = max(0.0, base_units - used)
    projected_without_dinner = max(
        0.0, base_units - max(0.0, time_used + per_week_offset * home_weeks)
    )
    projected_milli = round(projected * 1000.0)

    # F13 residual-pack carryover with storage shelf-life ceiling
    res_dim = entry.residual_dimension
    res_amt = entry.residual_amount_milli
    if res_dim is not None and res_amt is not None:
        max_days = (
            cfg.chilled_residual_max_days
            if storage is Storage.CHILLED
            else int(cfg.max_stale_after_days)
        )
        if cal_days > max_days:
            res_amt = 0
        elif planned_dinner_measure is not None and planned_dinner_measure.dimension is res_dim:
            res_amt = max(0, res_amt - planned_dinner_measure.amount_milli)

    if cal_days > stale_days:
        return PantryProjection(
            concept_key=entry.concept_key,
            projected_units_milli=projected_milli,
            status="stale",
            stale_after_days=stale_days,
            confidence=entry.confidence,
            should_restock=False,
            reason=None,
            residual_dimension=res_dim,
            residual_amount_milli=res_amt,
        )

    if projected < cfg.empty_below:
        if dinner_used > time_used and projected_without_dinner >= cfg.empty_below:
            return PantryProjection(
                concept_key=entry.concept_key,
                projected_units_milli=projected_milli,
                status="dinner_depleted",
                stale_after_days=stale_days,
                confidence=entry.confidence,
                should_restock=True,
                reason=Reason("inventory.pantry_dinner_depleted"),
                residual_dimension=res_dim,
                residual_amount_milli=res_amt,
            )
        # empty_by_time MUST NEVER auto-buy (forecast vs fact asymmetry).
        return PantryProjection(
            concept_key=entry.concept_key,
            projected_units_milli=projected_milli,
            status="empty_by_time",
            stale_after_days=stale_days,
            confidence=entry.confidence,
            should_restock=False,
            reason=None,
            residual_dimension=res_dim,
            residual_amount_milli=res_amt,
        )

    return PantryProjection(
        concept_key=entry.concept_key,
        projected_units_milli=projected_milli,
        status="covered",
        stale_after_days=stale_days,
        confidence=entry.confidence,
        should_restock=False,
        reason=Reason("inventory.pantry_covered"),
        residual_dimension=res_dim,
        residual_amount_milli=res_amt,
    )


def export_f13_residuals(
    pantry: Mapping[str, PantryEntry],
    calendar: PresenceCalendar,
    *,
    on: date,
    storage_by_concept: Mapping[str, Storage] | None = None,
    params: InventoryParams | None = None,
) -> tuple[PantryResidual, ...]:
    """Export non-expired F13 PantryResidual snapshots for meals/composer."""
    cfg = params if params is not None else InventoryParams()
    out: list[PantryResidual] = []
    for concept in sorted(pantry):
        entry = pantry[concept]
        if entry.residual_dimension is None or entry.residual_amount_milli is None:
            continue
        if entry.residual_amount_milli <= 0:
            continue
        storage = storage_by_concept.get(concept) if storage_by_concept is not None else None
        cal_days = max(0, (on - entry.updated_at.date()).days)
        max_days = (
            cfg.chilled_residual_max_days
            if storage is Storage.CHILLED
            else int(cfg.max_stale_after_days)
        )
        if cal_days > max_days:
            continue
        _ = calendar
        out.append(
            PantryResidual(
                concept_key=concept,
                dimension=entry.residual_dimension,
                amount_milli=entry.residual_amount_milli,
                observed_at=entry.updated_at,
            )
        )
    return tuple(out)


def note_level(
    entry: PantryEntry,
    usage: PantryUsage | None,
    *,
    on: date,
    observed_at: datetime,
    calendar: PresenceCalendar,
    confirmed_units_milli: int | None = None,
    coarse: Literal["tom", "har_nok", "mye"] | None = None,
    burn_per_week: float = 0.0,
    planned_dinner_units: float = 0.0,
    params: InventoryParams | None = None,
) -> tuple[PantryEntry, PantryUsage]:
    """Update pantry confirmation and pantry_usage online (Spec 03 §4.1 item 4)."""
    cfg = params if params is not None else InventoryParams()
    if confirmed_units_milli is not None:
        reported = max(0.0, confirmed_units_milli / 1000.0)
        is_coarse = False
    elif coarse == "tom":
        reported = 0.0
        is_coarse = False
    elif coarse == "har_nok":
        reported = 1.0
        is_coarse = True
    elif coarse == "mye":
        reported = 2.0
        is_coarse = True
    else:
        raise ValueError("note_level requires confirmed_units_milli or coarse level")

    start_day = entry.updated_at.date()
    home_weeks = (
        max(0.0, calendar.home_days_backward(start_day, on) / 7.0) if on > start_day else 0.0
    )

    dinner_factor = usage.dinner_factor if usage is not None else 1.0
    per_week_offset = (usage.per_week_milli / 1000.0) if usage is not None else 0.0
    observations = usage.observations if usage is not None else 0

    time_part = burn_per_week * home_weeks
    dinner_part = dinner_factor * max(0.0, planned_dinner_units)
    predicted_used = max(0.0, max(time_part, dinner_part) + per_week_offset * home_weeks)
    predicted_units = max(0.0, (entry.estimated_units_milli / 1000.0) - predicted_used)

    # Coarse reports only correct under-predictions (predicted < reported).
    should_learn = (not is_coarse) or (predicted_units < reported)
    if should_learn and home_weeks > 0.0:
        error_used = predicted_units - reported  # positive => actually used more
        if dinner_part >= time_part and planned_dinner_units > 0.0:
            new_factor = dinner_factor + cfg.learning_rate * (error_used / planned_dinner_units)
            dinner_factor = max(0.25, min(4.0, new_factor))
        else:
            new_offset = per_week_offset + cfg.learning_rate * (error_used / home_weeks)
            floor_offset = -(time_part / home_weeks)
            per_week_offset = max(floor_offset, new_offset)
        observations += 1

    reported_milli = round(reported * 1000.0)
    updated_entry = PantryEntry(
        concept_key=entry.concept_key,
        estimated_units_milli=reported_milli,
        confidence=1.0 if not is_coarse else max(entry.confidence, 0.85),
        updated_at=observed_at,
        item_id=entry.item_id,
        residual_dimension=entry.residual_dimension,
        residual_amount_milli=0
        if reported_milli == 0 and entry.residual_dimension is not None
        else entry.residual_amount_milli,
        last_confirmed_at=observed_at,
        confirmed_units_milli=reported_milli,
    )
    updated_usage = PantryUsage(
        concept_key=entry.concept_key,
        dinner_factor=dinner_factor,
        per_week_milli=round(per_week_offset * 1000.0),
        observations=observations,
        updated_at=observed_at,
    )
    return updated_entry, updated_usage


def is_confirmed_low(
    entry: PantryEntry,
    *,
    params: InventoryParams | None = None,
) -> bool:
    """Return True when entry reflects an explicit coarse low-stock confirmation."""
    cfg = params if params is not None else InventoryParams()
    threshold_milli = round(cfg.empty_below * 1000.0)
    return (
        entry.last_confirmed_at is not None
        and entry.last_confirmed_at >= entry.updated_at
        and entry.confirmed_units_milli is None
        and 0 < entry.estimated_units_milli < threshold_milli
    )


def apply_stock_report(
    existing: PantryEntry | None,
    usage: PantryUsage | None,
    *,
    concept_key: str,
    status: StockStatus,
    on: date,
    observed_at: datetime,
    calendar: PresenceCalendar,
    sku: InventorySku | None = None,
    units_milli: int | None = None,
    residual_fraction: float | None = None,
    residual_action: ResidualAction | None = None,
    residual_observed_at: datetime | None = None,
    confidence: float | None = None,
    allow_learning: bool = False,
    burn_per_week: float = 0.0,
    planned_dinner_units: float = 0.0,
    params: InventoryParams | None = None,
) -> tuple[PantryEntry, PantryUsage | None]:
    """Apply a validated stock observation without corrupting residuals or usage learning.

    Semantics:
    - `have_enough`: coarse positive presence (`1000` milli unless explicit `units_milli` given).
    - `low`: coarse below-threshold stock (`250` milli unless `0 < units_milli < 1000` given,
      `confirmed_units_milli=None`) so it clears `covered` without a Stage 8 forced pin.
    - `empty`: explicit zero (`confirmed_units_milli=0`, clears residual).
    - `discarded`: clears stock and residual (`estimated_units_milli=0`,
      `confirmed_units_milli=None`) without pinning a Stage 8 `confirmed_empty` restock.
    - `allow_learning`: only eligible explicit human observations (never photo estimates, coarse
      `low`, discards, or corrections) update `PantryUsage` via `note_level()`.
    """
    cfg = params if params is not None else InventoryParams()
    if units_milli is not None and units_milli < 0:
        raise ValueError("units_milli must be >= 0")
    if residual_fraction is not None and not (0.0 < residual_fraction <= 10.0):
        raise ValueError("residual_fraction must be within (0, 10]")

    # Reject conflicting (status, units_milli, residual_fraction, residual_action) combinations.
    if status in ("empty", "discarded"):
        if units_milli is not None and units_milli > 0:
            raise ValueError(f"status={status!r} conflicts with units_milli={units_milli}")
        if residual_fraction is not None:
            raise ValueError(f"status={status!r} conflicts with residual_fraction")
        if residual_action is not None and residual_action != "clear":
            raise ValueError(f"status={status!r} requires residual_action='clear'")
    elif status == "have_enough" and units_milli == 0:
        raise ValueError("status='have_enough' conflicts with units_milli=0")
    elif status == "low" and units_milli is not None and (units_milli == 0 or units_milli >= 1000):
        raise ValueError("status='low' requires 0 < units_milli < 1000 when units_milli is set")

    if residual_action == "replace":
        if sku is None or sku.quantity is None:
            raise ValueError("residual_action='replace' requires a typed SKU with pack quantity")
        if residual_fraction is None and units_milli is None:
            raise ValueError(
                "residual_action='replace' requires explicit units_milli or residual_fraction"
            )

    eff_action: ResidualAction
    if residual_action is not None:
        eff_action = residual_action
    elif status in ("empty", "discarded"):
        eff_action = "clear"
    elif (
        sku is not None
        and sku.quantity is not None
        and (residual_fraction is not None or units_milli is not None)
    ):
        eff_action = "replace"
    else:
        eff_action = "preserve"

    # Compute residual_dimension / residual_amount_milli without extending expired shelf life.
    storage = sku.storage if sku is not None else None
    max_res_days = (
        cfg.chilled_residual_max_days
        if storage is Storage.CHILLED
        else int(cfg.max_stale_after_days)
    )
    res_dim: Dimension | None = None
    res_amt: int | None = None
    if eff_action == "clear":
        res_dim = None
        res_amt = None
    elif eff_action == "replace":
        if sku is not None and sku.quantity is not None:
            frac = (
                residual_fraction
                if residual_fraction is not None
                else ((units_milli / 1000.0) if units_milli is not None else 0.0)
            )
            amt_milli = max(0, round(sku.quantity.amount_milli * frac))
            if amt_milli > 0:
                res_dim = sku.quantity.dimension
                res_amt = amt_milli
    elif (
        existing is not None
        and existing.residual_dimension is not None
        and existing.residual_amount_milli is not None
        and existing.residual_amount_milli > 0
    ):
        # Measure age strictly from original residual timestamp so repeated preserve calls
        # cannot extend an aging chilled residual past its ceiling.
        origin_ts = residual_observed_at or existing.updated_at
        age_days = max(0, (on - origin_ts.date()).days)
        if status == "have_enough" and age_days <= max_res_days:
            res_dim = existing.residual_dimension
            res_amt = existing.residual_amount_milli
        else:
            res_dim = None
            res_amt = None

    item_id = (
        sku.item_id
        if sku is not None and sku.item_id is not None
        else (existing.item_id if existing is not None else None)
    )

    # Optionally train online pantry_usage ONLY for eligible explicit human reports.
    next_usage: PantryUsage | None = None
    if (
        allow_learning
        and existing is not None
        and status in ("have_enough", "empty")
        and existing.updated_at < observed_at
    ):
        if status == "empty":
            _, next_usage = note_level(
                existing,
                usage,
                on=on,
                observed_at=observed_at,
                calendar=calendar,
                coarse="tom",
                burn_per_week=burn_per_week,
                planned_dinner_units=planned_dinner_units,
                params=cfg,
            )
        elif units_milli is not None:
            _, next_usage = note_level(
                existing,
                usage,
                on=on,
                observed_at=observed_at,
                calendar=calendar,
                confirmed_units_milli=units_milli,
                burn_per_week=burn_per_week,
                planned_dinner_units=planned_dinner_units,
                params=cfg,
            )
        else:
            _, next_usage = note_level(
                existing,
                usage,
                on=on,
                observed_at=observed_at,
                calendar=calendar,
                coarse="har_nok",
                burn_per_week=burn_per_week,
                planned_dinner_units=planned_dinner_units,
                params=cfg,
            )

    if status == "empty":
        est_milli = 0
        conf_milli: int | None = 0
        eff_conf = confidence if confidence is not None else 1.0
    elif status == "discarded":
        est_milli = 0
        conf_milli = None
        eff_conf = confidence if confidence is not None else 0.90
    elif status == "low":
        est_milli = units_milli if units_milli is not None else 250
        conf_milli = None
        eff_conf = confidence if confidence is not None else 0.85
    else:  # have_enough
        if units_milli is not None:
            est_milli = units_milli
            conf_milli = units_milli
            eff_conf = confidence if confidence is not None else 0.95
        else:
            est_milli = 1000
            conf_milli = 1000
            eff_conf = confidence if confidence is not None else 0.85

    eff_conf = max(0.0, min(1.0, eff_conf))
    updated_entry = PantryEntry(
        concept_key=concept_key,
        estimated_units_milli=est_milli,
        confidence=eff_conf,
        updated_at=observed_at,
        item_id=item_id,
        residual_dimension=res_dim,
        residual_amount_milli=res_amt,
        last_confirmed_at=observed_at,
        confirmed_units_milli=conf_milli,
    )
    return updated_entry, next_usage


def select_stocktake_candidates(
    candidates: Sequence[tuple[InventorySku, int, float, date, datetime | None]],
    *,
    on: date,
    order_cadence_days: float,
    excluded_sku_ids: frozenset[SkuId] = frozenset(),
    human_managed_sku_ids: frozenset[SkuId] = frozenset(),
    params: InventoryParams | None = None,
) -> tuple[StocktakeCandidate, ...]:
    """Select and rank stocktake candidates per Spec 03 §4.1 item 8.

    Each tuple in `candidates` is:
        (sku, purchase_count, median_gap_days, last_purchased_on, last_confirmed_at)
    """
    cfg = params if params is not None else InventoryParams()
    selected: list[StocktakeCandidate] = []
    for sku, count, med_gap, last_purchased_on, last_confirmed_at in candidates:
        if sku.sku_id in excluded_sku_ids or sku.sku_id in human_managed_sku_ids:
            continue
        if sku.dept in _PERISHABLE_STOCKTAKE_DEPTS and sku.storage is not Storage.FROZEN:
            continue
        if (
            last_confirmed_at is not None
            and (on - last_confirmed_at.date()).days < cfg.stocktake_confirmed_within_days
        ):
            continue
        if count < cfg.stocktake_min_purchases:
            continue
        if med_gap <= order_cadence_days or med_gap <= 0.0:
            continue
        elapsed = (on - last_purchased_on).days
        overdue_ratio = elapsed / med_gap
        if not (cfg.stocktake_due_at_least <= overdue_ratio <= cfg.stocktake_abandoned_after_gaps):
            continue
        price_minor = sku.unit_price.amount_minor if sku.unit_price is not None else 0
        uncertainty = min(1.0, abs(overdue_ratio - 1.0) + 0.25)
        expected_cost = round(price_minor * uncertainty)
        selected.append(
            StocktakeCandidate(
                sku_id=sku.sku_id,
                concept_key=sku.concept_key,
                overdue_ratio=overdue_ratio,
                expected_mistake_cost_minor=expected_cost,
                last_purchased_on=last_purchased_on,
                reason=None,
            )
        )

    selected.sort(key=lambda c: (-c.expected_mistake_cost_minor, -c.overdue_ratio, c.sku_id))
    return tuple(selected[: cfg.stocktake_max_session])
