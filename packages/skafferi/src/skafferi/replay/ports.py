# SPDX-License-Identifier: Apache-2.0

"""HistoryView protocol, replay snapshots, and pure zero-leak InMemoryHistoryView (Spec 03 §9.1)."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Literal, Protocol

from skafferi.identity.allergens import (
    ClaimStatus,
    HouseholdSkuAllergen,
    SkuAllergen,
    SkuSafetyProfile,
    TrustedSkuGrant,
)
from skafferi.identity.cart_contract import LiveCartLine
from skafferi.identity.household import HouseholdRule
from skafferi.identity.ids import HouseholdId, ItemId, SkuId, StoreKey
from skafferi.identity.money import Money
from skafferi.identity.purchases import PurchaseKind, PurchaseStatus, RemovalOrigin
from skafferi.identity.quantity import Quantity
from skafferi.identity.taxonomy import Dept, Storage
from skafferi.inventory import ProductPolicy, SubstitutionRule
from skafferi.meals import DinnerPlanEntry, RecipeRecord, RecurringMealRecord
from skafferi.presence import MemberPresence, PresenceSlotRecord, is_effective_at

HistoryMode = Literal["v2_native", "legacy_reconstructed"]

_OFFER_SOURCE_RANK: dict[str, int] = {
    "order": 1,
    "receipt": 2,
    "catalogue": 3,
    "enricher": 4,
    "other": 5,
}


@dataclass(frozen=True, slots=True)
class ReplaySkuSnapshot:
    """Immutable SKU record loaded from HistoryView."""

    sku_id: SkuId
    store_key: StoreKey
    ref: str
    name: str
    concept_key: str
    dept: Dept
    storage: Storage
    brand: str | None = None
    store_category_key: str | None = None
    gtin: str | None = None
    quantity: Quantity | None = None
    item_id: ItemId | None = None


@dataclass(frozen=True, slots=True)
class OfferAsOf:
    """Point-in-time offer observation (Spec 03 §9.1)."""

    sku_id: SkuId
    observed_on: date
    observed_at: datetime
    known_at: datetime
    source: str
    unit_price: Money | None
    available: bool | None
    location_ref: str = ""


@dataclass(frozen=True, slots=True)
class PurchaseLineSnapshot:
    """Normalized net line within a PurchaseSnapshot."""

    sku_id: SkuId
    name_at_purchase: str
    quantity_milli: int
    gross_minor: int
    currency: str
    from_recipe_id: str | None = None
    is_human_impulse: bool = False


@dataclass(frozen=True, slots=True)
class PurchaseSnapshot:
    """Bi-temporal purchase event snapshot for zero-leak replay."""

    purchase_id: int
    household_id: HouseholdId
    store_key: StoreKey
    external_ref: str
    kind: PurchaseKind
    kind_source: Literal["inferred", "stated", "source_default"]
    status: PurchaseStatus
    occurred_on: date
    occurred_at: datetime
    known_at: datetime
    total_minor: int
    currency: str
    lines: tuple[PurchaseLineSnapshot, ...]
    settled_at: datetime | None = None
    is_special_event: bool = False
    delivery_fee_minor: int = 0
    removals: tuple[tuple[SkuId, RemovalOrigin, int], ...] = ()
    oracle_recipe_ids: tuple[str, ...] = ()
    oracle_dinners: tuple[DinnerPlanEntry, ...] = ()
    human_cart_lines: tuple[LiveCartLine, ...] = ()


@dataclass(frozen=True, slots=True)
class AllergenClaimSnapshot:
    """Bi-temporal allergen claim pair for zero-leak evaluation."""

    shared: tuple[SkuAllergen, ...]
    household: tuple[HouseholdSkuAllergen, ...]


class HistoryView(Protocol):
    """Strict point-in-time read port for skafferi.replay (Spec 03 §9.1)."""

    def history_mode(self, household_id: HouseholdId) -> HistoryMode: ...

    def catalog(self) -> Mapping[SkuId, ReplaySkuSnapshot]: ...

    def recipes(self, household_id: HouseholdId) -> Mapping[str, RecipeRecord]: ...

    def target_orders(
        self, household_id: HouseholdId, *, store_key: StoreKey | None = None
    ) -> tuple[PurchaseSnapshot, ...]: ...

    def purchases_before(
        self,
        household_id: HouseholdId,
        cutoff_on: date,
        *,
        decision_instant: datetime | None = None,
    ) -> tuple[PurchaseSnapshot, ...]: ...

    def offers_as_of(
        self,
        sku_ids: Sequence[SkuId],
        cutoff_on: date,
        *,
        decision_instant: datetime | None = None,
        location_ref: str = "",
    ) -> Mapping[SkuId, OfferAsOf]: ...

    def settings_as_of(
        self, household_id: HouseholdId, cutoff_at: datetime
    ) -> Mapping[str, object]: ...

    def members_as_of(
        self, household_id: HouseholdId, cutoff_at: datetime
    ) -> tuple[MemberPresence, ...]: ...

    def rules_as_of(
        self, household_id: HouseholdId, cutoff_at: datetime
    ) -> tuple[HouseholdRule, ...]: ...

    def policies_as_of(
        self, household_id: HouseholdId, cutoff_at: datetime
    ) -> tuple[ProductPolicy, ...]: ...

    def substitutions_as_of(
        self, household_id: HouseholdId, cutoff_at: datetime
    ) -> tuple[SubstitutionRule, ...]: ...

    def trusted_skus_as_of(
        self, household_id: HouseholdId, cutoff_at: datetime
    ) -> tuple[TrustedSkuGrant, ...]: ...

    def presence_as_of(
        self,
        household_id: HouseholdId,
        start_on: date,
        end_on: date,
        cutoff_at: datetime,
    ) -> tuple[PresenceSlotRecord, ...]: ...

    def recurring_meals_as_of(
        self, household_id: HouseholdId, cutoff_at: datetime
    ) -> tuple[RecurringMealRecord, ...]: ...

    def oracle_recipes_for(self, purchase_id: int) -> tuple[RecipeRecord, ...]: ...

    def safety_profiles_as_of(
        self,
        household_id: HouseholdId,
        sku_ids: Sequence[SkuId],
        cutoff_at: datetime,
    ) -> Mapping[SkuId, SkuSafetyProfile]: ...


class InMemoryHistoryView:
    """Pure in-memory HistoryView enforcing every Spec 03 §9.1 zero-leak predicate."""

    def __init__(
        self,
        *,
        household_id: HouseholdId,
        skus: Mapping[SkuId, ReplaySkuSnapshot],
        purchases: Sequence[PurchaseSnapshot],
        offers: Sequence[OfferAsOf] = (),
        settings: Sequence[tuple[str, object, datetime, datetime | None]] = (),
        members: Sequence[MemberPresence] = (),
        rules: Sequence[tuple[HouseholdRule, datetime, datetime | None]] = (),
        policies: Sequence[ProductPolicy] = (),
        substitutions: Sequence[SubstitutionRule] = (),
        trusted_skus: Sequence[TrustedSkuGrant] = (),
        shared_allergens: Sequence[tuple[SkuAllergen, datetime]] = (),
        household_allergens: Sequence[tuple[HouseholdSkuAllergen, datetime]] = (),
        presence_slots: Sequence[PresenceSlotRecord] = (),
        recipes: Mapping[str, RecipeRecord] = {},
        recurring_meals: Sequence[RecurringMealRecord] = (),
        mode: HistoryMode = "v2_native",
    ) -> None:
        self._household_id = household_id
        self._skus = dict(skus)
        self._purchases = tuple(
            sorted(purchases, key=lambda p: (p.occurred_on, p.occurred_at, p.purchase_id))
        )
        self._purchases_by_id = {p.purchase_id: p for p in self._purchases}
        self._offers = tuple(offers)
        self._settings = tuple(settings)
        self._members = tuple(members)
        self._rules = tuple(rules)
        self._policies = tuple(policies)
        self._substitutions = tuple(substitutions)
        self._trusted_skus = tuple(trusted_skus)
        self._shared_allergens = tuple(shared_allergens)
        self._household_allergens = tuple(household_allergens)
        self._presence_slots = tuple(presence_slots)
        self._recipes = dict(recipes)
        self._recurring_meals = tuple(recurring_meals)
        self._mode: HistoryMode = mode

    def _decision_utc(self, cutoff_on: date, decision_instant: datetime | None) -> datetime:
        if decision_instant is not None:
            return decision_instant
        return datetime(cutoff_on.year, cutoff_on.month, cutoff_on.day, 0, 0, tzinfo=UTC)

    def history_mode(self, household_id: HouseholdId) -> HistoryMode:
        _ = household_id
        return self._mode

    def catalog(self) -> Mapping[SkuId, ReplaySkuSnapshot]:
        return self._skus

    def recipes(self, household_id: HouseholdId) -> Mapping[str, RecipeRecord]:
        _ = household_id
        return self._recipes

    def target_orders(
        self, household_id: HouseholdId, *, store_key: StoreKey | None = None
    ) -> tuple[PurchaseSnapshot, ...]:
        return tuple(
            p
            for p in self._purchases
            if p.household_id == household_id
            and p.status is not PurchaseStatus.CANCELLED
            and p.kind is PurchaseKind.MAIN_ORDER
            and (store_key is None or p.store_key == store_key)
        )

    def purchases_before(
        self,
        household_id: HouseholdId,
        cutoff_on: date,
        *,
        decision_instant: datetime | None = None,
    ) -> tuple[PurchaseSnapshot, ...]:
        cutoff_at = self._decision_utc(cutoff_on, decision_instant)
        return tuple(
            p
            for p in self._purchases
            if p.household_id == household_id
            and p.status is not PurchaseStatus.CANCELLED
            and p.occurred_on < cutoff_on
            and p.known_at < cutoff_at
        )

    def offers_as_of(
        self,
        sku_ids: Sequence[SkuId],
        cutoff_on: date,
        *,
        decision_instant: datetime | None = None,
        location_ref: str = "",
    ) -> Mapping[SkuId, OfferAsOf]:
        wanted = set(sku_ids)
        cutoff_at = self._decision_utc(cutoff_on, decision_instant)
        by_sku: dict[SkuId, list[OfferAsOf]] = {}
        for off in self._offers:
            if off.sku_id not in wanted or off.location_ref != location_ref:
                continue
            if off.observed_on > cutoff_on:
                continue
            if off.known_at >= cutoff_at or off.observed_at >= cutoff_at:
                continue
            by_sku.setdefault(off.sku_id, []).append(off)
        best: dict[SkuId, OfferAsOf] = {}
        for sid, candidates in sorted(by_sku.items()):
            ranked = sorted(
                candidates,
                key=lambda o: (
                    o.observed_at,
                    -_OFFER_SOURCE_RANK.get(o.source, 9),
                    o.observed_on,
                    o.known_at,
                ),
                reverse=True,
            )
            head = ranked[0]
            price = next((o.unit_price for o in ranked if o.unit_price is not None), None)
            avail = next((o.available for o in ranked if o.available is not None), None)
            best[sid] = OfferAsOf(
                sku_id=sid,
                observed_on=head.observed_on,
                observed_at=head.observed_at,
                known_at=head.known_at,
                source=head.source,
                unit_price=price,
                available=avail,
                location_ref=head.location_ref,
            )
        return best

    def settings_as_of(
        self, household_id: HouseholdId, cutoff_at: datetime
    ) -> Mapping[str, object]:
        _ = household_id
        return {
            key: value
            for key, value, eff_from, eff_until in sorted(self._settings, key=lambda item: item[2])
            if is_effective_at(eff_from, eff_until, cutoff_at)
        }

    def members_as_of(
        self, household_id: HouseholdId, cutoff_at: datetime
    ) -> tuple[MemberPresence, ...]:
        _ = household_id
        return tuple(
            m
            for m in self._members
            if is_effective_at(m.effective_from, m.effective_until, cutoff_at)
        )

    def rules_as_of(
        self, household_id: HouseholdId, cutoff_at: datetime
    ) -> tuple[HouseholdRule, ...]:
        _ = household_id
        return tuple(
            rule
            for rule, eff_from, eff_until in self._rules
            if is_effective_at(eff_from, eff_until, cutoff_at)
        )

    def policies_as_of(
        self, household_id: HouseholdId, cutoff_at: datetime
    ) -> tuple[ProductPolicy, ...]:
        _ = household_id
        return tuple(
            p
            for p in self._policies
            if is_effective_at(p.effective_from, p.effective_until, cutoff_at)
        )

    def substitutions_as_of(
        self, household_id: HouseholdId, cutoff_at: datetime
    ) -> tuple[SubstitutionRule, ...]:
        _ = household_id
        return tuple(
            s
            for s in self._substitutions
            if is_effective_at(s.effective_from, s.effective_until, cutoff_at)
        )

    def trusted_skus_as_of(
        self, household_id: HouseholdId, cutoff_at: datetime
    ) -> tuple[TrustedSkuGrant, ...]:
        _ = household_id
        return tuple(
            g
            for g in self._trusted_skus
            if g.granted_at <= cutoff_at and (g.revoked_at is None or g.revoked_at > cutoff_at)
        )

    def presence_as_of(
        self,
        household_id: HouseholdId,
        start_on: date,
        end_on: date,
        cutoff_at: datetime,
    ) -> tuple[PresenceSlotRecord, ...]:
        _ = household_id
        return tuple(
            s
            for s in self._presence_slots
            if start_on <= s.slot_date <= end_on
            and is_effective_at(s.effective_from, s.effective_until, cutoff_at)
        )

    def recurring_meals_as_of(
        self, household_id: HouseholdId, cutoff_at: datetime
    ) -> tuple[RecurringMealRecord, ...]:
        _ = household_id
        return tuple(
            rm
            for rm in self._recurring_meals
            if is_effective_at(rm.effective_from, rm.effective_until, cutoff_at)
        )

    def oracle_recipes_for(self, purchase_id: int) -> tuple[RecipeRecord, ...]:
        p = self._purchases_by_id.get(purchase_id)
        if p is None:
            return ()
        return tuple(
            self._recipes[rid] for rid in sorted(p.oracle_recipe_ids) if rid in self._recipes
        )

    def safety_profiles_as_of(
        self,
        household_id: HouseholdId,
        sku_ids: Sequence[SkuId],
        cutoff_at: datetime,
    ) -> Mapping[SkuId, SkuSafetyProfile]:
        wanted = set(sku_ids)
        grants_by_sku: dict[SkuId, list[TrustedSkuGrant]] = {}
        for g in self.trusted_skus_as_of(household_id, cutoff_at):
            if g.sku_id in wanted:
                grants_by_sku.setdefault(g.sku_id, []).append(g)

        shared_by_sku: dict[SkuId, list[SkuAllergen]] = {}
        for claim, known_at in self._shared_allergens:
            if (
                claim.sku_id in wanted
                and known_at < cutoff_at
                and claim.claim_status is ClaimStatus.ACTIVE
            ):
                shared_by_sku.setdefault(claim.sku_id, []).append(claim)

        hh_by_sku: dict[SkuId, list[HouseholdSkuAllergen]] = {}
        for hclaim, known_at in self._household_allergens:
            if (
                hclaim.sku_id in wanted
                and known_at < cutoff_at
                and hclaim.claim_status is ClaimStatus.ACTIVE
            ):
                hh_by_sku.setdefault(hclaim.sku_id, []).append(hclaim)

        profiles: dict[SkuId, SkuSafetyProfile] = {}
        for sid in sorted(wanted):
            sku = self._skus.get(sid)
            if sku is None:
                continue
            profiles[sid] = SkuSafetyProfile(
                sku_id=sid,
                name=sku.name,
                concept_key=sku.concept_key,
                dept=sku.dept,
                gtin=sku.gtin,
                shared_claims=tuple(shared_by_sku.get(sid, ())),
                household_claims=tuple(hh_by_sku.get(sid, ())),
                trust_grants=tuple(grants_by_sku.get(sid, ())),
            )
        return profiles
