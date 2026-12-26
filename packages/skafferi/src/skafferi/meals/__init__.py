# SPDX-License-Identifier: Apache-2.0

"""Meals engine: freshness, scaling, F13 deduction, fallback planner, F18 edit, settlement."""

from typing import Final

from skafferi.meals.editing import DECISIVE_SCORE, resolve_edit_ingredient
from skafferi.meals.fallback import compute_dinners_needed, plan_fallback
from skafferi.meals.freshness import (
    GOOD_FOR_EVENINGS,
    arrange_freshness,
    evenings_it_keeps,
    main_ingredient,
)
from skafferi.meals.models import (
    AmbiguousIngredientError,
    DinnerChosenBy,
    DinnerIngredientNeed,
    DinnerPlanEntry,
    DinnerRating,
    DinnerStatus,
    EditIngredientMatch,
    MealSkuInfo,
    RecipeHabitStat,
    RecipeIngredient,
    RecipeRecord,
    RecurringMealRecord,
    ThawReminder,
)
from skafferi.meals.scaling import (
    CUPBOARD_SHARE,
    KNOWN_FOR_DAYS,
    UNSEEN_CEILING,
    WHOLE_UNIT_SLACK,
    compute_dinner_needs,
    scale_ingredient_units,
)
from skafferi.meals.settlement import settle_menu

REASON_CODES: Final[frozenset[str]] = frozenset(
    {
        "meals.dinner_ingredient",
        "meals.ingredient_basic_at_home",
        "meals.ingredient_habit_skipped",
        "meals.fallback_selected",
        "meals.freshness_moved",
        "meals.thaw_main_ingredient",
        "meals.ingredient_name_mismatch",
        "meals.dinner_dropped_unordered",
    }
)

__all__ = [
    "CUPBOARD_SHARE",
    "DECISIVE_SCORE",
    "GOOD_FOR_EVENINGS",
    "KNOWN_FOR_DAYS",
    "REASON_CODES",
    "UNSEEN_CEILING",
    "WHOLE_UNIT_SLACK",
    "AmbiguousIngredientError",
    "DinnerChosenBy",
    "DinnerIngredientNeed",
    "DinnerPlanEntry",
    "DinnerRating",
    "DinnerStatus",
    "EditIngredientMatch",
    "MealSkuInfo",
    "RecipeHabitStat",
    "RecipeIngredient",
    "RecipeRecord",
    "RecurringMealRecord",
    "ThawReminder",
    "arrange_freshness",
    "compute_dinner_needs",
    "compute_dinners_needed",
    "evenings_it_keeps",
    "main_ingredient",
    "plan_fallback",
    "resolve_edit_ingredient",
    "scale_ingredient_units",
    "settle_menu",
]
