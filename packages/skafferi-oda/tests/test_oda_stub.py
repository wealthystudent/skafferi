# SPDX-License-Identifier: Apache-2.0

"""Comprehensive offline tests for skafferi-oda provider (Spec 00 §2, Spec 04 §3.1)."""

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx
import pytest

from skafferi.clock import FixedClock
from skafferi.identity.ids import StoreKey, StoreKind
from skafferi.identity.money import Money
from skafferi.identity.purchases import PurchaseStatus
from skafferi.identity.quantity import Dimension
from skafferi.identity.taxonomy import CategoryMapper, Dept, RawCategoryContext, Storage
from skafferi.providers import (
    PROVIDER_API_VERSION,
    Amend,
    Cart,
    CartLineTarget,
    Catalog,
    DinnerPages,
    History,
    ProviderAuthError,
    ProviderCapabilityUnavailable,
    ProviderCartDriftError,
    ProviderContext,
    ProviderFactory,
    ProviderTransientError,
    Recipes,
    Slots,
    available,
    load,
)
from skafferi.transport import (
    AuthFailedError,
    ForbiddenPathError,
    TransportClient,
    TransportNetworkError,
    WafChallengeError,
    check_request_allowed,
)
from skafferi.transport.policy import BudgetQuota
from skafferi_oda import (
    ODA_ALLOWED_MUTATIONS,
    ODA_DESCRIPTOR,
    ODA_FORBIDDEN_PATHS,
    OdaCategoryMapper,
    OdaProviderFactory,
    build_oda_transport_policy,
    clear_session_cache,
    provider,
)
from skafferi_oda.categories import select_primary_category
from skafferi_oda.parsing import (
    cap_dinner_description,
    normal_dinner_text,
    parse_delivery_date,
    parse_order_cutoff,
)

_OSLO = ZoneInfo("Europe/Oslo")
_NOW = datetime(2026, 9, 18, 10, 0, tzinfo=UTC)


class _DictSecrets:
    def __init__(self, data: dict[str, str]) -> None:
        self._data = data

    def get(self, name: str, /) -> str | None:
        return self._data.get(name)


def _public_dns(_host: str, _port: int) -> tuple[str, ...]:
    return ("93.184.216.34",)


def _make_oda_handle(
    handler: object,
    *,
    secrets: dict[str, str] | None = None,
    clock: FixedClock | None = None,
    config: dict[str, object] | None = None,
    contact: str = "ops@example.invalid",
    waf_state: dict[str, datetime] | None = None,
) -> tuple[object, TransportClient]:
    clk = clock if clock is not None else FixedClock(_NOW)
    policy = build_oda_transport_policy(
        contact=contact,
        quota=BudgetQuota(per_minute=60, per_hour=600, per_day=3000, min_spacing_ms=0),
    )
    transport = TransportClient(
        policy,
        clk,
        httpx_transport=httpx.MockTransport(handler),  # type: ignore[arg-type]
        dns_resolver=_public_dns,
        waf_state={} if waf_state is None else waf_state,
    )
    sec = (
        {"oda_email": "family@example.invalid", "oda_password": "secret-password"}
        if secrets is None
        else secrets
    )
    ctx = ProviderContext(
        store_key=StoreKey("oda"),
        transport=transport,
        clock=clk,
        timezone=_OSLO,
        secrets=_DictSecrets(sec),
        config={} if config is None else config,
        household_currency="NOK",
    )
    return provider(ctx), transport


@pytest.fixture(autouse=True)
def _reset_oda_sessions() -> None:
    clear_session_cache()


# ---------------------------------------------------------------------------
# 1. Entry point, descriptor, allowlist-first & denylist
# ---------------------------------------------------------------------------


def test_oda_entry_point_and_policy_routes() -> None:
    assert "oda" in available()
    factory = load("oda")
    assert factory is provider
    assert isinstance(factory, OdaProviderFactory)
    assert isinstance(factory, ProviderFactory)
    assert factory.api_version == PROVIDER_API_VERSION
    assert factory.descriptor == ODA_DESCRIPTOR
    assert factory.descriptor.store_key == StoreKey("oda")
    assert factory.descriptor.kind is StoreKind.CART_STORE
    assert factory.descriptor.pack_units["kartong"] == (Dimension.COUNT, 1_000)

    policy = build_oda_transport_policy()
    assert policy.allowed_hosts == frozenset({"oda.com", "images.oda.com"})
    assert policy.cookie_hosts == frozenset({"oda.com"})
    assert policy.allowed_mutations == ODA_ALLOWED_MUTATIONS
    assert policy.forbidden_paths == ODA_FORBIDDEN_PATHS

    check_request_allowed("GET", "https://oda.com/api/v1/orders/", policy, dns_resolver=_public_dns)
    for bad in (
        ("POST", "https://oda.com/api/v1/orders/"),
        ("POST", "https://oda.com/api/v1/checkout/"),
        ("POST", "https://oda.com/api/v1/cart/clear/"),
        ("POST", "https://oda.com/api/v1/orders/123/add/"),
        ("POST", "https://oda.com/api/v1/payment/"),
    ):
        with pytest.raises(ForbiddenPathError):
            check_request_allowed(bad[0], bad[1], policy, dns_resolver=_public_dns)


# ---------------------------------------------------------------------------
# 2. Categories & explicit storage override
# ---------------------------------------------------------------------------


def test_oda_category_mapper_and_primary_selection() -> None:
    mapper = OdaCategoryMapper()
    assert isinstance(mapper, CategoryMapper)

    frozen_fish = mapper.map_category(
        RawCategoryContext(
            store_key="oda",
            category_path=("Økologisk hos Oda", "Fisk og sjømat", "Laks"),
            classifiers=frozenset({"frysevare"}),
            name="Frossen laksefilet",
        )
    )
    assert frozen_fish.dept is Dept.FISH
    assert frozen_fish.storage is Storage.FROZEN
    assert frozen_fish.storage_confidence == "explicit"

    chilled_leaf = mapper.map_category(
        RawCategoryContext(
            store_key="oda",
            category_path=("Frokost og pålegg", "Pålegg"),
            classifiers=frozenset(),
            name="Kokt skinke",
        )
    )
    assert chilled_leaf.dept is Dept.DRY_GOODS
    assert chilled_leaf.storage is Storage.CHILLED
    assert chilled_leaf.storage_confidence == "inferred_from_dept"

    unknown = mapper.map_category(
        RawCategoryContext(
            store_key="oda",
            category_path=(),
            classifiers=frozenset(),
            name="Ukjent",
        )
    )
    assert unknown.dept is Dept.OTHER
    assert unknown.storage is Storage.AMBIENT
    assert unknown.primary_leaf_key == "0"

    selected = select_primary_category(
        [
            {"id": 99, "name": "Øko fisk", "parents": [{"name": "Økologisk hos Oda"}]},
            {"id": 42, "name": "Laks", "parents": [{"name": "Fisk og sjømat"}, {"name": "Fersk"}]},
        ]
    )
    assert selected.leaf_key == "42"
    assert selected.category_path == ("Fisk og sjømat", "Fersk", "Laks")
    assert select_primary_category([]).leaf_key == "0"


# ---------------------------------------------------------------------------
# 3. Configured guard, Django login, proactive session, 403 retry, WAF stop
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_configured_guard_blocks_all_endpoints_without_network() -> None:
    called = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal called
        called += 1
        return httpx.Response(200, json={})

    handle, transport = _make_oda_handle(handler, secrets={})
    async with transport:
        assert await handle.verify_auth() is False  # type: ignore[attr-defined]
        with pytest.raises(ProviderAuthError):
            await handle.catalog.get_product("10001")  # type: ignore[attr-defined]
        with pytest.raises(ProviderAuthError):
            await handle.recipes.get_recipe("101")  # type: ignore[attr-defined]
        with pytest.raises(ProviderAuthError):
            await handle.cart.read_cart()  # type: ignore[attr-defined]
    assert called == 0


@pytest.mark.asyncio
async def test_proactive_login_honest_ua_and_session_cache() -> None:
    log: list[tuple[str, str, dict[str, str]]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        hdrs = {k.lower(): v for k, v in req.headers.items()}
        log.append((req.method, req.url.path, hdrs))
        assert hdrs["user-agent"].startswith("skafferi-bot/")
        assert "Chrome/" not in hdrs["user-agent"]

        if req.url.path == "/no/user/login/":
            return httpx.Response(
                200,
                content=b"<html>login</html>",
                headers={"Set-Cookie": "csrftoken=csrf-1; Path=/"},
            )
        if req.url.path == "/api/v1/user/login/":
            assert hdrs["x-csrftoken"] == "csrf-1"
            assert hdrs["referer"] == "https://oda.com/no/user/login/"
            body = json.loads(req.content)
            assert body == {"username": "family@example.invalid", "password": "secret-password"}
            return httpx.Response(
                200,
                json={"ok": True},
                headers=[
                    ("Set-Cookie", "sessionid=sess-1; Domain=.oda.com; Path=/"),
                    ("Set-Cookie", "csrftoken=csrf-2; Domain=.oda.com; Path=/"),
                ],
            )
        if req.url.path == "/api/v1/cart/":
            assert "sessionid=sess-1" in hdrs.get("cookie", "")
            return httpx.Response(200, json={"items": [], "groups": [], "currency": "NOK"})
        if req.url.path == "/api/v1/orders/":
            assert "sessionid=sess-1" in hdrs.get("cookie", "")
            return httpx.Response(200, json={"results": [], "has_more": False})
        raise AssertionError(f"Unexpected request: {req.method} {req.url}")

    # First handle proactively logs in BEFORE hitting /api/v1/cart/ (anonymous HTTP 200 trap).
    handle1, transport1 = _make_oda_handle(handler)
    async with transport1:
        assert isinstance(handle1.catalog, Catalog)  # type: ignore[attr-defined]
        assert isinstance(handle1.history, History)  # type: ignore[attr-defined]
        assert isinstance(handle1.cart, Cart)  # type: ignore[attr-defined]
        assert isinstance(handle1.recipes, Recipes)  # type: ignore[attr-defined]
        assert isinstance(handle1.dinner_pages, DinnerPages)  # type: ignore[attr-defined]
        assert isinstance(handle1.slots, Slots)  # type: ignore[attr-defined]
        assert isinstance(handle1.amend, Amend)  # type: ignore[attr-defined]

        cart = await handle1.cart.read_cart()  # type: ignore[attr-defined]
        assert cart.lines == ()
        assert [p for _, p, _ in log] == [
            "/no/user/login/",
            "/api/v1/user/login/",
            "/api/v1/cart/",
        ]
        assert await handle1.verify_auth() is True  # type: ignore[attr-defined]

    # Second handle reuses in-memory session cache and verifies it via /api/v1/orders/
    # (never trusting anonymous-200 endpoints without confirming server-side auth).
    log.clear()
    handle2, transport2 = _make_oda_handle(handler)
    async with transport2:
        cart2 = await handle2.cart.read_cart()  # type: ignore[attr-defined]
        assert cart2.lines == ()
        assert [p for _, p, _ in log] == ["/api/v1/orders/", "/api/v1/cart/"]


@pytest.mark.asyncio
async def test_plain_django_403_refreshes_csrf_while_waf_trips_hard_stop() -> None:
    post_attempts = 0

    def csrf_handler(req: httpx.Request) -> httpx.Response:
        nonlocal post_attempts
        hdrs = {k.lower(): v for k, v in req.headers.items()}
        if req.url.path == "/no/user/login/":
            return httpx.Response(
                200,
                content=b"ok",
                headers={"Set-Cookie": f"csrftoken=csrf-{post_attempts + 1}; Path=/"},
            )
        if req.url.path == "/api/v1/user/login/":
            return httpx.Response(
                200,
                json={"ok": True},
                headers=[
                    ("Set-Cookie", f"sessionid=sess-{post_attempts + 1}; Path=/"),
                    ("Set-Cookie", f"csrftoken=csrf-{post_attempts + 1}; Path=/"),
                ],
            )
        if req.url.path == "/api/v1/slot-picker/info/":
            post_attempts += 1
            if post_attempts == 1:
                assert hdrs["x-csrftoken"] == "csrf-1"
                return httpx.Response(403, content=b"CSRF verification failed")
            assert hdrs["x-csrftoken"] == "csrf-2"
            return httpx.Response(200, json={"ok": True})
        raise AssertionError(f"Unexpected {req.url}")

    handle, transport = _make_oda_handle(csrf_handler)
    async with transport:
        res = await handle.slots.reserve_slot(  # type: ignore[attr-defined]
            slot_ref="701", address_ref="801", unattended=True
        )
        assert res.slot_ref == "701"
        assert post_attempts == 2

    # WAF challenge must immediately trip 6h breaker without invoking login retry.
    waf_calls = 0

    def waf_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal waf_calls
        waf_calls += 1
        return httpx.Response(
            403,
            headers={"cf-mitigated": "challenge"},
            content=b"<html>__cf_chl_</html>",
        )

    waf_state: dict[str, datetime] = {}
    handle_waf, transport_waf = _make_oda_handle(waf_handler, waf_state=waf_state)
    async with transport_waf:
        with pytest.raises(WafChallengeError):
            await handle_waf.catalog.get_product("10001")  # type: ignore[attr-defined]
    assert waf_calls == 1


@pytest.mark.asyncio
async def test_failed_login_returns_false_on_verify_auth() -> None:
    def bad_auth(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/v1/orders/":
            return httpx.Response(401, json={"errors": ["Login required"]})
        if req.url.path == "/no/user/login/":
            return httpx.Response(200, headers={"Set-Cookie": "csrftoken=c1; Path=/"})
        if req.url.path == "/api/v1/user/login/":
            return httpx.Response(401, json={"error": "bad password"})
        raise AssertionError(req.url)

    handle, transport = _make_oda_handle(bad_auth)
    async with transport:
        assert await handle.verify_auth() is False  # type: ignore[attr-defined]
        with pytest.raises(AuthFailedError):
            await handle.history.list_purchases()  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# 4. Catalog: availability, frozen, GTIN, dual search + word fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_catalog_product_dual_search_fallback_and_transient_error() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/v1/products/101/":
            return httpx.Response(
                200,
                json={
                    "id": 101,
                    "full_name": "Tine Økologisk Lettmelk 1 l",
                    "name": "Lettmelk",
                    "brand": {"name": "Tine"},
                    "gtin": "7038010000123",  # bad check digit -> dropped
                    "gross_price": "24.90",
                    "availability": {"is_available": False, "code": "not_for_sale"},
                    "client_classifiers": [{"name": "Frysevare"}],
                    "categories": [
                        {"id": 10, "name": "Øko", "parents": [{"name": "Økologisk hos Oda"}]},
                        {"id": 20, "name": "Lettmelk", "parents": [{"name": "Meieri, ost og egg"}]},
                    ],
                    "alternative_products": [
                        {
                            "id": 102,
                            "full_name": "Q Lettmelk 1 l",
                            "gross_price": "22.50",
                            "availability": {"is_available": True},
                        }
                    ],
                },
            )
        if req.url.path == "/api/v1/products/404/":
            return httpx.Response(404, json={"detail": "Not found"})
        if req.url.path == "/api/v1/products/500/":
            return httpx.Response(503, content=b"maintenance")
        if req.url.path == "/api/v1/search/mixed/":
            q = req.url.params.get("q", "")
            if q == "sennep":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "type": "product",
                                "attributes": {
                                    "id": 201,
                                    "full_name": "Bergbys Sennep 250 g",
                                    "gross_price": "32.00",
                                    "availability": {"is_available": True},
                                },
                            }
                        ]
                    },
                )
            if q == "fullkorn":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "type": "product",
                                "attributes": {
                                    "id": 302,
                                    "full_name": "Fullkorn Pizza Bunn 400 g",
                                    "gross_price": "45.00",
                                    "availability": {"is_available": True},
                                },
                            }
                        ]
                    },
                )
            return httpx.Response(200, json={"items": []})
        if req.url.path == "/api/v1/search/":
            q = req.url.params.get("q", "")
            if q == "sennep":
                return httpx.Response(
                    200,
                    json={
                        "products": [
                            {
                                "id": 201,
                                "full_name": "Bergbys Sennep 250 g",
                                "gross_price": "32.00",
                            },
                            {"id": 202, "full_name": "Idun Sennep 250 g", "gross_price": "28.00"},
                        ]
                    },
                )
            if q == "pizza":
                return httpx.Response(
                    200,
                    json={
                        "products": [
                            {
                                "id": 301,
                                "full_name": "Pizza Grandiosa 585 g",
                                "gross_price": "69.00",
                            }
                        ]
                    },
                )
            return httpx.Response(200, json={"products": []})
        raise AssertionError(req.url)

    handle, transport = _make_oda_handle(handler)
    async with transport:
        prod = await handle.catalog.get_product("101")  # type: ignore[attr-defined]
        assert prod is not None
        assert prod.available is False
        assert "frysevare" in prod.classifiers
        assert prod.is_organic is True
        assert prod.gtin is None  # invalid check digit dropped, never stored
        assert prod.unit_price == Money(2490, "NOK")
        assert prod.category_path == ("Meieri, ost og egg", "Lettmelk")
        assert prod.alternative_refs == ("102",)

        assert await handle.catalog.get_product("404") is None  # type: ignore[attr-defined]
        with pytest.raises(ProviderTransientError):
            await handle.catalog.get_product("500")  # type: ignore[attr-defined]

        alts = await handle.catalog.get_alternatives("101")  # type: ignore[attr-defined]
        assert [a.ref for a in alts] == ["102"]

        # Dual search merges /search/mixed/ first and deduplicates 201.
        hits = await handle.catalog.search_products("sennep", limit=5)  # type: ignore[attr-defined]
        assert [h.ref for h in hits] == ["201", "202"]

        # Multi-word zero-hit fallback searches words >= 4 chars and ranks 2-word match first.
        fb = await handle.catalog.search_products("fullkorn pizza", limit=5)  # type: ignore[attr-defined]
        assert [h.ref for h in fb] == ["302", "301"]


# ---------------------------------------------------------------------------
# 5. Cart: flattening, reductions-before-increases, grouped excess cleanup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cart_absolute_deltas_reductions_first_and_grouped_cleanup() -> None:
    posted_batches: list[list[dict[str, object]]] = []
    # Simulated server state: loose {10: 2}, recipe 500 {20: 2}, shop category ignored.
    loose: dict[int, int] = {10: 2}
    recipe_500: dict[int, int] = {20: 2}
    recipe_stuck_once = True

    def cart_payload() -> dict[str, object]:
        return {
            "currency": "NOK",
            "delivery_fee": "kr 49",
            "items": [
                {
                    "product": {"id": pid, "full_name": f"P{pid}", "gross_price": "20.00"},
                    "quantity": qty,
                }
                for pid, qty in sorted(loose.items())
                if qty > 0
            ],
            "groups": [
                {
                    "group_type": "categories",
                    "title": "Kylling og kjøtt",  # no id -> shop category, MUST be ignored
                    "items": [],
                },
                {
                    "id": 500,
                    "group_type": "recipes",
                    "title": "Laks i form",
                    "portions": 4,
                    "items": [
                        {
                            "product": {"id": pid, "full_name": f"P{pid}", "gross_price": "50.00"},
                            "quantity": qty,
                        }
                        for pid, qty in sorted(recipe_500.items())
                        if qty > 0
                    ],
                },
            ],
        }

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal recipe_stuck_once
        if req.url.path == "/no/user/login/":
            return httpx.Response(200, headers={"Set-Cookie": "csrftoken=c1; Path=/"})
        if req.url.path == "/api/v1/user/login/":
            return httpx.Response(200, json={}, headers={"Set-Cookie": "sessionid=s1; Path=/"})
        if req.method == "GET" and req.url.path == "/api/v1/cart/":
            assert req.url.params.get("group_by") == "recipes"
            return httpx.Response(200, json=cart_payload())
        if req.method == "POST" and req.url.path == "/api/v1/cart/items/":
            items = json.loads(req.content)["items"]
            posted_batches.append(items)
            for it in items:
                if it.get("delete") and it.get("recipe_id") == 500:
                    # Simulate Oda occasionally leaving recipe behind on delete
                    continue
                pid = int(it["product_id"])
                delta = int(it["quantity"])
                if it.get("from_recipe_id") == 500:
                    if delta < 0 and recipe_stuck_once:
                        # Simulate first reduction leaving 1 unit stuck -> triggers cleanup pass
                        recipe_stuck_once = False
                        recipe_500[pid] = max(0, recipe_500.get(pid, 0) + delta + 1)
                    else:
                        recipe_500[pid] = max(0, recipe_500.get(pid, 0) + delta)
                else:
                    loose[pid] = max(0, loose.get(pid, 0) + delta)
            # Write response omits group_by=recipes (shop category shape).
            return httpx.Response(200, json={"items": [], "groups": []})
        raise AssertionError(f"Unexpected {req.method} {req.url}")

    handle, transport = _make_oda_handle(handler)
    async with transport:
        # Batch: reduce recipe item 20 (2 -> 0), increase loose 10 (2 -> 3), add loose 30.
        result = await handle.cart.set_lines(  # type: ignore[attr-defined]
            [
                CartLineTarget(ref="10", target_quantity_milli=3000),
                CartLineTarget(
                    ref="20",
                    target_quantity_milli=0,
                    from_recipe_ref="500",
                    from_recipe_portions=Decimal("4"),
                ),
                CartLineTarget(ref="30", target_quantity_milli=1000),
            ]
        )
        # Batch 0 = reductions, Batch 1 = grouped_excess cleanup (verified BEFORE increases!),
        # Batch 2 = increases.
        assert len(posted_batches) == 3
        assert posted_batches[0] == [
            {"product_id": 20, "quantity": -2, "from_recipe_id": 500, "from_recipe_portions": 4}
        ]
        assert posted_batches[1] == [
            {"product_id": 20, "quantity": -1, "from_recipe_id": 500, "from_recipe_portions": 4}
        ]
        assert posted_batches[2] == [
            {"product_id": 10, "quantity": 1},
            {"product_id": 30, "quantity": 1},
        ]
        assert {ln.ref: ln.quantity_milli for ln in result.lines} == {"10": 3000, "30": 1000}
        assert result.groups == ()
        assert result.delivery_fee == Money(4900, "NOK")

        # Whole recipe removal fallback when delete=True leaves items behind
        recipe_500[20] = 2
        posted_batches.clear()
        after_rm = await handle.cart.remove_recipe_group("500")  # type: ignore[attr-defined]
        assert after_rm.groups == ()
        assert posted_batches[0] == [{"recipe_id": 500, "quantity": -1, "delete": True}]
        assert posted_batches[1] == [
            {"product_id": 20, "quantity": -2, "from_recipe_id": 500, "from_recipe_portions": 4}
        ]


# ---------------------------------------------------------------------------
# 6. Recipes, DinnerPages (cookies stripped on images.oda.com), Slots, History, Amend
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_recipes_slots_history_amend_and_dinner_pages() -> None:
    pages_db: dict[int, dict[str, object]] = {}
    next_page_id = 10
    image_req_headers: list[dict[str, str]] = []
    slot_req_headers: list[dict[str, str]] = []
    amend_payloads: list[dict[str, object]] = []
    cart_items_state: dict[tuple[int, int | None], int] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal next_page_id
        hdrs = {k.lower(): v for k, v in req.headers.items()}
        if req.url.host == "images.oda.com":
            image_req_headers.append(hdrs)
            return httpx.Response(
                200, content=b"\xff\xd8\xff\xe0jpeg", headers={"Content-Type": "image/jpeg"}
            )

        if req.url.path == "/no/user/login/":
            return httpx.Response(
                200, headers={"Set-Cookie": "csrftoken=c1; Domain=.oda.com; Path=/"}
            )
        if req.url.path == "/api/v1/user/login/":
            return httpx.Response(
                200, json={}, headers={"Set-Cookie": "sessionid=s1; Domain=.oda.com; Path=/"}
            )

        # Recipes
        if req.url.path == "/api/v1/recipes/5036/":
            return httpx.Response(
                200,
                json={
                    "id": 5036,
                    "title": "Fiskesuppe",
                    "front_url": "/no/recipes/5036-fiskesuppe/",
                    "provider_name": "Oda",
                    "cooking_duration_iso8601": "P0DT00H25M00S",
                    "default_num_portions": 4,
                    "instructions": {
                        "instructions": [
                            {"ordering": 2, "text": "Server."},
                            {"ordering": 1, "text": "Kok opp."},
                        ],
                        "tips": ["Bruk fersk dill."],
                    },
                    "ingredients_display_list": [
                        {
                            "id": 1,
                            "title": "Laks",
                            "display_quantity": "400",
                            "display_unit": "g",
                            "group": "Hoved",
                        }
                    ],
                    "ingredients": [
                        {
                            "id": 1,
                            "product": {"id": 100, "full_name": "Laks 400 g"},
                            "portion_quantity": 0,
                            "is_basic": False,
                        },
                        {
                            "id": 2,
                            "product": {"id": 101, "full_name": "Salt"},
                            "portion_quantity": 0,
                            "is_basic": True,
                        },
                    ],
                },
            )
        if req.url.path == "/api/v1/recipes/9999/":
            return httpx.Response(404, json={"detail": "gone"})

        # Slots
        if req.url.path == "/api/v1/slot-picker/slots/":
            return httpx.Response(
                200,
                json={
                    "currency": "NOK",
                    "unattended_available": True,
                    "cart_info": {"is_unattended_delivery": True},
                    "delivery_addresses": [
                        {"id": 11, "is_primary": False, "is_delivery_available": False},
                        {"id": 22, "is_primary": False, "is_delivery_available": True},
                        {"id": 33, "is_primary": True, "is_delivery_available": True},
                    ],
                    "delivery_slots": [
                        {
                            "id": 701,
                            "open_datetime": "2026-09-19T06:00:00Z",
                            "close_datetime": "2026-09-19T09:00:00Z",
                            "cutoff_time": "2026-09-18T18:00:00Z",
                            "price": "Gratis",
                            "is_full": False,
                            "is_unavailable": False,
                            "is_cheapest": True,
                            "is_selected": False,
                        }
                    ],
                },
            )
        if req.url.path == "/api/v1/slot-picker/info/":
            slot_req_headers.append(hdrs)
            assert "x-requested-case" not in hdrs
            body = json.loads(req.content)
            assert body == {
                "deliverySlotId": 701,
                "deliveryAddressId": 33,
                "isUnattendedDelivery": True,
                "inModal": True,
            }
            return httpx.Response(200, json={"ok": True})

        # Orders & Amend
        if req.url.path == "/api/v1/orders/":
            return httpx.Response(
                200,
                json={
                    "has_more": False,
                    "results": [
                        {
                            "name": "September",
                            "orders": [
                                {
                                    "order_number": "ORD-1",
                                    "gross_amount": "450.00",
                                    "currency": "NOK",
                                    "delivery": {"delivery_time": "i dag, 13:00 - 18:00"},
                                    "status": {"title": "Bestillingsbekreftelse"},
                                }
                            ],
                        }
                    ],
                },
            )
        if req.url.path == "/api/v1/orders/ORD-1/":
            return httpx.Response(
                200,
                json={
                    "summary": {
                        "gross_amount": "450.00",
                        "currency": "NOK",
                        "status": {
                            "title": "Bestillingsbekreftelse",
                            "remove_from_order_cutoff_text": (
                                "Du kan fjerne varer før i dag kl. 20:00."
                            ),
                        },
                    },
                    "options": {"can_remove_from_order": True},
                    "info": [
                        {"key": "delivery-time", "content": ["fredag 18. september 13:00 - 18:00"]}
                    ],
                    "extra_lines": [{"description": "Levering", "gross_amount": "29.00"}],
                    "recipes": [{"id": 5036, "title": "Fiskesuppe", "provider_name": "Oda"}],
                    "items": {
                        "item_groups": [
                            {
                                "name": "Meieri, ost og egg",
                                "items": [
                                    {
                                        "product_id": 100,
                                        "description": "Lettmelk 1 l",
                                        "quantity": 2,
                                        "gross_amount": "44.00",
                                        "discount": False,
                                    },
                                    {
                                        "product_id": 100,
                                        "description": "Fjernet",
                                        "quantity": -1,
                                        "gross_amount": "-22.00",
                                        "discount": False,
                                    },
                                    {
                                        "product_id": 200,
                                        "description": "Brød",
                                        "quantity": 1,
                                        "gross_amount": "35.00",
                                        "discount": False,
                                    },
                                    {
                                        "product_id": 200,
                                        "description": "Fjernet",
                                        "quantity": -1,
                                        "gross_amount": "-35.00",
                                        "discount": False,
                                    },
                                ],
                            }
                        ]
                    },
                },
            )
        if req.url.path == "/api/v1/orders/ORD-1/items_eligible_for_removal/":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "product_id": 100,
                            "quantity": 3,
                            "eligible_for_removal": True,
                            "entire_quantity_removal_only": False,
                        },
                        {
                            "product_id": 200,
                            "quantity": 2,
                            "eligible_for_removal": True,
                            "entire_quantity_removal_only": True,
                        },
                        {
                            "product_id": 300,
                            "quantity": 1,
                            "eligible_for_removal": False,
                            "entire_quantity_removal_only": False,
                        },
                    ]
                },
            )
        if req.url.path == "/api/v1/orders/ORD-1/remove-items/":
            assert hdrs["x-requested-case"] == "camel"
            assert hdrs["referer"] == "https://oda.com/no/account/orders/remove-items/ORD-1/"
            body = json.loads(req.content)
            amend_payloads.append(body)
            return httpx.Response(200, json={"ok": True})

        # DinnerPages & probe support
        if req.url.path == "/api/v1/products/501/" or req.url.path == "/api/v1/products/502/":
            pid = int(req.url.path.strip("/").split("/")[-1])
            return httpx.Response(
                200,
                json={
                    "id": pid,
                    "full_name": f"Prod {pid}",
                    "availability": {"is_available": True},
                },
            )
        if req.url.path == "/api/v1/product-lists/":
            assert hdrs["x-requested-case"] == "camel"
            if req.method == "GET":
                return httpx.Response(200, json={"results": list(pages_db.values()), "next": None})
            if req.method == "POST":
                body = json.loads(req.content)
                lid = next_page_id
                next_page_id += 1
                items = [
                    {"product": {"id": op["productId"]}, "quantity": op["quantity"]}
                    for op in body.get("legacyOperations", [])
                ]
                pages_db[lid] = {
                    "id": lid,
                    "title": body["title"],
                    "description": body["description"].replace("\n", "\r\n"),
                    "isDinnerList": True,
                    "items": items,
                }
                return httpx.Response(200, json=pages_db[lid])
        if req.url.path.startswith("/api/v1/product-lists/"):
            assert hdrs["x-requested-case"] == "camel"
            parts = req.url.path.strip("/").split("/")
            lid = int(parts[3])
            if len(parts) == 4:
                if req.method == "GET":
                    if lid not in pages_db:
                        return httpx.Response(404, json={})
                    return httpx.Response(200, json=pages_db[lid])
                if req.method == "POST":
                    body = json.loads(req.content)
                    pages_db[lid]["title"] = body["title"]
                    pages_db[lid]["description"] = body["description"]
                    return httpx.Response(200, json=pages_db[lid])
                if req.method == "DELETE":
                    pages_db.pop(lid, None)
                    return httpx.Response(204, content=b"")
            if len(parts) == 5 and parts[4] == "products":
                ops = json.loads(req.content)
                cur_map = {
                    int(it["product"]["id"]): int(it["quantity"])
                    for it in pages_db[lid]["items"]  # type: ignore[union-attr]
                }
                for op in ops:
                    pid = int(op["productId"])
                    if op.get("delete"):
                        cur_map.pop(pid, None)
                    else:
                        cur_map[pid] = int(op["quantity"])
                pages_db[lid]["items"] = [
                    {"product": {"id": p}, "quantity": q} for p, q in cur_map.items()
                ]
                return httpx.Response(200, json=pages_db[lid])
            if len(parts) == 5 and parts[4] == "image":
                assert hdrs["content-type"].startswith("multipart/form-data; boundary=")
                assert b'name="image"' in req.content
                return httpx.Response(200, json={"ok": True})
        if req.url.path == "/api/v1/cart/":
            groups = []
            for (pid, lid), qty in cart_items_state.items():
                if lid is not None and qty > 0:
                    groups.append(
                        {
                            "id": lid,
                            "group_type": "categories",
                            "title": "Dinner",
                            "items": [
                                {"product": {"id": pid, "full_name": f"P{pid}"}, "quantity": qty}
                            ],
                        }
                    )
            return httpx.Response(200, json={"items": [], "groups": groups, "currency": "NOK"})
        if req.url.path == "/api/v1/cart/items/":
            for it in json.loads(req.content)["items"]:
                key = (int(it["product_id"]), it.get("from_list_id"))
                cart_items_state[key] = max(0, cart_items_state.get(key, 0) + int(it["quantity"]))
            return httpx.Response(200, json={"items": [], "groups": []})

        raise AssertionError(f"Unexpected {req.method} {req.url}")

    handle, transport = _make_oda_handle(handler, config={"probe_product_refs": ["501", "502"]})
    async with transport:
        # Recipes
        rec = await handle.recipes.get_recipe("5036")  # type: ignore[attr-defined]
        assert rec is not None
        assert not rec.discontinued
        assert rec.prep_minutes == 25
        assert rec.url == "https://oda.com/no/recipes/5036-fiskesuppe/"
        assert rec.steps == ("Kok opp.", "Server.")
        assert rec.tips == ("Bruk fersk dill.",)
        # Non-basic portion_quantity=0 fell back to 1000 milli-units; basic=0 is preserved at 0
        # so allergen evaluation sees every basic ingredient (Finding 2).
        assert [
            (i.ref, i.portion_quantity_milli, i.is_basic, i.display_amount) for i in rec.ingredients
        ] == [
            ("100", 1000, False, "400 g"),
            ("101", 0, True, None),
        ]
        gone_rec = await handle.recipes.get_recipe("9999")  # type: ignore[attr-defined]
        assert gone_rec is not None
        assert gone_rec.discontinued is True

        # Slots
        picker = await handle.slots.list_slots()  # type: ignore[attr-defined]
        assert picker.is_unattended_selected is True
        assert [a.address_ref for a in picker.addresses] == ["33", "22"]
        assert picker.slots[0].price == Money.zero("NOK")
        with pytest.raises(ValueError, match="address_ref"):
            await handle.slots.reserve_slot(slot_ref="701", address_ref="", unattended=True)  # type: ignore[attr-defined]
        await handle.slots.reserve_slot(slot_ref="701", address_ref="33", unattended=True)  # type: ignore[attr-defined]
        assert len(slot_req_headers) == 1

        # History: Norwegian dates, negative line netting, order-detail cut-off in Oslo->UTC
        summaries = await handle.history.list_purchases()  # type: ignore[attr-defined]
        assert len(summaries) == 1
        detail = await handle.history.get_purchase("ORD-1")  # type: ignore[attr-defined]
        assert detail is not None
        assert detail.occurred_on == date(2026, 9, 18)
        assert detail.cutoff_at == datetime(2026, 9, 18, 18, 0, tzinfo=UTC)  # 20:00 CEST == 18:00Z
        assert detail.status is PurchaseStatus.AMENDABLE
        assert detail.delivery_fee == Money(2900, "NOK")
        # SKU 100 netted 2 - 1 = 1; SKU 200 netted 1 - 1 = 0 (omitted from lines, in removals).
        assert [(ln.ref, ln.quantity_milli, ln.gross) for ln in detail.lines] == [
            ("100", 1000, Money(2200, "NOK"))
        ]
        assert {(r.ref, r.removed_quantity_milli) for r in detail.removals} == {
            ("100", 1000),
            ("200", 1000),
        }

        # Amend
        amend_res = await handle.amend.remove_items(  # type: ignore[attr-defined]
            "ORD-1", removals={"100": 1, "200": 1, "300": 1}
        )
        assert dict(amend_res.removed) == {"100": 1}
        assert amend_res.manual_in_app == ("200", "300")
        assert amend_payloads == [{"productIdsAndQuantities": {"100": 1}}]

        # DinnerPages: image upload strips cookies on images.oda.com, rejects other hosts
        page = await handle.dinner_pages.create_page(  # type: ignore[attr-defined]
            title="Burritos", description="Linje 1\nLinje 2", products={"501": 1}
        )
        assert page.url == f"https://oda.com/no/recipes/your-dinners/{page.list_ref}/"
        assert (
            await handle.dinner_pages.upload_page_image(  # type: ignore[attr-defined]
                page.list_ref, source_image_url="https://evil.example.invalid/x.jpg"
            )
            is False
        )
        assert (
            await handle.dinner_pages.upload_page_image(  # type: ignore[attr-defined]
                page.list_ref, source_image_url="https://images.oda.com/pic.jpg"
            )
            is True
        )
        assert len(image_req_headers) == 1
        assert "cookie" not in image_req_headers[0]
        assert "x-csrftoken" not in image_req_headers[0]
        await handle.dinner_pages.delete_page(page.list_ref)  # type: ignore[attr-defined]

        # Full capability probe passes and leaves zero pages/items behind
        probes = await handle.dinner_pages.probe_capabilities()  # type: ignore[attr-defined]
        assert [(p.capability, p.ok) for p in probes] == [
            ("dinner_lists", True),
            ("dinner_cart_groups", True),
        ]
        assert pages_db == {}


def test_parsing_helpers_year_rollback_and_description_cap() -> None:
    # Future tolerance year rollback: in Jan 2026, "Desember" without year -> Dec 2025.
    d = parse_delivery_date(
        {"delivery": {"delivery_time": "fre 12. desember, 08:24"}, "_month_group": "Desember"},
        today=date(2026, 1, 5),
    )
    assert d == date(2025, 12, 12)

    long_body = "A" * 7950 + "\n\nTIPS\n" + "B" * 200
    capped = cap_dinner_description(long_body)
    assert len(capped) <= 8000
    assert "TIPS" not in capped
    assert normal_dinner_text("a\r\nb  ") == "a\nb"


# ---------------------------------------------------------------------------
# 7. Adversarial review regression tests (Findings 3, 4, 5, 6, 11, 12, 14, 15, 16, 17)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cart_drift_guard_and_scope_total_grouped_removal() -> None:
    """Findings 3 & 4: expected_live_milli aborts on drift; scope='total' removes grouped items."""
    posts: list[list[dict[str, object]]] = []
    recipe_qty = 2

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal recipe_qty
        if req.url.path == "/no/user/login/":
            return httpx.Response(200, headers={"Set-Cookie": "csrftoken=c1; Path=/"})
        if req.url.path == "/api/v1/user/login/":
            return httpx.Response(200, json={}, headers={"Set-Cookie": "sessionid=s1; Path=/"})
        if req.method == "GET" and req.url.path == "/api/v1/cart/":
            groups = []
            if recipe_qty > 0:
                groups.append(
                    {
                        "id": 77,
                        "group_type": "recipes",
                        "title": "Wok",
                        "portions": 4,
                        "items": [
                            {"product": {"id": 55, "full_name": "Nudler"}, "quantity": recipe_qty}
                        ],
                    }
                )
            return httpx.Response(200, json={"items": [], "groups": groups, "currency": "NOK"})
        if req.method == "POST" and req.url.path == "/api/v1/cart/items/":
            items = json.loads(req.content)["items"]
            posts.append(items)
            for it in items:
                if it.get("from_recipe_id") == 77:
                    recipe_qty = max(0, recipe_qty + int(it["quantity"]))
            return httpx.Response(200, json={"items": [], "groups": []})
        raise AssertionError(req.url)

    handle, transport = _make_oda_handle(handler)
    async with transport:
        # Drift guard: expected_live_milli=1000 vs observed=2000 aborts with ZERO POSTs.
        with pytest.raises(ProviderCartDriftError) as exc_info:
            await handle.cart.set_line(  # type: ignore[attr-defined]
                "55",
                target_quantity_milli=3000,
                expected_live_milli=1000,
                scope="total",
            )
        assert exc_info.value.expected_milli == 1000
        assert exc_info.value.actual_milli == 2000
        assert posts == []

        # scope="slot" (default) on loose slot leaves grouped recipe item untouched.
        await handle.cart.set_line("55", target_quantity_milli=0)  # type: ignore[attr-defined]
        assert posts == []
        assert recipe_qty == 2

        # scope="total" removes the product held only inside recipe group 77.
        after = await handle.cart.set_line(  # type: ignore[attr-defined]
            "55",
            target_quantity_milli=0,
            expected_live_milli=2000,
            scope="total",
        )
        assert after.lines == ()
        assert recipe_qty == 0
        assert posts == [
            [{"product_id": 55, "quantity": -2, "from_recipe_id": 77, "from_recipe_portions": 4}]
        ]


@pytest.mark.asyncio
async def test_session_expiry_and_revoked_session_fail_closed() -> None:
    """Finding 5: expired cached cookie & server-revoked session trigger re-login before cart."""
    login_count = 0
    orders_revoked_once = False
    clock = FixedClock(_NOW)

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal login_count, orders_revoked_once
        if req.url.path == "/no/user/login/":
            return httpx.Response(200, headers={"Set-Cookie": "csrftoken=c1; Path=/"})
        if req.url.path == "/api/v1/user/login/":
            login_count += 1
            return httpx.Response(
                200,
                json={},
                headers=[
                    ("Set-Cookie", f"sessionid=sess-{login_count}; Max-Age=300; Path=/"),
                    ("Set-Cookie", "csrftoken=c2; Max-Age=300; Path=/"),
                ],
            )
        if req.url.path == "/api/v1/orders/":
            if orders_revoked_once and "sess-1" in req.headers.get("cookie", ""):
                return httpx.Response(401, json={"detail": "revoked"})
            return httpx.Response(200, json={"results": [], "has_more": False})
        if req.url.path == "/api/v1/cart/":
            return httpx.Response(200, json={"items": [], "groups": [], "currency": "NOK"})
        raise AssertionError(req.url)

    # First handle logs in with Max-Age=300.
    h1, t1 = _make_oda_handle(handler, clock=clock)
    async with t1:
        await h1.cart.read_cart()  # type: ignore[attr-defined]
    assert login_count == 1

    # Server revokes sess-1 before expiry -> second handle probes /orders/, sees 401, re-logins.
    orders_revoked_once = True
    h2, t2 = _make_oda_handle(handler, clock=clock)
    async with t2:
        await h2.cart.read_cart()  # type: ignore[attr-defined]
    assert login_count == 2

    # Advance past Max-Age=300 -> cached session is expired -> third handle re-logins proactively.
    clock.advance(400)
    h3, t3 = _make_oda_handle(handler, clock=clock)
    async with t3:
        await h3.cart.read_cart()  # type: ignore[attr-defined]
    assert login_count == 3


@pytest.mark.asyncio
async def test_probe_cleanup_reconciles_on_read_failure_and_gate_blocks_writes() -> None:
    """Finding 6: probe fails on cleanup/delete errors; probe gate blocks unprobed writes."""
    cart_qty = 0
    fail_post_read_once = True
    fail_delete = False
    pages: dict[int, dict[str, object]] = {}
    next_id = 10

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal cart_qty, fail_post_read_once, next_id
        if req.url.path == "/no/user/login/":
            return httpx.Response(200, headers={"Set-Cookie": "csrftoken=c1; Path=/"})
        if req.url.path == "/api/v1/user/login/":
            return httpx.Response(200, json={}, headers={"Set-Cookie": "sessionid=s1; Path=/"})
        if req.url.path in ("/api/v1/products/501/", "/api/v1/products/502/"):
            pid = int(req.url.path.strip("/").split("/")[-1])
            return httpx.Response(
                200,
                json={"id": pid, "full_name": f"P{pid}", "availability": {"is_available": True}},
            )
        if req.url.path == "/api/v1/product-lists/":
            if req.method == "GET":
                return httpx.Response(200, json={"results": list(pages.values()), "next": None})
            body = json.loads(req.content)
            lid = next_id
            next_id += 1
            pages[lid] = {
                "id": lid,
                "title": body["title"],
                "description": body["description"],
                "isDinnerList": True,
                "items": [
                    {"product": {"id": op["productId"]}, "quantity": op["quantity"]}
                    for op in body.get("legacyOperations", [])
                ],
            }
            return httpx.Response(200, json=pages[lid])
        if req.url.path.startswith("/api/v1/product-lists/"):
            parts = req.url.path.strip("/").split("/")
            lid = int(parts[3])
            if len(parts) == 4:
                if req.method == "GET":
                    return (
                        httpx.Response(200, json=pages[lid])
                        if lid in pages
                        else httpx.Response(404, json={})
                    )
                if req.method == "POST":
                    body = json.loads(req.content)
                    pages[lid]["title"] = body["title"]
                    pages[lid]["description"] = body["description"]
                    return httpx.Response(200, json=pages[lid])
                if req.method == "DELETE":
                    if fail_delete:
                        return httpx.Response(500, content=b"boom")
                    pages.pop(lid, None)
                    return httpx.Response(204, content=b"")
            if len(parts) == 5 and parts[4] == "products":
                ops = json.loads(req.content)
                cur = {
                    int(it["product"]["id"]): int(it["quantity"])
                    for it in pages[lid]["items"]  # type: ignore[union-attr]
                }
                for op in ops:
                    if op.get("delete"):
                        cur.pop(int(op["productId"]), None)
                    else:
                        cur[int(op["productId"])] = int(op["quantity"])
                pages[lid]["items"] = [
                    {"product": {"id": p}, "quantity": q} for p, q in cur.items()
                ]
                return httpx.Response(200, json=pages[lid])
        if req.url.path == "/api/v1/cart/":
            if cart_qty > 0 and fail_post_read_once:
                fail_post_read_once = False
                return httpx.Response(502, content=b"read error after write")
            groups = (
                [
                    {
                        "id": 10,
                        "group_type": "categories",
                        "title": "Dinner",
                        "items": [
                            {"product": {"id": 502, "full_name": "P502"}, "quantity": cart_qty}
                        ],
                    }
                ]
                if cart_qty > 0
                else []
            )
            return httpx.Response(200, json={"items": [], "groups": groups, "currency": "NOK"})
        if req.url.path == "/api/v1/cart/items/":
            for it in json.loads(req.content)["items"]:
                cart_qty = max(0, cart_qty + int(it["quantity"]))
            return httpx.Response(200, json={"items": [], "groups": []})
        raise AssertionError(req.url)

    # Gate blocks production writes when unprobed, but probe_capabilities itself still runs.
    gate_state = {"dinner_lists": False, "dinner_cart_groups": False}
    handle, transport = _make_oda_handle(
        handler,
        config={
            "probe_product_refs": ["501", "502"],
            "capability_probe_gate": lambda cap: gate_state.get(cap, False),
        },
    )
    async with transport:
        with pytest.raises(ProviderCapabilityUnavailable):
            await handle.dinner_pages.create_page(  # type: ignore[attr-defined]
                title="Test", description="Desc", products={"501": 1}
            )
        with pytest.raises(ProviderCapabilityUnavailable):
            await handle.cart.set_line(  # type: ignore[attr-defined]
                "502", target_quantity_milli=1000, from_list_ref="10"
            )

        # POST succeeded but verification GET failed with 502 -> finally MUST still clean up cart!
        probes = await handle.dinner_pages.probe_capabilities()  # type: ignore[attr-defined]
        assert cart_qty == 0
        assert [(p.capability, p.ok) for p in probes] == [
            ("dinner_lists", True),
            ("dinner_cart_groups", False),
        ]

        # Page delete failure invalidates dinner_lists!
        fail_delete = True
        probes2 = await handle.dinner_pages.probe_capabilities()  # type: ignore[attr-defined]
        assert [(p.capability, p.ok) for p in probes2] == [
            ("dinner_lists", False),
            ("dinner_cart_groups", False),
        ]


@pytest.mark.asyncio
async def test_auth_recovery_preserves_waf_and_network_errors_and_image_origin_isolation() -> None:
    """Findings 11 & 12: WAF/net errors survive 403 recovery; image redirect/403 stay isolated."""
    relogin_called = 0

    def waf_on_relogin(req: httpx.Request) -> httpx.Response:
        nonlocal relogin_called
        if req.url.path == "/no/user/login/":
            relogin_called += 1
            if relogin_called == 1:
                return httpx.Response(200, headers={"Set-Cookie": "csrftoken=c1; Path=/"})
            return httpx.Response(403, headers={"cf-mitigated": "challenge"}, content=b"__cf_chl_")
        if req.url.path == "/api/v1/user/login/":
            return httpx.Response(200, json={}, headers={"Set-Cookie": "sessionid=s1; Path=/"})
        if req.url.path == "/api/v1/cart/":
            return httpx.Response(403, content=b"CSRF failed")
        raise AssertionError(req.url)

    h_waf, t_waf = _make_oda_handle(waf_on_relogin)
    async with t_waf:
        with pytest.raises(WafChallengeError):
            await h_waf.cart.read_cart()  # type: ignore[attr-defined]

    # Image redirect to oda.com is rejected; image 403 does NOT trigger relogin.
    clear_session_cache()
    img_login_calls = 0

    def img_handler(req: httpx.Request) -> httpx.Response:
        nonlocal img_login_calls
        if req.url.path == "/no/user/login/":
            img_login_calls += 1
            return httpx.Response(200, headers={"Set-Cookie": "csrftoken=c1; Path=/"})
        if req.url.path == "/api/v1/user/login/":
            return httpx.Response(200, json={}, headers={"Set-Cookie": "sessionid=s1; Path=/"})
        if req.url.host == "images.oda.com" and req.url.path == "/redirect.jpg":
            return httpx.Response(302, headers={"Location": "https://oda.com/api/v1/cart/"})
        if req.url.host == "images.oda.com" and req.url.path == "/forbidden.jpg":
            return httpx.Response(403, content=b"AccessDenied")
        raise AssertionError(req.url)

    h_img, t_img = _make_oda_handle(img_handler)
    async with t_img:
        assert (
            await h_img.dinner_pages.upload_page_image(  # type: ignore[attr-defined]
                "10", source_image_url="https://images.oda.com/redirect.jpg"
            )
            is False
        )
        assert (
            await h_img.dinner_pages.upload_page_image(  # type: ignore[attr-defined]
                "10", source_image_url="https://images.oda.com/forbidden.jpg"
            )
            is False
        )
        assert img_login_calls == 0

    # DNS lookup failure raises TransportNetworkError (NOT ForbiddenHostError).
    def failing_dns(_host: str, _port: int) -> tuple[str, ...]:
        raise OSError("temporary DNS failure")

    with pytest.raises(TransportNetworkError):
        check_request_allowed(
            "GET",
            "https://oda.com/api/v1/cart/",
            build_oda_transport_policy(),
            dns_resolver=failing_dns,
        )


@pytest.mark.asyncio
async def test_fractional_amend_search_relevance_fallback_slot_order_and_native_cat_key() -> None:
    """Findings 14, 15, 16, 17: fractional Amend, search fallback, slot order/route, leaf key."""

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/no/user/login/":
            return httpx.Response(200, headers={"Set-Cookie": "csrftoken=c1; Path=/"})
        if req.url.path == "/api/v1/user/login/":
            return httpx.Response(200, json={}, headers={"Set-Cookie": "sessionid=s1; Path=/"})
        if req.url.path == "/api/v1/orders/ORD-2/items_eligible_for_removal/":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "product_id": 900,
                            "quantity": 1.4,
                            "eligible_for_removal": True,
                            "entire_quantity_removal_only": True,
                        }
                    ]
                },
            )
        if req.url.path == "/api/v1/search/mixed/":
            q = req.url.params.get("q", "")
            if q == "servietter hvite fine":
                # Unrelated hits -> must trigger word fallback!
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "type": "product",
                                "attributes": {"id": 1, "full_name": "Vinglass 4 stk"},
                            }
                        ]
                    },
                )
            if q == "servietter":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "type": "product",
                                "attributes": {"id": 2, "full_name": "Hvite servietter 50 stk"},
                            }
                        ]
                    },
                )
            return httpx.Response(200, json={"items": []})
        if req.url.path == "/api/v1/search/":
            return httpx.Response(200, json={"products": []})
        if req.url.path == "/api/v1/slot-picker/slots/":
            return httpx.Response(
                200,
                json={
                    "currency": "NOK",
                    "delivery_addresses": [
                        {"id": 9, "is_primary": False, "is_delivery_available": True},
                        {"id": 2, "is_primary": False, "is_delivery_available": True},
                    ],
                    "delivery_slots": [
                        {
                            "id": 801,
                            "open_datetime": "2026-09-19T06:00:00Z",
                            "close_datetime": "2026-09-19T09:00:00Z",
                            "cutoff_time": "2026-09-18T18:00:00Z",
                            "route_group_str": "OSLO_WEST_AM",
                            "price": "39.00",
                        }
                    ],
                },
            )
        if req.url.path == "/api/v1/products/777/":
            return httpx.Response(
                200,
                json={
                    "id": 777,
                    "full_name": "Røkt laks 200 g",
                    "categories": [
                        {"id": 4242, "name": "Laks", "parents": [{"name": "Fisk og sjømat"}]}
                    ],
                },
            )
        raise AssertionError(req.url)

    handle, transport = _make_oda_handle(handler)
    async with transport:
        # Finding 14: fractional 1.4 entire-only cannot be removed as integer 1 -> manual_in_app.
        res = await handle.amend.remove_items("ORD-2", removals={"900": 1})  # type: ignore[attr-defined]
        assert dict(res.removed) == {}
        assert res.manual_in_app == ("900",)

        # Finding 15: unrelated full-query hit triggers word fallback and ranks matched hit first.
        hits = await handle.catalog.search_products("servietter hvite fine", limit=5)  # type: ignore[attr-defined]
        assert hits[0].ref == "2"

        # Finding 16: non-primary address API order [9, 2] preserved; route_group_str parsed.
        picker = await handle.slots.list_slots()  # type: ignore[attr-defined]
        assert [a.address_ref for a in picker.addresses] == ["9", "2"]
        assert picker.slots[0].route_group == "OSLO_WEST_AM"

        # Finding 17: native category key "4242" preserved through DTO and OdaCategoryMapper.
        prod = await handle.catalog.get_product("777")  # type: ignore[attr-defined]
        assert prod is not None
        assert prod.primary_category_key == "4242"
        assert prod.primary_category_label == "Laks"
        mapped = OdaCategoryMapper().map_category(
            RawCategoryContext(
                store_key="oda",
                category_path=prod.category_path,
                classifiers=prod.classifiers,
                name=prod.name,
                raw_leaf_key=prod.primary_category_key,
                raw_leaf_label=prod.primary_category_label,
            )
        )
        assert mapped.primary_leaf_key == "4242"
        assert mapped.primary_leaf_label == "Laks"


def test_new_year_rollover_and_cutoff_weekday_proximity() -> None:
    """Opus H5 & M1: New Year rolls forward by weekday; cut-off picks weekday next to clock."""
    # 2026-12-30 (Wed) -> "lørdag 2. januar" MUST be 2027-01-02 (Sat), NOT 2026-01-02 (Fri).
    ny = parse_delivery_date(
        {"delivery": {"delivery_time": "lørdag 2. januar, 09:00 - 12:00"}},
        today=date(2026, 12, 30),
    )
    assert ny == date(2027, 1, 2)

    # Multi-weekday cut-off text: "torsdag" precedes "kl. 22:00" while "mandag" is delivery day.
    fetched = datetime(2026, 11, 12, 10, 0, tzinfo=UTC)  # Thursday 2026-11-12 (CET = UTC+1)
    cutoff = parse_order_cutoff(
        {
            "options": {"can_remove_from_order": True},
            "summary": {
                "status": {
                    "remove_from_order_cutoff_text": (
                        "Endringsfrist torsdag kl. 22:00 for levering mandag"
                    )
                }
            },
        },
        fetched_at=fetched,
        tz=_OSLO,
    )
    assert cutoff == datetime(2026, 11, 12, 21, 0, tzinfo=UTC)

    # Abbreviated Norwegian weekday ("fre. kl. 20:00") also parses cleanly.
    cutoff_abbr = parse_order_cutoff(
        {
            "options": {"can_remove_from_order": True},
            "summary": {"delivery": {"cutoff_text": "Frist fre. kl. 20:00"}},
        },
        fetched_at=fetched,
        tz=_OSLO,
    )
    assert cutoff_abbr == datetime(2026, 11, 13, 19, 0, tzinfo=UTC)


def test_parse_cart_fails_closed_when_loose_line_is_unpriced() -> None:
    """An unpriced loose line must not inherit a price from a recipe group of the same SKU."""
    from skafferi_oda.parsing import parse_cart

    payload = {
        "items": [
            {
                "quantity": 1,
                "product": {"id": 500, "full_name": "Testvare", "gross_price": None},
            }
        ],
        "groups": [
            {
                "group_type": "recipes",
                "id": 77,
                "items": [
                    {
                        "quantity": 1,
                        "product": {"id": 500, "full_name": "Testvare", "gross_price": "20.00"},
                    }
                ],
            }
        ],
    }
    cart = parse_cart(payload, currency="NOK", fetched_at=datetime(2026, 12, 28, 20, 0, tzinfo=UTC))
    by_ref = {ln.ref: ln for ln in cart.lines}
    assert by_ref["500"].quantity_milli == 2000
    assert by_ref["500"].unit_price is None
    assert len(cart.groups) == 1
    assert cart.groups[0].lines[0].unit_price is not None
    assert cart.groups[0].lines[0].unit_price.amount_minor == 2000
