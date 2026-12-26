# SPDX-License-Identifier: Apache-2.0

"""Hardened async HTTP transport client built on httpx."""

import asyncio
import http.cookiejar
import http.cookies
import logging
import urllib.parse
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from types import TracebackType
from typing import Final, Protocol, Self, runtime_checkable

import httpx

from skafferi import __version__
from skafferi.clock import Clock
from skafferi.transport.budgets import BudgetLedger, InMemoryBudgetLedger
from skafferi.transport.cache import CachedResponse, ConditionalGetCache, hash_credential_key
from skafferi.transport.errors import (
    AuthFailedError,
    BudgetExhaustedError,
    ForbiddenRedirectError,
    ResponseTooLargeError,
    TransportHttpError,
    TransportNetworkError,
    WafChallengeError,
)
from skafferi.transport.policy import (
    BudgetLane,
    DnsResolver,
    HttpMethod,
    NormalizedRequestTarget,
    TransportPolicy,
    check_request_allowed,
)

WAF_BREAKER_HOURS: Final[int] = 6
MAX_INTERACTIVE_RETRY_AFTER_SECONDS: Final[int] = 60

_REDIRECT_STATUSES: Final[frozenset[int]] = frozenset({301, 302, 303, 307, 308})
_WAF_STATUSES: Final[frozenset[int]] = frozenset({403, 429, 503})
_WAF_STRONG_BODY_MARKERS: Final[tuple[str, ...]] = (
    "__cf_chl_",
    "cf-turnstile",
    "g-recaptcha",
    "hcaptcha",
)
_SAFE_CROSS_ORIGIN_HEADERS: Final[frozenset[str]] = frozenset(
    {"user-agent", "accept", "accept-language"}
)
_CREDENTIAL_HEADER_NAMES: Final[frozenset[str]] = frozenset(
    {
        "authorization",
        "cookie",
        "x-csrftoken",
        "x-api-key",
        "proxy-authorization",
    }
)
_CREDENTIAL_HEADER_SUBSTRINGS: Final[tuple[str, ...]] = ("token", "key", "auth", "secret")
_WAF_BODY_INSPECT_BYTES: Final[int] = 65536

_DEFAULT_WAF_STATE: dict[str, datetime] = {}


class _DenyAllCookieJar(http.cookiejar.CookieJar):
    """CookieJar that never stores, extracts, or sends cookies even under concurrency."""

    def extract_cookies(
        self,
        response: object,
        request: object,
    ) -> None:
        return None

    def add_cookie_header(self, request: object) -> None:
        return None

    def set_cookie(self, cookie: http.cookiejar.Cookie) -> None:
        return None


@dataclass(frozen=True, slots=True)
class _StoredCookie:
    value: str
    expires_at: datetime | None = None


@runtime_checkable
class WafBreakerStore(Protocol):
    """Durable store for 6-hour WAF circuit-breaker state across process restarts."""

    def get_blocked_until(self, budget_key: str, now: datetime) -> datetime | None: ...
    def set_blocked_until(
        self, budget_key: str, blocked_until: datetime, now: datetime
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class TransportResponse:
    status_code: int
    url: str
    headers: Mapping[str, str]
    body: bytes
    from_cache: bool = False


USER_AGENT_PRODUCT = "skafferi-bot"


def build_user_agent(version: str, contact: str = "") -> str:
    """Build the honest skafferi User-Agent header.

    The product token contains "bot" so robots.txt groups aimed at bots (e.g. Oda's) apply.
    """
    cleaned_contact = contact.strip()
    url = "https://github.com/wealthystudent/skafferi"
    if cleaned_contact:
        return f"{USER_AGENT_PRODUCT}/{version} (+{url}; {cleaned_contact})"
    return f"{USER_AGENT_PRODUCT}/{version} (+{url})"


def detect_waf_headers(status_code: int, headers: Mapping[str, str]) -> bool:
    """Return True iff explicit WAF/bot-challenge HTTP headers are present."""
    if status_code not in _WAF_STATUSES:
        return False

    lowered = {k.lower(): v for k, v in headers.items()}

    if lowered.get("cf-mitigated", "").strip().casefold() == "challenge":
        return True

    amzn_action = lowered.get("x-amzn-waf-action", "").casefold()
    if "challenge" in amzn_action or "captcha" in amzn_action:
        return True

    return bool(lowered.get("x-datadome", "").strip())


def detect_waf_challenge(
    status_code: int,
    headers: Mapping[str, str],
    body: bytes,
) -> bool:
    """Return True iff explicit WAF/bot-challenge markers are present."""
    if status_code not in _WAF_STATUSES:
        return False
    if detect_waf_headers(status_code, headers):
        return True

    snippet = body[:_WAF_BODY_INSPECT_BYTES].decode("utf-8", errors="ignore").casefold()
    if any(marker in snippet for marker in _WAF_STRONG_BODY_MARKERS):
        return True

    lowered = {k.lower(): v for k, v in headers.items()}
    has_cf_context = (
        "cf-ray" in lowered
        or "cloudflare" in lowered.get("server", "").casefold()
        or "cloudflare" in snippet
    )
    return has_cf_context and ("<title>just a moment" in snippet or "just a moment..." in snippet)


def _parse_retry_after_seconds(headers: Mapping[str, str], now: datetime) -> int:
    raw = headers.get("retry-after", "").strip()
    if not raw:
        return MAX_INTERACTIVE_RETRY_AFTER_SECONDS
    if raw.isdigit():
        return int(raw)
    try:
        target_dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return MAX_INTERACTIVE_RETRY_AFTER_SECONDS
    if target_dt.tzinfo is None or target_dt.utcoffset() is None:
        target_dt = target_dt.replace(tzinfo=UTC)
    delta = (target_dt.astimezone(UTC) - now.astimezone(UTC)).total_seconds()
    return max(0, int(delta))


def _has_credential_header(headers: Mapping[str, str]) -> bool:
    for name in headers:
        lower = name.lower()
        if lower in _CREDENTIAL_HEADER_NAMES:
            return True
        if any(sub in lower for sub in _CREDENTIAL_HEADER_SUBSTRINGS):
            return True
    return False


def _filter_safe_cross_origin_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {k: v for k, v in headers.items() if k.lower() in _SAFE_CROSS_ORIGIN_HEADERS}


def _set_header_case_insensitive(headers: dict[str, str], name: str, value: str) -> None:
    target_lower = name.lower()
    for existing in list(headers):
        if existing.lower() == target_lower:
            del headers[existing]
    headers[name] = value


def _delete_header_case_insensitive(headers: dict[str, str], name: str) -> None:
    target_lower = name.lower()
    for existing in list(headers):
        if existing.lower() == target_lower:
            del headers[existing]


def _get_header_case_insensitive(headers: Mapping[str, str], name: str) -> str:
    target_lower = name.lower()
    for existing, value in headers.items():
        if existing.lower() == target_lower:
            return value
    return ""


def _has_header_case_insensitive(headers: Mapping[str, str], name: str) -> bool:
    target_lower = name.lower()
    return any(existing.lower() == target_lower for existing in headers)


def _format_host_header(target: NormalizedRequestTarget) -> str:
    host = (
        f"[{target.host}]"
        if ":" in target.host and not target.host.startswith("[")
        else target.host
    )
    default_port = 443 if target.scheme == "https" else 80
    return host if target.port == default_port else f"{host}:{target.port}"


def _build_pinned_url(target: NormalizedRequestTarget, ip_str: str) -> str:
    parsed = urllib.parse.urlsplit(target.url)
    host = f"[{ip_str}]" if ":" in ip_str and not ip_str.startswith("[") else ip_str
    default_port = 443 if target.scheme == "https" else 80
    netloc = host if target.port == default_port else f"{host}:{target.port}"
    return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, ""))


def _safe_origin_label(raw_url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(raw_url)
    except ValueError:
        return "<redirect>"
    if not parsed.scheme or not parsed.hostname:
        return "<redirect>"
    host = parsed.hostname.lower()
    port_part = ""
    try:
        if parsed.port is not None:
            port_part = f":{parsed.port}"
    except ValueError:
        port_part = ""
    return f"{parsed.scheme.lower()}://{host}{port_part}<path>"


class TransportClient:
    """Single hardened HTTP client enforcing URL policy, budgets, redirects, ETag, and WAF stop."""

    def __init__(
        self,
        policy: TransportPolicy,
        clock: Clock,
        ledger: BudgetLedger | None = None,
        *,
        on_unauthorized: Callable[[], Awaitable[bool]] | None = None,
        httpx_transport: httpx.AsyncBaseTransport | None = None,
        dns_resolver: DnsResolver | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
        credential_id: str = "",
        cache: ConditionalGetCache | None = None,
        waf_state: dict[str, datetime] | None = None,
        waf_store: WafBreakerStore | None = None,
        on_auth_failed: Callable[[str, int, datetime], None] | None = None,
        user_agent_version: str = __version__,
    ) -> None:
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)

        self._policy = policy
        self._clock = clock
        self._ledger: BudgetLedger = ledger if ledger is not None else InMemoryBudgetLedger()
        self._on_unauthorized = on_unauthorized
        self._on_auth_failed = on_auth_failed
        self._dns_resolver = dns_resolver
        self._sleep_fn: Callable[[float], Awaitable[None]] = (
            sleep_fn if sleep_fn is not None else asyncio.sleep
        )
        self._credential_id = credential_id
        self._cache: ConditionalGetCache | None = (
            cache if cache is not None else (ConditionalGetCache() if policy.honor_etag else None)
        )
        self._using_default_transport = httpx_transport is None
        self._user_agent = build_user_agent(user_agent_version, policy.contact)
        self._spacing_lock = asyncio.Lock()
        self._last_request_monotonic: float | None = None
        self._waf_blocked_until: dict[str, datetime] = (
            waf_state if waf_state is not None else _DEFAULT_WAF_STATE
        )
        self._waf_store = waf_store
        # Origin-scoped in-memory cookie store keyed by exact logical (scheme, host, port).
        # httpx always receives _DenyAllCookieJar so DNS-pinned IP URLs never break
        # cookie matching and wildcard Domain=.example.com cookies never leak to siblings.
        self._cookie_store: dict[tuple[str, str, int], dict[str, _StoredCookie]] = {}
        self._client = httpx.AsyncClient(
            follow_redirects=False,
            trust_env=False,
            timeout=policy.timeout_seconds,
            transport=httpx_transport,
        )
        # Replace httpx's internal CookieJar directly (passing cookies= to AsyncClient copies
        # entries into a fresh standard CookieJar instead of retaining _DenyAllCookieJar).
        self._client.cookies.jar = _DenyAllCookieJar()

    @property
    def policy(self) -> TransportPolicy:
        return self._policy

    @property
    def user_agent(self) -> str:
        return self._user_agent

    def set_on_unauthorized(
        self,
        callback: Callable[[], Awaitable[bool]] | None,
    ) -> None:
        """Bind or replace the single-retry unauthorized recovery callback."""
        self._on_unauthorized = callback

    def set_waf_store(self, store: WafBreakerStore | None) -> None:
        """Bind a durable WAF circuit-breaker store (survives restarts)."""
        self._waf_store = store

    def set_on_auth_failed(
        self,
        callback: Callable[[str, int, datetime], None] | None,
    ) -> None:
        """Bind a durable callback invoked on hard-stop AuthFailedError."""
        self._on_auth_failed = callback

    def waf_blocked_until(self, budget_key: str | None = None) -> datetime | None:
        key = self._policy.budget_key if budget_key is None else budget_key
        in_mem = self._waf_blocked_until.get(key)
        persisted = (
            self._waf_store.get_blocked_until(key, self._clock.now())
            if self._waf_store is not None
            else None
        )
        if in_mem is not None and persisted is not None:
            return max(in_mem, persisted)
        return in_mem if in_mem is not None else persisted

    def clear_waf_breaker(self, budget_key: str | None = None) -> None:
        key = self._policy.budget_key if budget_key is None else budget_key
        self._waf_blocked_until.pop(key, None)

    def _cookie_host_allowed(self, host: str) -> bool:
        if not self._policy.use_cookies:
            return False
        if not host:
            return False
        if self._policy.cookie_hosts:
            return host in self._policy.cookie_hosts
        return not self._policy.allowed_hosts or host in self._policy.allowed_hosts

    def _resolve_cookie_origin(
        self,
        domain: str,
        *,
        scheme: str = "https",
        port: int | None = None,
    ) -> tuple[str, str, int] | None:
        cleaned = domain.strip().lstrip(".").lower()
        if not cleaned:
            if len(self._policy.cookie_hosts) == 1:
                cleaned = next(iter(self._policy.cookie_hosts))
            elif len(self._policy.allowed_hosts) == 1:
                cleaned = next(iter(self._policy.allowed_hosts))
            else:
                return None
        resolved_port = port if port is not None else (443 if scheme == "https" else 80)
        if self._policy.allowed_origins:
            matching = [o for o in self._policy.allowed_origins if o[1] == cleaned]
            if len(matching) == 1 and port is None:
                return matching[0]
        return (scheme.lower(), cleaned, resolved_port)

    def _purge_expired_cookies(self, origin: tuple[str, str, int]) -> dict[str, _StoredCookie]:
        jar = self._cookie_store.get(origin)
        if not jar:
            return {}
        now_utc = self._clock.now().astimezone(UTC)
        expired_names = [
            name
            for name, entry in jar.items()
            if entry.expires_at is not None and entry.expires_at <= now_utc
        ]
        for name in expired_names:
            jar.pop(name, None)
        if not jar:
            self._cookie_store.pop(origin, None)
            return {}
        return jar

    def clear_cookies(self) -> None:
        self._cookie_store.clear()

    def set_cookie(
        self,
        name: str,
        value: str,
        *,
        domain: str = "",
        path: str = "/",
        scheme: str = "https",
        port: int | None = None,
        expires_at: datetime | None = None,
    ) -> None:
        del path
        if not self._policy.use_cookies:
            raise ValueError("Cookies are disabled by TransportPolicy.use_cookies=False")
        origin = self._resolve_cookie_origin(domain, scheme=scheme, port=port)
        if origin is None:
            raise ValueError("Explicit domain is required when multiple hosts are allowed")
        if not self._cookie_host_allowed(origin[1]):
            raise ValueError(f"Cookie host {origin[1]!r} is not permitted by TransportPolicy")
        exp_utc = expires_at.astimezone(UTC) if expires_at is not None else None
        if exp_utc is not None and exp_utc <= self._clock.now().astimezone(UTC):
            jar = self._cookie_store.get(origin)
            if jar is not None:
                jar.pop(name, None)
                if not jar:
                    self._cookie_store.pop(origin, None)
            return
        self._cookie_store.setdefault(origin, {})[name] = _StoredCookie(
            value=value, expires_at=exp_utc
        )

    def _lookup_cookie_entry(
        self,
        name: str,
        *,
        domain: str | None = None,
        scheme: str = "https",
        port: int | None = None,
    ) -> _StoredCookie | None:
        if not self._policy.use_cookies:
            return None
        if domain is not None:
            origin = self._resolve_cookie_origin(domain, scheme=scheme, port=port)
            if origin is None:
                return None
            return self._purge_expired_cookies(origin).get(name)
        if len(self._cookie_store) == 1:
            only_origin = next(iter(self._cookie_store))
            return self._purge_expired_cookies(only_origin).get(name)
        default_origin = self._resolve_cookie_origin("", scheme=scheme, port=port)
        if default_origin is not None:
            return self._purge_expired_cookies(default_origin).get(name)
        for origin in sorted(self._cookie_store):
            entry = self._purge_expired_cookies(origin).get(name)
            if entry is not None:
                return entry
        return None

    def get_cookie(
        self,
        name: str,
        *,
        domain: str | None = None,
        scheme: str = "https",
        port: int | None = None,
    ) -> str | None:
        entry = self._lookup_cookie_entry(name, domain=domain, scheme=scheme, port=port)
        return entry.value if entry is not None else None

    def get_cookie_expiry(
        self,
        name: str,
        *,
        domain: str | None = None,
        scheme: str = "https",
        port: int | None = None,
    ) -> datetime | None:
        entry = self._lookup_cookie_entry(name, domain=domain, scheme=scheme, port=port)
        return entry.expires_at if entry is not None else None

    def _extract_set_cookies(
        self,
        origin: tuple[str, str, int],
        set_cookie_headers: list[str],
    ) -> None:
        host = origin[1]
        if not set_cookie_headers or not self._cookie_host_allowed(host):
            return
        now_utc = self._clock.now().astimezone(UTC)
        jar = self._cookie_store.setdefault(origin, {})
        for raw_header in set_cookie_headers:
            parsed: http.cookies.SimpleCookie = http.cookies.SimpleCookie()
            try:
                parsed.load(raw_header)
            except http.cookies.CookieError:
                continue
            for name, morsel in parsed.items():
                cookie_domain = str(morsel["domain"] or "").strip().lstrip(".").lower()
                if (
                    cookie_domain
                    and cookie_domain != host
                    and not host.endswith(f".{cookie_domain}")
                ):
                    continue
                max_age = str(morsel["max-age"] or "").strip()
                expires = str(morsel["expires"] or "").strip()
                expired = False
                expires_at: datetime | None = None
                if max_age.lstrip("-").isdigit():
                    max_age_secs = int(max_age)
                    if max_age_secs <= 0:
                        expired = True
                    else:
                        expires_at = now_utc + timedelta(seconds=max_age_secs)
                elif expires:
                    try:
                        exp_dt = parsedate_to_datetime(expires)
                        if exp_dt.tzinfo is None or exp_dt.utcoffset() is None:
                            exp_dt = exp_dt.replace(tzinfo=UTC)
                        exp_utc = exp_dt.astimezone(UTC)
                        if exp_utc <= now_utc:
                            expired = True
                        else:
                            expires_at = exp_utc
                    except (TypeError, ValueError):
                        expired = False
                if expired or not morsel.value:
                    jar.pop(name, None)
                else:
                    jar[name] = _StoredCookie(value=morsel.value, expires_at=expires_at)
        if not jar:
            self._cookie_store.pop(origin, None)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    def _effective_cache_partition(
        self,
        headers: Mapping[str, str],
        *,
        origin: tuple[str, str, int] | None = None,
        send_cookies: bool = True,
    ) -> str | None:
        auth = _get_header_case_insensitive(headers, "authorization")
        cookie_hdr = _get_header_case_insensitive(headers, "cookie")
        jar_items: tuple[tuple[str, str, str], ...] = ()
        if (
            self._policy.use_cookies
            and send_cookies
            and origin is not None
            and self._cookie_host_allowed(origin[1])
        ):
            origin_cookies = self._purge_expired_cookies(origin)
            origin_label = f"{origin[0]}://{origin[1]}:{origin[2]}"
            jar_items = tuple(sorted((origin_label, k, v.value) for k, v in origin_cookies.items()))
        if not self._credential_id and (auth or cookie_hdr or jar_items):
            # Bind cache strictly to effective credential state.
            material = f"auth={auth}\x1fcookie={cookie_hdr}\x1fjar={jar_items!r}"
            return hash_credential_key(material)
        material = (
            f"id={self._credential_id}\x1fauth={auth}\x1fcookie={cookie_hdr}\x1fjar={jar_items!r}"
        )
        return hash_credential_key(material)

    def _check_waf_breaker(self) -> None:
        now = self._clock.now()
        blocked_until = self.waf_blocked_until(self._policy.budget_key)
        if blocked_until is not None and now < blocked_until:
            raise WafChallengeError(self._policy.budget_key, 403, blocked_until)

    def _trip_waf_breaker(self, status_code: int) -> WafChallengeError:
        now = self._clock.now()
        retry_until = now + timedelta(hours=WAF_BREAKER_HOURS)
        self._waf_blocked_until[self._policy.budget_key] = retry_until
        if self._waf_store is not None:
            self._waf_store.set_blocked_until(self._policy.budget_key, retry_until, now)
        return WafChallengeError(self._policy.budget_key, status_code, retry_until)

    def _narrow_policy_hosts(
        self, allowed_hosts_override: frozenset[str] | None
    ) -> TransportPolicy:
        if allowed_hosts_override is None:
            return self._policy
        lowered = frozenset(h.lower() for h in allowed_hosts_override)
        if not lowered or not lowered.issubset(self._policy.allowed_hosts):
            raise ValueError(
                "allowed_hosts_override must be a non-empty subset of TransportPolicy.allowed_hosts"
            )
        narrowed_origins = frozenset(o for o in self._policy.allowed_origins if o[1] in lowered)
        return replace(
            self._policy,
            allowed_hosts=lowered,
            allowed_origins=narrowed_origins,
        )

    async def _enforce_min_spacing(self) -> None:
        min_spacing_ms = self._policy.quota.min_spacing_ms
        if min_spacing_ms <= 0:
            return
        async with self._spacing_lock:
            now_mono = self._clock.monotonic()
            if self._last_request_monotonic is not None:
                elapsed_ms = (now_mono - self._last_request_monotonic) * 1000.0
                remaining_ms = min_spacing_ms - elapsed_ms
                if remaining_ms > 0:
                    await self._sleep_fn(remaining_ms / 1000.0)
                    now_mono = self._clock.monotonic()
            self._last_request_monotonic = now_mono

    def _charge_budget(self, lane: BudgetLane) -> None:
        decision = self._ledger.consume(
            budget_key=self._policy.budget_key,
            now=self._clock.now(),
            quota=self._policy.quota,
            lane=lane,
        )
        if not decision.allowed:
            raise BudgetExhaustedError(
                self._policy.budget_key,
                lane,
                decision.window,
                decision.retry_after_seconds,
            )

    async def _send_single_hop(
        self,
        method: HttpMethod,
        target: NormalizedRequestTarget,
        *,
        lane: BudgetLane,
        headers: dict[str, str],
        content: bytes | None,
        json_body: object | None,
        send_cookies: bool = True,
    ) -> tuple[int, dict[str, str], bytes, CachedResponse | None, str | None]:
        self._check_waf_breaker()
        await self._enforce_min_spacing()
        self._check_waf_breaker()
        self._charge_budget(lane)

        hop_headers = dict(headers)
        _delete_header_case_insensitive(hop_headers, "Host")
        _set_header_case_insensitive(hop_headers, "User-Agent", self._user_agent)
        _set_header_case_insensitive(hop_headers, "Accept-Encoding", "identity")

        if (
            send_cookies
            and self._cookie_host_allowed(target.host)
            and not _has_header_case_insensitive(hop_headers, "Cookie")
        ):
            origin_cookies = self._purge_expired_cookies(target.origin_tuple)
            if origin_cookies:
                cookie_header = "; ".join(
                    f"{k}={v.value}" for k, v in sorted(origin_cookies.items())
                )
                _set_header_case_insensitive(hop_headers, "Cookie", cookie_header)

        cached: CachedResponse | None = None
        cache_partition: str | None = None
        caller_supplied_validator = _has_header_case_insensitive(
            hop_headers, "If-None-Match"
        ) or _has_header_case_insensitive(hop_headers, "If-Modified-Since")
        if (
            method == "GET"
            and self._policy.honor_etag
            and self._cache is not None
            and not caller_supplied_validator
        ):
            cache_partition = self._effective_cache_partition(
                hop_headers,
                origin=target.origin_tuple,
                send_cookies=send_cookies,
            )
            if cache_partition is not None:
                candidate = self._cache.get(cache_partition, target.url)
                if candidate is not None and (candidate.etag or candidate.last_modified):
                    cached = candidate
                    if candidate.etag:
                        hop_headers["If-None-Match"] = candidate.etag
                    if candidate.last_modified:
                        hop_headers["If-Modified-Since"] = candidate.last_modified

        wire_url = target.url
        extensions: dict[str, object] = {}
        if self._using_default_transport and target.resolved_ips:
            wire_url = _build_pinned_url(target, target.resolved_ips[0])
            _set_header_case_insensitive(hop_headers, "Host", _format_host_header(target))
            if target.scheme == "https":
                extensions["sni_hostname"] = target.host

        max_bytes = self._policy.max_response_bytes
        buf = bytearray()

        try:
            async with self._client.stream(
                method,
                wire_url,
                headers=hop_headers,
                content=content,
                json=json_body,
                extensions=extensions or None,
            ) as resp:
                status_code = resp.status_code
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                set_cookie_headers = resp.headers.get_list("set-cookie")

                if detect_waf_headers(status_code, resp_headers):
                    raise self._trip_waf_breaker(status_code)

                if send_cookies:
                    self._extract_set_cookies(target.origin_tuple, set_cookie_headers)

                content_encoding = resp_headers.get("content-encoding", "").strip().lower()
                if content_encoding and content_encoding != "identity":
                    raise ResponseTooLargeError(self._policy.budget_key, max_bytes)

                content_length_raw = resp_headers.get("content-length")
                if content_length_raw is not None:
                    stripped_len = content_length_raw.strip()
                    if stripped_len.isdigit() and int(stripped_len) > max_bytes:
                        raise ResponseTooLargeError(self._policy.budget_key, max_bytes)

                async for chunk in resp.aiter_bytes():
                    if len(buf) + len(chunk) > max_bytes:
                        raise ResponseTooLargeError(self._policy.budget_key, max_bytes)
                    buf.extend(chunk)
        except httpx.HTTPError as exc:
            raise TransportNetworkError(self._policy.budget_key, type(exc).__name__) from exc

        return (status_code, resp_headers, bytes(buf), cached, cache_partition)

    async def request(
        self,
        method: HttpMethod,
        url: str,
        *,
        lane: BudgetLane = "interactive",
        headers: Mapping[str, str] | None = None,
        headers_factory: Callable[[], Mapping[str, str]] | None = None,
        content: bytes | None = None,
        json: object | None = None,
        send_cookies: bool = True,
        allow_auth_retry: bool = True,
        allowed_hosts_override: frozenset[str] | None = None,
    ) -> TransportResponse:
        """Issue an HTTP request with full URL normalization, budgets, redirects, and WAF stop."""
        self._check_waf_breaker()
        effective_policy = self._narrow_policy_hosts(allowed_hosts_override)
        retried_auth = False
        has_body = content is not None or json is not None

        while True:
            # Re-validate target (including DNS resolution) on initial attempt and every auth retry.
            current_target = check_request_allowed(
                method,
                url,
                effective_policy,
                dns_resolver=self._dns_resolver,
            )
            current_headers = (
                dict(headers_factory())
                if headers_factory is not None
                else (dict(headers) if headers is not None else {})
            )
            redirects = 0
            retried_429 = False

            while True:
                (
                    status_code,
                    resp_headers,
                    body,
                    cached,
                    cache_partition,
                ) = await self._send_single_hop(
                    method,
                    current_target,
                    lane=lane,
                    headers=current_headers,
                    content=content,
                    json_body=json,
                    send_cookies=send_cookies,
                )

                if status_code == 304 and method == "GET" and cached is not None:
                    return TransportResponse(
                        status_code=cached.status_code,
                        url=current_target.url,
                        headers=dict(cached.headers),
                        body=cached.body,
                        from_cache=True,
                    )

                if status_code in _REDIRECT_STATUSES:
                    location = resp_headers.get("location", "")
                    safe_loc = _safe_origin_label(location)
                    if method not in ("GET", "HEAD"):
                        raise ForbiddenRedirectError(method, safe_loc)
                    if not location or redirects >= self._policy.max_get_redirects:
                        raise ForbiddenRedirectError(method, safe_loc)

                    next_raw_url = urllib.parse.urljoin(current_target.url, location)
                    next_target = check_request_allowed(
                        method,
                        next_raw_url,
                        effective_policy,
                        dns_resolver=self._dns_resolver,
                    )

                    if next_target.origin_tuple != current_target.origin_tuple:
                        if (
                            (self._policy.use_cookies and send_cookies)
                            or has_body
                            or _has_credential_header(current_headers)
                        ):
                            raise ForbiddenRedirectError(method, next_target.origin)
                        current_headers = _filter_safe_cross_origin_headers(current_headers)
                        content = None
                        json = None

                    current_target = next_target
                    redirects += 1
                    continue

                if detect_waf_challenge(status_code, resp_headers, body):
                    raise self._trip_waf_breaker(status_code)

                if status_code == 429:
                    retry_after = _parse_retry_after_seconds(resp_headers, self._clock.now())
                    if lane == "background":
                        raise BudgetExhaustedError(
                            self._policy.budget_key,
                            lane,
                            "retry_after",
                            retry_after,
                        )
                    if not retried_429:
                        wait_seconds = min(retry_after, MAX_INTERACTIVE_RETRY_AFTER_SECONDS)
                        if wait_seconds > 0:
                            await self._sleep_fn(float(wait_seconds))
                        retried_429 = True
                        continue
                    raise TransportHttpError(429, f"HTTP 429 after Retry-After ({retry_after}s)")

                if status_code in (401, 403):
                    if not allow_auth_retry:
                        raise TransportHttpError(status_code, "Unauthenticated host HTTP error")
                    if (
                        not self._policy.allow_unauthorized_retry
                        or self._on_unauthorized is None
                        or retried_auth
                    ):
                        self.clear_cookies()
                        if self._on_auth_failed is not None:
                            self._on_auth_failed(
                                self._policy.budget_key, status_code, self._clock.now()
                            )
                        raise AuthFailedError(self._policy.budget_key, status_code)

                    retried_auth = True
                    try:
                        recovered = await self._on_unauthorized()
                    except (WafChallengeError, BudgetExhaustedError, TransportNetworkError):
                        raise
                    except Exception as exc:
                        self.clear_cookies()
                        if self._on_auth_failed is not None:
                            self._on_auth_failed(
                                self._policy.budget_key, status_code, self._clock.now()
                            )
                        raise AuthFailedError(self._policy.budget_key, status_code) from exc

                    if not recovered:
                        self.clear_cookies()
                        if self._on_auth_failed is not None:
                            self._on_auth_failed(
                                self._policy.budget_key, status_code, self._clock.now()
                            )
                        raise AuthFailedError(self._policy.budget_key, status_code)

                    break

                if (
                    method == "GET"
                    and self._policy.honor_etag
                    and self._cache is not None
                    and cache_partition is not None
                    and 200 <= status_code < 300
                ):
                    etag = resp_headers.get("etag")
                    last_modified = resp_headers.get("last-modified")
                    if etag or last_modified:
                        self._cache.put(
                            cache_partition,
                            current_target.url,
                            CachedResponse(
                                etag=etag,
                                last_modified=last_modified,
                                status_code=status_code,
                                headers=tuple(resp_headers.items()),
                                body=body,
                            ),
                        )

                return TransportResponse(
                    status_code=status_code,
                    url=current_target.url,
                    headers=resp_headers,
                    body=body,
                    from_cache=False,
                )

    async def get(
        self,
        url: str,
        *,
        lane: BudgetLane = "interactive",
        headers: Mapping[str, str] | None = None,
        headers_factory: Callable[[], Mapping[str, str]] | None = None,
        send_cookies: bool = True,
        allow_auth_retry: bool = True,
        allowed_hosts_override: frozenset[str] | None = None,
    ) -> TransportResponse:
        return await self.request(
            "GET",
            url,
            lane=lane,
            headers=headers,
            headers_factory=headers_factory,
            send_cookies=send_cookies,
            allow_auth_retry=allow_auth_retry,
            allowed_hosts_override=allowed_hosts_override,
        )

    async def head(
        self,
        url: str,
        *,
        lane: BudgetLane = "interactive",
        headers: Mapping[str, str] | None = None,
        headers_factory: Callable[[], Mapping[str, str]] | None = None,
        send_cookies: bool = True,
    ) -> TransportResponse:
        return await self.request(
            "HEAD",
            url,
            lane=lane,
            headers=headers,
            headers_factory=headers_factory,
            send_cookies=send_cookies,
        )

    async def post(
        self,
        url: str,
        *,
        lane: BudgetLane = "interactive",
        headers: Mapping[str, str] | None = None,
        headers_factory: Callable[[], Mapping[str, str]] | None = None,
        content: bytes | None = None,
        json: object | None = None,
        send_cookies: bool = True,
    ) -> TransportResponse:
        return await self.request(
            "POST",
            url,
            lane=lane,
            headers=headers,
            headers_factory=headers_factory,
            content=content,
            json=json,
            send_cookies=send_cookies,
        )

    async def put(
        self,
        url: str,
        *,
        lane: BudgetLane = "interactive",
        headers: Mapping[str, str] | None = None,
        headers_factory: Callable[[], Mapping[str, str]] | None = None,
        content: bytes | None = None,
        json: object | None = None,
        send_cookies: bool = True,
    ) -> TransportResponse:
        return await self.request(
            "PUT",
            url,
            lane=lane,
            headers=headers,
            headers_factory=headers_factory,
            content=content,
            json=json,
            send_cookies=send_cookies,
        )

    async def patch(
        self,
        url: str,
        *,
        lane: BudgetLane = "interactive",
        headers: Mapping[str, str] | None = None,
        headers_factory: Callable[[], Mapping[str, str]] | None = None,
        content: bytes | None = None,
        json: object | None = None,
        send_cookies: bool = True,
    ) -> TransportResponse:
        return await self.request(
            "PATCH",
            url,
            lane=lane,
            headers=headers,
            headers_factory=headers_factory,
            content=content,
            json=json,
            send_cookies=send_cookies,
        )

    async def delete(
        self,
        url: str,
        *,
        lane: BudgetLane = "interactive",
        headers: Mapping[str, str] | None = None,
        headers_factory: Callable[[], Mapping[str, str]] | None = None,
        content: bytes | None = None,
        json: object | None = None,
        send_cookies: bool = True,
    ) -> TransportResponse:
        return await self.request(
            "DELETE",
            url,
            lane=lane,
            headers=headers,
            headers_factory=headers_factory,
            content=content,
            json=json,
            send_cookies=send_cookies,
        )
