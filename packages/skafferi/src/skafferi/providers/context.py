# SPDX-License-Identifier: Apache-2.0

"""ProviderContext, scoped SecretAccessor, and ProviderHandle."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Protocol, runtime_checkable
from zoneinfo import ZoneInfo

from skafferi.clock import Clock
from skafferi.identity.ids import StoreKey
from skafferi.identity.quantity import Dimension
from skafferi.identity.taxonomy import CategoryMapper
from skafferi.providers.protocols import (
    Amend,
    Cart,
    Catalog,
    DinnerPages,
    Enricher,
    History,
    ProviderCapability,
    Recipes,
    Slots,
    StoreDescriptor,
)
from skafferi.transport.client import TransportClient


@runtime_checkable
class SecretAccessor(Protocol):
    """Read-only secret accessor scoped strictly to secret names declared in provider config."""

    def get(self, name: str, /) -> str | None: ...


@dataclass(frozen=True, slots=True)
class ProviderContext:
    store_key: StoreKey
    transport: TransportClient
    clock: Clock
    timezone: ZoneInfo
    secrets: SecretAccessor
    config: Mapping[str, object]
    household_currency: str


@dataclass(frozen=True, slots=True)
class ProviderHandle:
    descriptor: StoreDescriptor
    category_mapper: CategoryMapper
    pack_units: Mapping[str, tuple[Dimension, int]]
    image_hosts: frozenset[str]
    link_hosts: frozenset[str]
    catalog: Catalog | None = None
    history: History | None = None
    cart: Cart | None = None
    recipes: Recipes | None = None
    dinner_pages: DinnerPages | None = None
    slots: Slots | None = None
    amend: Amend | None = None
    enricher: Enricher | None = None
    _verify_auth_fn: Callable[[], Awaitable[bool]] | None = None
    _aclose_fn: Callable[[], Awaitable[None]] | None = None

    def __post_init__(self) -> None:
        if self.image_hosts != self.descriptor.image_hosts:
            raise ValueError("ProviderHandle.image_hosts must match descriptor.image_hosts")
        if self.link_hosts != self.descriptor.link_hosts:
            raise ValueError("ProviderHandle.link_hosts must match descriptor.link_hosts")

        facet_checks: tuple[tuple[str, object, type[object], ProviderCapability], ...] = (
            ("catalog", self.catalog, Catalog, ProviderCapability.CATALOG),
            ("history", self.history, History, ProviderCapability.HISTORY),
            ("cart", self.cart, Cart, ProviderCapability.CART),
            ("recipes", self.recipes, Recipes, ProviderCapability.RECIPES),
            ("dinner_pages", self.dinner_pages, DinnerPages, ProviderCapability.DINNER_PAGES),
            ("slots", self.slots, Slots, ProviderCapability.SLOTS),
            ("amend", self.amend, Amend, ProviderCapability.POST_CHECKOUT_AMEND),
            ("enricher", self.enricher, Enricher, ProviderCapability.ENRICHER),
        )
        for field_name, facet, proto, capability in facet_checks:
            if facet is not None and not isinstance(facet, proto):
                raise TypeError(f"ProviderHandle.{field_name} does not implement {proto.__name__}")
            if capability in self.descriptor.capabilities and facet is None:
                raise ValueError(
                    f"Capability {capability.value!r} is advertised "
                    f"but ProviderHandle.{field_name} is None"
                )
        if (
            ProviderCapability.RECIPE_CART_GROUPS in self.descriptor.capabilities
            and self.cart is None
        ):
            raise ValueError(
                "Capability 'recipe_cart_groups' is advertised but ProviderHandle.cart is None"
            )

    async def verify_auth(self) -> bool:
        """Non-mutating credential probe for `skafferi auth test`."""
        if self._verify_auth_fn is None:
            return False
        return await self._verify_auth_fn()

    async def aclose(self) -> None:
        """Release any provider-local resources."""
        if self._aclose_fn is not None:
            await self._aclose_fn()
