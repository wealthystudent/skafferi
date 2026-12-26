# SPDX-License-Identifier: Apache-2.0

"""Allowlisted view DTOs shared across skafferi services, cards, mcp, and cli."""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

from skafferi.identity.money import Money
from skafferi.identity.reason import Reason

WeekDayStatus = Literal["planned", "ordered", "delivered", "skipped", "away", "missing", "sold_out"]
IngredientStatus = Literal["bought", "at_home", "theirs", "missing"]


@dataclass(frozen=True, slots=True)
class WeekDayView:
    plan_date: date
    weekday: str
    title: str
    recipe_id: str | None
    minutes: int | None
    portions: str | None
    status: WeekDayStatus
    image_url: str | None = None
    chosen_by: str | None = None
    thaw: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class WeekView:
    cycle_id: str
    anchor_on: date
    deadline_local: str | None
    days: tuple[WeekDayView, ...]


@dataclass(frozen=True, slots=True)
class RecipeIngredientView:
    label: str
    amount: str
    group: str
    status: IngredientStatus


@dataclass(frozen=True, slots=True)
class RecipeView:
    recipe_id: str
    title: str
    portions: str | None
    minutes: int | None
    difficulty: str | None
    intro: str | None
    thaw: tuple[str, ...]
    ingredients: tuple[RecipeIngredientView, ...]
    steps: tuple[str, ...]
    tips: tuple[str, ...]
    image_url: str | None = None
    allergy_notes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class StockCheckItemView:
    item_id: str
    label: str
    last_bought_on: date | None
    expected_left: str
    mistake_cost: Money


@dataclass(frozen=True, slots=True)
class StockCheckView:
    items: tuple[StockCheckItemView, ...]


@dataclass(frozen=True, slots=True)
class SwapOptionView:
    title: str
    price_diff: Money | None
    why: Reason
    is_dinner: bool


@dataclass(frozen=True, slots=True)
class SwapPickerView:
    replacing: str
    options: tuple[SwapOptionView, ...]


@dataclass(frozen=True, slots=True)
class CartChangeView:
    label: str
    change: str
    why: Reason


@dataclass(frozen=True, slots=True)
class AutoLessonView:
    lesson_id: str
    summary: str


@dataclass(frozen=True, slots=True)
class CartSummaryView:
    total: Money
    budget: Money | None
    headroom: Money | None
    lines_count: int
    changes: tuple[CartChangeView, ...]
    auto_lessons: tuple[AutoLessonView, ...]
    cycle_anchor_on: date | None = None
    updated_at: datetime | None = None


type CardView = WeekView | RecipeView | StockCheckView | SwapPickerView | CartSummaryView


def map_dinner_plan_status(
    db_status: str,
    *,
    has_ordered: bool = False,
    has_delivered: bool = False,
    is_away: bool = False,
    has_sold_out: bool = False,
) -> WeekDayStatus:
    """Map dinner_plan.status to WeekDayView status per Spec 01 §5.3."""
    if is_away:
        return "away"
    if db_status in ("skipped", "dropped"):
        return "skipped"
    if has_sold_out:
        return "sold_out"
    if db_status == "cooked" or has_delivered:
        return "delivered"
    if has_ordered:
        return "ordered"
    if db_status in ("proposed", "accepted"):
        return "planned"
    return "missing"
