# SPDX-License-Identifier: Apache-2.0

"""Arbitrary-horizon slot planning and replay-tested deterministic dinner fallback (F1, F5)."""

import math
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from typing import Final, Literal

from skafferi.identity.allergens import (
    AllergenRuleSpec,
    AllergenVerdict,
    SkuSafetyProfile,
    evaluate_hard_rules,
    fold_text,
)
from skafferi.identity.household import HouseholdRule, RuleKind, RuleMatchOn, RuleSeverity
from skafferi.identity.ids import SkuId
from skafferi.identity.reason import Reason
from skafferi.meals.freshness import arrange_freshness, main_ingredient
from skafferi.meals.models import (
    DinnerPlanEntry,
    MealSkuInfo,
    RecipeRecord,
    RecurringMealRecord,
    ThawReminder,
)
from skafferi.presence import PresenceCalendar, is_effective_at

_REPEAT_AFTER_DAYS: Final[int] = 7


def compute_dinners_needed(
    delivery_on: date,
    next_on: date,
    calendar: PresenceCalendar,
    existing_plan: Sequence[DinnerPlanEntry],
    *,
    dinners_per_week: int,
    in_cart_recipe_count: int = 0,
    open_from: date | None = None,
) -> tuple[int, tuple[date, ...]]:
    """Compute N_needed and open dinner-needed dates over [delivery_on, next_on).

    Days before `open_from` count with the dinners they had, but cannot be planned any more.
    """
    horizon_days = max(0, (next_on - delivery_on).days)
    if horizon_days == 0:
        return 0, ()

    existing_by_date = {e.plan_date: e for e in existing_plan}
    skipped_count = 0
    already_planned = 0
    open_dates: list[date] = []

    for offset in range(horizon_days):
        day = delivery_on + timedelta(days=offset)
        slot = calendar.resolve(day)
        existing = existing_by_date.get(day)
        if existing is not None:
            if existing.status == "skipped":
                skipped_count += 1
                continue
            if existing.status in ("proposed", "accepted", "cooked") and existing.recipe_id:
                already_planned += 1
                continue
        if slot.dinner_needed and (open_from is None or day >= open_from):
            open_dates.append(day)

    target = min(
        round(dinners_per_week * (horizon_days / 7.0)) - skipped_count,
        len(open_dates) + already_planned,
    )
    needed = max(0, target - already_planned - in_cart_recipe_count)
    return needed, tuple(open_dates)


def _hard_rule_specs(rules: Sequence[HouseholdRule]) -> list[AllergenRuleSpec]:
    specs: list[AllergenRuleSpec] = []
    for rule in rules:
        if rule.severity is RuleSeverity.HARD and rule.kind is RuleKind.EXCLUDE:
            match_on: Literal["eu14", "name", "concept", "dept"] | None = None
            if rule.match_on is RuleMatchOn.EU14:
                match_on = "eu14"
            elif rule.match_on is RuleMatchOn.NAME:
                match_on = "name"
            elif rule.match_on is RuleMatchOn.CONCEPT:
                match_on = "concept"
            elif rule.match_on is RuleMatchOn.DEPT:
                match_on = "dept"
            if match_on is not None:
                specs.append(
                    AllergenRuleSpec(
                        rule_id=rule.rule_id,
                        pattern=rule.pattern,
                        match_on=match_on,
                        eu14_code=rule.eu14_code,
                        allow_may_contain=rule.allow_may_contain,
                    )
                )
    return specs


def _is_recipe_safe(
    recipe: RecipeRecord,
    skus: Mapping[SkuId, MealSkuInfo],
    hard_specs: Sequence[AllergenRuleSpec],
    excluded_titles: frozenset[str],
    blocked_recipe_ids: frozenset[str],
) -> bool:
    if not recipe.ingredients:
        return False
    if recipe.recipe_id in blocked_recipe_ids:
        return False
    if recipe.liked == -1:
        return False
    folded_title = fold_text(recipe.title)
    if any(pat in folded_title for pat in excluded_titles if pat):
        return False

    # Hard safety check over ALL ingredients, including is_basic and at_home (Spec 03 §5.4).
    if hard_specs:
        for ing in recipe.ingredients:
            sku = skus.get(ing.sku_id)
            if sku is None:
                continue
            profile = (
                sku.safety
                if sku.safety is not None
                else SkuSafetyProfile(
                    sku_id=sku.sku_id,
                    name=sku.name,
                    concept_key=sku.concept_key,
                    dept=sku.dept,
                )
            )
            if evaluate_hard_rules(profile, hard_specs).verdict is not AllergenVerdict.ALLOW:
                return False

    # Main protein sold-out check with no available strong sibling stand-in.
    main_sku = main_ingredient(recipe, skus)
    if main_sku is not None and main_sku.available is False:
        has_alt = False
        if main_sku.item_id is not None:
            for cand in skus.values():
                if (
                    cand.sku_id != main_sku.sku_id
                    and cand.item_id == main_sku.item_id
                    and cand.available is True
                ):
                    has_alt = True
                    break
        if not has_alt:
            return False

    return True


def _recipe_dept(recipe: RecipeRecord, skus: Mapping[SkuId, MealSkuInfo]) -> str:
    main_sku = main_ingredient(recipe, skus)
    if main_sku is not None:
        return main_sku.dept.value
    return recipe.kinds[0] if recipe.kinds else "other"


def _score_candidate(
    recipe: RecipeRecord,
    day: date,
    already_depts: frozenset[str],
    skus: Mapping[SkuId, MealSkuInfo],
) -> float:
    liked_bonus = 2.0 if recipe.liked == 1 else 0.0
    freq_bonus = min(1.0, math.log2(1.0 + max(0, recipe.times_used)) / 3.0)
    if recipe.last_used_on is None:
        recency_days = 28.0
        recent_penalty = 0.0
    else:
        recency_days = max(0.0, float((day - recipe.last_used_on).days))
        recent_penalty = 3.0 if recency_days < 14.0 else 0.0
    stale_bonus = 1.5 * min(1.0, recency_days / 28.0)
    dept_bonus = 0.5 if _recipe_dept(recipe, skus) not in already_depts else 0.0
    return liked_bonus + freq_bonus + stale_bonus - recent_penalty + dept_bonus


def _match_recurring(wanted: str, candidates: Sequence[RecipeRecord]) -> RecipeRecord | None:
    """Find a recurring meal by recipe id, or by title as households write it ("Tacos")."""
    exact = next((r for r in candidates if r.recipe_id == wanted), None)
    title = fold_text(wanted).strip()
    if exact is not None or not title:
        return exact
    return next((r for r in candidates if fold_text(r.title).strip() == title), None) or next(
        (r for r in candidates if title in fold_text(r.title)), None
    )


def plan_fallback(
    delivery_on: date,
    next_on: date,
    recipes: Sequence[RecipeRecord],
    skus: Mapping[SkuId, MealSkuInfo],
    calendar: PresenceCalendar,
    rules: Sequence[HouseholdRule],
    existing_plan: Sequence[DinnerPlanEntry] = (),
    recurring_meals: Sequence[RecurringMealRecord] = (),
    *,
    at: datetime,
    dinners_per_week: int = 5,
    in_cart_recipe_count: int = 0,
    weeks_from: date | None = None,
) -> tuple[tuple[DinnerPlanEntry, ...], tuple[ThawReminder, ...]]:
    """Deterministically plan fallback dinners over [delivery_on, next_on) (Spec 03 §5.4).

    Every week counted from `weeks_from` gets its own share of dinners.
    """
    horizon_days = max(1, (next_on - delivery_on).days)
    hard_specs = _hard_rule_specs(rules)
    excluded_titles = frozenset(
        fold_text(r.pattern).strip()
        for r in rules
        if r.kind is RuleKind.EXCLUDE
        and r.match_on is RuleMatchOn.RECIPE
        and r.severity is RuleSeverity.HARD
    )
    blocked_recipe_ids = frozenset(
        e.recipe_id for e in existing_plan if e.recipe_id is not None and e.rating == "never"
    )

    # How many dinners each week still needs, and the evenings that are open for them.
    weeks: list[tuple[int, tuple[date, ...]]] = []
    week_start = min(weeks_from or delivery_on, delivery_on)
    while week_start < next_on:
        week_end = min(week_start + timedelta(days=7), next_on)
        weeks.append(
            compute_dinners_needed(
                week_start,
                week_end,
                calendar,
                existing_plan,
                dinners_per_week=dinners_per_week,
                in_cart_recipe_count=0 if weeks else in_cart_recipe_count,
                open_from=delivery_on,
            )
        )
        week_start = week_end
    recipe_map = {r.recipe_id: r for r in recipes}
    existing_by_date = {e.plan_date: e for e in existing_plan}

    # Dinner kind limits scaled by ceil(M * horizon_days / 7.0)
    kind_limits: dict[str, int] = {}
    for r in rules:
        if (
            r.kind is RuleKind.LIMIT
            and r.match_on is RuleMatchOn.DINNER_KIND
            and r.max_per_week is not None
        ):
            kind_key = fold_text(r.pattern).strip()
            kind_limits[kind_key] = math.ceil(r.max_per_week * (horizon_days / 7.0))

    # Weekday preferences and recurring meals
    weekday_prefs: dict[int, list[str]] = {}
    pinned_weekdays: set[int] = set()
    for r in rules:
        if r.kind is RuleKind.PREFER and r.weekday is not None:
            weekday_prefs.setdefault(r.weekday, []).append(fold_text(r.pattern).strip())
            pinned_weekdays.add(r.weekday)

    active_recurring = [
        rm for rm in recurring_meals if is_effective_at(rm.effective_from, rm.effective_until, at)
    ]
    recurring_by_weekday: dict[int, list[str]] = {}
    for rm in active_recurring:
        for wd, rid in rm.per_weekday.items():
            recurring_by_weekday.setdefault(wd, []).append(rid)
            pinned_weekdays.add(wd)

    kind_counts: dict[str, int] = {}
    used_on: dict[str, list[date]] = {}
    already_depts: set[str] = set()
    for e in existing_plan:
        if e.recipe_id is not None and e.status in ("proposed", "accepted", "cooked"):
            used_on.setdefault(e.recipe_id, []).append(e.plan_date)
            rec = recipe_map.get(e.recipe_id)
            if rec is not None:
                already_depts.add(_recipe_dept(rec, skus))
                for k in rec.kinds:
                    kf = fold_text(k)
                    kind_counts[kf] = kind_counts.get(kf, 0) + 1

    def _is_free(recipe_id: str, day: date) -> bool:
        # Long horizons may repeat a dinner, but never within the same week.
        return all(abs((day - d).days) >= _REPEAT_AFTER_DAYS for d in used_on.get(recipe_id, ()))

    def _within_kind_limits(rec: RecipeRecord) -> bool:
        for k in rec.kinds:
            kf = fold_text(k)
            lim = kind_limits.get(kf)
            if lim is not None and kind_counts.get(kf, 0) >= lim:
                return False
        main_sku = main_ingredient(rec, skus)
        if main_sku is not None:
            dkey = main_sku.dept.value
            lim = kind_limits.get(dkey)
            if lim is not None and kind_counts.get(dkey, 0) >= lim:
                return False
        return True

    def _record_kinds(rec: RecipeRecord) -> None:
        recorded: set[str] = set()
        for k in rec.kinds:
            kf = fold_text(k)
            kind_counts[kf] = kind_counts.get(kf, 0) + 1
            recorded.add(kf)
        main_sku = main_ingredient(rec, skus)
        if main_sku is not None and main_sku.dept.value not in recorded:
            kind_counts[main_sku.dept.value] = kind_counts.get(main_sku.dept.value, 0) + 1

    safe_pool = [
        r
        for r in sorted(recipes, key=lambda rec: rec.recipe_id)
        if _is_recipe_safe(r, skus, hard_specs, excluded_titles, blocked_recipe_ids)
    ]

    remaining = [needed for needed, _dates in weeks]
    result: list[DinnerPlanEntry] = [
        e for e in existing_plan if delivery_on <= e.plan_date < next_on
    ]
    for week, day in ((w, d) for w, (_needed, dates) in enumerate(weeks) for d in dates):
        if remaining[week] <= 0:
            continue
        if day in existing_by_date and existing_by_date[day].chosen_by == "household":
            continue
        slot = calendar.resolve(day)
        max_prep = slot.max_prep_minutes

        day_candidates = [
            r
            for r in safe_pool
            if _is_free(r.recipe_id, day)
            and _within_kind_limits(r)
            and (max_prep is None or r.prep_minutes is None or r.prep_minutes <= max_prep)
        ]
        if not day_candidates:
            continue

        chosen: RecipeRecord | None = None
        for wanted in recurring_by_weekday.get(day.weekday(), ()):
            match = _match_recurring(wanted, day_candidates)
            if match is not None:
                chosen = match
                break

        if chosen is None:
            prefs = weekday_prefs.get(day.weekday(), ())
            if prefs:
                pref_cands = [
                    r
                    for r in day_candidates
                    if any(
                        p in fold_text(r.title) or p in {fold_text(k) for k in r.kinds}
                        for p in prefs
                    )
                ]
                if pref_cands:
                    day_candidates = pref_cands

        if chosen is None:
            chosen = min(
                day_candidates,
                key=lambda r: (
                    -_score_candidate(r, day, frozenset(already_depts), skus),
                    r.recipe_id,
                ),
            )

        used_on.setdefault(chosen.recipe_id, []).append(day)
        already_depts.add(_recipe_dept(chosen, skus))
        _record_kinds(chosen)
        result.append(
            DinnerPlanEntry(
                plan_date=day,
                cycle_anchor_on=delivery_on,
                recipe_id=chosen.recipe_id,
                status="proposed",
                chosen_by="fallback",
                reason=Reason("meals.fallback_selected"),
            )
        )
        remaining[week] -= 1

    return arrange_freshness(
        result,
        recipe_map,
        skus,
        cycle_anchor_on=delivery_on,
        pinned_weekdays=frozenset(pinned_weekdays),
        max_prep_by_date={
            e.plan_date: limit
            for e in result
            if (limit := calendar.resolve(e.plan_date).max_prep_minutes) is not None
        },
    )
