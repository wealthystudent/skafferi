# SPDX-License-Identifier: Apache-2.0

"""Unit tests for skafferi.learning (Spec 03 §8)."""

from datetime import UTC, date, datetime

import pytest

from skafferi.composer import ProposalLine
from skafferi.identity.allergens import AllergenVerdict
from skafferi.identity.household import Provenance
from skafferi.identity.ids import ItemId, SkuId
from skafferi.identity.purchases import RemovalOrigin
from skafferi.identity.reason import Reason
from skafferi.learning import (
    EvidenceFeedback,
    EvidenceSignal,
    LearningParams,
    PosteriorState,
    SwapLookupSku,
    apply_anti_double_count,
    build_scorecard,
    compute_confidence_ramp,
    compute_reestimations,
    reconcile_delivery,
    to_learned_swaps,
    to_refusal_signals,
    update_posteriors,
    validate_and_draft_lesson,
)

_T0 = datetime(2026, 3, 1, 8, 0, tzinfo=UTC)
_D0 = date(2026, 3, 1)


def _pl(
    sid: int, qty_milli: int = 1000, price_minor: int = 4000, layer: str = "staple"
) -> ProposalLine:
    return ProposalLine(
        sku_id=SkuId(sid),
        store_ref=str(sid),
        name_snapshot=f"SKU {sid}",
        quantity_milli=qty_milli,
        layer=layer,  # type: ignore[arg-type]
        source=layer,
        reason=Reason("consumption.staple_due"),
        unit_price_minor=price_minor,
        currency="NOK",
        locked=False,
        confidence=0.8,
        score=0.8,
    )


def test_reconcile_unwritten_and_empty_and_f8_swap_priority() -> None:
    # Unwritten proposal returns None
    assert (
        reconcile_delivery(
            cycle_id="c1",
            cycle_anchor_on=_D0,
            proposal_id=1,
            write_id=None,
            purchase_id=1,
            currency="NOK",
            proposed_lines=(_pl(1),),
            ordered_qty_milli={SkuId(1): 1000},
            ordered_gross_minor={SkuId(1): 4000},
            write_verified=False,
            created_at=_T0,
        )
        is None
    )

    # Empty proposal is unscored (precision_lines is None)
    empty = reconcile_delivery(
        cycle_id="c1",
        cycle_anchor_on=_D0,
        proposal_id=1,
        write_id="w1",
        purchase_id=1,
        currency="NOK",
        proposed_lines=(),
        ordered_qty_milli={SkuId(1): 1000},
        ordered_gross_minor={SkuId(1): 4000},
        created_at=_T0,
    )
    assert empty is not None
    assert empty.precision_lines is None

    # F8 swap priority: strong item_id link beats kind_tokens; exact_sku_recall stays frozen
    recon = reconcile_delivery(
        cycle_id="c2",
        cycle_anchor_on=_D0,
        proposal_id=2,
        write_id="w2",
        purchase_id=2,
        currency="NOK",
        proposed_lines=(_pl(1),),
        ordered_qty_milli={SkuId(2): 1000, SkuId(3): 1000},
        ordered_gross_minor={SkuId(2): 4000, SkuId(3): 4000},
        sku_meta={
            SkuId(1): SwapLookupSku(SkuId(1), item_id=ItemId(10)),
            SkuId(2): SwapLookupSku(SkuId(2), item_id=ItemId(10)),
            SkuId(3): SwapLookupSku(SkuId(3), item_id=None),
        },
        kind_token_pairs=frozenset({(SkuId(1), SkuId(3))}),
        created_at=_T0,
    )
    assert recon is not None
    assert recon.exact_sku_recall == 0.0
    assert recon.equivalent_fulfillment == pytest.approx(0.5)
    assert recon.lines[0].cause == "swapped"
    assert recon.lines[0].instead_sku_id == SkuId(2)
    assert recon.lines[0].strong_swap is True

    sc = build_scorecard(recon, questions_period=1, gap_share=0.1, computed_at=_T0)
    assert sc.exact_sku_recall == 0.0


def test_posteriors_intra_cycle_uniqueness_strong_swap_and_anti_double_count() -> None:
    params = LearningParams(prior_alpha=2.0, prior_beta=0.5, decay_gamma=0.9, pattern_count=2)
    recon1 = reconcile_delivery(
        cycle_id="c1",
        cycle_anchor_on=_D0,
        proposal_id=1,
        write_id="w1",
        purchase_id=1,
        currency="NOK",
        proposed_lines=(_pl(1), _pl(10)),
        ordered_qty_milli={SkuId(2): 1000},
        ordered_gross_minor={SkuId(2): 4000},
        removals_by_origin={(SkuId(10), RemovalOrigin.STOCKOUT_CREDIT): 1000},
        sku_meta={
            SkuId(1): SwapLookupSku(SkuId(1), item_id=ItemId(7)),
            SkuId(2): SwapLookupSku(SkuId(2), item_id=ItemId(7)),
        },
        created_at=_T0,
    )
    assert recon1 is not None
    post = update_posteriors({}, recon1, params=params)
    # Replaying same cycle_id does NOT double-count
    post_dup = update_posteriors(post, recon1, params=params)
    assert post_dup[SkuId(1)].swap_count == 1
    # Not exposed yet before pattern_count=2
    assert to_learned_swaps(post, params=params) == {}
    # stockout_credit is skipped as blind_spot and creates NO refusal posterior
    assert SkuId(10) not in post

    # Second cycle confirms swap -> exposed by to_learned_swaps
    recon2 = reconcile_delivery(
        cycle_id="c2",
        cycle_anchor_on=date(2026, 3, 8),
        proposal_id=2,
        write_id="w2",
        purchase_id=2,
        currency="NOK",
        proposed_lines=(_pl(1),),
        ordered_qty_milli={SkuId(2): 1000},
        ordered_gross_minor={SkuId(2): 4000},
        sku_meta={
            SkuId(1): SwapLookupSku(SkuId(1), item_id=ItemId(7)),
            SkuId(2): SwapLookupSku(SkuId(2), item_id=ItemId(7)),
        },
        created_at=_T0,
    )
    assert recon2 is not None
    post2 = update_posteriors(post, recon2, params=params)
    assert to_learned_swaps(post2, params=params) == {SkuId(1): SkuId(2)}

    # Refusal signal projection
    ref_state = {SkuId(9): PosteriorState(SkuId(9), alpha=0.5, beta=2.5, refusal_count=3)}
    sigs = to_refusal_signals(ref_state, params=params)
    assert sigs[SkuId(9)].is_refused is True

    # Anti-double-count
    assert apply_anti_double_count(0.4, 0.5, missed_due_cycles=2) == pytest.approx(0.4)
    assert apply_anti_double_count(0.4, 0.5, missed_due_cycles=1) == pytest.approx(0.2)


def test_lesson_evidence_gate_and_safety_bounds() -> None:
    sigs = (
        EvidenceSignal(1, "cart_removed", "body", date(2026, 3, 1), SkuId(5), "Kaffe"),
        EvidenceSignal(2, "cart_removed", "body", date(2026, 3, 8), SkuId(5), "Kaffe"),
    )
    draft = validate_and_draft_lesson(
        kind="human_managed",
        target_sku_id=SkuId(5),
        target_pattern=None,
        summary_text="Vi kjøper kaffe selv",
        signals=sigs,
    )
    assert draft.target_table == "product_policy"
    assert draft.reason.code == "learning.lesson_filed"

    # Model feedback rejected
    with pytest.raises(ValueError, match="Model-authored"):
        validate_and_draft_lesson(
            kind="human_managed",
            target_sku_id=SkuId(5),
            target_pattern=None,
            summary_text="Ikke lov",
            feedback=EvidenceFeedback(10, "mcp", "line", SkuId(5)),
        )

    # soft_exclude > 25% rejected
    with pytest.raises(ValueError, match="25%"):
        validate_and_draft_lesson(
            kind="soft_exclude",
            target_sku_id=None,
            target_pattern="melk",
            summary_text="For bred regel",
            signals=(
                EvidenceSignal(1, "cart_removed", "body", date(2026, 3, 1), SkuId(5), "Melk"),
                EvidenceSignal(2, "cart_removed", "body", date(2026, 3, 8), SkuId(6), "Melk"),
            ),
            soft_exclude_match_count=10,
            catalogue_size=30,
        )

    # Auto-substitution > +15% rejected and allergen BLOCK rejected
    with pytest.raises(ValueError, match=r"\+15%"):
        validate_and_draft_lesson(
            kind="substitution",
            target_sku_id=SkuId(5),
            target_pattern=None,
            to_sku_id=SkuId(6),
            summary_text="For dyr",
            feedback=EvidenceFeedback(11, "cli", "line", SkuId(5)),
            from_price_minor=1000,
            to_price_minor=1200,
        )
    with pytest.raises(ValueError, match="allergen"):
        validate_and_draft_lesson(
            kind="substitution",
            target_sku_id=SkuId(5),
            target_pattern=None,
            to_sku_id=SkuId(6),
            summary_text="Allergen",
            feedback=EvidenceFeedback(12, "cli", "line", SkuId(5)),
            target_allergen_verdict=AllergenVerdict.BLOCK,
        )


def test_ramp_hysteresis_and_reestimation_provenance_monotonicity() -> None:
    # Unscored None entries skipped; need >= 3 deliveries and EWMA >= 0.82 to enter warm
    r_cold = compute_confidence_ramp([0.95, None, 0.95], previous_mode="cold")
    assert r_cold.mode == "cold"

    r_warm = compute_confidence_ramp([0.95] * 8, previous_mode="cold")
    assert r_warm.mode == "warm"
    assert r_warm.theta == 0.60

    # Hysteresis: single 0.75 delivery stays warm (EWMA stays >= 0.74)
    r_stay = compute_confidence_ramp([0.90] * 6 + [0.75], previous_mode="warm")
    assert r_stay.mode == "warm"

    # Provenance monotonicity + +/-10% budget drift alert
    props = compute_reestimations(
        otsu_threshold_minor=80_000,
        main_order_gaps_days=[7.0, 7.0, 8.0],
        delivery_hours=[18, 18, 19, 18],
        recent_household_added_minor=[10_000, 12_000, 11_000],
        budget_target_minor=100_000,
        organic_share=0.25,
        recent_median_spend_minor=120_000,
        existing_provenance={
            "order_cadence_days": Provenance.STATED,
            "main_shop_threshold_minor": Provenance.INFERRED,
        },
    )
    by_key = {p.key: p for p in props}
    assert by_key["order_cadence_days"].apply_allowed is False
    assert by_key["main_shop_threshold_minor"].apply_allowed is True
    assert by_key["budget_target_minor"].drift_alert is True
    assert by_key["budget_target_minor"].apply_allowed is False


def test_posteriors_decay_omitted_skus_and_fewer_requires_two_for_cap() -> None:
    params = LearningParams(prior_alpha=2.0, prior_beta=0.5, decay_gamma=0.8, pattern_count=2)
    post: dict[SkuId, PosteriorState] = {}
    for idx in (1, 2):
        recon_ref = reconcile_delivery(
            cycle_id=f"c{idx}",
            cycle_anchor_on=date(2026, 3, idx),
            proposal_id=idx,
            write_id=f"w{idx}",
            purchase_id=idx,
            currency="NOK",
            proposed_lines=(_pl(1),),
            ordered_qty_milli={},
            ordered_gross_minor={},
            created_at=_T0,
            params=params,
        )
        assert recon_ref is not None
        post = update_posteriors(post, recon_ref, params=params)
    low_p = post[SkuId(1)].p_keep
    # Omit SKU 1 across 8 subsequent cycles -> belief decays back toward prior instead of freezing.
    for idx in range(3, 11):
        recon_other = reconcile_delivery(
            cycle_id=f"c{idx}",
            cycle_anchor_on=date(2026, 3, idx),
            proposal_id=idx,
            write_id=f"w{idx}",
            purchase_id=idx,
            currency="NOK",
            proposed_lines=(_pl(99),),
            ordered_qty_milli={SkuId(99): 1000},
            ordered_gross_minor={SkuId(99): 4000},
            created_at=_T0,
            params=params,
        )
        assert recon_other is not None
        post = update_posteriors(post, recon_other, params=params)
    assert post[SkuId(1)].p_keep > low_p

    # One `fewer` observation records fewer_count=1 without imposing qty_cap_milli;
    # second sets cap.
    r_fewer_1 = reconcile_delivery(
        cycle_id="cf1",
        cycle_anchor_on=date(2026, 4, 1),
        proposal_id=20,
        write_id="wf1",
        purchase_id=20,
        currency="NOK",
        proposed_lines=(_pl(2, qty_milli=3000),),
        ordered_qty_milli={SkuId(2): 1000},
        ordered_gross_minor={SkuId(2): 4000},
        created_at=_T0,
        params=params,
    )
    assert r_fewer_1 is not None
    post_f1 = update_posteriors({}, r_fewer_1, params=params)
    assert post_f1[SkuId(2)].fewer_count == 1
    assert post_f1[SkuId(2)].qty_cap_milli is None

    r_fewer_2 = reconcile_delivery(
        cycle_id="cf2",
        cycle_anchor_on=date(2026, 4, 8),
        proposal_id=21,
        write_id="wf2",
        purchase_id=21,
        currency="NOK",
        proposed_lines=(_pl(2, qty_milli=3000),),
        ordered_qty_milli={SkuId(2): 2000},
        ordered_gross_minor={SkuId(2): 8000},
        created_at=_T0,
        params=params,
    )
    assert r_fewer_2 is not None
    post_f2 = update_posteriors(post_f1, r_fewer_2, params=params)
    assert post_f2[SkuId(2)].fewer_count == 2
    assert post_f2[SkuId(2)].qty_cap_milli == 2000
