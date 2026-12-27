# SPDX-License-Identifier: Apache-2.0

"""Unified chronological stock allocation ledger across own and store dinners."""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime

from skafferi.identity.ids import ItemId, SkuId
from skafferi.identity.quantity import Dimension
from skafferi.identity.reason import Reason
from skafferi.identity.taxonomy import Dept, Storage
from skafferi.inventory.models import InventoryParams, PantryEntry
from skafferi.meals.models import (
    DinnerIngredientNeed,
    DinnerPlanEntry,
    MealSkuInfo,
    RecipeHabitStat,
    RecipeRecord,
)
from skafferi.meals.scaling import (
    CUPBOARD_SHARE,
    HABIT_MAX_SMOOTHED_SHARE,
    HABIT_MIN_RECIPES,
    UNSEEN_CEILING,
    WHOLE_UNIT_SLACK,
)
from skafferi.presence import PresenceCalendar

_FRESH_DEPTS = frozenset({Dept.FISH, Dept.MEAT, Dept.PRODUCE, Dept.BAKERY})


@dataclass(slots=True)
class _LedgerSlot:
    entry: PantryEntry
    units_milli: int
    confirmed_units_milli: int | None
    residual_dimension: Dimension | None
    residual_amount_milli: int | None
    residual_observed_at: datetime
    was_confirmed_empty: bool


@dataclass(frozen=True, slots=True)
class DinnerAllocationResult:
    """Dinner ingredient needs plus exact unallocated pantry stock for composer Stage 8/9."""

    needs: tuple[DinnerIngredientNeed, ...]
    remaining_pantry: Mapping[str, PantryEntry]


def _raw_needed_units(
    portion_quantity_milli: int,
    portions: float,
    *,
    historical_max_units: float | None = None,
    is_own_recipe: bool = False,
) -> float:
    per_portion = portion_quantity_milli / 1000.0
    if per_portion <= 0.0:
        return 1.0
    needed = per_portion * max(0.5, portions)
    # Whole packs per portion are a store data quirk, unless the household wrote it itself.
    if per_portion >= 1.0 and not is_own_recipe:
        cap = max(UNSEEN_CEILING, historical_max_units or 0.0)
        needed = min(needed, cap)
    return needed


def _is_habit_skipped(concept_key: str, habits: Mapping[str, RecipeHabitStat] | None) -> bool:
    if habits is None:
        return False
    stat = habits.get(concept_key)
    if stat is None or stat.asked < HABIT_MIN_RECIPES or stat.bought > 0:
        return False
    smoothed = (stat.bought + 1.0) / (stat.asked + 2.0)
    return smoothed <= HABIT_MAX_SMOOTHED_SHARE


def _freshness_ceiling_days(
    sku: MealSkuInfo | None,
    *,
    is_photo_confirmed: bool,
    params: InventoryParams,
) -> int:
    if sku is None:
        return (
            params.photo_fresh_max_days if is_photo_confirmed else params.chilled_residual_max_days
        )
    if sku.storage in (Storage.AMBIENT, Storage.FROZEN):
        return int(params.max_stale_after_days)
    if sku.dept in _FRESH_DEPTS:
        return params.photo_fresh_max_days
    return params.chilled_residual_max_days


def _is_fresh_on(observed_at: datetime, plan_date: date, max_days: int) -> bool:
    """Return True iff stock existed on or before plan_date and has not expired by plan_date."""
    obs_date = observed_at.date()
    if obs_date > plan_date:
        return False
    return (plan_date - obs_date).days <= max_days


def _deduct_units(slot: _LedgerSlot, used_units_milli: int, sku: MealSkuInfo | None) -> None:
    if used_units_milli <= 0:
        return
    slot.units_milli = max(0, slot.units_milli - used_units_milli)
    if slot.confirmed_units_milli is not None:
        slot.confirmed_units_milli = max(0, slot.confirmed_units_milli - used_units_milli)
    if (
        slot.residual_dimension is not None
        and slot.residual_amount_milli is not None
        and sku is not None
        and sku.quantity is not None
        and sku.quantity.dimension is slot.residual_dimension
    ):
        used_measure = sku.quantity.for_units(used_units_milli).amount_milli
        slot.residual_amount_milli = max(0, slot.residual_amount_milli - used_measure)


def _deduct_measure(slot: _LedgerSlot, needed_measure_milli: int, sku: MealSkuInfo) -> None:
    """Debit one canonical measure and derive matching pack-unit equivalent from the same debit."""
    if needed_measure_milli <= 0 or sku.quantity is None:
        return
    if slot.residual_amount_milli is not None:
        slot.residual_amount_milli = max(0, slot.residual_amount_milli - needed_measure_milli)
    pack_milli = max(1, sku.quantity.amount_milli)
    used_units_milli = round((needed_measure_milli / pack_milli) * 1000.0)
    slot.units_milli = max(0, slot.units_milli - used_units_milli)
    if slot.confirmed_units_milli is not None:
        slot.confirmed_units_milli = max(0, slot.confirmed_units_milli - used_units_milli)


def allocate_dinner_stock(
    plan: Sequence[DinnerPlanEntry],
    recipes: Mapping[str, RecipeRecord],
    skus: Mapping[SkuId, MealSkuInfo],
    calendar: PresenceCalendar,
    *,
    pantry: Mapping[str, PantryEntry] | None = None,
    default_portions: float | None = None,
    known_recent_item_ids: frozenset[ItemId] = frozenset(),
    known_recent_categories: frozenset[str] = frozenset(),
    historical_max_by_sku: Mapping[SkuId, float] | None = None,
    recipe_habits: Mapping[str, RecipeHabitStat] | None = None,
    hard_allergen_active: bool = False,
    allowed_sku_ids: frozenset[SkuId] | None = None,
    photo_confirmed_concepts: frozenset[str] = frozenset(),
    stock_exact_sku: Mapping[str, SkuId | None] | None = None,
    residual_observed_at: Mapping[str, datetime] | None = None,
    params: InventoryParams | None = None,
) -> DinnerAllocationResult:
    """Allocate tracked pantry stock chronologically across own and store dinners.

    Guarantees:
    - Hard allergen check runs on EVERY ingredient, including `is_basic` ingredients, so blocked
      or `ASK` ingredients can never silently bypass Composer Stage 11-13 via `at_home=True`.
    - Under hard allergen rules, stock may cover a dinner ingredient ONLY when the latest stock
      lot identifies the exact `SkuId` AND that SKU has a current `ALLOW` verdict.
    - Stock observed after `plan_date` cannot cover an earlier dinner.
    - One canonical ledger shared across own and store dinners ordered chronologically.
    """
    cfg = params if params is not None else InventoryParams()
    pantry_map = pantry or {}
    res_obs_map = residual_observed_at or {}
    ledger: dict[str, _LedgerSlot] = {}
    for concept, p_entry in pantry_map.items():
        was_empty = (
            p_entry.confirmed_units_milli is not None
            and p_entry.confirmed_units_milli == 0
            and p_entry.last_confirmed_at is not None
            and p_entry.last_confirmed_at >= p_entry.updated_at
        )
        ledger[concept] = _LedgerSlot(
            entry=p_entry,
            units_milli=p_entry.estimated_units_milli,
            confirmed_units_milli=p_entry.confirmed_units_milli,
            residual_dimension=p_entry.residual_dimension,
            residual_amount_milli=p_entry.residual_amount_milli,
            residual_observed_at=res_obs_map.get(concept, p_entry.updated_at),
            was_confirmed_empty=was_empty,
        )

    def _sku_allowed(sku_id: SkuId) -> bool:
        if not hard_allergen_active:
            return True
        return allowed_sku_ids is not None and sku_id in allowed_sku_ids

    def _stock_allergen_ok(sku_id: SkuId, concept_key: str) -> bool:
        if not hard_allergen_active:
            return True
        if not _sku_allowed(sku_id):
            return False
        if stock_exact_sku is None:
            return False
        return stock_exact_sku.get(concept_key) == sku_id

    needs: list[DinnerIngredientNeed] = []
    ordered_plan = sorted(plan, key=lambda e: (e.plan_date, e.recipe_id or ""))

    for entry in ordered_plan:
        if entry.recipe_id is None or entry.status in ("skipped", "dropped", "cooked"):
            continue
        recipe = recipes.get(entry.recipe_id)
        if recipe is None:
            continue
        portions = (
            entry.portions
            if entry.portions is not None
            else calendar.dinner_portions(
                entry.plan_date,
                default_portions if default_portions is not None else recipe.default_portions,
            )
        )
        is_own = recipe.source == "own"

        for ing in sorted(recipe.ingredients, key=lambda i: i.sku_id):
            sku = skus.get(ing.sku_id)
            if ing.is_basic:
                # CRITICAL: never bypass hard allergen gate for basic ingredients!
                if not _sku_allowed(ing.sku_id):
                    needs.append(
                        DinnerIngredientNeed(
                            plan_date=entry.plan_date,
                            recipe_id=recipe.recipe_id,
                            recipe_title=recipe.title,
                            source=recipe.source,
                            sku_id=ing.sku_id,
                            quantity_milli=1000,
                            at_home=False,
                            reason=Reason("meals.dinner_ingredient", {"dinner": recipe.title}),
                            from_recipe_id=recipe.recipe_id,
                        )
                    )
                    continue
                needs.append(
                    DinnerIngredientNeed(
                        plan_date=entry.plan_date,
                        recipe_id=recipe.recipe_id,
                        recipe_title=recipe.title,
                        source=recipe.source,
                        sku_id=ing.sku_id,
                        quantity_milli=0,
                        at_home=True,
                        reason=Reason("meals.ingredient_basic_at_home"),
                        from_recipe_id=recipe.recipe_id,
                    )
                )
                continue

            hist_max = historical_max_by_sku.get(ing.sku_id) if historical_max_by_sku else None
            raw_needed = _raw_needed_units(
                ing.portion_quantity_milli,
                portions,
                historical_max_units=hist_max,
                is_own_recipe=recipe.source == "own",
            )
            units = max(1, math.ceil(round(raw_needed - WHOLE_UNIT_SLACK, 6)))
            units_milli_needed = units * 1000
            concept_key = sku.concept_key if sku is not None else ""
            slot = ledger.get(concept_key) if concept_key else None
            is_photo = concept_key in photo_confirmed_concepts
            max_days = _freshness_ceiling_days(sku, is_photo_confirmed=is_photo, params=cfg)
            slot_fresh = slot is not None and _is_fresh_on(
                slot.entry.updated_at, entry.plan_date, max_days
            )
            res_fresh = slot is not None and _is_fresh_on(
                slot.residual_observed_at, entry.plan_date, max_days
            )

            # Check whether a tracked same-dimension typed residual exists (own + store).
            has_same_dim_res = (
                slot is not None
                and res_fresh
                and sku is not None
                and sku.quantity is not None
                and slot.residual_dimension is sku.quantity.dimension
                and slot.residual_amount_milli is not None
            )
            needed_measure_milli = 0
            if has_same_dim_res and sku is not None and sku.quantity is not None:
                if ing.measure_per_portion_milli is not None:
                    needed_measure_milli = round(ing.measure_per_portion_milli * max(0.5, portions))
                else:
                    needed_measure_milli = sku.quantity.for_units(
                        round(raw_needed * 1000.0)
                    ).amount_milli
            has_insufficient_residual = bool(
                has_same_dim_res
                and slot is not None
                and slot.residual_amount_milli is not None
                and needed_measure_milli > 0
                and slot.residual_amount_milli < needed_measure_milli
            )

            # Own dinners: require fresh explicit confirmation >= needed units, allergen-safe exact
            # SKU, and no insufficient typed residual contradicting it.
            if is_own:
                if (
                    slot is not None
                    and slot_fresh
                    and not has_insufficient_residual
                    and slot.confirmed_units_milli is not None
                    and slot.confirmed_units_milli >= units_milli_needed
                    and _stock_allergen_ok(ing.sku_id, concept_key)
                ):
                    if (
                        has_same_dim_res
                        and sku is not None
                        and needed_measure_milli > 0
                        and slot.residual_amount_milli is not None
                        and slot.residual_amount_milli >= needed_measure_milli
                    ):
                        _deduct_measure(slot, needed_measure_milli, sku)
                    else:
                        _deduct_units(slot, units_milli_needed, sku)
                    needs.append(
                        DinnerIngredientNeed(
                            plan_date=entry.plan_date,
                            recipe_id=recipe.recipe_id,
                            recipe_title=recipe.title,
                            source=recipe.source,
                            sku_id=ing.sku_id,
                            quantity_milli=0,
                            at_home=True,
                            reason=Reason("inventory.f13_residual_covered"),
                            from_recipe_id=recipe.recipe_id,
                        )
                    )
                    continue
                needs.append(
                    DinnerIngredientNeed(
                        plan_date=entry.plan_date,
                        recipe_id=recipe.recipe_id,
                        recipe_title=recipe.title,
                        source=recipe.source,
                        sku_id=ing.sku_id,
                        quantity_milli=units_milli_needed,
                        at_home=False,
                        reason=Reason("meals.dinner_ingredient", {"dinner": recipe.title}),
                        from_recipe_id=recipe.recipe_id,
                    )
                )
                continue

            # Store dinners: 1) Typed F13 residual deduction (same dimension, fresh at plan_date).
            if (
                has_same_dim_res
                and slot is not None
                and sku is not None
                and slot.residual_amount_milli is not None
                and needed_measure_milli > 0
                and slot.residual_amount_milli >= needed_measure_milli
                and _stock_allergen_ok(ing.sku_id, concept_key)
            ):
                _deduct_measure(slot, needed_measure_milli, sku)
                needs.append(
                    DinnerIngredientNeed(
                        plan_date=entry.plan_date,
                        recipe_id=recipe.recipe_id,
                        recipe_title=recipe.title,
                        source=recipe.source,
                        sku_id=ing.sku_id,
                        quantity_milli=0,
                        at_home=True,
                        reason=Reason("inventory.f13_residual_covered"),
                        from_recipe_id=recipe.recipe_id,
                    )
                )
                continue

            # Store dinners: 2) Explicit fresh whole-pack confirmation (when no insufficient
            # typed residual contradicts it).
            if (
                slot is not None
                and slot_fresh
                and not has_insufficient_residual
                and slot.entry.last_confirmed_at is not None
                and slot.entry.last_confirmed_at >= slot.entry.updated_at
                and slot.confirmed_units_milli is not None
                and slot.confirmed_units_milli >= units_milli_needed
                and _stock_allergen_ok(ing.sku_id, concept_key)
            ):
                _deduct_units(slot, units_milli_needed, sku)
                needs.append(
                    DinnerIngredientNeed(
                        plan_date=entry.plan_date,
                        recipe_id=recipe.recipe_id,
                        recipe_title=recipe.title,
                        source=recipe.source,
                        sku_id=ing.sku_id,
                        quantity_milli=0,
                        at_home=True,
                        reason=Reason("inventory.f13_residual_covered"),
                        from_recipe_id=recipe.recipe_id,
                    )
                )
                continue

            # Store dinners: 3) Cupboard-share fallback (blocked if tracked residual was
            # explicitly insufficient; requires allergen safety).
            if (
                sku is not None
                and not has_insufficient_residual
                and raw_needed <= CUPBOARD_SHARE
                and (sku.storage is not Storage.CHILLED or sku.dept not in _FRESH_DEPTS)
                and _sku_allowed(ing.sku_id)
            ):
                in_pantry = (
                    slot is not None
                    and slot_fresh
                    and slot.units_milli >= 350
                    and _stock_allergen_ok(ing.sku_id, concept_key)
                )
                known_item = sku.item_id is not None and sku.item_id in known_recent_item_ids
                known_cat = (
                    sku.store_category_key is not None
                    and sku.store_category_key in known_recent_categories
                )
                if in_pantry or (not hard_allergen_active and (known_item or known_cat)):
                    if in_pantry and slot is not None:
                        _deduct_units(slot, round(raw_needed * 1000.0), sku)
                    needs.append(
                        DinnerIngredientNeed(
                            plan_date=entry.plan_date,
                            recipe_id=recipe.recipe_id,
                            recipe_title=recipe.title,
                            source=recipe.source,
                            sku_id=ing.sku_id,
                            quantity_milli=0,
                            at_home=True,
                            reason=Reason("meals.ingredient_basic_at_home"),
                            from_recipe_id=recipe.recipe_id,
                        )
                    )
                    continue

            # Store dinners: 4) Store-recipe habit auto-skip.
            if (
                concept_key
                and _is_habit_skipped(concept_key, recipe_habits)
                and _sku_allowed(ing.sku_id)
            ):
                needs.append(
                    DinnerIngredientNeed(
                        plan_date=entry.plan_date,
                        recipe_id=recipe.recipe_id,
                        recipe_title=recipe.title,
                        source=recipe.source,
                        sku_id=ing.sku_id,
                        quantity_milli=0,
                        at_home=True,
                        reason=Reason("meals.ingredient_habit_skipped"),
                        from_recipe_id=recipe.recipe_id,
                    )
                )
                continue

            needs.append(
                DinnerIngredientNeed(
                    plan_date=entry.plan_date,
                    recipe_id=recipe.recipe_id,
                    recipe_title=recipe.title,
                    source=recipe.source,
                    sku_id=ing.sku_id,
                    quantity_milli=units_milli_needed,
                    at_home=False,
                    reason=Reason("meals.dinner_ingredient", {"dinner": recipe.title}),
                    from_recipe_id=recipe.recipe_id,
                )
            )

    remaining_pantry: dict[str, PantryEntry] = {}
    for concept, slot in ledger.items():
        next_conf: int | None
        if slot.was_confirmed_empty:
            next_conf = 0
        elif slot.confirmed_units_milli is not None and slot.confirmed_units_milli > 0:
            next_conf = slot.confirmed_units_milli
        else:
            next_conf = None
        remaining_pantry[concept] = PantryEntry(
            concept_key=slot.entry.concept_key,
            estimated_units_milli=slot.units_milli,
            confidence=slot.entry.confidence,
            updated_at=slot.entry.updated_at,
            item_id=slot.entry.item_id,
            residual_dimension=slot.residual_dimension,
            residual_amount_milli=slot.residual_amount_milli,
            last_confirmed_at=slot.entry.last_confirmed_at,
            confirmed_units_milli=next_conf,
        )

    return DinnerAllocationResult(needs=tuple(needs), remaining_pantry=remaining_pantry)
