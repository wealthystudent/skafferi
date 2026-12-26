# SPDX-License-Identifier: Apache-2.0

"""Oda Django session manager, configured guard, and JSON transport wrapper (Spec 04 §3.1)."""

import asyncio
import contextvars
import hashlib
import json
import re
import urllib.parse
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Final

from skafferi.providers.context import ProviderContext
from skafferi.providers.errors import ProviderAuthError, ProviderTransientError
from skafferi.transport.client import TransportResponse
from skafferi.transport.errors import (
    AuthFailedError,
    BudgetExhaustedError,
    ForbiddenHostError,
    ForbiddenRedirectError,
    TransportHttpError,
    TransportNetworkError,
    WafChallengeError,
)
from skafferi.transport.policy import BudgetLane, HttpMethod

DEFAULT_ODA_BASE_URL: Final[str] = "https://oda.com"
MAX_IMAGE_BYTES: Final[int] = 1_000_000

_ANONYMOUS_200_PREFIXES: Final[tuple[str, ...]] = (
    "/api/v1/cart",
    "/api/v1/product-lists",
    "/api/v1/slot-picker/",
)

# In-memory process session cache keyed by (base_url, sha256(email)) ->
# (sessionid, csrftoken, session_expires_at). Never serialized to disk.
_SESSIONS: dict[tuple[str, str], tuple[str, str, datetime | None]] = {}


def clear_session_cache() -> None:
    """Clear the process-memory Oda session cache (intended for tests and logout)."""
    _SESSIONS.clear()


def _secret_or_none(ctx: ProviderContext, name: str) -> str | None:
    try:
        raw = ctx.secrets.get(name)
    except KeyError:
        return None
    if raw is None:
        return None
    cleaned = raw.strip()
    return cleaned if cleaned else None


def _hash_email(email: str) -> str:
    return hashlib.sha256(email.encode("utf-8")).hexdigest()


# Task-local recursion guard so concurrent 401s wait on _login_lock instead of failing.
_IN_LOGIN_VAR: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "skafferi_oda_in_login", default=False
)


def _normalize_path(path: str) -> str:
    collapsed = re.sub(r"/+", "/", path or "/")
    return collapsed if collapsed.startswith("/") else f"/{collapsed}"


def _extract_path(url_or_path: str, base_url: str) -> tuple[str, str]:
    """Resolve a relative path or same-origin URL into (full_url, normalized_path)."""
    if url_or_path.startswith(("http://", "https://")):
        parsed = urllib.parse.urlsplit(url_or_path)
        return url_or_path, _normalize_path(parsed.path or "/")
    path = url_or_path if url_or_path.startswith("/") else f"/{url_or_path}"
    full_url = f"{base_url}{path}"
    parsed = urllib.parse.urlsplit(full_url)
    return full_url, _normalize_path(parsed.path or "/")


def _append_query_params(url: str, params: Mapping[str, str | int] | None) -> str:
    if not params:
        return url
    parsed = urllib.parse.urlsplit(url)
    existing = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    merged = [*existing, *((k, str(v)) for k, v in params.items())]
    new_query = urllib.parse.urlencode(merged)
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, new_query, ""))


class OdaSession:
    """Authenticated Oda HTTP session over injected skafferi.transport.TransportClient."""

    def __init__(self, ctx: ProviderContext, *, base_url: str = DEFAULT_ODA_BASE_URL) -> None:
        self._ctx = ctx
        self._base_url = base_url.rstrip("/")
        parsed_base = urllib.parse.urlsplit(self._base_url)
        if not parsed_base.hostname:
            raise ValueError(f"Invalid Oda base_url: {base_url!r}")
        self._base_scheme = (parsed_base.scheme or "https").lower()
        self._base_host = parsed_base.hostname.lower()
        self._base_port = parsed_base.port or (443 if self._base_scheme == "https" else 80)
        self._login_lock = asyncio.Lock()
        self._login_generation = 0
        self._session_verified = False

        # Restore unexpired cached in-memory session when credentials are present.
        creds = self._credentials_or_none()
        if creds is not None and self._ctx.transport.policy.use_cookies:
            cache_key = (self._base_url, _hash_email(creds[0]))
            cached = _SESSIONS.get(cache_key)
            if cached is not None:
                sessionid, csrftoken, expires_at = cached
                now_utc = self._ctx.clock.now().astimezone(UTC)
                if expires_at is not None and expires_at <= now_utc:
                    _SESSIONS.pop(cache_key, None)
                else:
                    self._ctx.transport.set_cookie(
                        "sessionid",
                        sessionid,
                        domain=self._base_host,
                        scheme=self._base_scheme,
                        port=self._base_port,
                        expires_at=expires_at,
                    )
                    if csrftoken:
                        self._ctx.transport.set_cookie(
                            "csrftoken",
                            csrftoken,
                            domain=self._base_host,
                            scheme=self._base_scheme,
                            port=self._base_port,
                        )

        self._ctx.transport.set_on_unauthorized(self._handle_unauthorized)

    @property
    def ctx(self) -> ProviderContext:
        return self._ctx

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def base_host(self) -> str:
        return self._base_host

    def _credentials_or_none(self) -> tuple[str, str] | None:
        email = _secret_or_none(self._ctx, "oda_email")
        password = _secret_or_none(self._ctx, "oda_password")
        if email is None or password is None:
            return None
        return (email, password)

    @property
    def configured(self) -> bool:
        """True iff both oda_email and oda_password are available via scoped secrets."""
        return self._credentials_or_none() is not None

    def require_configured(self) -> tuple[str, str]:
        """Enforce the configured guard before ANY Oda call (including public endpoints)."""
        creds = self._credentials_or_none()
        if creds is None:
            raise ProviderAuthError("Oda credentials (oda_email, oda_password) are not configured")
        return creds

    @property
    def csrf_token(self) -> str:
        return (
            self._ctx.transport.get_cookie(
                "csrftoken",
                domain=self._base_host,
                scheme=self._base_scheme,
                port=self._base_port,
            )
            or ""
        )

    @property
    def is_authenticated(self) -> bool:
        return bool(
            self._ctx.transport.get_cookie(
                "sessionid",
                domain=self._base_host,
                scheme=self._base_scheme,
                port=self._base_port,
            )
        )

    async def _login_internal(
        self,
        *,
        wrap_network_errors: bool,
        skip_if_generation_gt: int | None = None,
    ) -> None:
        email, password = self.require_configured()
        session_key = (self._base_url, _hash_email(email))

        async with self._login_lock:
            if (
                skip_if_generation_gt is not None
                and self._login_generation > skip_if_generation_gt
                and self.is_authenticated
            ):
                return
            token = _IN_LOGIN_VAR.set(True)
            self._session_verified = False
            try:
                _SESSIONS.pop(session_key, None)
                self._ctx.transport.clear_cookies()

                try:
                    await self._ctx.transport.get(
                        f"{self._base_url}/no/user/login/",
                        headers={"Accept": "text/html,application/json"},
                    )
                except TransportNetworkError as exc:
                    if wrap_network_errors:
                        raise ProviderTransientError(
                            "Network error fetching Oda login page"
                        ) from exc
                    raise

                csrf = self.csrf_token
                if not csrf:
                    self._ctx.transport.clear_cookies()
                    raise ProviderAuthError("Oda login page did not yield a csrftoken cookie")

                try:
                    resp = await self._ctx.transport.post(
                        f"{self._base_url}/api/v1/user/login/",
                        json={"username": email, "password": password},
                        headers={
                            "X-CSRFToken": csrf,
                            "Referer": f"{self._base_url}/no/user/login/",
                            "Accept": "application/json",
                        },
                    )
                except AuthFailedError as exc:
                    self._ctx.transport.clear_cookies()
                    raise ProviderAuthError(f"Oda login rejected (HTTP {exc.status_code})") from exc
                except TransportNetworkError as exc:
                    if wrap_network_errors:
                        raise ProviderTransientError("Network error posting Oda login") from exc
                    raise

                sessionid = self._ctx.transport.get_cookie(
                    "sessionid",
                    domain=self._base_host,
                    scheme=self._base_scheme,
                    port=self._base_port,
                )
                session_expiry = self._ctx.transport.get_cookie_expiry(
                    "sessionid",
                    domain=self._base_host,
                    scheme=self._base_scheme,
                    port=self._base_port,
                )
                if resp.status_code >= 400 or not sessionid:
                    self._ctx.transport.clear_cookies()
                    raise ProviderAuthError(
                        f"Oda login failed (HTTP {resp.status_code}, "
                        f"session_present={bool(sessionid)})"
                    )

                final_csrf = self.csrf_token or csrf
                _SESSIONS[session_key] = (sessionid, final_csrf, session_expiry)
                self._login_generation += 1
                self._session_verified = True
            finally:
                _IN_LOGIN_VAR.reset(token)

    async def login(self) -> None:
        """Establish a Django session: GET /no/user/login/ then POST /api/v1/user/login/."""
        await self._login_internal(wrap_network_errors=True)

    async def _handle_unauthorized(self) -> bool:
        """Single-retry callback invoked by TransportClient on 401 or plain Django 403.

        Uses task-local recursion guard + login generation counter so concurrent 401s wait
        for the active login instead of clobbering cookies or tripping AuthFailedError.
        """
        if _IN_LOGIN_VAR.get():
            return False
        if not self.configured:
            return False
        gen_before = self._login_generation
        try:
            await self._login_internal(
                wrap_network_errors=False,
                skip_if_generation_gt=gen_before,
            )
        except (WafChallengeError, BudgetExhaustedError, TransportNetworkError):
            raise
        except ProviderAuthError:
            return False
        return self.is_authenticated

    async def ensure_session(self) -> None:
        """Ensure an active, server-verified Django session before anonymous-200 endpoints."""
        self.require_configured()
        if not self.is_authenticated:
            await self.login()
            return
        if self._session_verified:
            return

        # Restored cached session: verify server-side validity via GET /api/v1/orders/
        # before trusting any anonymous-200 cart/list/slot endpoint.
        try:
            resp = await self._ctx.transport.get(
                f"{self._base_url}/api/v1/orders/",
                headers={
                    "Accept": "application/json",
                    "Referer": f"{self._base_url}/no/",
                },
            )
        except AuthFailedError:
            creds = self._credentials_or_none()
            if creds is not None:
                _SESSIONS.pop((self._base_url, _hash_email(creds[0])), None)
            self._session_verified = False
            raise
        except TransportNetworkError as exc:
            raise ProviderTransientError("Network error verifying Oda session") from exc

        if resp.status_code == 200 and self.is_authenticated:
            self._session_verified = True
            return
        if resp.status_code >= 500:
            raise ProviderTransientError(
                f"Oda upstream error verifying session: {resp.status_code}"
            )
        await self.login()

    async def verify_auth(self) -> bool:
        """Non-mutating credential probe via GET /api/v1/orders/ (Spec 00 §2.1, 04 §3.1)."""
        if not self.configured:
            return False
        try:
            resp = await self._ctx.transport.get(
                f"{self._base_url}/api/v1/orders/",
                headers={
                    "Accept": "application/json",
                    "Referer": f"{self._base_url}/no/",
                },
            )
        except (AuthFailedError, ProviderAuthError):
            self._session_verified = False
            return False
        except TransportNetworkError as exc:
            raise ProviderTransientError("Network error probing Oda auth") from exc
        ok = resp.status_code == 200
        if ok:
            self._session_verified = True
        return ok

    def _needs_proactive_session(self, method: HttpMethod, path: str) -> bool:
        if path.startswith(_ANONYMOUS_200_PREFIXES):
            return True
        return method != "GET" and path.startswith("/api/v1/orders/")

    async def request_raw(
        self,
        method: HttpMethod,
        path_or_url: str,
        *,
        params: Mapping[str, str | int] | None = None,
        json_body: object | None = None,
        content: bytes | None = None,
        extra_headers: Mapping[str, str] | None = None,
        lane: BudgetLane = "interactive",
    ) -> TransportResponse:
        """Execute an authenticated/configured request over TransportClient."""
        self.require_configured()
        full_url, path = _extract_path(path_or_url, self._base_url)
        full_url = _append_query_params(full_url, params)

        if self._needs_proactive_session(method, path):
            await self.ensure_session()

        def _build_headers() -> dict[str, str]:
            hdrs: dict[str, str] = {
                "Accept": "application/json",
                "Referer": f"{self._base_url}/no/",
            }
            if method != "GET":
                hdrs["X-CSRFToken"] = self.csrf_token
            if extra_headers:
                hdrs.update(extra_headers)
            return hdrs

        try:
            resp = await self._ctx.transport.request(
                method,
                full_url,
                lane=lane,
                headers_factory=_build_headers,
                content=content,
                json=json_body,
            )
        except AuthFailedError:
            self._session_verified = False
            creds = self._credentials_or_none()
            if creds is not None:
                _SESSIONS.pop((self._base_url, _hash_email(creds[0])), None)
            raise
        except TransportNetworkError as exc:
            raise ProviderTransientError(f"Oda network error on {method} {path}") from exc

        return resp

    async def request_json(
        self,
        method: HttpMethod,
        path_or_url: str,
        *,
        params: Mapping[str, str | int] | None = None,
        json_body: object | None = None,
        content: bytes | None = None,
        extra_headers: Mapping[str, str] | None = None,
        lane: BudgetLane = "interactive",
        allow_not_found: bool = False,
    ) -> dict[str, object] | None:
        """Issue an Oda API call and normalize empty/array JSON bodies (Spec 00 §2.1)."""
        resp = await self.request_raw(
            method,
            path_or_url,
            params=params,
            json_body=json_body,
            content=content,
            extra_headers=extra_headers,
            lane=lane,
        )

        if resp.status_code == 404 and allow_not_found:
            return None
        if resp.status_code >= 500:
            raise ProviderTransientError(f"Oda upstream error HTTP {resp.status_code}")
        if resp.status_code >= 400:
            raise TransportHttpError(resp.status_code, "Oda HTTP client error")

        if not resp.body or not resp.body.strip():
            return {}
        try:
            parsed: object = json.loads(resp.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProviderTransientError("Oda returned malformed JSON response") from exc

        if isinstance(parsed, dict):
            return {str(k): v for k, v in parsed.items()}
        return {"results": parsed}

    async def fetch_image_bytes(
        self,
        url: str,
        *,
        lane: BudgetLane = "interactive",
    ) -> tuple[bytes, str] | None:
        """Fetch an image strictly from https://images.oda.com/ with cookies & relogin disabled."""
        self.require_configured()
        parsed = urllib.parse.urlsplit(url)
        if (
            parsed.scheme.lower() != "https"
            or (parsed.hostname or "").lower() != "images.oda.com"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port is not None
        ):
            return None
        try:
            resp = await self._ctx.transport.get(
                url,
                lane=lane,
                headers={"Accept": "image/*"},
                send_cookies=False,
                allow_auth_retry=False,
                allowed_hosts_override=frozenset({"images.oda.com"}),
            )
        except (
            TransportNetworkError,
            TransportHttpError,
            ForbiddenHostError,
            ForbiddenRedirectError,
        ):
            return None
        if resp.status_code != 200 or not resp.body or len(resp.body) > MAX_IMAGE_BYTES:
            return None
        raw_ct = resp.headers.get("content-type", "image/jpeg").split(";", 1)[0].strip().lower()
        content_type = raw_ct if raw_ct.startswith("image/") else "image/jpeg"
        return (resp.body, content_type)
