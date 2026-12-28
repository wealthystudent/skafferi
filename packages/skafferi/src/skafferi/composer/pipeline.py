# SPDX-License-Identifier: Apache-2.0

"""14-stage pure declarative basket composer pipeline (Spec 03 §6.2)."""

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime

from skafferi.composer.budget import line_total_minor, solve_budget
from skafferi.composer.models import (
    CartProposal,
    CheaperMealCandidate,
    HumanEditSnapshot,
    OfferSnapshot,
    ProposalLayer,
    ProposalLine,
)
from skafferi.consumption import StapleEstimate
from skafferi.identity.allergens import AllergenVerdict
from skafferi.identity.cart_contract import LiveCartLine, RefusalSignal
from skafferi.identity.household import HouseholdRule, RuleKind, RuleSeverity
from skafferi.identity.ids import HouseholdId, ItemId, SkuId, StoreKey
from skafferi.identity.reason import Reason
from skafferi.inventory import (
    InventoryParams,
    InventorySku,
    PantryEntry,
    PantryUsage,
    PolicyKind,
    ProductPolicy,
    SubstitutionRule,
    active_policies,
    allocate_largest_remainder,
    compute_keep_on_hand_units,
    evaluate_sku_rules,
    is_confirmed_low,
    is_delegated_slow_staple,
    is_human_managed,
    project_pantry,
    resolve_substitution,
    scale_weekly_cap_for_horizon,
    scale_weekly_min_for_horizon,
    select_stand_in,
    spread_group_floor,
)
from skafferi.meals import DinnerIngredientNeed
from skafferi.presence import PresenceCalendar


@dataclass(slots=True)
class _Draft:
    sku_id: SkuId
    quantity_milli: int
    layer: ProposalLayer
    source: str
    reason: Reason
    locked: bool
    confidence: float
    score: float
    from_recipe_id: str | None = None
    is_own_dinner: bool = False
    is_counted_min: bool = False
    dinner_recipe_ids: set[str] | None = None


@dataclass(frozen=True, slots=True)
class ComposeInputs:
    """All precomputed point-in-time inputs passed into compose_basket."""

    household_id: HouseholdId
    store_key: StoreKey
    cycle_id: str
    delivery_on: date
    next_on: date
    now: datetime
    currency: str
    calendar: PresenceCalendar
    skus: Mapping[SkuId, InventorySku]
    sku_store_refs: Mapping[SkuId, str]
    staple_estimates: Sequence[StapleEstimate]
    dinner_needs: Sequence[DinnerIngredientNeed]
    offers: Mapping[SkuId, OfferSnapshot]
    rules: Sequence[HouseholdRule] = ()
    policies: Sequence[ProductPolicy] = ()
    substitutions: Sequence[SubstitutionRule] = ()
    pantry: Mapping[str, PantryEntry] | None = None
    pantry_usage: Mapping[str, PantryUsage] | None = None
    refusal_signals: Mapping[SkuId, RefusalSignal] | None = None
    refusals_applied_in_consumption: bool = False
    live_cart_lines: Sequence[LiveCartLine] = ()
    standing_baseline_milli: Mapping[SkuId, int] | None = None
    human_edits: Sequence[HumanEditSnapshot] = ()
    member_shares: Mapping[SkuId, float] | None = None
    confidence_floor: float = 0.70
    median_main_lines: float = 30.0
    budget_target_minor: int | None = None
    stated_headroom_minor: int | None = None
    recent_household_added_minor: Sequence[int] = ()
    max_cart_amount_minor: int | None = None
    max_line_quantity: int | None = None
    delivery_fee_minor: int = 0
    cheaper_meal_candidates: Sequence[CheaperMealCandidate] = ()
    dry_run: bool = True
    inventory_params: InventoryParams | None = None
    stock_preallocated_for_dinners: bool = False
    pantry_low_concepts: frozenset[str] = frozenset()


_LAYER_PRIORITY: dict[ProposalLayer, int] = {
    "human": 0,
    "dinner": 1,
    "floor": 2,
    "pantry": 3,
    "staple": 4,
}


def _merge_drafts(drafts: Sequence[_Draft]) -> dict[SkuId, _Draft]:
    """Non-additive merge per sku_id (dinner wins layer/locked; max demand)."""
    merged: dict[SkuId, _Draft] = {}
    for d in drafts:
        if d.quantity_milli <= 0:
            continue
        existing = merged.get(d.sku_id)
        if existing is None:
            merged[d.sku_id] = _Draft(
                sku_id=d.sku_id,
                quantity_milli=d.quantity_milli,
                layer=d.layer,
                source=d.source,
                reason=d.reason,
                locked=d.locked,
                confidence=d.confidence,
                score=d.score,
                from_recipe_id=d.from_recipe_id,
                is_own_dinner=d.is_own_dinner,
                is_counted_min=d.is_counted_min,
                dinner_recipe_ids=set(d.dinner_recipe_ids) if d.dinner_recipe_ids else None,
            )
            continue

        # Merge dinner recipe ownership; >=2 dinners clears from_recipe_id.
        rids: set[str] = set()
        if existing.dinner_recipe_ids:
            rids.update(existing.dinner_recipe_ids)
        elif existing.from_recipe_id:
            rids.add(existing.from_recipe_id)
        if d.dinner_recipe_ids:
            rids.update(d.dinner_recipe_ids)
        elif d.from_recipe_id:
            rids.add(d.from_recipe_id)

        if _LAYER_PRIORITY[d.layer] < _LAYER_PRIORITY[existing.layer]:
            winner = d
            loser = existing
        elif _LAYER_PRIORITY[d.layer] == _LAYER_PRIORITY[existing.layer]:
            winner = (
                d if (d.locked and not existing.locked) or d.score > existing.score else existing
            )
            loser = existing if winner is d else d
        else:
            winner = existing
            loser = d

        # Multi-dinner additive qty is done before _merge; here dinner vs staple uses max().
        qty = max(existing.quantity_milli, d.quantity_milli)
        merged[d.sku_id] = _Draft(
            sku_id=d.sku_id,
            quantity_milli=qty,
            layer=winner.layer,
            source=winner.source,
            reason=winner.reason,
            locked=winner.locked or loser.locked,
            confidence=max(winner.confidence, loser.confidence),
            score=max(winner.score, loser.score),
            from_recipe_id=next(iter(rids)) if len(rids) == 1 else None,
            is_own_dinner=winner.is_own_dinner or loser.is_own_dinner,
            is_counted_min=winner.is_counted_min or loser.is_counted_min,
            dinner_recipe_ids=rids if rids else None,
        )
    return merged


def _skus_with_offers(inputs: ComposeInputs) -> dict[SkuId, InventorySku]:
    """Overlay point-in-time offer availability/prices onto InventorySku records."""
    enriched: dict[SkuId, InventorySku] = {}
    for sid, sku in inputs.skus.items():
        offer = inputs.offers.get(sid)
        if offer is None:
            enriched[sid] = sku
        else:
            enriched[sid] = InventorySku(
                sku_id=sku.sku_id,
                store_key=sku.store_key,
                name=sku.name,
                concept_key=sku.concept_key,
                dept=sku.dept,
                storage=sku.storage,
                store_category_key=sku.store_category_key,
                quantity=sku.quantity,
                item_id=sku.item_id,
                available=offer.available if offer.available is not None else sku.available,
                unit_price=offer.unit_price if offer.unit_price is not None else sku.unit_price,
                safety=sku.safety,
            )
    return enriched


def compose_basket(inputs: ComposeInputs) -> CartProposal:
    """Execute the 14-stage deterministic basket composition pipeline (Spec 03 §6.2)."""
    # Stage 1: Snapshot inputs
    horizon_days = max(1, (inputs.next_on - inputs.delivery_on).days)
    horizon_home_days = max(
        0.0, inputs.calendar.home_days_forward(inputs.delivery_on, inputs.next_on)
    )
    eff_policies = active_policies(inputs.policies, at=inputs.now)
    skus = _skus_with_offers(inputs)
    pantry_map = inputs.pantry or {}
    pantry_usage_map = inputs.pantry_usage or {}
    tracked_concepts = frozenset(pantry_map)
    est_by_sku = {est.sku_id: est for est in inputs.staple_estimates}
    warnings: list[Reason] = []
    ask_sku_ids: list[SkuId] = []
    blocked_dinner_recipe_ids: set[str] = set()
    human_allergen_warnings: list[tuple[SkuId, Reason]] = []
    sold_out_locked_sku_ids: list[SkuId] = []
    blocked_by_allergen_skus: set[SkuId] = set()

    # Collect human_managed store_category_keys (by_need)
    hm_need_categories = frozenset(
        sku.store_category_key
        for sku in skus.values()
        if sku.store_category_key is not None
        and any(
            p.policy is PolicyKind.HUMAN_MANAGED and p.sku_id == sku.sku_id for p in eff_policies
        )
    )

    # Stage 2: Generate dinner_lines and staple_lines independently
    dinner_qty: dict[SkuId, int] = defaultdict(int)
    dinner_recipes: dict[SkuId, set[str]] = defaultdict(set)
    dinner_reason: dict[SkuId, Reason] = {}
    dinner_own: dict[SkuId, bool] = defaultdict(bool)
    for need in inputs.dinner_needs:
        if need.at_home or need.quantity_milli <= 0:
            continue
        sku = skus.get(need.sku_id)
        if sku is not None and is_human_managed(
            eff_policies,
            sku,
            at=inputs.now,
            proposed_quantity_milli=need.quantity_milli,
            need_category_keys=hm_need_categories,
        ):
            warnings.append(Reason("inventory.human_managed_skipped"))
            continue
        dinner_qty[need.sku_id] += need.quantity_milli
        dinner_recipes[need.sku_id].add(need.recipe_id)
        dinner_reason.setdefault(need.sku_id, need.reason)
        if need.source == "own":
            dinner_own[need.sku_id] = True

    dinner_drafts: list[_Draft] = []
    for sid in sorted(dinner_qty):
        rids = dinner_recipes[sid]
        dinner_drafts.append(
            _Draft(
                sku_id=sid,
                quantity_milli=dinner_qty[sid],
                layer="dinner",
                source="dinner",
                reason=dinner_reason[sid],
                locked=True,
                confidence=1.0,
                score=math.inf,
                from_recipe_id=next(iter(rids)) if len(rids) == 1 else None,
                is_own_dinner=dinner_own[sid],
                dinner_recipe_ids=set(rids),
            )
        )

    # Staple candidate pool NEVER reduced by number of dinner lines.
    # human_managed and tracked slow_staple filtered BEFORE applying candidate limit.
    staple_cap = max(1, round(inputs.median_main_lines * 1.15))
    eligible_staples: list[StapleEstimate] = []
    for est in sorted(
        inputs.staple_estimates,
        key=lambda e: (-e.calibrated_score, -e.raw_score, e.sku_id),
    ):
        if est.recommended_quantity_milli <= 0:
            continue
        sku = skus.get(est.sku_id)
        if sku is None:
            continue
        if is_human_managed(
            eff_policies,
            sku,
            at=inputs.now,
            proposed_quantity_milli=est.recommended_quantity_milli,
            need_category_keys=hm_need_categories,
        ):
            continue
        delegated, _ = is_delegated_slow_staple(
            eff_policies,
            sku,
            at=inputs.now,
            tracked_pantry_concepts=tracked_concepts,
        )
        if delegated:
            # Allow a delegated slow_staple back into replenishment when explicitly marked low.
            p_entry = pantry_map.get(sku.concept_key)
            is_explicit_low = sku.concept_key in inputs.pantry_low_concepts or (
                p_entry is not None and is_confirmed_low(p_entry, params=inputs.inventory_params)
            )
            if not is_explicit_low:
                continue
        eligible_staples.append(est)

    staple_drafts: list[_Draft] = []
    for est in eligible_staples[:staple_cap]:
        if est.calibrated_score < inputs.confidence_floor:
            continue
        staple_drafts.append(
            _Draft(
                sku_id=est.sku_id,
                quantity_milli=est.recommended_quantity_milli,
                layer="staple",
                source="consumption",
                reason=est.reason,
                locked=False,
                confidence=est.usage_rate.confidence,
                score=est.calibrated_score,
            )
        )

    # Stage 3: Non-additive dinner-vs-staple merge
    merged = _merge_drafts([*dinner_drafts, *staple_drafts])

    # Stage 4: Cycle-safe substitutions + conditional re-merge (F3)
    substituted_drafts: list[_Draft] = []
    for sid in sorted(merged):
        draft = merged[sid]
        res = resolve_substitution(
            sid,
            skus,
            inputs.substitutions,
            inputs.rules,
            at=inputs.now,
            params=inputs.inventory_params,
        )
        if res.reason is not None:
            warnings.append(res.reason)
        if res.resolved_sku_id != sid:
            substituted_drafts.append(
                _Draft(
                    sku_id=res.resolved_sku_id,
                    quantity_milli=draft.quantity_milli,
                    layer=draft.layer,
                    source=draft.source,
                    reason=draft.reason,
                    locked=draft.locked,
                    confidence=min(draft.confidence, res.confidence),
                    score=draft.score,
                    from_recipe_id=draft.from_recipe_id,
                    is_own_dinner=draft.is_own_dinner,
                    is_counted_min=draft.is_counted_min,
                    dinner_recipe_ids=draft.dinner_recipe_ids,
                )
            )
        else:
            substituted_drafts.append(draft)
    merged = _merge_drafts(substituted_drafts)

    # Stage 5: Apply refusal and quantity-cap lessons (F19; skip own dinners)
    if inputs.refusal_signals:
        after_refusal: dict[SkuId, _Draft] = {}
        for sid, draft in sorted(merged.items()):
            sig = inputs.refusal_signals.get(sid)
            if sig is None:
                after_refusal[sid] = draft
                continue
            if draft.is_own_dinner:
                after_refusal[sid] = draft
                continue
            if draft.layer == "dinner":
                if sig.is_refused:
                    warnings.append(Reason("learning.refusal_omitted"))
                    continue
                after_refusal[sid] = draft
                continue
            score = draft.score
            if not draft.locked and not inputs.refusals_applied_in_consumption:
                score = draft.score * sig.keep_factor
                if score < inputs.confidence_floor:
                    warnings.append(Reason("learning.refusal_dampened"))
                    continue
            qty = draft.quantity_milli
            if not draft.locked and sig.qty_cap_milli is not None and qty > sig.qty_cap_milli:
                qty = sig.qty_cap_milli
                warnings.append(Reason("learning.qty_capped", {"cap": qty // 1000}))
            after_refusal[sid] = _Draft(
                sku_id=draft.sku_id,
                quantity_milli=qty,
                layer=draft.layer,
                source=draft.source,
                reason=draft.reason,
                locked=draft.locked,
                confidence=draft.confidence,
                score=score,
                from_recipe_id=draft.from_recipe_id,
                is_own_dinner=draft.is_own_dinner,
                is_counted_min=draft.is_counted_min,
                dinner_recipe_ids=draft.dinner_recipe_ids,
            )
        merged = after_refusal

    # Stage 6: Dinner-needs deduction across strong item_id only (no loose category matches)
    dinner_by_item_milli: dict[ItemId, tuple[str | None, int]] = {}
    dinner_by_item_units: dict[ItemId, int] = defaultdict(int)
    for draft in merged.values():
        if draft.layer != "dinner":
            continue
        sku = skus.get(draft.sku_id)
        if sku is None or sku.item_id is None:
            continue
        dinner_by_item_units[sku.item_id] += draft.quantity_milli
        if sku.quantity is not None:
            m = sku.quantity.for_units(draft.quantity_milli)
            prev = dinner_by_item_milli.get(sku.item_id)
            if prev is None:
                dinner_by_item_milli[sku.item_id] = (m.dimension.value, m.amount_milli)
            elif prev[0] == m.dimension.value:
                dinner_by_item_milli[sku.item_id] = (prev[0], prev[1] + m.amount_milli)
            else:
                dinner_by_item_milli[sku.item_id] = (None, 0)

    for sid in sorted(merged):
        draft = merged[sid]
        if draft.layer != "staple" or draft.locked or draft.is_counted_min:
            continue
        sku = skus.get(sid)
        if sku is None or sku.item_id is None:
            continue
        if sku.item_id not in dinner_by_item_units:
            continue
        dim_pair = dinner_by_item_milli.get(sku.item_id)
        if (
            dim_pair is not None
            and dim_pair[0] is not None
            and sku.quantity is not None
            and sku.quantity.dimension.value == dim_pair[0]
        ):
            reduced_measure = max(
                0,
                sku.quantity.for_units(draft.quantity_milli).amount_milli - dim_pair[1],
            )
            if reduced_measure == 0:
                del merged[sid]
            else:
                new_units = math.ceil(reduced_measure / sku.quantity.amount_milli)
                merged[sid] = _Draft(
                    sku_id=draft.sku_id,
                    quantity_milli=new_units * 1000,
                    layer=draft.layer,
                    source=draft.source,
                    reason=draft.reason,
                    locked=draft.locked,
                    confidence=draft.confidence,
                    score=draft.score,
                )

    # Stage 7: Horizon-scaled weekly_cap and counted minimums
    weekly_cap_policies = [p for p in eff_policies if p.policy is PolicyKind.WEEKLY_CAP]
    grouped_caps: dict[str, list[ProductPolicy]] = defaultdict(list)
    ungrouped_caps: list[ProductPolicy] = []
    for pol in weekly_cap_policies:
        if pol.group_key:
            grouped_caps[pol.group_key].append(pol)
        else:
            ungrouped_caps.append(pol)

    for pol in ungrouped_caps:
        if pol.sku_id is None or pol.max_units_per_week_milli is None:
            continue
        if pol.sku_id in merged:
            cap_h = scale_weekly_cap_for_horizon(
                pol.max_units_per_week_milli, horizon_home_days or horizon_days
            )
            cap_milli = cap_h * 1000
            d = merged[pol.sku_id]
            if d.quantity_milli > cap_milli:
                if cap_milli <= 0:
                    del merged[pol.sku_id]
                else:
                    merged[pol.sku_id] = _Draft(
                        sku_id=d.sku_id,
                        quantity_milli=cap_milli,
                        layer=d.layer,
                        source=d.source,
                        reason=Reason("inventory.weekly_cap_trimmed", {"cap": cap_h}),
                        locked=d.locked,
                        confidence=d.confidence,
                        score=d.score,
                        from_recipe_id=d.from_recipe_id,
                        is_own_dinner=d.is_own_dinner,
                        is_counted_min=d.is_counted_min,
                        dinner_recipe_ids=d.dinner_recipe_ids,
                    )

    shares_map = inputs.member_shares or {}
    for gkey in sorted(grouped_caps):
        members = grouped_caps[gkey]
        member_skus = sorted({p.sku_id for p in members if p.sku_id is not None})
        if not member_skus:
            continue
        is_counted = any(
            (p.min_units_per_week_milli or 0) > 0 or (p.member_min_units_milli or 0) > 0
            for p in members
        )
        max_milli_vals = [
            p.max_units_per_week_milli for p in members if p.max_units_per_week_milli is not None
        ]
        group_cap_h: int | None = (
            scale_weekly_cap_for_horizon(max(max_milli_vals), horizon_home_days or horizon_days)
            if max_milli_vals
            else None
        )
        if is_counted:
            group_min_milli = max((p.min_units_per_week_milli or 0) for p in members)
            min_h = scale_weekly_min_for_horizon(group_min_milli, horizon_home_days or horizon_days)
            member_mins = {
                p.sku_id: scale_weekly_min_for_horizon(
                    p.member_min_units_milli, horizon_home_days or horizon_days
                )
                for p in members
                if p.sku_id is not None
                and p.member_min_units_milli is not None
                and p.member_min_units_milli > 0
            }
            group_shares = {sid: shares_map.get(sid, 0.0) for sid in member_skus}
            total_target = min_h
            if group_cap_h is not None:
                total_target = max(sum(member_mins.values()), min(total_target, group_cap_h))
            alloc = allocate_largest_remainder(total_target, group_shares, member_mins)
            for sid, units in alloc.items():
                if units <= 0:
                    continue
                if sid in merged:
                    d = merged[sid]
                    merged[sid] = _Draft(
                        sku_id=d.sku_id,
                        quantity_milli=max(d.quantity_milli, units * 1000),
                        layer=d.layer,
                        source=d.source,
                        reason=d.reason,
                        locked=d.locked,
                        confidence=d.confidence,
                        score=d.score,
                        from_recipe_id=d.from_recipe_id,
                        is_own_dinner=d.is_own_dinner,
                        is_counted_min=True,
                        dinner_recipe_ids=d.dinner_recipe_ids,
                    )
                elif sid in skus:
                    merged[sid] = _Draft(
                        sku_id=sid,
                        quantity_milli=units * 1000,
                        layer="staple",
                        source="weekly_cap",
                        reason=Reason("inventory.weekly_minimum_added", {"minimum": units}),
                        locked=False,
                        confidence=0.8,
                        score=0.9,
                        is_counted_min=True,
                    )
            if group_cap_h is not None:
                current_total = sum(
                    merged[sid].quantity_milli for sid in member_skus if sid in merged
                )
                cap_milli = group_cap_h * 1000
                while current_total > cap_milli:
                    trimmable = [
                        sid
                        for sid in member_skus
                        if sid in merged
                        and not merged[sid].locked
                        and merged[sid].quantity_milli > member_mins.get(sid, 0) * 1000
                    ]
                    if not trimmable:
                        break
                    weakest = min(trimmable, key=lambda sid: (merged[sid].score, sid))
                    d = merged[weakest]
                    floor_milli = member_mins.get(weakest, 0) * 1000
                    cut = min(current_total - cap_milli, d.quantity_milli - floor_milli)
                    new_q = d.quantity_milli - cut
                    current_total -= cut
                    if new_q <= 0:
                        del merged[weakest]
                    else:
                        merged[weakest] = _Draft(
                            sku_id=d.sku_id,
                            quantity_milli=new_q,
                            layer=d.layer,
                            source=d.source,
                            reason=Reason("inventory.weekly_cap_trimmed", {"cap": group_cap_h}),
                            locked=d.locked,
                            confidence=d.confidence,
                            score=d.score,
                            is_counted_min=d.is_counted_min,
                        )
        else:
            # Alternative group: keep single winner ranked by (prefer, pack_measure, qty, score).
            present = [sid for sid in member_skus if sid in merged]
            if present:
                prefer_id = next(
                    (p.prefer_sku_id for p in members if p.prefer_sku_id is not None), None
                )

                def _alt_key(
                    sid: SkuId,
                    pref: SkuId | None = prefer_id,
                ) -> tuple[int, int, int, float, int]:
                    d = merged[sid]
                    sku_obj = skus.get(sid)
                    pack_m = sku_obj.quantity.amount_milli if sku_obj and sku_obj.quantity else 0
                    return (
                        1 if pref is not None and sid == pref else 0,
                        pack_m,
                        d.quantity_milli,
                        d.score,
                        -int(sid),
                    )

                winner_id = max(present, key=_alt_key)
                for sid in present:
                    if sid != winner_id and not merged[sid].locked:
                        del merged[sid]
                if group_cap_h is not None:
                    w = merged[winner_id]
                    cap_milli = group_cap_h * 1000
                    if w.quantity_milli > cap_milli:
                        merged[winner_id] = _Draft(
                            sku_id=w.sku_id,
                            quantity_milli=cap_milli,
                            layer=w.layer,
                            source=w.source,
                            reason=Reason("inventory.weekly_cap_trimmed", {"cap": group_cap_h}),
                            locked=w.locked,
                            confidence=w.confidence,
                            score=w.score,
                            from_recipe_id=w.from_recipe_id,
                            is_own_dinner=w.is_own_dinner,
                            dinner_recipe_ids=w.dinner_recipe_ids,
                        )

    # Stage 8: Pantry projection (sole stock deduction owner for tracked pantry concepts)
    weekly_cap_skus = {p.sku_id for p in weekly_cap_policies if p.sku_id is not None}
    skus_by_concept: dict[str, list[InventorySku]] = defaultdict(list)
    for sku_obj in skus.values():
        skus_by_concept[sku_obj.concept_key].append(sku_obj)

    dinner_units_by_concept: dict[str, float] = defaultdict(float)
    if not inputs.stock_preallocated_for_dinners:
        for d in merged.values():
            if d.layer == "dinner":
                sku = skus.get(d.sku_id)
                if sku is not None:
                    dinner_units_by_concept[sku.concept_key] += d.quantity_milli / 1000.0

    for sid in sorted(merged):
        d = merged[sid]
        sku = skus.get(sid)
        if sku is None or sku.concept_key not in pantry_map:
            continue
        entry = pantry_map[sku.concept_key]
        est_obj = est_by_sku.get(sid)
        _, slow_wpu = is_delegated_slow_staple(
            eff_policies,
            sku,
            at=inputs.now,
            tracked_pantry_concepts=tracked_concepts,
        )
        proj = project_pantry(
            entry,
            inputs.calendar,
            on=inputs.next_on,
            usage_rate=est_obj.usage_rate if est_obj is not None else None,
            slow_staple_weeks_per_unit=slow_wpu,
            pantry_usage=pantry_usage_map.get(sku.concept_key),
            planned_dinner_units=dinner_units_by_concept.get(sku.concept_key, 0.0),
            storage=sku.storage,
            params=inputs.inventory_params,
        )
        if proj.should_restock and proj.reason is not None:
            keep_layer: ProposalLayer = "dinner" if d.layer == "dinner" else "pantry"
            merged[sid] = _Draft(
                sku_id=d.sku_id,
                quantity_milli=max(1000, d.quantity_milli),
                layer=keep_layer,
                source=d.source if keep_layer == "dinner" else "pantry",
                reason=d.reason if keep_layer == "dinner" else proj.reason,
                locked=True,
                confidence=proj.confidence,
                score=math.inf,
                from_recipe_id=d.from_recipe_id,
                is_own_dinner=d.is_own_dinner,
                dinner_recipe_ids=d.dinner_recipe_ids,
            )
        elif proj.status == "covered" and (
            (
                d.layer == "staple"
                and not d.locked
                and (
                    entry.confirmed_units_milli is not None
                    or est_obj is None
                    or est_obj.virtual_stock <= 0.0
                )
            )
            or (
                not inputs.stock_preallocated_for_dinners
                and d.layer == "dinner"
                and sid in weekly_cap_skus
                and proj.projected_units_milli > 0
                and not d.is_own_dinner
            )
            or (
                not inputs.stock_preallocated_for_dinners
                and d.layer == "dinner"
                and d.is_own_dinner
                and entry.confirmed_units_milli is not None
                and entry.confirmed_units_milli >= d.quantity_milli
            )
        ):
            del merged[sid]
        # empty_by_time MUST NEVER auto-buy.

    # Also pin restocks for tracked pantry concepts NOT yet in merged when empty/dinner-depleted
    # or when a delegated slow_staple is explicitly confirmed low.
    merged_concepts = {skus[sid].concept_key for sid in merged if sid in skus}
    for concept_key in sorted(pantry_map):
        if concept_key in merged_concepts:
            continue
        entry = pantry_map[concept_key]
        # CRITICAL: restrict to purchasable current-store, non-human-managed, allergen-ALLOWed SKUs.
        raw_matching = skus_by_concept.get(concept_key)
        if not raw_matching:
            continue
        matching_skus = [
            s
            for s in raw_matching
            if s.store_key == inputs.store_key
            and not is_human_managed(
                eff_policies,
                s,
                at=inputs.now,
                proposed_quantity_milli=1000,
                need_category_keys=hm_need_categories,
            )
            and evaluate_sku_rules(s, inputs.rules)[0].verdict is AllergenVerdict.ALLOW
        ]
        if not matching_skus:
            continue
        rep_sku = min(matching_skus, key=lambda s: s.sku_id)
        est_obj = est_by_sku.get(rep_sku.sku_id)
        delegated_slow, slow_wpu = is_delegated_slow_staple(
            eff_policies,
            rep_sku,
            at=inputs.now,
            tracked_pantry_concepts=tracked_concepts,
        )
        proj = project_pantry(
            entry,
            inputs.calendar,
            on=inputs.next_on,
            usage_rate=est_obj.usage_rate if est_obj is not None else None,
            slow_staple_weeks_per_unit=slow_wpu,
            pantry_usage=pantry_usage_map.get(concept_key),
            planned_dinner_units=dinner_units_by_concept.get(concept_key, 0.0),
            storage=rep_sku.storage,
            params=inputs.inventory_params,
        )
        is_explicit_low = concept_key in inputs.pantry_low_concepts or is_confirmed_low(
            entry, params=inputs.inventory_params
        )
        if proj.should_restock and proj.reason is not None:
            merged[rep_sku.sku_id] = _Draft(
                sku_id=rep_sku.sku_id,
                quantity_milli=1000,
                layer="pantry",
                source="pantry",
                reason=proj.reason,
                locked=True,
                confidence=proj.confidence,
                score=math.inf,
            )
            merged_concepts.add(concept_key)
        elif delegated_slow and is_explicit_low:
            merged[rep_sku.sku_id] = _Draft(
                sku_id=rep_sku.sku_id,
                quantity_milli=1000,
                layer="pantry",
                source="pantry",
                reason=Reason("inventory.pantry_confirmed_empty"),
                locked=False,
                confidence=entry.confidence,
                score=0.95,
            )
            merged_concepts.add(concept_key)

    # Stage 9: keep_on_hand stock floors (single SKU and pooled group floors)
    koh_policies = [p for p in eff_policies if p.policy is PolicyKind.KEEP_ON_HAND]
    koh_groups: dict[str, list[ProductPolicy]] = defaultdict(list)
    koh_singles: list[ProductPolicy] = []
    for pol in koh_policies:
        if pol.group_key:
            koh_groups[pol.group_key].append(pol)
        else:
            koh_singles.append(pol)

    inv_cfg = inputs.inventory_params or InventoryParams()
    eff_horizon_days = horizon_home_days if horizon_home_days > 0 else float(horizon_days)

    def _fresh_koh_have(sku_obj: InventorySku) -> float:
        p_ent = pantry_map.get(sku_obj.concept_key)
        if p_ent is None or p_ent.confidence <= inv_cfg.confidence_delivered:
            return 0.0
        est_i = est_by_sku.get(sku_obj.sku_id)
        p_proj = project_pantry(
            p_ent,
            inputs.calendar,
            on=inputs.next_on,
            usage_rate=est_i.usage_rate if est_i is not None else None,
            pantry_usage=pantry_usage_map.get(sku_obj.concept_key),
            storage=sku_obj.storage,
            params=inv_cfg,
        )
        if p_proj.status == "stale":
            return 0.0
        return max(0.0, p_proj.projected_units_milli / 1000.0)

    for pol in koh_singles:
        if pol.sku_id is None or pol.keep_units_milli is None:
            continue
        sku = skus.get(pol.sku_id)
        if sku is None:
            continue
        est_obj = est_by_sku.get(pol.sku_id)
        weekly_burn = (
            (est_obj.usage_rate.units_per_home_day_milli * 7.0) / 1000.0 if est_obj else 0.0
        )
        have = _fresh_koh_have(sku)
        buy = compute_keep_on_hand_units(
            pol.keep_units_milli,
            weekly_burn,
            have,
            eff_horizon_days,
            params=inv_cfg,
        )
        if buy <= 0:
            if pol.sku_id in merged and not merged[pol.sku_id].locked:
                del merged[pol.sku_id]
        else:
            existing = merged.get(pol.sku_id)
            if existing is not None and existing.layer == "dinner":
                # Keep uncovered dinner demand separate from reserve floor demand.
                total_qty = (
                    existing.quantity_milli + buy * 1000
                    if inputs.stock_preallocated_for_dinners
                    else max(existing.quantity_milli, buy * 1000)
                )
                merged[pol.sku_id] = _Draft(
                    sku_id=pol.sku_id,
                    quantity_milli=total_qty,
                    layer="dinner",
                    source=existing.source,
                    reason=existing.reason,
                    locked=True,
                    confidence=1.0,
                    score=math.inf,
                    from_recipe_id=existing.from_recipe_id,
                    is_own_dinner=existing.is_own_dinner,
                    dinner_recipe_ids=existing.dinner_recipe_ids,
                )
            else:
                merged[pol.sku_id] = _Draft(
                    sku_id=pol.sku_id,
                    quantity_milli=buy * 1000,
                    layer="floor",
                    source="keep_on_hand",
                    reason=Reason("inventory.keep_on_hand_floor"),
                    locked=True,
                    confidence=1.0,
                    score=math.inf,
                )

    for gkey in sorted(koh_groups):
        members = koh_groups[gkey]
        member_skus = sorted(
            {p.sku_id for p in members if p.sku_id is not None and p.sku_id in skus}
        )
        if not member_skus:
            continue
        keep_milli = max((p.keep_units_milli or 0) for p in members)
        pooled_burn = sum(
            ((est_by_sku[sid].usage_rate.units_per_home_day_milli * 7.0) / 1000.0)
            for sid in member_skus
            if sid in est_by_sku
        )
        # Deduplicate shared concept_key so one pantry lot is never counted once per SKU.
        seen_group_concepts: set[str] = set()
        pooled_have = 0.0
        for sid in member_skus:
            c_key = skus[sid].concept_key
            if c_key in seen_group_concepts:
                continue
            seen_group_concepts.add(c_key)
            pooled_have += _fresh_koh_have(skus[sid])
        buy_total = compute_keep_on_hand_units(
            keep_milli,
            pooled_burn,
            pooled_have,
            eff_horizon_days,
            params=inv_cfg,
        )
        for sid in member_skus:
            if sid in merged and not merged[sid].locked:
                del merged[sid]
        if buy_total > 0:
            group_shares = {sid: shares_map.get(sid, 0.0) for sid in member_skus}
            if not any(v > 0 for v in group_shares.values()):
                group_shares = {member_skus[0]: 1.0}
            alloc = spread_group_floor(buy_total, group_shares)
            for sid, units in alloc.items():
                if units <= 0:
                    continue
                existing = merged.get(sid)
                if existing is not None and existing.layer == "dinner":
                    total_qty = (
                        existing.quantity_milli + units * 1000
                        if inputs.stock_preallocated_for_dinners
                        else max(existing.quantity_milli, units * 1000)
                    )
                    merged[sid] = _Draft(
                        sku_id=sid,
                        quantity_milli=total_qty,
                        layer="dinner",
                        source=existing.source,
                        reason=existing.reason,
                        locked=True,
                        confidence=1.0,
                        score=math.inf,
                        from_recipe_id=existing.from_recipe_id,
                        is_own_dinner=existing.is_own_dinner,
                        dinner_recipe_ids=existing.dinner_recipe_ids,
                    )
                else:
                    merged[sid] = _Draft(
                        sku_id=sid,
                        quantity_milli=units * 1000,
                        layer="floor",
                        source="keep_on_hand",
                        reason=Reason("inventory.keep_on_hand_floor"),
                        locked=True,
                        confidence=1.0,
                        score=math.inf,
                    )

    # Stage 10: Availability filter (after pantry & keep_on_hand additions)
    def _merge_avail_draft(existing: _Draft | None, incoming: _Draft) -> _Draft:
        if existing is None:
            return incoming
        rids = set(existing.dinner_recipe_ids or ()) | set(incoming.dinner_recipe_ids or ())
        if existing.from_recipe_id:
            rids.add(existing.from_recipe_id)
        if incoming.from_recipe_id:
            rids.add(incoming.from_recipe_id)
        keep_dinner = existing.layer == "dinner" or incoming.layer == "dinner"
        if existing.layer == "dinner":
            chosen_source = existing.source
            chosen_reason = existing.reason
        elif incoming.layer == "dinner":
            chosen_source = incoming.source
            chosen_reason = incoming.reason
        else:
            chosen_source = incoming.source
            chosen_reason = incoming.reason
        return _Draft(
            sku_id=incoming.sku_id,
            quantity_milli=max(existing.quantity_milli, incoming.quantity_milli),
            layer="dinner" if keep_dinner else existing.layer,
            source=chosen_source,
            reason=chosen_reason,
            locked=existing.locked or incoming.locked,
            confidence=max(existing.confidence, incoming.confidence),
            score=max(existing.score, incoming.score),
            from_recipe_id=next(iter(rids)) if len(rids) == 1 else None,
            is_own_dinner=existing.is_own_dinner or incoming.is_own_dinner,
            dinner_recipe_ids=rids if rids else None,
        )

    all_sku_list = list(skus.values())
    after_avail: dict[SkuId, _Draft] = {}
    for sid, d in sorted(merged.items()):
        sku = skus.get(sid)
        if sku is not None and sku.available is False:
            stand_in = select_stand_in(sku, all_sku_list, inputs.rules, params=inv_cfg)
            if stand_in is not None:
                rep_id = stand_in.replacement_sku_id
                rep_draft = _Draft(
                    sku_id=rep_id,
                    quantity_milli=d.quantity_milli,
                    layer=d.layer,
                    source="stand_in",
                    reason=stand_in.reason,
                    locked=d.locked,
                    confidence=d.confidence,
                    score=d.score,
                    from_recipe_id=d.from_recipe_id,
                    is_own_dinner=d.is_own_dinner,
                    dinner_recipe_ids=d.dinner_recipe_ids,
                )
                after_avail[rep_id] = _merge_avail_draft(after_avail.get(rep_id), rep_draft)
            elif d.locked:
                sold_out_locked_sku_ids.append(sid)
                warnings.append(Reason("composer.locked_line_sold_out", {"item": sku.name}))
            continue
        after_avail[sid] = _merge_avail_draft(after_avail.get(sid), d)
    merged = after_avail

    # Stage 11: Hard/soft rules and full allergen gate (overrides locked=True)
    has_hard_exclude = any(
        r.severity is RuleSeverity.HARD and r.kind is RuleKind.EXCLUDE for r in inputs.rules
    )
    after_rules: dict[SkuId, _Draft] = {}
    for sid, d in sorted(merged.items()):
        sku = skus.get(sid)
        if sku is None:
            if has_hard_exclude:
                blocked_by_allergen_skus.add(sid)
                ask_sku_ids.append(sid)
                warnings.append(Reason("allergen.novel_unknown_ask", {"allergen": "unknown"}))
                if d.layer == "dinner":
                    warnings.append(Reason("inventory.dinner_allergen_blocked"))
                    if d.dinner_recipe_ids:
                        blocked_dinner_recipe_ids.update(d.dinner_recipe_ids)
                    elif d.from_recipe_id:
                        blocked_dinner_recipe_ids.add(d.from_recipe_id)
                continue
            after_rules[sid] = d
            continue
        hard_eval, soft_mult = evaluate_sku_rules(sku, inputs.rules)
        if hard_eval.verdict is not AllergenVerdict.ALLOW:
            blocked_by_allergen_skus.add(sid)
            if hard_eval.verdict is AllergenVerdict.ASK:
                ask_sku_ids.append(sid)
            if hard_eval.reason is not None:
                warnings.append(hard_eval.reason)
            if d.layer == "dinner":
                warnings.append(Reason("inventory.dinner_allergen_blocked"))
                if d.dinner_recipe_ids:
                    blocked_dinner_recipe_ids.update(d.dinner_recipe_ids)
                elif d.from_recipe_id:
                    blocked_dinner_recipe_ids.add(d.from_recipe_id)
            continue
        new_score = d.score if d.locked or math.isinf(d.score) else d.score * soft_mult
        if not d.locked and soft_mult < 1.0 and new_score < inputs.confidence_floor:
            continue
        after_rules[sid] = _Draft(
            sku_id=d.sku_id,
            quantity_milli=d.quantity_milli,
            layer=d.layer,
            source=d.source,
            reason=d.reason,
            locked=d.locked,
            confidence=d.confidence,
            score=new_score,
            from_recipe_id=d.from_recipe_id,
            is_own_dinner=d.is_own_dinner,
            is_counted_min=d.is_counted_min,
            dinner_recipe_ids=d.dinner_recipe_ids,
        )
    merged = after_rules

    # Stage 12: Household cart subtraction (warn on allergen violation, never delete human lines)
    baseline = inputs.standing_baseline_milli or {}
    human_edit_skus = {edit.sku_id for edit in inputs.human_edits}
    # Credit by (concept_key, dimension | None) in physical milli-units (or sale-unit milli when
    # both SKUs lack pack size metadata) so smaller packs never erase larger packs.
    concept_cart_credit: dict[tuple[str, object], int] = defaultdict(int)

    def _add_concept_credit(sku_obj: InventorySku | None, qty_milli: int) -> None:
        if sku_obj is None or not sku_obj.concept_key or qty_milli <= 0:
            return
        if sku_obj.quantity is not None and sku_obj.quantity.amount_milli > 0:
            phys = (qty_milli * sku_obj.quantity.amount_milli) // 1000
            if phys > 0:
                concept_cart_credit[(sku_obj.concept_key, sku_obj.quantity.dimension)] += phys
        else:
            concept_cart_credit[(sku_obj.concept_key, None)] += qty_milli

    household_cart_minor = 0
    for live_line in inputs.live_cart_lines:
        base_qty = baseline.get(live_line.sku_id, 0)
        human_qty = max(0, live_line.quantity_milli - base_qty)
        if human_qty <= 0:
            continue
        sku = skus.get(live_line.sku_id)
        sku_allowed = True
        if sku is not None:
            hard_eval, _ = evaluate_sku_rules(sku, inputs.rules)
            if hard_eval.verdict is not AllergenVerdict.ALLOW and hard_eval.reason is not None:
                human_allergen_warnings.append((live_line.sku_id, hard_eval.reason))
                sku_allowed = False
        elif has_hard_exclude:
            human_allergen_warnings.append(
                (live_line.sku_id, Reason("allergen.novel_unknown_ask", {"allergen": "unknown"}))
            )
            sku_allowed = False
        unit_price = live_line.unit_price_minor
        if unit_price is None and live_line.sku_id in inputs.offers:
            off = inputs.offers[live_line.sku_id]
            unit_price = off.unit_price.amount_minor if off.unit_price is not None else None
        if unit_price is not None:
            household_cart_minor += line_total_minor(unit_price, human_qty)
        excess_qty = human_qty
        if live_line.sku_id in merged:
            d = merged[live_line.sku_id]
            consumed = min(d.quantity_milli, human_qty)
            excess_qty = human_qty - consumed
            rem = d.quantity_milli - human_qty
            if rem <= 0:
                del merged[live_line.sku_id]
            else:
                merged[live_line.sku_id] = _Draft(
                    sku_id=d.sku_id,
                    quantity_milli=rem,
                    layer=d.layer,
                    source=d.source,
                    reason=d.reason,
                    locked=d.locked,
                    confidence=d.confidence,
                    score=d.score,
                    from_recipe_id=d.from_recipe_id,
                    is_own_dinner=d.is_own_dinner,
                    is_counted_min=d.is_counted_min,
                    dinner_recipe_ids=d.dinner_recipe_ids,
                )
        if sku_allowed and excess_qty > 0 and live_line.sku_id not in human_edit_skus:
            _add_concept_credit(sku, excess_qty)

    # Stage 13: Human cart edits before budget solve (never overturn stage 11 hard allergen blocks)
    for edit in inputs.human_edits:
        if edit.edit == "removed":
            merged.pop(edit.sku_id, None)
            continue
        if edit.human_quantity_milli is None or edit.human_quantity_milli <= 0:
            merged.pop(edit.sku_id, None)
            continue
        sku = skus.get(edit.sku_id)
        if edit.sku_id in blocked_by_allergen_skus:
            continue
        if sku is None and has_hard_exclude:
            blocked_by_allergen_skus.add(edit.sku_id)
            ask_sku_ids.append(edit.sku_id)
            human_allergen_warnings.append(
                (edit.sku_id, Reason("allergen.novel_unknown_ask", {"allergen": "unknown"}))
            )
            continue
        if sku is not None:
            hard_eval, _ = evaluate_sku_rules(sku, inputs.rules)
            if hard_eval.verdict is not AllergenVerdict.ALLOW:
                blocked_by_allergen_skus.add(edit.sku_id)
                if hard_eval.reason is not None:
                    human_allergen_warnings.append((edit.sku_id, hard_eval.reason))
                continue
        existing = merged.get(edit.sku_id)
        existing_qty = existing.quantity_milli if existing is not None else 0
        merged[edit.sku_id] = _Draft(
            sku_id=edit.sku_id,
            quantity_milli=edit.human_quantity_milli,
            layer="human",
            source="human_edit",
            reason=Reason(
                "cart_sync.human_edit_preserved", {"quantity": edit.human_quantity_milli // 1000}
            ),
            locked=True,
            confidence=1.0,
            score=math.inf,
            from_recipe_id=existing.from_recipe_id if existing is not None else None,
        )
        leftover = edit.human_quantity_milli - existing_qty
        if leftover > 0:
            _add_concept_credit(sku, leftover)

    # Deduct cross-SKU concept overlap from unlocked agent lines using comparable pack sizes.
    if concept_cart_credit:
        candidate_sids = sorted(
            (
                sid
                for sid, d in merged.items()
                if d.layer != "human" and not d.locked and sid in skus
            ),
            key=lambda sid: (merged[sid].score, int(sid)),
        )
        for sid in candidate_sids:
            target_sku = skus[sid]
            ck = target_sku.concept_key
            if not ck:
                continue
            d = merged[sid]
            if target_sku.quantity is not None and target_sku.quantity.amount_milli > 0:
                credit_key: tuple[str, object] = (ck, target_sku.quantity.dimension)
                credit_phys = concept_cart_credit.get(credit_key, 0)
                if credit_phys <= 0:
                    continue
                pack_phys = target_sku.quantity.amount_milli
                whole_packs = credit_phys // pack_phys
                if whole_packs <= 0:
                    continue
                used_milli = min(d.quantity_milli, whole_packs * 1000)
                used_phys = (used_milli * pack_phys) // 1000
                concept_cart_credit[credit_key] = credit_phys - used_phys
            else:
                credit_key = (ck, None)
                credit_milli = concept_cart_credit.get(credit_key, 0)
                if credit_milli <= 0:
                    continue
                used_milli = min(d.quantity_milli, credit_milli)
                concept_cart_credit[credit_key] = credit_milli - used_milli
            rem = d.quantity_milli - used_milli
            if rem <= 0:
                del merged[sid]
            else:
                merged[sid] = _Draft(
                    sku_id=d.sku_id,
                    quantity_milli=rem,
                    layer=d.layer,
                    source=d.source,
                    reason=d.reason,
                    locked=d.locked,
                    confidence=d.confidence,
                    score=d.score,
                    from_recipe_id=d.from_recipe_id,
                    is_own_dinner=d.is_own_dinner,
                    is_counted_min=d.is_counted_min,
                    dinner_recipe_ids=d.dinner_recipe_ids,
                )

    # Stage 14: Pricing and exact-Money headroom budget solver
    pre_budget_lines: list[ProposalLine] = []
    for sid in sorted(merged):
        d = merged[sid]
        sku = skus.get(sid)
        quantity_milli = d.quantity_milli
        # One line over the limit would stop the whole cart: buy up to it and say so.
        if inputs.max_line_quantity is not None and d.layer != "human":
            max_milli = inputs.max_line_quantity * 1000
            if quantity_milli > max_milli:
                quantity_milli = max_milli
                warnings.append(
                    Reason(
                        "composer.line_capped",
                        {
                            "item": sku.name if sku is not None else str(sid),
                            "needed": -(-d.quantity_milli // 1000),
                            "max_qty": inputs.max_line_quantity,
                        },
                    )
                )
        offer = inputs.offers.get(sid)
        price_minor: int | None = None
        if offer is not None and offer.unit_price is not None:
            if offer.unit_price.currency == inputs.currency:
                price_minor = offer.unit_price.amount_minor
        elif (
            sku is not None
            and sku.unit_price is not None
            and sku.unit_price.currency == inputs.currency
        ):
            price_minor = sku.unit_price.amount_minor
        pre_budget_lines.append(
            ProposalLine(
                sku_id=sid,
                store_ref=inputs.sku_store_refs.get(sid, str(sid)),
                name_snapshot=sku.name if sku is not None else str(sid),
                quantity_milli=quantity_milli,
                layer=d.layer,
                source=d.source,
                reason=d.reason,
                unit_price_minor=price_minor,
                currency=inputs.currency,
                locked=d.locked,
                confidence=d.confidence,
                score=d.score,
                from_recipe_id=d.from_recipe_id,
            )
        )

    final_lines, budget = solve_budget(
        pre_budget_lines,
        currency=inputs.currency,
        budget_target_minor=inputs.budget_target_minor,
        stated_headroom_minor=inputs.stated_headroom_minor,
        recent_household_added_minor=inputs.recent_household_added_minor,
        max_cart_amount_minor=inputs.max_cart_amount_minor,
        household_cart_minor=household_cart_minor,
        delivery_fee_minor=inputs.delivery_fee_minor,
        cheaper_meal_candidates=inputs.cheaper_meal_candidates,
    )
    warnings.extend(budget.reasons)

    return CartProposal(
        household_id=inputs.household_id,
        store_key=inputs.store_key,
        cycle_id=inputs.cycle_id,
        cycle_anchor_on=inputs.delivery_on,
        horizon_days=horizon_days,
        currency=inputs.currency,
        lines=final_lines,
        budget=budget,
        total_minor=budget.agent_total_minor + inputs.delivery_fee_minor,
        delivery_fee_minor=inputs.delivery_fee_minor,
        dry_run=inputs.dry_run,
        created_at=inputs.now,
        warnings=tuple(warnings),
        ask_sku_ids=tuple(sorted(set(ask_sku_ids))),
        blocked_dinner_recipe_ids=tuple(sorted(blocked_dinner_recipe_ids)),
        human_allergen_warnings=tuple(human_allergen_warnings),
        sold_out_locked_sku_ids=tuple(sorted(set(sold_out_locked_sku_ids))),
    )
