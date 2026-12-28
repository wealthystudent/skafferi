# SPDX-License-Identifier: Apache-2.0

"""Single declarative canonical v2 MCP tool registry and scope map (Spec 04 §5.1-§5.2)."""

import asyncio
import hashlib
import json
import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Final, Literal, cast

from skafferi.cards import CardKind
from skafferi.cards import render as render_card
from skafferi.cards.recipe_page import estimate_height, render_recipe_page, write_page
from skafferi.clock import parse_utc
from skafferi.config.home import resolve_cards_dirs
from skafferi.identity.allergens import Eu14Allergen
from skafferi.identity.ids import HouseholdId, SkuId
from skafferi.inventory import ResidualAction, StockStatus
from skafferi.learning.models import LessonKind
from skafferi.meals.models import DinnerRating, DinnerStatus
from skafferi.presence.models import Occasion
from skafferi.services.container import ServiceContainer
from skafferi.services.cycles import is_delivery_for_cycle
from skafferi.services.guards import ServiceError
from skafferi.services.recipes import FoundRecipe, RecipeShow, summary_line
from skafferi.services.stock_check import StorageFilter
from skafferi.services.views import CardView, WeekView
from skafferi.store.recipe_cards import get_job, latest_job_for_recipe

McpScope = Literal["mcp_read", "mcp_default", "mcp_plan", "mcp_retro", "mcp_chat", "mcp_full"]

ALL_SCOPES: frozenset[McpScope] = frozenset(
    {"mcp_read", "mcp_default", "mcp_plan", "mcp_retro", "mcp_chat", "mcp_full"}
)


@dataclass(frozen=True, slots=True)
class McpCallContext:
    """Frozen per-call context isolated to one MCP tool invocation (Spec 04 §5.4)."""

    household_id: HouseholdId
    token_id: str
    scope: McpScope
    authority: Literal["mcp_agent"]
    now: datetime
    on: date
    person_chose: bool
    idempotency_key: str | None


@dataclass(frozen=True, slots=True)
class EmbeddedCardAttachment:
    """Optional HTML card attachment rendered as MCP EmbeddedResource."""

    kind: CardKind
    cycle_anchor_on: date
    html: str


@dataclass(frozen=True, slots=True)
class ToolDispatchOutcome:
    """Structured result + optional embedded card returned by a registry handler."""

    data: dict[str, object]
    embedded_card: EmbeddedCardAttachment | None = None


ToolHandler = Callable[
    [ServiceContainer, McpCallContext, Mapping[str, object]],
    Awaitable[ToolDispatchOutcome],
]


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """Declarative specification for one canonical v2 MCP tool."""

    name: str
    description: str
    mutating: bool
    ceiling_guarded: bool
    scopes: frozenset[McpScope]
    input_schema: Mapping[str, object]
    handler: ToolHandler
    transactional_idempotency: bool = False
    # Runs after the turn lock is released, for slow waits that must not block the household.
    finish: ToolHandler | None = None


def canonical_args_sha256(args: Mapping[str, object]) -> str:
    """Deterministic SHA-256 over canonical JSON arguments (excluding idempotency_key)."""
    cleaned = {k: v for k, v in args.items() if k != "idempotency_key"}
    encoded = json.dumps(cleaned, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


# SQLite stores 64 bit integers; anything near that is a mistake, not a quantity.
_MAX_INT: Final = 2**53


def _req_str(args: Mapping[str, object], key: str) -> str:
    val = args.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ServiceError("mcp.invalid_argument", f"Missing required string argument: {key}")
    return val.strip()


def _opt_str(args: Mapping[str, object], key: str) -> str | None:
    val = args.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise ServiceError("mcp.invalid_argument", f"Argument {key} must be a string")
    stripped = val.strip()
    return stripped or None


def _req_int(args: Mapping[str, object], key: str) -> int:
    val = _opt_int(args, key)
    if val is None:
        raise ServiceError("mcp.invalid_argument", f"Missing required integer argument: {key}")
    return val


def _opt_int(
    args: Mapping[str, object], key: str, *, low: int | None = None, high: int | None = None
) -> int | None:
    val = args.get(key)
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int) or abs(val) > _MAX_INT:
        raise ServiceError("mcp.invalid_argument", f"Argument {key} must be an integer")
    if low is not None and val < low:
        raise ServiceError("mcp.invalid_argument", f"Argument {key} must be at least {low}")
    if high is not None and val > high:
        raise ServiceError("mcp.invalid_argument", f"Argument {key} must be at most {high}")
    return val


def _opt_float(args: Mapping[str, object], key: str, *, above: float | None = None) -> float | None:
    val = args.get(key)
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
        raise ServiceError("mcp.invalid_argument", f"Argument {key} must be a number")
    if above is not None and val <= above:
        raise ServiceError("mcp.invalid_argument", f"Argument {key} must be more than {above:g}")
    return float(val)


def _opt_bool(args: Mapping[str, object], key: str, default: bool = False) -> bool:
    val = args.get(key)
    if val is None:
        return default
    if not isinstance(val, bool):
        raise ServiceError("mcp.invalid_argument", f"Argument {key} must be a boolean")
    return val


def _opt_nullable_bool(args: Mapping[str, object], key: str) -> bool | None:
    return None if args.get(key) is None else _opt_bool(args, key)


def _opt_date(args: Mapping[str, object], key: str) -> date | None:
    raw = _opt_str(args, key)
    if raw is None:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ServiceError("mcp.invalid_argument", f"Invalid ISO date for {key}: {raw}") from exc


def _req_date(args: Mapping[str, object], key: str) -> date:
    d = _opt_date(args, key)
    if d is None:
        raise ServiceError("mcp.invalid_argument", f"Missing required ISO date argument: {key}")
    return d


def _opt_str_list(args: Mapping[str, object], key: str) -> tuple[str, ...]:
    val = args.get(key)
    if val is None:
        return ()
    if not isinstance(val, Sequence) or isinstance(val, (str, bytes)):
        raise ServiceError("mcp.invalid_argument", f"Argument {key} must be a list of strings")
    return tuple(str(x) for x in val)


# ---------------------------------------------------------------------------
# Tool Handlers (thin wrappers over ServiceContainer)
# ---------------------------------------------------------------------------


def _image_hosts(services: ServiceContainer) -> frozenset[str]:
    if services.provider is None:
        return frozenset()
    return services.provider.descriptor.image_hosts


def _write_card_page(
    services: ServiceContainer,
    ctx: McpCallContext,
    data: dict[str, object],
    *,
    html: str,
    name: str,
    height: int,
    title: str,
) -> bool:
    """Write the card as a page file and add render (host path, height, title) to data.

    Returns False when no file was written (read-only scope or a write error), so the caller
    keeps the inline HTML instead.
    """
    if ctx.scope == "mcp_read":
        return False
    out_dir, host_dir = _cards_dirs(services)
    try:
        written = write_page(html, out_dir, name, now=services.clock.now())
    except OSError:
        return False
    data["render"] = {
        "tool": "html_render",
        "path": str(host_dir / written.name),
        "height": height,
        "title": title[:200],
    }
    return True


def _card_height(view: CardView) -> int:
    rows = len(view.days) if isinstance(view, WeekView) else 8
    return min(2000, 90 + 64 * max(rows, 1))


def _card_title(text: str, fallback: str) -> str:
    return text.split("\n", 1)[0].strip() or fallback


async def _h_get_situation(
    services: ServiceContainer, _ctx: McpCallContext, _args: Mapping[str, object]
) -> ToolDispatchOutcome:
    data = services.inventory.get_situation()
    return ToolDispatchOutcome(data=data)


async def _h_get_cart(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    use_live = False if ctx.scope == "mcp_read" else _opt_bool(args, "use_live", True)
    data = await services.cart.check_cart(use_live=use_live)
    return ToolDispatchOutcome(data=data)


async def _h_explain_cart(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    cycle_id = _opt_str(args, "cycle_id")
    data = services.cart.explain_cart(cycle_id=cycle_id)
    card_att: EmbeddedCardAttachment | None = None
    if _opt_bool(args, "include_html", False):
        view = services.cart.build_cart_summary_view(cycle_id=cycle_id)
        payload = render_card(
            view,
            locale=services.locale,
            image_hosts=_image_hosts(services),
            include_html=True,
        )
        if payload.html is not None and not _write_card_page(
            services,
            ctx,
            data,
            html=payload.html,
            name=f"card-{CardKind.CART_SUMMARY.value}",
            height=_card_height(view),
            title=_card_title(payload.text, CardKind.CART_SUMMARY.value),
        ):
            card_att = EmbeddedCardAttachment(
                kind=CardKind.CART_SUMMARY,
                cycle_anchor_on=view.cycle_anchor_on or ctx.on,
                html=payload.html,
            )
    return ToolDispatchOutcome(data=data, embedded_card=card_att)


async def _h_get_card(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    raw_kind = _req_str(args, "kind")
    try:
        kind = CardKind(raw_kind)
    except ValueError as exc:
        raise ServiceError("mcp.invalid_argument", f"Unknown card kind: {raw_kind}") from exc
    include_html = _opt_bool(args, "include_html", False)
    anchor = _opt_date(args, "cycle_anchor_on") or ctx.on

    view: CardView
    if kind is CardKind.WEEK:
        view = services.cart.build_week_view(cycle_anchor_on=anchor)
    elif kind is CardKind.RECIPE:
        view = services.cart.build_recipe_view(
            recipe_id=_opt_str(args, "recipe_id"),
            plan_date=_opt_date(args, "plan_date"),
        )
    elif kind is CardKind.STOCK_CHECK:
        view = services.cart.build_stock_check_view()
    elif kind is CardKind.SWAP_PICKER:
        replacing = _opt_str(args, "replacing") or ""
        raw_sid = _opt_int(args, "sku_id")
        view = services.cart.build_swap_picker_view(
            replacing=replacing,
            sku_id=SkuId(raw_sid) if raw_sid is not None else None,
        )
    else:
        view = services.cart.build_cart_summary_view(cycle_id=_opt_str(args, "cycle_id"))

    payload = render_card(
        view,
        locale=services.locale,
        image_hosts=_image_hosts(services),
        include_html=include_html,
    )
    data: dict[str, object] = {
        "kind": payload.kind.value,
        "schema_version": payload.schema_version,
        "data": payload.data,
        "text": payload.text,
    }
    card_att: EmbeddedCardAttachment | None = None
    # The page goes to a file so the assistant renders it by path instead of retyping it.
    # The inline HTML is kept only when no file was written (read-only scope or write error).
    if (
        include_html
        and payload.html is not None
        and not _write_card_page(
            services,
            ctx,
            data,
            html=payload.html,
            name=f"card-{kind.value}",
            height=_card_height(view),
            title=_card_title(payload.text, kind.value),
        )
    ):
        card_att = EmbeddedCardAttachment(kind=kind, cycle_anchor_on=anchor, html=payload.html)
    return ToolDispatchOutcome(data=data, embedded_card=card_att)


async def _h_get_dinners(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    plan_date = _opt_date(args, "plan_date")
    include_html = _opt_bool(args, "include_html", False)
    if plan_date is not None:
        loaded_day = services.meals.load_dinner_with_recipe(plan_date=plan_date)
        data = services.meals.show_dinner(plan_date=plan_date, preloaded=loaded_day)
        card_att: EmbeddedCardAttachment | None = None
        if include_html and loaded_day[1] is not None:
            r_view = services.cart.build_recipe_view(
                plan_date=plan_date,
                preloaded=(loaded_day[0], loaded_day[1]),
            )
            payload = render_card(
                r_view,
                locale=services.locale,
                image_hosts=_image_hosts(services),
                include_html=True,
            )
            if payload.html is not None and not _write_card_page(
                services,
                ctx,
                data,
                html=payload.html,
                name=f"card-{CardKind.RECIPE.value}",
                height=_card_height(r_view),
                title=_card_title(payload.text, CardKind.RECIPE.value),
            ):
                card_att = EmbeddedCardAttachment(
                    kind=CardKind.RECIPE, cycle_anchor_on=plan_date, html=payload.html
                )
        return ToolDispatchOutcome(data=data, embedded_card=card_att)

    anchor = _opt_date(args, "cycle_anchor_on")
    raw_days = _opt_int(args, "days", low=1)
    days = min(raw_days, 21) if raw_days is not None else None
    loaded_week = services.meals.load_dinners_with_recipes(cycle_anchor_on=anchor, days=days)
    data = services.meals.show_dinners(cycle_anchor_on=anchor, days=days, preloaded=loaded_week)
    card_att = None
    if include_html:
        w_view = services.cart.build_week_view(
            cycle_anchor_on=loaded_week[0],
            preloaded=loaded_week[1],
        )
        payload = render_card(
            w_view,
            locale=services.locale,
            image_hosts=_image_hosts(services),
            include_html=True,
        )
        if payload.html is not None and not _write_card_page(
            services,
            ctx,
            data,
            html=payload.html,
            name=f"card-{CardKind.WEEK.value}",
            height=_card_height(w_view),
            title=_card_title(payload.text, CardKind.WEEK.value),
        ):
            card_att = EmbeddedCardAttachment(
                kind=CardKind.WEEK, cycle_anchor_on=loaded_week[0], html=payload.html
            )
    return ToolDispatchOutcome(data=data, embedded_card=card_att)


async def _h_search_products(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    query = _req_str(args, "query")
    limit = _opt_int(args, "limit", low=1) or 20
    use_live = False if ctx.scope == "mcp_read" else _opt_bool(args, "use_live", True)
    hits = await services.cart.search_products(
        query=query, limit=max(1, min(limit, 50)), use_live=use_live
    )
    return ToolDispatchOutcome(data={"query": query, "results": hits})


async def _h_search_recipes(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    query = _req_str(args, "query")
    limit = _opt_int(args, "limit", low=1) or 20
    include_store = False if ctx.scope == "mcp_read" else _opt_bool(args, "include_store", True)
    hits = await services.meals.search_recipes(
        query=query, limit=max(1, min(limit, 50)), include_store=include_store
    )
    return ToolDispatchOutcome(data={"query": query, "results": hits})


async def _h_review_cart_edits(
    services: ServiceContainer, _ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    edits = services.cart.review_cart_edits(cycle_id=_opt_str(args, "cycle_id"))
    return ToolDispatchOutcome(data={"edits": edits})


async def _h_show_open_order(
    services: ServiceContainer, _ctx: McpCallContext, _args: Mapping[str, object]
) -> ToolDispatchOutcome:
    return ToolDispatchOutcome(data={"open_orders": services.cart.show_open_order()})


async def _h_get_retro_evidence(
    services: ServiceContainer, _ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    limit = _opt_int(args, "limit", low=1) or 50
    return ToolDispatchOutcome(
        data=services.retro.get_retro_evidence(limit=max(1, min(limit, 200)))
    )


async def _h_get_scorecard_history(
    services: ServiceContainer, _ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    limit = _opt_int(args, "limit", low=1) or 12
    return ToolDispatchOutcome(
        data={"scorecards": services.retro.get_scorecard_history(limit=max(1, min(limit, 52)))}
    )


async def _h_get_pending_inbox(
    services: ServiceContainer, _ctx: McpCallContext, _args: Mapping[str, object]
) -> ToolDispatchOutcome:
    return ToolDispatchOutcome(data={"items": services.inventory.get_pending_inbox()})


async def _h_recall(
    services: ServiceContainer, _ctx: McpCallContext, _args: Mapping[str, object]
) -> ToolDispatchOutcome:
    return ToolDispatchOutcome(data=services.inventory.recall())


async def _h_answer_question(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    data = await services.inventory.answer_question(
        authority=ctx.authority,
        question_id=_req_int(args, "question_id"),
        answer=_req_str(args, "answer"),
        actor="mcp",
        scope=ctx.scope,
        idempotency_key=ctx.idempotency_key,
    )
    return ToolDispatchOutcome(data=data)


async def _h_list_slots(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    del ctx
    data = await services.cart.list_slots(
        on_date=_opt_date(args, "on_date"),
        from_date=_opt_date(args, "from_date"),
        to_date=_opt_date(args, "to_date"),
        use_live=_opt_bool(args, "use_live", True),
    )
    return ToolDispatchOutcome(data=data)


async def _h_build_cart(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    raw_horizon = _opt_int(args, "horizon_days", low=1)
    horizon = max(1, min(raw_horizon, 21)) if raw_horizon is not None else None
    data = await services.cart.build_proposal(
        cycle_anchor_on=_opt_date(args, "cycle_anchor_on"),
        horizon_days=horizon,
        delivery_on=_opt_date(args, "target_delivery_on"),
        dry_run=_opt_bool(args, "dry_run", True),
        actor="mcp",
        scope=ctx.scope,
        idempotency_key=ctx.idempotency_key,
    )
    return ToolDispatchOutcome(data=data)


async def _h_edit_dinner(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    raw_status = _opt_str(args, "status")
    status: DinnerStatus | None = None
    if raw_status is not None:
        if raw_status not in ("proposed", "accepted", "cooked", "skipped", "dropped"):
            raise ServiceError("mcp.invalid_argument", f"Invalid dinner status: {raw_status}")
        status = cast(DinnerStatus, raw_status)
    raw_rating = _opt_str(args, "rating")
    rating: DinnerRating | None = None
    if raw_rating is not None:
        if raw_rating not in ("again", "fine", "never"):
            raise ServiceError("mcp.invalid_argument", f"Invalid dinner rating: {raw_rating}")
        rating = cast(DinnerRating, raw_rating)
    raw_sid = _opt_int(args, "ingredient_sku_id")
    data = await services.meals.edit_dinner(
        plan_date=_req_date(args, "plan_date"),
        recipe_id=_opt_str(args, "recipe_id"),
        status=status,
        portions=_opt_float(args, "portions"),
        rating=rating,
        ingredient_sku_id=SkuId(raw_sid) if raw_sid is not None else None,
        ingredient_query=_opt_str(args, "ingredient_query"),
        actor="mcp",
        scope=ctx.scope,
        idempotency_key=ctx.idempotency_key,
    )
    return ToolDispatchOutcome(data=data)


async def _h_plan_dinners(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    raw_sel = args.get("selections")
    if not isinstance(raw_sel, Sequence) or isinstance(raw_sel, (str, bytes)):
        raise ServiceError("mcp.invalid_argument", "selections must be a list of dinner objects")
    selections: list[Mapping[str, object]] = []
    for item in raw_sel:
        if not isinstance(item, Mapping):
            raise ServiceError("mcp.invalid_argument", "each selection must be an object")
        selections.append(item)
    # Spec 04 §5.2: MCP plan_dinners ALWAYS runs with person_chose=False.
    data = await services.meals.plan_dinners(
        cycle_anchor_on=_req_date(args, "cycle_anchor_on"),
        selections=selections,
        person_chose=False,
        actor="mcp",
        scope=ctx.scope,
        idempotency_key=ctx.idempotency_key,
    )
    return ToolDispatchOutcome(data=data)


async def _h_save_own_dinner(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    raw_ings = args.get("ingredients")
    if not isinstance(raw_ings, Sequence) or isinstance(raw_ings, (str, bytes)):
        raise ServiceError("mcp.invalid_argument", "ingredients must be a list of objects")
    ings: list[Mapping[str, object]] = []
    for item in raw_ings:
        if not isinstance(item, Mapping):
            raise ServiceError("mcp.invalid_argument", "each ingredient must be an object")
        ings.append(item)
    data = await services.meals.save_own_dinner(
        title=_req_str(args, "title"),
        ingredients=ings,
        base_portions=_opt_float(args, "base_portions", above=0) or 4.0,
        prep_minutes=_opt_int(args, "prep_minutes", low=0),
        steps=_opt_str_list(args, "steps"),
        tips=_opt_str_list(args, "tips"),
        kinds=_opt_str_list(args, "kinds"),
        recipe_id=_opt_str(args, "recipe_id"),
        actor="mcp",
        scope=ctx.scope,
        idempotency_key=ctx.idempotency_key,
    )
    return ToolDispatchOutcome(data=data)


# ---------------------------------------------------------------------------
# Recipe cards: one call finds the recipe, writes the page and returns its path.
# ---------------------------------------------------------------------------

# Stay under common MCP client tool timeouts (about 60 s).
_WRITE_WAIT_S: Final = 50.0


def _cards_dirs(services: ServiceContainer) -> tuple[Path, Path]:
    """Where the server writes pages, and the same folder as the assistant's host sees it."""
    return resolve_cards_dirs(services.home)


def _recipe_outcome(services: ServiceContainer, shown: RecipeShow) -> dict[str, object]:
    if shown.status == "choices":
        return {
            "found": "choices",
            "choices": [
                {
                    "recipe_id": c.recipe_id,
                    "title": c.title,
                    **({"plan_date": c.plan_date.isoformat()} if c.plan_date else {}),
                }
                for c in shown.choices
            ],
            "next": "Ask which one in one short line, then call show_recipe with its recipe_id.",
        }
    if shown.status == "blocked":
        return {"found": "blocked", "recipe_id": shown.recipe_id, "message": shown.message}
    if shown.status == "not_found" or shown.shown is None:
        return {
            "found": False,
            "recipe_id": shown.recipe_id,
            "message": shown.message,
            "next": (
                "Say you have no saved recipe for it, then call write_recipe."
                if shown.recipe_id is None and shown.plan_date is None
                else "Tell the user in one short line."
            ),
        }
    card = shown.shown
    now = services.clock.now()
    page = render_recipe_page(card)
    out_dir, host_dir = _cards_dirs(services)
    key = hashlib.sha256(f"{shown.recipe_id}|{card.portions:g}".encode()).hexdigest()[:16]
    written = write_page(page, out_dir, f"recipe-{key}", now=now)
    path = str(host_dir / written.name)
    height = estimate_height(card)
    return {
        "found": True,
        "recipe_id": shown.recipe_id,
        "title": card.title,
        "portions": card.portions,
        "summary": summary_line(shown),
        "missing": list(shown.missing),
        "render": {"tool": "html_render", "path": path, "height": height, "title": card.title},
        "next": "Call html_render with render.path, render.height and render.title. "
        "Then reply in one short line. Do not preview, do not write HTML.",
    }


async def _wait_for_card(services: ServiceContainer, recipe_id: str, job_id: int) -> bool:
    """Wait while the background writer works on this recipe. True when it finished."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _WRITE_WAIT_S
    while loop.time() < deadline:
        job = get_job(services.db, job_id)
        if job is None or job.status == "done":
            return True
        if job.status == "failed":
            return False
        await asyncio.sleep(1.0)
    return False


async def _h_show_recipe(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    shown = services.recipes.show(
        query=_opt_str(args, "query"),
        plan_date=_opt_date(args, "plan_date"),
        recipe_id=_opt_str(args, "recipe_id"),
        portions=_opt_float(args, "portions", above=0),
    )
    return ToolDispatchOutcome(data=_recipe_outcome(services, shown))


async def _h_write_recipe(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    rid = services.recipes.create_recipe(
        title=_req_str(args, "title"),
        recipe_type=_opt_str(args, "type") or "dinner",
        portions=_opt_float(args, "portions", above=0),
        aliases=_opt_str_list(args, "aliases"),
        notes=_opt_str(args, "notes"),
    )
    job = latest_job_for_recipe(services.db, services.guards.household_id, rid)
    return ToolDispatchOutcome(
        data={"recipe_id": rid, "job_id": job.job_id if job is not None else None}
    )


async def _finish_written(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    """Wait for the writer outside the turn lock, then show the card like show_recipe."""
    rid = _req_str(args, "recipe_id")
    job_id = args.get("job_id")
    if isinstance(job_id, int) and not await _wait_for_card(services, rid, job_id):
        return ToolDispatchOutcome(
            data={
                "found": "writing",
                "recipe_id": rid,
                "next": "Say it is being written and will be ready in a minute or two. "
                "When the user asks again, call show_recipe with this recipe_id.",
            }
        )
    portions = args.get("portions")
    shown = services.recipes.show(
        recipe_id=rid, portions=float(portions) if isinstance(portions, (int, float)) else None
    )
    data = _recipe_outcome(services, shown)
    changed = args.get("changed")
    if isinstance(changed, dict):
        data["changed"] = changed
    return ToolDispatchOutcome(data=data)


async def _h_change_recipe(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    rid = _req_str(args, "recipe_id")
    raw_aliases = _opt_str_list(args, "aliases")
    res = services.recipes.change_recipe(
        rid,
        instruction=_opt_str(args, "request"),
        undo=_opt_bool(args, "undo", False),
        recipe_type=_opt_str(args, "type"),
        aliases=raw_aliases or None,
    )
    return ToolDispatchOutcome(
        data={
            "recipe_id": rid,
            "job_id": res.get("job_id"),
            "portions": _opt_float(args, "portions", above=0),
            "changed": {k: v for k, v in res.items() if k != "recipe_id"},
        }
    )


async def _h_add_missing_to_cart(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    rid = _req_str(args, "recipe_id")
    rec = services.recipes.find(recipe_id=rid)
    if not isinstance(rec, FoundRecipe):
        raise ServiceError("meals.recipe_not_found", f"Recipe {rid!r} not found")
    card, _state = services.recipes.card_for(rec.recipe)
    missing = services.recipes.missing_items(card, planned=False)
    names = {i.id: i.name for i in card.ingredients()}
    in_cart: set[int] = set()
    try:
        cart = await services.cart.check_cart(use_live=True)
        lines = cart.get("lines")
        if isinstance(lines, list):
            in_cart = {
                int(ln["sku_id"])
                for ln in lines
                if isinstance(ln, dict) and isinstance(ln.get("sku_id"), int)
            }
    except ServiceError as exc:
        # Without the live cart an add could lower a line that is already there.
        raise ServiceError(
            "cart.unavailable", "The cart cannot be read right now; nothing was added"
        ) from exc
    added: list[str] = []
    skipped: list[dict[str, object]] = []
    for iid, sku_id in missing.items():
        name = names.get(iid, iid)
        if sku_id is None:
            skipped.append({"name": name, "reason": "no known product"})
            continue
        if int(sku_id) in in_cart:
            skipped.append({"name": name, "reason": "already in the cart"})
            continue
        try:
            res = await services.cart.set_item_quantity(
                sku_id=sku_id,
                quantity_milli=1000,
                authority=ctx.authority,
                actor="mcp",
                scope=ctx.scope,
            )
        except ServiceError as exc:
            skipped.append({"name": name, "reason": exc.code})
            continue
        # Only a confirmed increase counts; ceilings and allergy blocks come back as data.
        deltas = res.get("applied_deltas")
        grew = isinstance(deltas, list) and any(
            isinstance(d, dict)
            and d.get("sku_id") == int(sku_id)
            and int(d.get("delta_milli") or 0) > 0
            for d in deltas
        )
        if res.get("status") == "applied" and grew:
            added.append(name)
            in_cart.add(int(sku_id))
            continue
        blockers = res.get("blockers")
        first = blockers[0] if isinstance(blockers, list) and blockers else None
        reason = first.get("code") if isinstance(first, dict) else res.get("status")
        skipped.append({"name": name, "reason": str(reason or "not_added")})
    return ToolDispatchOutcome(data={"recipe_id": rid, "added": added, "not_added": skipped})


async def _h_record_household_rule(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    statement_type = _req_str(args, "statement_type")
    if statement_type == "rule":
        raw_kind = _opt_str(args, "kind") or "exclude"
        if raw_kind not in ("exclude", "prefer", "require", "limit"):
            raise ServiceError("mcp.invalid_argument", f"Invalid rule kind: {raw_kind}")
        raw_match = _opt_str(args, "match_on") or "name"
        if raw_match not in ("eu14", "name", "concept", "dept", "recipe", "dinner_kind"):
            raise ServiceError("mcp.invalid_argument", f"Invalid match_on: {raw_match}")
        raw_sev = _opt_str(args, "severity") or "soft"
        if raw_sev not in ("hard", "soft"):
            raise ServiceError("mcp.invalid_argument", f"Invalid severity: {raw_sev}")
        raw_eu14 = _opt_str(args, "eu14_code")
        eu14_val: Eu14Allergen | None = None
        if raw_eu14 is not None:
            try:
                eu14_val = Eu14Allergen(raw_eu14)
            except ValueError as exc:
                raise ServiceError(
                    "mcp.invalid_argument", f"Invalid eu14_code: {raw_eu14}"
                ) from exc
        data = await services.inventory.manage_rule(
            rule_id=_opt_str(args, "rule_id"),
            kind=cast(Literal["exclude", "prefer", "require", "limit"], raw_kind),
            pattern=_req_str(args, "pattern"),
            match_on=cast(
                Literal["eu14", "name", "concept", "dept", "recipe", "dinner_kind"], raw_match
            ),
            severity=cast(Literal["hard", "soft"], raw_sev),
            eu14_code=eu14_val,
            allow_may_contain=_opt_bool(args, "allow_may_contain", False),
            max_per_week=_opt_int(args, "max_per_week", low=0),
            weekday=_opt_int(args, "weekday", low=0, high=6),
            reason=_opt_str(args, "reason"),
            close=_opt_bool(args, "close", False),
            authority=ctx.authority,
            actor="mcp",
            scope=ctx.scope,
            idempotency_key=ctx.idempotency_key,
        )
        if raw_sev == "hard" and not data.get("closed"):
            data["dinners_affected"] = services.meals.clear_blocked_dinners()
            data.update(await services.cart.drop_blocked_products(authority=ctx.authority))
    elif statement_type == "policy":
        raw_pol = _req_str(args, "policy")
        if raw_pol not in ("human_managed", "weekly_cap", "slow_staple", "keep_on_hand"):
            raise ServiceError("mcp.invalid_argument", f"Invalid policy: {raw_pol}")
        raw_sid = _opt_int(args, "sku_id")
        data = await services.inventory.manage_policy(
            policy_id=_opt_str(args, "policy_id"),
            policy=cast(
                Literal["human_managed", "weekly_cap", "slow_staple", "keep_on_hand"],
                raw_pol,
            ),
            sku_id=SkuId(raw_sid) if raw_sid is not None else None,
            concept_pattern=_opt_str(args, "concept_pattern"),
            group_key=_opt_str(args, "group_key"),
            max_units_per_week_milli=_opt_int(args, "max_units_per_week_milli", low=0),
            min_units_per_week_milli=_opt_int(args, "min_units_per_week_milli", low=0),
            weeks_per_unit=_opt_float(args, "weeks_per_unit", above=0),
            keep_units_milli=_opt_int(
                args,
                "floor_units_milli"
                if args.get("floor_units_milli") is not None
                else "keep_units_milli",
                low=0,
            ),
            reason=_opt_str(args, "reason"),
            remove=_opt_bool(args, "close", False) or _opt_bool(args, "remove", False),
            actor="mcp",
            scope=ctx.scope,
            idempotency_key=ctx.idempotency_key,
        )
    elif statement_type == "substitution":
        data = await services.inventory.manage_substitution(
            from_sku_id=SkuId(_req_int(args, "from_sku_id")),
            to_sku_id=SkuId(_req_int(args, "to_sku_id")),
            actor="mcp",
            scope=ctx.scope,
            idempotency_key=ctx.idempotency_key,
        )
    elif statement_type == "absence":
        raw_occ = _opt_str(args, "occasion") or _opt_str(args, "kind") or "away"
        if raw_occ not in ("away", "covered", "normal"):
            raise ServiceError("mcp.invalid_argument", f"Invalid absence occasion: {raw_occ}")
        data = await services.presence.set_absence(
            start_on=_req_date(args, "start_on"),
            end_on=_req_date(args, "end_on"),
            kind=cast(Literal["away", "covered", "normal"], raw_occ),
            actor="mcp",
            scope=ctx.scope,
            idempotency_key=ctx.idempotency_key,
        )
    elif statement_type == "event":
        raw_ev_occ = _opt_str(args, "occasion") or "event"
        if raw_ev_occ not in (
            "normal",
            "eating_out",
            "guests",
            "time_squeezed",
            "away",
            "covered",
            "event",
        ):
            raise ServiceError("mcp.invalid_argument", f"Invalid event occasion: {raw_ev_occ}")
        data = await services.presence.mark_event(
            slot_date=_req_date(args, "slot_date"),
            occasion=cast(Occasion, raw_ev_occ),
            dinner_needed=_opt_nullable_bool(args, "dinner_needed"),
            adults_home=_opt_int(args, "adults_home"),
            kids_home=_opt_int(args, "kids_home"),
            max_prep_minutes=_opt_int(args, "max_prep_minutes"),
            calendar_uid=_opt_str(args, "calendar_uid"),
            actor="mcp",
            scope=ctx.scope,
            idempotency_key=ctx.idempotency_key,
        )
    elif statement_type == "calendar":
        raw_cls = _req_str(args, "classification")
        occ_map: dict[str, Occasion] = {
            "away": "away",
            "eating_out": "eating_out",
            "guests": "guests",
            "time_squeezed": "time_squeezed",
            "ignore": "normal",
        }
        if raw_cls not in occ_map:
            raise ServiceError("mcp.invalid_argument", f"Invalid classification: {raw_cls}")
        data = await services.presence.mark_event(
            slot_date=_req_date(args, "slot_date"),
            occasion=occ_map[raw_cls],
            adults_home=_opt_int(args, "adults_home"),
            kids_home=_opt_int(args, "kids_home"),
            max_prep_minutes=_opt_int(args, "max_prep_minutes"),
            calendar_uid=_req_str(args, "calendar_uid"),
            actor="mcp",
            scope=ctx.scope,
            idempotency_key=ctx.idempotency_key,
        )
    elif statement_type == "fact":
        data = await services.inventory.remember_fact(
            subject=_opt_str(args, "subject") or "household",
            predicate=_opt_str(args, "predicate") or "note",
            value=_req_str(args, "content"),
            actor="mcp",
            scope=ctx.scope,
            idempotency_key=ctx.idempotency_key,
        )
    elif statement_type == "schedule":
        data = await services.inventory.manage_schedule_override(
            target_delivery_on=_opt_date(args, "target_delivery_on"),
            horizon_days=_opt_int(args, "horizon_days"),
            hold_automation_until=_opt_date(args, "hold_automation_until"),
            reason=_opt_str(args, "reason") or _opt_str(args, "content"),
            close=_opt_bool(args, "close", False),
            actor="mcp",
            scope=ctx.scope,
            idempotency_key=ctx.idempotency_key,
        )
    elif statement_type == "gap":
        content = _req_str(args, "content")
        data = await services.inventory.cannot_do_yet(
            words=content,
            missing=_opt_str(args, "missing") or content,
            gap_class=_opt_str(args, "gap_class") or "unsupported_instruction",
            actor="mcp",
            scope=ctx.scope,
            idempotency_key=ctx.idempotency_key,
        )
    else:
        raise ServiceError("mcp.invalid_argument", f"Unknown statement_type: {statement_type}")
    return ToolDispatchOutcome(data=data)


async def _h_set_cart_item(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    sku_id = SkuId(_req_int(args, "sku_id"))
    qty_milli = _opt_int(args, "quantity_milli")
    if qty_milli is None:
        raw_qty = _opt_float(args, "quantity")
        if raw_qty is None:
            raise ServiceError("mcp.invalid_argument", "Provide quantity_milli or quantity")
        qty_milli = round(raw_qty * 1000)
    data = await services.cart.set_item_quantity(
        sku_id=sku_id,
        quantity_milli=qty_milli,
        authority=ctx.authority,
        dry_run=_opt_bool(args, "dry_run", False),
        cycle_id=_opt_str(args, "cycle_id"),
        actor="mcp",
        scope=ctx.scope,
        idempotency_key=ctx.idempotency_key,
    )
    return ToolDispatchOutcome(data=data)


async def _h_sync_cart(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    proposal_id = _req_int(args, "proposal_id")
    dry_run = _opt_bool(args, "dry_run", False)
    want_reserve = _opt_bool(args, "reserve_slot", False)
    slot_ref = _opt_str(args, "slot_ref")
    target_delivery_on = _opt_date(args, "target_delivery_on")

    data = await services.cart.sync_proposal(
        proposal_id=proposal_id,
        authority=ctx.authority,
        dry_run=dry_run,
        actor="mcp",
        scope=ctx.scope,
        idempotency_key=ctx.idempotency_key,
    )
    if want_reserve and not dry_run and data.get("status") == "applied":
        synced_cycle = data.get("cycle_id")
        if (
            target_delivery_on is not None
            and isinstance(synced_cycle, str)
            and not is_delivery_for_cycle(target_delivery_on, date.fromisoformat(synced_cycle))
        ):
            raise ServiceError(
                "slots.date_mismatch",
                f"target_delivery_on ({target_delivery_on.isoformat()}) does not match "
                f"synced cycle ({synced_cycle})",
            )
        slot_res = await services.cart.reserve_slot(
            slot_ref=slot_ref,
            target_delivery_on=target_delivery_on,
            authority=ctx.authority,
            actor="mcp",
            scope=ctx.scope,
        )
        data["slot"] = slot_res
        arrives, cycle_id = slot_res.get("delivery_on"), data.get("cycle_id")
        if isinstance(arrives, str) and isinstance(cycle_id, str):
            data["dinners_missed_by_slot"] = services.cart.dinners_missed_by_delivery(
                cycle_id, date.fromisoformat(arrives)
            )
    return ToolDispatchOutcome(data=data)


async def _h_get_pantry_context(
    services: ServiceContainer, _ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    raw_storage = _opt_str(args, "storage") or "all"
    if raw_storage not in ("all", "chilled", "ambient", "frozen"):
        raise ServiceError("mcp.invalid_argument", f"Invalid storage filter: {raw_storage}")
    data = services.inventory.get_pantry_context(
        storage=cast(StorageFilter, raw_storage),
        max_items=_opt_int(args, "max_items", low=1) or 120,
        max_bytes=_opt_int(args, "max_bytes", low=1) or 24_000,
    )
    return ToolDispatchOutcome(data=data)


async def _h_update_pantry(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    raw_mode = _opt_str(args, "mode")
    raw_items = args.get("items")
    raw_session_id = _opt_str(args, "session_id")
    is_batch = raw_mode is not None or raw_items is not None or raw_session_id is not None

    if is_batch:
        if ctx.scope not in ("mcp_chat", "mcp_full"):
            raise ServiceError(
                "mcp.scope_denied",
                "Batch provisional/confirm pantry updates require mcp_chat or mcp_full scope",
            )
        eff_mode: Literal["provisional", "confirm"]
        if raw_mode is None:
            eff_mode = "confirm"
        elif raw_mode in ("provisional", "confirm"):
            eff_mode = cast(Literal["provisional", "confirm"], raw_mode)
        else:
            raise ServiceError("mcp.invalid_argument", f"Invalid update_pantry mode: {raw_mode}")

        batch_items: list[Mapping[str, object]] = []
        if raw_items is not None:
            if not isinstance(raw_items, Sequence) or isinstance(raw_items, (str, bytes)):
                raise ServiceError("mcp.invalid_argument", "items must be a list of objects")
            for idx, entry in enumerate(raw_items):
                if not isinstance(entry, Mapping):
                    raise ServiceError("mcp.invalid_argument", f"items[{idx}] must be an object")
                batch_items.append(entry)

        raw_obs = _opt_str(args, "observed_at")
        obs_dt: datetime | None = None
        if raw_obs is not None:
            try:
                obs_dt = parse_utc(raw_obs)
            except ValueError as exc:
                raise ServiceError(
                    "mcp.invalid_argument", f"Invalid observed_at ISO timestamp: {raw_obs}"
                ) from exc

        raw_zone = _opt_str(args, "zone")
        zone_val: Literal["fridge", "freezer", "pantry", "mixed"] | None = None
        if raw_zone is not None:
            if raw_zone not in ("fridge", "freezer", "pantry", "mixed"):
                raise ServiceError("mcp.invalid_argument", f"Invalid zone: {raw_zone}")
            zone_val = cast(Literal["fridge", "freezer", "pantry", "mixed"], raw_zone)

        default_origin = "photo" if eff_mode == "provisional" else "question"
        raw_origin = _opt_str(args, "origin") or default_origin
        if raw_origin not in ("photo", "question", "manual"):
            raise ServiceError("mcp.invalid_argument", f"Invalid origin: {raw_origin}")

        data = await services.inventory.update_pantry_batch(
            mode=eff_mode,
            items=batch_items,
            session_id=raw_session_id,
            base_revision=_opt_str(args, "base_revision"),
            strict_revision=_opt_bool(args, "strict_revision", False),
            observed_at=obs_dt,
            zone=zone_val,
            ttl_hours=_opt_int(args, "ttl_hours", low=1, high=24 * 14) or 24,
            origin=cast(Literal["photo", "question", "manual"], raw_origin),
            exclude_concepts=_opt_str_list(args, "exclude_concepts"),
            actor="mcp",
            scope=ctx.scope,
            idempotency_key=ctx.idempotency_key,
        )
        return ToolDispatchOutcome(data=data)

    raw_status = _req_str(args, "status")
    if raw_status not in ("have_enough", "low", "empty", "discarded"):
        raise ServiceError("mcp.invalid_argument", f"Invalid pantry status: {raw_status}")
    raw_sid = _opt_int(args, "sku_id")
    raw_ra = _opt_str(args, "residual_action")
    ra_val: ResidualAction | None = None
    if raw_ra is not None:
        if raw_ra not in ("preserve", "replace", "clear"):
            raise ServiceError("mcp.invalid_argument", f"Invalid residual_action: {raw_ra}")
        ra_val = cast(ResidualAction, raw_ra)
    raw_us = args.get("use_soon")
    if raw_us is not None and not isinstance(raw_us, bool):
        raise ServiceError("mcp.invalid_argument", "use_soon must be a boolean")
    raw_origin_single = _opt_str(args, "origin") or "manual"
    if raw_origin_single not in ("manual", "photo", "question"):
        raise ServiceError("mcp.invalid_argument", f"Invalid origin: {raw_origin_single}")

    data = await services.inventory.note_depletion(
        concept_key=_req_str(args, "concept_key"),
        level=cast(StockStatus, raw_status),
        sku_id=SkuId(raw_sid) if raw_sid is not None else None,
        units_milli=_opt_int(args, "units_milli"),
        residual_fraction=_opt_float(args, "residual_fraction"),
        residual_action=ra_val,
        use_soon=raw_us,
        origin=cast(Literal["manual", "photo", "question"], raw_origin_single),
        actor="mcp",
        scope=ctx.scope,
        idempotency_key=ctx.idempotency_key,
    )
    return ToolDispatchOutcome(data=data)


async def _h_ask_human(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    data = await services.inventory.ask_human(
        question_text=_req_str(args, "question_text"),
        subject=_opt_str(args, "subject"),
        options=_opt_str_list(args, "options"),
        expected_value_minor=(
            2500 if (value := _opt_int(args, "expected_value_minor", low=0)) is None else value
        ),
        actor="mcp",
        scope=ctx.scope,
        idempotency_key=ctx.idempotency_key,
    )
    return ToolDispatchOutcome(data=data)


async def _h_mark_event(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    raw_occ = _opt_str(args, "occasion") or "event"
    if raw_occ not in (
        "normal",
        "eating_out",
        "guests",
        "time_squeezed",
        "away",
        "covered",
        "event",
    ):
        raise ServiceError("mcp.invalid_argument", f"Invalid occasion: {raw_occ}")
    data = await services.presence.mark_event(
        slot_date=_req_date(args, "slot_date"),
        occasion=cast(Occasion, raw_occ),
        dinner_needed=_opt_nullable_bool(args, "dinner_needed"),
        adults_home=_opt_int(args, "adults_home"),
        kids_home=_opt_int(args, "kids_home"),
        max_prep_minutes=_opt_int(args, "max_prep_minutes"),
        calendar_uid=_opt_str(args, "calendar_uid"),
        actor="mcp",
        scope=ctx.scope,
        idempotency_key=ctx.idempotency_key,
    )
    return ToolDispatchOutcome(data=data)


async def _h_cannot_do_yet(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    content = _req_str(args, "content")
    data = await services.inventory.cannot_do_yet(
        words=content,
        missing=_opt_str(args, "missing") or content,
        gap_class=_opt_str(args, "gap_class") or "unsupported_instruction",
        actor="mcp",
        scope=ctx.scope,
        idempotency_key=ctx.idempotency_key,
    )
    return ToolDispatchOutcome(data=data)


async def _h_file_learned_lesson(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    raw_kind = _req_str(args, "kind")
    if raw_kind not in (
        "human_managed",
        "weekly_cap",
        "slow_staple",
        "substitution",
        "soft_exclude",
    ):
        raise ServiceError("mcp.invalid_argument", f"Invalid lesson kind: {raw_kind}")
    raw_sid = _opt_int(args, "sku_id")
    raw_to = _opt_int(args, "to_sku_id")
    data = await services.retro.file_learned_lesson(
        kind=cast(LessonKind, raw_kind),
        target_key=_req_str(args, "target_key"),
        summary_text=_req_str(args, "summary_text"),
        sku_id=SkuId(raw_sid) if raw_sid is not None else None,
        to_sku_id=SkuId(raw_to) if raw_to is not None else None,
        pattern=_opt_str(args, "pattern"),
        feedback_id=_opt_int(args, "feedback_id"),
        actor="mcp",
        scope=ctx.scope,
        idempotency_key=ctx.idempotency_key,
    )
    return ToolDispatchOutcome(data=data)


async def _h_undo_learned_lesson(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    data = await services.retro.undo_learned_lesson(
        lesson_id=_req_str(args, "lesson_id"),
        actor="mcp",
        scope=ctx.scope,
        idempotency_key=ctx.idempotency_key,
    )
    return ToolDispatchOutcome(data=data)


async def _h_propose_retro_question(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    data = await services.retro.propose_retro_question(
        question_text=_req_str(args, "question_text"),
        subject=_opt_str(args, "subject"),
        expected_value_minor=(
            2500 if (value := _opt_int(args, "expected_value_minor", low=0)) is None else value
        ),
        options=_opt_str_list(args, "options"),
        actor="mcp",
        scope=ctx.scope,
        idempotency_key=ctx.idempotency_key,
    )
    return ToolDispatchOutcome(data=data)


async def _h_record_turn(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    raw_role = _opt_str(args, "role") or "agent"
    if raw_role not in ("user", "agent"):
        raise ServiceError("mcp.invalid_argument", f"Invalid role: {raw_role}")
    raw_chan = _opt_str(args, "channel") or "mcp"
    if raw_chan not in ("mcp", "cli", "notification", "t3", "assist", "ui"):
        raise ServiceError("mcp.invalid_argument", f"Invalid channel: {raw_chan}")
    data = await services.retro.record_turn(
        role=cast(Literal["user", "agent"], raw_role),
        content=_req_str(args, "content"),
        channel=cast(Literal["mcp", "cli", "notification", "t3", "assist", "ui"], raw_chan),
        author=_opt_str(args, "author"),
        actor="mcp",
        scope=ctx.scope,
        idempotency_key=ctx.idempotency_key,
    )
    return ToolDispatchOutcome(data=data)


async def _h_mark_lessons_shown(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    data = await services.retro.mark_lessons_shown(
        lesson_ids=_opt_str_list(args, "lesson_ids"),
        actor="mcp",
        scope=ctx.scope,
        idempotency_key=ctx.idempotency_key,
    )
    return ToolDispatchOutcome(data=data)


async def _h_register_inbox_thread(
    services: ServiceContainer, ctx: McpCallContext, args: Mapping[str, object]
) -> ToolDispatchOutcome:
    data = await services.inventory.register_inbox_thread(
        item_id=_req_str(args, "item_id"),
        fingerprint=_opt_str(args, "fingerprint") or _req_str(args, "item_id"),
        thread_id=_req_str(args, "thread_id"),
        actor="mcp",
        scope=ctx.scope,
        idempotency_key=ctx.idempotency_key,
    )
    return ToolDispatchOutcome(data=data)


# ---------------------------------------------------------------------------
# Declarative Registry (Canonical v2 Tools Only, Zero Legacy v1 Aliases)
# ---------------------------------------------------------------------------

_IDEMPOTENCY_PROP: dict[str, object] = {
    "type": "string",
    "minLength": 1,
    "maxLength": 128,
    "description": "Optional idempotency key (1-128 chars) for safe retries.",
}

_RAW_TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="answer_question",
        description=(
            "Answer a household preference, stocktake, or dinner-rating question. "
            "Cannot grant allergen trust or attest allergen safety over MCP."
        ),
        mutating=True,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_default", "mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "question_id": {"type": "integer"},
                "answer": {"type": "string"},
                "idempotency_key": _IDEMPOTENCY_PROP,
            },
            "required": ["question_id", "answer"],
        },
        handler=_h_answer_question,
    ),
    ToolSpec(
        name="ask_human",
        description=(
            "Queue a concise question for the household with estimated value in minor units."
        ),
        mutating=True,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_plan", "mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "question_text": {"type": "string"},
                "subject": {"type": "string"},
                "options": {"type": "array", "items": {"type": "string"}},
                "expected_value_minor": {"type": "integer"},
                "idempotency_key": _IDEMPOTENCY_PROP,
            },
            "required": ["question_text"],
        },
        handler=_h_ask_human,
    ),
    ToolSpec(
        name="build_cart",
        description=(
            "Run the deterministic cart composer for the active cycle (dry_run=True default) "
            "and persist a cart proposal with totals, reasons, and warnings. Leave out "
            "cycle_anchor_on and horizon_days to shop for the planned cycle. Tell the household "
            "about dinners_without_ingredients: nothing was bought for those. dinners_not_needed "
            "are evenings nobody eats at home, and cycle_skipped means nothing is needed at all. "
            "An explicit horizon_days also buys what is planned under later cycles in those days. "
            "Only a proposal built with dry_run=false can be synced."
        ),
        mutating=True,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_default", "mcp_plan", "mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "cycle_anchor_on": {"type": "string", "format": "date"},
                "horizon_days": {"type": "integer", "minimum": 1, "maximum": 21},
                "target_delivery_on": {
                    "type": "string",
                    "format": "date",
                    "description": (
                        "Leaves out dinners before this delivery. Automation then aims for that "
                        "day until a slot is picked."
                    ),
                },
                "dry_run": {"type": "boolean", "default": True},
                "idempotency_key": _IDEMPOTENCY_PROP,
            },
        },
        handler=_h_build_cart,
    ),
    ToolSpec(
        name="cannot_do_yet",
        description="Record an unsupported household instruction as a capability gap.",
        mutating=True,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_retro", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "content": {"type": "string"},
                "idempotency_key": _IDEMPOTENCY_PROP,
            },
            "required": ["content"],
        },
        handler=_h_cannot_do_yet,
    ),
    ToolSpec(
        name="edit_dinner",
        description=(
            "Swap, skip, adjust portions/ingredients, or rate a dinner. "
            "Applies explicit sku_id precedence and echoes canonical SKU and pack details. "
            "An ingredient choice applies to that evening only, and is bought in addition when "
            "the recipe has nothing like it. Choosing a recipe for an evening marked away or out "
            "means somebody is home after all (presence_reopened). "
            "The rating 'never' also clears coming evenings the planner gave that recipe; "
            "still_planned_dates are the household's own picks, so ask about those."
        ),
        mutating=True,
        ceiling_guarded=True,
        scopes=frozenset({"mcp_default", "mcp_plan", "mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "plan_date": {"type": "string", "format": "date"},
                "recipe_id": {"type": "string"},
                "status": {
                    "type": "string",
                    "enum": ["proposed", "accepted", "cooked", "skipped", "dropped"],
                },
                "portions": {"type": "number"},
                "rating": {"type": "string", "enum": ["again", "fine", "never"]},
                "ingredient_sku_id": {"type": "integer"},
                "ingredient_query": {"type": "string"},
                "idempotency_key": _IDEMPOTENCY_PROP,
            },
            "required": ["plan_date"],
        },
        handler=_h_edit_dinner,
    ),
    ToolSpec(
        name="explain_cart",
        description=(
            "Explain active proposal lines, budget target, headroom, and preserved human edits. "
            "Optionally attaches an HTML cart_summary card."
        ),
        mutating=False,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_read", "mcp_default", "mcp_plan", "mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "cycle_id": {"type": "string"},
                "include_html": {"type": "boolean", "default": False},
            },
        },
        handler=_h_explain_cart,
    ),
    ToolSpec(
        name="file_learned_lesson",
        description=(
            "File a precision-only learned lesson backed by required delivery signals or "
            "non-model feedback."
        ),
        mutating=True,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_retro", "mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": [
                        "human_managed",
                        "weekly_cap",
                        "slow_staple",
                        "substitution",
                        "soft_exclude",
                    ],
                },
                "target_key": {"type": "string"},
                "summary_text": {"type": "string"},
                "sku_id": {"type": "integer"},
                "to_sku_id": {"type": "integer"},
                "pattern": {"type": "string"},
                "feedback_id": {"type": "integer"},
                "idempotency_key": _IDEMPOTENCY_PROP,
            },
            "required": ["kind", "target_key", "summary_text"],
        },
        handler=_h_file_learned_lesson,
    ),
    ToolSpec(
        name="get_card",
        description=(
            "Build a strictly read-only structured card view (week, recipe, stock_check, "
            "swap_picker, or cart_summary) with optional zero-JS HTML attachment."
        ),
        mutating=False,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_read", "mcp_default", "mcp_plan", "mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": ["week", "recipe", "stock_check", "swap_picker", "cart_summary"],
                },
                "cycle_anchor_on": {"type": "string", "format": "date"},
                "cycle_id": {"type": "string"},
                "plan_date": {"type": "string", "format": "date"},
                "recipe_id": {"type": "string"},
                "replacing": {"type": "string"},
                "sku_id": {"type": "integer"},
                "include_html": {"type": "boolean", "default": False},
            },
            "required": ["kind"],
        },
        handler=_h_get_card,
    ),
    ToolSpec(
        name="get_cart",
        description="Read live or cached cart lines with human vs agent ownership and open orders.",
        mutating=False,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_read", "mcp_default", "mcp_plan", "mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "use_live": {"type": "boolean", "default": True},
            },
        },
        handler=_h_get_cart,
    ),
    ToolSpec(
        name="get_dinners",
        description=(
            "Show the upcoming cycle dinner schedule or a single evening's recipe details. "
            "Without days it shows the whole cycle. "
            "Optionally attaches an HTML week or recipe card."
        ),
        mutating=False,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_read", "mcp_default", "mcp_plan", "mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "cycle_anchor_on": {"type": "string", "format": "date"},
                "plan_date": {"type": "string", "format": "date"},
                "days": {"type": "integer", "minimum": 1, "maximum": 21},
                "include_html": {"type": "boolean", "default": False},
            },
        },
        handler=_h_get_dinners,
    ),
    ToolSpec(
        name="get_pantry_context",
        description=(
            "Fast read-only household grounding snapshot for stock checks: active cycle info, "
            "ranked stocktake candidates, upcoming dinner ingredients, known SKUs with exact "
            "pack variants, recent stock-check status, and expiring use_soon items."
        ),
        mutating=False,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "storage": {
                    "type": "string",
                    "enum": ["all", "chilled", "ambient", "frozen"],
                    "default": "all",
                },
                "max_items": {"type": "integer", "minimum": 1, "maximum": 200, "default": 120},
                "max_bytes": {
                    "type": "integer",
                    "minimum": 2048,
                    "maximum": 48000,
                    "default": 24000,
                },
            },
        },
        handler=_h_get_pantry_context,
    ),
    ToolSpec(
        name="get_pending_inbox",
        description="List pending household inbox items awaiting triage or notification.",
        mutating=False,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_chat", "mcp_full"}),
        input_schema={"type": "object", "properties": {}},
        handler=_h_get_pending_inbox,
    ),
    ToolSpec(
        name="get_retro_evidence",
        description="Read post-delivery scorecards, implicit signals, posteriors, and lessons.",
        mutating=False,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_read", "mcp_retro", "mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
        },
        handler=_h_get_retro_evidence,
    ),
    ToolSpec(
        name="get_scorecard_history",
        description="Read recent delivery reconciliation scorecards.",
        mutating=False,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_read", "mcp_retro", "mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 52},
            },
        },
        handler=_h_get_scorecard_history,
    ),
    ToolSpec(
        name="get_situation",
        description=(
            "Authoritative household snapshot: cycle (anchor, length, whether it is ordered or "
            "skipped because nobody eats at home), open questions, inbox items, "
            "unclassified calendar events, unshown lessons, and poll health."
        ),
        mutating=False,
        ceiling_guarded=False,
        scopes=ALL_SCOPES,
        input_schema={
            "type": "object",
            "properties": {
                "horizon_days": {"type": "integer", "minimum": 1, "maximum": 30},
            },
        },
        handler=_h_get_situation,
    ),
    ToolSpec(
        name="list_slots",
        description=(
            "List available delivery slots with local delivery dates, cutoffs, and prices "
            "(live with poll_state cache fallback)."
        ),
        mutating=False,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_read", "mcp_default", "mcp_plan", "mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "on_date": {"type": "string", "format": "date"},
                "from_date": {"type": "string", "format": "date"},
                "to_date": {"type": "string", "format": "date"},
                "use_live": {"type": "boolean", "default": True},
            },
        },
        handler=_h_list_slots,
    ),
    ToolSpec(
        name="mark_event",
        description=(
            "Record a presence occasion and headcount for one day. Use occasion normal with "
            "adults_home and kids_home when only some of the household is home. With calendar_uid "
            "it classifies that calendar event, and applies to every day the event covers."
        ),
        mutating=True,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_plan", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "slot_date": {"type": "string", "format": "date"},
                "occasion": {
                    "type": "string",
                    "enum": [
                        "normal",
                        "eating_out",
                        "guests",
                        "time_squeezed",
                        "away",
                        "covered",
                        "event",
                    ],
                },
                "dinner_needed": {"type": "boolean"},
                "adults_home": {"type": "integer", "minimum": 0},
                "kids_home": {"type": "integer", "minimum": 0},
                "max_prep_minutes": {"type": "integer", "minimum": 0},
                "calendar_uid": {"type": "string"},
                "idempotency_key": _IDEMPOTENCY_PROP,
            },
            "required": ["slot_date"],
        },
        handler=_h_mark_event,
    ),
    ToolSpec(
        name="mark_lessons_shown",
        description="Mark specified learned lessons as shown to the household.",
        mutating=True,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "lesson_ids": {"type": "array", "items": {"type": "string"}},
                "idempotency_key": _IDEMPOTENCY_PROP,
            },
            "required": ["lesson_ids"],
        },
        handler=_h_mark_lessons_shown,
    ),
    ToolSpec(
        name="plan_dinners",
        description=(
            "Plan dinners for a cycle without overwriting household-chosen or skipped dates, "
            "refusing recipes blocked by hard allergen rules. cycle_anchor_on is the delivery "
            "day that brings the food; dinners before it come back as earlier_cycle_dates and "
            "belong to an earlier cart."
        ),
        mutating=True,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_plan", "mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "cycle_anchor_on": {"type": "string", "format": "date"},
                "selections": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "plan_date": {"type": "string", "format": "date"},
                            "recipe_id": {"type": "string"},
                            "portions": {"type": "number"},
                            "status": {
                                "type": "string",
                                "enum": ["proposed", "accepted", "skipped"],
                            },
                        },
                        "required": ["plan_date"],
                    },
                },
                "idempotency_key": _IDEMPOTENCY_PROP,
            },
            "required": ["cycle_anchor_on", "selections"],
        },
        handler=_h_plan_dinners,
    ),
    ToolSpec(
        name="propose_retro_question",
        description="Propose a follow-up household question after delivery reconciliation.",
        mutating=True,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_retro", "mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "question_text": {"type": "string"},
                "subject": {"type": "string"},
                "expected_value_minor": {"type": "integer"},
                "options": {"type": "array", "items": {"type": "string"}},
                "idempotency_key": _IDEMPOTENCY_PROP,
            },
            "required": ["question_text"],
        },
        handler=_h_propose_retro_question,
    ),
    ToolSpec(
        name="recall",
        description="Recall active household rules, product policies, substitutions, and facts.",
        mutating=False,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_retro", "mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            },
        },
        handler=_h_recall,
    ),
    ToolSpec(
        name="record_household_rule",
        description=(
            "Route a typed household statement into rules (add/tighten only; never weaken hard "
            "rules over MCP), policies, substitutions, absences, events, calendar classifications, "
            "order schedule overrides, facts, or capability gaps. An absence is away (the "
            "household uses nothing), covered (others cook, staples still run down) or normal "
            "(takes an absence back). An event or calendar statement may carry adults_home, "
            "kids_home, max_prep_minutes and dinner_needed. After a new hard rule, "
            "dinners_affected lists what was dropped and which own picks are still planned, "
            "cart_removed what left the cart, and cart_still_blocked and open_order_blocked what "
            "the household has to take out itself: tell them."
        ),
        mutating=True,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_default", "mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "statement_type": {
                    "type": "string",
                    "enum": [
                        "rule",
                        "policy",
                        "substitution",
                        "absence",
                        "event",
                        "calendar",
                        "schedule",
                        "fact",
                        "gap",
                    ],
                },
                "idempotency_key": _IDEMPOTENCY_PROP,
            },
            "required": ["statement_type"],
            "additionalProperties": True,
        },
        handler=_h_record_household_rule,
    ),
    ToolSpec(
        name="record_turn",
        description="Record a household or agent conversation turn in messages.",
        mutating=True,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_plan", "mcp_retro", "mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "role": {"type": "string", "enum": ["user", "agent"]},
                "content": {"type": "string"},
                "channel": {
                    "type": "string",
                    "enum": ["mcp", "cli", "notification", "t3", "assist", "ui"],
                },
                "author": {"type": "string"},
                "idempotency_key": _IDEMPOTENCY_PROP,
            },
            "required": ["content"],
        },
        handler=_h_record_turn,
    ),
    ToolSpec(
        name="register_inbox_thread",
        description="Bind an inbox item to a conversation thread_id for client URL deep-linking.",
        mutating=True,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "item_id": {"type": "string"},
                "thread_id": {"type": "string"},
                "idempotency_key": _IDEMPOTENCY_PROP,
            },
            "required": ["item_id", "thread_id"],
        },
        handler=_h_register_inbox_thread,
    ),
    ToolSpec(
        name="review_cart_edits",
        description="Inspect recorded human cart edits for the active or specified cycle.",
        mutating=False,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_read", "mcp_plan", "mcp_retro", "mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "cycle_id": {"type": "string"},
            },
        },
        handler=_h_review_cart_edits,
    ),
    ToolSpec(
        name="save_own_dinner",
        description="Create or update a household-authored recipe (source='own').",
        mutating=True,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_default", "mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "ingredients": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "sku_id": {"type": "integer"},
                            "name": {"type": "string"},
                            "quantity": {
                                "type": "number",
                                "description": "For the whole dinner, not per portion.",
                            },
                            "unit": {
                                "type": "string",
                                "description": (
                                    "pack (default), stk, g, kg, ml, cl, dl, l, ss or ts."
                                ),
                            },
                            "is_basic": {
                                "type": "boolean",
                                "description": "Always at home, never bought for this dinner.",
                            },
                        },
                    },
                },
                "base_portions": {
                    "type": "number",
                    "description": "How many the quantities are for. Default 4.",
                },
                "prep_minutes": {"type": "integer"},
                "steps": {"type": "array", "items": {"type": "string"}},
                "tips": {"type": "array", "items": {"type": "string"}},
                "kinds": {"type": "array", "items": {"type": "string"}},
                "recipe_id": {"type": "string"},
                "idempotency_key": _IDEMPOTENCY_PROP,
            },
            "required": ["title", "ingredients"],
        },
        handler=_h_save_own_dinner,
    ),
    ToolSpec(
        name="show_recipe",
        description=(
            "Show a recipe card in one call. Pass the user's words as query (today, tomorrow, "
            "a weekday, a date, a dish, an ingredient or a category, Norwegian or English) or "
            "a recipe_id. Returns render.path and render.height for html_render, a one line "
            "summary, choices when several match, or found=false when nothing is saved."
        ),
        mutating=False,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_default", "mcp_plan", "mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "recipe_id": {"type": "string"},
                "plan_date": {"type": "string", "format": "date"},
                "portions": {"type": "number", "minimum": 0.5, "maximum": 100},
            },
        },
        handler=_h_show_recipe,
    ),
    ToolSpec(
        name="write_recipe",
        description=(
            "Write and save a new recipe when show_recipe found none. A strong model writes it "
            "in the background (usually under a minute); the result is shown like show_recipe."
        ),
        mutating=True,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_default", "mcp_plan", "mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "title": {"type": "string", "maxLength": 80},
                "type": {
                    "type": "string",
                    "enum": ["dinner", "baking", "breakfast", "drink", "other"],
                },
                "portions": {"type": "number", "minimum": 0.5, "maximum": 100},
                "notes": {"type": "string", "maxLength": 300},
                "aliases": {"type": "array", "items": {"type": "string"}, "maxItems": 10},
            },
            "required": ["title", "type"],
        },
        handler=_h_write_recipe,
        finish=_finish_written,
    ),
    ToolSpec(
        name="change_recipe",
        description=(
            "Change a saved recipe for good (request='mindre sukker'), undo the last change "
            "(undo=true), or set its type or aliases. Not for changes that are only for today."
        ),
        mutating=True,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_default", "mcp_plan", "mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "recipe_id": {"type": "string"},
                "request": {"type": "string", "maxLength": 400},
                "undo": {"type": "boolean", "default": False},
                "type": {
                    "type": "string",
                    "enum": ["dinner", "baking", "breakfast", "drink", "other"],
                },
                "aliases": {"type": "array", "items": {"type": "string"}, "maxItems": 10},
                "portions": {"type": "number", "minimum": 0.5, "maximum": 100},
            },
            "required": ["recipe_id"],
        },
        handler=_h_change_recipe,
        finish=_finish_written,
    ),
    ToolSpec(
        name="add_missing_to_cart",
        description=(
            "When the user answers 'legg til' after a recipe card: add the items the card "
            "marked as missing to the cart, within the normal limits and allergy gates."
        ),
        mutating=True,
        ceiling_guarded=True,
        scopes=frozenset({"mcp_default", "mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {"recipe_id": {"type": "string"}},
            "required": ["recipe_id"],
        },
        handler=_h_add_missing_to_cart,
    ),
    ToolSpec(
        name="search_products",
        description=(
            "Search the store catalogue with prices, availability, and effective EU-14 "
            "allergen verdicts."
        ),
        mutating=False,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_read", "mcp_default", "mcp_plan", "mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                "use_live": {"type": "boolean", "default": True},
            },
            "required": ["query"],
        },
        handler=_h_search_products,
    ),
    ToolSpec(
        name="search_recipes",
        description="Search stored and store recipes annotated with allergen verdicts.",
        mutating=False,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_read", "mcp_default", "mcp_plan", "mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                "include_store": {"type": "boolean", "default": True},
            },
            "required": ["query"],
        },
        handler=_h_search_recipes,
    ),
    ToolSpec(
        name="set_cart_item",
        description=(
            "Add, update absolute quantity_milli, or remove (quantity_milli=0) a SKU in the "
            "live cart via apply_cart with ceiling and allergen enforcement. The amount is kept "
            "when the cart is rebuilt, until it is set again or the order is placed."
        ),
        mutating=True,
        ceiling_guarded=True,
        scopes=frozenset({"mcp_default", "mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "sku_id": {"type": "integer"},
                "quantity_milli": {"type": "integer", "minimum": 0},
                "quantity": {"type": "number", "minimum": 0},
                "dry_run": {"type": "boolean", "default": False},
                "cycle_id": {"type": "string"},
                "idempotency_key": _IDEMPOTENCY_PROP,
            },
            "required": ["sku_id"],
        },
        handler=_h_set_cart_item,
    ),
    ToolSpec(
        name="show_open_order",
        description="Show open or amendable orders for this household.",
        mutating=False,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_read", "mcp_chat", "mcp_full"}),
        input_schema={"type": "object", "properties": {}},
        handler=_h_show_open_order,
    ),
    ToolSpec(
        name="sync_cart",
        description=(
            "Apply the latest fresh proposal_id to the live cart via apply_cart, respecting "
            "human edits, hard allergen rules, and spending ceilings. blocked_mass_empty means "
            "the household emptied the cart: ask before filling it again. When "
            "dinners_missed_by_slot is not empty the cart does not fit the reserved delivery: "
            "run build_cart with that target_delivery_on and sync again."
        ),
        mutating=True,
        ceiling_guarded=True,
        scopes=frozenset({"mcp_default", "mcp_plan", "mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "proposal_id": {"type": "integer"},
                "dry_run": {"type": "boolean", "default": False},
                "reserve_slot": {"type": "boolean", "default": False},
                "slot_ref": {"type": "string"},
                "target_delivery_on": {"type": "string", "format": "date"},
                "idempotency_key": _IDEMPOTENCY_PROP,
            },
            "required": ["proposal_id"],
        },
        handler=_h_sync_cart,
    ),
    ToolSpec(
        name="undo_learned_lesson",
        description="Revert a previously filed learned lesson and restore its prior state.",
        mutating=True,
        ceiling_guarded=False,
        scopes=frozenset({"mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "lesson_id": {"type": "string"},
                "idempotency_key": _IDEMPOTENCY_PROP,
            },
            "required": ["lesson_id"],
        },
        handler=_h_undo_learned_lesson,
    ),
    ToolSpec(
        name="update_pantry",
        description=(
            "Record cupboard stock level or depletion. Supports single-item updates "
            "(concept_key + status) or atomic batch provisional/confirm stock checks "
            "(mode='provisional'|'confirm', items=[...], session_id, base_revision)."
        ),
        mutating=True,
        ceiling_guarded=False,
        transactional_idempotency=True,
        scopes=frozenset({"mcp_default", "mcp_chat", "mcp_full"}),
        input_schema={
            "type": "object",
            "properties": {
                "concept_key": {"type": "string"},
                "status": {
                    "type": "string",
                    "enum": ["have_enough", "low", "empty", "discarded"],
                },
                "sku_id": {"type": "integer"},
                "units_milli": {"type": "integer", "minimum": 0},
                "residual_fraction": {"type": "number", "exclusiveMinimum": 0, "maximum": 10},
                "residual_action": {
                    "type": "string",
                    "enum": ["preserve", "replace", "clear"],
                },
                "use_soon": {"type": "boolean"},
                "origin": {"type": "string", "enum": ["manual", "photo", "question"]},
                "mode": {"type": "string", "enum": ["provisional", "confirm"]},
                "session_id": {"type": "string", "minLength": 1, "maxLength": 64},
                "base_revision": {"type": "string"},
                "strict_revision": {"type": "boolean", "default": False},
                "observed_at": {"type": "string"},
                "zone": {"type": "string", "enum": ["fridge", "freezer", "pantry", "mixed"]},
                "ttl_hours": {"type": "integer", "minimum": 1, "maximum": 336, "default": 24},
                "exclude_concepts": {"type": "array", "items": {"type": "string"}},
                "items": {
                    "type": "array",
                    "maxItems": 50,
                    "items": {
                        "type": "object",
                        "properties": {
                            "sku_id": {"type": "integer"},
                            "concept_key": {"type": "string"},
                            "status": {
                                "type": "string",
                                "enum": ["have_enough", "low", "empty", "discarded"],
                            },
                            "units_milli": {"type": "integer", "minimum": 0},
                            "residual_fraction": {
                                "type": "number",
                                "exclusiveMinimum": 0,
                                "maximum": 10,
                            },
                            "residual_action": {
                                "type": "string",
                                "enum": ["preserve", "replace", "clear"],
                            },
                            "use_soon": {"type": "boolean"},
                            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                        },
                        "required": ["status"],
                    },
                },
                "idempotency_key": _IDEMPOTENCY_PROP,
            },
        },
        handler=_h_update_pantry,
    ),
)

TOOL_REGISTRY: Mapping[str, ToolSpec] = {
    spec.name: spec for spec in sorted(_RAW_TOOLS, key=lambda s: s.name)
}


def tools_for_scope(scope: McpScope) -> tuple[ToolSpec, ...]:
    """Return tools authorized for the given scope, sorted alphabetically by name."""
    return tuple(spec for spec in TOOL_REGISTRY.values() if scope in spec.scopes)
