# SPDX-License-Identifier: Apache-2.0

"""Ports and context types for skafferi.cart_sync (Spec 03 §7.1)."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal, Protocol

from skafferi.identity.allergens import AllergenVerdict
from skafferi.identity.cart_contract import (
    AppliedCartDelta,
    ApplyCartResult,
    CartWritePlan,
    LimitsSnapshot,
    LiveCartState,
    PreservedHumanLine,
)
from skafferi.identity.ids import HouseholdId, SkuId, StoreKey
from skafferi.identity.money import Money
from skafferi.identity.reason import Reason


class CartGatewayPort(Protocol):
    """Port implemented by skafferi.services wrapping the active Cart provider (Spec 04)."""

    async def read_live_cart(
        self, household_id: HouseholdId, store_key: StoreKey
    ) -> LiveCartState: ...

    async def check_availability_and_prices(
        self, store_key: StoreKey, sku_ids: Sequence[SkuId]
    ) -> Mapping[SkuId, tuple[bool | None, Money | None]]: ...

    async def apply_deltas(
        self,
        household_id: HouseholdId,
        store_key: StoreKey,
        deltas: Sequence[AppliedCartDelta],
        remove_recipe_refs: Sequence[str],
    ) -> tuple[tuple[AppliedCartDelta, ...], LiveCartState, bool]: ...


class CartSyncStorePort(Protocol):
    """Port implemented by skafferi.store enforcing ledger intent and strict write ordering."""

    def lookup_idempotency(
        self, household_id: HouseholdId, key: str, args_sha256: str | None
    ) -> ApplyCartResult | None: ...

    def record_idempotency(
        self,
        household_id: HouseholdId,
        key: str,
        args_sha256: str | None,
        result: ApplyCartResult,
    ) -> None: ...

    def read_standing_baseline(
        self, household_id: HouseholdId, store_key: StoreKey, cycle_id: str
    ) -> Mapping[tuple[SkuId, str], int]: ...

    def read_human_edits(
        self, household_id: HouseholdId, store_key: StoreKey, cycle_id: str
    ) -> Mapping[SkuId, tuple[str, int | None, int | None]]: ...

    def record_human_edits(
        self,
        household_id: HouseholdId,
        store_key: StoreKey,
        cycle_id: str,
        edits: Sequence[PreservedHumanLine],
        at: datetime,
    ) -> None: ...

    def evaluate_hard_rules(
        self, household_id: HouseholdId, sku_ids: Sequence[SkuId], at: datetime
    ) -> Mapping[SkuId, tuple[AllergenVerdict, Reason | None]]: ...

    def record_write_intent(
        self,
        write_id: str,
        plan: CartWritePlan,
        snapshot_sha256: str,
        before_ownership: Mapping[tuple[SkuId, str], int],
        target_ownership: Mapping[tuple[SkuId, str], int],
        at: datetime,
    ) -> None: ...

    def finalize_write_ledger(
        self,
        write_id: str,
        status: str,
        verified_deltas: Sequence[AppliedCartDelta],
        at: datetime,
    ) -> None: ...

    def set_baseline(
        self,
        household_id: HouseholdId,
        store_key: StoreKey,
        cycle_id: str,
        absolute_agent_lines: Mapping[tuple[SkuId, str], int],
        proposal_id: int | None,
        written_at: datetime,
        *,
        amend_only: bool,
    ) -> None: ...

    def store_cart(
        self,
        household_id: HouseholdId,
        store_key: StoreKey,
        cart: LiveCartState,
        at: datetime,
    ) -> None: ...

    def acknowledge(
        self, household_id: HouseholdId, store_key: StoreKey, cycle_id: str, at: datetime
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class ApplyCartContext:
    """Execution context injected into apply_cart."""

    now: datetime
    on: date
    cycle_id: str
    proposal_id: int | None
    limits: LimitsSnapshot
    gateway: CartGatewayPort
    store: CartSyncStorePort


@dataclass(frozen=True, slots=True)
class WriteLedgerEntry:
    """Verified ledger entry read for safe take_back rollback."""

    write_id: str
    household_id: HouseholdId
    store_key: StoreKey
    cycle_id: str
    status: Literal["applied", "partial_failure"]
    verified_deltas: tuple[AppliedCartDelta, ...]


@dataclass(frozen=True, slots=True)
class AmendOrderRequest:
    """Request for post-checkout amend_order planning (Spec 03 §7.3)."""

    authority: Literal["automated", "mcp_agent", "local_cli", "confirmed_code"]
    now: datetime
    cutoff_at: datetime | None
    baseline_milli: Mapping[SkuId, int]
    wanted_milli: Mapping[SkuId, int]
    live_cart_milli: Mapping[SkuId, int]


@dataclass(frozen=True, slots=True)
class AmendOrderPlan:
    """Planned live-first then post-checkout reductions for amend_order."""

    allowed: bool
    live_cart_reductions_milli: Mapping[SkuId, int]
    post_checkout_removals_milli: Mapping[SkuId, int]
    blocker: Reason | None = None
