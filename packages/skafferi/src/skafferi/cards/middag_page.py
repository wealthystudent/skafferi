# SPDX-License-Identifier: Apache-2.0

"""Read-only self-contained Middag page builder for Admin Hub.

Reads planned dinners and already-written recipe cards in read-only mode, embeds them
as escaped JSON in the vendored template, enforces the 500 KiB size cap by dropping
past-day cards first, and never generates or queues recipe cards.
"""

import hashlib
import json
import re
from collections.abc import Mapping
from datetime import date, timedelta
from importlib import resources
from typing import TYPE_CHECKING, Final

from skafferi.cards.recipe_page import render_recipe_page, script_safe_json
from skafferi.meals.recipe_card import CardFormatError, RecipeCard, parse_card, show_card
from skafferi.services.cycles import (
    MAX_HORIZON_DAYS,
    is_dinner_wanted,
    load_presence_calendar,
    planned_portions,
    usual_portions,
)
from skafferi.store.domain_repo import StoredDinnerPlanRow, list_dinner_plan_with_recipes_range
from skafferi.store.recipe_cards import get_latest_card
from skafferi.store.sql import SQL_SKU_FROZEN_NAMES_BY_IDS

if TYPE_CHECKING:
    from skafferi.services import ServiceContainer

_TEMPLATE_NAME: Final = "middag_page.html"
_DATA_PLACEHOLDER: Final = "__MIDDAG_DATA__"
MAX_MIDDAG_PAGE_BYTES: Final[int] = 500 * 1024
PAST_DAYS_WINDOW: Final[int] = 6
_MAX_THAW_LABEL_CHARS: Final[int] = 48
_GENERATED_AT_RE: Final = re.compile(r'"generated_at"\s*:\s*"[^"]*"')


class MiddagPageTooLargeError(ValueError):
    """Raised when the rendered Middag page exceeds the byte limit even after pruning."""


def _template() -> str:
    return resources.files("skafferi.cards").joinpath(_TEMPLATE_NAME).read_text(encoding="utf-8")


def _short_thaw_label(name: str) -> str:
    short = name.split(",", 1)[0].strip()
    if len(short) <= _MAX_THAW_LABEL_CHARS:
        return short
    return short[: _MAX_THAW_LABEL_CHARS - 1].rstrip() + "…"


def _is_leftover_row(row: StoredDinnerPlanRow) -> bool:
    for raw in (row.rationale_json, row.adjustments_json):
        if not raw:
            continue
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            if parsed.get("leftover") is True or parsed.get("leftovers") is True:
                return True
            kind = str(parsed.get("kind") or parsed.get("reason") or "").lower()
            if "leftover" in kind or "rester" in kind:
                return True
    return row.recipe_id is not None and "rester" in row.recipe_id.lower()


def _load_ready_card(services: "ServiceContainer", recipe_id: str) -> RecipeCard | None:
    """Return an already-written, non-plain, allergy-cleared card, or None. Never writes."""
    stored = get_latest_card(services.db, services.guards.household_id, recipe_id)
    if stored is None:
        return None
    try:
        card = parse_card(stored.body)
    except CardFormatError:
        return None
    if card.plain or (not card.steps and not card.groups):
        return None
    if services.recipes.allergy_gate(card, None):
        return None
    return card


def build_middag_data(services: "ServiceContainer") -> dict[str, object]:
    """Assemble the read-only Middag JSON payload from the current dinner plan and cards."""
    now_utc = services.clock.now()
    now_local = now_utc.astimezone(services.timezone)
    today = now_local.date()
    start = today - timedelta(days=PAST_DAYS_WINDOW)
    end = today + timedelta(days=MAX_HORIZON_DAYS - 1)

    rows = list_dinner_plan_with_recipes_range(
        services.db, services.guards.household_id, start, end
    )
    cal_end = max([end, *(row.plan_date for row, _rec in rows)]) if rows else end
    calendar = load_presence_calendar(
        services.db,
        household_id=services.guards.household_id,
        start_on=start,
        end_on=cal_end,
        now=now_utc,
    )
    usual = usual_portions(services.db, services.guards.household_id)

    week_sids = sorted(
        {
            raw_sid
            for _row, rec in rows
            if rec is not None
            for item in rec.ingredients
            if isinstance((raw_sid := item.get("sku_id")), int) and not isinstance(raw_sid, bool)
        }
    )
    frozen_by_id: dict[int, str] = {}
    if week_sids:
        for fr in services.db.connection.execute(
            SQL_SKU_FROZEN_NAMES_BY_IDS, (json.dumps(week_sids),)
        ).fetchall():
            frozen_by_id[int(fr[0])] = str(fr[1])

    days: list[dict[str, object]] = []
    cards: dict[str, str] = {}

    for row, rec in rows:
        is_away = (
            row.recipe_id is not None
            and row.status not in ("skipped", "dropped", "cooked")
            and not is_dinner_wanted(row, calendar)
        )
        if row.status in ("skipped", "dropped") or is_away:
            if row.plan_date >= today:
                days.append(
                    {
                        "date": row.plan_date.isoformat(),
                        "title": "Ingen middag",
                        "note": "hoppet over",
                    }
                )
            continue

        if row.recipe_id is None or rec is None:
            continue

        card = _load_ready_card(services, rec.recipe_id)
        entry: dict[str, object] = {
            "date": row.plan_date.isoformat(),
            "title": rec.title,
        }

        minutes = card.minutes if card is not None and card.minutes > 0 else rec.prep_minutes
        if minutes is not None and minutes > 0:
            entry["minutes"] = int(minutes)

        notes: list[str] = []
        if _is_leftover_row(row):
            notes.append("rester")
        if row.plan_date >= today and frozen_by_id:
            seen_thaw: set[str] = set()
            for item in rec.ingredients:
                raw_sid = item.get("sku_id")
                if isinstance(raw_sid, int) and not isinstance(raw_sid, bool):
                    fname = frozen_by_id.get(raw_sid)
                    if fname:
                        label = _short_thaw_label(fname)
                        if label and label not in seen_thaw:
                            seen_thaw.add(label)
                            notes.append(f"tin: {label}")
        if notes:
            entry["note"] = ", ".join(notes)

        if card is not None:
            target = planned_portions(row, rec, calendar, usual=usual)
            if target is None or target <= 0:
                target = usual or rec.default_portions or card.portions
            shown = show_card(card, target, missing=frozenset())
            card_id = f"{rec.recipe_id}@{target:g}"
            if card_id not in cards:
                cards[card_id] = render_recipe_page(shown)
            entry["card"] = card_id

        days.append(entry)

    return {
        "generated_at": now_local.isoformat(timespec="seconds"),
        "week_label": f"Uke {today.isocalendar().week}",
        "days": days,
        "cards": cards,
    }


def _render_raw(template: str, data: Mapping[str, object]) -> str:
    return template.replace(_DATA_PLACEHOLDER, script_safe_json(data), 1)


def _prune_unused_cards(days: list[dict[str, object]], cards: dict[str, str]) -> dict[str, str]:
    referenced = {
        str(day["card"]) for day in days if isinstance(day.get("card"), str) and day["card"]
    }
    return {cid: html for cid, html in cards.items() if cid in referenced}


def render_middag_page(
    data: Mapping[str, object],
    *,
    today: date | None = None,
    max_bytes: int = MAX_MIDDAG_PAGE_BYTES,
) -> str:
    """Render the Middag template, dropping oldest past-day cards first if over `max_bytes`."""
    template = _template()
    raw_days = data.get("days")
    raw_cards = data.get("cards")
    days: list[dict[str, object]] = (
        [dict(d) for d in raw_days if isinstance(d, Mapping)] if isinstance(raw_days, list) else []
    )
    cards: dict[str, str] = (
        {str(k): str(v) for k, v in raw_cards.items()} if isinstance(raw_cards, Mapping) else {}
    )
    payload: dict[str, object] = {
        **data,
        "days": days,
        "cards": _prune_unused_cards(days, cards),
    }

    page = _render_raw(template, payload)
    if len(page.encode("utf-8")) <= max_bytes:
        return page

    cutoff = today.isoformat() if today is not None else None
    if cutoff is None:
        gen = data.get("generated_at")
        if isinstance(gen, str) and len(gen) >= 10:
            cutoff = gen[:10]

    if cutoff is not None:
        past_indices = sorted(
            (
                i
                for i, day in enumerate(days)
                if isinstance(day.get("date"), str)
                and str(day["date"]) < cutoff
                and day.get("card")
            ),
            key=lambda i: str(days[i]["date"]),
        )
        for idx in past_indices:
            days[idx].pop("card", None)
            payload["cards"] = _prune_unused_cards(days, cards)
            page = _render_raw(template, payload)
            if len(page.encode("utf-8")) <= max_bytes:
                return page

    size = len(page.encode("utf-8"))
    raise MiddagPageTooLargeError(f"Middag page is {size} bytes, exceeding limit of {max_bytes}")


def build_middag_page(
    services: "ServiceContainer", *, max_bytes: int = MAX_MIDDAG_PAGE_BYTES
) -> str:
    """Build and render the read-only Middag page for `services`."""
    today = services.clock.now().astimezone(services.timezone).date()
    data = build_middag_data(services)
    return render_middag_page(data, today=today, max_bytes=max_bytes)


def content_hash(page: str) -> str:
    """Stable SHA-256 hash of a rendered Middag page with `generated_at` blanked."""
    normalized = _GENERATED_AT_RE.sub('"generated_at":""', page, count=1)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()
