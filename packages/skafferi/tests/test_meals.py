# SPDX-License-Identifier: Apache-2.0

"""Unit tests for skafferi.meals (Spec 03 §5)."""

from datetime import UTC, date, datetime, timedelta

import pytest

from skafferi.identity.allergens import (
    AllergenLevel,
    AllergenSource,
    ClaimStatus,
    Eu14Allergen,
    SkuAllergen,
    SkuSafetyProfile,
)
from skafferi.identity.cart_contract import PantryResidual
from skafferi.identity.household import HouseholdRule, RuleKind, RuleMatchOn, RuleSeverity
from skafferi.identity.ids import ItemId, SkuId
from skafferi.identity.purchases import PurchaseKind
from skafferi.identity.quantity import Dimension, Quantity
from skafferi.identity.taxonomy import Dept, Storage
from skafferi.meals import (
    GOOD_FOR_EVENINGS,
    AmbiguousIngredientError,
    DinnerPlanEntry,
    MealSkuInfo,
    RecipeHabitStat,
    RecipeIngredient,
    RecipeRecord,
    arrange_freshness,
    compute_dinner_needs,
    plan_fallback,
    resolve_edit_ingredient,
    scale_ingredient_units,
    settle_menu,
)
from skafferi.presence import PresenceCalendar

_T0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
_D0 = date(2026, 3, 2)


def _cal() -> PresenceCalendar:
    return PresenceCalendar((), (), at=_T0)


def test_freshness_frozen_thaw_and_household_protection() -> None:
    assert GOOD_FOR_EVENINGS[Dept.FISH] == 2
    assert GOOD_FOR_EVENINGS[Dept.MEAT] == 3
    skus = {
        SkuId(1): MealSkuInfo(SkuId(1), "Fersk laks", "laks", Dept.FISH, Storage.CHILLED),
        SkuId(2): MealSkuInfo(SkuId(2), "Frossen torsk", "torsk", Dept.FISH, Storage.FROZEN),
        SkuId(3): MealSkuInfo(SkuId(3), "Tofu", "tofu", Dept.PLANT_PROTEIN, Storage.CHILLED),
    }
    recipes = {
        "r_fish": RecipeRecord(
            "r_fish", "oda", "Bakt laks", (RecipeIngredient(SkuId(1), "laks", 250),)
        ),
        "r_frozen": RecipeRecord(
            "r_frozen", "oda", "Torskegryte", (RecipeIngredient(SkuId(2), "torsk", 250),)
        ),
        "r_tofu": RecipeRecord(
            "r_tofu", "oda", "Tofuwok", (RecipeIngredient(SkuId(3), "tofu", 250),)
        ),
    }
    plan = [
        DinnerPlanEntry(_D0, _D0, "r_tofu", "proposed", chosen_by="planner"),
        DinnerPlanEntry(
            _D0 + timedelta(days=1), _D0, "r_frozen", "proposed", chosen_by="household"
        ),
        DinnerPlanEntry(_D0 + timedelta(days=4), _D0, "r_fish", "proposed", chosen_by="planner"),
    ]
    arranged, thaws = arrange_freshness(plan, recipes, skus, cycle_anchor_on=_D0)
    by_rec = {e.recipe_id: e.plan_date for e in arranged}
    # Fresh fish moved forward into day 0; frozen fish stays untouched on day 1
    assert by_rec["r_fish"] == _D0
    assert by_rec["r_frozen"] == _D0 + timedelta(days=1)
    assert len(thaws) == 1
    assert thaws[0].remind_on == _D0
    assert thaws[0].reason.code == "meals.thaw_main_ingredient"


def test_scale_ingredient_units_oda_quirks_and_slack() -> None:
    assert scale_ingredient_units(0, 4.0, is_basic=True) == 0
    # 0 on non-basic -> fallback 1 unit
    assert scale_ingredient_units(0, 4.0, is_basic=False) == 1
    # >= 1.0 whole units/portion capped at max(UNSEEN_CEILING=2.0, hist_max)
    assert scale_ingredient_units(1000, 4.0, is_basic=False, historical_max_units=None) == 2
    assert scale_ingredient_units(1000, 4.0, is_basic=False, historical_max_units=3.0) == 3
    # Whole-unit slack prevents buying 3 packs for 2.05
    assert scale_ingredient_units(512, 4.0, is_basic=False) == 2


def test_f13_sequential_residual_deduction_and_own_dinner_exemption() -> None:
    skus = {
        SkuId(10): MealSkuInfo(
            SkuId(10),
            "Ost 500 g",
            "ost",
            Dept.DAIRY,
            Storage.CHILLED,
            quantity=Quantity(Dimension.MASS, 500_000, "g"),
        ),
        SkuId(11): MealSkuInfo(SkuId(11), "Koriander", "koriander", Dept.PRODUCE, Storage.CHILLED),
    }
    recipes = {
        "own:1": RecipeRecord(
            "own:1",
            "own",
            "Egen grateng",
            (
                RecipeIngredient(SkuId(10), "ost", 250, measure_per_portion_milli=75_000),
                RecipeIngredient(SkuId(11), "koriander", 250),
            ),
        ),
        "oda:2": RecipeRecord(
            "oda:2",
            "oda",
            "Pasta",
            (
                RecipeIngredient(SkuId(10), "ost", 250, measure_per_portion_milli=75_000),
                RecipeIngredient(SkuId(11), "koriander", 250),
            ),
        ),
    }
    plan = [
        DinnerPlanEntry(_D0, _D0, "own:1", "accepted", portions=4.0, chosen_by="household"),
        DinnerPlanEntry(
            _D0 + timedelta(days=1), _D0, "oda:2", "accepted", portions=4.0, chosen_by="planner"
        ),
    ]
    # 350g residual covers 300g for own:1, leaving 50g (< 300g needed for oda:2)
    residuals = (PantryResidual("ost", Dimension.MASS, 350_000, _T0),)
    habits = {"koriander": RecipeHabitStat(asked=5, bought=0)}
    # Own dinner NEVER auto-skipped by recipe_habits; store recipe IS skipped
    # For sequential F13 residual deduction, test two store recipes (own uses confirmed pantry)
    recipes["oda:1"] = RecipeRecord(
        "oda:1",
        "oda",
        "Grateng",
        (RecipeIngredient(SkuId(10), "ost", 250, measure_per_portion_milli=75_000),),
    )
    seq_plan = [
        DinnerPlanEntry(_D0, _D0, "oda:1", "accepted", portions=4.0, chosen_by="planner"),
        DinnerPlanEntry(
            _D0 + timedelta(days=1), _D0, "oda:2", "accepted", portions=4.0, chosen_by="planner"
        ),
    ]
    seq_needs = compute_dinner_needs(
        seq_plan, recipes, skus, _cal(), residuals=residuals, recipe_habits=habits
    )
    cheese_needs = [n for n in seq_needs if n.sku_id == SkuId(10)]
    assert cheese_needs[0].recipe_id == "oda:1"
    assert cheese_needs[0].at_home is True
    assert cheese_needs[1].recipe_id == "oda:2"
    assert cheese_needs[1].at_home is False

    own_needs = compute_dinner_needs(
        plan, recipes, skus, _cal(), residuals=residuals, recipe_habits=habits
    )
    cor_needs = [n for n in own_needs if n.sku_id == SkuId(11)]
    assert cor_needs[0].recipe_id == "own:1"
    assert cor_needs[0].at_home is False
    assert cor_needs[1].recipe_id == "oda:2"
    assert cor_needs[1].at_home is True
    assert cor_needs[1].reason.code == "meals.ingredient_habit_skipped"


def test_plan_fallback_hard_allergen_checks_basic_ingredients_and_diversity() -> None:
    milk_prof = SkuSafetyProfile(
        sku_id=SkuId(2),
        name="Smor",
        concept_key="smor",
        dept=Dept.DAIRY,
        shared_claims=(
            SkuAllergen(
                sku_id=SkuId(2),
                eu14_code=Eu14Allergen.MILK,
                level=AllergenLevel.CONTAINS,
                source=AllergenSource.PROVIDER,
                claim_status=ClaimStatus.ACTIVE,
                observed_at=_T0,
            ),
        ),
    )
    chicken_free_prof = SkuSafetyProfile(
        sku_id=SkuId(3),
        name="Kylling",
        concept_key="kylling",
        dept=Dept.MEAT,
        gtin="07035620000032",
        shared_claims=(
            SkuAllergen(
                sku_id=SkuId(3),
                eu14_code=Eu14Allergen.MILK,
                level=AllergenLevel.FREE,
                source=AllergenSource.PROVIDER,
                claim_status=ClaimStatus.ACTIVE,
                gtin_at_observation="07035620000032",
                observed_at=_T0,
            ),
        ),
    )
    skus = {
        SkuId(1): MealSkuInfo(SkuId(1), "Laks", "laks", Dept.FISH, Storage.CHILLED),
        SkuId(2): MealSkuInfo(
            SkuId(2), "Smor", "smor", Dept.DAIRY, Storage.CHILLED, safety=milk_prof
        ),
        SkuId(3): MealSkuInfo(
            SkuId(3), "Kylling", "kylling", Dept.MEAT, Storage.CHILLED, safety=chicken_free_prof
        ),
    }
    recipes = (
        RecipeRecord(
            "bad_basic",
            "oda",
            "Laks med smor",
            (
                RecipeIngredient(SkuId(1), "laks", 250),
                RecipeIngredient(SkuId(2), "smor", 250, is_basic=True),
            ),
            liked=1,
        ),
        RecipeRecord(
            "safe_chicken",
            "oda",
            "Kylling",
            (RecipeIngredient(SkuId(3), "kylling", 250),),
        ),
    )
    milk_rule = HouseholdRule(
        "r_milk",
        RuleKind.EXCLUDE,
        "milk",
        RuleMatchOn.EU14,
        RuleSeverity.HARD,
        eu14_code=Eu14Allergen.MILK,
    )
    planned, _ = plan_fallback(
        _D0,
        _D0 + timedelta(days=7),
        recipes,
        skus,
        _cal(),
        (milk_rule,),
        at=_T0,
        dinners_per_week=2,
    )
    assert [e.recipe_id for e in planned] == ["safe_chicken"]


def test_f18_resolve_edit_ingredient_and_settle_menu_main_order_only() -> None:
    skus = {
        SkuId(1): MealSkuInfo(
            SkuId(1), "Tine Melk 1L", "melk", Dept.DAIRY, Storage.CHILLED, brand="Tine"
        ),
        SkuId(2): MealSkuInfo(
            SkuId(2), "Q-Melk 1L", "melk", Dept.DAIRY, Storage.CHILLED, brand="Q-Meieriene"
        ),
        SkuId(3): MealSkuInfo(
            SkuId(3), "Laks 400g", "laks", Dept.FISH, Storage.CHILLED, item_id=ItemId(7)
        ),
    }
    rec = RecipeRecord(
        "r1",
        "oda",
        "Fisk",
        (RecipeIngredient(SkuId(1), "melk", 250), RecipeIngredient(SkuId(2), "melk", 250)),
    )
    # Explicit sku_id wins and emits mismatch warning when text unambiguously names another SKU
    match = resolve_edit_ingredient(rec, skus, sku_id=SkuId(1), query_text="Q-Meieriene")
    assert match.sku_id == SkuId(1)
    assert match.warning is not None
    assert match.warning.code == "meals.ingredient_name_mismatch"

    with pytest.raises(AmbiguousIngredientError):
        resolve_edit_ingredient(rec, skus, query_text="melk")

    # settle_menu ignores TOP_UP and settles MAIN_ORDER
    r_fish = RecipeRecord("r_fish", "oda", "Laks", (RecipeIngredient(SkuId(3), "laks", 250),))
    plan = (DinnerPlanEntry(_D0, _D0, "r_fish", "proposed", chosen_by="planner"),)
    unchanged = settle_menu(
        plan,
        {"r_fish": r_fish},
        skus,
        purchase_kind=PurchaseKind.TOP_UP,
        ordered_sku_ids=frozenset(),
        ordered_recipe_ids=frozenset(),
        cycle_anchor_on=_D0,
    )
    assert unchanged[0].status == "proposed"

    dropped = settle_menu(
        plan,
        {"r_fish": r_fish},
        skus,
        purchase_kind=PurchaseKind.MAIN_ORDER,
        ordered_sku_ids=frozenset(),
        ordered_recipe_ids=frozenset(),
        cycle_anchor_on=_D0,
    )
    assert dropped[0].status == "dropped"
    assert dropped[0].reason is not None
    assert dropped[0].reason.code == "meals.dinner_dropped_unordered"


def test_f18_brand_conflict_with_shared_token_and_multi_candidate_ambiguity() -> None:
    skus = {
        SkuId(1): MealSkuInfo(
            SkuId(1), "Tine Melk 1L", "melk", Dept.DAIRY, Storage.CHILLED, brand="Tine"
        ),
        SkuId(2): MealSkuInfo(
            SkuId(2), "Q-Melk 1L", "melk", Dept.DAIRY, Storage.CHILLED, brand="Q-Meieriene"
        ),
    }
    rec = RecipeRecord(
        "r1",
        "oda",
        "Grøt",
        (RecipeIngredient(SkuId(1), "melk", 250), RecipeIngredient(SkuId(2), "melk", 250)),
    )
    # Brand conflict detected even when generic token "melk" overlaps.
    match = resolve_edit_ingredient(rec, skus, sku_id=SkuId(1), query_text="Q-Meieriene melk")
    assert match.sku_id == SkuId(1)
    assert match.warning is not None
    assert match.warning.code == "meals.ingredient_name_mismatch"

    # Multiple fuzzy candidates with differing scores MUST still raise AmbiguousIngredientError.
    with pytest.raises(AmbiguousIngredientError):
        resolve_edit_ingredient(rec, skus, query_text="Tine Melk")
