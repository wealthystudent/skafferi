# SPDX-License-Identifier: Apache-2.0

"""Unit tests for skafferi.identity and EU-14 Novelty x Unknown = Ask matrix."""

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from skafferi.clock import FixedClock, format_utc, parse_utc
from skafferi.identity import (
    AllergenLevel,
    AllergenRuleSpec,
    AllergenSource,
    AllergenVerdict,
    ClaimStatus,
    CurrencyMismatchError,
    Dept,
    Dimension,
    DimensionMismatchError,
    EffectiveAllergenStatus,
    Eu14Allergen,
    Gtin,
    HouseholdSkuAllergen,
    Measure,
    Money,
    Quantity,
    RawPurchaseLine,
    Reason,
    RemovalOrigin,
    SkuAllergen,
    SkuId,
    SkuSafetyProfile,
    Storage,
    StoreKey,
    StoreRef,
    TrustBasis,
    TrustedSkuGrant,
    TrustScope,
    aggregate_net_lines,
    can_link_by_gtin,
    evaluate_hard_rules,
    gs1_check_digit,
    parse_gtin,
    parse_quantity,
    resolve_effective_allergen_status,
    scan_lexicon_allergens,
    validate_household_id,
    validate_store_key,
)

T1 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
T2 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)


def test_fixed_clock_and_utc_helpers() -> None:
    clk = FixedClock(T1)
    assert clk.now() == T1
    clk.advance(90.0)
    assert clk.monotonic() == 90.0
    assert format_utc(clk.now()) == "2026-12-01T10:01:30Z"
    assert parse_utc("2026-12-01T10:01:30Z") == clk.now()
    with pytest.raises(ValueError, match="timezone-aware"):
        FixedClock(datetime(2026, 12, 1, 10, 0))  # noqa: DTZ001
    with pytest.raises(ValueError, match="finite"):
        clk.advance(-1.0)


def test_ids_and_store_ref_validation() -> None:
    assert validate_household_id("home") == "home"
    assert validate_store_key("oda") == "oda"
    with pytest.raises(ValueError, match="HouseholdId"):
        validate_household_id("BAD!")
    with pytest.raises(ValueError, match="StoreKey"):
        validate_store_key("own")
    ref = StoreRef(StoreKey("oda"), "12345")
    assert ref.ref == "12345"
    with pytest.raises(ValueError, match="opaque store ref"):
        StoreRef(StoreKey("oda"), " 123 ")


def test_gtin_validation_and_restricted_circulation() -> None:
    valid_ean13 = "703801000012" + str(gs1_check_digit("703801000012"))
    g = Gtin(valid_ean13)
    assert g.gtin14 == "0" + valid_ean13
    assert not g.is_restricted_circulation
    assert parse_gtin("bad") is None
    assert parse_gtin(None) is None

    # Restricted circulation prefixes across EAN-8, UPC-A, EAN-13, GTIN-14
    ean8_r = "2000001" + str(gs1_check_digit("2000001"))
    upca_r = "21234567890" + str(gs1_check_digit("21234567890"))
    ean13_r = "201234567890" + str(gs1_check_digit("201234567890"))
    gtin14_r = "9070380100001" + str(gs1_check_digit("9070380100001"))
    assert Gtin(ean8_r).is_restricted_circulation
    assert Gtin(upca_r).is_restricted_circulation
    assert Gtin(ean13_r).is_restricted_circulation
    assert Gtin(gtin14_r).is_restricted_circulation
    assert not can_link_by_gtin(Gtin(ean13_r), Gtin(ean13_r))
    assert can_link_by_gtin(g, Gtin(g.gtin14), Dimension.MASS, Dimension.MASS)
    assert not can_link_by_gtin(g, Gtin(g.gtin14), Dimension.MASS, Dimension.VOLUME)


def test_money_exact_arithmetic() -> None:
    a = Money.from_str("19,90", "NOK")
    b = Money.from_decimal(Decimal("10.10"), "NOK")
    assert a.amount_minor == 1990
    assert (a + b) == Money(3000, "NOK")
    assert (b - a) == Money(-980, "NOK")
    assert a.for_milli_units(1500) == Money(2985, "NOK")
    assert Money.from_decimal(Decimal("1234"), "JPY").amount_minor == 1234
    with pytest.raises(CurrencyMismatchError):
        _ = a + Money(100, "EUR")
    with pytest.raises(TypeError):
        Money(True, "NOK")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        Money(1.5, "NOK")  # type: ignore[arg-type]


def test_quantity_and_measure_dimensions() -> None:
    m1 = Measure(Dimension.MASS, 500_000)
    m2 = Measure(Dimension.MASS, 250_000)
    v1 = Measure(Dimension.VOLUME, 500_000)
    assert (m1 + m2).amount_milli == 750_000
    assert (m2 - m1).amount_milli == 0
    assert m1.ratio(m2) == Decimal("2")
    with pytest.raises(DimensionMismatchError):
        _ = m1 + v1
    with pytest.raises(DimensionMismatchError):
        _ = m1 < v1

    mp = parse_quantity("Yoghurt 4 x 150 g")
    assert mp == Quantity(Dimension.MASS, 600_000, "pk", pack_count=4)
    assert mp.for_units(2000) == Measure(Dimension.MASS, 1_200_000)
    assert parse_quantity("Melk 1,5 l") == Quantity(Dimension.VOLUME, 1_500_000, "stk", 1)
    assert parse_quantity("Egg 6 pk") == Quantity(Dimension.COUNT, 6_000, "pk", 1)


def test_reason_immutable_params() -> None:
    r = Reason("allergen.blocked_contains", {"allergen": "milk"})
    with pytest.raises(TypeError):
        r.params["allergen"] = "eggs"  # type: ignore[index]
    with pytest.raises(ValueError, match="Invalid Reason code"):
        Reason("BadCode")


def test_aggregate_net_lines_handles_post_checkout_removals() -> None:
    lines, removals = aggregate_net_lines(
        [
            RawPurchaseLine("100", "Melk", 2000, Money(4000, "NOK"), had_discount=True),
            RawPurchaseLine("100", "Melk", -1000, Money(-2000, "NOK")),
            RawPurchaseLine("200", "Ost", 1000, Money(5000, "NOK")),
            RawPurchaseLine("200", "Ost", -1000, Money(-5000, "NOK")),
        ],
        currency="NOK",
        agent_removed_milli={"200": 1000},
    )
    assert len(lines) == 1
    assert lines[0].ref == "100"
    assert lines[0].quantity_milli == 1000
    assert lines[0].gross == Money(2000, "NOK")
    assert lines[0].had_discount is True
    assert len(removals) == 2
    by_ref = {r.ref: r for r in removals}
    assert by_ref["100"].origin is RemovalOrigin.POST_CHECKOUT
    assert by_ref["200"].origin is RemovalOrigin.AGENT_AMENDMENT


def test_lexicon_never_certifies_free_and_respects_exemptions() -> None:
    with pytest.raises(ValueError, match="lexicon source MUST NEVER certify"):
        SkuAllergen(SkuId(1), Eu14Allergen.MILK, AllergenLevel.FREE, AllergenSource.LEXICON, T1)

    pesto = scan_lexicon_allergens(SkuId(1), "Grønn pesto", T1)
    assert {c.eu14_code for c in pesto} >= {Eu14Allergen.TREE_NUTS}
    assert all(c.level is AllergenLevel.CONTAINS for c in pesto)

    oat_milk = scan_lexicon_allergens(SkuId(2), "Havremelk", T1)
    assert Eu14Allergen.MILK not in {c.eu14_code for c in oat_milk}

    gf_pasta = scan_lexicon_allergens(SkuId(3), "Glutenfri pasta", T1)
    assert Eu14Allergen.GLUTEN not in {c.eu14_code for c in gf_pasta}

    peanut_butter = scan_lexicon_allergens(SkuId(4), "Peanøttsmør", T1)
    codes = {c.eu14_code for c in peanut_butter}
    assert Eu14Allergen.PEANUTS in codes
    assert Eu14Allergen.MILK not in codes


def test_eu14_novelty_unknown_matrix() -> None:
    gtin = "703801000012" + str(gs1_check_digit("703801000012"))
    rule = AllergenRuleSpec("r1", "peanuts", "eu14", Eu14Allergen.PEANUTS, allow_may_contain=False)
    rule_may_ok = AllergenRuleSpec(
        "r2", "peanuts", "eu14", Eu14Allergen.PEANUTS, allow_may_contain=True
    )
    gf_grant = TrustedSkuGrant(
        SkuId(1),
        Eu14Allergen.PEANUTS,
        TrustBasis.GRANDFATHERED_HISTORY,
        TrustScope.UNKNOWN_ONLY,
        gtin,
        T1,
    )
    hm_unknown = TrustedSkuGrant(
        SkuId(1),
        Eu14Allergen.PEANUTS,
        TrustBasis.HUMAN_CONFIRMED,
        TrustScope.UNKNOWN_ONLY,
        gtin,
        T1,
    )
    hm_may = TrustedSkuGrant(
        SkuId(1),
        Eu14Allergen.PEANUTS,
        TrustBasis.HUMAN_CONFIRMED,
        TrustScope.INCLUDES_MAY_CONTAIN,
        gtin,
        T1,
    )

    # UNKNOWN x (novel, grandfathered, human)
    novel_unk = SkuSafetyProfile(SkuId(1), "Snack", "snack", Dept.SNACKS, gtin=gtin)
    assert evaluate_hard_rules(novel_unk, [rule]).verdict is AllergenVerdict.ASK
    assert (
        evaluate_hard_rules(
            SkuSafetyProfile(
                SkuId(1), "Snack", "snack", Dept.SNACKS, gtin=gtin, trust_grants=(gf_grant,)
            ),
            [rule],
        ).verdict
        is AllergenVerdict.ALLOW
    )
    assert (
        evaluate_hard_rules(
            SkuSafetyProfile(
                SkuId(1), "Snack", "snack", Dept.SNACKS, gtin=gtin, trust_grants=(hm_unknown,)
            ),
            [rule],
        ).verdict
        is AllergenVerdict.ALLOW
    )

    # FREE with matching GTIN -> ALLOW; FREE without GTIN -> UNKNOWN -> ASK
    free_ok = SkuSafetyProfile(
        SkuId(1),
        "Snack",
        "snack",
        Dept.SNACKS,
        gtin=gtin,
        shared_claims=(
            SkuAllergen(
                SkuId(1),
                Eu14Allergen.PEANUTS,
                AllergenLevel.FREE,
                AllergenSource.PROVIDER,
                T1,
                gtin,
            ),
        ),
    )
    assert evaluate_hard_rules(free_ok, [rule]).verdict is AllergenVerdict.ALLOW

    free_no_gtin = SkuSafetyProfile(
        SkuId(1),
        "Snack",
        "snack",
        Dept.SNACKS,
        gtin=gtin,
        shared_claims=(
            SkuAllergen(
                SkuId(1), Eu14Allergen.PEANUTS, AllergenLevel.FREE, AllergenSource.KASSAL, T1, None
            ),
        ),
    )
    assert evaluate_hard_rules(free_no_gtin, [rule]).verdict is AllergenVerdict.ASK

    # MAY_CONTAIN matrix
    may_claim = SkuAllergen(
        SkuId(1), Eu14Allergen.PEANUTS, AllergenLevel.MAY_CONTAIN, AllergenSource.KASSAL, T1, gtin
    )
    may_novel = SkuSafetyProfile(
        SkuId(1), "Snack", "snack", Dept.SNACKS, gtin=gtin, shared_claims=(may_claim,)
    )
    assert evaluate_hard_rules(may_novel, [rule]).verdict is AllergenVerdict.BLOCK
    assert evaluate_hard_rules(may_novel, [rule_may_ok]).verdict is AllergenVerdict.ALLOW
    gf_may = evaluate_hard_rules(
        SkuSafetyProfile(
            SkuId(1),
            "Snack",
            "snack",
            Dept.SNACKS,
            gtin=gtin,
            shared_claims=(may_claim,),
            trust_grants=(gf_grant,),
        ),
        [rule],
    )
    assert gf_may.verdict is AllergenVerdict.ASK
    assert gf_may.revocations[0].reason == "allergen_update"
    assert (
        evaluate_hard_rules(
            SkuSafetyProfile(
                SkuId(1),
                "Snack",
                "snack",
                Dept.SNACKS,
                gtin=gtin,
                shared_claims=(may_claim,),
                trust_grants=(hm_may,),
            ),
            [rule],
        ).verdict
        is AllergenVerdict.ALLOW
    )
    assert (
        evaluate_hard_rules(
            SkuSafetyProfile(
                SkuId(1),
                "Snack",
                "snack",
                Dept.SNACKS,
                gtin=gtin,
                shared_claims=(may_claim,),
                trust_grants=(hm_unknown,),
            ),
            [rule],
        ).verdict
        is AllergenVerdict.ASK
    )

    # Newer human FREE supersedes older MAY_CONTAIN for same GTIN
    newer_human_free = SkuSafetyProfile(
        SkuId(1),
        "Snack",
        "snack",
        Dept.SNACKS,
        gtin=gtin,
        shared_claims=(may_claim,),
        household_claims=(
            HouseholdSkuAllergen(SkuId(1), Eu14Allergen.PEANUTS, AllergenLevel.FREE, T2, gtin),
        ),
    )
    status, _ = resolve_effective_allergen_status(newer_human_free, Eu14Allergen.PEANUTS)
    assert status is EffectiveAllergenStatus.FREE

    # CONTAINS overrides human trust & revokes
    contains_claim = SkuAllergen(
        SkuId(1), Eu14Allergen.PEANUTS, AllergenLevel.CONTAINS, AllergenSource.PROVIDER, T2, gtin
    )
    res_c = evaluate_hard_rules(
        SkuSafetyProfile(
            SkuId(1),
            "Snack",
            "snack",
            Dept.SNACKS,
            gtin=gtin,
            shared_claims=(contains_claim,),
            trust_grants=(hm_may,),
        ),
        [rule],
    )
    assert res_c.verdict is AllergenVerdict.BLOCK
    assert res_c.revocations[0].reason == "allergen_update"

    # GTIN changed revokes trust and falls back to ASK
    gtin2 = "703801000013" + str(gs1_check_digit("703801000013"))
    res_g = evaluate_hard_rules(
        SkuSafetyProfile(
            SkuId(1), "Snack", "snack", Dept.SNACKS, gtin=gtin2, trust_grants=(hm_may,)
        ),
        [rule],
    )
    assert res_g.verdict is AllergenVerdict.ASK
    assert res_g.revocations[0].reason == "gtin_changed"

    # Withdrawn claim forces CONFLICT -> ASK
    withdrawn = SkuAllergen(
        SkuId(1),
        Eu14Allergen.PEANUTS,
        AllergenLevel.FREE,
        AllergenSource.KASSAL,
        T2,
        gtin,
        claim_status=ClaimStatus.WITHDRAWN,
    )
    res_w = evaluate_hard_rules(
        SkuSafetyProfile(
            SkuId(1),
            "Snack",
            "snack",
            Dept.SNACKS,
            gtin=gtin,
            shared_claims=(withdrawn,),
            trust_grants=(gf_grant,),
        ),
        [rule],
    )
    assert res_w.verdict is AllergenVerdict.ASK
    assert res_w.revocations[0].reason == "claim_withdrawn"

    # Similarity warning escalates grandfathered UNKNOWN to ASK
    res_sim = evaluate_hard_rules(
        SkuSafetyProfile(
            SkuId(1),
            "Snack",
            "snack",
            Dept.SNACKS,
            gtin=gtin,
            trust_grants=(gf_grant,),
            similarity_warnings=frozenset({Eu14Allergen.PEANUTS}),
        ),
        [rule],
    )
    assert res_sim.verdict is AllergenVerdict.ASK

    # FREE with gtin=None on gtin=None SKU resolves to UNKNOWN (not claim_withdrawn)
    free_both_none = SkuSafetyProfile(
        SkuId(1),
        "Snack",
        "snack",
        Dept.SNACKS,
        gtin=None,
        shared_claims=(
            SkuAllergen(
                SkuId(1), Eu14Allergen.PEANUTS, AllergenLevel.FREE, AllergenSource.KASSAL, T1, None
            ),
        ),
    )
    status_bn, withdrawn_bn = resolve_effective_allergen_status(
        free_both_none, Eu14Allergen.PEANUTS
    )
    assert status_bn is EffectiveAllergenStatus.UNKNOWN
    assert withdrawn_bn is False

    # Non-EU-14 lactose rule respects hard cheese exemption
    laktose = AllergenRuleSpec("r3", "laktose", "name")
    assert (
        evaluate_hard_rules(
            SkuSafetyProfile(SkuId(1), "Gulost", "gulost", Dept.DAIRY), [laktose]
        ).verdict
        is AllergenVerdict.ALLOW
    )
    assert (
        evaluate_hard_rules(
            SkuSafetyProfile(SkuId(1), "Helmelk", "melk", Dept.DAIRY), [laktose]
        ).verdict
        is AllergenVerdict.BLOCK
    )
    assert Storage.CHILLED.value == "chilled"


def test_kassal_only_free_needs_human_confirmation() -> None:
    """Kassal terms forbid relying on its allergen data: FREE from Kassal alone is UNKNOWN."""
    gtin = "703801000012" + str(gs1_check_digit("703801000012"))
    rule = AllergenRuleSpec("r1", "peanuts", "eu14", Eu14Allergen.PEANUTS)
    kassal_free = SkuAllergen(
        SkuId(1), Eu14Allergen.PEANUTS, AllergenLevel.FREE, AllergenSource.KASSAL, T1, gtin
    )

    base = SkuSafetyProfile(
        SkuId(1), "Snack", "snack", Dept.SNACKS, gtin=gtin, shared_claims=(kassal_free,)
    )

    def _grant(basis: TrustBasis) -> TrustedSkuGrant:
        return TrustedSkuGrant(
            SkuId(1), Eu14Allergen.PEANUTS, basis, TrustScope.UNKNOWN_ONLY, gtin, T1
        )

    status, withdrawn = resolve_effective_allergen_status(base, Eu14Allergen.PEANUTS)
    assert status is EffectiveAllergenStatus.UNKNOWN
    assert withdrawn is False

    # Novel: ASK with a dedicated reason (not re-queued as novel_unknown for enrichment).
    novel = evaluate_hard_rules(base, [rule])
    assert novel.verdict is AllergenVerdict.ASK
    assert novel.reason is not None
    assert novel.reason.code == "allergen.third_party_free_unconfirmed"
    assert novel.ask_codes == (Eu14Allergen.PEANUTS,)

    # A claim without an observation GTIN is unusable but must not let history allow it.
    no_gtin = replace(
        base,
        shared_claims=(replace(kassal_free, gtin_at_observation=None),),
        trust_grants=(_grant(TrustBasis.GRANDFATHERED_HISTORY),),
    )
    assert evaluate_hard_rules(no_gtin, [rule]).verdict is AllergenVerdict.ASK

    # Grandfathered purchase history cannot turn it back into ALLOW.
    gf = evaluate_hard_rules(
        replace(base, trust_grants=(_grant(TrustBasis.GRANDFATHERED_HISTORY),)), [rule]
    )
    assert gf.verdict is AllergenVerdict.ASK
    assert gf.reason is not None
    assert gf.reason.code == "allergen.third_party_free_unconfirmed"

    # Human confirmation (CLI trust grant or household FREE claim) does allow it.
    hm = evaluate_hard_rules(
        replace(base, trust_grants=(_grant(TrustBasis.HUMAN_CONFIRMED),)), [rule]
    )
    assert hm.verdict is AllergenVerdict.ALLOW
    human_claim = HouseholdSkuAllergen(SkuId(1), Eu14Allergen.PEANUTS, AllergenLevel.FREE, T2, gtin)
    assert (
        evaluate_hard_rules(replace(base, household_claims=(human_claim,)), [rule]).verdict
        is AllergenVerdict.ALLOW
    )

    # First-party provider FREE still certifies FREE, alone or alongside Kassal.
    provider_free = SkuAllergen(
        SkuId(1), Eu14Allergen.PEANUTS, AllergenLevel.FREE, AllergenSource.PROVIDER, T1, gtin
    )
    both = replace(base, shared_claims=(kassal_free, provider_free))
    assert resolve_effective_allergen_status(both, Eu14Allergen.PEANUTS)[0] is (
        EffectiveAllergenStatus.FREE
    )
    assert evaluate_hard_rules(both, [rule]).verdict is AllergenVerdict.ALLOW

    # Kassal CONTAINS still tightens to BLOCK (only FREE is distrusted).
    kassal_contains = SkuAllergen(
        SkuId(1), Eu14Allergen.PEANUTS, AllergenLevel.CONTAINS, AllergenSource.KASSAL, T2, gtin
    )
    assert (
        evaluate_hard_rules(replace(base, shared_claims=(kassal_contains,)), [rule]).verdict
        is AllergenVerdict.BLOCK
    )


def test_identity_review_regressions() -> None:
    from decimal import Decimal

    from skafferi.identity.gtin import Gtin
    from skafferi.identity.purchases import RawPurchaseLine, aggregate_net_lines
    from skafferi.identity.quantity import parse_quantity

    # Restricted circulation GTIN-14 zero-padding matches across EAN-8 and UPC-A shapes.
    assert Gtin("2000000" + str(gs1_check_digit("2000000"))).is_restricted_circulation is True
    assert Gtin("020000000000" + str(gs1_check_digit("020000000000"))).is_restricted_circulation

    # Malformed multipacks are rejected instead of falling back to single-unit regex.
    assert parse_quantity("1,5 x 100 g") is None
    assert parse_quantity("0 x 200 g") is None

    # RawPurchaseLine rejects booleans for milli-units.
    with pytest.raises(TypeError, match="int"):
        RawPurchaseLine(
            ref="sku-1",
            name="Melk",
            quantity_milli=True,  # type: ignore[arg-type]
            gross=Money(2000, "NOK"),
        )

    # Exact Decimal credit split rounds half-up consistently.
    net, _rems = aggregate_net_lines(
        [
            RawPurchaseLine("sku-1", "A", 1000, Money(100, "NOK")),
            RawPurchaseLine("sku-1", "A", 1000, Money(100, "NOK")),
            RawPurchaseLine("sku-1", "A", -1000, Money(-1, "NOK")),
        ],
        currency="NOK",
    )
    assert len(net) == 1
    assert net[0].gross.amount_minor == 199

    # Plant milk containing whey still triggers MILK lexicon scan and lactose hard rule.
    milk_rule = AllergenRuleSpec("rm", "milk", "eu14", eu14_code=Eu14Allergen.MILK)
    laktose_rule = AllergenRuleSpec("rl", "laktose", "name")
    lex_claims = scan_lexicon_allergens(SkuId(1), "Havremelk med myse", T1)
    assert any(c.eu14_code is Eu14Allergen.MILK for c in lex_claims)
    plant_whey = SkuSafetyProfile(
        SkuId(1),
        "Havremelk med myse",
        "havremelk",
        Dept.DRINKS,
        shared_claims=lex_claims,
    )
    assert evaluate_hard_rules(plant_whey, [milk_rule]).verdict is AllergenVerdict.BLOCK
    assert evaluate_hard_rules(plant_whey, [laktose_rule]).verdict is AllergenVerdict.BLOCK

    # Newer WITHDRAWN claim suppresses older FREE from the same source.
    gtin = "703801000012" + str(gs1_check_digit("703801000012"))
    older_free = SkuAllergen(
        SkuId(1), Eu14Allergen.PEANUTS, AllergenLevel.FREE, AllergenSource.KASSAL, T1, gtin
    )
    newer_withdrawn = SkuAllergen(
        SkuId(1),
        Eu14Allergen.PEANUTS,
        AllergenLevel.FREE,
        AllergenSource.KASSAL,
        T2,
        gtin,
        claim_status=ClaimStatus.WITHDRAWN,
    )
    status_w, is_w = resolve_effective_allergen_status(
        SkuSafetyProfile(
            SkuId(1),
            "Snack",
            "snack",
            Dept.SNACKS,
            gtin=gtin,
            shared_claims=(older_free, newer_withdrawn),
        ),
        Eu14Allergen.PEANUTS,
    )
    assert status_w is EffectiveAllergenStatus.CONFLICT
    assert is_w is True

    # Cross-SKU claims raise ValueError.
    foreign_claim = SkuAllergen(
        SkuId(2), Eu14Allergen.PEANUTS, AllergenLevel.FREE, AllergenSource.KASSAL, T1, gtin
    )
    with pytest.raises(ValueError, match="sku_id"):
        resolve_effective_allergen_status(
            SkuSafetyProfile(
                SkuId(1), "Snack", "snack", Dept.SNACKS, gtin=gtin, shared_claims=(foreign_claim,)
            ),
            Eu14Allergen.PEANUTS,
        )

    # UNKNOWN_ONLY grant is revoked on MAY_CONTAIN even when allow_may_contain=True.
    allow_mc_rule = AllergenRuleSpec(
        "rmc", "peanuts", "eu14", eu14_code=Eu14Allergen.PEANUTS, allow_may_contain=True
    )
    may_claim = SkuAllergen(
        SkuId(1), Eu14Allergen.PEANUTS, AllergenLevel.MAY_CONTAIN, AllergenSource.KASSAL, T1, gtin
    )
    unk_grant = TrustedSkuGrant(
        SkuId(1),
        Eu14Allergen.PEANUTS,
        TrustBasis.HUMAN_CONFIRMED,
        TrustScope.UNKNOWN_ONLY,
        gtin,
        T1,
    )
    res_mc = evaluate_hard_rules(
        SkuSafetyProfile(
            SkuId(1),
            "Snack",
            "snack",
            Dept.SNACKS,
            gtin=gtin,
            shared_claims=(may_claim,),
            trust_grants=(unk_grant,),
        ),
        [allow_mc_rule],
    )
    assert res_mc.revocations
    assert res_mc.revocations[0].reason == "allergen_update"

    # Human FREE does not override an external MAY_CONTAIN without matching non-null GTIN.
    mismatch_prof = SkuSafetyProfile(
        SkuId(1),
        "Snack",
        "snack",
        Dept.SNACKS,
        gtin=gtin,
        shared_claims=(
            SkuAllergen(
                SkuId(1),
                Eu14Allergen.PEANUTS,
                AllergenLevel.MAY_CONTAIN,
                AllergenSource.KASSAL,
                T1,
                None,
            ),
        ),
        household_claims=(
            HouseholdSkuAllergen(SkuId(1), Eu14Allergen.PEANUTS, AllergenLevel.FREE, T2, gtin),
        ),
    )
    assert (
        resolve_effective_allergen_status(mismatch_prof, Eu14Allergen.PEANUTS)[0]
        is EffectiveAllergenStatus.CONFLICT
    )
    assert Decimal("1") == Decimal(1)
