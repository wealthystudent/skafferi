# SPDX-License-Identifier: Apache-2.0

"""F20 deterministic delivery reconciliation and F8 frozen KPIs (Spec 03 §8.1-§8.2)."""

from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta

from skafferi.composer import ProposalLine, line_total_minor
from skafferi.identity.ids import SkuId
from skafferi.identity.purchases import RemovalOrigin
from skafferi.learning.models import (
    ImplicitSignalDraft,
    LearningParams,
    LineCause,
    ReconcileLine,
    ReconciliationResult,
    RetroScorecard,
    SwapLookupSku,
)


def _pair_swap(
    missing_sku: SkuId,
    available_extras: Sequence[SkuId],
    sku_meta: Mapping[SkuId, SwapLookupSku],
    kind_token_pairs: frozenset[tuple[SkuId, SkuId]],
) -> tuple[SkuId | None, bool]:
    """1-to-1 greedy swap pairing: strong item_id > group_key > kind_tokens (F8)."""
    m_meta = sku_meta.get(missing_sku)
    if m_meta is not None and m_meta.item_id is not None:
        for extra in available_extras:
            e_meta = sku_meta.get(extra)
            if e_meta is not None and e_meta.item_id == m_meta.item_id:
                return extra, True
    if m_meta is not None and m_meta.group_key is not None:
        for extra in available_extras:
            e_meta = sku_meta.get(extra)
            if e_meta is not None and e_meta.group_key == m_meta.group_key:
                return extra, False
    for extra in available_extras:
        pair = (missing_sku, extra) if missing_sku < extra else (extra, missing_sku)
        if pair in kind_token_pairs:
            return extra, False
    return None, False


def reconcile_delivery(
    *,
    cycle_id: str,
    cycle_anchor_on: date,
    proposal_id: int | None,
    write_id: str | None,
    purchase_id: int,
    currency: str,
    proposed_lines: Sequence[ProposalLine],
    ordered_qty_milli: Mapping[SkuId, int],
    ordered_gross_minor: Mapping[SkuId, int],
    removals_by_origin: Mapping[tuple[SkuId, RemovalOrigin], int] = {},
    dropped_dinner_recipe_ids: frozenset[str] = frozenset(),
    sku_meta: Mapping[SkuId, SwapLookupSku] | None = None,
    kind_token_pairs: frozenset[tuple[SkuId, SkuId]] = frozenset(),
    write_verified: bool = True,
    created_at: datetime,
    params: LearningParams | None = None,
) -> ReconciliationResult | None:
    """Reconcile one settled main_order against its verified written proposal (F8, F20).

    Returns None when write_verified is False (unwritten proposals are never reconciled).
    Empty proposals (proposed_lines == 0) are returned with precision_lines = None (unscored).
    """
    if not write_verified:
        return None
    cfg = params if params is not None else LearningParams()
    meta_map = sku_meta or {}
    eps = cfg.quantity_epsilon_milli

    proposed_by_sku = {ln.sku_id: ln for ln in proposed_lines if ln.quantity_milli > 0}
    ordered_skus = {sid: qty for sid, qty in ordered_qty_milli.items() if qty > 0}

    extra_pool = sorted(sid for sid in ordered_skus if sid not in proposed_by_sku)
    used_extras: set[SkuId] = set()

    results: list[ReconcileLine] = []
    exact_hits = 0
    swapped_hits = 0
    fp_lines = 0
    proposed_spend = 0
    unwanted_spend = 0
    unresolved_ingredients = 0

    for sid in sorted(proposed_by_sku):
        prop = proposed_by_sku[sid]
        unit_price = prop.unit_price_minor or 0
        proposed_spend += line_total_minor(unit_price, prop.quantity_milli)

        if sid in ordered_skus:
            exact_hits += 1
            ord_q = ordered_skus[sid]
            if ord_q < prop.quantity_milli - eps:
                cause: LineCause = "fewer"
                excess = prop.quantity_milli - ord_q
                unwanted = line_total_minor(unit_price, excess)
                unwanted_spend += unwanted
            elif ord_q > prop.quantity_milli + eps:
                cause = "more"
                unwanted = 0
            else:
                cause = "kept"
                unwanted = 0
            results.append(
                ReconcileLine(
                    sku_id=sid,
                    cause=cause,
                    layer=prop.layer,
                    proposed_milli=prop.quantity_milli,
                    ordered_milli=ord_q,
                    unit_price_minor=unit_price,
                    unwanted_minor=unwanted,
                )
            )
            continue

        # Missing proposed SKU
        post_rem = removals_by_origin.get((sid, RemovalOrigin.POST_CHECKOUT), 0)
        is_dinner_dropped = (
            prop.from_recipe_id is not None and prop.from_recipe_id in dropped_dinner_recipe_ids
        )
        if post_rem > 0:
            line_minor = line_total_minor(unit_price, prop.quantity_milli)
            fp_lines += 1
            unwanted_spend += line_minor
            if prop.layer == "dinner" and not is_dinner_dropped:
                unresolved_ingredients += 1
            results.append(
                ReconcileLine(
                    sku_id=sid,
                    cause="taken_off_order",
                    layer=prop.layer,
                    proposed_milli=prop.quantity_milli,
                    ordered_milli=0,
                    unit_price_minor=unit_price,
                    unwanted_minor=line_minor,
                )
            )
            continue

        if is_dinner_dropped:
            line_minor = line_total_minor(unit_price, prop.quantity_milli)
            fp_lines += 1
            unwanted_spend += line_minor
            results.append(
                ReconcileLine(
                    sku_id=sid,
                    cause="dinner_dropped",
                    layer=prop.layer,
                    proposed_milli=prop.quantity_milli,
                    ordered_milli=0,
                    unit_price_minor=unit_price,
                    unwanted_minor=line_minor,
                )
            )
            continue

        non_refusal_rem = (
            removals_by_origin.get((sid, RemovalOrigin.STOCKOUT_CREDIT), 0)
            + removals_by_origin.get((sid, RemovalOrigin.AGENT_AMENDMENT), 0)
            + removals_by_origin.get((sid, RemovalOrigin.LEGACY_UNKNOWN), 0)
        )
        if non_refusal_rem > 0:
            line_minor = line_total_minor(unit_price, prop.quantity_milli)
            fp_lines += 1
            unwanted_spend += line_minor
            results.append(
                ReconcileLine(
                    sku_id=sid,
                    cause="blind_spot",
                    layer=prop.layer,
                    proposed_milli=prop.quantity_milli,
                    ordered_milli=0,
                    unit_price_minor=unit_price,
                    unwanted_minor=line_minor,
                )
            )
            continue

        remaining_extras = [e for e in extra_pool if e not in used_extras]
        swap_target, is_strong = _pair_swap(sid, remaining_extras, meta_map, kind_token_pairs)
        if swap_target is not None:
            used_extras.add(swap_target)
            swapped_hits += 1
            results.append(
                ReconcileLine(
                    sku_id=sid,
                    cause="swapped",
                    layer=prop.layer,
                    proposed_milli=prop.quantity_milli,
                    ordered_milli=0,
                    unit_price_minor=unit_price,
                    unwanted_minor=0,
                    instead_sku_id=swap_target,
                    strong_swap=is_strong,
                )
            )
            continue

        line_minor = line_total_minor(unit_price, prop.quantity_milli)
        fp_lines += 1
        unwanted_spend += line_minor
        cause = "dinner_component" if prop.layer == "dinner" else "removed"
        if prop.layer == "dinner":
            unresolved_ingredients += 1
        results.append(
            ReconcileLine(
                sku_id=sid,
                cause=cause,
                layer=prop.layer,
                proposed_milli=prop.quantity_milli,
                ordered_milli=0,
                unit_price_minor=unit_price,
                unwanted_minor=line_minor,
            )
        )

    # Unpaired extra ordered SKUs -> blind_spot (contributes to household_added_minor)
    household_added_minor = 0
    for extra in extra_pool:
        if extra in used_extras:
            continue
        extra_gross = max(0, ordered_gross_minor.get(extra, 0))
        household_added_minor += extra_gross
        results.append(
            ReconcileLine(
                sku_id=extra,
                cause="blind_spot",
                layer="human",
                proposed_milli=0,
                ordered_milli=ordered_skus[extra],
                unit_price_minor=0,
                unwanted_minor=0,
            )
        )

    n_proposed = len(proposed_by_sku)
    n_ordered = len(ordered_skus)
    exact_sku_recall = (exact_hits / n_ordered) if n_ordered > 0 else 0.0
    equiv_fulfillment = ((exact_hits + swapped_hits) / n_ordered) if n_ordered > 0 else 0.0

    # Empty proposals are unscored (precision_lines = None) so doing nothing cannot game F14.
    if n_proposed == 0:
        precision_lines: float | None = None
        precision_spend: float | None = None
    else:
        precision_lines = max(0.0, 1.0 - (fp_lines / n_proposed))
        precision_spend = (
            max(0.0, 1.0 - (unwanted_spend / proposed_spend))
            if proposed_spend > 0
            else precision_lines
        )

    return ReconciliationResult(
        cycle_id=cycle_id,
        cycle_anchor_on=cycle_anchor_on,
        proposal_id=proposal_id,
        write_id=write_id,
        purchase_id=purchase_id,
        currency=currency,
        proposed_lines=n_proposed,
        ordered_lines=n_ordered,
        fp_lines=fp_lines,
        proposed_spend_minor=proposed_spend,
        unwanted_spend_minor=unwanted_spend,
        household_added_minor=household_added_minor,
        unresolved_ingredients=unresolved_ingredients,
        exact_sku_recall=exact_sku_recall,
        equivalent_fulfillment=equiv_fulfillment,
        precision_lines=precision_lines,
        precision_spend=precision_spend,
        lines=tuple(results),
        created_at=created_at,
    )


def build_scorecard(
    recon: ReconciliationResult,
    *,
    questions_period: int = 0,
    gap_share: float = 0.0,
    computed_at: datetime,
) -> RetroScorecard | None:
    """Build a RetroScorecard from a scored reconciliation (None when empty proposal)."""
    if recon.precision_lines is None or recon.precision_spend is None:
        return None
    return RetroScorecard(
        cycle_id=recon.cycle_id,
        cycle_anchor_on=recon.cycle_anchor_on,
        precision_lines=recon.precision_lines,
        precision_spend=recon.precision_spend,
        fp_lines=recon.fp_lines,
        fp_spend_minor=recon.unwanted_spend_minor,
        currency=recon.currency,
        exact_sku_recall=recon.exact_sku_recall if recon.exact_sku_recall is not None else 0.0,
        equivalent_fulfillment=recon.equivalent_fulfillment,
        unresolved_ingredients=recon.unresolved_ingredients,
        questions_period=max(0, questions_period),
        gap_share=max(0.0, min(1.0, gap_share)),
        computed_at=computed_at,
    )


def extract_body_signals(
    recon: ReconciliationResult,
    *,
    ordered_sku_ids: frozenset[SkuId] = frozenset(),
    concept_by_sku: Mapping[SkuId, str] | None = None,
    har_nok_confirmed_at: Mapping[str, date] | None = None,
    stand_in_sku_ids: frozenset[SkuId] = frozenset(),
    params: LearningParams | None = None,
) -> tuple[ImplicitSignalDraft, ...]:
    """Emit idempotent body-observed signals for one reconciled delivery (Spec 03 §8.1)."""
    cfg = params if params is not None else LearningParams()
    cycle_str = recon.cycle_anchor_on.isoformat()
    signals: list[ImplicitSignalDraft] = []

    for ln in recon.lines:
        if ln.cause == "kept":
            continue
        signals.append(
            ImplicitSignalDraft(
                kind=f"cart_{ln.cause}",
                source="body",
                anchor_kind="line",
                anchor_id=f"{ln.sku_id}@{cycle_str}",
                sku_id=ln.sku_id,
                cycle_anchor_on=recon.cycle_anchor_on,
                detail={
                    "proposed_milli": ln.proposed_milli,
                    "ordered_milli": ln.ordered_milli,
                    "unwanted_minor": ln.unwanted_minor,
                    "instead_sku_id": int(ln.instead_sku_id) if ln.instead_sku_id else None,
                    "strong_swap": ln.strong_swap,
                },
            )
        )

    if concept_by_sku and har_nok_confirmed_at:
        cutoff = recon.cycle_anchor_on - timedelta(days=cfg.rebuy_after_har_nok_days)
        for sid in sorted(ordered_sku_ids):
            concept = concept_by_sku.get(sid, "")
            conf_date = har_nok_confirmed_at.get(concept) if concept else None
            if conf_date is not None and conf_date >= cutoff:
                signals.append(
                    ImplicitSignalDraft(
                        kind="rebought_after_har_nok",
                        source="body",
                        anchor_kind="line",
                        anchor_id=f"{sid}@{cycle_str}",
                        sku_id=sid,
                        cycle_anchor_on=recon.cycle_anchor_on,
                        detail={"concept_key": concept},
                    )
                )

    for sid in sorted(stand_in_sku_ids):
        kept = sid in ordered_sku_ids
        signals.append(
            ImplicitSignalDraft(
                kind="stand_in_kept" if kept else "stand_in_rejected",
                source="body",
                anchor_kind="line",
                anchor_id=f"{sid}@{cycle_str}",
                sku_id=sid,
                cycle_anchor_on=recon.cycle_anchor_on,
                detail={"kept": kept},
            )
        )

    return tuple(signals)
