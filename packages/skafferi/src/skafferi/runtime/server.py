# SPDX-License-Identifier: Apache-2.0

"""Async runtime server: serve lease, uvicorn ASGI host, tombstone mode, SIGTERM/SIGHUP."""

import asyncio
import contextlib
import ipaddress
import logging
import signal
from collections.abc import Awaitable, Callable, Iterator

import uvicorn
from starlette.types import ASGIApp

from skafferi.config import load_config
from skafferi.config.home import Home
from skafferi.config.model import AppConfig
from skafferi.runtime.lease import ServeLease
from skafferi.runtime.logging_setup import configure_logging
from skafferi.runtime.scheduler import build_scheduler
from skafferi.services.container import ServiceContainer

_LOGGER = logging.getLogger(__name__)


class _ManagedUvicornServer(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


def parse_bind_address(bind: str) -> tuple[str, int]:
    """Parse 'host:port' or '[ipv6]:port' bind specification."""
    raw = bind.strip()
    if raw.startswith("["):
        end = raw.find("]")
        if end < 0 or end + 2 > len(raw) or raw[end + 1] != ":":
            raise ValueError(f"Invalid IPv6 bind address: {bind}")
        return raw[1:end], int(raw[end + 2 :])
    if ":" not in raw:
        raise ValueError(f"Bind address must include port: {bind}")
    host, port_s = raw.rsplit(":", 1)
    return host, int(port_s)


def non_loopback_bind_warning(host: str) -> str | None:
    """Return a startup warning when `host` is reachable beyond loopback (serve has no TLS)."""
    if host.casefold() == "localhost":
        return None
    try:
        if ipaddress.ip_address(host).is_loopback:
            return None
    except ValueError:
        pass
    return (
        f"MCP server binds non-loopback address {host!r} over plain HTTP (no TLS); "
        "bearer tokens and household data cross the network unencrypted unless a TLS "
        "proxy or private overlay network sits in front"
    )


async def serve_runtime(
    *,
    home: Home,
    config: AppConfig,
    asgi_app: ASGIApp,
    services: ServiceContainer | None,
    drain_hook: Callable[[float], Awaitable[int]] | None = None,
    reload_hook: Callable[[], None] | None = None,
    on_decommissioned: Callable[[], None] | None = None,
    decommissioned: bool = False,
) -> int:
    """Acquire run/serve.lock, run uvicorn + scheduler (or tombstone), drain on SIGTERM."""
    configure_logging(level=config.logging.level, fmt=config.logging.format)
    host, port = parse_bind_address(config.mcp.bind)
    bind_warning = non_loopback_bind_warning(host)
    if bind_warning is not None:
        _LOGGER.warning(bind_warning)

    with ServeLease(home):
        scheduler = None
        in_flight_jobs: set[asyncio.Task[object]] = set()
        if not decommissioned and services is not None:
            scheduler = build_scheduler(
                services,
                on_decommissioned=on_decommissioned,
                in_flight_jobs=in_flight_jobs,
            )
            scheduler.start()

        uv_config = uvicorn.Config(
            app=asgi_app,
            host=host,
            port=port,
            log_config=None,
            access_log=False,
            limit_concurrency=64,
            timeout_graceful_shutdown=5,
        )
        uv_server = _ManagedUvicornServer(uv_config)

        loop = asyncio.get_running_loop()

        def _handle_stop() -> None:
            _LOGGER.info("Shutdown signal received; pausing scheduler and initiating drain")
            if scheduler is not None and scheduler.running:
                scheduler.pause()
            uv_server.should_exit = True

        def _handle_sighup() -> None:
            _LOGGER.info("SIGHUP received; reloading logging config and prompts")
            try:
                reloaded, _prov = load_config(home)
                configure_logging(level=reloaded.logging.level, fmt=reloaded.logging.format)
            except Exception:
                _LOGGER.exception("Failed reloading logging config on SIGHUP")
            if reload_hook is not None:
                reload_hook()

        for sig in (signal.SIGTERM, signal.SIGINT):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, _handle_stop)
        if hasattr(signal, "SIGHUP"):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(signal.SIGHUP, _handle_sighup)

        try:
            await uv_server.serve()
        finally:
            if scheduler is not None and scheduler.running:
                scheduler.pause()
            # Enforce one shared 25s drain budget across in-flight jobs + shielded mutations
            # so shutdown reliably completes inside the 30s container/systemd stop window.
            drain_budget_s = 25.0
            deadline = loop.time() + drain_budget_s
            pending_jobs = list(in_flight_jobs)
            if pending_jobs:
                rem_jobs = max(0.0, deadline - loop.time())
                _done, still = await asyncio.wait(pending_jobs, timeout=rem_jobs)
                if still:
                    _LOGGER.warning(
                        "%d scheduled jobs did not finish within %.1fs", len(still), drain_budget_s
                    )
            if drain_hook is not None:
                rem_muts = max(0.0, deadline - loop.time())
                remaining = await drain_hook(rem_muts)
                if remaining > 0:
                    _LOGGER.warning(
                        "%d in-flight mutations did not finish within %.1fs",
                        remaining,
                        drain_budget_s,
                    )
            if scheduler is not None and scheduler.running:
                scheduler.shutdown(wait=False)
            if services is not None and services.db.mode == "rw":
                try:
                    services.db.checkpoint_truncate()
                except Exception:
                    _LOGGER.exception("WAL checkpoint_truncate failed during shutdown")

    return 0
