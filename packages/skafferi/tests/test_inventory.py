# SPDX-License-Identifier: Apache-2.0

"""Unit tests for skafferi.inventory (Spec 03 §4)."""

from datetime import UTC, date, datetime, timedelta

from skafferi.identity.allergens import (
    AllergenLevel,
    AllergenSource,
    AllergenVerdict,
    ClaimStatus,
    Eu14Allergen,
    SkuAllergen,
    SkuSafetyProfile,
)
from skafferi.identity.household import HouseholdRule, RuleKind, RuleMatchOn, RuleSeverity
from skafferi.identity.ids import ItemId, SkuId, StoreKey
from skafferi.identity.money import Money
from skafferi.identity.purchases import PurchaseStatus
from skafferi.identity.quantity import Dimension, Quantity, UsageRate
from skafferi.identity.taxonomy import Dept, Storage
from skafferi.inventory import (
    InventoryParams,
    InventorySku,
    PantryEntry,
    PantryUsage,
    PolicyKind,
    ProductPolicy,
    SubstitutionRule,
    absorb_purchase,
    allocate_largest_remainder,
    compute_keep_on_hand_units,
    evaluate_sku_rules,
    is_delegated_slow_staple,
    is_human_managed,
    note_level,
    project_pantry,
    resolve_substitution,
    scale_weekly_cap_for_horizon,
    scale_weekly_min_for_horizon,
    select_stand_in,
    select_stocktake_candidates,
    spread_group_floor,
)
from skafferi.presence import PresenceCalendar

_ODA = StoreKey("oda")
_T0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
_T1 = datetime(2026, 1, 10, 0, 0, tzinfo=UTC)


def _cal() -> PresenceCalendar:
    return PresenceCalendar((), (), at=_T1)


def _sku(
    sid: int,
    name: str,
    concept: str,
    *,
    dept: Dept = Dept.DRY_GOODS,
    storage: Storage = Storage.AMBIENT,
    qty: Quantity | None = None,
    item_id: ItemId | None = None,
    available: bool | None = True,
    price_minor: int = 4000,
    safety: SkuSafetyProfile | None = None,
    store_category_key: str | None = None,
) -> InventorySku:
    return InventorySku(
        sku_id=SkuId(sid),
        store_key=_ODA,
        name=name,
        concept_key=concept,
        dept=dept,
        storage=storage,
        store_category_key=store_category_key,
        quantity=qty,
        item_id=item_id,
        available=available,
        unit_price=Money(price_minor, "NOK"),
        safety=safety,
    )


def test_absorb_purchase_single_absorption_and_status_gate() -> None:
    sku = _sku(1, "Hvetemel 1 kg", "hvetemel", qty=Quantity(Dimension.MASS, 1_000_000, "kg"))
    # Open/placed order MUST NOT absorb into pantry
    pantry, did = absorb_purchase(
        {},
        [(sku, 1000)],
        status=PurchaseStatus.PLACED,
        pantry_absorbed_at=None,
        absorbed_at=_T0,
    )
    assert did is False
    assert pantry == {}

    # Settled order absorbs once with F13 residual
    pantry, did = absorb_purchase(
        {},
        [(sku, 2000)],
        status=PurchaseStatus.SETTLED,
        pantry_absorbed_at=None,
        absorbed_at=_T0,
    )
    assert did is True
    assert pantry["hvetemel"].estimated_units_milli == 2000
    assert pantry["hvetemel"].residual_dimension is Dimension.MASS
    assert pantry["hvetemel"].residual_amount_milli == 2_000_000

    # Re-fetch when pantry_absorbed_at is already set MUST NOT re-absorb
    pantry2, did2 = absorb_purchase(
        pantry,
        [(sku, 2000)],
        status=PurchaseStatus.SETTLED,
        pantry_absorbed_at=_T0,
        absorbed_at=_T1,
    )
    assert did2 is False
    assert pantry2["hvetemel"].estimated_units_milli == 2000


def test_project_pantry_asymmetry_and_chilled_residual_ceiling() -> None:
    entry = PantryEntry(
        concept_key="soyasaus",
        estimated_units_milli=1000,
        confidence=0.65,
        updated_at=_T0,
        residual_dimension=Dimension.VOLUME,
        residual_amount_milli=250_000,
    )
    usage = PantryUsage(
        "soyasaus", dinner_factor=1.0, per_week_milli=0, observations=3, updated_at=_T0
    )
    rate = UsageRate(
        dimension=Dimension.VOLUME,
        milli_per_home_day=200_000,
        units_per_home_day_milli=200,
        observations=5,
        confidence=0.8,
    )
    # Calendar decay alone -> empty_by_time, MUST NEVER auto-buy
    proj_time = project_pantry(
        entry,
        _cal(),
        on=date(2026, 1, 20),
        usage_rate=rate,
        pantry_usage=usage,
        storage=Storage.AMBIENT,
    )
    assert proj_time.status == "empty_by_time"
    assert proj_time.should_restock is False

    # Dinner depletion -> dinner_depleted, MUST auto-buy
    proj_din = project_pantry(
        entry,
        _cal(),
        on=date(2026, 1, 2),
        usage_rate=rate,
        pantry_usage=usage,
        planned_dinner_units=1.0,
        storage=Storage.AMBIENT,
    )
    assert proj_din.status == "dinner_depleted"
    assert proj_din.should_restock is True
    assert proj_din.reason is not None
    assert proj_din.reason.code == "inventory.pantry_dinner_depleted"

    # Confirmed empty -> confirmed_empty, MUST auto-buy
    empty_entry = PantryEntry(
        concept_key="soyasaus",
        estimated_units_milli=0,
        confirmed_units_milli=0,
        last_confirmed_at=_T0,
        confidence=1.0,
        updated_at=_T0,
    )
    proj_empty = project_pantry(empty_entry, _cal(), on=date(2026, 1, 2), storage=Storage.AMBIENT)
    assert proj_empty.status == "confirmed_empty"
    assert proj_empty.should_restock is True

    # Chilled residual ceiling: valid at 20d, expired at 22d
    chilled_ok = project_pantry(
        entry, _cal(), on=date(2026, 1, 21), storage=Storage.CHILLED, params=InventoryParams()
    )
    assert chilled_ok.residual_amount_milli == 250_000
    chilled_exp = project_pantry(
        entry, _cal(), on=date(2026, 1, 23), storage=Storage.CHILLED, params=InventoryParams()
    )
    assert chilled_exp.residual_amount_milli == 0


def test_note_level_coarse_only_corrects_under_prediction() -> None:
    entry = PantryEntry("olje", 500, 0.65, _T0)
    usage = PantryUsage("olje", dinner_factor=1.0, per_week_milli=0, observations=2, updated_at=_T0)
    # Coarse "har_nok" (1.0) > predicted (0.5): updates usage
    new_entry, new_usage = note_level(
        entry,
        usage,
        on=date(2026, 1, 8),
        observed_at=_T1,
        calendar=_cal(),
        coarse="har_nok",
        burn_per_week=0.2,
    )
    assert new_entry.confirmed_units_milli == 1000
    assert new_usage.observations == 3

    # Coarse "har_nok" (1.0) < predicted (2.0): does NOT raise burn_per_week
    high_entry = PantryEntry("olje", 2000, 0.65, _T0)
    _, usage_same = note_level(
        high_entry,
        usage,
        on=date(2026, 1, 8),
        observed_at=_T1,
        calendar=_cal(),
        coarse="har_nok",
        burn_per_week=0.0,
    )
    assert usage_same.per_week_milli == usage.per_week_milli


def test_policies_specificity_slow_staple_caps_and_spread() -> None:
    sku_a = _sku(1, "Brod A", "brod", store_category_key="cat_bread")
    sku_b = _sku(2, "Brod B", "brod", store_category_key="cat_bread")
    pols = (
        ProductPolicy(
            "p_concept",
            PolicyKind.HUMAN_MANAGED,
            _T0,
            concept_pattern="brod",
            bulk_threshold_milli=3000,
        ),
        ProductPolicy("p_sku", PolicyKind.HUMAN_MANAGED, _T0, sku_id=SkuId(1)),
        ProductPolicy("p_slow", PolicyKind.SLOW_STAPLE, _T0, sku_id=SkuId(2), weeks_per_unit=8.0),
    )
    # Exact sku_id wins over concept_pattern (no bulk threshold on p_sku)
    assert is_human_managed(pols, sku_a, at=_T1, proposed_quantity_milli=1000) is True
    # Concept policy with bulk_threshold_milli=3000 ignores 2 units, triggers on 3
    assert is_human_managed(pols, sku_b, at=_T1, proposed_quantity_milli=2000) is False
    assert is_human_managed(pols, sku_b, at=_T1, proposed_quantity_milli=3000) is True
    # Need category match
    assert is_human_managed((), sku_a, at=_T1, need_category_keys=frozenset({"cat_bread"})) is True

    # Delegation guard: slow_staple only removes from ranking if concept tracked in pantry
    rm_untracked, wpu = is_delegated_slow_staple(
        pols, sku_b, at=_T1, tracked_pantry_concepts=frozenset()
    )
    assert rm_untracked is False
    assert wpu == 8.0
    rm_tracked, _ = is_delegated_slow_staple(
        pols, sku_b, at=_T1, tracked_pantry_concepts=frozenset({"brod"})
    )
    assert rm_tracked is True

    # Horizon scaling
    assert scale_weekly_cap_for_horizon(3000, 14.0) == 6
    assert scale_weekly_cap_for_horizon(3000, 5.0) == 3
    assert scale_weekly_min_for_horizon(1000, 5.0) == 1
    assert scale_weekly_min_for_horizon(0, 14.0) == 0

    # Largest remainder with member minimums
    alloc = allocate_largest_remainder(5, {SkuId(1): 0.7, SkuId(2): 0.3}, {SkuId(2): 1})
    assert sum(alloc.values()) == 5
    assert alloc[SkuId(2)] >= 1

    # spread_group_floor: 1 per member before 2 to any
    spread = spread_group_floor(3, {SkuId(1): 0.8, SkuId(2): 0.15, SkuId(3): 0.05})
    assert spread == {SkuId(1): 1, SkuId(2): 1, SkuId(3): 1}

    # keep_on_hand floor
    assert compute_keep_on_hand_units(1000, 1.0, 0.5, 7.0) == 2
    assert compute_keep_on_hand_units(1000, 0.0, 1.0, 7.0) == 0


def test_stocktake_candidate_selection() -> None:
    fresh = _sku(1, "Laks", "laks", dept=Dept.FISH, storage=Storage.CHILLED)
    frozen_fish = _sku(2, "Frossen laks", "frossen_laks", dept=Dept.FISH, storage=Storage.FROZEN)
    ambient = _sku(3, "Ris", "ris", dept=Dept.DRY_GOODS, storage=Storage.AMBIENT, price_minor=8000)
    on_d = date(2026, 2, 1)
    cands = select_stocktake_candidates(
        [
            (fresh, 5, 20.0, on_d - timedelta(days=15), None),
            (frozen_fish, 5, 20.0, on_d - timedelta(days=15), None),
            (ambient, 5, 20.0, on_d - timedelta(days=18), None),
        ],
        on=on_d,
        order_cadence_days=7.0,
    )
    assert {c.sku_id for c in cands} == {SkuId(2), SkuId(3)}
    assert cands[0].sku_id == SkuId(3)


def test_substitutions_cycle_allergen_sold_out_and_strong_stand_in() -> None:
    item = ItemId(99)
    peanut_profile = SkuSafetyProfile(
        sku_id=SkuId(3),
        name="Peanottolje",
        concept_key="olje",
        dept=Dept.DRY_GOODS,
        shared_claims=(
            SkuAllergen(
                sku_id=SkuId(3),
                eu14_code=Eu14Allergen.PEANUTS,
                level=AllergenLevel.CONTAINS,
                source=AllergenSource.PROVIDER,
                claim_status=ClaimStatus.ACTIVE,
                observed_at=_T0,
            ),
        ),
    )
    safe_oil_prof = SkuSafetyProfile(
        sku_id=SkuId(4),
        name="Olje D",
        concept_key="olje",
        dept=Dept.DRY_GOODS,
        gtin="07035620000025",
        shared_claims=(
            SkuAllergen(
                sku_id=SkuId(4),
                eu14_code=Eu14Allergen.PEANUTS,
                level=AllergenLevel.FREE,
                source=AllergenSource.PROVIDER,
                claim_status=ClaimStatus.ACTIVE,
                gtin_at_observation="07035620000025",
                observed_at=_T0,
            ),
        ),
    )
    skus = {
        SkuId(1): _sku(1, "Olje A", "olje", item_id=item, available=True, price_minor=5000),
        SkuId(2): _sku(2, "Olje B", "olje", item_id=item, available=False, price_minor=5500),
        SkuId(3): _sku(3, "Peanottolje", "olje", available=True, safety=peanut_profile),
        SkuId(4): _sku(
            4,
            "Olje D",
            "olje",
            item_id=item,
            available=True,
            price_minor=5800,
            safety=safe_oil_prof,
        ),
        SkuId(5): _sku(5, "Olje E (weak)", "olje", item_id=None, available=True, price_minor=5200),
    }
    peanut_rule = HouseholdRule(
        rule_id="r1",
        kind=RuleKind.EXCLUDE,
        pattern="peanuts",
        match_on=RuleMatchOn.EU14,
        eu14_code=Eu14Allergen.PEANUTS,
        severity=RuleSeverity.HARD,
    )
    hard_eval, _ = evaluate_sku_rules(skus[SkuId(3)], (peanut_rule,))
    assert hard_eval.verdict is AllergenVerdict.BLOCK

    # F3 sold-out target invariant: keep available original SKU 1 instead of sold-out SKU 2
    subs = (
        SubstitutionRule(SkuId(1), SkuId(2), "user", 1.0, "stated", _T0),
        SubstitutionRule(SkuId(2), SkuId(1), "catalogue", 0.8, "catalogue", _T0),
    )
    res_sold = resolve_substitution(SkuId(1), skus, subs, (), at=_T1)
    assert res_sold.resolved_sku_id == SkuId(1)
    assert res_sold.reason is not None
    assert res_sold.reason.code == "composer.substitution_target_sold_out"

    # Hard allergen gate blocks hop to SKU 3
    res_alg = resolve_substitution(
        SkuId(1),
        skus,
        (SubstitutionRule(SkuId(1), SkuId(3), "user", 1.0, "stated", _T0),),
        (peanut_rule,),
        at=_T1,
    )
    assert res_alg.resolved_sku_id == SkuId(1)

    # Automatic stand-in selects ONLY strong item_id sibling (SKU 4), never weak SKU 5
    stand_in = select_stand_in(skus[SkuId(2)], tuple(skus.values()), (peanut_rule,))
    assert stand_in is not None
    assert stand_in.replacement_sku_id == SkuId(4)
    assert stand_in.requires_human_swap_picker is False

    # When no strong sibling exists, returns None (weak similarity never authorizes auto stand-in)
    stand_in_weak = select_stand_in(skus[SkuId(2)], (skus[SkuId(2)], skus[SkuId(5)]), ())
    assert stand_in_weak is None


def test_absorb_purchase_expires_old_chilled_residual_before_recredit() -> None:
    chilled_cheese = _sku(
        10,
        "Ost 500 g",
        "ost",
        dept=Dept.DAIRY,
        storage=Storage.CHILLED,
        qty=Quantity(Dimension.MASS, 500_000, "g"),
    )
    stale_entry = PantryEntry(
        concept_key="ost",
        estimated_units_milli=1000,
        confidence=0.65,
        updated_at=_T0,
        residual_dimension=Dimension.MASS,
        residual_amount_milli=400_000,
    )
    fresh_at = _T0 + timedelta(days=25)
    updated, did = absorb_purchase(
        {"ost": stale_entry},
        [(chilled_cheese, 1000)],
        status=PurchaseStatus.SETTLED,
        pantry_absorbed_at=None,
        absorbed_at=fresh_at,
        median_gaps={SkuId(10): 20.0},
        params=InventoryParams(chilled_residual_max_days=21),
    )
    assert did is True
    assert updated["ost"].residual_dimension is Dimension.MASS
    assert updated["ost"].residual_amount_milli == 500_000
