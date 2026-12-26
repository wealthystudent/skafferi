# SPDX-License-Identifier: Apache-2.0

"""Pure domain models for skafferi.composer (Spec 03 §6)."""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

from skafferi.identity.cart_contract import CartWritePlan, DesiredCartLine, PrincipalAuthority
from skafferi.identity.ids import HouseholdId, SkuId, StoreKey
from skafferi.identity.money import Money
from skafferi.identity.reason import Reason

ProposalLayer = Literal["dinner", "floor", "pantry", "staple", "human"]
BudgetStatus = Literal[
    "ok",
    "soft_target_exceeded_human",
    "infeasible_hard_ceiling_human_only",
    "infeasible_hard_ceiling_locked_meals",
]


@dataclass(frozen=True, slots=True)
class OfferSnapshot:
    """Point-in-time same-store/location offer price & availability."""

    sku_id: SkuId
    observed_on: date
    unit_price: Money | None
    available: bool | None
    location_ref: str = ""


@dataclass(frozen=True, slots=True)
class HumanEditSnapshot:
    """Active human_cart_edits entry for the target cycle."""

    sku_id: SkuId
    edit: Literal["removed", "added", "fewer", "more"]
    agent_quantity_milli: int | None
    human_quantity_milli: int | None


@dataclass(frozen=True, slots=True)
class ProposalLine:
    """Finalized proposal line emitted by compose_basket."""

    sku_id: SkuId
    store_ref: str
    name_snapshot: str
    quantity_milli: int
    layer: ProposalLayer
    source: str
    reason: Reason
    unit_price_minor: int | None
    currency: str
    locked: bool
    confidence: float
    score: float
    from_recipe_id: str | None = None


@dataclass(frozen=True, slots=True)
class CheaperMealCandidate:
    """Ranked cheaper whole-meal replacement suggested on hard-ceiling conflict."""

    recipe_id: str
    title: str
    estimated_cost_minor: int
    savings_minor: int
    currency: str


@dataclass(frozen=True, slots=True)
class BudgetOutcome:
    """Exact-Money outcome of the headroom budget solver (Spec 03 §6.3)."""

    status: BudgetStatus
    budget_target_minor: int | None
    headroom_minor: int
    plan_ceiling_minor: int | None
    effective_agent_ceiling_minor: int | None
    household_cart_minor: int
    delivery_fee_minor: int
    agent_total_minor: int
    priced_share: float
    currency: str
    hold_cart_write: bool
    dropped_lines: tuple[ProposalLine, ...]
    reasons: tuple[Reason, ...]
    cheaper_meal_candidates: tuple[CheaperMealCandidate, ...] = ()


@dataclass(frozen=True, slots=True)
class CartProposal:
    """Complete output of the 14-stage composer pipeline."""

    household_id: HouseholdId
    store_key: StoreKey
    cycle_id: str
    cycle_anchor_on: date
    horizon_days: int
    currency: str
    lines: tuple[ProposalLine, ...]
    budget: BudgetOutcome
    total_minor: int
    delivery_fee_minor: int
    dry_run: bool
    created_at: datetime
    warnings: tuple[Reason, ...] = ()
    ask_sku_ids: tuple[SkuId, ...] = ()
    blocked_dinner_recipe_ids: tuple[str, ...] = ()
    human_allergen_warnings: tuple[tuple[SkuId, Reason], ...] = ()
    sold_out_locked_sku_ids: tuple[SkuId, ...] = ()

    def to_write_plan(
        self,
        *,
        authority: PrincipalAuthority = "automated",
        idempotency_key: str | None = None,
        args_sha256: str | None = None,
        dry_run: bool | None = None,
    ) -> CartWritePlan:
        """Convert this proposal into a CartWritePlan for skafferi.cart_sync.apply_cart."""
        desired = tuple(
            DesiredCartLine(
                sku_id=ln.sku_id,
                store_ref=ln.store_ref,
                quantity_milli=ln.quantity_milli,
                locked=ln.locked,
                reason=ln.reason,
                from_recipe_id=ln.from_recipe_id,
                unit_price_minor=ln.unit_price_minor,
            )
            for ln in self.lines
            if ln.quantity_milli > 0
        )
        return CartWritePlan(
            household_id=self.household_id,
            store_key=self.store_key,
            cycle_id=self.cycle_id,
            source="compose",
            authority=authority,
            desired_lines=desired,
            recipe_groups=(),
            idempotency_key=idempotency_key,
            args_sha256=args_sha256,
            dry_run=self.dry_run if dry_run is None else dry_run,
        )
