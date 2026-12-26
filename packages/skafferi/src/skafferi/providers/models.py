# SPDX-License-Identifier: Apache-2.0

"""Provider-agnostic frozen DTOs built over skafferi.identity domain types."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from skafferi.identity.allergens import AllergenLevel, AllergenSource, Eu14Allergen
from skafferi.identity.gtin import Gtin
from skafferi.identity.money import Money
from skafferi.identity.purchases import PurchaseKind, PurchaseStatus
from skafferi.identity.quantity import Quantity


def _require_aware(dt: datetime, field_name: str) -> None:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware, got {dt!r}")


def _require_non_negative_int(value: int, field_name: str) -> None:
    if type(value) is not int or value < 0:
        raise ValueError(f"{field_name} must be int >= 0, got {value!r}")


@dataclass(frozen=True, slots=True)
class ProviderAllergenClaim:
    eu14_code: Eu14Allergen
    level: AllergenLevel
    source: AllergenSource


@dataclass(frozen=True, slots=True)
class ProviderProduct:
    ref: str
    name: str
    brand: str | None
    gtin: Gtin | None
    category_path: tuple[str, ...]
    classifiers: frozenset[str]
    is_organic: bool
    quantity: Quantity | None
    unit_price: Money | None
    is_discounted: bool
    available: bool | None
    generic_name: str | None
    image_url: str | None
    alternative_refs: tuple[str, ...] = ()
    allergens: tuple[ProviderAllergenClaim, ...] = ()
    observed_at: datetime | None = None
    primary_category_key: str | None = None
    primary_category_label: str | None = None


@dataclass(frozen=True, slots=True)
class ProviderCartLine:
    ref: str
    name: str
    quantity_milli: int
    unit_price: Money | None
    from_recipe_ref: str | None = None
    from_list_ref: str | None = None


@dataclass(frozen=True, slots=True)
class ProviderCartGroup:
    group_kind: Literal["recipe", "dinner_list"]
    group_ref: str
    title: str
    portions: Decimal | None
    lines: tuple[ProviderCartLine, ...]


@dataclass(frozen=True, slots=True)
class ProviderCart:
    lines: tuple[ProviderCartLine, ...]
    groups: tuple[ProviderCartGroup, ...]
    delivery_fee: Money | None
    currency: str
    fetched_at: datetime

    def __post_init__(self) -> None:
        _require_aware(self.fetched_at, "ProviderCart.fetched_at")


@dataclass(frozen=True, slots=True)
class CartLineTarget:
    ref: str
    target_quantity_milli: int
    from_recipe_ref: str | None = None
    from_recipe_portions: Decimal | None = None
    from_list_ref: str | None = None
    expected_live_milli: int | None = None
    scope: Literal["slot", "total"] = "slot"

    def __post_init__(self) -> None:
        _require_non_negative_int(self.target_quantity_milli, "target_quantity_milli")
        if self.expected_live_milli is not None:
            _require_non_negative_int(self.expected_live_milli, "expected_live_milli")
        if self.from_recipe_ref is not None and self.from_list_ref is not None:
            raise ValueError("Cannot specify both from_recipe_ref and from_list_ref")
        if self.scope == "total" and (
            self.from_recipe_ref is not None or self.from_list_ref is not None
        ):
            raise ValueError("scope='total' cannot be combined with from_recipe_ref/from_list_ref")


@dataclass(frozen=True, slots=True)
class ProviderPurchaseLine:
    ref: str
    name_at_purchase: str
    quantity_milli: int
    gross: Money
    had_discount: bool
    from_recipe_ref: str | None = None
    product_hint: ProviderProduct | None = None


@dataclass(frozen=True, slots=True)
class ProviderPurchaseRemoval:
    ref: str
    removed_quantity_milli: int
    removed_gross: Money


@dataclass(frozen=True, slots=True)
class ProviderPurchaseRecipe:
    recipe_ref: str
    title_at_purchase: str | None
    provider_name: str | None


@dataclass(frozen=True, slots=True)
class ProviderPurchaseSummary:
    external_ref: str
    kind_hint: PurchaseKind | None
    status: PurchaseStatus
    occurred_on: date | None
    occurred_at: datetime | None
    total: Money
    location_ref: str = ""


@dataclass(frozen=True, slots=True)
class ProviderPurchaseDetail:
    external_ref: str
    kind_hint: PurchaseKind | None
    status: PurchaseStatus
    ordered_at: datetime | None
    occurred_on: date | None
    occurred_at: datetime | None
    cutoff_at: datetime | None
    total: Money
    delivery_fee: Money
    lines: tuple[ProviderPurchaseLine, ...]
    removals: tuple[ProviderPurchaseRemoval, ...]
    recipes: tuple[ProviderPurchaseRecipe, ...]
    fetched_at: datetime
    location_ref: str = ""

    def __post_init__(self) -> None:
        _require_aware(self.fetched_at, "ProviderPurchaseDetail.fetched_at")


@dataclass(frozen=True, slots=True)
class ProviderRecipeIngredient:
    ref: str
    name: str
    portion_quantity_milli: int
    is_basic: bool
    display_amount: str | None = None
    group_label: str | None = None


@dataclass(frozen=True, slots=True)
class ProviderRecipeSummary:
    ref: str
    title: str
    url: str | None
    provider_name: str | None
    prep_minutes: int | None
    image_url: str | None


@dataclass(frozen=True, slots=True)
class ProviderRecipe:
    ref: str
    title: str
    url: str | None
    provider_name: str | None
    prep_minutes: int | None
    default_portions: Decimal | None
    difficulty: str | None
    lead: str | None
    ingredients: tuple[ProviderRecipeIngredient, ...]
    steps: tuple[str, ...]
    tips: tuple[str, ...]
    image_url: str | None
    discontinued: bool = False


@dataclass(frozen=True, slots=True)
class ProviderDeliveryAddress:
    address_ref: str
    is_primary: bool
    is_delivery_available: bool


@dataclass(frozen=True, slots=True)
class ProviderSlot:
    slot_ref: str
    starts_at: datetime
    ends_at: datetime
    cutoff_at: datetime
    price: Money
    is_full: bool
    is_unavailable: bool
    is_cheapest: bool
    is_selected: bool
    route_group: str | None = None

    def __post_init__(self) -> None:
        _require_aware(self.starts_at, "ProviderSlot.starts_at")
        _require_aware(self.ends_at, "ProviderSlot.ends_at")
        _require_aware(self.cutoff_at, "ProviderSlot.cutoff_at")


@dataclass(frozen=True, slots=True)
class ProviderSlotPicker:
    slots: tuple[ProviderSlot, ...]
    addresses: tuple[ProviderDeliveryAddress, ...]
    unattended_available: bool
    is_unattended_selected: bool | None
    currency: str
    fetched_at: datetime


@dataclass(frozen=True, slots=True)
class ProviderSlotReservation:
    slot_ref: str
    address_ref: str
    unattended: bool
    reserved_at: datetime


@dataclass(frozen=True, slots=True)
class AmendableItem:
    ref: str
    quantity_ordered: int
    eligible_for_removal: bool
    entire_quantity_removal_only: bool


@dataclass(frozen=True, slots=True)
class AmendResult:
    external_ref: str
    removed: Mapping[str, int]
    manual_in_app: tuple[str, ...]
    errors: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class EnricherOffer:
    location_ref: str
    price: Money
    is_discounted: bool
    observed_on: date


@dataclass(frozen=True, slots=True)
class EnricherProduct:
    gtin: Gtin
    name: str
    brand: str | None
    quantity: Quantity | None
    allergens: tuple[ProviderAllergenClaim, ...]
    offers: tuple[EnricherOffer, ...]
    observed_at: datetime


@dataclass(frozen=True, slots=True)
class ProviderDinnerPage:
    list_ref: str
    title: str
    description: str
    products: Mapping[str, int]
    url: str | None


@dataclass(frozen=True, slots=True)
class CapabilityProbeResult:
    capability: str
    ok: bool
    detail: Mapping[str, object]
    checked_at: datetime
