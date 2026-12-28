# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the 14-stage basket composer and exact-Money budget solver (Spec 03 §6)."""

from datetime import UTC, date, datetime, timedelta

from skafferi.composer import (
    CheaperMealCandidate,
    ComposeInputs,
    HumanEditSnapshot,
    OfferSnapshot,
    compose_basket,
)
from skafferi.consumption import StapleEstimate
from skafferi.identity.allergens import (
    AllergenLevel,
    AllergenSource,
    ClaimStatus,
    Eu14Allergen,
    SkuAllergen,
    SkuSafetyProfile,
)
from skafferi.identity.cart_contract import LiveCartLine, RefusalSignal
from skafferi.identity.household import HouseholdRule, RuleKind, RuleMatchOn, RuleSeverity
from skafferi.identity.ids import HouseholdId, ItemId, SkuId, StoreKey
from skafferi.identity.money import Money
from skafferi.identity.quantity import Dimension, Quantity, UsageRate
from skafferi.identity.reason import Reason
from skafferi.identity.taxonomy import Dept, Storage
from skafferi.inventory import (
    InventorySku,
    PantryEntry,
    PolicyKind,
    ProductPolicy,
    SubstitutionRule,
)
from skafferi.meals import DinnerIngredientNeed
from skafferi.presence import PresenceCalendar

_HH = HouseholdId("hh_comp")
_ODA = StoreKey("oda")
_T0 = datetime(2026, 3, 1, 8, 0, tzinfo=UTC)
_D0 = date(2026, 3, 2)
_D1 = _D0 + timedelta(days=7)


def _cal() -> PresenceCalendar:
    return PresenceCalendar((), (), at=_T0)


def _est(sid: int, score: float, qty_milli: int = 1000) -> StapleEstimate:
    return StapleEstimate(
        sku_id=SkuId(sid),
        raw_score=score,
        calibrated_score=score,
        recommended_quantity_milli=qty_milli,
        usage_rate=UsageRate(Dimension.COUNT, 500, 500, 5, 0.8),
        days_of_supply=2.0,
        cover_ratio=0.3,
        missed_due_cycles=0,
        p_active=0.9,
        p_cond=0.9,
        p_stock=0.9,
        p_due=0.9,
        robust_quantity=qty_milli / 1000.0,
        median_gap_days=7.0,
        virtual_stock=0.2,
        reason=Reason("consumption.staple_due"),
    )


def _sku(
    sid: int,
    name: str,
    concept: str,
    price_minor: int,
    *,
    dept: Dept = Dept.DRY_GOODS,
    storage: Storage = Storage.AMBIENT,
    item_id: ItemId | None = None,
    available: bool | None = True,
    qty: Quantity | None = None,
    safety: SkuSafetyProfile | None = None,
) -> InventorySku:
    return InventorySku(
        sku_id=SkuId(sid),
        store_key=_ODA,
        name=name,
        concept_key=concept,
        dept=dept,
        storage=storage,
        item_id=item_id,
        available=available,
        quantity=qty,
        unit_price=Money(price_minor, "NOK"),
        safety=safety,
    )


def _offer(sid: int, price_minor: int, available: bool = True) -> OfferSnapshot:
    return OfferSnapshot(SkuId(sid), _D0, Money(price_minor, "NOK"), available)


def test_composer_dinner_merge_substitution_refusal_and_staple_deduction() -> None:
    item_milk = ItemId(10)
    skus = {
        SkuId(1): _sku(
            1,
            "Melk A",
            "melk",
            2500,
            item_id=item_milk,
            qty=Quantity(Dimension.VOLUME, 1_000_000, "L"),
        ),
        SkuId(2): _sku(
            2,
            "Melk B",
            "melk",
            2600,
            item_id=item_milk,
            qty=Quantity(Dimension.VOLUME, 1_000_000, "L"),
        ),
        SkuId(3): _sku(3, "Own tortilla", "tortilla", 3000),
        SkuId(4): _sku(4, "Kaffe", "kaffe", 5000),
        SkuId(5): _sku(5, "Eple", "eple", 2000),
    }
    dinner_needs = (
        DinnerIngredientNeed(
            _D0,
            "r1",
            "Pannekaker",
            "oda",
            SkuId(1),
            1000,
            False,
            Reason("meals.dinner_ingredient"),
            "r1",
        ),
        DinnerIngredientNeed(
            _D0 + timedelta(days=1),
            "r2",
            "Grøt",
            "oda",
            SkuId(1),
            1000,
            False,
            Reason("meals.dinner_ingredient"),
            "r2",
        ),
        DinnerIngredientNeed(
            _D0,
            "own:taco",
            "Taco",
            "own",
            SkuId(3),
            1000,
            False,
            Reason("meals.dinner_ingredient"),
            "own:taco",
        ),
    )
    inputs = ComposeInputs(
        household_id=_HH,
        store_key=_ODA,
        cycle_id="c1",
        delivery_on=_D0,
        next_on=_D1,
        now=_T0,
        currency="NOK",
        calendar=_cal(),
        skus=skus,
        sku_store_refs={sid: str(sid) for sid in skus},
        staple_estimates=(_est(2, 0.9, 2000), _est(4, 0.9, 1000), _est(5, 0.9, 1000)),
        dinner_needs=dinner_needs,
        offers={
            sid: _offer(int(sid), s.unit_price.amount_minor)
            for sid, s in skus.items()
            if s.unit_price
        },
        substitutions=(
            SubstitutionRule(SkuId(1), SkuId(2), "user", 1.0, "stated", _T0 - timedelta(days=1)),
        ),
        # Refusal omits staple 4, MUST NOT skip own dinner ingredient 3
        refusal_signals={
            SkuId(3): RefusalSignal(SkuId(3), 0.1, True, 3),
            SkuId(4): RefusalSignal(SkuId(4), 0.1, True, 3),
        },
        median_main_lines=3.0,
    )
    prop = compose_basket(inputs)
    by_sku = {ln.sku_id: ln for ln in prop.lines}
    # Substituted Melk A -> Melk B, summed across 2 dinners (from_recipe_id=None on shared)
    assert SkuId(1) not in by_sku
    assert by_sku[SkuId(2)].quantity_milli == 2000
    assert by_sku[SkuId(2)].from_recipe_id is None
    # Own dinner kept despite refusal signal
    assert SkuId(3) in by_sku
    # Refused staple omitted
    assert SkuId(4) not in by_sku
    # Staple pool not starved by dinner lines
    assert SkuId(5) in by_sku


def test_composer_allergen_overrides_locked_human_edit_and_warns_human_line() -> None:
    egg_prof = SkuSafetyProfile(
        sku_id=SkuId(1),
        name="Egg 12pk",
        concept_key="egg",
        dept=Dept.DAIRY,
        shared_claims=(
            SkuAllergen(
                sku_id=SkuId(1),
                eu14_code=Eu14Allergen.EGGS,
                level=AllergenLevel.CONTAINS,
                source=AllergenSource.PROVIDER,
                claim_status=ClaimStatus.ACTIVE,
                observed_at=_T0,
            ),
        ),
    )
    egg_free_prof = SkuSafetyProfile(
        sku_id=SkuId(2),
        name="Brod",
        concept_key="brod",
        dept=Dept.BAKERY,
        gtin="07035620000018",
        shared_claims=(
            SkuAllergen(
                sku_id=SkuId(2),
                eu14_code=Eu14Allergen.EGGS,
                level=AllergenLevel.FREE,
                source=AllergenSource.PROVIDER,
                claim_status=ClaimStatus.ACTIVE,
                gtin_at_observation="07035620000018",
                observed_at=_T0,
            ),
        ),
    )
    skus = {
        SkuId(1): _sku(1, "Egg 12pk", "egg", 5000, safety=egg_prof),
        SkuId(2): _sku(2, "Brod", "brod", 4000, dept=Dept.BAKERY, safety=egg_free_prof),
    }
    egg_rule = HouseholdRule(
        "r_egg",
        RuleKind.EXCLUDE,
        "eggs",
        RuleMatchOn.EU14,
        RuleSeverity.HARD,
        eu14_code=Eu14Allergen.EGGS,
    )
    prop = compose_basket(
        ComposeInputs(
            household_id=_HH,
            store_key=_ODA,
            cycle_id="c2",
            delivery_on=_D0,
            next_on=_D1,
            now=_T0,
            currency="NOK",
            calendar=_cal(),
            skus=skus,
            sku_store_refs={SkuId(1): "1", SkuId(2): "2"},
            staple_estimates=(_est(2, 0.9),),
            dinner_needs=(
                DinnerIngredientNeed(
                    _D0,
                    "r_egg_din",
                    "Omelett",
                    "oda",
                    SkuId(1),
                    1000,
                    False,
                    Reason("meals.dinner_ingredient"),
                    "r_egg_din",
                ),
            ),
            offers={SkuId(1): _offer(1, 5000), SkuId(2): _offer(2, 4000)},
            rules=(egg_rule,),
            live_cart_lines=(LiveCartLine(SkuId(1), "1", "", 1000, 5000, "NOK"),),
            # Human edit tries to re-add allergen-blocked SKU 1
            human_edits=(HumanEditSnapshot(SkuId(1), "added", 0, 1000),),
        )
    )
    by_sku = {ln.sku_id: ln for ln in prop.lines}
    assert SkuId(1) not in by_sku
    assert "r_egg_din" in prop.blocked_dinner_recipe_ids
    assert any(sid == SkuId(1) for sid, _ in prop.human_allergen_warnings)
    assert SkuId(2) in by_sku


def test_composer_pantry_sole_owner_keep_on_hand_and_sold_out_stand_in() -> None:
    item_oil = ItemId(50)
    skus = {
        SkuId(1): _sku(1, "Olje A", "olje", 5000, item_id=item_oil, available=False),
        SkuId(2): _sku(2, "Olje B", "olje", 5200, item_id=item_oil, available=True),
        SkuId(3): _sku(3, "Melk", "melk", 2500),
    }
    pantry = {
        "olje": PantryEntry("olje", 0, 1.0, _T0, confirmed_units_milli=0, last_confirmed_at=_T0)
    }
    prop = compose_basket(
        ComposeInputs(
            household_id=_HH,
            store_key=_ODA,
            cycle_id="c3",
            delivery_on=_D0,
            next_on=_D1,
            now=_T0,
            currency="NOK",
            calendar=_cal(),
            skus=skus,
            sku_store_refs={sid: str(sid) for sid in skus},
            staple_estimates=(_est(1, 0.9),),
            dinner_needs=(),
            offers={
                SkuId(1): _offer(1, 5000, available=False),
                SkuId(2): _offer(2, 5200, available=True),
                SkuId(3): _offer(3, 2500, available=True),
            },
            policies=(
                ProductPolicy(
                    "k1",
                    PolicyKind.KEEP_ON_HAND,
                    _T0 - timedelta(days=1),
                    sku_id=SkuId(3),
                    keep_units_milli=2000,
                ),
            ),
            pantry=pantry,
        )
    )
    by_sku = {ln.sku_id: ln for ln in prop.lines}
    assert SkuId(2) in by_sku
    assert by_sku[SkuId(3)].quantity_milli == 2000
    assert by_sku[SkuId(3)].locked is True


def test_composer_budget_solver_infeasible_and_cheaper_candidates() -> None:
    skus = {
        SkuId(1): _sku(1, "Biff", "biff", 150_000),
        SkuId(2): _sku(2, "Ost", "ost", 40_000),
    }
    cheaper = (CheaperMealCandidate("r_soup", "Suppe", 30_000, 120_000, "NOK"),)
    # Household cart alone exceeds hard ceiling
    prop_human = compose_basket(
        ComposeInputs(
            household_id=_HH,
            store_key=_ODA,
            cycle_id="c4",
            delivery_on=_D0,
            next_on=_D1,
            now=_T0,
            currency="NOK",
            calendar=_cal(),
            skus=skus,
            sku_store_refs={SkuId(1): "1", SkuId(2): "2"},
            staple_estimates=(_est(2, 0.9),),
            dinner_needs=(),
            offers={SkuId(1): _offer(1, 150_000), SkuId(2): _offer(2, 40_000)},
            live_cart_lines=(LiveCartLine(SkuId(1), "1", "", 1000, 150_000, "NOK"),),
            max_cart_amount_minor=100_000,
            budget_target_minor=100_000,
            stated_headroom_minor=0,
            cheaper_meal_candidates=cheaper,
        )
    )
    assert prop_human.budget.status == "infeasible_hard_ceiling_human_only"
    assert prop_human.budget.hold_cart_write is True
    assert prop_human.budget.agent_total_minor == 0
    assert any(r.code == "composer.hard_ceiling_human_only" for r in prop_human.budget.reasons)

    # Locked meals exceed hard ceiling -> ranked cheaper meal candidates attached
    prop_meals = compose_basket(
        ComposeInputs(
            household_id=_HH,
            store_key=_ODA,
            cycle_id="c5",
            delivery_on=_D0,
            next_on=_D1,
            now=_T0,
            currency="NOK",
            calendar=_cal(),
            skus=skus,
            sku_store_refs={SkuId(1): "1", SkuId(2): "2"},
            staple_estimates=(_est(2, 0.9),),
            dinner_needs=(
                DinnerIngredientNeed(
                    _D0,
                    "r_steak",
                    "Biff",
                    "oda",
                    SkuId(1),
                    1000,
                    False,
                    Reason("meals.dinner_ingredient"),
                    "r_steak",
                ),
            ),
            offers={SkuId(1): _offer(1, 150_000), SkuId(2): _offer(2, 40_000)},
            max_cart_amount_minor=100_000,
            budget_target_minor=100_000,
            stated_headroom_minor=0,
            cheaper_meal_candidates=cheaper,
        )
    )
    assert prop_meals.budget.status == "infeasible_hard_ceiling_locked_meals"
    assert prop_meals.budget.hold_cart_write is True
    assert prop_meals.budget.cheaper_meal_candidates == cheaper


def test_composer_unknown_sku_hard_exclude_and_dinner_merge_preservation() -> None:
    egg_rule = HouseholdRule(
        "r_egg",
        RuleKind.EXCLUDE,
        "eggs",
        RuleMatchOn.EU14,
        RuleSeverity.HARD,
        eu14_code=Eu14Allergen.EGGS,
    )
    skus = {
        SkuId(1): _sku(1, "Tortilla", "tortilla", 3000),
    }
    # Unknown SKU 99 absent from skus MUST fail closed in both agent lines and human warning check.
    prop_unknown = compose_basket(
        ComposeInputs(
            household_id=_HH,
            store_key=_ODA,
            cycle_id="c6",
            delivery_on=_D0,
            next_on=_D1,
            now=_T0,
            currency="NOK",
            calendar=_cal(),
            skus=skus,
            sku_store_refs={SkuId(1): "1", SkuId(99): "99"},
            staple_estimates=(_est(99, 0.9),),
            dinner_needs=(
                DinnerIngredientNeed(
                    _D0,
                    "r_unk",
                    "Ukjent rett",
                    "oda",
                    SkuId(99),
                    1000,
                    False,
                    Reason("meals.dinner_ingredient"),
                    "r_unk",
                ),
            ),
            offers={SkuId(1): _offer(1, 3000), SkuId(99): _offer(99, 4000)},
            rules=(egg_rule,),
            live_cart_lines=(LiveCartLine(SkuId(99), "99", "", 1000, 4000, "NOK"),),
        )
    )
    assert SkuId(99) in prop_unknown.ask_sku_ids
    assert "r_unk" in prop_unknown.blocked_dinner_recipe_ids
    assert all(ln.sku_id != SkuId(99) for ln in prop_unknown.lines)
    assert any(sid == SkuId(99) for sid, _ in prop_unknown.human_allergen_warnings)

    # keep_on_hand floor preserves dinner quantity/ownership, and own-dinner weekly_cap
    # survives unconfirmed estimated pantry coverage.
    prop_din = compose_basket(
        ComposeInputs(
            household_id=_HH,
            store_key=_ODA,
            cycle_id="c7",
            delivery_on=_D0,
            next_on=_D1,
            now=_T0,
            currency="NOK",
            calendar=_cal(),
            skus=skus,
            sku_store_refs={SkuId(1): "1"},
            staple_estimates=(),
            dinner_needs=(
                DinnerIngredientNeed(
                    _D0,
                    "own:taco",
                    "Egen taco",
                    "own",
                    SkuId(1),
                    2000,
                    False,
                    Reason("meals.dinner_ingredient"),
                    "own:taco",
                ),
            ),
            offers={SkuId(1): _offer(1, 3000)},
            policies=(
                ProductPolicy(
                    "p_floor",
                    PolicyKind.KEEP_ON_HAND,
                    _T0 - timedelta(days=1),
                    sku_id=SkuId(1),
                    keep_units_milli=1000,
                ),
                ProductPolicy(
                    "p_cap",
                    PolicyKind.WEEKLY_CAP,
                    _T0 - timedelta(days=1),
                    sku_id=SkuId(1),
                    max_units_per_week_milli=3000,
                ),
            ),
            pantry={"tortilla": PantryEntry("tortilla", 2000, 0.65, _T0)},
        )
    )
    by_sku = {ln.sku_id: ln for ln in prop_din.lines}
    assert SkuId(1) in by_sku
    assert by_sku[SkuId(1)].quantity_milli == 2000
    assert by_sku[SkuId(1)].layer == "dinner"
    assert by_sku[SkuId(1)].from_recipe_id == "own:taco"


def test_human_cart_deduplicates_other_skus_of_same_concept() -> None:
    skus = {
        SkuId(1): _sku(1, "Prior Egg", "egg", 5000),
        SkuId(2): _sku(2, "Kolonihagen Egg", "egg", 7650),
        SkuId(3): _sku(3, "Tine Melk", "melk", 2500),
    }
    prop = compose_basket(
        ComposeInputs(
            household_id=_HH,
            store_key=_ODA,
            cycle_id="c8",
            delivery_on=_D0,
            next_on=_D1,
            now=_T0,
            currency="NOK",
            calendar=_cal(),
            skus=skus,
            sku_store_refs={SkuId(1): "1", SkuId(2): "2", SkuId(3): "3"},
            staple_estimates=(_est(1, 0.9, 1000), _est(3, 0.9, 1000)),
            dinner_needs=(),
            offers={
                SkuId(1): _offer(1, 5000),
                SkuId(2): _offer(2, 7650),
                SkuId(3): _offer(3, 2500),
            },
            human_edits=(HumanEditSnapshot(SkuId(2), "added", None, 1000),),
        )
    )
    by_sku = {ln.sku_id: ln for ln in prop.lines}
    # Household-added organic eggs (SKU 2) cover the "egg" concept, so SKU 1 is not double-planned.
    assert SkuId(2) in by_sku
    assert SkuId(1) not in by_sku
    # Unrelated concept ("melk") is still planned normally.
    assert SkuId(3) in by_sku

    # Partial coverage: household added 1 egg carton, planner needed 2 -> 1 remaining planned.
    prop_partial = compose_basket(
        ComposeInputs(
            household_id=_HH,
            store_key=_ODA,
            cycle_id="c9",
            delivery_on=_D0,
            next_on=_D1,
            now=_T0,
            currency="NOK",
            calendar=_cal(),
            skus=skus,
            sku_store_refs={SkuId(1): "1", SkuId(2): "2", SkuId(3): "3"},
            staple_estimates=(_est(1, 0.9, 2000),),
            dinner_needs=(),
            offers={SkuId(1): _offer(1, 5000), SkuId(2): _offer(2, 7650)},
            human_edits=(HumanEditSnapshot(SkuId(2), "added", None, 1000),),
        )
    )
    by_sku_partial = {ln.sku_id: ln for ln in prop_partial.lines}
    assert by_sku_partial[SkuId(2)].quantity_milli == 1000
    assert by_sku_partial[SkuId(1)].quantity_milli == 1000

    # Pack-size awareness: a household 6-pack must NOT erase a planned 12-pack,
    # whereas two 6-packs DO cover one 12-pack.
    sized_skus = {
        SkuId(1): _sku(
            1, "Prior Egg 12pk", "egg", 5000, qty=Quantity(Dimension.COUNT, 12_000, "pk")
        ),
        SkuId(2): _sku(
            2, "Kolonihagen Egg 6pk", "egg", 4000, qty=Quantity(Dimension.COUNT, 6_000, "pk")
        ),
    }
    prop_small = compose_basket(
        ComposeInputs(
            household_id=_HH,
            store_key=_ODA,
            cycle_id="c10",
            delivery_on=_D0,
            next_on=_D1,
            now=_T0,
            currency="NOK",
            calendar=_cal(),
            skus=sized_skus,
            sku_store_refs={SkuId(1): "1", SkuId(2): "2"},
            staple_estimates=(_est(1, 0.9, 1000),),
            dinner_needs=(),
            offers={SkuId(1): _offer(1, 5000), SkuId(2): _offer(2, 4000)},
            human_edits=(HumanEditSnapshot(SkuId(2), "added", None, 1000),),
        )
    )
    assert SkuId(1) in {ln.sku_id for ln in prop_small.lines}

    prop_two_small = compose_basket(
        ComposeInputs(
            household_id=_HH,
            store_key=_ODA,
            cycle_id="c11",
            delivery_on=_D0,
            next_on=_D1,
            now=_T0,
            currency="NOK",
            calendar=_cal(),
            skus=sized_skus,
            sku_store_refs={SkuId(1): "1", SkuId(2): "2"},
            staple_estimates=(_est(1, 0.9, 1000),),
            dinner_needs=(),
            offers={SkuId(1): _offer(1, 5000), SkuId(2): _offer(2, 4000)},
            human_edits=(HumanEditSnapshot(SkuId(2), "added", None, 2000),),
        )
    )
    assert SkuId(1) not in {ln.sku_id for ln in prop_two_small.lines}
