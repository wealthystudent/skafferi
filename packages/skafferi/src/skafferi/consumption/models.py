# SPDX-License-Identifier: Apache-2.0

"""Pure domain input/output models for skafferi.consumption."""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

from skafferi.identity.ids import ItemId, SkuId, StoreKey
from skafferi.identity.purchases import PurchaseKind, PurchaseStatus
from skafferi.identity.quantity import Quantity, UsageRate
from skafferi.identity.reason import Reason

KindSource = Literal["inferred", "stated", "source_default"]


@dataclass(frozen=True, slots=True)
class ConsumptionSkuInfo:
    """SKU metadata consumed by the stateless consumption engine."""

    sku_id: SkuId
    store_key: StoreKey
    quantity: Quantity | None = None
    item_id: ItemId | None = None


@dataclass(frozen=True, slots=True)
class ConsumptionLine:
    """One normalized net purchase line."""

    sku_id: SkuId
    quantity_milli: int

    def __post_init__(self) -> None:
        if type(self.quantity_milli) is not int or self.quantity_milli <= 0:
            raise ValueError(f"quantity_milli must be positive int, got {self.quantity_milli!r}")


@dataclass(frozen=True, slots=True)
class ConsumptionEvent:
    """One purchase event (main_order, top_up, or receipt) prior to consumption analysis."""

    purchase_id: int
    store_key: StoreKey
    kind: PurchaseKind
    kind_source: KindSource
    status: PurchaseStatus
    occurred_on: date
    total_minor: int
    lines: tuple[ConsumptionLine, ...]
    is_special_event: bool = False
    settled_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ClassifiedEvent:
    """Purchase event after causal main_order vs top_up vs receipt classification."""

    event: ConsumptionEvent
    effective_kind: PurchaseKind
    is_cadence_main: bool
    is_stock_inflow: bool
    is_rate_inflow: bool = True


@dataclass(frozen=True, slots=True)
class CalibrationPair:
    """Single strictly causal (raw_score, bought_indicator) observation for PAVA."""

    order_date: date
    raw_score: float
    bought: bool
    settled_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class StapleEstimate:
    """Consumption forecast for one target cart SKU on delivery date `on`."""

    sku_id: SkuId
    raw_score: float
    calibrated_score: float
    recommended_quantity_milli: int
    usage_rate: UsageRate
    days_of_supply: float
    cover_ratio: float
    missed_due_cycles: int
    p_active: float
    p_cond: float
    p_stock: float
    p_due: float
    robust_quantity: float
    median_gap_days: float
    virtual_stock: float
    reason: Reason
