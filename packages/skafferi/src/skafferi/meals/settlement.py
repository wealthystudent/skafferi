# SPDX-License-Identifier: Apache-2.0

"""Post-order deterministic menu settlement for main orders only (Spec 03 §5.6)."""

from collections.abc import Mapping, Sequence
from datetime import date

from skafferi.identity.ids import SkuId
from skafferi.identity.purchases import PurchaseKind
from skafferi.identity.reason import Reason
from skafferi.meals.freshness import main_ingredient
from skafferi.meals.models import DinnerPlanEntry, MealSkuInfo, RecipeRecord


def _is_protein_covered(
    main_sku: MealSkuInfo,
    ordered_sku_ids: frozenset[SkuId],
    skus: Mapping[SkuId, MealSkuInfo],
    kind_equivalent_pairs: frozenset[tuple[SkuId, SkuId]],
) -> bool:
    if main_sku.sku_id in ordered_sku_ids:
        return True
    for oid in ordered_sku_ids:
        other = skus.get(oid)
        if other is None:
            continue
        if main_sku.item_id is not None and other.item_id == main_sku.item_id:
            return True
        pair = (main_sku.sku_id, oid) if main_sku.sku_id < oid else (oid, main_sku.sku_id)
        if pair in kind_equivalent_pairs:
            return True
    return False


def settle_menu(
    plan: Sequence[DinnerPlanEntry],
    recipes: Mapping[str, RecipeRecord],
    skus: Mapping[SkuId, MealSkuInfo],
    *,
    purchase_kind: PurchaseKind,
    ordered_sku_ids: frozenset[SkuId],
    ordered_recipe_ids: frozenset[str],
    kind_equivalent_pairs: frozenset[tuple[SkuId, SkuId]] = frozenset(),
    cycle_anchor_on: date,
) -> tuple[DinnerPlanEntry, ...]:
    """Settle planned dinners after a main_order (top_up and receipt ignored)."""
    if purchase_kind is not PurchaseKind.MAIN_ORDER:
        return tuple(plan)

    settled: list[DinnerPlanEntry] = []
    matched_recipes: set[str] = set()
    open_or_dropped_dates: list[int] = []

    for idx, entry in enumerate(sorted(plan, key=lambda e: e.plan_date)):
        if entry.recipe_id is None or entry.status in ("skipped", "cooked"):
            settled.append(entry)
            if entry.recipe_id is None and entry.status != "skipped":
                open_or_dropped_dates.append(idx)
            continue

        recipe = recipes.get(entry.recipe_id)
        kept = False
        if entry.recipe_id in ordered_recipe_ids:
            kept = True
            matched_recipes.add(entry.recipe_id)
        elif recipe is not None:
            main_sku = main_ingredient(recipe, skus)
            if main_sku is not None and _is_protein_covered(
                main_sku, ordered_sku_ids, skus, kind_equivalent_pairs
            ):
                kept = True
                matched_recipes.add(entry.recipe_id)
            else:
                non_basic = [ing for ing in recipe.ingredients if not ing.is_basic]
                if non_basic:
                    hits = sum(1 for ing in non_basic if ing.sku_id in ordered_sku_ids)
                    if (hits / len(non_basic)) >= 0.5:
                        kept = True
                        matched_recipes.add(entry.recipe_id)

        if kept:
            settled.append(
                DinnerPlanEntry(
                    plan_date=entry.plan_date,
                    cycle_anchor_on=entry.cycle_anchor_on,
                    recipe_id=entry.recipe_id,
                    status="accepted",
                    portions=entry.portions,
                    chosen_by=entry.chosen_by,
                    rating=entry.rating,
                    reason=entry.reason,
                )
            )
        else:
            open_or_dropped_dates.append(idx)
            settled.append(
                DinnerPlanEntry(
                    plan_date=entry.plan_date,
                    cycle_anchor_on=entry.cycle_anchor_on,
                    recipe_id=entry.recipe_id,
                    status="dropped",
                    portions=entry.portions,
                    chosen_by=entry.chosen_by,
                    rating=entry.rating,
                    reason=Reason("meals.dinner_dropped_unordered"),
                )
            )

    # Slot unscheduled recipes present in purchase_recipe into dropped or open evenings.
    unscheduled = sorted(rid for rid in ordered_recipe_ids if rid not in matched_recipes)
    for rid, slot_idx in zip(unscheduled, open_or_dropped_dates, strict=False):
        target = settled[slot_idx]
        settled[slot_idx] = DinnerPlanEntry(
            plan_date=target.plan_date,
            cycle_anchor_on=cycle_anchor_on,
            recipe_id=rid,
            status="accepted",
            portions=target.portions,
            chosen_by="household",
            rating=None,
            reason=None,
        )

    return tuple(settled)
