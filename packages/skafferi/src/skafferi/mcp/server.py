# SPDX-License-Identifier: Apache-2.0

"""Hardened MCP server runtime: per-call isolation, shielding, idempotency, PII scrubbing."""

import asyncio
import json
import logging
import sqlite3
from collections.abc import Callable, Mapping
from typing import Any, cast

import mcp.types as types
from mcp.server import Server

from skafferi import __version__
from skafferi.mcp.prompts import PromptStore
from skafferi.mcp.rate_limit import McpRateLimiter
from skafferi.mcp.registry import (
    TOOL_REGISTRY,
    McpCallContext,
    McpScope,
    ToolDispatchOutcome,
    canonical_args_sha256,
    tools_for_scope,
)
from skafferi.mcp.scrub import scrub_pii, scrub_text
from skafferi.services.container import ServiceContainer
from skafferi.services.guards import ServiceError
from skafferi.store.domain_repo import list_active_members
from skafferi.store.ops import (
    IdempotencyConflictError,
    lookup_mcp_idempotency,
    record_action_log,
    store_mcp_idempotency,
)

_LOGGER = logging.getLogger(__name__)


def _render_hint(structured: Mapping[str, object]) -> str | None:
    """One text line with the written page's host path, height and title for html_render."""
    render = structured.get("render")
    if not isinstance(render, Mapping) or not isinstance(render.get("path"), str):
        return None
    args = {k: render[k] for k in ("path", "height", "title") if k in render}
    return "html_render " + json.dumps(args, ensure_ascii=False)


class McpRateLimitedError(Exception):
    """Raised when a token_id exceeds per-minute call or mutation limits."""

    def __init__(self, retry_after: int) -> None:
        super().__init__(f"Rate limit exceeded; retry after {retry_after}s")
        self.retry_after = retry_after


class McpRuntime:
    """Shared MCP execution runtime supporting stdio and Streamable HTTP transports."""

    def __init__(
        self,
        services: ServiceContainer,
        *,
        prompt_store: PromptStore | None = None,
    ) -> None:
        self._services = services
        self._prompt_store = prompt_store or PromptStore(services.home.prompts_dir)
        self._rate_limiter = McpRateLimiter(services.guards.clock)
        self._in_flight: set[asyncio.Task[object]] = set()

    @property
    def services(self) -> ServiceContainer:
        return self._services

    @property
    def prompt_store(self) -> PromptStore:
        return self._prompt_store

    @property
    def in_flight_count(self) -> int:
        return len(self._in_flight)

    def reload_prompts(self) -> None:
        self._prompt_store.reload()

    async def drain(self, *, timeout_s: float = 25.0) -> int:
        """Wait up to timeout_s for shielded in-flight mutations to finish."""
        pending = list(self._in_flight)
        if not pending:
            return 0
        done, still_pending = await asyncio.wait(pending, timeout=timeout_s)
        del done
        return len(still_pending)

    def _member_labels(self) -> tuple[str, ...]:
        members = list_active_members(self._services.db, self._services.guards.household_id)
        return tuple(str(m["label"]) for m in members if isinstance(m.get("label"), str))

    def _error_result(
        self,
        *,
        code: str,
        message: str,
        member_labels: tuple[str, ...],
        retry_after: int | None = None,
    ) -> types.CallToolResult:
        safe_msg = scrub_text(message, member_labels=member_labels)
        payload: dict[str, object] = {
            "error": {
                "code": code,
                "message": safe_msg,
            }
        }
        if retry_after is not None:
            payload["retry_after"] = retry_after
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=f"[{code}] {safe_msg}")],
            structured_content=payload,
            is_error=True,
        )

    def _build_success_result(
        self,
        *,
        tool_name: str,
        outcome: ToolDispatchOutcome,
        member_labels: tuple[str, ...],
    ) -> types.CallToolResult:
        scrubbed_raw = scrub_pii(outcome.data, member_labels=member_labels)
        structured = (
            cast(dict[str, Any], scrubbed_raw)
            if isinstance(scrubbed_raw, dict)
            else {"result": scrubbed_raw}
        )
        summary_text = (
            str(structured["text"])
            if isinstance(structured.get("text"), str)
            else json.dumps(structured, ensure_ascii=False, sort_keys=True)
        )
        render = _render_hint(structured)
        if render is not None:
            # Clients such as Antigravity show the model only the text part, so the page path
            # goes there too. The HTML itself stays out: the page is rendered from the file.
            summary_text = f"{summary_text}\n{render}"
        content: list[types.ContentBlock] = [
            types.TextContent(
                type="text", text=scrub_text(summary_text, member_labels=member_labels)
            )
        ]
        if outcome.embedded_card is not None and render is None:
            card = outcome.embedded_card
            uri = f"skafferi://card/{card.kind.value}/{card.cycle_anchor_on.isoformat()}"
            scrubbed_html = scrub_text(card.html, member_labels=member_labels)
            if len(scrubbed_html.encode("utf-8")) <= 48 * 1024:
                content.append(
                    types.EmbeddedResource(
                        type="resource",
                        resource=types.TextResourceContents(
                            uri=uri,
                            mime_type="text/html",
                            text=scrubbed_html,
                        ),
                    )
                )
        del tool_name
        return types.CallToolResult(
            content=content,
            structured_content=structured,
            is_error=False,
        )

    async def dispatch_tool(
        self,
        *,
        scope: McpScope,
        bucket_key: str,
        token_id: str,
        tool_name: str,
        arguments: Mapping[str, object] | None,
    ) -> types.CallToolResult:
        """Execute one MCP tool call with strict scope, rate-limit, idempotency, and shielding."""
        member_labels = self._member_labels()
        args: dict[str, object] = dict(arguments) if arguments is not None else {}

        spec = TOOL_REGISTRY.get(tool_name)
        if spec is None or scope not in spec.scopes:
            return self._error_result(
                code="mcp.forbidden_tool",
                message=f"Tool {tool_name!r} is not permitted for scope {scope}",
                member_labels=member_labels,
            )

        # Enforce live per-token_id rate limits from config.toml [limits].
        limits = self._services.guards.read_limits_config()
        allowed, retry_after = self._rate_limiter.check_and_record(
            bucket_key,
            mutating=spec.mutating,
            max_calls_per_minute=limits.max_mcp_calls_per_minute,
            max_mutations_per_minute=limits.max_mcp_mutations_per_minute,
        )
        if not allowed:
            return self._error_result(
                code="mcp.rate_limited",
                message=f"Rate limit exceeded; retry after {retry_after}s",
                member_labels=member_labels,
                retry_after=retry_after,
            )

        # Validate optional idempotency_key on mutating tools.
        raw_idem = args.get("idempotency_key")
        idem_key: str | None = None
        args_sha: str | None = None
        if raw_idem is not None:
            if not isinstance(raw_idem, str) or not (1 <= len(raw_idem) <= 128):
                return self._error_result(
                    code="mcp.invalid_argument",
                    message="idempotency_key must be a string between 1 and 128 characters",
                    member_labels=member_labels,
                )
            idem_key = raw_idem
            args_sha = canonical_args_sha256(args)

        household_id = self._services.guards.household_id
        now = self._services.guards.clock.now()
        on = now.astimezone(self._services.guards.timezone).date()
        ctx = McpCallContext(
            household_id=household_id,
            token_id=token_id,
            scope=scope,
            authority="mcp_agent",
            now=now,
            on=on,
            person_chose=False,
            idempotency_key=idem_key,
        )

        async def _invoke_read() -> ToolDispatchOutcome:
            return await spec.handler(self._services, ctx, args)

        async def _invoke_mutating_atomic() -> ToolDispatchOutcome:
            # Serialize idempotency lookup + mutation + idempotency persistence strictly under
            # the per-household turn lock and inside one shielded task (Spec 04 §5.4).
            async with self._services.guards.turn_lock.acquire():
                use_txn = spec.transactional_idempotency and self._services.db.mode == "rw"
                if use_txn:
                    try:
                        with self._services.db.transaction():
                            if idem_key is not None and args_sha is not None:
                                cached = lookup_mcp_idempotency(
                                    self._services.db,
                                    household_id=household_id,
                                    scope=scope,
                                    tool=tool_name,
                                    idempotency_key=idem_key,
                                    args_sha256=args_sha,
                                )
                                if cached is not None:
                                    parsed = json.loads(cached)
                                    cached_data = (
                                        parsed if isinstance(parsed, dict) else {"result": parsed}
                                    )
                                    return ToolDispatchOutcome(data=cached_data)

                            outcome = await spec.handler(self._services, ctx, args)

                            if idem_key is not None and args_sha is not None:
                                scrubbed_store = scrub_pii(
                                    outcome.data, member_labels=member_labels
                                )
                                store_mcp_idempotency(
                                    self._services.db,
                                    household_id=household_id,
                                    scope=scope,
                                    tool=tool_name,
                                    idempotency_key=idem_key,
                                    args_sha256=args_sha,
                                    result_json=json.dumps(
                                        scrubbed_store, ensure_ascii=False, sort_keys=True
                                    ),
                                    created_at=now,
                                )
                            return outcome
                    except Exception as exc:
                        # Persist sanitized failure audit AFTER rollback while holding turn_lock.
                        err_code = exc.code if isinstance(exc, ServiceError) else type(exc).__name__
                        record_action_log(
                            self._services.db,
                            household_id=household_id,
                            actor="mcp",
                            scope=scope,
                            tool_or_job=tool_name,
                            mutating=True,
                            ok=False,
                            error_code=err_code,
                            idempotency_key=idem_key,
                            args_sha256=args_sha or canonical_args_sha256(args),
                            result_summary=None,
                            duration_ms=0,
                            created_at=now,
                        )
                        raise

                if idem_key is not None and args_sha is not None:
                    cached = lookup_mcp_idempotency(
                        self._services.db,
                        household_id=household_id,
                        scope=scope,
                        tool=tool_name,
                        idempotency_key=idem_key,
                        args_sha256=args_sha,
                    )
                    if cached is not None:
                        parsed = json.loads(cached)
                        cached_data = parsed if isinstance(parsed, dict) else {"result": parsed}
                        return ToolDispatchOutcome(data=cached_data)

                outcome = await spec.handler(self._services, ctx, args)

                if idem_key is not None and args_sha is not None and self._services.db.mode == "rw":
                    scrubbed_store = scrub_pii(outcome.data, member_labels=member_labels)
                    store_mcp_idempotency(
                        self._services.db,
                        household_id=household_id,
                        scope=scope,
                        tool=tool_name,
                        idempotency_key=idem_key,
                        args_sha256=args_sha,
                        result_json=json.dumps(scrubbed_store, ensure_ascii=False, sort_keys=True),
                        created_at=now,
                    )
                return outcome

        try:
            if spec.mutating:
                task: asyncio.Task[ToolDispatchOutcome] = asyncio.create_task(
                    _invoke_mutating_atomic()
                )
                self._in_flight.add(cast(asyncio.Task[object], task))
                task.add_done_callback(
                    lambda t: self._in_flight.discard(cast(asyncio.Task[object], t))
                )
                outcome = await asyncio.shield(task)
            else:
                outcome = await _invoke_read()
            if spec.finish is not None:
                # Slow follow-up (e.g. waiting for the recipe writer) without the turn lock.
                outcome = await spec.finish(self._services, ctx, outcome.data)
        except IdempotencyConflictError as exc:
            return self._error_result(
                code="mcp.idempotency_conflict",
                message=str(exc),
                member_labels=member_labels,
            )
        except ServiceError as exc:
            return self._error_result(
                code=exc.code,
                message=str(exc),
                member_labels=member_labels,
            )
        except sqlite3.IntegrityError as exc:
            _LOGGER.warning("Tool %s was refused by the database: %s", tool_name, exc)
            return self._error_result(
                code="mcp.invalid_argument",
                message="A value is out of range or refers to something that does not exist",
                member_labels=member_labels,
            )
        except Exception as exc:
            return self._error_result(
                code="mcp.internal_error",
                message=str(exc),
                member_labels=member_labels,
            )

        return self._build_success_result(
            tool_name=tool_name,
            outcome=outcome,
            member_labels=member_labels,
        )


def build_mcp_server(
    runtime: McpRuntime,
    *,
    scope: McpScope,
    bucket_key_getter: Callable[[], str],
    token_id_getter: Callable[[], str],
) -> Server[Any]:
    """Construct a low-level MCP Server bound to a single authorized scope."""

    async def _on_list_tools(
        _ctx: Any,
        _params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        tools = [
            types.Tool(
                name=spec.name,
                description=spec.description,
                input_schema=dict(spec.input_schema),
                annotations=types.ToolAnnotations(
                    read_only_hint=not spec.mutating,
                    destructive_hint=False,
                    idempotent_hint=not spec.mutating,
                    open_world_hint=spec.name in ("search_products", "search_recipes", "get_cart"),
                ),
            )
            for spec in tools_for_scope(scope)
        ]
        return types.ListToolsResult(tools=tools)

    async def _on_call_tool(
        _ctx: Any,
        params: types.CallToolRequestParams,
    ) -> types.CallToolResult:
        return await runtime.dispatch_tool(
            scope=scope,
            bucket_key=bucket_key_getter(),
            token_id=token_id_getter(),
            tool_name=params.name,
            arguments=params.arguments,
        )

    async def _on_list_prompts(
        _ctx: Any,
        _params: types.PaginatedRequestParams | None,
    ) -> types.ListPromptsResult:
        prompts = [
            types.Prompt(
                name=p.name,
                description=p.description,
            )
            for p in runtime.prompt_store.list_prompts(scope=scope)
        ]
        return types.ListPromptsResult(prompts=prompts)

    async def _on_get_prompt(
        _ctx: Any,
        params: types.GetPromptRequestParams,
    ) -> types.GetPromptResult:
        defn, body = runtime.prompt_store.get_prompt_text(params.name, scope=scope)
        return types.GetPromptResult(
            description=defn.description,
            messages=[
                types.PromptMessage(
                    role="user",
                    content=types.TextContent(type="text", text=body),
                )
            ],
        )

    return Server(
        name="skafferi",
        version=__version__,
        on_list_tools=_on_list_tools,
        on_call_tool=_on_call_tool,
        on_list_prompts=_on_list_prompts,
        on_get_prompt=_on_get_prompt,
    )
