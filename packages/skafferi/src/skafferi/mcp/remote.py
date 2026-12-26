# SPDX-License-Identifier: Apache-2.0

"""Hardened stdio-to-Streamable-HTTP remote MCP bridge over skafferi.transport (Spec 04 §5.4)."""

import json
import os
import stat
import sys
from pathlib import Path
from urllib.parse import urlsplit

from skafferi.clock import Clock
from skafferi.transport import BudgetQuota, TransportClient, TransportPolicy
from skafferi.transport.errors import TransportError

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def validate_remote_url(url: str) -> str:
    """Require https:// everywhere except loopback (127.0.0.1, ::1, localhost)."""
    cleaned = url.strip()
    parsed = urlsplit(cleaned)
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Remote MCP URL must not contain userinfo credentials")
    host = (parsed.hostname or "").casefold()
    if not host:
        raise ValueError("Remote MCP URL must include a hostname")
    if parsed.scheme == "https":
        return cleaned
    if parsed.scheme == "http" and host in _LOOPBACK_HOSTS:
        return cleaned
    raise ValueError("Remote MCP URL must use https:// (http:// is allowed only for loopback)")


def load_remote_token_file(path: Path) -> str:
    """Read bearer token from a regular 0600 file owned by the current user (no symlinks)."""
    try:
        st = path.lstat()
    except OSError as exc:
        raise ValueError(f"Cannot read token file {path}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Token file must be a regular non-symlink file: {path}")
    if st.st_uid != os.geteuid():
        raise ValueError(f"Token file must be owned by current user: {path}")
    if (st.st_mode & 0o077) != 0:
        raise ValueError(f"Token file permissions must be 0600 or stricter: {path}")
    token = path.read_text(encoding="utf-8").strip()
    if not token:
        raise ValueError(f"Token file is empty: {path}")
    return token


def _build_remote_transport_policy(url: str) -> TransportPolicy:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").casefold()
    scheme = parsed.scheme.casefold()
    default_port = 443 if scheme == "https" else 80
    port = parsed.port or default_port
    origin = f"{scheme}://{host}:{port}"
    path = parsed.path.rstrip("/") or "/mcp"
    is_loopback = host in _LOOPBACK_HOSTS
    return TransportPolicy(
        budget_key=f"mcp_remote:{host}",
        allowed_hosts=frozenset({host}),
        allowed_origins=frozenset({(scheme, host, port)}),
        allowed_mutations=(("POST", origin, f"^{path}$"),),
        allow_loopback_http=is_loopback,
        allow_private_ips=is_loopback,
        allow_unauthorized_retry=False,
        honor_etag=False,
        use_cookies=False,
        max_get_redirects=0,
        timeout_seconds=60.0,
        quota=BudgetQuota(per_minute=60, per_hour=600, per_day=3000),
    )


def _extract_jsonrpc_id(raw_line: str) -> object:
    try:
        parsed = json.loads(raw_line)
        if isinstance(parsed, dict):
            return parsed.get("id")
    except ValueError:
        pass
    return None


def _jsonrpc_error_frame(req_id: object, message: str) -> str:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32000, "message": message},
        },
        ensure_ascii=False,
    )


def _unwrap_sse_frames(body_text: str) -> list[str]:
    frames: list[str] = []
    data_lines: list[str] = []
    for raw_line in body_text.splitlines():
        if raw_line == "":
            if data_lines:
                payload = "\n".join(data_lines).strip()
                if payload:
                    frames.append(payload)
                data_lines = []
            continue
        if raw_line.startswith("data:"):
            data_lines.append(raw_line[5:].lstrip())
    if data_lines:
        payload = "\n".join(data_lines).strip()
        if payload:
            frames.append(payload)
    return frames


async def forward_jsonrpc_line(
    transport: TransportClient,
    *,
    url: str,
    token: str,
    line: str,
) -> list[str]:
    """Forward one newline-delimited JSON-RPC frame over Streamable HTTP."""
    req_id = _extract_jsonrpc_id(line)
    try:
        payload = json.loads(line)
    except ValueError as exc:
        return [_jsonrpc_error_frame(req_id, f"Invalid JSON-RPC input: {exc}")]

    try:
        resp = await transport.request(
            "POST",
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
            json=payload,
            lane="interactive",
        )
    except TransportError as exc:
        return [_jsonrpc_error_frame(req_id, f"Remote transport error ({type(exc).__name__})")]

    if resp.status_code == 202 or not resp.body.strip():
        return []

    ctype = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().casefold()
    body_text = resp.body.decode("utf-8", errors="replace").strip()

    if resp.status_code >= 400:
        return [_jsonrpc_error_frame(req_id, f"Remote HTTP {resp.status_code}")]

    if ctype == "application/json":
        return [body_text]
    if ctype == "text/event-stream":
        return _unwrap_sse_frames(body_text)
    return [_jsonrpc_error_frame(req_id, f"Unexpected remote Content-Type: {ctype or 'missing'}")]


async def run_mcp_remote(
    *,
    url: str,
    token_file: Path,
    clock: Clock,
) -> int:
    """Run stdin/stdout JSON-RPC bridge to a remote `skafferi serve` MCP endpoint."""
    validated_url = validate_remote_url(url)
    token = load_remote_token_file(token_file)
    policy = _build_remote_transport_policy(validated_url)
    async with TransportClient(policy, clock=clock) as transport:
        for raw_line in sys.stdin:
            stripped = raw_line.strip()
            if not stripped:
                continue
            responses = await forward_jsonrpc_line(
                transport, url=validated_url, token=token, line=stripped
            )
            for out_frame in responses:
                sys.stdout.write(out_frame + "\n")
                sys.stdout.flush()
    return 0
