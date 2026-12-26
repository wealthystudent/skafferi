# SPDX-License-Identifier: Apache-2.0

"""Regression tests for launch hardening: demo cart persistence, slot ceiling, remote redaction."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pytest

from skafferi.app import main as run_cli
from skafferi.app import open_services
from skafferi.clock import FixedClock
from skafferi.config.home import Home
from skafferi.mcp.remote import forward_jsonrpc_line
from skafferi.mcp.server import McpRuntime
from skafferi.services.guards import ServiceError
from skafferi.transport.client import TransportClient, TransportResponse
from skafferi.transport.errors import TransportError


def test_demo_fixture_cart_persists_across_sessions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fixture cart persists under $SKAFFERI_HOME so MCP cart tools work after `init --demo`."""
    clock = FixedClock(datetime(2026, 12, 26, 12, 0, tzinfo=UTC))
    home_dir = tmp_path / "demo-home"
    rc = run_cli(
        [
            "--home",
            str(home_dir),
            "--json",
            "init",
            "--store",
            "fixture",
            "--locale",
            "en",
            "--demo",
        ],
        clock=clock,
    )
    assert rc == 0
    capsys.readouterr()

    home = Home.from_root(home_dir)
    assert (home.root / "fixture_cart.json").exists()

    async def _exercise_mcp() -> None:
        # Open a brand-new ServiceContainer (simulating a second CLI/MCP process).
        with open_services(home, "rw", clock=clock) as services:
            try:
                runtime = McpRuntime(services)

                cart_res = await runtime.dispatch_tool(
                    scope="mcp_default",
                    bucket_key="tok:demo",
                    token_id="demo",
                    tool_name="get_cart",
                    arguments={"use_live": True},
                )
                assert cart_res.is_error is False
                assert cart_res.structured_content is not None
                lines = cart_res.structured_content["lines"]
                assert isinstance(lines, list)
                assert len(lines) > 0

                first_sku = lines[0]["sku_id"]
                set_res = await runtime.dispatch_tool(
                    scope="mcp_default",
                    bucket_key="tok:demo",
                    token_id="demo",
                    tool_name="set_cart_item",
                    arguments={"sku_id": first_sku, "quantity": 2},
                )
                assert set_res.is_error is False
                assert set_res.structured_content is not None
                assert set_res.structured_content["status"] == "applied"

                built = await runtime.dispatch_tool(
                    scope="mcp_default",
                    bucket_key="tok:demo",
                    token_id="demo",
                    tool_name="build_cart",
                    arguments={},
                )
                assert built.is_error is False
                assert built.structured_content is not None
                proposal_id = built.structured_content["proposal_id"]

                synced = await runtime.dispatch_tool(
                    scope="mcp_default",
                    bucket_key="tok:demo",
                    token_id="demo",
                    tool_name="sync_cart",
                    arguments={"proposal_id": proposal_id},
                )
                assert synced.is_error is False
                assert synced.structured_content is not None
                assert synced.structured_content["status"] in ("applied", "noop")
            finally:
                await services.aclose()

    asyncio.run(_exercise_mcp())


def test_reserve_slot_enforces_max_cart_amount(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Reserving a delivery slot must refuse when cart subtotal + slot fee exceeds ceiling."""
    clock = FixedClock(datetime(2026, 12, 26, 12, 0, tzinfo=UTC))
    home_dir = tmp_path / "slot-ceiling-home"
    rc = run_cli(
        [
            "--home",
            str(home_dir),
            "--json",
            "init",
            "--store",
            "fixture",
            "--locale",
            "en",
            "--demo",
        ],
        clock=clock,
    )
    assert rc == 0
    capsys.readouterr()

    home = Home.from_root(home_dir)
    # Lower ceiling below the seeded demo cart subtotal (~1000 NOK).
    assert (
        run_cli(
            ["--home", str(home_dir), "limits", "set", "max_cart_amount", "100.00", "--yes"],
            clock=clock,
        )
        == 0
    )
    capsys.readouterr()

    async def _expect_blocked() -> None:
        with open_services(home, "rw", clock=clock) as services:
            try:
                with pytest.raises(ServiceError) as exc_info:
                    await services.cart.reserve_slot(authority="mcp_agent", actor="mcp")
                assert exc_info.value.code == "limits.max_cart_amount_exceeded"
            finally:
                await services.aclose()

    asyncio.run(_expect_blocked())

    # Raising ceiling above cart + slot fee allows reservation.
    assert (
        run_cli(
            ["--home", str(home_dir), "limits", "set", "max_cart_amount", "5000.00", "--yes"],
            clock=clock,
        )
        == 0
    )
    capsys.readouterr()

    async def _expect_allowed() -> None:
        with open_services(home, "rw", clock=clock) as services:
            try:
                res = await services.cart.reserve_slot(authority="mcp_agent", actor="mcp")
                assert res["reserved"] is True
            finally:
                await services.aclose()

    asyncio.run(_expect_allowed())


@pytest.mark.asyncio
async def test_forward_remote_jsonrpc_redacts_upstream_errors() -> None:
    """Remote MCP bridge must not leak raw HTTP error bodies or transport error details."""

    class _ErrorBodyTransport:
        async def request(self, *_args: object, **_kwargs: object) -> TransportResponse:
            return TransportResponse(
                status_code=502,
                headers={"content-type": "text/html"},
                body=b"<html>SECRET_INTERNAL_STACKTRACE_TOKEN_12345</html>",
                url="https://mcp.example.invalid/mcp",
            )

    class _ExplodingTransport:
        async def request(self, *_args: object, **_kwargs: object) -> TransportResponse:
            raise TransportError("sensitive upstream connection detail")

    req_line = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/list", "params": {}})

    frames = await forward_jsonrpc_line(
        cast(TransportClient, _ErrorBodyTransport()),
        url="https://mcp.example.invalid/mcp",
        token="tok",
        line=req_line,
    )
    assert len(frames) == 1
    parsed = json.loads(frames[0])
    assert parsed["error"]["message"] == "Remote HTTP 502"
    assert "SECRET_INTERNAL" not in frames[0]

    frames2 = await forward_jsonrpc_line(
        cast(TransportClient, _ExplodingTransport()),
        url="https://mcp.example.invalid/mcp",
        token="tok",
        line=req_line,
    )
    assert len(frames2) == 1
    parsed2 = json.loads(frames2[0])
    assert parsed2["error"]["message"] == "Remote transport error (TransportError)"
    assert "sensitive" not in frames2[0]
