# SPDX-License-Identifier: Apache-2.0

"""Kassal.app EU-14 allergen and GTIN enricher provider entry point (Spec 04 §3.2)."""

from types import MappingProxyType
from typing import Final

from skafferi.identity.ids import StoreKey, StoreKind
from skafferi.providers.context import ProviderContext, ProviderHandle
from skafferi.providers.protocols import ProviderCapability, StoreDescriptor
from skafferi.providers.registry import PROVIDER_API_VERSION
from skafferi_kassal.enricher import (
    DEFAULT_KASSAL_BASE_URL,
    KASSAL_ALLERGEN_CODE_MAP,
    KASSAL_ALLERGEN_LEVEL_MAP,
    KassalCategoryMapper,
    KassalEnricher,
    build_kassal_transport_policy,
)

KASSAL_DESCRIPTOR: Final[StoreDescriptor] = StoreDescriptor(
    store_key=StoreKey("kassal"),
    kind=StoreKind.ENRICHER,
    display_name="Kassal.app",
    currency="NOK",
    country_code="NO",
    locale="nb",
    capabilities=frozenset({ProviderCapability.ENRICHER}),
    image_hosts=frozenset(),
    link_hosts=frozenset(),
    cart_url=None,
    allowed_mutations=(),
    forbidden_paths=(),
    pack_units=MappingProxyType({}),
)


class KassalProviderFactory:
    api_version: int = PROVIDER_API_VERSION
    descriptor: StoreDescriptor = KASSAL_DESCRIPTOR

    def __call__(self, ctx: ProviderContext, /) -> ProviderHandle:
        raw_base = ctx.config.get("base_url")
        base_url = (
            str(raw_base).strip()
            if isinstance(raw_base, str) and raw_base.strip()
            else DEFAULT_KASSAL_BASE_URL
        )
        enricher = KassalEnricher(ctx, base_url=base_url, currency=KASSAL_DESCRIPTOR.currency)
        return ProviderHandle(
            descriptor=KASSAL_DESCRIPTOR,
            category_mapper=KassalCategoryMapper(),
            pack_units=MappingProxyType({}),
            image_hosts=KASSAL_DESCRIPTOR.image_hosts,
            link_hosts=KASSAL_DESCRIPTOR.link_hosts,
            enricher=enricher,
            _verify_auth_fn=enricher.verify_auth,
        )


provider: Final[KassalProviderFactory] = KassalProviderFactory()

__all__ = [
    "DEFAULT_KASSAL_BASE_URL",
    "KASSAL_ALLERGEN_CODE_MAP",
    "KASSAL_ALLERGEN_LEVEL_MAP",
    "KASSAL_DESCRIPTOR",
    "KassalCategoryMapper",
    "KassalEnricher",
    "KassalProviderFactory",
    "build_kassal_transport_policy",
    "provider",
]
