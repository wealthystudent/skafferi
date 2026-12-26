# SPDX-License-Identifier: Apache-2.0

"""Zero-leak walk-forward replay harness (Spec 03 §9.1-§9.4)."""

import statistics
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from skafferi.composer import ComposeInputs, OfferSnapshot, compose_basket, line_total_minor
from skafferi.consumption import (
    CalibrationPair,
    ConsumptionEvent,
    ConsumptionLine,
    ConsumptionParams,
    ConsumptionSkuInfo,
    classify_purchases,
    compute_otsu_threshold,
    estimate_horizon_home_days,
    estimate_staples,
    score_m3_raw,
)
from skafferi.identity.ids import HouseholdId, SkuId, StoreKey
from skafferi.identity.purchases import PurchaseKind, PurchaseStatus, RemovalOrigin
from skafferi.inventory import (
    InventoryParams,
    InventorySku,
    PantryEntry,
    PolicyKind,
    ProductPolicy,
    SubstitutionRule,
    absorb_purchase,
    export_f13_residuals,
    select_best_policy,
)
from skafferi.learning import (
    LearningParams,
    PosteriorState,
    ReconciliationResult,
    SwapLookupSku,
    compute_confidence_ramp,
    reconcile_delivery,
    to_learned_swaps,
    to_refusal_signals,
    update_posteriors,
)
from skafferi.meals import (
    DinnerIngredientNeed,
    DinnerPlanEntry,
    MealSkuInfo,
    compute_dinner_needs,
    plan_fallback,
)
from skafferi.presence import PresenceCalendar
from skafferi.replay.metrics import (
    OrderReplayOutcome,
    ReplayMode,
    ReplayReport,
    aggregate_report,
)
from skafferi.replay.ports import HistoryView, PurchaseSnapshot, ReplaySkuSnapshot


@dataclass(frozen=True, slots=True)
class ReplayConfig:
    """Configuration for one deterministic zero-leak walk-forward replay run."""

    mode: ReplayMode = "staple_only"
    consumption_params: ConsumptionParams = field(default_factory=ConsumptionParams)
    inventory_params: InventoryParams = field(default_factory=InventoryParams)
    learning_params: LearningParams = field(default_factory=LearningParams)
    store_key: StoreKey | None = None
    currency: str = "NOK"
    confidence_floor: float | None = None
    warmup_orders: int = 0
    budget_target_minor: int | None = None
    max_cart_amount_minor: int | None = None
    delivery_fee_minor: int = 0
    fallback_dinner: bool = False
    use_ramp: bool = False
    dinners_per_week: int = 4


@dataclass(frozen=True, slots=True)
class _PendingCal:
    order_on: date
    settled_at: datetime | None
    pairs: tuple[CalibrationPair, ...]


@dataclass(frozen=True, slots=True)
class _PendingLearning:
    order_on: date
    settled_at: datetime | None
    recon: ReconciliationResult


@dataclass(frozen=True, slots=True)
class _PendingPantry:
    order_on: date
    settled_at: datetime | None
    lines: tuple[tuple[InventorySku, int], ...]
    absorbed_at: datetime


def _is_observable(
    order_on: date,
    settled_at: datetime | None,
    *,
    h_mode: str,
    decision_on: date,
    decision_utc: datetime,
) -> bool:
    if order_on >= decision_on:
        return False
    if h_mode == "v2_native":
        return settled_at is not None and settled_at < decision_utc
    return True


def _step_sku_meta(
    catalog: Mapping[SkuId, ReplaySkuSnapshot],
    inv_skus: Mapping[SkuId, InventorySku],
    policies: tuple[ProductPolicy, ...],
    *,
    at: datetime,
) -> dict[SkuId, SwapLookupSku]:
    meta: dict[SkuId, SwapLookupSku] = {}
    for sid, s in catalog.items():
        group_key: str | None = None
        inv_sku = inv_skus.get(sid)
        if inv_sku is not None and policies:
            for kind in (PolicyKind.WEEKLY_CAP, PolicyKind.KEEP_ON_HAND):
                pol = select_best_policy(policies, kind, inv_sku, at=at)
                if pol is not None and pol.group_key is not None:
                    group_key = pol.group_key
                    break
        meta[sid] = SwapLookupSku(sku_id=sid, item_id=s.item_id, group_key=group_key)
    return meta


def _to_consumption_events(purchases: tuple[PurchaseSnapshot, ...]) -> list[ConsumptionEvent]:
    return [
        ConsumptionEvent(
            purchase_id=p.purchase_id,
            store_key=p.store_key,
            kind=p.kind,
            kind_source=p.kind_source,
            status=p.status,
            occurred_on=p.occurred_on,
            total_minor=p.total_minor,
            lines=tuple(ConsumptionLine(ln.sku_id, ln.quantity_milli) for ln in p.lines),
            is_special_event=p.is_special_event,
            settled_at=p.settled_at,
        )
        for p in purchases
    ]


def _to_consumption_sku_info(
    catalog: Mapping[SkuId, ReplaySkuSnapshot],
) -> dict[SkuId, ConsumptionSkuInfo]:
    return {
        sid: ConsumptionSkuInfo(
            sku_id=s.sku_id,
            store_key=s.store_key,
            quantity=s.quantity,
            item_id=s.item_id,
        )
        for sid, s in catalog.items()
    }


def _to_inventory_skus(
    catalog: Mapping[SkuId, ReplaySkuSnapshot],
    safety_map: Mapping[SkuId, object],
) -> dict[SkuId, InventorySku]:
    from skafferi.identity.allergens import SkuSafetyProfile

    out: dict[SkuId, InventorySku] = {}
    for sid, s in catalog.items():
        prof = safety_map.get(sid)
        out[sid] = InventorySku(
            sku_id=s.sku_id,
            store_key=s.store_key,
            name=s.name,
            concept_key=s.concept_key,
            dept=s.dept,
            storage=s.storage,
            store_category_key=s.store_category_key,
            quantity=s.quantity,
            item_id=s.item_id,
            safety=prof if isinstance(prof, SkuSafetyProfile) else None,
        )
    return out


def _to_meal_skus(
    catalog: Mapping[SkuId, ReplaySkuSnapshot],
    safety_map: Mapping[SkuId, object],
) -> dict[SkuId, MealSkuInfo]:
    from skafferi.identity.allergens import SkuSafetyProfile

    out: dict[SkuId, MealSkuInfo] = {}
    for sid, s in catalog.items():
        prof = safety_map.get(sid)
        out[sid] = MealSkuInfo(
            sku_id=s.sku_id,
            name=s.name,
            concept_key=s.concept_key,
            dept=s.dept,
            storage=s.storage,
            brand=s.brand,
            store_category_key=s.store_category_key,
            quantity=s.quantity,
            item_id=s.item_id,
            safety=prof if isinstance(prof, SkuSafetyProfile) else None,
        )
    return out


def run_replay(
    view: HistoryView,
    household_id: HouseholdId,
    *,
    config: ReplayConfig | None = None,
) -> ReplayReport:
    """Execute strictly zero-leak walk-forward replay over main orders (Spec 03 §9)."""
    cfg = config if config is not None else ReplayConfig()
    c_params = cfg.consumption_params
    i_params = cfg.inventory_params
    l_params = cfg.learning_params

    catalog = view.catalog()
    sku_refs = {sid: s.ref for sid, s in catalog.items()}
    c_sku_info = _to_consumption_sku_info(catalog)
    all_recipes = view.recipes(household_id)
    h_mode = view.history_mode(household_id)
    storage_by_concept = {s.concept_key: s.storage for s in catalog.values()}

    targets = view.target_orders(household_id, store_key=cfg.store_key)
    if not targets:
        return aggregate_report(
            (),
            mode=cfg.mode,
            model=c_params.model,
            receipt_mode=c_params.receipt_mode,
            history_mode=h_mode,
            currency=cfg.currency,
            otsu_threshold_minor=None,
        )

    # Incremental strictly causal state accumulated strictly AFTER each evaluated order
    # and released only once observable at the decision cutoff.
    cal_history: list[CalibrationPair] = []
    pending_cal: list[_PendingCal] = []
    calibrated_receipt_ids: set[int] = set()
    posteriors: dict[SkuId, PosteriorState] = {}
    pending_learning: list[_PendingLearning] = []
    pantry: dict[str, PantryEntry] = {}
    pending_pantry: list[_PendingPantry] = []
    precision_spend_history: list[float | None] = []
    ramp_mode: str = "cold"
    outcomes: list[OrderReplayOutcome] = []
    last_otsu: int | None = None

    for idx_0, target in enumerate(targets):
        order_index = idx_0 + 1
        decision_on = target.occurred_on
        decision_utc = datetime(
            decision_on.year, decision_on.month, decision_on.day, 0, 0, tzinfo=UTC
        )

        # Flush causal queues whose outcomes are strictly observable at this cutoff.
        if pending_cal:
            still_cal: list[_PendingCal] = []
            for p_cal in pending_cal:
                if _is_observable(
                    p_cal.order_on,
                    p_cal.settled_at,
                    h_mode=h_mode,
                    decision_on=decision_on,
                    decision_utc=decision_utc,
                ):
                    cal_history.extend(p_cal.pairs)
                else:
                    still_cal.append(p_cal)
            pending_cal = still_cal

        if pending_learning:
            still_learn: list[_PendingLearning] = []
            for p_learn in pending_learning:
                if _is_observable(
                    p_learn.order_on,
                    p_learn.settled_at,
                    h_mode=h_mode,
                    decision_on=decision_on,
                    decision_utc=decision_utc,
                ):
                    precision_spend_history.append(p_learn.recon.precision_spend)
                    posteriors = update_posteriors(posteriors, p_learn.recon, params=l_params)
                else:
                    still_learn.append(p_learn)
            pending_learning = still_learn

        if pending_pantry:
            still_pantry: list[_PendingPantry] = []
            for p_pan in pending_pantry:
                if _is_observable(
                    p_pan.order_on,
                    p_pan.settled_at,
                    h_mode=h_mode,
                    decision_on=decision_on,
                    decision_utc=decision_utc,
                ):
                    pantry, _ = absorb_purchase(
                        pantry,
                        p_pan.lines,
                        status=PurchaseStatus.SETTLED,
                        pantry_absorbed_at=None,
                        absorbed_at=p_pan.absorbed_at,
                        params=i_params,
                    )
                else:
                    still_pantry.append(p_pan)
            pending_pantry = still_pantry

        # Strict zero-leak snapshots before decision_on / decision_utc
        past_purchases = view.purchases_before(
            household_id, decision_on, decision_instant=decision_utc
        )
        c_events = _to_consumption_events(past_purchases)
        classified = classify_purchases(
            c_events,
            on=decision_on,
            params=c_params,
            cart_store_key=cfg.store_key,
        )
        main_dates = sorted({ce.event.occurred_on for ce in classified if ce.is_cadence_main})
        non_special_cart_totals = [
            p.total_minor
            for p in past_purchases
            if p.kind is not PurchaseKind.RECEIPT
            and not p.is_special_event
            and p.total_minor > 0
            and (cfg.store_key is None or p.store_key == cfg.store_key)
        ]
        last_otsu = compute_otsu_threshold(
            non_special_cart_totals[-c_params.otsu_lookback :],
            min_orders=c_params.min_orders_for_threshold,
            min_cluster_share=c_params.min_cluster_share,
            min_separation=c_params.min_separation,
        )

        all_sku_ids = sorted(catalog)
        members = view.members_as_of(household_id, decision_utc)
        rules = view.rules_as_of(household_id, decision_utc)
        policies = view.policies_as_of(household_id, decision_utc)
        subs = view.substitutions_as_of(household_id, decision_utc)
        settings = view.settings_as_of(household_id, decision_utc)
        recurring = view.recurring_meals_as_of(household_id, decision_utc)

        # Presence horizon strictly over historical lookback + current forward window
        earliest_d = (
            past_purchases[0].occurred_on if past_purchases else decision_on - timedelta(days=30)
        )
        # Forward horizon uses causal median gap (NEVER peeks at target_next order date!)
        temp_cal = PresenceCalendar(
            view.presence_as_of(
                household_id, earliest_d, decision_on + timedelta(days=28), decision_utc
            ),
            members,
            at=decision_utc,
        )
        causal_horizon = estimate_horizon_home_days(main_dates, temp_cal, params=c_params)
        next_on = decision_on + timedelta(days=max(1, round(causal_horizon)))

        # Point-in-time offers (observed_on <= decision_on, known_at < decision_utc)
        raw_offers = view.offers_as_of(
            all_sku_ids,
            decision_on,
            decision_instant=decision_utc,
            location_ref="",
        )
        offers = {
            sid: OfferSnapshot(
                sku_id=sid,
                observed_on=off.observed_on,
                unit_price=off.unit_price,
                available=off.available,
                location_ref=off.location_ref,
            )
            for sid, off in raw_offers.items()
        }

        safety_map = view.safety_profiles_as_of(household_id, all_sku_ids, decision_utc)
        inv_skus = _to_inventory_skus(catalog, safety_map)
        meal_skus = _to_meal_skus(catalog, safety_map)
        sku_meta = _step_sku_meta(catalog, inv_skus, policies, at=decision_utc)

        # Refusal signals and learned swaps (only in chronological_learning mode)
        refusal_signals = (
            to_refusal_signals(posteriors, params=l_params)
            if cfg.mode == "chronological_learning" and posteriors
            else None
        )
        if cfg.mode == "chronological_learning" and posteriors:
            learned_swap_map = to_learned_swaps(posteriors, params=l_params)
            learned_subs = tuple(
                SubstitutionRule(
                    from_sku_id=from_sid,
                    to_sku_id=to_sid,
                    reason="learned",
                    confidence=l_params.learned_swap_confidence,
                    source="learned",
                    effective_from=datetime(1970, 1, 1, tzinfo=UTC),
                    effective_until=None,
                )
                for from_sid, to_sid in sorted(learned_swap_map.items())
            )
            subs = (*subs, *learned_subs)

        # Confidence floor
        if cfg.use_ramp and cfg.mode == "chronological_learning":
            ramp = compute_confidence_ramp(
                precision_spend_history,
                previous_mode="warm" if ramp_mode == "warm" else "cold",
                params=l_params,
            )
            ramp_mode = ramp.mode
            theta = ramp.theta
        elif cfg.confidence_floor is not None:
            theta = cfg.confidence_floor
        else:
            theta = c_params.theta_cold

        # In deliberate A3 `mixed` ablation mode, receipts pollute CausalPAVACalibrator too,
        # each scored strictly at its own point-in-time cutoff once observable.
        if c_params.model == "m3_cal" and c_params.receipt_mode == "mixed":
            for p in sorted(past_purchases, key=lambda ev: (ev.occurred_on, ev.purchase_id)):
                if p.kind is not PurchaseKind.RECEIPT or p.purchase_id in calibrated_receipt_ids:
                    continue
                if not _is_observable(
                    p.occurred_on,
                    p.settled_at,
                    h_mode=h_mode,
                    decision_on=decision_on,
                    decision_utc=decision_utc,
                ):
                    continue
                r_utc = datetime(
                    p.occurred_on.year, p.occurred_on.month, p.occurred_on.day, 0, 0, tzinfo=UTC
                )
                r_past = view.purchases_before(household_id, p.occurred_on, decision_instant=r_utc)
                r_prior = _to_consumption_events(r_past)
                r_earliest = (
                    r_prior[0].occurred_on if r_prior else p.occurred_on - timedelta(days=30)
                )
                r_members = view.members_as_of(household_id, r_utc)
                r_cal = PresenceCalendar(
                    view.presence_as_of(
                        household_id, r_earliest, p.occurred_on + timedelta(days=28), r_utc
                    ),
                    r_members,
                    at=r_utc,
                )
                raw_map = score_m3_raw(
                    r_prior,
                    c_sku_info,
                    r_cal,
                    on=p.occurred_on,
                    params=c_params,
                    cart_store_key=cfg.store_key,
                )
                r_skus = {ln.sku_id for ln in p.lines if ln.quantity_milli > 0}
                r_settled = r_utc if h_mode == "legacy_reconstructed" else p.settled_at
                cal_history.extend(
                    CalibrationPair(
                        order_date=p.occurred_on,
                        raw_score=est.raw_score,
                        bought=est.sku_id in r_skus,
                        settled_at=r_settled,
                    )
                    for _sid, est in sorted(raw_map.items())
                )
                calibrated_receipt_ids.add(p.purchase_id)

        # Compute staple estimates strictly from past purchases
        staples = estimate_staples(
            c_events,
            c_sku_info,
            temp_cal,
            on=decision_on,
            target_horizon=causal_horizon,
            params=c_params,
            cart_store_key=cfg.store_key,
            calibration_history=cal_history if c_params.model == "m3_cal" else None,
            decision_instant=decision_utc if c_params.model == "m3_cal" else None,
            refusal_signals=refusal_signals if c_params.model == "m3_cal" else None,
        )

        # Dinner needs (with causal F13 residuals exported from current pantry)
        f13_residuals = (
            export_f13_residuals(
                pantry,
                temp_cal,
                on=decision_on,
                storage_by_concept=storage_by_concept,
                params=i_params,
            )
            if cfg.mode == "chronological_learning" and pantry
            else ()
        )
        dinner_needs: tuple[DinnerIngredientNeed, ...] = ()
        locked_dinners_total = 0
        locked_dinner_skus: set[SkuId] = set()
        if cfg.mode == "oracle_dinner" or (
            cfg.mode == "chronological_learning"
            and (target.oracle_dinners or target.oracle_recipe_ids)
        ):
            if target.oracle_dinners:
                dinner_plan = target.oracle_dinners
            else:
                oracle_recs = view.oracle_recipes_for(target.purchase_id)
                dinner_plan = tuple(
                    DinnerPlanEntry(
                        plan_date=decision_on + timedelta(days=i),
                        cycle_anchor_on=decision_on,
                        recipe_id=rec.recipe_id,
                        status="accepted",
                        chosen_by="household",
                    )
                    for i, rec in enumerate(oracle_recs)
                )
            dinner_needs = compute_dinner_needs(
                dinner_plan,
                all_recipes,
                meal_skus,
                temp_cal,
                residuals=f13_residuals,
            )
            locked_dinner_skus = {
                n.sku_id for n in dinner_needs if not n.at_home and n.quantity_milli > 0
            }
            locked_dinners_total = len(
                {n.recipe_id for n in dinner_needs if not n.at_home and n.quantity_milli > 0}
            )
        elif cfg.mode == "chronological_learning" and cfg.fallback_dinner and all_recipes:
            fb_plan, _ = plan_fallback(
                decision_on,
                next_on,
                tuple(all_recipes.values()),
                meal_skus,
                temp_cal,
                rules,
                recurring_meals=recurring,
                at=decision_utc,
                dinners_per_week=cfg.dinners_per_week,
            )
            dinner_needs = compute_dinner_needs(
                fb_plan,
                all_recipes,
                meal_skus,
                temp_cal,
                residuals=f13_residuals,
            )

        # Median main-order line count strictly from historical main orders
        main_line_counts = [
            len(p.lines)
            for p in past_purchases
            if p.kind is PurchaseKind.MAIN_ORDER
            and (cfg.store_key is None or p.store_key == cfg.store_key)
        ]
        median_lines = float(statistics.median(main_line_counts)) if main_line_counts else 30.0
        # Ensure pool is large enough for candidate set without dinner starvation
        staple_pool_base = max(median_lines, float(len(staples)))

        budget_target = cfg.budget_target_minor
        if budget_target is None and "budget_target_minor" in settings:
            raw_bt = settings["budget_target_minor"]
            if isinstance(raw_bt, int):
                budget_target = raw_bt

        compose_inputs = ComposeInputs(
            household_id=household_id,
            store_key=cfg.store_key or target.store_key,
            cycle_id=f"replay-{order_index:04d}",
            delivery_on=decision_on,
            next_on=next_on,
            now=decision_utc,
            currency=cfg.currency,
            calendar=temp_cal,
            skus=inv_skus,
            sku_store_refs=sku_refs,
            staple_estimates=staples,
            dinner_needs=dinner_needs,
            offers=offers,
            rules=rules,
            policies=policies,
            substitutions=subs,
            pantry=pantry if cfg.mode == "chronological_learning" else None,
            refusal_signals=refusal_signals,
            refusals_applied_in_consumption=(
                c_params.model == "m3_cal" and refusal_signals is not None
            ),
            live_cart_lines=target.human_cart_lines,
            confidence_floor=theta,
            median_main_lines=staple_pool_base,
            budget_target_minor=budget_target,
            stated_headroom_minor=0
            if cfg.max_cart_amount_minor is not None
            and cfg.budget_target_minor == cfg.max_cart_amount_minor
            else None,
            max_cart_amount_minor=cfg.max_cart_amount_minor,
            delivery_fee_minor=cfg.delivery_fee_minor,
            dry_run=True,
        )
        proposal = compose_basket(compose_inputs)

        # Score against target order (strictly after proposal is frozen!)
        actual_qty: dict[SkuId, int] = {
            ln.sku_id: ln.quantity_milli for ln in target.lines if ln.quantity_milli > 0
        }
        actual_gross: dict[SkuId, int] = {
            ln.sku_id: ln.gross_minor for ln in target.lines if ln.quantity_milli > 0
        }

        if order_index > cfg.warmup_orders:
            agent_lines = [
                ln for ln in proposal.lines if ln.layer != "human" and ln.quantity_milli > 0
            ]
            pred_skus = tuple(sorted(ln.sku_id for ln in agent_lines))
            tp_skus: list[SkuId] = []
            fp_skus: list[SkuId] = []
            qty_errs: list[float] = []
            unwanted_minor = 0
            proposed_spend_minor = 0
            overbuy_units = 0.0

            for ln in agent_lines:
                unit_p = ln.unit_price_minor or 0
                proposed_spend_minor += line_total_minor(unit_p, ln.quantity_milli)
                if ln.sku_id in actual_qty:
                    tp_skus.append(ln.sku_id)
                    pred_u = ln.quantity_milli / 1000.0
                    act_u = actual_qty[ln.sku_id] / 1000.0
                    qty_errs.append(abs(pred_u - act_u))
                    if ln.quantity_milli > actual_qty[ln.sku_id]:
                        diff_milli = ln.quantity_milli - actual_qty[ln.sku_id]
                        overbuy_units += diff_milli / 1000.0
                        unwanted_minor += line_total_minor(unit_p, diff_milli)
                else:
                    fp_skus.append(ln.sku_id)
                    overbuy_units += ln.quantity_milli / 1000.0
                    unwanted_minor += line_total_minor(unit_p, ln.quantity_milli)

            # Budget check on feasible orders
            feasible = proposal.budget.status not in (
                "infeasible_hard_ceiling_human_only",
                "infeasible_hard_ceiling_locked_meals",
            )
            eff_cap = (
                cfg.max_cart_amount_minor
                if cfg.max_cart_amount_minor is not None
                else budget_target
            )
            total_projected = (
                proposal.budget.household_cart_minor
                + proposal.budget.agent_total_minor
                + cfg.delivery_fee_minor
            )
            budget_violation = bool(feasible and eff_cap is not None and total_projected > eff_cap)

            # Locked dinners kept check (proposed or already covered by household cart)
            human_cart_sku_set = {
                ln.sku_id for ln in target.human_cart_lines if ln.quantity_milli > 0
            }
            proposed_sku_set = {
                ln.sku_id for ln in proposal.lines if ln.quantity_milli > 0
            } | human_cart_sku_set
            if locked_dinners_total > 0:
                if feasible:
                    kept_din_recipes = {
                        n.recipe_id for n in dinner_needs if not n.at_home and n.quantity_milli > 0
                    }
                    for n in dinner_needs:
                        if (
                            not n.at_home
                            and n.quantity_milli > 0
                            and n.sku_id not in proposed_sku_set
                        ):
                            kept_din_recipes.discard(n.recipe_id)
                    locked_dinners_kept = len(kept_din_recipes)
                else:
                    # On infeasible hard ceiling, meals stay planned in dinner_plan (Spec 03 §6.3)
                    locked_dinners_kept = locked_dinners_total
            else:
                locked_dinners_kept = 0
            _ = locked_dinner_skus

            # Calibration diagnostic pairs for this order (raw vs calibrated)
            step_cal_pairs = tuple(
                (est.calibrated_score, est.sku_id in actual_qty)
                for est in staples
                if cfg.store_key is None
                or (
                    catalog.get(est.sku_id) is not None
                    and catalog[est.sku_id].store_key == cfg.store_key
                )
            )
            unresolved = sum(
                1
                for n in dinner_needs
                if not n.at_home and n.quantity_milli > 0 and n.sku_id not in actual_qty
            )
            # Pair remaining FP SKUs 1-to-1 against unmatched actual SKUs (F8: item_id > group_key)
            tp_sku_set = set(tp_skus)
            unmatched_actual_by_item: dict[int, list[SkuId]] = {}
            unmatched_actual_by_group: dict[str, list[SkuId]] = {}
            for a_sid in sorted(actual_qty):
                if a_sid in tp_sku_set:
                    continue
                a_meta = sku_meta.get(a_sid)
                if a_meta is not None and a_meta.item_id is not None:
                    unmatched_actual_by_item.setdefault(int(a_meta.item_id), []).append(a_sid)
                if a_meta is not None and a_meta.group_key is not None:
                    unmatched_actual_by_group.setdefault(a_meta.group_key, []).append(a_sid)
            used_actual_swaps: set[SkuId] = set()
            matched_fp_swaps: set[SkuId] = set()
            swapped_count = 0
            for f_sid in sorted(fp_skus):
                f_meta = sku_meta.get(f_sid)
                if f_meta is not None and f_meta.item_id is not None:
                    bucket = unmatched_actual_by_item.get(int(f_meta.item_id))
                    while bucket:
                        cand = bucket.pop(0)
                        if cand not in used_actual_swaps:
                            used_actual_swaps.add(cand)
                            matched_fp_swaps.add(f_sid)
                            swapped_count += 1
                            break
            for f_sid in sorted(fp_skus):
                if f_sid in matched_fp_swaps:
                    continue
                f_meta = sku_meta.get(f_sid)
                if f_meta is not None and f_meta.group_key is not None:
                    g_bucket = unmatched_actual_by_group.get(f_meta.group_key)
                    while g_bucket:
                        cand = g_bucket.pop(0)
                        if cand not in used_actual_swaps:
                            used_actual_swaps.add(cand)
                            matched_fp_swaps.add(f_sid)
                            swapped_count += 1
                            break

            outcomes.append(
                OrderReplayOutcome(
                    order_index=order_index,
                    external_ref=target.external_ref,
                    order_date=decision_on,
                    predicted_lines=len(agent_lines),
                    actual_lines=len(actual_qty),
                    tp_exact=len(tp_skus),
                    swapped=swapped_count,
                    fp=len(fp_skus),
                    proposed_spend_minor=proposed_spend_minor,
                    unwanted_spend_minor=unwanted_minor,
                    overbuy_units=overbuy_units,
                    qty_abs_errors=tuple(qty_errs),
                    unresolved_ingredients=unresolved,
                    budget_status=proposal.budget.status,
                    budget_violation=budget_violation,
                    locked_dinners_total=locked_dinners_total,
                    locked_dinners_kept=locked_dinners_kept,
                    predicted_skus=pred_skus,
                    fp_skus=tuple(sorted(fp_skus)),
                    tp_skus=tuple(sorted(tp_skus)),
                    calibration_pairs=step_cal_pairs,
                )
            )

        # Strictly AFTER scoring target order, enqueue causal calibration history
        if c_params.model == "m3_cal":
            cal_settled = decision_utc if h_mode == "legacy_reconstructed" else target.settled_at
            pending_cal.append(
                _PendingCal(
                    order_on=decision_on,
                    settled_at=cal_settled,
                    pairs=tuple(
                        CalibrationPair(
                            order_date=decision_on,
                            raw_score=est.raw_score,
                            bought=est.sku_id in actual_qty,
                            settled_at=cal_settled,
                        )
                        for est in staples
                    ),
                )
            )

        # Strictly AFTER scoring target order, enqueue chronological_learning updates
        if cfg.mode == "chronological_learning":
            removals_map: dict[tuple[SkuId, RemovalOrigin], int] = {
                (sid, orig): qty for sid, orig, qty in target.removals
            }
            recon = reconcile_delivery(
                cycle_id=proposal.cycle_id,
                cycle_anchor_on=decision_on,
                proposal_id=None,
                write_id=f"replay-{order_index:04d}",
                purchase_id=target.purchase_id,
                currency=cfg.currency,
                proposed_lines=[ln for ln in proposal.lines if ln.layer != "human"],
                ordered_qty_milli=actual_qty,
                ordered_gross_minor=actual_gross,
                removals_by_origin=removals_map,
                sku_meta=sku_meta,
                write_verified=True,
                created_at=decision_utc,
                params=l_params,
            )
            if recon is not None:
                pending_learning.append(
                    _PendingLearning(
                        order_on=decision_on,
                        settled_at=target.settled_at,
                        recon=recon,
                    )
                )
            absorb_lines = tuple(
                (inv_skus[sid], qty) for sid, qty in sorted(actual_qty.items()) if sid in inv_skus
            )
            absorb_at = (
                target.settled_at
                if h_mode == "v2_native" and target.settled_at is not None
                else decision_utc
            )
            pending_pantry.append(
                _PendingPantry(
                    order_on=decision_on,
                    settled_at=target.settled_at,
                    lines=absorb_lines,
                    absorbed_at=absorb_at,
                )
            )

    return aggregate_report(
        outcomes,
        mode=cfg.mode,
        model=c_params.model,
        receipt_mode=c_params.receipt_mode,
        history_mode=h_mode,
        currency=cfg.currency,
        otsu_threshold_minor=last_otsu,
    )
