# SPDX-License-Identifier: Apache-2.0

"""Pure domain models for skafferi.inventory."""

from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from typing import Literal

from skafferi.identity.allergens import SkuSafetyProfile
from skafferi.identity.ids import ItemId, SkuId, StoreKey
from skafferi.identity.money import Money
from skafferi.identity.quantity import Dimension, Quantity
from skafferi.identity.reason import Reason
from skafferi.identity.taxonomy import Dept, Storage


class PolicyKind(StrEnum):
    HUMAN_MANAGED = "human_managed"
    SLOW_STAPLE = "slow_staple"
    WEEKLY_CAP = "weekly_cap"
    KEEP_ON_HAND = "keep_on_hand"


@dataclass(frozen=True, slots=True)
class InventoryParams:
    """Governance-tagged defaults for skafferi.inventory (Spec 03 §4.1, §4.2, §10.1)."""

    confidence_delivered: float = 0.65
    min_observations_for_decay: int = 2
    stale_after_days: float = 42.0
    max_stale_after_days: float = 180.0
    empty_below: float = 0.35
    learning_rate: float = 0.5
    floor_slack: float = 0.25
    group_pool_weeks: int = 8
    stocktake_confirmed_within_days: int = 14
    stocktake_min_purchases: int = 3
    stocktake_due_at_least: float = 0.5
    stocktake_abandoned_after_gaps: float = 2.5
    stocktake_max_session: int = 15
    max_substitution_chain: int = 4
    stand_in_max_price_ratio: float = 1.25
    # [DEFERRED TO POST-CUTOVER] — not swept in staple_only 5y diagnostic (Spec 03 §10.1)
    chilled_residual_max_days: int = 21
    photo_fresh_max_days: int = 3


StockStatus = Literal["have_enough", "low", "empty", "discarded"]
ResidualAction = Literal["preserve", "replace", "clear"]


@dataclass(frozen=True, slots=True)
class InventorySku:
    """SKU projection used by inventory policy, pantry, substitution, and stand-in logic."""

    sku_id: SkuId
    store_key: StoreKey
    name: str
    concept_key: str
    dept: Dept
    storage: Storage
    store_category_key: str | None = None
    quantity: Quantity | None = None
    item_id: ItemId | None = None
    available: bool | None = None
    unit_price: Money | None = None
    safety: SkuSafetyProfile | None = None


@dataclass(frozen=True, slots=True)
class ProductPolicy:
    """Effective-dated product_policy row."""

    policy_id: str
    policy: PolicyKind
    effective_from: datetime
    effective_until: datetime | None = None
    sku_id: SkuId | None = None
    concept_pattern: str | None = None
    group_key: str | None = None
    prefer_sku_id: SkuId | None = None
    bulk_threshold_milli: int | None = None
    weeks_per_unit: float | None = None
    max_units_per_week_milli: int | None = None
    min_units_per_week_milli: int | None = None
    member_min_units_milli: int | None = None
    keep_units_milli: int | None = None
    reason: str | None = None
    source: Literal["stated", "learned", "household_toml", "v1_import"] = "stated"

    def __post_init__(self) -> None:
        if (self.sku_id is None) == (self.concept_pattern is None):
            raise ValueError("ProductPolicy requires exactly one of sku_id or concept_pattern")


@dataclass(frozen=True, slots=True)
class SubstitutionRule:
    """Effective-dated substitution mapping between two SKUs."""

    from_sku_id: SkuId
    to_sku_id: SkuId
    reason: Literal["discontinued", "seasonal", "size_change", "user", "learned"]
    confidence: float
    source: Literal["stated", "learned", "catalogue", "v1_import"]
    effective_from: datetime
    effective_until: datetime | None = None


@dataclass(frozen=True, slots=True)
class PantryEntry:
    """Current pantry state row for a concept_key."""

    concept_key: str
    estimated_units_milli: int
    confidence: float
    updated_at: datetime
    item_id: ItemId | None = None
    residual_dimension: Dimension | None = None
    residual_amount_milli: int | None = None
    last_confirmed_at: datetime | None = None
    confirmed_units_milli: int | None = None

    def __post_init__(self) -> None:
        if (self.residual_dimension is None) != (self.residual_amount_milli is None):
            raise ValueError("residual_dimension and residual_amount_milli must match nullability")


@dataclass(frozen=True, slots=True)
class PantryUsage:
    """Online learned cupboard usage parameters for a concept_key."""

    concept_key: str
    dinner_factor: float
    per_week_milli: int
    observations: int
    updated_at: datetime


PantryStatus = Literal[
    "confirmed_empty",
    "dinner_depleted",
    "empty_by_time",
    "covered",
    "stale",
]


@dataclass(frozen=True, slots=True)
class PantryProjection:
    """Projected pantry state after decay over [entry.updated_at, on]."""

    concept_key: str
    projected_units_milli: int
    status: PantryStatus
    stale_after_days: float
    confidence: float
    should_restock: bool
    reason: Reason | None = None
    residual_dimension: Dimension | None = None
    residual_amount_milli: int | None = None


@dataclass(frozen=True, slots=True)
class SubstitutionResolution:
    """Outcome of cycle-safe, allergen-gated substitution resolution."""

    original_sku_id: SkuId
    resolved_sku_id: SkuId
    confidence: float
    hops: int
    reason: Reason | None = None


@dataclass(frozen=True, slots=True)
class StandInProposal:
    """Pure stand-in proposal (no upward import into cart_sync)."""

    original_sku_id: SkuId
    replacement_sku_id: SkuId
    reason: Reason
    unit_price: Money | None = None
    requires_human_swap_picker: bool = False


@dataclass(frozen=True, slots=True)
class StocktakeCandidate:
    """One ranked stocktake candidate item."""

    sku_id: SkuId
    concept_key: str
    overdue_ratio: float
    expected_mistake_cost_minor: int
    last_purchased_on: date
    reason: Reason | None = None
