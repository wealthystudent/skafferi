# SPDX-License-Identifier: Apache-2.0

"""Headless structured JSON, plain-text, and optional HTML card renderer (Spec 01 §5)."""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from skafferi.cards.html import MAX_HTML_BYTES, render_html
from skafferi.identity.money import Money
from skafferi.identity.reason import Reason
from skafferi.locale import Locale
from skafferi.services.views import (
    CardView,
    CartSummaryView,
    RecipeView,
    StockCheckView,
    SwapPickerView,
    WeekView,
)

CARD_SCHEMA_VERSION: Final[int] = 1
MAX_TEXT_CHARS: Final[int] = 2000


class CardKind(StrEnum):
    WEEK = "week"
    RECIPE = "recipe"
    STOCK_CHECK = "stock_check"
    SWAP_PICKER = "swap_picker"
    CART_SUMMARY = "cart_summary"


type JsonValue = bool | int | str | list[JsonValue] | dict[str, JsonValue] | None


@dataclass(frozen=True, slots=True)
class CardPayload:
    kind: CardKind
    schema_version: int
    data: Mapping[str, JsonValue]
    text: str
    html: str | None = None


def _money_json(money: Money, locale: Locale) -> dict[str, JsonValue]:
    return {
        "amount_minor": money.amount_minor,
        "currency": money.currency,
        "display": locale.format_money(money),
    }


def _reason_json(reason: Reason, locale: Locale) -> dict[str, JsonValue]:
    params_out: dict[str, JsonValue] = {}
    for key, val in reason.params.items():
        if isinstance(val, Money):
            params_out[key] = _money_json(val, locale)
        elif isinstance(val, (bool, int, str)):
            params_out[key] = val
        else:
            params_out[key] = str(val)
    return {
        "code": reason.code,
        "params": params_out,
        "text": locale.render_reason(reason),
    }


def _clamp_text(lines: list[str]) -> str:
    joined = "\n".join(line for line in lines if line)
    if len(joined) <= MAX_TEXT_CHARS:
        return joined
    return joined[: MAX_TEXT_CHARS - 3].rstrip() + "..."


def _week_payload(view: WeekView, locale: Locale) -> tuple[dict[str, JsonValue], str]:
    days_json: list[JsonValue] = []
    lines = [locale.card_label("week_title")]
    if view.deadline_local:
        lines.append(f"{locale.card_label('deadline_label')}: {view.deadline_local}")
    if not view.days:
        lines.append(locale.card_label("empty_week"))
    for day in view.days:
        entry: dict[str, JsonValue] = {
            "date": day.plan_date.isoformat(),
            "weekday": day.weekday,
            "title": day.title,
            "recipe_id": day.recipe_id,
            "minutes": day.minutes,
            "portions": day.portions,
            "status": day.status,
        }
        if day.image_url is not None:
            entry["image_url"] = day.image_url
        if day.chosen_by is not None:
            entry["chosen_by"] = day.chosen_by
        if day.thaw:
            entry["thaw"] = list(day.thaw)
        days_json.append(entry)
        st_lbl = locale.card_label(f"status_{day.status}")
        lines.append(f"{day.weekday} ({day.plan_date.isoformat()}): {day.title} [{st_lbl}]")
    data: dict[str, JsonValue] = {
        "cycle_id": view.cycle_id,
        "anchor_on": view.anchor_on.isoformat(),
        "deadline": view.deadline_local,
        "days": days_json,
    }
    return data, _clamp_text(lines)


def _recipe_payload(view: RecipeView, locale: Locale) -> tuple[dict[str, JsonValue], str]:
    ings_json: list[JsonValue] = [
        {
            "label": ing.label,
            "amount": ing.amount,
            "group": ing.group,
            "status": ing.status,
        }
        for ing in view.ingredients
    ]
    data: dict[str, JsonValue] = {
        "recipe_id": view.recipe_id,
        "title": view.title,
        "portions": view.portions,
        "minutes": view.minutes,
        "difficulty": view.difficulty,
        "intro": view.intro,
        "thaw": list(view.thaw),
        "ingredients": ings_json,
        "steps": list(view.steps),
        "tips": list(view.tips),
    }
    if view.allergy_notes:
        data["allergy_notes"] = list(view.allergy_notes)
    lines = [view.title]
    if view.allergy_notes:
        lines.append(f"{locale.card_label('allergy_heading')}: {'; '.join(view.allergy_notes)}")
    if view.thaw:
        lines.append(f"{locale.card_label('thaw_heading')}: {', '.join(view.thaw)}")
    lines.append(locale.card_label("ingredients_heading") + ":")
    for ing in view.ingredients:
        st_lbl = locale.card_label(f"ing_{ing.status}")
        amt = f" ({ing.amount})" if ing.amount else ""
        lines.append(f"- {ing.label}{amt} [{st_lbl}]")
    if view.steps:
        lines.append(locale.card_label("steps_heading") + ":")
        for idx, step in enumerate(view.steps, start=1):
            lines.append(f"{idx}. {step}")
    return data, _clamp_text(lines)


def _stock_check_payload(view: StockCheckView, locale: Locale) -> tuple[dict[str, JsonValue], str]:
    capped = view.items[:10]
    items_json: list[JsonValue] = [
        {
            "item_id": item.item_id,
            "label": item.label,
            "last_bought_on": item.last_bought_on.isoformat() if item.last_bought_on else None,
            "expected_left": item.expected_left,
            "mistake_cost": _money_json(item.mistake_cost, locale),
        }
        for item in capped
    ]
    data: dict[str, JsonValue] = {
        "items": items_json,
        "answer_labels": {
            "have_enough": locale.card_label("have_enough"),
            "running_low": locale.card_label("running_low"),
            "empty": locale.card_label("empty"),
        },
    }
    lines = [locale.card_label("stock_check_title")]
    if not capped:
        lines.append(locale.card_label("empty_stock_check"))
    lines.extend(
        f"- {item.label}: {item.expected_left} ({locale.format_money(item.mistake_cost)})"
        for item in capped
    )
    return data, _clamp_text(lines)


def _swap_picker_payload(view: SwapPickerView, locale: Locale) -> tuple[dict[str, JsonValue], str]:
    capped = view.options[:5]
    opts_json: list[JsonValue] = [
        {
            "title": opt.title,
            "price_diff": _money_json(opt.price_diff, locale) if opt.price_diff else None,
            "why": _reason_json(opt.why, locale),
            "is_dinner": opt.is_dinner,
        }
        for opt in capped
    ]
    data: dict[str, JsonValue] = {
        "replacing": view.replacing,
        "options": opts_json,
    }
    lines = [
        locale.card_label("swap_picker_title"),
        f"{locale.card_label('replacing_label')}: {view.replacing}",
    ]
    if not capped:
        lines.append(locale.card_label("empty_options"))
    for idx, opt in enumerate(capped, start=1):
        diff = f" ({locale.format_money(opt.price_diff)})" if opt.price_diff else ""
        lines.append(f"{idx}. {opt.title}{diff} - {locale.render_reason(opt.why)}")
    return data, _clamp_text(lines)


def _cart_summary_payload(
    view: CartSummaryView, locale: Locale
) -> tuple[dict[str, JsonValue], str]:
    capped_changes = view.changes[:12]
    changes_json: list[JsonValue] = [
        {
            "label": ch.label,
            "change": ch.change,
            "why": _reason_json(ch.why, locale),
        }
        for ch in capped_changes
    ]
    lessons_json: list[JsonValue] = [
        {"lesson_id": les.lesson_id, "summary": les.summary} for les in view.auto_lessons
    ]
    data: dict[str, JsonValue] = {
        "total": _money_json(view.total, locale),
        "budget": _money_json(view.budget, locale) if view.budget is not None else None,
        "headroom": _money_json(view.headroom, locale) if view.headroom is not None else None,
        "lines_count": view.lines_count,
        "changes": changes_json,
        "auto_lessons": lessons_json,
    }
    lines = [
        f"{locale.card_label('cart_summary_title')} "
        f"({locale.card_label('items_count', count=view.lines_count)})",
        f"{locale.card_label('total_label')}: {locale.format_money(view.total)}",
    ]
    if view.budget is not None:
        lines.append(f"{locale.card_label('budget_label')}: {locale.format_money(view.budget)}")
    if view.headroom is not None:
        lines.append(f"{locale.card_label('headroom_label')}: {locale.format_money(view.headroom)}")
    lines.extend(
        f"- {ch.label} ({ch.change}): {locale.render_reason(ch.why)}" for ch in capped_changes
    )
    extra_changes = len(view.changes) - len(capped_changes)
    if extra_changes > 0:
        lines.append(locale.card_label("more_items", count=extra_changes))
    return data, _clamp_text(lines)


def render(
    view: CardView,
    *,
    locale: Locale,
    include_html: bool = False,
    image_hosts: frozenset[str] = frozenset(),
) -> CardPayload:
    """Render any allowlisted CardView to structured JSON, plain text, and optional HTML."""
    if isinstance(view, WeekView):
        kind = CardKind.WEEK
        data, text = _week_payload(view, locale)
    elif isinstance(view, RecipeView):
        kind = CardKind.RECIPE
        data, text = _recipe_payload(view, locale)
    elif isinstance(view, StockCheckView):
        kind = CardKind.STOCK_CHECK
        data, text = _stock_check_payload(view, locale)
    elif isinstance(view, SwapPickerView):
        kind = CardKind.SWAP_PICKER
        data, text = _swap_picker_payload(view, locale)
    elif isinstance(view, CartSummaryView):
        kind = CardKind.CART_SUMMARY
        data, text = _cart_summary_payload(view, locale)
    else:
        raise TypeError(f"Unsupported card view type: {type(view).__name__}")

    html_out = render_html(view, locale=locale, image_hosts=image_hosts) if include_html else None
    return CardPayload(
        kind=kind,
        schema_version=CARD_SCHEMA_VERSION,
        data=data,
        text=text,
        html=html_out,
    )


__all__ = [
    "CARD_SCHEMA_VERSION",
    "MAX_HTML_BYTES",
    "MAX_TEXT_CHARS",
    "CardKind",
    "CardPayload",
    "JsonValue",
    "render",
]
