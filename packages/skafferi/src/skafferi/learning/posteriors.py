# SPDX-License-Identifier: Apache-2.0

"""F19 time-decayed learning posteriors and anti-double-counting rules (Spec 03 §8.3)."""

from collections.abc import Mapping

from skafferi.identity.cart_contract import RefusalSignal
from skafferi.identity.ids import SkuId
from skafferi.learning.models import LearningParams, PosteriorState, ReconciliationResult


def update_posteriors(
    posteriors: Mapping[SkuId, PosteriorState],
    recon: ReconciliationResult,
    *,
    params: LearningParams | None = None,
) -> dict[SkuId, PosteriorState]:
    """Update posteriors at most once per cycle_id from one settled reconciliation."""
    cfg = params if params is not None else LearningParams()
    updated = dict(posteriors)

    # Decay ALL existing posteriors once per new cycle so omitted SKUs recover instead of freezing.
    for sid, existing in list(updated.items()):
        if existing.last_cycle_id == recon.cycle_id:
            continue
        decayed_alpha = cfg.prior_alpha + cfg.decay_gamma * (existing.alpha - cfg.prior_alpha)
        decayed_beta = cfg.prior_beta + cfg.decay_gamma * (existing.beta - cfg.prior_beta)
        updated[sid] = PosteriorState(
            sku_id=existing.sku_id,
            alpha=max(1e-6, decayed_alpha),
            beta=max(1e-6, decayed_beta),
            refusal_count=existing.refusal_count,
            fewer_count=existing.fewer_count,
            qty_cap_milli=existing.qty_cap_milli,
            swap_target_sku_id=existing.swap_target_sku_id,
            swap_count=existing.swap_count,
            last_event_on=existing.last_event_on,
            last_cycle_id=recon.cycle_id,
        )

    applied_skus: set[SkuId] = set()
    for ln in recon.lines:
        if ln.cause == "blind_spot":
            continue
        if ln.sku_id in applied_skus:
            continue
        orig_prev = posteriors.get(ln.sku_id)
        if orig_prev is not None and orig_prev.last_cycle_id == recon.cycle_id:
            # Intra-cycle uniqueness: never double-count the same cycle.
            continue
        applied_skus.add(ln.sku_id)

        prev = updated.get(ln.sku_id)
        if prev is None:
            alpha = cfg.prior_alpha
            beta = cfg.prior_beta
            refusal_count = 0
            fewer_count = 0
            qty_cap = None
            swap_target = None
            swap_count = 0
        else:
            alpha = prev.alpha
            beta = prev.beta
            refusal_count = prev.refusal_count
            fewer_count = prev.fewer_count
            qty_cap = prev.qty_cap_milli
            swap_target = prev.swap_target_sku_id
            swap_count = prev.swap_count

        if ln.cause in ("kept", "fewer", "more"):
            alpha += 1.0
            if ln.cause == "fewer" and ln.ordered_milli > 0:
                fewer_count += 1
                if fewer_count >= cfg.pattern_count:
                    qty_cap = (
                        ln.ordered_milli if qty_cap is None else max(qty_cap, ln.ordered_milli)
                    )
        elif ln.cause in ("removed", "taken_off_order", "dinner_component"):
            beta += 1.0
            refusal_count += 1
        elif ln.cause == "swapped" and ln.strong_swap and ln.instead_sku_id is not None:
            # Only strong item_sku links may authorize learned swaps (Spec 03 §8.3).
            if swap_target == ln.instead_sku_id:
                swap_count += 1
            else:
                swap_target = ln.instead_sku_id
                swap_count = 1
        # dinner_dropped, stockout_credit, and legacy_unknown do NOT increment beta/refusal_count.

        updated[ln.sku_id] = PosteriorState(
            sku_id=ln.sku_id,
            alpha=max(1e-6, alpha),
            beta=max(1e-6, beta),
            refusal_count=refusal_count,
            fewer_count=fewer_count,
            qty_cap_milli=qty_cap,
            swap_target_sku_id=swap_target,
            swap_count=swap_count,
            last_event_on=recon.cycle_anchor_on,
            last_cycle_id=recon.cycle_id,
        )

    return updated


def to_refusal_signals(
    posteriors: Mapping[SkuId, PosteriorState],
    *,
    params: LearningParams | None = None,
) -> dict[SkuId, RefusalSignal]:
    """Project PosteriorState entries into pure RefusalSignal values for composer/consumption."""
    cfg = params if params is not None else LearningParams()
    out: dict[SkuId, RefusalSignal] = {}
    for sid, state in sorted(posteriors.items()):
        p_keep = state.p_keep
        is_refused = state.refusal_count >= cfg.pattern_count and p_keep < cfg.leave_out_below
        out[sid] = RefusalSignal(
            sku_id=sid,
            keep_factor=max(0.0, min(1.0, p_keep)),
            is_refused=is_refused,
            refusal_count=state.refusal_count,
            qty_cap_milli=state.qty_cap_milli,
        )
    return out


def to_learned_swaps(
    posteriors: Mapping[SkuId, PosteriorState],
    *,
    params: LearningParams | None = None,
) -> dict[SkuId, SkuId]:
    """Expose learned swap targets only once swap_count reaches pattern_count (Spec 03 §8.3)."""
    cfg = params if params is not None else LearningParams()
    return {
        sid: state.swap_target_sku_id
        for sid, state in sorted(posteriors.items())
        if state.swap_target_sku_id is not None and state.swap_count >= cfg.pattern_count
    }


def apply_anti_double_count(
    p_active: float,
    learning_factor: float,
    *,
    missed_due_cycles: int,
) -> float:
    """Bound combined consumption + learning dampening when m >= 2 (Spec 03 §8.3)."""
    if missed_due_cycles >= 2:
        return min(p_active, learning_factor)
    return p_active * learning_factor
