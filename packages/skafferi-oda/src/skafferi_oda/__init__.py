# SPDX-License-Identifier: Apache-2.0

"""Oda store provider entry point, descriptor, and factory (Spec 04 §3.1)."""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from skafferi.identity.ids import StoreKey, StoreKind
from skafferi.identity.quantity import Dimension
from skafferi.providers.context import ProviderContext, ProviderHandle
from skafferi.providers.protocols import ProviderCapability, StoreDescriptor
from skafferi.providers.registry import PROVIDER_API_VERSION
from skafferi.transport.policy import BudgetQuota, TransportPolicy
from skafferi_oda.categories import OdaCategoryMapper
from skafferi_oda.facets import (
    OdaAmend,
    OdaCart,
    OdaCatalog,
    OdaDinnerPages,
    OdaHistory,
    OdaRecipes,
    OdaSlots,
)
from skafferi_oda.session import DEFAULT_ODA_BASE_URL, OdaSession, clear_session_cache

ODA_ALLOWED_MUTATIONS: Final[tuple[tuple[str, str, str], ...]] = (
    ("POST", "https://oda.com:443", r"^/api/v\d+/user/login$"),
    ("POST", "https://oda.com:443", r"^/api/v\d+/cart/items$"),
    ("POST", "https://oda.com:443", r"^/api/v\d+/cart/items/\d+$"),
    ("POST", "https://oda.com:443", r"^/api/v\d+/product-lists$"),
    ("POST", "https://oda.com:443", r"^/api/v\d+/product-lists/\d+(/products|/image)?$"),
    ("PATCH", "https://oda.com:443", r"^/api/v\d+/product-lists/\d+$"),
    ("DELETE", "https://oda.com:443", r"^/api/v\d+/product-lists/\d+$"),
    ("POST", "https://oda.com:443", r"^/api/v\d+/slot-picker/info$"),
    ("POST", "https://oda.com:443", r"^/api/v\d+/orders/[^/]+/remove-items$"),
)

ODA_FORBIDDEN_PATHS: Final[tuple[str, ...]] = (
    r"^/api/v\d+/checkout(/|$)",
    r"^/api/v\d+/cart/checkout(/|$)",
    r"^/api/v\d+/cart/clear(/|$)",
    r"^/api/v\d+/orders/create(/|$)",
    r"^/api/v\d+/orders/[^/]+/add",
    r"^/api/v\d+/orders/[^/]+/pay(/|$)",
    r"^/api/v\d+/orders/[^/]+/confirm(/|$)",
    r"^/api/v\d+/payment",
    r"^/api/v\d+/user/payment",
    r"^/api/v\d+/subscriptions",
    r"^/no/checkout(/|$)",
    r"^/no/cart/checkout(/|$)",
)

ODA_PACK_UNITS: Final[Mapping[str, tuple[Dimension, int]]] = MappingProxyType(
    {
        "bunt": (Dimension.COUNT, 1_000),
        "brett": (Dimension.COUNT, 1_000),
        "rull": (Dimension.COUNT, 1_000),
        "nett": (Dimension.COUNT, 1_000),
        "pose": (Dimension.COUNT, 1_000),
        "boks": (Dimension.COUNT, 1_000),
        "glass": (Dimension.COUNT, 1_000),
        "flaske": (Dimension.COUNT, 1_000),
        "eske": (Dimension.COUNT, 1_000),
        "beger": (Dimension.COUNT, 1_000),
        "kartong": (Dimension.COUNT, 1_000),
    }
)

ODA_DESCRIPTOR: Final[StoreDescriptor] = StoreDescriptor(
    store_key=StoreKey("oda"),
    kind=StoreKind.CART_STORE,
    display_name="Oda",
    currency="NOK",
    country_code="NO",
    locale="nb",
    capabilities=frozenset(
        {
            ProviderCapability.CATALOG,
            ProviderCapability.HISTORY,
            ProviderCapability.CART,
            ProviderCapability.RECIPE_CART_GROUPS,
            ProviderCapability.RECIPES,
            ProviderCapability.DINNER_PAGES,
            ProviderCapability.SLOTS,
            ProviderCapability.POST_CHECKOUT_AMEND,
        }
    ),
    image_hosts=frozenset({"images.oda.com"}),
    link_hosts=frozenset({"oda.com"}),
    cart_url="https://oda.com/no/cart/",
    allowed_mutations=ODA_ALLOWED_MUTATIONS,
    forbidden_paths=ODA_FORBIDDEN_PATHS,
    pack_units=ODA_PACK_UNITS,
)


def build_oda_transport_policy(
    *,
    contact: str = "",
    quota: BudgetQuota | None = None,
    timeout_seconds: float = 45.0,
) -> TransportPolicy:
    """Build the hardened TransportPolicy for oda.com + cookie-stripped images.oda.com."""
    return TransportPolicy(
        budget_key="provider:oda",
        allowed_hosts=frozenset({"oda.com", "images.oda.com"}),
        allowed_origins=frozenset(
            {
                ("https", "oda.com", 443),
                ("https", "images.oda.com", 443),
            }
        ),
        allowed_mutations=ODA_ALLOWED_MUTATIONS,
        forbidden_paths=ODA_FORBIDDEN_PATHS,
        quota=quota
        if quota is not None
        else BudgetQuota(per_minute=30, per_hour=300, per_day=1500, min_spacing_ms=350),
        timeout_seconds=timeout_seconds,
        honor_etag=True,
        use_cookies=True,
        cookie_hosts=frozenset({"oda.com"}),
        contact=contact,
        allow_unauthorized_retry=True,
    )


class OdaProviderFactory:
    api_version: int = PROVIDER_API_VERSION
    descriptor: StoreDescriptor = ODA_DESCRIPTOR

    def __call__(self, ctx: ProviderContext, /) -> ProviderHandle:
        raw_base = ctx.config.get("base_url")
        base_url = (
            str(raw_base).strip()
            if isinstance(raw_base, str) and raw_base.strip()
            else DEFAULT_ODA_BASE_URL
        )
        session = OdaSession(ctx, base_url=base_url)
        category_mapper = OdaCategoryMapper()

        catalog = OdaCatalog(session, currency=ODA_DESCRIPTOR.currency, pack_units=ODA_PACK_UNITS)
        history = OdaHistory(session, currency=ODA_DESCRIPTOR.currency, pack_units=ODA_PACK_UNITS)
        cart = OdaCart(session, currency=ODA_DESCRIPTOR.currency)
        recipes = OdaRecipes(session)
        dinner_pages = OdaDinnerPages(session, catalog=catalog, cart=cart)
        slots = OdaSlots(session, currency=ODA_DESCRIPTOR.currency)
        amend = OdaAmend(session)

        async def _aclose() -> None:
            ctx.transport.set_on_unauthorized(None)

        return ProviderHandle(
            descriptor=ODA_DESCRIPTOR,
            category_mapper=category_mapper,
            pack_units=ODA_PACK_UNITS,
            image_hosts=ODA_DESCRIPTOR.image_hosts,
            link_hosts=ODA_DESCRIPTOR.link_hosts,
            catalog=catalog,
            history=history,
            cart=cart,
            recipes=recipes,
            dinner_pages=dinner_pages,
            slots=slots,
            amend=amend,
            _verify_auth_fn=session.verify_auth,
            _aclose_fn=_aclose,
        )


provider: Final[OdaProviderFactory] = OdaProviderFactory()

__all__ = [
    "DEFAULT_ODA_BASE_URL",
    "ODA_ALLOWED_MUTATIONS",
    "ODA_DESCRIPTOR",
    "ODA_FORBIDDEN_PATHS",
    "ODA_PACK_UNITS",
    "OdaAmend",
    "OdaCart",
    "OdaCatalog",
    "OdaCategoryMapper",
    "OdaDinnerPages",
    "OdaHistory",
    "OdaProviderFactory",
    "OdaRecipes",
    "OdaSession",
    "OdaSlots",
    "build_oda_transport_policy",
    "clear_session_cache",
    "provider",
]
