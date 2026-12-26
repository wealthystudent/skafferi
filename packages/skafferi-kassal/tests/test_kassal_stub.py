# SPDX-License-Identifier: Apache-2.0

"""Comprehensive offline tests for skafferi-kassal enricher (Spec 04 §3.2)."""

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from skafferi.clock import FixedClock
from skafferi.identity.allergens import AllergenLevel, AllergenSource, Eu14Allergen
from skafferi.identity.gtin import Gtin
from skafferi.identity.ids import StoreKey, StoreKind
from skafferi.identity.money import Money
from skafferi.identity.quantity import Dimension
from skafferi.providers import (
    PROVIDER_API_VERSION,
    Enricher,
    ProviderAuthError,
    ProviderCapability,
    ProviderContext,
    ProviderFactory,
    ProviderTransientError,
    available,
    load,
)
from skafferi.transport import AuthFailedError, TransportClient
from skafferi_kassal import (
    KASSAL_ALLERGEN_CODE_MAP,
    KASSAL_DESCRIPTOR,
    KassalProviderFactory,
    build_kassal_transport_policy,
    provider,
)

_OSLO = ZoneInfo("Europe/Oslo")
_NOW = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)


class _DictSecrets:
    def __init__(self, data: dict[str, str]) -> None:
        self._data = data

    def get(self, name: str, /) -> str | None:
        return self._data.get(name)


def _public_dns(_host: str, _port: int) -> tuple[str, ...]:
    return ("93.184.216.34",)


def _make_kassal(
    handler: object,
    *,
    api_key: str | None = "kassal-test-key",
) -> tuple[object, TransportClient]:
    clock = FixedClock(_NOW)
    policy = build_kassal_transport_policy(contact="ops@example.invalid")
    transport = TransportClient(
        policy,
        clock,
        httpx_transport=httpx.MockTransport(handler),  # type: ignore[arg-type]
        dns_resolver=_public_dns,
        waf_state={},
    )
    secrets = {"kassal_api_key": api_key} if api_key is not None else {}
    ctx = ProviderContext(
        store_key=StoreKey("kassal"),
        transport=transport,
        clock=clock,
        timezone=_OSLO,
        secrets=_DictSecrets(secrets),
        config={},
        household_currency="NOK",
    )
    return provider(ctx), transport


def test_kassal_entry_point_descriptor_and_all_eu14_codes_mapped() -> None:
    assert "kassal" in available()
    factory = load("kassal")
    assert factory is provider
    assert isinstance(factory, KassalProviderFactory)
    assert isinstance(factory, ProviderFactory)
    assert factory.api_version == PROVIDER_API_VERSION
    assert factory.descriptor == KASSAL_DESCRIPTOR
    assert factory.descriptor.store_key == StoreKey("kassal")
    assert factory.descriptor.kind is StoreKind.ENRICHER
    assert factory.descriptor.capabilities == frozenset({ProviderCapability.ENRICHER})

    mapped_codes = set(KASSAL_ALLERGEN_CODE_MAP.values())
    assert mapped_codes == set(Eu14Allergen)

    policy = build_kassal_transport_policy()
    assert policy.allowed_hosts == frozenset({"kassal.app"})
    assert policy.allowed_mutations == ()
    assert policy.allow_unauthorized_retry is False
    assert policy.use_cookies is False
    assert policy.quota.per_minute == 20
    assert policy.quota.per_hour == 120
    assert policy.quota.per_day == 500


@pytest.mark.asyncio
async def test_lookup_by_gtin_conservative_merge_offers_and_restricted_guard() -> None:
    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert req.headers["authorization"] == "Bearer kassal-test-key"
        assert req.headers["user-agent"].startswith("skafferi-bot/")
        if req.url.path == "/api/v1/products/ean/7038010000126":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "ean": "7038010000126",
                        "products": [
                            {
                                "name": "Tine Lettmelk 1%",
                                "brand": "Tine",
                                "weight": 1000,
                                "weight_unit": "ml",
                                "current_price": 22.9,
                                "store": {"code": "MENY_NO"},
                                "updated_at": "2026-11-09T14:00:00Z",
                                "allergens": [
                                    {"code": "MELK", "contains": "YES"},
                                    {"code": "GLUTEN", "contains": "NO"},
                                    {"code": "NØTTER", "contains": "NO"},
                                    {"code": "PEANØTTER", "contains": "UNKNOWN"},
                                ],
                            },
                            {
                                "name": "Tine Lettmelk 1%",
                                "brand": "Tine",
                                "current_price": 19.9,
                                "store": {"code": "KIWI"},
                                "updated_at": "2026-11-10T08:00:00Z",
                                "allergens": [
                                    {"code": "MELK", "contains": "NO"},  # weaker -> must NOT win!
                                    {
                                        "code": "NØTTER",
                                        "contains": "MAY_CONTAIN",
                                    },  # stronger -> wins!
                                    {"code": "GLUTEN", "contains": "NO"},
                                ],
                            },
                        ],
                    }
                },
            )
        if req.url.path == "/api/v1/products/ean/7038010000133":
            return httpx.Response(404, json={"message": "not found"})
        if req.url.path == "/api/v1/products/ean/7038010000140":
            return httpx.Response(502, content=b"bad gateway")
        raise AssertionError(req.url)

    handle, transport = _make_kassal(handler)
    async with transport:
        assert isinstance(handle.enricher, Enricher)  # type: ignore[attr-defined]

        # Restricted-circulation GTIN (EAN-13 prefix 20) returns None with ZERO network traffic!
        restricted = Gtin("2012345678903")
        assert restricted.is_restricted_circulation is True
        assert await handle.enricher.lookup_by_gtin(restricted) is None  # type: ignore[attr-defined]
        assert calls == 0

        # Valid GTIN lookup merges conservatively and emits store offers.
        valid = Gtin("7038010000126")
        product = await handle.enricher.lookup_by_gtin(valid)  # type: ignore[attr-defined]
        assert product is not None
        assert product.gtin == valid
        assert product.quantity is not None
        assert product.quantity.dimension is Dimension.VOLUME
        assert product.quantity.amount_milli == 1_000_000

        by_code = {c.eu14_code: (c.level, c.source) for c in product.allergens}
        assert by_code == {
            Eu14Allergen.GLUTEN: (AllergenLevel.FREE, AllergenSource.KASSAL),
            Eu14Allergen.MILK: (AllergenLevel.CONTAINS, AllergenSource.KASSAL),
            Eu14Allergen.TREE_NUTS: (AllergenLevel.MAY_CONTAIN, AllergenSource.KASSAL),
        }
        assert Eu14Allergen.PEANUTS not in by_code  # UNKNOWN -> omitted!

        assert [(o.location_ref, o.price, o.observed_on) for o in product.offers] == [
            ("kassal:kiwi", Money(1990, "NOK"), date(2026, 11, 10)),
            ("kassal:meny_no", Money(2290, "NOK"), date(2026, 11, 9)),
        ]

        assert await handle.enricher.lookup_by_gtin(Gtin("7038010000133")) is None  # type: ignore[attr-defined]
        with pytest.raises(ProviderTransientError):
            await handle.enricher.lookup_by_gtin(Gtin("7038010000140"))  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_search_by_name_never_emits_free_claims_and_auth_hard_stops() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/v1/products" and req.url.params.get("search") == "melk":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "ean": "7038010000126",
                            "name": "Tine Lettmelk",
                            "brand": "Tine",
                            "current_price": 21.0,
                            "store": {"code": "KIWI"},
                            "allergens": [
                                {"code": "MELK", "contains": "YES"},
                                {"code": "GLUTEN", "contains": "NO"},
                            ],
                        },
                        {
                            "ean": "2012345678903",  # restricted -> skipped
                            "name": "Løs melk",
                            "allergens": [],
                        },
                    ]
                },
            )
        if req.url.path == "/api/v1/products" and req.url.params.get("size") == "1":
            return httpx.Response(200, json={"data": []})
        return httpx.Response(401, json={"message": "Unauthorized"})

    handle, transport = _make_kassal(handler)
    async with transport:
        assert await handle.verify_auth() is True  # type: ignore[attr-defined]
        results = await handle.enricher.search_by_name("melk", limit=5)  # type: ignore[attr-defined]
        assert len(results) == 1
        assert all(c.level is not AllergenLevel.FREE for c in results[0].allergens)
        assert [c.eu14_code for c in results[0].allergens] == [Eu14Allergen.MILK]

    # Missing key blocks calls with ProviderAuthError and verify_auth returns False.
    handle_no_key, transport_no_key = _make_kassal(handler, api_key=None)
    async with transport_no_key:
        assert await handle_no_key.verify_auth() is False  # type: ignore[attr-defined]
        with pytest.raises(ProviderAuthError):
            await handle_no_key.enricher.lookup_by_gtin(Gtin("7038010000126"))  # type: ignore[attr-defined]

    # 401 fails closed with zero retries (AuthFailedError).
    handle_401, transport_401 = _make_kassal(lambda _r: httpx.Response(401))
    async with transport_401:
        assert await handle_401.verify_auth() is False  # type: ignore[attr-defined]
        with pytest.raises(AuthFailedError):
            await handle_401.enricher.lookup_by_gtin(Gtin("7038010000126"))  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_constituent_negative_never_certifies_category_wide_free() -> None:
    """Finding 1: mandler=NO / hvete=NO must NOT emit TREE_NUTS=FREE or GLUTEN=FREE."""

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/v1/products/ean/7038010000126":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "ean": "7038010000126",
                        "products": [
                            {
                                "name": "Blandet nøttepose",
                                "allergens": [
                                    {"code": "MANDLER", "contains": "NO"},
                                    {"code": "HVETE", "contains": "NO"},
                                ],
                            }
                        ],
                    }
                },
            )
        if req.url.path == "/api/v1/products/ean/7038010000133":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "ean": "7038010000133",
                        "products": [
                            {
                                "name": "Mandelkake",
                                "allergens": [
                                    {"code": "NØTTER", "contains": "NO"},
                                    {"code": "MANDLER", "contains": "YES"},
                                    {"code": "RUG", "contains": "MAY_CONTAIN"},
                                ],
                            }
                        ],
                    }
                },
            )
        raise AssertionError(req.url)

    handle, transport = _make_kassal(handler)
    async with transport:
        # Negative constituent claims alone emit ZERO claims (category stays UNKNOWN -> ASK).
        p1 = await handle.enricher.lookup_by_gtin(Gtin("7038010000126"))  # type: ignore[attr-defined]
        assert p1 is not None
        assert p1.allergens == ()

        # Positive / may_contain constituent claims elevate risk even over category-wide NO.
        p2 = await handle.enricher.lookup_by_gtin(Gtin("7038010000133"))  # type: ignore[attr-defined]
        assert p2 is not None
        by_code = {c.eu14_code: c.level for c in p2.allergens}
        assert by_code == {
            Eu14Allergen.GLUTEN: AllergenLevel.MAY_CONTAIN,
            Eu14Allergen.TREE_NUTS: AllergenLevel.CONTAINS,
        }


@pytest.mark.asyncio
async def test_unmapped_non_no_code_drops_free_and_top_level_shape_supported() -> None:
    """Opus C1 & M6: unmapped non-NO code drops FREE; top-level allergens & price dict parsed."""

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/v1/products/ean/7038010000126":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "ean": "7038010000126",
                        "allergens": [
                            {"code": "GLUTEN", "contains": "NO"},
                            {"code": "QUEENSLANDNOTTER", "contains": "YES"},
                        ],
                        "products": [
                            {
                                "name": "Eksotisk blanding",
                                "current_price": {"price": 49.5, "date": "2026-11-09T10:00:00Z"},
                                "store": {"code": "MENY"},
                            }
                        ],
                    }
                },
            )
        raise AssertionError(req.url)

    handle, transport = _make_kassal(handler)
    async with transport:
        prod = await handle.enricher.lookup_by_gtin(Gtin("7038010000126"))  # type: ignore[attr-defined]
        assert prod is not None
        assert prod.allergens == ()  # FREE dropped because unmapped code had YES!
        assert [(o.location_ref, o.price, o.observed_on) for o in prod.offers] == [
            ("kassal:meny", Money(4950, "NOK"), date(2026, 11, 9))
        ]
