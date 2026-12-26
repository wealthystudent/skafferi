# SPDX-License-Identifier: Apache-2.0

"""Structural provider capability protocols, FQDN host validation, and StoreDescriptor."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Final, Protocol, runtime_checkable
from urllib.parse import urlsplit

from skafferi.identity.gtin import Gtin
from skafferi.identity.ids import StoreKey, StoreKind, validate_store_key
from skafferi.identity.quantity import Dimension
from skafferi.providers.models import (
    AmendableItem,
    AmendResult,
    CapabilityProbeResult,
    CartLineTarget,
    EnricherProduct,
    ProviderCart,
    ProviderDinnerPage,
    ProviderProduct,
    ProviderPurchaseDetail,
    ProviderPurchaseSummary,
    ProviderRecipe,
    ProviderRecipeSummary,
    ProviderSlotPicker,
    ProviderSlotReservation,
)

FQDN_HOST_RE: Final = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)
_CURRENCY_RE: Final = re.compile(r"^[A-Z]{3}$")
_COUNTRY_CODE_RE: Final = re.compile(r"^[A-Z]{2}$")
_ALLOWED_MUTATION_METHODS: Final[frozenset[str]] = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_MAX_FQDN_LEN: Final[int] = 253


def _validate_mutation_origin(origin: str) -> None:
    parsed = urlsplit(origin)
    if parsed.scheme not in {"https", "http"}:
        raise ValueError(f"Mutation origin must use http or https scheme: {origin!r}")
    if (
        not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(f"Mutation origin must be a bare scheme://host[:port]: {origin!r}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid port in mutation origin: {origin!r}") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError(f"Port out of range in mutation origin: {origin!r}")


def validate_fqdn_host(host: str) -> str:
    """Validate a normalized lowercase FQDN; rejects wildcards, IPs, schemes, ports, localhost."""
    if not host or len(host) > _MAX_FQDN_LEN:
        raise ValueError(f"Invalid FQDN host: {host!r}")
    if FQDN_HOST_RE.fullmatch(host) is None:
        raise ValueError(f"Host must be a normalized lowercase FQDN: {host!r}")
    if host == "localhost" or host.endswith(".localhost"):
        raise ValueError(f"localhost is forbidden as a provider host: {host!r}")
    # DNS TLDs cannot be all-numeric, which rejects IPv4 dotted-quad literals.
    tld = host.rsplit(".", 1)[-1]
    if tld.isdigit():
        raise ValueError(f"IP address literal is forbidden as a provider host: {host!r}")
    return host


def _validate_https_cart_url(url: str, link_hosts: frozenset[str]) -> None:
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        raise ValueError(f"cart_url contains control characters: {url!r}")
    if not url.startswith("https://"):
        raise ValueError(f"cart_url must use https scheme: {url!r}")
    rest = url[len("https://") :]
    authority = rest.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if not authority or "@" in authority or ":" in authority:
        raise ValueError(f"cart_url must have a plain host without userinfo or port: {url!r}")
    validate_fqdn_host(authority)
    if authority not in link_hosts:
        raise ValueError(f"cart_url host {authority!r} must be declared in descriptor.link_hosts")


class ProviderCapability(StrEnum):
    CATALOG = "catalog"
    HISTORY = "history"
    CART = "cart"
    RECIPE_CART_GROUPS = "recipe_cart_groups"
    RECIPES = "recipes"
    DINNER_PAGES = "dinner_pages"
    SLOTS = "slots"
    POST_CHECKOUT_AMEND = "post_checkout_amend"
    ENRICHER = "enricher"


@dataclass(frozen=True, slots=True)
class StoreDescriptor:
    store_key: StoreKey
    kind: StoreKind
    display_name: str
    currency: str
    country_code: str
    locale: str
    capabilities: frozenset[ProviderCapability]
    image_hosts: frozenset[str]
    link_hosts: frozenset[str]
    cart_url: str | None
    allowed_mutations: tuple[tuple[str, str, str], ...] = ()
    forbidden_paths: tuple[str, ...] = ()
    pack_units: Mapping[str, tuple[Dimension, int]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        validate_store_key(self.store_key)
        if _CURRENCY_RE.fullmatch(self.currency) is None:
            raise ValueError(
                f"currency must be an ISO-4217 uppercase 3-letter code: {self.currency!r}"
            )
        if _COUNTRY_CODE_RE.fullmatch(self.country_code) is None:
            raise ValueError(
                f"country_code must be an ISO-3166 uppercase 2-letter code: {self.country_code!r}"
            )
        for host in self.image_hosts:
            validate_fqdn_host(host)
        for host in self.link_hosts:
            validate_fqdn_host(host)
        if self.cart_url is not None:
            _validate_https_cart_url(self.cart_url, self.link_hosts)
        for rule in self.allowed_mutations:
            if len(rule) != 3:
                raise ValueError(
                    f"allowed_mutations entry must be (method, origin, pattern): {rule!r}"
                )
            method, origin, pattern = rule
            if method.upper() not in _ALLOWED_MUTATION_METHODS:
                raise ValueError(f"Unsupported HTTP mutation method in allowlist: {method!r}")
            _validate_mutation_origin(origin)
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"Invalid regex in allowed_mutations: {pattern!r}") from exc
        for pattern in self.forbidden_paths:
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"Invalid regex in forbidden_paths: {pattern!r}") from exc


@runtime_checkable
class Catalog(Protocol):
    async def get_product(self, ref: str, /) -> ProviderProduct | None: ...
    async def search_products(
        self, query: str, /, *, limit: int = 20
    ) -> tuple[ProviderProduct, ...]: ...
    async def get_alternatives(self, ref: str, /) -> tuple[ProviderProduct, ...]: ...


@runtime_checkable
class History(Protocol):
    async def list_purchases(
        self, *, since: date | None = None, max_pages: int = 50
    ) -> tuple[ProviderPurchaseSummary, ...]: ...
    async def get_purchase(self, external_ref: str, /) -> ProviderPurchaseDetail | None: ...


@runtime_checkable
class Cart(Protocol):
    """Slot-keyed absolute-quantity cart contract.

    Each target addresses a single ``(ref, from_recipe_ref, from_list_ref)`` slot
    and sets that slot's absolute quantity in milli-units (``0`` removes that slot;
    negative values or setting both group refs raise ``ValueError``). Other slots
    for the same ``ref`` remain untouched, and ``ProviderCart.lines`` reports the
    aggregated total per ``ref`` across loose and grouped slots.
    """

    async def read_cart(self) -> ProviderCart: ...
    async def set_line(
        self,
        ref: str,
        /,
        *,
        target_quantity_milli: int,
        from_recipe_ref: str | None = None,
        from_recipe_portions: Decimal | None = None,
        from_list_ref: str | None = None,
    ) -> ProviderCart: ...
    async def set_lines(self, targets: Sequence[CartLineTarget], /) -> ProviderCart: ...
    async def remove_recipe_group(self, recipe_ref: str, /) -> ProviderCart: ...


@runtime_checkable
class Recipes(Protocol):
    async def get_recipe(self, ref: str, /) -> ProviderRecipe | None: ...
    async def search_recipes(
        self, query: str, /, *, limit: int = 20
    ) -> tuple[ProviderRecipeSummary, ...]: ...


@runtime_checkable
class DinnerPages(Protocol):
    """Optional extension for stores hosting editable meal lists."""

    async def list_pages(self) -> tuple[ProviderDinnerPage, ...]: ...
    async def get_page(self, list_ref: str, /) -> ProviderDinnerPage | None: ...
    async def create_page(
        self, *, title: str, description: str, products: Mapping[str, int]
    ) -> ProviderDinnerPage: ...
    async def update_page_text(
        self, list_ref: str, /, *, title: str, description: str
    ) -> ProviderDinnerPage: ...
    async def set_page_products(
        self, list_ref: str, /, *, products: Mapping[str, int]
    ) -> ProviderDinnerPage: ...
    async def upload_page_image(self, list_ref: str, /, *, source_image_url: str) -> bool: ...
    async def delete_page(self, list_ref: str, /) -> None: ...
    async def probe_capabilities(self) -> tuple[CapabilityProbeResult, ...]: ...


@runtime_checkable
class Slots(Protocol):
    async def list_slots(self) -> ProviderSlotPicker: ...
    async def reserve_slot(
        self, *, slot_ref: str, address_ref: str, unattended: bool
    ) -> ProviderSlotReservation: ...


@runtime_checkable
class Amend(Protocol):
    """Post-checkout order item removal. Strictly off generic automation."""

    async def get_amendable_items(self, external_ref: str, /) -> tuple[AmendableItem, ...]: ...
    async def remove_items(
        self, external_ref: str, /, *, removals: Mapping[str, int]
    ) -> AmendResult: ...


@runtime_checkable
class Enricher(Protocol):
    async def lookup_by_gtin(self, gtin: Gtin, /) -> EnricherProduct | None: ...
    async def search_by_name(
        self, name: str, /, *, limit: int = 5
    ) -> tuple[EnricherProduct, ...]: ...
