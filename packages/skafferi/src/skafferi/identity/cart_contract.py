# SPDX-License-Identifier: Apache-2.0

"""Shared pure value types for the apply_cart seam and cross-module snapshots."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal

from skafferi.identity.ids import HouseholdId, SkuId, StoreKey
from skafferi.identity.money import Money
from skafferi.identity.quantity import Dimension
from skafferi.identity.reason import Reason

CartWriteSource = Literal["compose", "mcp", "cli", "dinner_edit", "stand_in", "take_back"]
PrincipalAuthority = Literal["automated", "mcp_agent", "local_cli", "confirmed_code"]

ApplyCartStatus = Literal[
    "applied",
    "dry_run",
    "blocked_kill_switch",
    "blocked_order_placed",
    "blocked_mass_empty",
    "blocked_ceiling",
    "blocked_allergen",
    "blocked_sold_out",
    "blocked_auth",
    "blocked_drift",
    "partial_failure",
]

CartGatewayErrorCode = Literal["auth_failed", "drift", "unavailable"]


class CartGatewayError(Exception):
    """Domain-layer error raised by CartGatewayPort instead of transport exceptions."""

    def __init__(self, code: CartGatewayErrorCode, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


@dataclass(frozen=True, slots=True)
class DesiredCartLine:
    sku_id: SkuId
    store_ref: str
    quantity_milli: int
    locked: bool
    reason: Reason
    from_recipe_id: str | None = None
    from_list_ref: str | None = None
    unit_price_minor: int | None = None
    score: float = 0.0


@dataclass(frozen=True, slots=True)
class DesiredRecipeGroup:
    recipe_id: str
    store_recipe_ref: str
    portions: Decimal
    sku_ids: tuple[SkuId, ...]


@dataclass(frozen=True, slots=True)
class CartWritePlan:
    household_id: HouseholdId
    store_key: StoreKey
    cycle_id: str
    source: CartWriteSource
    authority: PrincipalAuthority
    desired_lines: tuple[DesiredCartLine, ...]
    recipe_groups: tuple[DesiredRecipeGroup, ...]
    idempotency_key: str | None
    args_sha256: str | None
    dry_run: bool
    proposal_id: int | None = None


@dataclass(frozen=True, slots=True)
class AppliedCartDelta:
    sku_id: SkuId
    store_ref: str
    group_ref: str
    expected_live_milli: int
    before_quantity_milli: int
    after_quantity_milli: int
    delta_milli: int


@dataclass(frozen=True, slots=True)
class PreservedHumanLine:
    sku_id: SkuId
    reason: Reason
    human_quantity_milli: int


@dataclass(frozen=True, slots=True)
class CartBlocker:
    code: str
    reason: Reason
    sku_id: SkuId | None = None


@dataclass(frozen=True, slots=True)
class ApplyCartResult:
    status: ApplyCartStatus
    applied_deltas: tuple[AppliedCartDelta, ...]
    projected_total: Money | None
    human_lines_preserved: tuple[PreservedHumanLine, ...]
    blockers: tuple[CartBlocker, ...]
    baseline_updated: bool
    write_id: str | None = None


@dataclass(frozen=True, slots=True)
class LimitsSnapshot:
    enabled: bool
    halted_reason: str
    max_cart_amount: Money | None
    max_line_quantity: int
    decommissioned: bool


@dataclass(frozen=True, slots=True)
class LiveCartLine:
    sku_id: SkuId
    store_ref: str
    group_ref: str
    quantity_milli: int
    unit_price_minor: int | None
    currency: str
    from_recipe_id: str | None = None
    from_list_ref: str | None = None
    available: bool | None = None


@dataclass(frozen=True, slots=True)
class LiveCartState:
    snapshot_sha256: str
    lines: tuple[LiveCartLine, ...]
    delivery_fee_minor: int | None
    currency: str
    placed_order_after_baseline: bool


@dataclass(frozen=True, slots=True)
class RefusalSignal:
    sku_id: SkuId
    keep_factor: float
    is_refused: bool
    refusal_count: int
    qty_cap_milli: int | None = None


@dataclass(frozen=True, slots=True)
class PantryResidual:
    concept_key: str
    dimension: Dimension
    amount_milli: int
    observed_at: datetime
