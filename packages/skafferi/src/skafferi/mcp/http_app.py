# SPDX-License-Identifier: Apache-2.0

"""Hardened Streamable HTTP ASGI app, Bearer auth, DNS rebinding guard, and /health."""

from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
from typing import cast

from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from skafferi import __version__
from skafferi.mcp.registry import ALL_SCOPES, McpScope
from skafferi.mcp.server import McpRuntime, build_mcp_server
from skafferi.store.ops import authenticate_api_token

SCHEMA_VERSION = 1

MAX_HTTP_BODY_BYTES = 64 * 1024
MAX_HTTP_SESSIONS = 64

_CURRENT_TOKEN_ID: ContextVar[str] = ContextVar("_CURRENT_TOKEN_ID", default="anonymous")

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "[::1]", "::1"})
_LOOPBACK_PEER_IPS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})
_BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})


def _is_loopback_peer(scope: Scope) -> bool:
    """Return True when ASGI client peer is loopback (or absent in in-memory ASGI tests)."""
    client = scope.get("client")
    if client is None:
        return True
    if isinstance(client, (tuple, list)) and client:
        peer_ip = str(client[0]).strip().casefold()
        return peer_ip in _LOOPBACK_PEER_IPS
    return False


def _normalize_host_header(raw_host: str) -> str:
    return raw_host.strip().casefold()


def _is_loopback_host(host_header: str) -> bool:
    normalized = _normalize_host_header(host_header)
    if normalized in _LOOPBACK_HOSTS:
        return True
    if normalized.startswith("[::1]:"):
        return normalized[6:].isdigit()
    if ":" in normalized:
        host_part, port_part = normalized.rsplit(":", 1)
        return host_part in ("127.0.0.1", "localhost") and port_part.isdigit()
    return False


def _host_matches_allowlist(host_header: str, allowed_hosts: frozenset[str]) -> bool:
    normalized = _normalize_host_header(host_header)
    if not normalized:
        return False
    if normalized in allowed_hosts:
        return True
    # Match wildcard port patterns like "127.0.0.1:*" or "skafferi.example.invalid:*"
    if ":" in normalized and not normalized.endswith("]"):
        host_only = normalized.rsplit(":", 1)[0]
        if f"{host_only}:*" in allowed_hosts:
            return True
    return False


def _header_value(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", ()):
        if isinstance(key, bytes) and isinstance(value, bytes) and key.lower() == name:
            return value.decode("latin-1")
    return None


async def _send_json_error(
    send: Send,
    *,
    status_code: int,
    code: str,
    message: str,
    headers: dict[str, str] | None = None,
) -> None:
    response = JSONResponse(
        {"error": {"code": code, "message": message}},
        status_code=status_code,
        headers=headers,
    )
    await response(cast(Scope, {"type": "http"}), _noop_receive, send)


async def _noop_receive() -> Message:
    return {"type": "http.request", "body": b"", "more_body": False}


class _BodyTooLargeError(Exception):
    """Internal sentinel raised when streamed request body exceeds MAX_HTTP_BODY_BYTES."""


class _HttpTransportGuard:
    """ASGI middleware enforcing 64 KiB body cap, Host/Origin DNS rebinding, and /health."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        allowed_hosts: Sequence[str],
        allowed_origins: Sequence[str] = (),
        max_body_bytes: int = MAX_HTTP_BODY_BYTES,
    ) -> None:
        normalized_hosts = frozenset(h.strip().casefold() for h in allowed_hosts if h.strip())
        if not normalized_hosts:
            raise ValueError("allowed_hosts must be non-empty when DNS rebinding guard is active")
        self._app = app
        self._allowed_hosts = normalized_hosts
        self._allowed_origins = frozenset(
            o.strip().casefold() for o in allowed_origins if o.strip()
        )
        self._max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        method = str(scope.get("method", "GET")).upper()
        path = str(scope.get("path", ""))
        host = _header_value(scope, b"host") or ""
        origin = _header_value(scope, b"origin")

        # 1. Host & Origin DNS rebinding protection with explicit loopback /health exemption.
        is_health_loopback = (
            method == "GET"
            and path == "/health"
            and _is_loopback_host(host)
            and _is_loopback_peer(scope)
        )
        if not is_health_loopback and not _host_matches_allowlist(host, self._allowed_hosts):
            await _send_json_error(
                send,
                status_code=421,
                code="mcp.invalid_host",
                message="Host header not in allowed_hosts",
            )
            return

        if origin is not None and origin.strip().casefold() not in self._allowed_origins:
            await _send_json_error(
                send,
                status_code=403,
                code="mcp.invalid_origin",
                message="Origin header not in allowed_origins",
            )
            return

        # 2. Enforce 64 KiB body limit across ALL routes.
        content_length_raw = _header_value(scope, b"content-length")
        if method in _BODY_METHODS:
            if content_length_raw is None:
                await _send_json_error(
                    send,
                    status_code=400,
                    code="mcp.missing_content_length",
                    message="Content-Length header is required",
                )
                return
            try:
                declared_len = int(content_length_raw.strip())
            except ValueError:
                await _send_json_error(
                    send,
                    status_code=400,
                    code="mcp.invalid_content_length",
                    message="Invalid Content-Length header",
                )
                return
            if declared_len < 0:
                await _send_json_error(
                    send,
                    status_code=400,
                    code="mcp.invalid_content_length",
                    message="Negative Content-Length header",
                )
                return
            if declared_len > self._max_body_bytes:
                await _send_json_error(
                    send,
                    status_code=413,
                    code="mcp.body_too_large",
                    message=f"Request body exceeds {self._max_body_bytes} bytes",
                )
                return
        elif content_length_raw is not None:
            try:
                declared_len = int(content_length_raw.strip())
            except ValueError:
                await _send_json_error(
                    send,
                    status_code=400,
                    code="mcp.invalid_content_length",
                    message="Invalid Content-Length header",
                )
                return
            if declared_len < 0:
                await _send_json_error(
                    send,
                    status_code=400,
                    code="mcp.invalid_content_length",
                    message="Negative Content-Length header",
                )
                return
            if declared_len > self._max_body_bytes:
                await _send_json_error(
                    send,
                    status_code=413,
                    code="mcp.body_too_large",
                    message=f"Request body exceeds {self._max_body_bytes} bytes",
                )
                return

        # Buffer/track streaming chunks in bounded_receive to prevent chunked overflow.
        bytes_seen = 0
        response_started = False

        async def _bounded_receive() -> Message:
            nonlocal bytes_seen
            msg = await receive()
            if msg.get("type") == "http.request":
                chunk = msg.get("body", b"")
                if isinstance(chunk, (bytes, bytearray)):
                    bytes_seen += len(chunk)
                    if bytes_seen > self._max_body_bytes:
                        raise _BodyTooLargeError()
            return msg

        async def _tracking_send(msg: Message) -> None:
            nonlocal response_started
            if msg.get("type") == "http.response.start":
                response_started = True
            await send(msg)

        try:
            await self._app(scope, _bounded_receive, _tracking_send)
        except _BodyTooLargeError:
            if not response_started:
                await _send_json_error(
                    send,
                    status_code=413,
                    code="mcp.body_too_large",
                    message=f"Request body exceeds {self._max_body_bytes} bytes",
                )


def validate_oauth_settings(
    *,
    oauth_enabled: bool,
    resource_server_url: str | None = None,
    validate_token_resource: bool = False,
) -> None:
    """Fail closed at startup if optional OAuth lacks RFC 8707 resource validation."""
    if oauth_enabled and (not resource_server_url or not validate_token_resource):
        raise ValueError(
            "OAuth mode requires resource_server_url to be set AND validate_token_resource=True"
        )


def build_tombstone_app(
    *,
    allowed_hosts: Sequence[str] = ("127.0.0.1:*", "localhost:*"),
    allowed_origins: Sequence[str] = (),
    moved_to_hint: str | None = None,
) -> ASGIApp:
    """Build decommissioned tombstone ASGI app (Spec 01 §4.3, Spec 04 §6.2)."""
    del moved_to_hint  # Never leak operator move hints in unauthenticated HTTP responses.

    async def _health(_request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "status": "decommissioned",
                "schema": SCHEMA_VERSION,
                "version": __version__,
            },
            status_code=200,
        )

    async def _fallback(_request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "error": {
                    "code": "instance.decommissioned",
                    "message": "Instance is decommissioned",
                }
            },
            status_code=503,
        )

    app = Starlette(
        routes=[
            Route("/health", _health, methods=["GET"]),
            Route("/{path:path}", _fallback, methods=["GET", "POST", "PUT", "PATCH", "DELETE"]),
        ]
    )
    return _HttpTransportGuard(
        app,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )


def build_mcp_http_app(
    runtime: McpRuntime,
    *,
    allowed_hosts: Sequence[str],
    allowed_origins: Sequence[str] = (),
    oauth_enabled: bool = False,
    resource_server_url: str | None = None,
    validate_token_resource: bool = False,
    is_decommissioned: Callable[[], bool] | None = None,
    read_runtime: McpRuntime | None = None,
) -> ASGIApp:
    """Build hardened Streamable HTTP Starlette app for /mcp and /health."""
    validate_oauth_settings(
        oauth_enabled=oauth_enabled,
        resource_server_url=resource_server_url,
        validate_token_resource=validate_token_resource,
    )
    if not allowed_hosts:
        raise ValueError("allowed_hosts must be non-empty")

    # Disable SDK-level duplicate DNS check only inside inner manager since _HttpTransportGuard
    # validates Host & Origin uniformly across all routes including /health loopback exemption.
    sdk_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(allowed_hosts),
        allowed_origins=list(allowed_origins),
    )

    managers: dict[McpScope, StreamableHTTPSessionManager] = {}
    for scope_lit in sorted(ALL_SCOPES):
        scope_runtime = read_runtime if (scope_lit == "mcp_read" and read_runtime) else runtime
        srv = build_mcp_server(
            scope_runtime,
            scope=scope_lit,
            bucket_key_getter=lambda: f"tok:{_CURRENT_TOKEN_ID.get()}",
            token_id_getter=lambda: _CURRENT_TOKEN_ID.get(),
        )
        managers[scope_lit] = StreamableHTTPSessionManager(
            app=srv,
            json_response=True,
            stateless=True,
            security_settings=sdk_security,
            max_request_body_size=MAX_HTTP_BODY_BYTES,
            max_sessions=MAX_HTTP_SESSIONS,
        )

    @asynccontextmanager
    async def _lifespan(_app: Starlette) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            for mgr in managers.values():
                await stack.enter_async_context(mgr.run())
            yield

    async def _health(_request: Request) -> JSONResponse:
        if is_decommissioned is not None and is_decommissioned():
            return JSONResponse(
                {
                    "status": "decommissioned",
                    "schema": SCHEMA_VERSION,
                    "version": __version__,
                },
                status_code=200,
            )
        return JSONResponse(
            {
                "status": "ok",
                "schema": SCHEMA_VERSION,
                "version": __version__,
            },
            status_code=200,
        )

    async def _mcp_asgi(scope: Scope, receive: Receive, send: Send) -> None:
        if is_decommissioned is not None and is_decommissioned():
            await _send_json_error(
                send,
                status_code=503,
                code="instance.decommissioned",
                message="Instance is decommissioned",
            )
            return

        auth_header = _header_value(scope, b"authorization") or ""
        if not auth_header.startswith("Bearer "):
            await _send_json_error(
                send,
                status_code=401,
                code="mcp.unauthorized",
                message="Bearer token required",
                headers={"WWW-Authenticate": "Bearer"},
            )
            return

        raw_token = auth_header[7:].strip()
        tok_rec, auth_status = authenticate_api_token(
            runtime.services.db,
            raw_token=raw_token,
            expected_household_id=runtime.services.guards.household_id,
            now=runtime.services.guards.clock.now(),
        )
        if auth_status == "forbidden":
            await _send_json_error(
                send,
                status_code=403,
                code="mcp.household_mismatch",
                message="Token does not belong to this household",
            )
            return
        if auth_status != "ok" or tok_rec is None:
            await _send_json_error(
                send,
                status_code=401,
                code="mcp.unauthorized",
                message="Invalid, revoked, or expired bearer token",
                headers={"WWW-Authenticate": "Bearer"},
            )
            return

        manager = managers.get(tok_rec.scope)
        if manager is None:
            await _send_json_error(
                send,
                status_code=403,
                code="mcp.invalid_scope",
                message="Unknown token scope",
            )
            return

        ctx_token = _CURRENT_TOKEN_ID.set(tok_rec.token_id)
        try:
            await manager.handle_request(scope, receive, send)
        finally:
            _CURRENT_TOKEN_ID.reset(ctx_token)

    class _McpEndpoint:
        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            await _mcp_asgi(scope, receive, send)

    mcp_endpoint: Callable[[Scope, Receive, Send], Awaitable[None]] = _McpEndpoint()
    inner = Starlette(
        lifespan=_lifespan,
        routes=[
            Route("/health", _health, methods=["GET"]),
            Route("/mcp", mcp_endpoint, methods=["GET", "POST", "DELETE"]),
        ],
    )
    return _HttpTransportGuard(
        inner,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
        max_body_bytes=MAX_HTTP_BODY_BYTES,
    )
