# SPDX-License-Identifier: Apache-2.0

"""Cart sync engine: transactional differ, human-edit protection, apply_cart, budget watch."""

from typing import Final

from skafferi.cart_sync.apply import apply_cart, plan_amend_order, take_back
from skafferi.cart_sync.budget_watch import (
    BAND,
    MAX_LINES,
    BudgetWatchResult,
    BudgetWatchState,
    evaluate_budget_watch,
)
from skafferi.cart_sync.diff import (
    CYCLE_ENDED_SHARE,
    QUANTITY_EPSILON_MILLI,
    HumanEditDetection,
    compute_own_deltas,
    detect_human_edits,
    order_deltas_reductions_first,
)
from skafferi.cart_sync.ports import (
    AmendOrderPlan,
    AmendOrderRequest,
    ApplyCartContext,
    CartGatewayPort,
    CartSyncStorePort,
    WriteLedgerEntry,
)

REASON_CODES: Final[frozenset[str]] = frozenset(
    {
        "cart_sync.kill_switch_active",
        "cart_sync.auth_required",
        "cart_sync.order_already_placed",
        "cart_sync.ceiling_unconfigured",
        "cart_sync.unpriced_line_fail_closed",
        "cart_sync.unknown_fee_fail_closed",
        "cart_sync.ceiling_exceeded",
        "cart_sync.ceiling_exceeded_held",
        "cart_sync.line_qty_exceeded",
        "cart_sync.sku_sold_out",
        "cart_sync.allergen_blocked",
        "cart_sync.human_edit_preserved",
        "cart_sync.mass_empty_retained",
        "cart_sync.drift_detected",
        "cart_sync.partial_write_failure",
        "cart_sync.budget_watch_trim",
        "cart_sync.budget_watch_add",
    }
)

__all__ = [
    "BAND",
    "CYCLE_ENDED_SHARE",
    "MAX_LINES",
    "QUANTITY_EPSILON_MILLI",
    "REASON_CODES",
    "AmendOrderPlan",
    "AmendOrderRequest",
    "ApplyCartContext",
    "BudgetWatchResult",
    "BudgetWatchState",
    "CartGatewayPort",
    "CartSyncStorePort",
    "HumanEditDetection",
    "WriteLedgerEntry",
    "apply_cart",
    "compute_own_deltas",
    "detect_human_edits",
    "evaluate_budget_watch",
    "order_deltas_reductions_first",
    "plan_amend_order",
    "take_back",
]
