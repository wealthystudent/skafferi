# SPDX-License-Identifier: Apache-2.0

"""Freshness scheduling and thaw reminders over canonical Dept & Storage (Spec 03 §5.2)."""

from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from typing import Final

from skafferi.identity.ids import SkuId
from skafferi.identity.reason import Reason
from skafferi.identity.taxonomy import Dept, Storage
from skafferi.meals.models import (
    DinnerPlanEntry,
    MealSkuInfo,
    RecipeRecord,
    ThawReminder,
)

GOOD_FOR_EVENINGS: Final[dict[Dept, int]] = {
    Dept.FISH: 2,
    Dept.MEAT: 3,
    Dept.PLANT_PROTEIN: 5,
}
_PROTEIN_DEPTS: Final[frozenset[Dept]] = frozenset(GOOD_FOR_EVENINGS)


def main_ingredient(
    recipe: RecipeRecord,
    skus: Mapping[SkuId, MealSkuInfo],
) -> MealSkuInfo | None:
    """Return the first non-basic ingredient in FISH, MEAT, or PLANT_PROTEIN."""
    for ing in recipe.ingredients:
        if ing.is_basic:
            continue
        sku = skus.get(ing.sku_id)
        if sku is not None and sku.dept in _PROTEIN_DEPTS:
            return sku
    return None


def evenings_it_keeps(
    recipe: RecipeRecord,
    skus: Mapping[SkuId, MealSkuInfo],
) -> tuple[int | None, MealSkuInfo | None]:
    """Return (max_evenings_after_delivery | None, main_sku).

    Always checks `sku.storage is Storage.FROZEN` (never `sku.dept == Dept.FROZEN`).
    """
    main_sku = main_ingredient(recipe, skus)
    if main_sku is None:
        return None, None
    if main_sku.storage is Storage.FROZEN:
        return None, main_sku
    return GOOD_FOR_EVENINGS.get(main_sku.dept), main_sku


def _is_movable(entry: DinnerPlanEntry, pinned_weekdays: frozenset[int]) -> bool:
    if entry.recipe_id is None:
        return False
    if entry.status not in ("proposed", "accepted"):
        return False
    if entry.chosen_by == "household":
        return False
    if entry.portions is not None:
        return False
    return entry.plan_date.weekday() not in pinned_weekdays


def arrange_freshness(
    entries: Sequence[DinnerPlanEntry],
    recipes: Mapping[str, RecipeRecord],
    skus: Mapping[SkuId, MealSkuInfo],
    *,
    cycle_anchor_on: date,
    pinned_weekdays: frozenset[int] = frozenset(),
    max_prep_by_date: Mapping[date, int] | None = None,
) -> tuple[tuple[DinnerPlanEntry, ...], tuple[ThawReminder, ...]]:
    """Reorder movable dinners so perishables land within shelf life; emit thaw reminders."""
    items = sorted(entries, key=lambda e: e.plan_date)
    movable_indices = [i for i, e in enumerate(items) if _is_movable(e, pinned_weekdays)]

    def _keeps_of(entry: DinnerPlanEntry) -> int | None:
        if entry.recipe_id is None:
            return None
        rec = recipes.get(entry.recipe_id)
        if rec is None:
            return None
        keeps, _ = evenings_it_keeps(rec, skus)
        return keeps

    def _fits_evening(entry: DinnerPlanEntry, day: date) -> bool:
        limit = max_prep_by_date.get(day) if max_prep_by_date is not None else None
        rec = recipes.get(entry.recipe_id) if entry.recipe_id is not None else None
        return limit is None or rec is None or rec.prep_minutes is None or rec.prep_minutes <= limit

    # Sort movable assignments by keeps ASC so fish lands first.
    ordered_by_keeps = sorted(
        movable_indices,
        key=lambda idx: (
            999 if (k := _keeps_of(items[idx])) is None else k,
            items[idx].recipe_id or "",
            items[idx].plan_date,
        ),
    )

    slots = list(items)
    for idx in ordered_by_keeps:
        entry = slots[idx]
        keeps = _keeps_of(entry)
        if keeps is None:
            continue
        age = (entry.plan_date - cycle_anchor_on).days
        if age <= keeps:
            continue
        # Find earliest movable slot satisfying both dinners' freshness limits.
        swap_target: int | None = None
        for cand_idx in movable_indices:
            if cand_idx == idx:
                continue
            cand_entry = slots[cand_idx]
            cand_age = (cand_entry.plan_date - cycle_anchor_on).days
            if cand_age > keeps:
                continue
            if not _fits_evening(entry, cand_entry.plan_date) or not _fits_evening(
                cand_entry, entry.plan_date
            ):
                continue
            cand_keeps = _keeps_of(cand_entry)
            if (cand_keeps is None or age <= cand_keeps) and (
                swap_target is None or cand_entry.plan_date < slots[swap_target].plan_date
            ):
                swap_target = cand_idx
        if swap_target is not None:
            a = slots[idx]
            b = slots[swap_target]
            slots[idx] = DinnerPlanEntry(
                plan_date=a.plan_date,
                cycle_anchor_on=a.cycle_anchor_on,
                recipe_id=b.recipe_id,
                status=b.status,
                portions=b.portions,
                chosen_by=b.chosen_by,
                rating=b.rating,
                reason=Reason("meals.freshness_moved"),
            )
            slots[swap_target] = DinnerPlanEntry(
                plan_date=b.plan_date,
                cycle_anchor_on=b.cycle_anchor_on,
                recipe_id=a.recipe_id,
                status=a.status,
                portions=a.portions,
                chosen_by=a.chosen_by,
                rating=a.rating,
                reason=Reason("meals.freshness_moved"),
            )

    reminders: list[ThawReminder] = []
    for entry in slots:
        if entry.recipe_id is None or entry.status in ("skipped", "dropped"):
            continue
        rec = recipes.get(entry.recipe_id)
        if rec is None:
            continue
        _, main_sku = evenings_it_keeps(rec, skus)
        if main_sku is not None and main_sku.storage is Storage.FROZEN:
            reminders.append(
                ThawReminder(
                    plan_date=entry.plan_date,
                    remind_on=entry.plan_date - timedelta(days=1),
                    recipe_id=entry.recipe_id,
                    sku_id=main_sku.sku_id,
                    reason=Reason("meals.thaw_main_ingredient", {"ingredient": main_sku.name}),
                )
            )
    return tuple(slots), tuple(reminders)
