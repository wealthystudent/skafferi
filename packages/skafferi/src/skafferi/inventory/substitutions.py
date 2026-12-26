# SPDX-License-Identifier: Apache-2.0

"""Cycle-safe, allergen-gated substitutions and F3 automatic stand-ins (Spec 03 §4.3)."""

from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal

from skafferi.identity.allergens import AllergenVerdict
from skafferi.identity.household import HouseholdRule
from skafferi.identity.ids import SkuId
from skafferi.identity.reason import Reason
from skafferi.inventory.models import (
    InventoryParams,
    InventorySku,
    StandInProposal,
    SubstitutionResolution,
    SubstitutionRule,
)
from skafferi.inventory.policies import evaluate_sku_rules
from skafferi.presence import is_effective_at

_SOURCE_RANK: dict[str, int] = {
    "stated": 0,
    "v1_import": 1,
    "learned": 2,
    "catalogue": 3,
}


def resolve_substitution(
    sku_id: SkuId,
    skus: Mapping[SkuId, InventorySku],
    substitutions: Sequence[SubstitutionRule],
    rules: Sequence[HouseholdRule],
    *,
    at: datetime,
    params: InventoryParams | None = None,
) -> SubstitutionResolution:
    """Follow cycle-safe substitutions with hard-allergen gate and F3 sold-out target guard."""
    cfg = params if params is not None else InventoryParams()
    orig_sku = skus.get(sku_id)
    if orig_sku is None:
        return SubstitutionResolution(
            original_sku_id=sku_id,
            resolved_sku_id=sku_id,
            confidence=1.0,
            hops=0,
        )

    active = [s for s in substitutions if is_effective_at(s.effective_from, s.effective_until, at)]
    by_from: dict[SkuId, list[SubstitutionRule]] = {}
    for sub in active:
        by_from.setdefault(sub.from_sku_id, []).append(sub)
    for bucket in by_from.values():
        bucket.sort(
            key=lambda s: (
                0 if s.reason == "user" else 1,
                _SOURCE_RANK.get(s.source, 9),
                -s.confidence,
                s.to_sku_id,
            )
        )

    current_id = sku_id
    seen: set[SkuId] = {sku_id}
    min_conf = 1.0
    hops = 0
    sold_out_reason: Reason | None = None

    while hops < cfg.max_substitution_chain:
        candidates = by_from.get(current_id)
        if not candidates:
            break
        sub = candidates[0]
        target_id = sub.to_sku_id
        if target_id in seen:
            break
        target_sku = skus.get(target_id)
        if target_sku is None:
            break

        # Hard allergen gate on every hop (Spec 03 §4.3 item 3).
        hard_eval, _ = evaluate_sku_rules(target_sku, rules)
        if hard_eval.verdict is not AllergenVerdict.ALLOW:
            break

        # F3 sold-out target invariant: preserve available original (Spec 03 §4.3 item 4).
        current_sku = skus.get(current_id)
        if (
            target_sku.available is False
            and current_sku is not None
            and current_sku.available is not False
        ):
            sold_out_reason = Reason(
                "composer.substitution_target_sold_out",
                {"original": current_sku.name, "target": target_sku.name},
            )
            break

        seen.add(target_id)
        current_id = target_id
        min_conf = min(min_conf, sub.confidence)
        hops += 1

    return SubstitutionResolution(
        original_sku_id=sku_id,
        resolved_sku_id=current_id,
        confidence=min_conf,
        hops=hops,
        reason=sold_out_reason,
    )


def _normalized_unit_price(sku: InventorySku, reference: InventorySku) -> Decimal | None:
    if sku.unit_price is None or reference.unit_price is None:
        return None
    if sku.unit_price.currency != reference.unit_price.currency:
        return None
    if (
        sku.quantity is not None
        and reference.quantity is not None
        and sku.quantity.dimension is reference.quantity.dimension
    ):
        # Price per base milli unit.
        return Decimal(sku.unit_price.amount_minor) / Decimal(sku.quantity.amount_milli)
    return Decimal(sku.unit_price.amount_minor)


def select_stand_in(
    sold_out_sku: InventorySku,
    all_skus: Sequence[InventorySku],
    rules: Sequence[HouseholdRule],
    *,
    params: InventoryParams | None = None,
) -> StandInProposal | None:
    """Select automatic stand-in strictly from strong item_sku siblings (Spec 03 §4.3 item 5).

    Weak similarity priors MUST NOT authorize automatic stand-ins.
    """
    if sold_out_sku.item_id is None:
        return None
    cfg = params if params is not None else InventoryParams()
    max_ratio = Decimal(str(cfg.stand_in_max_price_ratio))
    orig_norm_price = _normalized_unit_price(sold_out_sku, sold_out_sku)

    viable: list[tuple[Decimal, SkuId, InventorySku]] = []
    for cand in all_skus:
        if cand.sku_id == sold_out_sku.sku_id:
            continue
        if cand.item_id != sold_out_sku.item_id:
            continue
        if cand.store_key != sold_out_sku.store_key:
            continue
        if cand.available is not True:
            continue
        hard_eval, _ = evaluate_sku_rules(cand, rules)
        if hard_eval.verdict is not AllergenVerdict.ALLOW:
            continue
        if orig_norm_price is not None and orig_norm_price > 0:
            cand_norm_price = _normalized_unit_price(cand, sold_out_sku)
            if cand_norm_price is None:
                continue
            if cand_norm_price > orig_norm_price * max_ratio:
                continue
            sort_price = cand_norm_price
        else:
            sort_price = (
                Decimal(cand.unit_price.amount_minor) if cand.unit_price is not None else Decimal(0)
            )
        viable.append((sort_price, cand.sku_id, cand))

    if not viable:
        return None
    viable.sort(key=lambda item: (item[0], item[1]))
    chosen = viable[0][2]
    return StandInProposal(
        original_sku_id=sold_out_sku.sku_id,
        replacement_sku_id=chosen.sku_id,
        reason=Reason("inventory.stand_in_applied", {"replacement": chosen.name}),
        unit_price=chosen.unit_price,
        requires_human_swap_picker=False,
    )
