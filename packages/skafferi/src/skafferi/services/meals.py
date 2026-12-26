# SPDX-License-Identifier: Apache-2.0

"""MealsService: dinners, recipes, freshness, F18 edits, dinner pages, and fallback planning."""

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from typing import Literal, cast

from skafferi.identity.allergens import AllergenVerdict, Eu14Allergen
from skafferi.identity.household import HouseholdRule, RuleKind, RuleMatchOn, RuleSeverity
from skafferi.identity.ids import HouseholdId, SkuId, StoreKey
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
)
from skafferi.presence import PresenceCalendar
from skafferi.presence.models import Occasion, PresenceSlotRecord
from skafferi.providers.context import ProviderHandle
from skafferi.services.guards import ServiceError, ServiceGuards
from skafferi.store.cart_repo import (
    evaluate_skus_hard_rules,
    get_sku_by_id,
    get_skus_by_ids,
    upsert_sku_record,
)
from skafferi.store.db import Database
from skafferi.store.domain_repo import (
    StoredDinnerPlanRow,
    StoredRecipe,
    get_dinner_page_row,
    get_dinner_plan_row,
    get_dinner_plan_with_recipe,
    get_recipe,
    get_recipes_by_ids,
    list_active_presence_slots,
    list_active_rules,
    list_active_settings,
    list_dinner_plan_cycle,
    list_dinner_plan_with_recipes_cycle,
    list_dinner_plan_with_recipes_range,
    mark_dinner_cooked,
    rate_dinner_plan_row,
    search_stored_recipes,
    upsert_dinner_page_row,
    upsert_dinner_plan_row,
    upsert_recipe,
    upsert_written_recipe,
)
from skafferi.store.poll_state import is_capability_probed_ok
from skafferi.store.sql import SQL_REPLAY_RECIPES_ALL, SQL_SKU_LIST_FOR_STORE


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


class MealsService:
    """Unified meal planning, recipe management, F18 editing, and dinner-page sync service."""

    def __init__(
        self,
        *,
        db: Database,
        guards: ServiceGuards,
        store_key: StoreKey,
        provider: ProviderHandle | None = None,
    ) -> None:
        self._db = db
        self._guards = guards
        self._store_key = store_key
        self._provider = provider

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
        days: int = 7,
    ) -> tuple[date, tuple[tuple[StoredDinnerPlanRow, StoredRecipe | None], ...]]:
        now = self._guards.clock.now()
        on = now.astimezone(self._guards.timezone).date()
        anchor = cycle_anchor_on or on
        joined = list_dinner_plan_with_recipes_cycle(self._db, self.household_id, anchor)
        if not joined:
            joined = list_dinner_plan_with_recipes_range(
                self._db, self.household_id, anchor, anchor + timedelta(days=max(1, days) - 1)
            )
        return anchor, joined

    def show_dinners(
        self,
        *,
        cycle_anchor_on: date | None = None,
        days: int = 7,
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

            for item in selections:
                p_date = date.fromisoformat(str(item["plan_date"]))
                existing = get_dinner_plan_row(self._db, self.household_id, p_date)
                if (
                    not person_chose
                    and existing is not None
                    and (existing.chosen_by == "household" or existing.status == "skipped")
                ):
                    preserved_dates.append(p_date.isoformat())
                    continue

                raw_status = str(item.get("status") or ("accepted" if person_chose else "proposed"))
                if raw_status == "skipped":
                    validated.append((p_date, None, None, "skipped"))
                    continue

                rid = str(item["recipe_id"])
                rec = get_recipe(self._db, self.household_id, rid)
                if rec is None:
                    raise ServiceError("meals.recipe_not_found", f"Recipe {rid!r} not found")
                verdict, issues = self._recipe_allergen_verdict(rec, now=now)
                if verdict is not AllergenVerdict.ALLOW:
                    raise ServiceError(
                        "meals.allergen_blocked",
                        f"Recipe {rec.title!r} blocked by hard allergen rules ({verdict.value})",
                        details={"recipe_id": rid, "verdict": verdict.value, "issues": issues},
                    )

                portions_raw = item.get("portions")
                portions = (
                    float(str(portions_raw))
                    if portions_raw is not None
                    else (rec.default_portions or 4.0)
                )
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
                non_skipped = [
                    DinnerPlanEntry(
                        plan_date=d,
                        cycle_anchor_on=cycle_anchor_on,
                        recipe_id=rid,
                        status=st,
                        portions=p or 4.0,
                        chosen_by=chosen_by,
                    )
                    for d, rid, p, st in validated
                    if rid is not None and st != "skipped"
                ]
                arranged, _thaw = arrange_freshness(
                    non_skipped,
                    recipe_map,
                    sku_info_map,
                    cycle_anchor_on=cycle_anchor_on,
                )
                by_date = {e.plan_date: e for e in arranged}
                rebuilt: list[
                    tuple[
                        date, str | None, float | None, Literal["proposed", "accepted", "skipped"]
                    ]
                ] = []
                for d, v_rid, v_p, v_st in validated:
                    if d in by_date:
                        e = by_date[d]
                        rebuilt.append((d, e.recipe_id, e.portions, v_st))
                    else:
                        rebuilt.append((d, v_rid, v_p, v_st))
                validated = rebuilt

            for v_date, v_rid, v_portions, v_st in validated:
                upsert_dinner_plan_row(
                    self._db,
                    household_id=self.household_id,
                    plan_date=v_date,
                    cycle_anchor_on=cycle_anchor_on,
                    recipe_id=v_rid,
                    status=v_st,
                    portions=v_portions,
                    chosen_by=chosen_by,
                    now=now,
                )
                planned_dates.append(v_date.isoformat())

            return {
                "cycle_anchor_on": cycle_anchor_on.isoformat(),
                "planned_dates": planned_dates,
                "preserved_dates": preserved_dates,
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
            cycle_anchor = existing.cycle_anchor_on if existing is not None else on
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
            resolved_portions = (
                portions if portions is not None else (existing.portions if existing else 4.0)
            )

            if resolved_rid is not None and resolved_status != "skipped":
                rec = get_recipe(self._db, self.household_id, resolved_rid)
                if rec is None:
                    raise ServiceError(
                        "meals.recipe_not_found", f"Recipe {resolved_rid!r} not found"
                    )
                verdict, issues = self._recipe_allergen_verdict(rec, now=now)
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

            ingredient_echo: dict[str, object] | None = None
            warning_code: str | None = None
            adjustments: dict[str, object] = {}
            if existing is not None and existing.adjustments_json:
                parsed_adj = json.loads(existing.adjustments_json)
                if isinstance(parsed_adj, dict):
                    adjustments = parsed_adj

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
                adjustments["ingredient_override"] = ingredient_echo

            upsert_dinner_plan_row(
                self._db,
                household_id=self.household_id,
                plan_date=plan_date,
                cycle_anchor_on=cycle_anchor,
                recipe_id=resolved_rid,
                status=resolved_status,
                portions=resolved_portions,
                chosen_by="household",
                adjustments=adjustments or None,
                rating=rating,
                now=now,
            )
            if rating is not None:
                rate_dinner_plan_row(
                    self._db,
                    household_id=self.household_id,
                    plan_date=plan_date,
                    rating=rating,
                    now=now,
                )
            return {
                "plan_date": plan_date.isoformat(),
                "recipe_id": resolved_rid,
                "status": resolved_status,
                "portions": resolved_portions,
                "rating": rating,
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

        async def _run(now: datetime, _on: date, _limits: object) -> dict[str, object]:
            stored = upsert_recipe(
                self._db,
                household_id=self.household_id,
                recipe_id=rid,
                source="own",
                title=cleaned_title,
                ingredients=ingredients,
                prep_minutes=prep_minutes,
                kinds=kinds,
                base_portions=base_portions,
                default_portions=base_portions,
                steps=steps,
                tips=tips,
                now=now,
            )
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

    async def record_cooking_event(
        self,
        *,
        plan_date: date,
        actor: Literal["mcp", "scheduler", "cli", "system"] = "scheduler",
    ) -> dict[str, object]:
        async def _run(now: datetime, _on: date, _limits: object) -> dict[str, object]:
            cooked = mark_dinner_cooked(
                self._db, household_id=self.household_id, plan_date=plan_date, now=now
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
        cycle_anchor_on: date,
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

        async def _run(now: datetime, _on: date, _limits: object) -> dict[str, object]:
            planned = list_dinner_plan_cycle(self._db, self.household_id, cycle_anchor_on)
            synced = 0
            for entry in planned:
                if entry.recipe_id is None or entry.status in ("skipped", "dropped"):
                    continue
                rec = get_recipe(self._db, self.household_id, entry.recipe_id)
                if rec is None:
                    continue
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
                    cycle_anchor_on=cycle_anchor_on,
                    list_ref=page.list_ref,
                    title=page.title,
                    description=page.description,
                    products=page.products,
                    state="ours",
                    image_done=False,
                    now=now,
                )
                synced += 1
            return {"synced": synced, "skipped": False}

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
        actor: Literal["mcp", "scheduler", "cli", "system"] = "scheduler",
    ) -> dict[str, object]:
        """Run F1/F5 deterministic dinner fallback planner with zero LLM involvement."""

        async def _run(now: datetime, on: date, _limits: object) -> dict[str, object]:
            settings = list_active_settings(self._db, self.household_id)
            raw_dpw = settings.get("dinners_per_week", 5)
            dinners_per_week = int(str(raw_dpw)) if isinstance(raw_dpw, (int, float)) else 5

            slot_rows = list_active_presence_slots(
                self._db,
                household_id=self.household_id,
                start_on=cycle_anchor_on,
                end_on=cycle_anchor_on + timedelta(days=horizon_days - 1),
            )
            slot_records = [
                PresenceSlotRecord(
                    slot_date=date.fromisoformat(str(raw["slot_date"])),
                    dinner_needed=bool(raw["dinner_needed"]),
                    adults_home=int(str(raw["adults_home"])),
                    kids_home=int(str(raw["kids_home"])),
                    max_prep_minutes=(
                        int(str(raw["max_prep_minutes"]))
                        if raw["max_prep_minutes"] is not None
                        else None
                    ),
                    occasion=cast(Occasion, str(raw["occasion"])),
                    confidence=float(str(raw["confidence"])),
                    source=cast(Literal["calendar", "stated"], str(raw["source"])),
                    effective_from=now,
                    effective_until=None,
                )
                for raw in slot_rows
            ]
            calendar = PresenceCalendar(slot_records, at=now)

            rec_rows = self._db.connection.execute(
                SQL_REPLAY_RECIPES_ALL, {"household_id": str(self.household_id)}
            ).fetchall()
            recipes: list[RecipeRecord] = []
            all_sku_ids: set[SkuId] = set()
            for r in rec_rows:
                ings = _parse_recipe_ingredients(json.loads(str(r[4])))
                all_sku_ids.update(i.sku_id for i in ings)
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
                        last_used_on=date.fromisoformat(str(r[9])) if r[9] is not None else None,
                        liked=int(r[10]) if r[10] is not None else None,
                    )
                )

            verdicts_full = evaluate_skus_hard_rules(
                self._db, self.household_id, sorted(all_sku_ids), now
            )
            blocked_sku_ids = {
                sid for sid, (v, _) in verdicts_full.items() if v is not AllergenVerdict.ALLOW
            }
            safe_recipes = [
                rec
                for rec in recipes
                if not any(ing.sku_id in blocked_sku_ids for ing in rec.ingredients)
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
            existing_rows = list_dinner_plan_cycle(self._db, self.household_id, cycle_anchor_on)
            existing_entries = tuple(
                DinnerPlanEntry(
                    plan_date=row.plan_date,
                    cycle_anchor_on=row.cycle_anchor_on,
                    recipe_id=row.recipe_id,
                    status=cast(DinnerStatus, row.status),
                    portions=row.portions or 4.0,
                    chosen_by=cast(
                        Literal["household", "planner", "fallback"] | None, row.chosen_by
                    ),
                )
                for row in existing_rows
            )

            planned_entries, _thaw = plan_fallback(
                delivery_on=cycle_anchor_on,
                next_on=cycle_anchor_on + timedelta(days=max(1, horizon_days)),
                recipes=safe_recipes,
                skus=sku_info_map,
                calendar=calendar,
                rules=hh_rules,
                existing_plan=existing_entries,
                at=now,
                dinners_per_week=dinners_per_week,
            )
            for entry in planned_entries:
                if entry.chosen_by == "fallback":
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
            return {
                "cycle_anchor_on": cycle_anchor_on.isoformat(),
                "planned_count": len(planned_entries),
                "fallback_dates": [
                    e.plan_date.isoformat() for e in planned_entries if e.chosen_by == "fallback"
                ],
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
