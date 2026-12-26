# SPDX-License-Identifier: Apache-2.0

"""Pure domain models for skafferi.meals."""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

from skafferi.identity.allergens import SkuSafetyProfile
from skafferi.identity.ids import ItemId, SkuId
from skafferi.identity.quantity import Quantity
from skafferi.identity.reason import Reason
from skafferi.identity.taxonomy import Dept, Storage

DinnerStatus = Literal["proposed", "accepted", "skipped", "dropped", "cooked"]
DinnerChosenBy = Literal["household", "planner", "fallback"]
DinnerRating = Literal["again", "fine", "never"]


class AmbiguousIngredientError(ValueError):
    """Raised by F18 edit_dinner when free-text matching does not resolve uniquely."""

    def __init__(self, query: str, candidates: tuple[SkuId, ...]) -> None:
        super().__init__(f"Ambiguous ingredient query: {query!r}")
        self.query = query
        self.candidates = candidates


@dataclass(frozen=True, slots=True)
class MealSkuInfo:
    """SKU metadata consumed by skafferi.meals without importing skafferi.inventory."""

    sku_id: SkuId
    name: str
    concept_key: str
    dept: Dept
    storage: Storage
    brand: str | None = None
    store_category_key: str | None = None
    quantity: Quantity | None = None
    item_id: ItemId | None = None
    available: bool | None = None
    safety: SkuSafetyProfile | None = None


@dataclass(frozen=True, slots=True)
class RecipeIngredient:
    """One ingredient row inside a recipe."""

    sku_id: SkuId
    name: str
    portion_quantity_milli: int
    is_basic: bool = False
    unit_label: str = "stk"
    measure_per_portion_milli: int | None = None


@dataclass(frozen=True, slots=True)
class RecipeRecord:
    """Recipe record supporting both store recipes and household-authored own dinners."""

    recipe_id: str
    source: str
    title: str
    ingredients: tuple[RecipeIngredient, ...]
    kinds: tuple[str, ...] = ()
    prep_minutes: int | None = None
    base_portions: float = 4.0
    default_portions: float = 4.0
    times_used: int = 0
    last_used_on: date | None = None
    liked: int | None = None


@dataclass(frozen=True, slots=True)
class DinnerPlanEntry:
    """One dinner_plan slot in a cycle."""

    plan_date: date
    cycle_anchor_on: date
    recipe_id: str | None
    status: DinnerStatus
    portions: float | None = None
    chosen_by: DinnerChosenBy | None = None
    rating: DinnerRating | None = None
    reason: Reason | None = None


@dataclass(frozen=True, slots=True)
class RecurringMealRecord:
    """Effective-dated recurring meal schedule."""

    meal_id: str
    name: str
    per_weekday: dict[int, str]
    effective_from: datetime
    effective_until: datetime | None = None


@dataclass(frozen=True, slots=True)
class DinnerIngredientNeed:
    """Computed shopping need for one ingredient of a planned dinner."""

    plan_date: date
    recipe_id: str
    recipe_title: str
    source: str
    sku_id: SkuId
    quantity_milli: int
    at_home: bool
    reason: Reason
    from_recipe_id: str | None


@dataclass(frozen=True, slots=True)
class RecipeHabitStat:
    """Historical buy rate for a concept inside store recipes."""

    asked: int
    bought: int


@dataclass(frozen=True, slots=True)
class EditIngredientMatch:
    """Resolved ingredient identity from F18 edit_dinner verification."""

    sku_id: SkuId
    canonical_name: str
    quantity: Quantity | None
    warning: Reason | None = None


@dataclass(frozen=True, slots=True)
class ThawReminder:
    """Reminder emitted the evening before cooking a frozen main protein."""

    plan_date: date
    remind_on: date
    recipe_id: str
    sku_id: SkuId
    reason: Reason
