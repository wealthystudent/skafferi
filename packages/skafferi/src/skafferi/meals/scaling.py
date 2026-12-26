# SPDX-License-Identifier: Apache-2.0

"""Portion scaling, Oda recipe quirks, and F13 residual-pack deduction (Spec 03 §5.3)."""

import math
from collections.abc import Mapping, Sequence
from datetime import date

from skafferi.identity.cart_contract import PantryResidual
from skafferi.identity.ids import ItemId, SkuId
from skafferi.identity.quantity import Dimension
from skafferi.identity.reason import Reason
from skafferi.identity.taxonomy import Dept, Storage
from skafferi.meals.models import (
    DinnerIngredientNeed,
    DinnerPlanEntry,
    MealSkuInfo,
    RecipeHabitStat,
    RecipeRecord,
)
from skafferi.presence import PresenceCalendar

UNSEEN_CEILING: float = 2.0
WHOLE_UNIT_SLACK: float = 0.1
CUPBOARD_SHARE: float = 1.0 / 3.0
HABIT_MIN_RECIPES: int = 3
HABIT_MAX_SMOOTHED_SHARE: float = 0.20
KNOWN_FOR_DAYS: int = 365

_FRESH_DEPTS = frozenset({Dept.FISH, Dept.MEAT, Dept.PRODUCE, Dept.BAKERY})


def scale_ingredient_units(
    portion_quantity_milli: int,
    portions: float,
    *,
    is_basic: bool,
    historical_max_units: float | None = None,
) -> int:
    """Scale one ingredient to whole sale units guarding Oda's 0 and >=1 quirks."""
    if is_basic:
        return 0
    per_portion = portion_quantity_milli / 1000.0
    if per_portion <= 0.0:
        needed = 1.0
    else:
        needed = per_portion * max(0.5, portions)
        if per_portion >= 1.0:
            cap = max(UNSEEN_CEILING, historical_max_units or 0.0)
            needed = min(needed, cap)
    return max(1, math.ceil(round(needed - WHOLE_UNIT_SLACK, 6)))


def _raw_needed_units(
    portion_quantity_milli: int,
    portions: float,
    *,
    historical_max_units: float | None = None,
) -> float:
    per_portion = portion_quantity_milli / 1000.0
    if per_portion <= 0.0:
        return 1.0
    needed = per_portion * max(0.5, portions)
    if per_portion >= 1.0:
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


def compute_dinner_needs(
    plan: Sequence[DinnerPlanEntry],
    recipes: Mapping[str, RecipeRecord],
    skus: Mapping[SkuId, MealSkuInfo],
    calendar: PresenceCalendar,
    *,
    default_portions: float = 4.0,
    residuals: Sequence[PantryResidual] = (),
    pantry_units_milli: Mapping[str, int] | None = None,
    pantry_confirmed_milli: Mapping[str, int] | None = None,
    known_recent_item_ids: frozenset[ItemId] = frozenset(),
    known_recent_categories: frozenset[str] = frozenset(),
    historical_max_by_sku: Mapping[SkuId, float] | None = None,
    recipe_habits: Mapping[str, RecipeHabitStat] | None = None,
) -> tuple[DinnerIngredientNeed, ...]:
    """Expand active planned dinners into typed ingredient needs with sequential F13 deduction."""
    # Mutable remaining F13 residuals keyed by (concept_key, dimension)
    remaining_res: dict[tuple[str, Dimension], int] = {}
    for res in residuals:
        key = (res.concept_key, res.dimension)
        remaining_res[key] = remaining_res.get(key, 0) + res.amount_milli

    needs: list[DinnerIngredientNeed] = []
    ordered_plan = sorted(plan, key=lambda e: e.plan_date)

    for entry in ordered_plan:
        if entry.recipe_id is None or entry.status in ("skipped", "dropped", "cooked"):
            continue
        recipe = recipes.get(entry.recipe_id)
        if recipe is None:
            continue
        portions = (
            entry.portions
            if entry.portions is not None
            else (
                calendar.present_portions(entry.plan_date)
                if calendar.resolve(entry.plan_date).source != "default"
                else default_portions
            )
        )
        is_own = recipe.source == "own"

        for ing in sorted(recipe.ingredients, key=lambda i: i.sku_id):
            sku = skus.get(ing.sku_id)
            if ing.is_basic:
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
            )
            units = max(1, math.ceil(round(raw_needed - WHOLE_UNIT_SLACK, 6)))
            concept_key = sku.concept_key if sku is not None else ""

            # Own dinners: only skip on explicit pantry confirmation >= needed.
            if is_own:
                if (
                    pantry_confirmed_milli is not None
                    and concept_key
                    and pantry_confirmed_milli.get(concept_key, 0) >= units * 1000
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
                        quantity_milli=units * 1000,
                        at_home=False,
                        reason=Reason("meals.dinner_ingredient", {"dinner": recipe.title}),
                        from_recipe_id=recipe.recipe_id,
                    )
                )
                continue

            # Typed F13 residual-pack deduction (same-dimension only, allocated at most once).
            if sku is not None and sku.quantity is not None:
                res_key = (sku.concept_key, sku.quantity.dimension)
                avail_milli = remaining_res.get(res_key, 0)
                if ing.measure_per_portion_milli is not None:
                    needed_measure_milli = round(ing.measure_per_portion_milli * max(0.5, portions))
                else:
                    needed_measure_milli = sku.quantity.for_units(
                        round(raw_needed * 1000.0)
                    ).amount_milli
                if avail_milli >= needed_measure_milli and needed_measure_milli > 0:
                    remaining_res[res_key] = avail_milli - needed_measure_milli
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

            # Cupboard share fallback when residual_amount_milli is unavailable.
            if (
                sku is not None
                and raw_needed <= CUPBOARD_SHARE
                and (sku.storage is not Storage.CHILLED or sku.dept not in _FRESH_DEPTS)
            ):
                in_pantry = (
                    pantry_units_milli is not None
                    and pantry_units_milli.get(sku.concept_key, 0) >= 350
                )
                known_item = sku.item_id is not None and sku.item_id in known_recent_item_ids
                known_cat = (
                    sku.store_category_key is not None
                    and sku.store_category_key in known_recent_categories
                )
                if in_pantry or known_item or known_cat:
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

            # Store-recipe habit auto-skip.
            if concept_key and _is_habit_skipped(concept_key, recipe_habits):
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
                    quantity_milli=units * 1000,
                    at_home=False,
                    reason=Reason("meals.dinner_ingredient", {"dinner": recipe.title}),
                    from_recipe_id=recipe.recipe_id,
                )
            )
    return tuple(needs)


def days_since_used(last_used_on: date | None, on: date) -> int:
    if last_used_on is None:
        return KNOWN_FOR_DAYS
    return max(0, (on - last_used_on).days)
