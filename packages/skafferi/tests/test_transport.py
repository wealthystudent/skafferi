# SPDX-License-Identifier: Apache-2.0

"""Comprehensive tests for skafferi.transport policy, budgets, cache, polling, and client."""

from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest

from skafferi import __version__
from skafferi.clock import FixedClock
from skafferi.transport import (
    ABSOLUTE_MAX_PER_DAY,
    ABSOLUTE_MAX_PER_HOUR,
    ABSOLUTE_MAX_PER_MINUTE,
    GLOBAL_FORBIDDEN_PATH_PATTERNS,
    AuthFailedError,
    BudgetExhaustedError,
    BudgetQuota,
    ConditionalGetCache,
    ForbiddenHostError,
    ForbiddenPathError,
    ForbiddenRedirectError,
    InMemoryBudgetLedger,
    PollingPhase,
    ResponseTooLargeError,
    TransportClient,
    TransportHttpError,
    TransportPolicy,
    WafChallengeError,
    build_user_agent,
    cadence_minutes,
    check_request_allowed,
    compute_phase,
    compute_utc_windows,
    detect_waf_challenge,
    effective_limit,
    is_public_ip,
    normalize_url,
)

PUBLIC_IP = "93.184.216.34"


def _public_dns(_host: str, _port: int) -> Sequence[str]:
    return (PUBLIC_IP,)


def _base_policy(
    *,
    allowed_hosts: frozenset[str] = frozenset({"store.example.invalid"}),
    allowed_origins: frozenset[tuple[str, str, int]] = frozenset(),
    allowed_mutations: tuple[tuple[str, str, str], ...] = (),
    forbidden_paths: tuple[str, ...] = (),
    quota: BudgetQuota | None = None,
    use_cookies: bool = False,
    allow_unauthorized_retry: bool = False,
    allow_loopback_http: bool = False,
    allow_private_ips: bool = False,
    max_response_bytes: int = 1024 * 1024,
    max_get_redirects: int = 5,
    honor_etag: bool = True,
    contact: str = "",
) -> TransportPolicy:
    return TransportPolicy(
        budget_key="provider:test",
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
        allowed_mutations=allowed_mutations,
        forbidden_paths=forbidden_paths,
        quota=quota if quota is not None else BudgetQuota(30, 300, 1500),
        use_cookies=use_cookies,
        allow_unauthorized_retry=allow_unauthorized_retry,
        allow_loopback_http=allow_loopback_http,
        allow_private_ips=allow_private_ips,
        max_response_bytes=max_response_bytes,
        max_get_redirects=max_get_redirects,
        honor_etag=honor_etag,
        contact=contact,
    )


# --- Policy, URL normalization & SSRF ---


def test_quota_clamping_and_validation() -> None:
    clamped = BudgetQuota(per_minute=500, per_hour=9999, per_day=99999)
    assert clamped.per_minute == ABSOLUTE_MAX_PER_MINUTE
    assert clamped.per_hour == ABSOLUTE_MAX_PER_HOUR
    assert clamped.per_day == ABSOLUTE_MAX_PER_DAY

    with pytest.raises(ValueError, match="per_minute"):
        BudgetQuota(0, 10, 100)
    with pytest.raises(ValueError, match="background_reserve_share"):
        BudgetQuota(10, 100, 500, background_reserve_share=0.95)
    with pytest.raises(ValueError, match="min_spacing_ms"):
        BudgetQuota(10, 100, 500, min_spacing_ms=-1)


def test_policy_timeout_clamped() -> None:
    low = TransportPolicy(
        budget_key="k",
        allowed_hosts=frozenset({"store.example.invalid"}),
        timeout_seconds=0.1,
    )
    high = TransportPolicy(
        budget_key="k",
        allowed_hosts=frozenset({"store.example.invalid"}),
        timeout_seconds=999.0,
    )
    assert low.timeout_seconds == 1.0
    assert high.timeout_seconds == 60.0


def test_global_forbidden_patterns_count() -> None:
    assert len(GLOBAL_FORBIDDEN_PATH_PATTERNS) == 14


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://store.example.invalid/api/v1/checkout/",
        "https://store.example.invalid/api/v1/%2563heckout/",
        "https://store.example.invalid/api/v1/cart/../checkout/",
        "https://store.example.invalid/api/v1/cart\\..\\checkout/",
        "https://store.example.invalid/api/v1/cart;jsessionid=1/items",
        "https://store.example.invalid/api/v1/cart%3Bfoo/items",
        "https://store.example.invalid/api/v1/items?action=checkout",
        "https://store.example.invalid/api/v1/items?step=payment",
        "https://store.example.invalid/api/v1/items?mode=place_order",
        "https://store.example.invalid/api/v1/items?op=%2570ay",
        "https://store.example.invalid/api/v1/items?checkout=1",
        "https://store.example.invalid/api/v1/items?payment=true",
        "https://store.example.invalid/api/v1/%ZZbad",
        "https://store.example.invalid/api/v1/foo%00bar",
        "https://store.example.invalid/api/v1/foo%0d%0abar",
        "https://store.example.invalid/api/v1/vipps/start",
        "https://store.example.invalid/api/v1/klarna/session",
        "https://store.example.invalid/api/v1/3dsecure/verify",
    ],
)
def test_forbidden_paths_and_queries_blocked(bad_url: str) -> None:
    policy = _base_policy()
    with pytest.raises(ForbiddenPathError):
        check_request_allowed("GET", bad_url, policy, dns_resolver=_public_dns)


def test_control_chars_and_userinfo_rejected() -> None:
    policy = _base_policy()
    with pytest.raises(ForbiddenPathError):
        normalize_url(
            "https://store.example.invalid/api/\x07bad",
            policy,
            dns_resolver=_public_dns,
        )
    with pytest.raises(ForbiddenHostError):
        normalize_url(
            "https://user:pass@store.example.invalid/api/v1/cart",
            policy,
            dns_resolver=_public_dns,
        )


def test_unlisted_post_denied_and_allowed_post_permitted() -> None:
    policy = _base_policy(
        allowed_mutations=(("POST", "https://store.example.invalid:443", r"^/api/v1/cart/items$"),),
    )

    with pytest.raises(ForbiddenPathError):
        check_request_allowed(
            "POST",
            "https://store.example.invalid/api/v1/orders/",
            policy,
            dns_resolver=_public_dns,
        )

    target = check_request_allowed(
        "POST",
        "https://store.example.invalid/api/v1/cart/items/?group_by=recipes",
        policy,
        dns_resolver=_public_dns,
    )
    assert target.normalized_path == "/api/v1/cart/items"
    assert target.origin == "https://store.example.invalid:443"
    assert target.url == "https://store.example.invalid/api/v1/cart/items/?group_by=recipes"


def test_allowed_mutation_still_blocked_by_global_denylist() -> None:
    policy = _base_policy(
        allowed_mutations=(("POST", "https://store.example.invalid:443", r"^/api/v1/checkout$"),),
    )
    with pytest.raises(ForbiddenPathError):
        check_request_allowed(
            "POST",
            "https://store.example.invalid/api/v1/checkout/",
            policy,
            dns_resolver=_public_dns,
        )


@pytest.mark.parametrize(
    "ip_str",
    [
        "127.0.0.1",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.10",
        "169.254.169.254",
        "100.64.0.1",
        ".".join(("0", "0", "0", "0")),
        "224.0.0.1",
        "::1",
        "fe80::1",
        "fc00::1",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "::ffff:169.254.169.254",
        "::ffff:100.64.0.1",
    ],
)
def test_non_public_ips_rejected_literal_and_dns(ip_str: str) -> None:
    assert is_public_ip(ip_str) is False

    host_literal = ip_str
    literal_policy = _base_policy(allowed_hosts=frozenset({host_literal}))
    url_host = f"[{host_literal}]" if ":" in host_literal else host_literal
    with pytest.raises(ForbiddenHostError):
        normalize_url(f"https://{url_host}/api/v1/cart", literal_policy)

    dns_policy = _base_policy()
    with pytest.raises(ForbiddenHostError):
        normalize_url(
            "https://store.example.invalid/api/v1/cart",
            dns_policy,
            dns_resolver=lambda _h, _p: (ip_str,),
        )


def test_public_ip_accepted_and_loopback_opt_in() -> None:
    assert is_public_ip(PUBLIC_IP) is True
    assert is_public_ip("2606:2800:220:1:248:1893:25c8:1946") is True

    no_loopback = _base_policy(allowed_hosts=frozenset({"127.0.0.1"}))
    with pytest.raises(ForbiddenHostError):
        normalize_url("http://127.0.0.1:8767/health", no_loopback)

    with_loopback = _base_policy(
        allowed_hosts=frozenset({"127.0.0.1"}),
        allow_loopback_http=True,
    )
    target = normalize_url("http://127.0.0.1:8767/health", with_loopback)
    assert target.origin == "http://127.0.0.1:8767"
    assert target.url == "http://127.0.0.1:8767/health"


# --- Budgets ---


def test_budget_windows_rollover_and_background_reserve() -> None:
    ledger = InMemoryBudgetLedger()
    quota = BudgetQuota(per_minute=20, per_hour=10, per_day=100, background_reserve_share=0.15)
    assert effective_limit(10, "background", 0.15) == 8
    assert effective_limit(10, "interactive", 0.15) == 10

    t0 = datetime(2026, 5, 1, 10, 15, 30, tzinfo=UTC)
    assert compute_utc_windows(t0) == ("2026-05-01T10:15Z", "2026-05-01T10Z", "2026-05-01")

    # Background gets 8 of 10 hourly slots.
    for _ in range(8):
        dec = ledger.consume(budget_key="provider:test", now=t0, quota=quota, lane="background")
        assert dec.allowed is True

    # 9th background request is rejected on hour window; does not consume interactive reserve.
    blocked = ledger.consume(budget_key="provider:test", now=t0, quota=quota, lane="background")
    assert blocked.allowed is False
    assert blocked.window == "hour"
    assert blocked.limit == 8
    assert blocked.retry_after_seconds == 44 * 60 + 30

    # Interactive lane still has the 2 reserved slots (9th and 10th).
    for _ in range(2):
        dec = ledger.consume(budget_key="provider:test", now=t0, quota=quota, lane="interactive")
        assert dec.allowed is True

    # 11th interactive request is rejected.
    blocked_i = ledger.consume(budget_key="provider:test", now=t0, quota=quota, lane="interactive")
    assert blocked_i.allowed is False
    assert blocked_i.window == "hour"

    # Next hour rolls over cleanly.
    t1 = t0 + timedelta(hours=1)
    rolled = ledger.consume(budget_key="provider:test", now=t1, quota=quota, lane="background")
    assert rolled.allowed is True


# --- TransportClient integration tests (offline via httpx.MockTransport) ---


@pytest.mark.asyncio
async def test_honest_user_agent_and_normalized_url_transmitted() -> None:
    seen_urls: list[str] = []
    seen_ua: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        seen_ua.append(request.headers["user-agent"])
        return httpx.Response(200, json={"ok": True})

    policy = _base_policy(contact="ops-contact")
    clock = FixedClock(datetime(2026, 5, 1, 12, 0, tzinfo=UTC))
    async with TransportClient(
        policy,
        clock,
        httpx_transport=httpx.MockTransport(handler),
        dns_resolver=_public_dns,
    ) as client:
        resp = await client.get(
            "https://store.example.invalid/api/v1/foo/../products/42",
            headers={"User-Agent": "Mozilla/5.0 Spoofed"},
        )

    assert resp.status_code == 200
    assert seen_urls == ["https://store.example.invalid/api/v1/products/42"]
    assert seen_ua == [build_user_agent(__version__, "ops-contact")]
    assert seen_ua[0].startswith(f"skafferi-bot/{__version__} (+https://")
    assert "bot" in seen_ua[0].split("/", 1)[0]
    assert "ops-contact" in seen_ua[0]


@pytest.mark.asyncio
async def test_mutation_redirect_rejected() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://store.example.invalid/api/v1/ok"})

    policy = _base_policy(
        allowed_mutations=(("POST", "https://store.example.invalid:443", r"^/api/v1/cart/items$"),),
    )
    clock = FixedClock(datetime(2026, 5, 1, 12, 0, tzinfo=UTC))
    async with TransportClient(
        policy,
        clock,
        httpx_transport=httpx.MockTransport(handler),
        dns_resolver=_public_dns,
    ) as client:
        with pytest.raises(ForbiddenRedirectError):
            await client.post("https://store.example.invalid/api/v1/cart/items", json={"qty": 1})


@pytest.mark.asyncio
async def test_get_redirect_to_forbidden_path_or_disallowed_host_rejected() -> None:
    def to_checkout(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "/api/v1/checkout/"})

    def to_evil(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://other.example.invalid/p"})

    policy = _base_policy()
    clock = FixedClock(datetime(2026, 5, 1, 12, 0, tzinfo=UTC))

    async with TransportClient(
        policy,
        clock,
        httpx_transport=httpx.MockTransport(to_checkout),
        dns_resolver=_public_dns,
    ) as client:
        with pytest.raises(ForbiddenPathError):
            await client.get("https://store.example.invalid/api/v1/cart")

    async with TransportClient(
        policy,
        clock,
        httpx_transport=httpx.MockTransport(to_evil),
        dns_resolver=_public_dns,
    ) as client:
        with pytest.raises(ForbiddenHostError):
            await client.get("https://store.example.invalid/api/v1/cart")


@pytest.mark.asyncio
async def test_cross_origin_redirect_strips_credentials_and_rejects_cookies() -> None:
    captured_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.append({k.lower(): v for k, v in request.headers.items()})
        if request.url.host == "store.example.invalid":
            return httpx.Response(
                302,
                headers={"Location": "https://cdn.example.invalid/img/1.jpg"},
            )
        return httpx.Response(200, content=b"img-bytes")

    hosts = frozenset({"store.example.invalid", "cdn.example.invalid"})
    clock = FixedClock(datetime(2026, 5, 1, 12, 0, tzinfo=UTC))
    ledger = InMemoryBudgetLedger()

    # Without cookies or credentials: cross-origin redirect keeps only safe allowlisted headers.
    policy_no_cookies = _base_policy(allowed_hosts=hosts, use_cookies=False)
    async with TransportClient(
        policy_no_cookies,
        clock,
        ledger=ledger,
        httpx_transport=httpx.MockTransport(handler),
        dns_resolver=_public_dns,
    ) as client:
        with pytest.raises(ForbiddenRedirectError):
            await client.get(
                "https://store.example.invalid/img/1",
                headers={
                    "Authorization": "Bearer secret-val",
                    "Cookie": "sessionid=abc",
                    "X-CSRFToken": "csrf123",
                    "Accept": "image/jpeg",
                },
            )

        captured_headers.clear()
        resp = await client.get(
            "https://store.example.invalid/img/1",
            headers={
                "Accept": "image/jpeg",
                "X-Custom-Header": "drop-me",
            },
        )
        assert resp.body == b"img-bytes"
        assert len(captured_headers) == 2
        assert captured_headers[0]["x-custom-header"] == "drop-me"
        assert "x-custom-header" not in captured_headers[1]
        assert captured_headers[1]["accept"] == "image/jpeg"

    # With cookies enabled: cross-origin redirect is rejected outright.
    policy_cookies = _base_policy(allowed_hosts=hosts, use_cookies=True)
    async with TransportClient(
        policy_cookies,
        clock,
        httpx_transport=httpx.MockTransport(handler),
        dns_resolver=_public_dns,
    ) as client:
        with pytest.raises(ForbiddenRedirectError):
            await client.get("https://store.example.invalid/img/1")


@pytest.mark.asyncio
async def test_waf_challenge_trips_6h_breaker_and_blocks_before_socket() -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            403,
            headers={"cf-mitigated": "challenge"},
            content=b"<html>Just a moment... __cf_chl_</html>",
        )

    clock = FixedClock(datetime(2026, 5, 1, 12, 0, tzinfo=UTC))
    policy = _base_policy(allow_unauthorized_retry=True)

    async with TransportClient(
        policy,
        clock,
        on_unauthorized=lambda: _async_true(),
        httpx_transport=httpx.MockTransport(handler),
        dns_resolver=_public_dns,
    ) as client:
        with pytest.raises(WafChallengeError) as exc_info:
            await client.get("https://store.example.invalid/api/v1/cart")

        assert exc_info.value.retry_after_utc == datetime(2026, 5, 1, 18, 0, tzinfo=UTC)
        assert calls == 1

        # Subsequent call within 6h raises before touching the transport.
        clock.advance(3600)
        with pytest.raises(WafChallengeError):
            await client.get("https://store.example.invalid/api/v1/cart")
        assert calls == 1


async def _async_true() -> bool:
    return True


@pytest.mark.asyncio
async def test_plain_django_403_not_waf_triggers_single_retry() -> None:
    assert (
        detect_waf_challenge(
            403,
            {"content-type": "text/html"},
            b"<h1>Forbidden (403)</h1><p>CSRF verification failed.</p>",
        )
        is False
    )
    assert detect_waf_challenge(503, {}, b"Service temporarily unavailable") is False

    attempts = 0
    refresh_calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(403, content=b"CSRF verification failed")
        return httpx.Response(200, content=b"ok")

    async def on_unauth() -> bool:
        nonlocal refresh_calls
        refresh_calls += 1
        return True

    clock = FixedClock(datetime(2026, 5, 1, 12, 0, tzinfo=UTC))
    policy = _base_policy(allow_unauthorized_retry=True, use_cookies=True)
    async with TransportClient(
        policy,
        clock,
        on_unauthorized=on_unauth,
        httpx_transport=httpx.MockTransport(handler),
        dns_resolver=_public_dns,
    ) as client:
        resp = await client.get("https://store.example.invalid/api/v1/cart")
        assert resp.status_code == 200
        assert refresh_calls == 1
        assert attempts == 2

    # Second 403 after retry fails closed and clears cookies.
    def always_403(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, content=b"CSRF verification failed")

    refresh_calls_2 = 0

    async def on_unauth_2() -> bool:
        nonlocal refresh_calls_2
        refresh_calls_2 += 1
        return True

    async with TransportClient(
        policy,
        clock,
        on_unauthorized=on_unauth_2,
        httpx_transport=httpx.MockTransport(always_403),
        dns_resolver=_public_dns,
    ) as client:
        client.set_cookie("sessionid", "val", domain="store.example.invalid")
        with pytest.raises(AuthFailedError) as exc_info:
            await client.get("https://store.example.invalid/api/v1/cart")
        assert exc_info.value.status_code == 403
        assert refresh_calls_2 == 1
        assert client.get_cookie("sessionid", domain="store.example.invalid") is None


@pytest.mark.asyncio
async def test_etag_304_and_credential_isolation() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(
            200,
            headers={"ETag": '"v1"'},
            content=f"secret-body-{calls}".encode(),
        )

    shared_cache = ConditionalGetCache(maxsize=16)
    policy = _base_policy(honor_etag=True)
    clock = FixedClock(datetime(2026, 5, 1, 12, 0, tzinfo=UTC))

    async with TransportClient(
        policy,
        clock,
        httpx_transport=httpx.MockTransport(handler),
        dns_resolver=_public_dns,
        credential_id="cred-alpha",
        cache=shared_cache,
    ) as client_a:
        r1 = await client_a.get("https://store.example.invalid/api/v1/cart")
        assert r1.from_cache is False
        assert r1.body == b"secret-body-1"

        r2 = await client_a.get("https://store.example.invalid/api/v1/cart")
        assert r2.from_cache is True
        assert r2.body == b"secret-body-1"

    # Different credential using the same shared cache MUST NOT receive cred-alpha's cached body.
    async with TransportClient(
        policy,
        clock,
        httpx_transport=httpx.MockTransport(handler),
        dns_resolver=_public_dns,
        credential_id="cred-beta",
        cache=shared_cache,
    ) as client_b:
        r3 = await client_b.get("https://store.example.invalid/api/v1/cart")
        assert r3.from_cache is False
        assert r3.body == b"secret-body-3"


@pytest.mark.asyncio
async def test_max_response_bytes_enforced() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 2048)

    policy = _base_policy(max_response_bytes=1024)
    clock = FixedClock(datetime(2026, 5, 1, 12, 0, tzinfo=UTC))

    async with TransportClient(
        policy,
        clock,
        httpx_transport=httpx.MockTransport(handler),
        dns_resolver=_public_dns,
    ) as client:
        with pytest.raises(ResponseTooLargeError) as exc_info:
            await client.get("https://store.example.invalid/api/v1/products/1")
        assert exc_info.value.max_bytes == 1024


@pytest.mark.asyncio
async def test_429_interactive_vs_background_and_min_spacing() -> None:
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock.advance(seconds)

    attempts = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "120"})
        return httpx.Response(200, content=b"ok")

    clock = FixedClock(datetime(2026, 5, 1, 12, 0, tzinfo=UTC))
    policy = _base_policy(quota=BudgetQuota(30, 300, 1500, min_spacing_ms=350))

    async with TransportClient(
        policy,
        clock,
        httpx_transport=httpx.MockTransport(handler),
        dns_resolver=_public_dns,
        sleep_fn=fake_sleep,
    ) as client:
        resp = await client.get("https://store.example.invalid/api/v1/cart", lane="interactive")
        assert resp.status_code == 200
        # Retry-After 120s is capped at 60s for interactive lane.
        assert sleeps == [60.0]

        # Back-to-back request enforces 350ms min_spacing_ms.
        await client.get("https://store.example.invalid/api/v1/cart", lane="interactive")
        assert sleeps[-1] == pytest.approx(0.35)

    # Background lane yields immediately on 429 without sleeping.
    def always_429(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "45"})

    bg_sleeps: list[float] = []

    async def record_bg_sleep(seconds: float) -> None:
        bg_sleeps.append(seconds)

    async with TransportClient(
        policy,
        clock,
        httpx_transport=httpx.MockTransport(always_429),
        dns_resolver=_public_dns,
        sleep_fn=record_bg_sleep,
    ) as client:
        with pytest.raises(BudgetExhaustedError) as exc_info:
            await client.get("https://store.example.invalid/api/v1/cart", lane="background")
        assert exc_info.value.retry_after_seconds == 45
        assert bg_sleeps == []

    # Interactive receiving a second 429 raises TransportHttpError.
    async with TransportClient(
        policy,
        clock,
        httpx_transport=httpx.MockTransport(always_429),
        dns_resolver=_public_dns,
        sleep_fn=fake_sleep,
    ) as client:
        with pytest.raises(TransportHttpError) as exc_info:
            await client.get("https://store.example.invalid/api/v1/cart", lane="interactive")
        assert exc_info.value.status_code == 429


# --- Polling state machine ---


def test_polling_cadence_and_phase_computation() -> None:
    oslo = ZoneInfo("Europe/Oslo")

    assert cadence_minutes(PollingPhase.IDLE_POST_DELIVERY, "cart", cart_empty=True) is None
    assert cadence_minutes(PollingPhase.IDLE_POST_DELIVERY, "cart", cart_empty=False) == 240
    assert cadence_minutes(PollingPhase.PLANNING_OPEN, "cart", unchanged_streak=2) == 10
    assert cadence_minutes(PollingPhase.PLANNING_OPEN, "cart", unchanged_streak=3) == 30
    assert cadence_minutes(PollingPhase.DEADLINE_APPROACHING, "cart", unchanged_streak=9) == 10
    assert cadence_minutes(PollingPhase.DEADLINE_APPROACHING, "slots") == 30
    assert cadence_minutes(PollingPhase.ORDER_AMENDABLE, "slots") is None
    assert cadence_minutes(PollingPhase.ORDER_IN_FLIGHT, "orders") == 240
    assert cadence_minutes(PollingPhase.QUIET_HOURS, "calendar") is None
    assert cadence_minutes(PollingPhase.AUTH_OR_WAF_HALTED, "cart") is None
    assert cadence_minutes(PollingPhase.AUTH_OR_WAF_HALTED, "calendar") == 60

    daytime = datetime(2026, 5, 1, 10, 0, tzinfo=UTC)  # 12:00 Oslo
    nighttime = datetime(2026, 5, 1, 22, 0, tzinfo=UTC)  # 00:00 Oslo

    assert compute_phase(now=daytime, tz=oslo, auth_or_waf_halted=True) is (
        PollingPhase.AUTH_OR_WAF_HALTED
    )
    assert (
        compute_phase(
            now=daytime,
            tz=oslo,
            has_placed_order=True,
            order_cutoff_at=daytime + timedelta(hours=3),
        )
        is PollingPhase.ORDER_AMENDABLE
    )
    assert (
        compute_phase(
            now=daytime,
            tz=oslo,
            has_placed_order=True,
            order_cutoff_at=daytime - timedelta(hours=1),
            order_occurred_on=date(2026, 5, 1),
        )
        is PollingPhase.ORDER_IN_FLIGHT
    )
    assert (
        compute_phase(
            now=nighttime,
            tz=oslo,
            next_cutoff_at=nighttime + timedelta(hours=6),
            cycle_open=True,
        )
        is PollingPhase.DEADLINE_APPROACHING
    )
    assert compute_phase(now=nighttime, tz=oslo, cycle_open=True) is PollingPhase.QUIET_HOURS
    assert compute_phase(now=daytime, tz=oslo, cycle_open=True) is PollingPhase.PLANNING_OPEN
    assert compute_phase(now=daytime, tz=oslo) is PollingPhase.IDLE_POST_DELIVERY


@pytest.mark.asyncio
async def test_hardened_transport_regressions() -> None:
    from email.utils import format_datetime

    from skafferi.transport.client import _parse_retry_after_seconds
    from skafferi.transport.errors import (
        BudgetExhaustedError,
        ForbiddenHostError,
        ForbiddenPathError,
        ResponseTooLargeError,
    )
    from skafferi.transport.policy import check_request_allowed

    # Port 0 rejected in policy and URL normalization.
    with pytest.raises(ValueError, match="port"):
        TransportPolicy(
            budget_key="p:port",
            allowed_hosts=frozenset({"store.example.invalid"}),
            allowed_origins=frozenset({("https", "store.example.invalid", 0)}),
        )

    pol = _base_policy(
        allowed_mutations=(("POST", "https://store.example.invalid:443", r"^/api/v1/Cart$"),),
        forbidden_paths=(r"^/secret",),
    )
    with pytest.raises(ForbiddenHostError, match="port"):
        check_request_allowed(
            "GET", "https://store.example.invalid:0/ok", pol, dns_resolver=_public_dns
        )

    # Mutation allowlist is case-sensitive fullmatch on wire path.
    check_request_allowed(
        "POST", "https://store.example.invalid/api/v1/Cart", pol, dns_resolver=_public_dns
    )
    with pytest.raises(ForbiddenPathError):
        check_request_allowed(
            "POST", "https://store.example.invalid/api/v1/cart", pol, dns_resolver=_public_dns
        )

    # ForbiddenPathError omits raw query strings.
    with pytest.raises(ForbiddenPathError) as path_exc:
        check_request_allowed(
            "GET",
            "https://store.example.invalid/secret?token=supersecret",
            pol,
            dns_resolver=_public_dns,
        )
    assert "supersecret" not in str(path_exc.value)

    # RFC 7231 HTTP-date Retry-After parses against clock.now().
    now = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    target = now + timedelta(seconds=120)
    assert (
        _parse_retry_after_seconds({"retry-after": format_datetime(target, usegmt=True)}, now)
        == 120
    )

    # Shared waf_state trips breaker across sibling clients on the same budget key.
    shared_waf: dict[str, datetime] = {}
    clock = FixedClock(now)

    def waf_header_only(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            headers={"cf-mitigated": "challenge", "content-length": "999999999"},
            content=b"blocked",
        )

    async with TransportClient(
        _base_policy(max_response_bytes=64),
        clock,
        httpx_transport=httpx.MockTransport(waf_header_only),
        dns_resolver=_public_dns,
        waf_state=shared_waf,
    ) as c1:
        with pytest.raises(WafChallengeError):
            await c1.get("https://store.example.invalid/api/v1/cart")

    async with TransportClient(
        _base_policy(),
        clock,
        httpx_transport=httpx.MockTransport(waf_header_only),
        dns_resolver=_public_dns,
        waf_state=shared_waf,
    ) as c2:
        with pytest.raises(WafChallengeError):
            await c2.get("https://store.example.invalid/api/v1/cart")

    # Non-identity Content-Encoding rejected before decompression.
    def gzip_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-encoding": "gzip"}, content=b"\x1f\x8b")

    async with TransportClient(
        _base_policy(),
        clock,
        httpx_transport=httpx.MockTransport(gzip_handler),
        dns_resolver=_public_dns,
        waf_state={},
    ) as client:
        with pytest.raises(ResponseTooLargeError):
            await client.get("https://store.example.invalid/api/v1/cart")

    # Caller Host header is stripped and cache isolates credentials.
    seen_hosts: list[str] = []
    seen_auth: list[str | None] = []
    cache_calls = 0

    def cache_handler(req: httpx.Request) -> httpx.Response:
        nonlocal cache_calls
        cache_calls += 1
        seen_hosts.append(req.headers.get("host", ""))
        seen_auth.append(req.headers.get("authorization"))
        return httpx.Response(200, headers={"etag": '"v1"'}, content=f"body-{cache_calls}".encode())

    async with TransportClient(
        _base_policy(),
        clock,
        httpx_transport=httpx.MockTransport(cache_handler),
        dns_resolver=_public_dns,
        waf_state={},
    ) as client:
        await client.get(
            "https://store.example.invalid/api/v1/cart",
            headers={"Host": "evil.example.invalid", "Authorization": "Bearer a"},
        )
        await client.get(
            "https://store.example.invalid/api/v1/cart",
            headers={"Authorization": "Bearer b"},
        )
        assert seen_hosts == ["store.example.invalid", "store.example.invalid"]
        assert cache_calls == 2
        assert seen_auth == ["Bearer a", "Bearer b"]

    # DEADLINE_APPROACHING caps cart cadence at 10 minutes even on long unchanged streaks.
    assert cadence_minutes(PollingPhase.DEADLINE_APPROACHING, "cart", unchanged_streak=10) == 10

    # Budget exhaustion reports the longest exhausted window wait.
    tight_ledger = InMemoryBudgetLedger()
    tight_quota = BudgetQuota(per_minute=1, per_hour=1, per_day=10)
    assert (
        tight_ledger.consume(
            budget_key="p:w", now=now, quota=tight_quota, lane="interactive"
        ).allowed
        is True
    )
    denied = tight_ledger.consume(budget_key="p:w", now=now, quota=tight_quota, lane="interactive")
    assert denied.allowed is False
    assert denied.window == "hour"
    assert denied.retry_after_seconds == 3600
    assert BudgetExhaustedError("p:w", "interactive", "hour", 3600).window == "hour"
