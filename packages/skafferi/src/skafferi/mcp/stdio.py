# SPDX-License-Identifier: Apache-2.0

"""In-process MCP stdio server runner (Spec 04 §5.2, §6.1)."""

from mcp.server.stdio import stdio_server

from skafferi.mcp.prompts import PromptStore
from skafferi.mcp.registry import McpScope
from skafferi.mcp.server import McpRuntime, build_mcp_server
from skafferi.services.container import ServiceContainer


async def run_mcp_stdio(
    services: ServiceContainer,
    *,
    scope: McpScope = "mcp_default",
    prompt_store: PromptStore | None = None,
) -> None:
    """Serve MCP over stdio for the requested scope, sharing WAL + turn lock with serve."""
    runtime = McpRuntime(services, prompt_store=prompt_store)
    server = build_mcp_server(
        runtime,
        scope=scope,
        bucket_key_getter=lambda: "stdio:local",
        token_id_getter=lambda: "stdio:local",
    )
    try:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(
                read_stream,
                write_stream,
                server.create_initialization_options(),
            )
    finally:
        await runtime.drain(timeout_s=25.0)
