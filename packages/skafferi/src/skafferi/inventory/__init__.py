# SPDX-License-Identifier: Apache-2.0

"""Inventory engine: pantry decay, F13 residuals, policies, rules, and substitutions."""

from typing import Final

from skafferi.inventory.models import (
    InventoryParams,
    InventorySku,
    PantryEntry,
    PantryProjection,
    PantryStatus,
    PantryUsage,
    PolicyKind,
    ProductPolicy,
    ResidualAction,
    StandInProposal,
    StockStatus,
    StocktakeCandidate,
    SubstitutionResolution,
    SubstitutionRule,
)
from skafferi.inventory.pantry import (
    absorb_purchase,
    apply_stock_report,
    export_f13_residuals,
    is_confirmed_low,
    is_f13_semi_durable,
    note_level,
    project_pantry,
    select_stocktake_candidates,
)
from skafferi.inventory.policies import (
    active_policies,
    allocate_largest_remainder,
    compute_keep_on_hand_units,
    evaluate_sku_rules,
    is_delegated_slow_staple,
    is_human_managed,
    scale_weekly_cap_for_horizon,
    scale_weekly_min_for_horizon,
    scan_sku_lexicon,
    select_best_policy,
    spread_group_floor,
)
from skafferi.inventory.substitutions import resolve_substitution, select_stand_in

REASON_CODES: Final[frozenset[str]] = frozenset(
    {
        "inventory.pantry_confirmed_empty",
        "inventory.pantry_dinner_depleted",
        "inventory.pantry_covered",
        "inventory.keep_on_hand_floor",
        "inventory.weekly_cap_trimmed",
        "inventory.weekly_minimum_added",
        "inventory.human_managed_skipped",
        "inventory.dinner_allergen_blocked",
        "inventory.stand_in_applied",
        "inventory.f13_residual_covered",
    }
)

__all__ = [
    "REASON_CODES",
    "InventoryParams",
    "InventorySku",
    "PantryEntry",
    "PantryProjection",
    "PantryStatus",
    "PantryUsage",
    "PolicyKind",
    "ProductPolicy",
    "ResidualAction",
    "StandInProposal",
    "StockStatus",
    "StocktakeCandidate",
    "SubstitutionResolution",
    "SubstitutionRule",
    "absorb_purchase",
    "active_policies",
    "allocate_largest_remainder",
    "apply_stock_report",
    "compute_keep_on_hand_units",
    "evaluate_sku_rules",
    "export_f13_residuals",
    "is_confirmed_low",
    "is_delegated_slow_staple",
    "is_f13_semi_durable",
    "is_human_managed",
    "note_level",
    "project_pantry",
    "resolve_substitution",
    "scale_weekly_cap_for_horizon",
    "scale_weekly_min_for_horizon",
    "scan_sku_lexicon",
    "select_best_policy",
    "select_stand_in",
    "select_stocktake_candidates",
    "spread_group_floor",
]
