# SPDX-License-Identifier: Apache-2.0

"""Effective-dated product policies, EU-14/soft rules, group floors, and weekly caps."""

import math
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Literal

from skafferi.identity.allergens import (
    AllergenRuleSpec,
    AllergenVerdict,
    HardRuleEvaluation,
    SkuAllergen,
    SkuSafetyProfile,
    evaluate_hard_rules,
    fold_text,
    scan_lexicon_allergens,
)
from skafferi.identity.household import HouseholdRule, RuleKind, RuleMatchOn, RuleSeverity
from skafferi.identity.ids import SkuId
from skafferi.inventory.models import InventoryParams, InventorySku, PolicyKind, ProductPolicy
from skafferi.presence import is_effective_at


def active_policies(
    policies: Sequence[ProductPolicy],
    *,
    at: datetime,
) -> tuple[ProductPolicy, ...]:
    """Filter policies active at UTC instant `at`."""
    return tuple(p for p in policies if is_effective_at(p.effective_from, p.effective_until, at))


def _policy_matches_sku(policy: ProductPolicy, sku: InventorySku) -> bool:
    if policy.sku_id is not None:
        return policy.sku_id == sku.sku_id
    if policy.concept_pattern is None:
        return False
    pattern = fold_text(policy.concept_pattern).strip()
    if not pattern:
        return False
    if pattern.startswith("cat:"):
        target_cat = pattern[4:].strip()
        return (
            sku.store_category_key is not None and fold_text(sku.store_category_key) == target_cat
        )
    return pattern in fold_text(sku.concept_key)


def select_best_policy(
    policies: Sequence[ProductPolicy],
    kind: PolicyKind,
    sku: InventorySku,
    *,
    at: datetime,
) -> ProductPolicy | None:
    """Resolve matching policy with Spec 03 §4.2 specificity tie-break."""
    matching = [
        p
        for p in policies
        if p.policy is kind
        and is_effective_at(p.effective_from, p.effective_until, at)
        and _policy_matches_sku(p, sku)
    ]
    if not matching:
        return None
    return min(matching, key=lambda p: (p.sku_id is None, p.group_key is None, p.policy_id))


def is_human_managed(
    policies: Sequence[ProductPolicy],
    sku: InventorySku,
    *,
    at: datetime,
    proposed_quantity_milli: int | None = None,
    need_category_keys: frozenset[str] = frozenset(),
) -> bool:
    """Return True if SKU is human_managed (by SKU, concept, need category, or bulk threshold)."""
    pol = select_best_policy(policies, PolicyKind.HUMAN_MANAGED, sku, at=at)
    if (
        pol is None
        and sku.store_category_key is not None
        and sku.store_category_key in need_category_keys
    ):
        return True
    if pol is None:
        return False
    if pol.bulk_threshold_milli is not None and proposed_quantity_milli is not None:
        rounded_units_milli = math.ceil(proposed_quantity_milli / 1000.0) * 1000
        return rounded_units_milli >= pol.bulk_threshold_milli
    return True


def is_delegated_slow_staple(
    policies: Sequence[ProductPolicy],
    sku: InventorySku,
    *,
    at: datetime,
    tracked_pantry_concepts: frozenset[str],
) -> tuple[bool, float | None]:
    """Check slow_staple delegation guard (Spec 03 §4.2).

    Returns (remove_from_staple_ranking, weeks_per_unit_override).
    Removes from staple ranking ONLY if concept_key is actively tracked in pantry.
    """
    pol = select_best_policy(policies, PolicyKind.SLOW_STAPLE, sku, at=at)
    if pol is None or pol.weeks_per_unit is None or pol.weeks_per_unit <= 0.0:
        return False, None
    return sku.concept_key in tracked_pantry_concepts, pol.weeks_per_unit


def scale_weekly_cap_for_horizon(max_units_per_week_milli: int, horizon_days: float) -> int:
    """Scale weekly cap to arbitrary horizon (whole sale units)."""
    s_h = max(1.0, horizon_days / 7.0)
    return round((max_units_per_week_milli / 1000.0) * s_h)


def scale_weekly_min_for_horizon(min_units_per_week_milli: int, horizon_days: float) -> int:
    """Scale weekly minimum to arbitrary horizon (>= 1 when positive)."""
    if min_units_per_week_milli <= 0:
        return 0
    s_min = (min_units_per_week_milli / 1000.0) * (horizon_days / 7.0)
    return max(1, round(s_min))


def allocate_largest_remainder(
    total_units: int,
    shares: Mapping[SkuId, float],
    member_mins: Mapping[SkuId, int] | None = None,
) -> dict[SkuId, int]:
    """Allocate integer units with member minimums first, remainder by largest remainder."""
    out: dict[SkuId, int] = (
        {sku_id: minimum for sku_id, minimum in sorted(member_mins.items()) if minimum > 0}
        if member_mins is not None
        else {}
    )
    rest = total_units - sum(out.values())
    weights = {sku_id: share for sku_id, share in shares.items() if share > 0.0}
    total_w = sum(weights.values())
    if rest <= 0 or total_w <= 0.0:
        return out

    ideal = {sku_id: (rest * share) / total_w for sku_id, share in weights.items()}
    whole = {sku_id: math.floor(val) for sku_id, val in ideal.items()}
    left = rest - sum(whole.values())
    order = sorted(
        ideal,
        key=lambda sid: (-(ideal[sid] - whole[sid]), -weights[sid], sid),
    )
    for sku_id in order[:left]:
        whole[sku_id] += 1
    for sku_id, count in whole.items():
        if count > 0:
            out[sku_id] = out.get(sku_id, 0) + count
    return dict(sorted(out.items()))


def spread_group_floor(
    needed_units: int,
    recent_shares: Mapping[SkuId, float],
) -> dict[SkuId, int]:
    """Spread keep_on_hand group floor: 1 unit per recently bought member before 2 to any."""
    if needed_units <= 0:
        return {}
    ranked = [
        sku_id
        for sku_id, share in sorted(recent_shares.items(), key=lambda pair: (-pair[1], pair[0]))
        if share > 0.0
    ]
    if not ranked:
        return {}
    out: dict[SkuId, int] = {}
    remaining = needed_units
    for sku_id in ranked:
        if remaining <= 0:
            break
        out[sku_id] = 1
        remaining -= 1
    if remaining > 0:
        extra = allocate_largest_remainder(
            remaining,
            {sid: recent_shares[sid] for sid in ranked},
        )
        for sid, add in extra.items():
            out[sid] = out.get(sid, 0) + add
    return dict(sorted(out.items()))


def compute_keep_on_hand_units(
    keep_units_milli: int,
    weekly_burn_units: float,
    have_units: float,
    horizon_days: float,
    *,
    params: InventoryParams | None = None,
) -> int:
    """Horizon-aware keep_on_hand stock floor buy quantity in integer sale units."""
    cfg = params if params is not None else InventoryParams()
    w_h = max(0.0, horizon_days / 7.0)
    keep = keep_units_milli / 1000.0
    raw = keep + max(0.0, weekly_burn_units) * w_h - max(have_units, 0.0) - cfg.floor_slack
    if raw <= 0.0:
        return 0
    return math.ceil(raw)


def _matches_soft_rule(rule: HouseholdRule, sku: InventorySku) -> bool:
    pattern = fold_text(rule.pattern).strip()
    if not pattern:
        return False
    if rule.match_on is RuleMatchOn.DEPT:
        return sku.dept.value == pattern
    if rule.match_on is RuleMatchOn.CONCEPT:
        return pattern in fold_text(sku.concept_key)
    if rule.match_on is RuleMatchOn.NAME:
        folded = fold_text(sku.name)
        if len(pattern) <= 4:
            return re.search(rf"\b{re.escape(pattern)}\b", folded) is not None
        return pattern in folded
    return False


def evaluate_sku_rules(
    sku: InventorySku,
    rules: Sequence[HouseholdRule],
) -> tuple[HardRuleEvaluation, float]:
    """Evaluate all active hard and soft rules for a SKU.

    Returns (hard_eval, soft_score_multiplier).
    """
    hard_specs: list[AllergenRuleSpec] = []
    soft_mult = 1.0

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
                hard_specs.append(
                    AllergenRuleSpec(
                        rule_id=rule.rule_id,
                        pattern=rule.pattern,
                        match_on=match_on,
                        eu14_code=rule.eu14_code,
                        allow_may_contain=rule.allow_may_contain,
                    )
                )
        elif rule.severity is RuleSeverity.SOFT:
            if rule.kind is RuleKind.EXCLUDE and _matches_soft_rule(rule, sku):
                soft_mult *= 0.25
            elif rule.kind is RuleKind.PREFER and _matches_soft_rule(rule, sku):
                soft_mult *= 1.25

    if not hard_specs:
        return HardRuleEvaluation(verdict=AllergenVerdict.ALLOW), soft_mult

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
    return evaluate_hard_rules(profile, hard_specs), soft_mult


def scan_sku_lexicon(
    sku: InventorySku,
    *,
    observed_at: datetime,
) -> tuple[SkuAllergen, ...]:
    """Run deterministic Norwegian/English lexicon scan (never emits FREE)."""
    return scan_lexicon_allergens(sku.sku_id, sku.name, observed_at)
