# SPDX-License-Identifier: Apache-2.0

"""MealsService: dinners, recipes, freshness, F18 edits, dinner pages, and fallback planning."""

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from typing import Final, Literal, cast

from skafferi.identity.allergens import AllergenVerdict, Eu14Allergen
from skafferi.identity.household import HouseholdRule, RuleKind, RuleMatchOn, RuleSeverity
from skafferi.identity.ids import HouseholdId, SkuId, StoreKey
from skafferi.identity.quantity import CORE_PACK_UNITS, Dimension, Quantity
from skafferi.identity.taxonomy import Dept, RawCategoryContext, Storage
from skafferi.meals.editing import resolve_edit_ingredient
from skafferi.meals.fallback import plan_fallback
from skafferi.meals.freshness import arrange_freshness
from skafferi.meals.models import (
    AmbiguousIngredientError,
    DinnerPlanEntry,
    DinnerRating,
    DinnerStatus,
    MealSkuInfo,
    RecipeIngredient,
    RecipeRecord,
    RecurringMealRecord,
)
from skafferi.presence import PresenceCalendar
from skafferi.providers.context import ProviderHandle
from skafferi.services.cycles import (
    BOUGHT_BY_KEY,
    BOUGHT_PORTIONS_KEY,
    MAX_HORIZON_DAYS,
    CycleWindow,
    bought_portions,
    cycle_for_dinner,
    is_dinner_wanted,
    list_week_dinners,
    list_weekly_orders,
    load_presence_calendar,
    resolve_cycle_window,
    usual_cycle_days,
)
from skafferi.services.guards import ServiceError, ServiceGuards
from skafferi.services.recipes import RecipeService
from skafferi.store.cart_repo import (
    SqliteCartSyncStore,
    evaluate_skus_hard_rules,
    get_sku_by_id,
    get_skus_by_ids,
    upsert_sku_record,
)
from skafferi.store.db import Database
from skafferi.store.domain_repo import (
    StoredDinnerPlanRow,
    StoredRecipe,
    get_active_schedule_override,
    get_dinner_page_row,
    get_dinner_plan_row,
    get_dinner_plan_with_recipe,
    get_recipe,
    get_recipes_by_ids,
    list_active_recurring_meals,
    list_active_rules,
    list_active_settings,
    list_dinner_plan_range,
    list_dinner_plan_with_recipes_range,
    mark_dinner_cooked,
    rate_dinner_plan_row,
    search_stored_recipes,
    unmark_recipe_used,
    upsert_dinner_page_row,
    upsert_dinner_plan_row,
    upsert_presence_slot,
    upsert_recipe,
    upsert_written_recipe,
    with_swaps,
)
from skafferi.store.poll_state import is_capability_probed_ok
from skafferi.store.sql import (
    SQL_DINNER_PAGES_FORGET_REF,
    SQL_DINNER_PAGES_LIST_OURS,
    SQL_REPLAY_RECIPES_ALL,
    SQL_SKU_LIST_FOR_STORE,
)

_NOT_COOKING: Final[tuple[str, ...]] = ("skipped", "dropped")
_MAX_PORTIONS: Final[float] = 100.0
# The deterministic planner avoids repeating what was on the table this recently.
_RECENT_DINNER_DAYS: Final[int] = 28
# Without an order for this long, the household shops somewhere else.
_ORDERS_ONLINE_DAYS: Final[int] = 14


def _checked_portions(raw: object) -> float | None:
    if raw is None:
        return None
    try:
        portions = float(str(raw))
    except ValueError:
        portions = 0.0
    if not 0.0 < portions <= _MAX_PORTIONS:
        raise ServiceError(
            "meals.invalid_portions",
            f"Portions must be above 0 and at most {_MAX_PORTIONS:g}, got {raw!r}",
        )
    return portions


def _parse_recipe_ingredients(
    raw_list: Sequence[Mapping[str, object]],
) -> tuple[RecipeIngredient, ...]:
    out: list[RecipeIngredient] = []
    for item in raw_list:
        raw_sid = item.get("sku_id")
        if not isinstance(raw_sid, int):
            continue
        raw_qty = item.get("portion_quantity_milli", 1_000)
        qty_milli = (
            int(raw_qty) if isinstance(raw_qty, (int, float)) and int(raw_qty) > 0 else 1_000
        )
        out.append(
            RecipeIngredient(
                sku_id=SkuId(raw_sid),
                name=str(item.get("name") or f"SKU {raw_sid}"),
                portion_quantity_milli=qty_milli,
                is_basic=bool(item.get("is_basic", False)),
            )
        )
    return tuple(out)


def _selection_date(item: Mapping[str, object]) -> date:
    raw = item.get("plan_date")
    try:
        return raw if isinstance(raw, date) else date.fromisoformat(str(raw))
    except ValueError as exc:
        raise ServiceError(
            "meals.invalid_date", f"plan_date must be an ISO date, not {raw!r}"
        ) from exc


def _checked_ingredients(raw: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    """Ingredients as they are stored; one that could never be bought is refused, not ignored."""
    out: list[dict[str, object]] = []
    for idx, item in enumerate(raw):
        entry = dict(item)
        sku_id = entry.get("sku_id")
        if isinstance(sku_id, str) and sku_id.strip().isdecimal():
            sku_id = int(sku_id)
        if isinstance(sku_id, bool) or not (sku_id is None or isinstance(sku_id, int)):
            raise ServiceError(
                "meals.invalid_ingredient", f"Ingredient {idx + 1}: sku_id must be an integer"
            )
        entry["sku_id"] = sku_id
        for key in ("portion_quantity_milli", "measure_per_portion_milli", "quantity"):
            value = entry.get(key)
            if value is None:
                entry.pop(key, None)
            elif (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ServiceError(
                    "meals.invalid_ingredient", f"Ingredient {idx + 1}: {key} must be above zero"
                )
            elif key != "quantity":
                entry[key] = round(value)
        out.append(entry)
    return out


_UNIT_WORDS: Final[dict[str, tuple[Dimension, int]]] = {
    **CORE_PACK_UNITS,
    "gram": CORE_PACK_UNITS["g"],
    "kilo": CORE_PACK_UNITS["kg"],
    "liter": CORE_PACK_UNITS["l"],
    "stykk": CORE_PACK_UNITS["stk"],
    "stykker": CORE_PACK_UNITS["stk"],
    "ss": (Dimension.VOLUME, 15_000),
    "ts": (Dimension.VOLUME, 5_000),
}
_PACK_WORDS: Final = frozenset({"pack", "packs", "pk", "pakke", "pakker"})
# A bag this heavy holds many pieces.
_BULK_MASS_MILLI: Final[int] = 1_000_000


def _packs_needed(entry: Mapping[str, object], sold_as: Quantity | None) -> float | None:
    """How many packs "600 g" or "2 packs" of a product is, when that can be told."""
    amount = entry.get("quantity")
    if not isinstance(amount, (int, float)):
        return None
    unit = str(entry.get("unit") or "pack").strip().lower().rstrip(".")
    if unit in _PACK_WORDS:
        return float(amount)
    if unit not in _UNIT_WORDS:
        raise ServiceError(
            "meals.invalid_ingredient",
            f"Unknown unit {unit!r}: use pack, stk, g, kg, ml, cl, dl, l, ss or ts",
        )
    dimension, factor = _UNIT_WORDS[unit]
    if sold_as is None:
        return float(amount) if dimension is Dimension.COUNT else None
    if dimension is sold_as.dimension:
        return amount * factor / sold_as.amount_milli
    if dimension is Dimension.COUNT:
        if sold_as.dimension is Dimension.MASS and sold_as.amount_milli >= _BULK_MASS_MILLI:
            return 1.0  # six potatoes are not six bags
        return amount / sold_as.pack_count
    if sold_as.dimension is Dimension.COUNT:
        return None
    # A decilitre of rice is about a hundred grams: close enough to pick a pack.
    return amount * factor / sold_as.amount_milli


_PACK_SIZE_RE: Final = re.compile(
    r"\s*\b(?:\d+\s*[x\u00d7]\s*)?\d+(?:[.,]\d+)?\s*(?:mg|g|kg|ml|cl|dl|l|stk|pk|pcs)\b"
)


def _without_size(concept_key: str) -> str:
    """The same product in another pack size is still the same kind of product."""
    return _PACK_SIZE_RE.sub("", concept_key).strip()


def _packs_after_swap(
    item: Mapping[str, object], was: Quantity | None, now: Quantity | None, *, is_own: bool
) -> int | None:
    """What the recipe needs per portion, counted in packs of the product swapped in."""
    raw = item.get("portion_quantity_milli")
    if (
        not isinstance(raw, (int, float))
        or was is None
        or now is None
        or was.dimension is not now.dimension
        # A whole pack per portion is how the store writes what it could not convert.
        or (raw >= 1000 and not is_own)
    ):
        return None
    return max(1, round(raw * was.amount_milli / now.amount_milli))


def _ingredient_to_replace(
    ingredients: Sequence[RecipeIngredient],
    skus: Mapping[SkuId, MealSkuInfo],
    wanted: SkuId,
) -> SkuId | None:
    """Which recipe ingredient a named product stands in for, if that is clear."""
    target = skus.get(wanted)
    if target is None or any(ing.sku_id == wanted for ing in ingredients):
        return None
    known = [(ing, skus[ing.sku_id]) for ing in ingredients if ing.sku_id in skus]
    kind = _without_size(target.concept_key)
    same_kind = [ing.sku_id for ing, sku in known if _without_size(sku.concept_key) == kind]
    if same_kind:
        return same_kind[0]
    same_dept = [ing.sku_id for ing, sku in known if sku.dept == target.dept and not ing.is_basic]
    return same_dept[0] if len(same_dept) == 1 else None


class MealsService:
    """Unified meal planning, recipe management, F18 editing, and dinner-page sync service."""

    def __init__(
        self,
        *,
        db: Database,
        guards: ServiceGuards,
        store_key: StoreKey,
        provider: ProviderHandle | None = None,
        recipes: RecipeService | None = None,
    ) -> None:
        self._db = db
        self._guards = guards
        self._store_key = store_key
        self._provider = provider
        self._recipes = recipes

    def _polish(self, recipe_ids: Sequence[str | None]) -> None:
        """Every planned dinner gets polished in the background right away."""
        if self._recipes is None:
            return
        self._recipes.ensure_polished([r for r in recipe_ids if r])

    def _is_dinner(self, recipe_id: str) -> bool:
        return self._recipes is None or self._recipes.is_dinner(recipe_id)

    @property
    def household_id(self) -> HouseholdId:
        return self._guards.household_id

    def _recipe_allergen_verdict(
        self, recipe: StoredRecipe, *, now: datetime
    ) -> tuple[AllergenVerdict, list[dict[str, object]]]:
        """Evaluate ALL recipe ingredients (including is_basic) against hard allergen rules."""
        sku_ids = [
            SkuId(raw_sid)
            for item in recipe.ingredients
            if isinstance((raw_sid := item.get("sku_id")), int)
        ]
        if not sku_ids:
            return AllergenVerdict.ALLOW, []
        verdicts = evaluate_skus_hard_rules(self._db, self.household_id, sku_ids, now)
        worst = AllergenVerdict.ALLOW
        issues: list[dict[str, object]] = []
        for sid in sku_ids:
            v, reason = verdicts.get(sid, (AllergenVerdict.ASK, None))
            if v is AllergenVerdict.BLOCK:
                worst = AllergenVerdict.BLOCK
                issues.append(
                    {
                        "sku_id": int(sid),
                        "verdict": v.value,
                        "reason_code": reason.code if reason else "allergen.hard_rule_blocked",
                    }
                )
            elif v is AllergenVerdict.ASK:
                if worst is AllergenVerdict.ALLOW:
                    worst = AllergenVerdict.ASK
                issues.append(
                    {
                        "sku_id": int(sid),
                        "verdict": v.value,
                        "reason_code": reason.code if reason else "allergen.novel_unknown_ask",
                    }
                )
        return worst, issues

    def load_dinners_with_recipes(
        self,
        *,
        cycle_anchor_on: date | None = None,
        days: int | None = None,
    ) -> tuple[date, tuple[tuple[StoredDinnerPlanRow, StoredRecipe | None], ...]]:
        now = self._guards.clock.now()
        on = now.astimezone(self._guards.timezone).date()
        anchor = cycle_anchor_on or self._active_window(on).anchor_on
        return anchor, list_week_dinners(
            self._db, household_id=self.household_id, anchor=anchor, days=days
        )

    def _active_window(self, on: date) -> CycleWindow:
        return resolve_cycle_window(
            self._db,
            household_id=self.household_id,
            store_key=self._store_key,
            on=on,
            override=get_active_schedule_override(self._db, self.household_id, on=on),
        )

    def show_dinners(
        self,
        *,
        cycle_anchor_on: date | None = None,
        days: int | None = None,
        preloaded: tuple[date, tuple[tuple[StoredDinnerPlanRow, StoredRecipe | None], ...]]
        | None = None,
    ) -> dict[str, object]:
        anchor, joined = (
            preloaded
            if preloaded is not None
            else self.load_dinners_with_recipes(cycle_anchor_on=cycle_anchor_on, days=days)
        )
        entries: list[dict[str, object]] = []
        for r, rec in joined:
            entries.append(
                {
                    "plan_date": r.plan_date.isoformat(),
                    "cycle_anchor_on": r.cycle_anchor_on.isoformat(),
                    "recipe_id": r.recipe_id,
                    "title": rec.title if rec is not None else None,
                    "prep_minutes": rec.prep_minutes if rec is not None else None,
                    "status": r.status,
                    "portions": r.portions,
                    "chosen_by": r.chosen_by,
                    "rating": r.rating,
                }
            )
        return {"cycle_anchor_on": anchor.isoformat(), "dinners": entries}

    def load_dinner_with_recipe(
        self, *, plan_date: date
    ) -> tuple[StoredDinnerPlanRow, StoredRecipe | None]:
        joined = get_dinner_plan_with_recipe(self._db, self.household_id, plan_date)
        if joined is None:
            raise ServiceError("meals.not_found", f"No dinner planned for {plan_date.isoformat()}")
        return joined

    def show_dinner(
        self,
        *,
        plan_date: date,
        preloaded: tuple[StoredDinnerPlanRow, StoredRecipe | None] | None = None,
    ) -> dict[str, object]:
        row, rec = (
            preloaded
            if preloaded is not None
            else self.load_dinner_with_recipe(plan_date=plan_date)
        )
        return {
            "plan_date": row.plan_date.isoformat(),
            "cycle_anchor_on": row.cycle_anchor_on.isoformat(),
            "recipe_id": row.recipe_id,
            "status": row.status,
            "portions": row.portions,
            "chosen_by": row.chosen_by,
            "rating": row.rating,
            "recipe": (
                {
                    "recipe_id": rec.recipe_id,
                    "title": rec.title,
                    "prep_minutes": rec.prep_minutes,
                    "difficulty": rec.difficulty,
                    "lead": rec.lead,
                    "ingredients": list(rec.ingredients),
                    "steps": list(rec.steps),
                    "tips": list(rec.tips),
                    "image_url": rec.image_url,
                }
                if rec is not None
                else None
            ),
        }

    async def search_recipes(
        self,
        *,
        query: str,
        limit: int = 20,
        include_store: bool = True,
    ) -> list[dict[str, object]]:
        now = self._guards.clock.now()
        stored_results = list(
            search_stored_recipes(self._db, self.household_id, query, limit=limit)
        )
        stored_ids = {str(r["recipe_id"]) for r in stored_results}
        if self._recipes is not None:
            # Ingredients, categories, aliases and English words, not only the title.
            ranked, types = self._recipes.search(query, limit=limit)
            room = max(0, limit - len(stored_results))
            extra = [rid for rid in ranked if rid not in stored_ids][:room]
            loaded = get_recipes_by_ids(self._db, self.household_id, extra) if extra else {}
            for rid in extra:
                rec = loaded.get(rid)
                if rec is None:
                    continue
                stored_results.append(
                    {
                        "recipe_id": rec.recipe_id,
                        "source": rec.source,
                        "store_ref": rec.store_ref,
                        "title": rec.title,
                        "prep_minutes": rec.prep_minutes,
                        "ingredients": list(rec.ingredients),
                        "kinds": list(rec.kinds),
                        "times_used": rec.times_used,
                        "last_used_on": rec.last_used_on.isoformat()
                        if rec.last_used_on is not None
                        else None,
                        "liked": rec.liked,
                    }
                )
                stored_ids.add(rid)
            for r in stored_results:
                r["type"] = types.get(str(r["recipe_id"]), "dinner")
        results: list[dict[str, object]] = list(stored_results)
        seen_ids = set(stored_ids)

        if include_store and self._provider is not None and self._provider.recipes is not None:
            summaries = await self._provider.recipes.search_recipes(query, limit=limit)
            for s in summaries:
                rid = f"{self._store_key}:{s.ref}"
                if rid in seen_ids:
                    continue
                seen_ids.add(rid)
                results.append(
                    {
                        "recipe_id": rid,
                        "source": str(self._store_key),
                        "store_ref": s.ref,
                        "title": s.title,
                        "prep_minutes": s.prep_minutes,
                        "ingredients": [],
                        "kinds": [],
                        "times_used": 0,
                        "last_used_on": None,
                        "liked": None,
                    }
                )

        # Batch-load any provider-only hits that already exist in local recipes.
        capped = results[:limit]
        provider_only_ids = [
            str(entry["recipe_id"]) for entry in capped if str(entry["recipe_id"]) not in stored_ids
        ]
        cached_provider = (
            get_recipes_by_ids(self._db, self.household_id, provider_only_ids)
            if provider_only_ids
            else {}
        )

        # Evaluate all ingredient SKUs across all matched stored recipes in ONE bulk batch.
        sku_ids_per_entry: list[list[SkuId] | None] = []
        all_sku_ids: list[SkuId] = []
        for entry in capped:
            rid = str(entry["recipe_id"])
            if rid not in stored_ids:
                cached = cached_provider.get(rid)
                if cached is None:
                    sku_ids_per_entry.append(None)
                    continue
                entry["ingredients"] = list(cached.ingredients)
            raw_ings = entry.get("ingredients")
            entry_sids: list[SkuId] = []
            if isinstance(raw_ings, Sequence) and not isinstance(raw_ings, (str, bytes)):
                for item in raw_ings:
                    if isinstance(item, Mapping):
                        raw_sid = item.get("sku_id")
                        if isinstance(raw_sid, int):
                            sid = SkuId(raw_sid)
                            entry_sids.append(sid)
                            all_sku_ids.append(sid)
            sku_ids_per_entry.append(entry_sids)

        verdicts = (
            evaluate_skus_hard_rules(
                self._db,
                self.household_id,
                all_sku_ids,
                now,
                persist_revocations=False,
            )
            if all_sku_ids
            else {}
        )

        annotated: list[dict[str, object]] = []
        for entry, opt_sids in zip(capped, sku_ids_per_entry, strict=True):
            if opt_sids is None:
                entry["allergen_verdict"] = "unknown"
                entry["allergen_issues"] = []
                annotated.append(entry)
                continue
            worst = AllergenVerdict.ALLOW
            issues: list[dict[str, object]] = []
            for sid in opt_sids:
                v, reason = verdicts.get(sid, (AllergenVerdict.ASK, None))
                if v is AllergenVerdict.BLOCK:
                    worst = AllergenVerdict.BLOCK
                    issues.append(
                        {
                            "sku_id": int(sid),
                            "verdict": v.value,
                            "reason_code": reason.code if reason else "allergen.hard_rule_blocked",
                        }
                    )
                elif v is AllergenVerdict.ASK:
                    if worst is AllergenVerdict.ALLOW:
                        worst = AllergenVerdict.ASK
                    issues.append(
                        {
                            "sku_id": int(sid),
                            "verdict": v.value,
                            "reason_code": reason.code if reason else "allergen.novel_unknown_ask",
                        }
                    )
            entry["allergen_verdict"] = worst.value
            entry["allergen_issues"] = issues
            annotated.append(entry)
        return annotated

    async def plan_dinners(
        self,
        *,
        cycle_anchor_on: date,
        selections: Sequence[Mapping[str, object]],
        person_chose: bool = False,
        actor: Literal["mcp", "scheduler", "cli", "system"] = "mcp",
        scope: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        """Plan dinners for a cycle, preserving household choices & skips when automated."""

        async def _run(now: datetime, on: date, _limits: object) -> dict[str, object]:
            chosen_by: Literal["household", "planner"] = "household" if person_chose else "planner"
            planned_dates: list[str] = []
            preserved_dates: list[str] = []

            # Pre-validate recipes & allergen safety before writing any rows.
            validated: list[
                tuple[date, str | None, float | None, Literal["proposed", "accepted", "skipped"]]
            ] = []
            recipe_map: dict[str, RecipeRecord] = {}
            sku_info_map: dict[SkuId, MealSkuInfo] = {}

            days = [_selection_date(item) for item in selections]
            anchor_by_date = self._anchors_for(days, cycle_anchor_on, on=on)
            calendar = load_presence_calendar(
                self._db,
                household_id=self.household_id,
                start_on=min(days, default=on),
                end_on=max(days, default=on),
                now=now,
            )
            for item in selections:
                p_date = _selection_date(item)
                existing = get_dinner_plan_row(self._db, self.household_id, p_date)
                if (
                    not person_chose
                    and existing is not None
                    and (
                        existing.chosen_by == "household"
                        or existing.status in ("skipped", "cooked")
                    )
                ):
                    preserved_dates.append(p_date.isoformat())
                    continue

                raw_status = str(item.get("status") or ("accepted" if person_chose else "proposed"))
                if raw_status == "skipped":
                    validated.append((p_date, None, None, "skipped"))
                    continue
                if raw_status not in ("proposed", "accepted"):
                    raise ServiceError(
                        "meals.invalid_status",
                        f"A dinner can be planned or skipped here, not {raw_status!r}",
                    )

                raw_rid = item.get("recipe_id")
                if not isinstance(raw_rid, str) or not raw_rid.strip():
                    raise ServiceError(
                        "meals.recipe_required", f"No recipe_id for {p_date.isoformat()}"
                    )
                rid = raw_rid.strip()
                rec = get_recipe(self._db, self.household_id, rid)
                if rec is None:
                    raise ServiceError("meals.recipe_not_found", f"Recipe {rid!r} not found")
                if not person_chose and not self._is_dinner(rid):
                    raise ServiceError(
                        "meals.not_a_dinner",
                        f"{rec.title!r} is not a dinner recipe; the planner only picks dinners",
                        details={"recipe_id": rid},
                    )
                if not person_chose and rec.liked == -1:
                    raise ServiceError(
                        "meals.recipe_disliked",
                        f"The household never wants {rec.title!r} again",
                        details={"recipe_id": rid},
                    )
                verdict, issues = self._recipe_allergen_verdict(rec, now=now)
                if verdict is not AllergenVerdict.ALLOW:
                    raise ServiceError(
                        "meals.allergen_blocked",
                        f"Recipe {rec.title!r} blocked by hard allergen rules ({verdict.value})",
                        details={"recipe_id": rid, "verdict": verdict.value, "issues": issues},
                    )

                # NULL portions follow the headcount for that evening (Spec 03 §5.3).
                portions = _checked_portions(item.get("portions"))
                ings = _parse_recipe_ingredients(rec.ingredients)
                skus_batch = get_skus_by_ids(self._db, [ing.sku_id for ing in ings])
                for ing in ings:
                    sku = skus_batch.get(ing.sku_id)
                    if sku is not None:
                        sku_info_map[ing.sku_id] = MealSkuInfo(
                            sku_id=sku.sku_id,
                            name=sku.name,
                            concept_key=sku.concept_key,
                            dept=sku.dept,
                            storage=sku.storage,
                            brand=sku.brand,
                        )
                recipe_map[rid] = RecipeRecord(
                    recipe_id=rec.recipe_id,
                    source=rec.source,
                    title=rec.title,
                    prep_minutes=rec.prep_minutes,
                    ingredients=ings,
                    kinds=rec.kinds,
                    base_portions=rec.base_portions or 4.0,
                    default_portions=rec.default_portions or 4.0,
                    times_used=rec.times_used,
                    last_used_on=rec.last_used_on,
                    liked=rec.liked,
                )
                st: Literal["proposed", "accepted", "skipped"] = (
                    "accepted" if person_chose else "proposed"
                )
                validated.append((p_date, rid, portions, st))

            # Arrange freshness across planner-chosen non-skipped dinners.
            if not person_chose and len(recipe_map) >= 2:
                by_date: dict[date, DinnerPlanEntry] = {}
                # What arrives with one delivery cannot swap evenings with the next.
                for anchor in sorted(set(anchor_by_date.values())):
                    arranged, _thaw = arrange_freshness(
                        [
                            DinnerPlanEntry(
                                plan_date=d,
                                cycle_anchor_on=anchor,
                                recipe_id=rid,
                                status=st,
                                portions=p,
                                chosen_by=chosen_by,
                            )
                            for d, rid, p, st in validated
                            if rid is not None and st != "skipped" and anchor_by_date[d] == anchor
                        ],
                        recipe_map,
                        sku_info_map,
                        cycle_anchor_on=anchor,
                        max_prep_by_date={
                            d: limit
                            for d, *_rest in validated
                            if (limit := calendar.resolve(d).max_prep_minutes) is not None
                        },
                    )
                    by_date.update({e.plan_date: e for e in arranged})
                stated_portions = {d: p for d, _rid, p, _st in validated}
                rebuilt: list[
                    tuple[
                        date, str | None, float | None, Literal["proposed", "accepted", "skipped"]
                    ]
                ] = []
                for d, v_rid, v_p, v_st in validated:
                    if d in by_date:
                        e = by_date[d]
                        rebuilt.append((d, e.recipe_id, stated_portions[d], v_st))
                    else:
                        rebuilt.append((d, v_rid, v_p, v_st))
                validated = rebuilt

            for v_date, v_rid, v_portions, v_st in validated:
                upsert_dinner_plan_row(
                    self._db,
                    household_id=self.household_id,
                    plan_date=v_date,
                    cycle_anchor_on=anchor_by_date[v_date],
                    recipe_id=v_rid,
                    status=v_st,
                    portions=v_portions,
                    chosen_by=chosen_by,
                    now=now,
                )
                planned_dates.append(v_date.isoformat())
            self._polish([v_rid for _d, v_rid, _p, v_st in validated if v_st != "skipped"])

            return {
                "cycle_anchor_on": cycle_anchor_on.isoformat(),
                "planned_dates": planned_dates,
                "preserved_dates": preserved_dates,
                # Before the stated delivery: these belong to an earlier cart.
                "earlier_cycle_dates": sorted(
                    d.isoformat() for d, a in anchor_by_date.items() if a < cycle_anchor_on
                ),
                # Two or more usual rounds: each week gets its own delivery.
                "later_cycle_dates": sorted(
                    d.isoformat() for d, a in anchor_by_date.items() if a > cycle_anchor_on
                ),
                # Planned anyway, but nobody eats at home: these are not bought.
                "not_needed_dates": [
                    d.isoformat()
                    for d, _rid, _p, st in validated
                    if st != "skipped" and not calendar.resolve(d).dinner_needed
                ],
            }

        return await self._guards.run_mutating(
            actor=actor,
            scope=scope,
            tool_or_job="plan_dinners",
            handler=_run,
            args_for_hash={
                "cycle_anchor_on": cycle_anchor_on.isoformat(),
                "selections": list(selections),
                "person_chose": person_chose,
            },
            idempotency_key=idempotency_key,
        )

    def _anchors_for(self, days: Sequence[date], anchor: date, *, on: date) -> dict[date, date]:
        """The cycle each dinner is bought for: `anchor`, or one before or after it."""
        too_late = [d for d in days if (d - anchor).days >= MAX_HORIZON_DAYS]
        if too_late:
            raise ServiceError(
                "meals.outside_cycle",
                f"{max(too_late).isoformat()} is more than {MAX_HORIZON_DAYS} days after "
                f"{anchor.isoformat()}; plan it with a later cycle_anchor_on",
            )
        usual = usual_cycle_days(
            self._db,
            household_id=self.household_id,
            store_key=self._store_key,
            anchor=anchor,
            on=on,
        )
        # Ten days can be one long round, but two whole rounds are two deliveries.
        is_split = any((d - anchor).days + 1 >= 2 * usual for d in days)
        out = {
            d: anchor + timedelta(days=(d - anchor).days // usual * usual) if is_split else anchor
            for d in days
        }
        early = [d for d in days if d < anchor]
        if early:
            active = self._active_window(on)
            is_active = active.planned and active.covers(min(early))
            out.update(dict.fromkeys(early, active.anchor_on if is_active else min(early)))
        return out

    def _reopen_evening(self, day: date, *, now: datetime) -> bool:
        """Choosing a dinner for an evening marked away or out means someone cooks after all."""
        calendar = load_presence_calendar(
            self._db, household_id=self.household_id, start_on=day, end_on=day, now=now
        )
        if calendar.resolve(day).dinner_needed:
            return False
        usual = PresenceCalendar((), calendar.members, at=now).resolve(day)
        upsert_presence_slot(
            self._db,
            household_id=self.household_id,
            slot_date=day,
            dinner_needed=True,
            adults_home=usual.adults_home,
            kids_home=usual.kids_home,
            max_prep_minutes=None,
            occasion="normal",
            confidence=1.0,
            evidence=["stated:dinner_chosen"],
            source="stated",
            now=now,
        )
        return True

    async def edit_dinner(
        self,
        *,
        plan_date: date,
        recipe_id: str | None = None,
        status: DinnerStatus | None = None,
        portions: float | None = None,
        rating: DinnerRating | None = None,
        ingredient_sku_id: SkuId | None = None,
        ingredient_query: str | None = None,
        actor: Literal["mcp", "scheduler", "cli", "system"] = "mcp",
        scope: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        """Edit a single dinner with F18 sku_id precedence, canonical echo, and mismatch warning."""

        async def _run(now: datetime, on: date, _limits: object) -> dict[str, object]:
            existing = get_dinner_plan_row(self._db, self.household_id, plan_date)
            _checked_portions(portions)
            if existing is None and recipe_id is None and status is None:
                raise ServiceError(
                    "meals.not_found", f"No dinner planned for {plan_date.isoformat()}"
                )
            cycle_anchor = (
                existing.cycle_anchor_on
                if existing is not None
                else cycle_for_dinner(
                    self._db,
                    household_id=self.household_id,
                    store_key=self._store_key,
                    active=self._active_window(on),
                    plan_date=plan_date,
                    on=on,
                )
            )
            only_rating = (
                existing is not None
                and rating is not None
                and recipe_id is None
                and status is None
                and portions is None
                and ingredient_sku_id is None
                and ingredient_query is None
            )
            resolved_rid = (
                recipe_id
                if recipe_id is not None
                else (existing.recipe_id if existing is not None else None)
            )
            resolved_status: DinnerStatus = (
                status
                if status is not None
                else cast(DinnerStatus, existing.status if existing is not None else "accepted")
            )
            if status is None and recipe_id is not None and resolved_status in _NOT_COOKING:
                # Picking a dinner for a skipped evening brings it back.
                resolved_status = "accepted"
            resolved_portions = (
                portions if portions is not None else (existing.portions if existing else None)
            )

            ingredient_echo: dict[str, object] | None = None
            warning_code: str | None = None
            adjustments: dict[str, object] = {}
            if (
                existing is not None
                and existing.adjustments_json
                and existing.recipe_id == resolved_rid
            ):
                parsed_adj = json.loads(existing.adjustments_json)
                if isinstance(parsed_adj, dict):
                    adjustments = parsed_adj

            if (
                existing is not None
                and not only_rating
                and existing.recipe_id is not None
                and existing.recipe_id == resolved_rid
                and existing.status != "cooked"
            ):
                already = bought_portions(
                    self._db,
                    household_id=self.household_id,
                    store_key=self._store_key,
                    row=existing,
                    recipe=get_recipe(self._db, self.household_id, existing.recipe_id),
                )
                if already is not None:
                    adjustments[BOUGHT_PORTIONS_KEY] = already.portions
                    if already.purchase_id is not None:
                        adjustments[BOUGHT_BY_KEY] = already.purchase_id
                else:
                    adjustments.pop(BOUGHT_PORTIONS_KEY, None)
                    adjustments.pop(BOUGHT_BY_KEY, None)

            if ingredient_sku_id is not None or ingredient_query is not None:
                if resolved_rid is None:
                    raise ServiceError(
                        "meals.recipe_required",
                        "A dinner recipe must be set to edit an ingredient",
                    )
                target_rec = get_recipe(self._db, self.household_id, resolved_rid)
                if target_rec is None:
                    raise ServiceError(
                        "meals.recipe_not_found", f"Recipe {resolved_rid!r} not found"
                    )
                sku_rows = self._db.connection.execute(
                    SQL_SKU_LIST_FOR_STORE, (str(self._store_key),)
                ).fetchall()
                sku_info_map = {
                    SkuId(int(r[0])): MealSkuInfo(
                        sku_id=SkuId(int(r[0])),
                        name=str(r[2]),
                        concept_key=str(r[3]),
                        dept=Dept(str(r[4])),
                        storage=Storage(str(r[5])),
                    )
                    for r in sku_rows
                }
                recipe_record = RecipeRecord(
                    recipe_id=target_rec.recipe_id,
                    source=target_rec.source,
                    title=target_rec.title,
                    prep_minutes=target_rec.prep_minutes,
                    ingredients=_parse_recipe_ingredients(target_rec.ingredients),
                    kinds=target_rec.kinds,
                    base_portions=target_rec.base_portions or 4.0,
                    default_portions=target_rec.default_portions or 4.0,
                    times_used=target_rec.times_used,
                    last_used_on=target_rec.last_used_on,
                    liked=target_rec.liked,
                )
                try:
                    match = resolve_edit_ingredient(
                        recipe_record,
                        sku_info_map,
                        sku_id=ingredient_sku_id,
                        query_text=ingredient_query,
                    )
                except AmbiguousIngredientError as exc:
                    raise ServiceError(
                        "meals.ambiguous_ingredient",
                        str(exc),
                        details={
                            "candidates": [
                                {
                                    "sku_id": int(cid),
                                    "name": (
                                        sku_info_map[cid].name
                                        if cid in sku_info_map
                                        else str(int(cid))
                                    ),
                                }
                                for cid in exc.candidates
                            ]
                        },
                    ) from exc
                except LookupError as exc:
                    raise ServiceError("meals.ingredient_not_found", str(exc)) from exc

                stored_sku = get_sku_by_id(self._db, match.sku_id)
                ingredient_echo = {
                    "sku_id": int(match.sku_id),
                    "canonical_name": match.canonical_name,
                    "pack_sale_unit": (
                        stored_sku.quantity.sale_unit
                        if stored_sku is not None and stored_sku.quantity is not None
                        else None
                    ),
                    "pack_amount_milli": (
                        stored_sku.quantity.amount_milli
                        if stored_sku is not None and stored_sku.quantity is not None
                        else None
                    ),
                }
                if match.warning is not None:
                    warning_code = match.warning.code
                replaced = _ingredient_to_replace(
                    recipe_record.ingredients, sku_info_map, match.sku_id
                )
                ingredient_echo["replaces_sku_id"] = int(replaced) if replaced else None
                swaps = adjustments.get("ingredient_swaps")
                swaps = dict(swaps) if isinstance(swaps, dict) else {}
                if match.sku_id in {ing.sku_id for ing in recipe_record.ingredients}:
                    # Back to what the recipe says.
                    swaps.pop(str(int(match.sku_id)), None)
                else:
                    # Without a counterpart in the recipe it is bought in addition.
                    swap: dict[str, object] = {
                        "sku_id": int(match.sku_id),
                        "name": match.canonical_name,
                    }
                    swapped_out = get_sku_by_id(self._db, replaced) if replaced else None
                    if swapped_out is not None and stored_sku is not None:
                        item = next(
                            i for i in target_rec.ingredients if i.get("sku_id") == replaced
                        )
                        per_portion = _packs_after_swap(
                            item,
                            swapped_out.quantity,
                            stored_sku.quantity,
                            is_own=target_rec.source == "own",
                        )
                        if per_portion is not None:
                            swap["portion_quantity_milli"] = per_portion
                    swaps[str(int(replaced or match.sku_id))] = swap
                adjustments["ingredient_swaps"] = swaps

            if resolved_rid is not None and resolved_status not in _NOT_COOKING and not only_rating:
                rec = get_recipe(self._db, self.household_id, resolved_rid)
                if rec is None:
                    raise ServiceError(
                        "meals.recipe_not_found", f"Recipe {resolved_rid!r} not found"
                    )
                # What will be cooked that evening counts, with the household's own choices.
                verdict, issues = self._recipe_allergen_verdict(
                    with_swaps(rec, json.dumps(adjustments)), now=now
                )
                if verdict is not AllergenVerdict.ALLOW:
                    raise ServiceError(
                        "meals.allergen_blocked",
                        f"Recipe {rec.title!r} blocked by hard allergen rules ({verdict.value})",
                        details={
                            "recipe_id": resolved_rid,
                            "verdict": verdict.value,
                            "issues": issues,
                        },
                    )

            presence_reopened = False
            if recipe_id is not None and plan_date >= on and resolved_status not in _NOT_COOKING:
                presence_reopened = self._reopen_evening(plan_date, now=now)

            if not only_rating:
                newly_cooked = resolved_status == "cooked" and (
                    existing is None or existing.status != "cooked"
                )
                upsert_dinner_plan_row(
                    self._db,
                    household_id=self.household_id,
                    plan_date=plan_date,
                    cycle_anchor_on=cycle_anchor,
                    recipe_id=resolved_rid,
                    status="accepted" if newly_cooked else resolved_status,
                    portions=resolved_portions,
                    chosen_by="household",
                    adjustments=adjustments or None,
                    now=now,
                )
                if resolved_status not in _NOT_COOKING:
                    self._polish([resolved_rid])
                if newly_cooked:
                    mark_dinner_cooked(
                        self._db, household_id=self.household_id, plan_date=plan_date, now=now
                    )
                elif (
                    existing is not None
                    and existing.status == "cooked"
                    and existing.recipe_id is not None
                    and resolved_status in _NOT_COOKING
                ):
                    # The evening was taken for cooked, but it was not.
                    unmark_recipe_used(
                        self._db,
                        household_id=self.household_id,
                        recipe_id=existing.recipe_id,
                        now=now,
                    )
            still_planned: list[str] = []
            if rating is not None:
                rate_dinner_plan_row(
                    self._db,
                    household_id=self.household_id,
                    plan_date=plan_date,
                    rating=rating,
                    now=now,
                )
                if rating == "never" and resolved_rid is not None:
                    still_planned = self._drop_disliked(
                        resolved_rid,
                        on=on,
                        eaten_on=plan_date if plan_date <= on else None,
                        now=now,
                    )
            return {
                "plan_date": plan_date.isoformat(),
                "recipe_id": resolved_rid,
                "status": resolved_status,
                "portions": resolved_portions,
                "rating": rating,
                # The household picked these itself, so they stay until it says otherwise.
                "still_planned_dates": still_planned,
                "presence_reopened": presence_reopened,
                "ingredient_echo": ingredient_echo,
                "warning_code": warning_code,
            }

        return await self._guards.run_mutating(
            actor=actor,
            scope=scope,
            tool_or_job="edit_dinner",
            handler=_run,
            args_for_hash={
                "plan_date": plan_date.isoformat(),
                "recipe_id": recipe_id,
                "status": status,
                "portions": portions,
                "rating": rating,
                "ingredient_sku_id": int(ingredient_sku_id) if ingredient_sku_id else None,
                "ingredient_query": ingredient_query,
            },
            idempotency_key=idempotency_key,
        )

    def _drop_disliked(
        self, recipe_id: str, *, on: date, eaten_on: date | None, now: datetime
    ) -> list[str]:
        """Clear a disliked recipe from planner evenings ahead; return those the household chose."""
        kept: list[str] = []
        for row in list_dinner_plan_range(self._db, self.household_id, on, on + timedelta(days=60)):
            if row.plan_date == eaten_on:
                continue
            if row.recipe_id != recipe_id or row.status not in ("proposed", "accepted"):
                continue
            if row.chosen_by == "household":
                kept.append(row.plan_date.isoformat())
                continue
            self._drop_planner_dinner(row, now=now)
        return kept

    def clear_blocked_dinners(self, *, dry_run: bool = False) -> dict[str, list[str]]:
        """After a new allergy rule: drop unsafe planner dinners, report the household's own."""
        now = self._guards.clock.now()
        on = now.astimezone(self._guards.timezone).date()
        dropped: list[str] = []
        kept: list[str] = []
        is_safe: dict[tuple[str, str | None], bool] = {}
        for row, rec in list_dinner_plan_with_recipes_range(
            self._db, self.household_id, on, on + timedelta(days=60)
        ):
            if rec is None or row.status not in ("proposed", "accepted"):
                continue
            key = (rec.recipe_id, row.adjustments_json)
            if key not in is_safe:
                verdict, _issues = self._recipe_allergen_verdict(rec, now=now)
                is_safe[key] = verdict is AllergenVerdict.ALLOW
            if is_safe[key]:
                continue
            if row.chosen_by == "household":
                kept.append(row.plan_date.isoformat())
                continue
            if not dry_run:
                self._drop_planner_dinner(row, now=now)
            dropped.append(row.plan_date.isoformat())
        return {"dropped_dates": dropped, "still_planned_dates": kept}

    def _drop_planner_dinner(self, row: StoredDinnerPlanRow, *, now: datetime) -> None:
        upsert_dinner_plan_row(
            self._db,
            household_id=self.household_id,
            plan_date=row.plan_date,
            cycle_anchor_on=row.cycle_anchor_on,
            recipe_id=None,
            status="dropped",
            portions=None,
            chosen_by="planner",
            now=now,
        )

    async def save_own_dinner(
        self,
        *,
        title: str,
        ingredients: Sequence[Mapping[str, object]],
        base_portions: float = 4.0,
        prep_minutes: int | None = None,
        steps: Sequence[str] = (),
        tips: Sequence[str] = (),
        kinds: Sequence[str] = (),
        recipe_id: str | None = None,
        actor: Literal["mcp", "scheduler", "cli", "system"] = "mcp",
        scope: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        cleaned_title = title.strip()
        if not cleaned_title:
            raise ServiceError("meals.invalid_title", "Dinner title must be non-empty")
        slug = hashlib.sha256(cleaned_title.casefold().encode()).hexdigest()[:12]
        rid = recipe_id or f"own:{slug}"
        checked = _checked_ingredients(ingredients)
        if not math.isfinite(base_portions) or base_portions <= 0:
            raise ServiceError("meals.invalid_portions", "base_portions must be above zero")
        if prep_minutes is not None and prep_minutes < 0:
            raise ServiceError("meals.invalid_prep_minutes", "prep_minutes must be >= 0")

        async def _run(now: datetime, _on: date, _limits: object) -> dict[str, object]:
            sku_ids = [SkuId(s) for i in checked if isinstance(s := i["sku_id"], int)]
            skus = get_skus_by_ids(self._db, sku_ids)
            unknown = sorted(set(sku_ids) - set(skus))
            if unknown:
                raise ServiceError(
                    "sku.not_found",
                    f"Unknown sku_id: {', '.join(str(int(s)) for s in unknown)}",
                )
            for entry in checked:
                sku_id = entry["sku_id"]
                if not isinstance(sku_id, int) or "portion_quantity_milli" in entry:
                    continue
                packs = _packs_needed(entry, skus[SkuId(sku_id)].quantity)
                if packs is not None:
                    entry["portion_quantity_milli"] = max(1, round(packs * 1000 / base_portions))
            stored = upsert_recipe(
                self._db,
                household_id=self.household_id,
                recipe_id=rid,
                source="own",
                title=cleaned_title,
                ingredients=checked,
                prep_minutes=prep_minutes,
                kinds=kinds,
                base_portions=base_portions,
                default_portions=base_portions,
                steps=steps,
                tips=tips,
                now=now,
            )
            self._polish([stored.recipe_id])
            return {
                "recipe_id": stored.recipe_id,
                "title": stored.title,
                "source": stored.source,
                "ingredient_count": len(stored.ingredients),
            }

        return await self._guards.run_mutating(
            actor=actor,
            scope=scope,
            tool_or_job="save_own_dinner",
            handler=_run,
            args_for_hash={"recipe_id": rid, "title": cleaned_title},
            idempotency_key=idempotency_key,
        )

    async def save_recipe_text(
        self,
        *,
        recipe_id: str,
        body: Mapping[str, object],
        portions: float | None = None,
        model: str | None = None,
        actor: Literal["mcp", "scheduler", "cli", "system"] = "mcp",
        scope: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        rec = get_recipe(self._db, self.household_id, recipe_id)
        if rec is None:
            raise ServiceError("meals.recipe_not_found", f"Recipe {recipe_id!r} not found")
        fp = hashlib.sha256(f"{recipe_id}:{portions}".encode()).hexdigest()[:24]

        async def _run(now: datetime, _on: date, _limits: object) -> dict[str, object]:
            upsert_written_recipe(
                self._db,
                household_id=self.household_id,
                fingerprint=fp,
                recipe_id=recipe_id,
                portions=portions,
                body=body,
                model=model,
                now=now,
            )
            return {"recipe_id": recipe_id, "fingerprint": fp, "saved": True}

        return await self._guards.run_mutating(
            actor=actor,
            scope=scope,
            tool_or_job="save_recipe_text",
            handler=_run,
            args_for_hash={"recipe_id": recipe_id, "fingerprint": fp},
            idempotency_key=idempotency_key,
        )

    async def rate_dinner(
        self,
        *,
        plan_date: date,
        rating: DinnerRating,
        actor: Literal["mcp", "scheduler", "cli", "system"] = "mcp",
        scope: str | None = None,
    ) -> dict[str, object]:
        async def _run(now: datetime, _on: date, _limits: object) -> dict[str, object]:
            updated = rate_dinner_plan_row(
                self._db,
                household_id=self.household_id,
                plan_date=plan_date,
                rating=rating,
                now=now,
            )
            if not updated:
                raise ServiceError(
                    "meals.not_found", f"No dinner planned for {plan_date.isoformat()}"
                )
            return {"plan_date": plan_date.isoformat(), "rating": rating}

        return await self._guards.run_mutating(
            actor=actor,
            scope=scope,
            tool_or_job="rate_dinner",
            handler=_run,
        )

    def has_no_food(self, row: StoredDinnerPlanRow, recipe: StoredRecipe | None) -> bool:
        """A cart was made for this dinner, but no order brought it.

        A household that never orders online buys its own dinners some other way.
        """
        if not SqliteCartSyncStore(self._db).is_composed(
            self.household_id, self._store_key, row.cycle_anchor_on.isoformat()
        ):
            return False
        if (
            bought_portions(
                self._db,
                household_id=self.household_id,
                store_key=self._store_key,
                row=row,
                recipe=recipe,
            )
            is not None
        ):
            return False
        return row.chosen_by != "household" or bool(
            list_weekly_orders(
                self._db,
                household_id=self.household_id,
                store_key=self._store_key,
                since=row.plan_date - timedelta(days=_ORDERS_ONLINE_DAYS),
            )
        )

    async def record_cooking_event(
        self,
        *,
        plan_date: date,
        actor: Literal["mcp", "scheduler", "cli", "system"] = "scheduler",
    ) -> dict[str, object]:
        async def _run(now: datetime, _on: date, _limits: object) -> dict[str, object]:
            joined = get_dinner_plan_with_recipe(self._db, self.household_id, plan_date)
            row = joined[0] if joined is not None else None
            if joined is not None and actor == "scheduler" and self.has_no_food(*joined):
                return {"plan_date": plan_date.isoformat(), "cooked": False}
            calendar = load_presence_calendar(
                self._db,
                household_id=self.household_id,
                start_on=plan_date,
                end_on=plan_date,
                now=now,
            )
            cooked = (
                row is not None
                and is_dinner_wanted(row, calendar)
                and mark_dinner_cooked(
                    self._db, household_id=self.household_id, plan_date=plan_date, now=now
                )
            )
            return {"plan_date": plan_date.isoformat(), "cooked": cooked}

        return await self._guards.run_mutating(
            actor=actor,
            scope=None,
            tool_or_job="record_cooking_event",
            handler=_run,
            allow_when_kill_switched=True,
        )

    async def sync_dinner_pages(
        self,
        *,
        cycle_anchor_on: date | None = None,
        actor: Literal["mcp", "scheduler", "cli", "system"] = "scheduler",
    ) -> dict[str, object]:
        """Sync store dinner pages strictly when DinnerPages capability probe passed."""
        if self._provider is None or self._provider.dinner_pages is None:
            return {"synced": 0, "skipped": True, "reason": "dinner_pages_unsupported"}
        if not is_capability_probed_ok(
            self._db,
            household_id=self.household_id,
            store_key=self._store_key,
            capability="dinner_lists",
        ):
            return {"synced": 0, "skipped": True, "reason": "capability_probe_not_ok"}

        pages_api = self._provider.dinner_pages

        async def _run(now: datetime, on: date, _limits: object) -> dict[str, object]:
            window = self._active_window(on)
            anchor = cycle_anchor_on or window.anchor_on
            calendar = load_presence_calendar(
                self._db,
                household_id=self.household_id,
                start_on=min(on, anchor),
                end_on=anchor + timedelta(days=MAX_HORIZON_DAYS),
                now=now,
            )
            synced = 0
            wanted: set[tuple[str, str]] = set()
            # Planning next week leaves the pages for the rest of this one.
            before = list_dinner_plan_with_recipes_range(
                self._db, self.household_id, on, anchor - timedelta(days=1)
            )
            for entry, rec in (
                *before,
                *list_week_dinners(self._db, household_id=self.household_id, anchor=anchor),
            ):
                if rec is None or entry.plan_date < on or not is_dinner_wanted(entry, calendar):
                    continue
                wanted.add((entry.plan_date.isoformat(), rec.recipe_id))
                existing = get_dinner_page_row(
                    self._db, self.household_id, entry.plan_date, rec.recipe_id
                )
                if existing is not None and existing["state"] in ("theirs", "gone"):
                    continue
                products: dict[str, int] = {}
                for ing in rec.ingredients:
                    raw_sid = ing.get("sku_id")
                    if isinstance(raw_sid, int):
                        sku = get_sku_by_id(self._db, SkuId(raw_sid))
                        if sku is not None:
                            products[sku.ref] = 1
                desc = rec.lead or rec.title
                if existing is not None and existing["list_ref"]:
                    page = await pages_api.update_page_text(
                        str(existing["list_ref"]), title=rec.title, description=desc
                    )
                else:
                    page = await pages_api.create_page(
                        title=rec.title, description=desc, products=products
                    )
                upsert_dinner_page_row(
                    self._db,
                    household_id=self.household_id,
                    plan_date=entry.plan_date,
                    recipe_id=rec.recipe_id,
                    store_key=self._store_key,
                    cycle_anchor_on=entry.cycle_anchor_on,
                    list_ref=page.list_ref,
                    title=page.title,
                    description=page.description,
                    products=page.products,
                    state="ours",
                    image_done=False,
                    now=now,
                )
                synced += 1
            removed = 0
            last_day = max((day for day, _rid in wanted), default=anchor.isoformat())
            for day, recipe_id, list_ref in self._db.connection.execute(
                SQL_DINNER_PAGES_LIST_OURS, (str(self.household_id), on.isoformat())
            ).fetchall():
                if (str(day), str(recipe_id)) in wanted or str(day) > max(
                    last_day, (window.end_on - timedelta(days=1)).isoformat()
                ):
                    continue
                await pages_api.delete_page(str(list_ref))
                with self._db.transaction() as conn:
                    conn.execute(
                        SQL_DINNER_PAGES_FORGET_REF,
                        (str(self.household_id), str(day), str(recipe_id)),
                    )
                removed += 1
            return {"synced": synced, "removed": removed, "skipped": False}

        return await self._guards.run_mutating(
            actor=actor,
            scope=None,
            tool_or_job="sync_dinner_pages",
            handler=_run,
        )

    async def run_deterministic_fallback_plan(
        self,
        *,
        cycle_anchor_on: date,
        horizon_days: int = 7,
        delivery_on: date | None = None,
        actor: Literal["mcp", "scheduler", "cli", "system"] = "scheduler",
    ) -> dict[str, object]:
        """Fill open evenings of a cycle deterministically, with zero LLM involvement (F1/F5).

        Evenings before `delivery_on` stay open: the food for them would arrive too late.
        """

        async def _run(now: datetime, on: date, _limits: object) -> dict[str, object]:
            settings = list_active_settings(self._db, self.household_id)
            raw_dpw = settings.get("dinners_per_week", 5)
            dinners_per_week = int(str(raw_dpw)) if isinstance(raw_dpw, (int, float)) else 5

            end_on = cycle_anchor_on + timedelta(days=max(1, horizon_days))
            # Dinners earlier in the round count towards how many a week has.
            week_start = min(cycle_anchor_on, end_on)
            # Evenings that have already passed cannot be planned any more.
            start_on = min(max(cycle_anchor_on, delivery_on or on, on), end_on)
            calendar = load_presence_calendar(
                self._db,
                household_id=self.household_id,
                start_on=start_on,
                end_on=end_on,
                now=now,
            )
            recent: dict[str, date] = {
                row.recipe_id: row.plan_date
                for row in list_dinner_plan_range(
                    self._db,
                    self.household_id,
                    start_on - timedelta(days=_RECENT_DINNER_DAYS),
                    start_on - timedelta(days=1),
                )
                if row.recipe_id is not None and row.status not in _NOT_COOKING
            }

            rec_rows = self._db.connection.execute(
                SQL_REPLAY_RECIPES_ALL, {"household_id": str(self.household_id)}
            ).fetchall()
            recipes: list[RecipeRecord] = []
            all_sku_ids: set[SkuId] = set()
            for r in rec_rows:
                ings = _parse_recipe_ingredients(json.loads(str(r[4])))
                all_sku_ids.update(i.sku_id for i in ings)
                last_used = date.fromisoformat(str(r[9])) if r[9] is not None else None
                recent_on = recent.get(str(r[0]))
                recipes.append(
                    RecipeRecord(
                        recipe_id=str(r[0]),
                        source=str(r[1]),
                        title=str(r[2]),
                        prep_minutes=int(r[3]) if r[3] is not None else None,
                        ingredients=ings,
                        kinds=tuple(json.loads(str(r[5]))),
                        base_portions=float(r[6]) if r[6] is not None else 4.0,
                        default_portions=float(r[7]) if r[7] is not None else 4.0,
                        times_used=int(r[8]),
                        last_used_on=max(
                            (d for d in (last_used, recent_on) if d is not None), default=None
                        ),
                        liked=int(r[10]) if r[10] is not None else None,
                    )
                )

            verdicts_full = evaluate_skus_hard_rules(
                self._db, self.household_id, sorted(all_sku_ids), now
            )
            blocked_sku_ids = {
                sid for sid, (v, _) in verdicts_full.items() if v is not AllergenVerdict.ALLOW
            }
            # Only dinners may ever be picked here: no pancakes, coffee or cinnamon rolls.
            safe_recipes = [
                rec
                for rec in recipes
                if not any(ing.sku_id in blocked_sku_ids for ing in rec.ingredients)
                and self._is_dinner(rec.recipe_id)
            ]
            sku_info_map: dict[SkuId, MealSkuInfo] = {}
            for sid in all_sku_ids:
                sku = get_sku_by_id(self._db, sid)
                if sku is not None:
                    sku_info_map[sid] = MealSkuInfo(
                        sku_id=sku.sku_id,
                        name=sku.name,
                        concept_key=sku.concept_key,
                        dept=sku.dept,
                        storage=sku.storage,
                        brand=sku.brand,
                    )

            stored_rules = list_active_rules(self._db, self.household_id)
            hh_rules = tuple(
                HouseholdRule(
                    rule_id=r.rule_id,
                    kind=RuleKind(r.kind),
                    pattern=r.pattern,
                    match_on=RuleMatchOn(r.match_on),
                    severity=RuleSeverity(r.severity),
                    eu14_code=Eu14Allergen(r.eu14_code) if r.eu14_code is not None else None,
                    allow_may_contain=r.allow_may_contain,
                    max_per_week=r.max_per_week,
                    weekday=r.weekday,
                    member_id=r.member_id,
                    reason=r.reason,
                )
                for r in stored_rules
            )
            # Rows count by date, whichever cycle they were planned under.
            existing_entries = tuple(
                DinnerPlanEntry(
                    plan_date=row.plan_date,
                    cycle_anchor_on=row.cycle_anchor_on,
                    recipe_id=row.recipe_id,
                    status=cast(DinnerStatus, row.status),
                    # Stated portions pin a dinner, so nothing already planned is moved here.
                    portions=row.portions or 4.0,
                    chosen_by=cast(
                        Literal["household", "planner", "fallback"] | None, row.chosen_by
                    ),
                    rating=cast(DinnerRating | None, row.rating),
                )
                for row in list_dinner_plan_range(
                    self._db, self.household_id, week_start, end_on - timedelta(days=1)
                )
            )
            taken = {
                e.plan_date
                for e in existing_entries
                if e.status != "dropped" or e.chosen_by == "household"
            }
            recurring = tuple(
                RecurringMealRecord(
                    meal_id=str(raw["meal_id"]),
                    name=str(raw["name"]),
                    per_weekday={
                        int(str(day)): str(meal)
                        for day, meal in cast(Mapping[str, object], raw["per_weekday"]).items()
                    },
                    effective_from=now,
                )
                for raw in list_active_recurring_meals(self._db, self.household_id)
            )

            planned_entries, _thaw = plan_fallback(
                delivery_on=start_on,
                next_on=end_on,
                recipes=safe_recipes,
                skus=sku_info_map,
                calendar=calendar,
                rules=hh_rules,
                existing_plan=existing_entries,
                recurring_meals=recurring,
                at=now,
                dinners_per_week=dinners_per_week,
                weeks_from=week_start,
            )
            added = [
                e
                for e in planned_entries
                if e.chosen_by == "fallback"
                and e.recipe_id is not None
                and e.status == "proposed"
                and e.plan_date not in taken
            ]
            for entry in added:
                upsert_dinner_plan_row(
                    self._db,
                    household_id=self.household_id,
                    plan_date=entry.plan_date,
                    cycle_anchor_on=cycle_anchor_on,
                    recipe_id=entry.recipe_id,
                    status=entry.status,
                    portions=entry.portions,
                    chosen_by="fallback",
                    now=now,
                )
            self._polish([e.recipe_id for e in added])
            return {
                "cycle_anchor_on": cycle_anchor_on.isoformat(),
                "planned_count": sum(
                    1
                    for e in planned_entries
                    if e.recipe_id is not None and e.status not in _NOT_COOKING
                ),
                "fallback_dates": [e.plan_date.isoformat() for e in added],
            }

        return await self._guards.run_mutating(
            actor=actor,
            scope=None,
            tool_or_job="fallback_dinner_plan",
            handler=_run,
        )

    def ensure_provider_product_sku(
        self,
        *,
        ref: str,
        name: str,
        now: datetime,
        on: date,
    ) -> SkuId:
        """Ensure a SKU exists in SQLite for a store ref using provider CategoryMapper."""
        mapper = self._provider.category_mapper if self._provider is not None else None
        mapping = (
            mapper.map_category(
                RawCategoryContext(
                    store_key=str(self._store_key),
                    category_path=(),
                    classifiers=frozenset(),
                    name=name,
                )
            )
            if mapper is not None
            else None
        )
        from skafferi.identity.taxonomy import CategoryMapping

        effective = (
            mapping
            if mapping is not None
            else CategoryMapping(
                dept=Dept.OTHER,
                storage=Storage.AMBIENT,
                storage_confidence="inferred_from_dept",
                primary_leaf_key=None,
                primary_leaf_label=None,
            )
        )
        stored = upsert_sku_record(
            self._db,
            store_key=self._store_key,
            ref=ref,
            name=name,
            brand=None,
            gtin=None,
            gtin_restricted=False,
            mapping=effective,
            generic_name=None,
            is_organic=False,
            quantity=None,
            image_url=None,
            on=on,
            now=now,
        )
        return stored.sku_id
