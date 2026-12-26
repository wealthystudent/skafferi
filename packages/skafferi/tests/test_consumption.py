# SPDX-License-Identifier: Apache-2.0

"""Unit tests for skafferi.consumption (Spec 03 §3)."""

from datetime import UTC, date, datetime, timedelta

import pytest

from skafferi.consumption import (
    CalibrationPair,
    CausalPAVACalibrator,
    ConsumptionEvent,
    ConsumptionLine,
    ConsumptionParams,
    ConsumptionSkuInfo,
    classify_purchases,
    compute_otsu_threshold,
    estimate_staples,
    score_m0,
    score_m3_raw,
)
from skafferi.identity.ids import ItemId, SkuId, StoreKey
from skafferi.identity.purchases import PurchaseKind, PurchaseStatus
from skafferi.identity.quantity import Dimension, Quantity
from skafferi.presence import PresenceCalendar

_ODA = StoreKey("oda")
_SHOP = StoreKey("kassal")


def _cal() -> PresenceCalendar:
    return PresenceCalendar((), (), at=datetime(2026, 1, 1, tzinfo=UTC))


def _main(pid: int, d: date, lines: tuple[tuple[int, int], ...], total: int) -> ConsumptionEvent:
    return ConsumptionEvent(
        purchase_id=pid,
        store_key=_ODA,
        kind=PurchaseKind.MAIN_ORDER,
        kind_source="inferred",
        status=PurchaseStatus.SETTLED,
        occurred_on=d,
        total_minor=total,
        lines=tuple(ConsumptionLine(SkuId(s), q) for s, q in lines),
        settled_at=datetime(d.year, d.month, d.day, 0, 0, tzinfo=UTC) + timedelta(days=3),
    )


def test_otsu_threshold_separates_bimodal_and_cold_start_guard() -> None:
    assert compute_otsu_threshold([20_000] * 10) is None
    assert compute_otsu_threshold([20_000, 21_000, 22_000] * 5) is None
    totals = [15_000, 18_000, 22_000, 25_000] * 2 + [150_000, 175_000, 190_000, 210_000] * 3
    thr = compute_otsu_threshold(totals)
    assert thr is not None
    assert 25_000 <= thr <= 150_000


def test_channel_separation_modes() -> None:
    d0 = date(2026, 1, 1)
    events = [
        ConsumptionEvent(
            purchase_id=1,
            store_key=_ODA,
            kind=PurchaseKind.MAIN_ORDER,
            kind_source="stated",
            status=PurchaseStatus.SETTLED,
            occurred_on=d0,
            total_minor=150_000,
            lines=(ConsumptionLine(SkuId(1), 1000),),
        ),
        ConsumptionEvent(
            purchase_id=2,
            store_key=_SHOP,
            kind=PurchaseKind.RECEIPT,
            kind_source="source_default",
            status=PurchaseStatus.SETTLED,
            occurred_on=d0 + timedelta(days=3),
            total_minor=12_000,
            lines=(ConsumptionLine(SkuId(1), 1000),),
        ),
    ]
    cutoff = d0 + timedelta(days=10)
    stock_only = classify_purchases(
        events, on=cutoff, params=ConsumptionParams(receipt_mode="stock_only"), cart_store_key=_ODA
    )
    rec_so = next(c for c in stock_only if c.event.purchase_id == 2)
    assert rec_so.is_cadence_main is False
    assert rec_so.is_stock_inflow is True

    none_mode = classify_purchases(
        events, on=cutoff, params=ConsumptionParams(receipt_mode="none"), cart_store_key=_ODA
    )
    assert all(c.event.purchase_id != 2 for c in none_mode)

    mixed_mode = classify_purchases(
        events, on=cutoff, params=ConsumptionParams(receipt_mode="mixed"), cart_store_key=_ODA
    )
    rec_mix = next(c for c in mixed_mode if c.event.purchase_id == 2)
    assert rec_mix.is_cadence_main is True
    assert rec_mix.is_stock_inflow is True


def test_pava_calibrator_zero_leak_cold_start_and_monotonic() -> None:
    cal = CausalPAVACalibrator(
        ConsumptionParams(
            cal_n_bins=10,
            cal_window_orders=40,
            cal_min_orders=5,
            cal_prior_weight=8.0,
            cal_skepticism=0.95,
        )
    )
    d_base = date(2026, 1, 1)
    # Zero-leak: future order_date raises ValueError
    with pytest.raises(ValueError, match="calibration pair date"):
        cal.fit_curve(
            [CalibrationPair(order_date=d_base + timedelta(days=10), raw_score=0.8, bought=True)],
            on=d_base,
        )
    # Zero-leak: future settled_at raises ValueError
    with pytest.raises(ValueError, match="settled_at"):
        cal.fit_curve(
            [
                CalibrationPair(
                    order_date=d_base - timedelta(days=2),
                    raw_score=0.8,
                    bought=True,
                    settled_at=datetime(2026, 1, 5, tzinfo=UTC),
                )
            ],
            on=d_base,
            decision_instant=datetime(2026, 1, 2, tzinfo=UTC),
        )
    # Cold start (< 5 orders): linear skeptical identity 0.95 * s_raw
    cold = [
        CalibrationPair(order_date=d_base - timedelta(days=7 * (i + 1)), raw_score=0.8, bought=True)
        for i in range(4)
    ]
    assert cal.fit_curve(cold, on=d_base) is None
    assert cal.calibrate_score(0.8, None) == pytest.approx(0.95 * 0.8)

    # Monotone PAVA pooling with >= 5 orders
    hist: list[CalibrationPair] = []
    for i in range(8):
        od = d_base - timedelta(days=7 * (i + 1))
        hist.append(CalibrationPair(od, 0.2, False))
        hist.append(CalibrationPair(od, 0.6, True))
        hist.append(CalibrationPair(od, 0.7, False))
        hist.append(CalibrationPair(od, 0.9, True))
    curve = cal.fit_curve(hist, on=d_base)
    assert curve is not None
    assert all(curve[i] <= curve[i + 1] + 1e-12 for i in range(len(curve) - 1))
    assert cal.calibrate_score(0.9, curve) >= cal.calibrate_score(0.2, curve)


def test_dimension_strictness_never_mixes_mass_and_volume() -> None:
    d0 = date(2026, 1, 1)
    item = ItemId(10)
    sku_info = {
        SkuId(1): ConsumptionSkuInfo(
            SkuId(1), _ODA, Quantity(Dimension.VOLUME, 1_000_000, "L"), item
        ),
        SkuId(2): ConsumptionSkuInfo(
            SkuId(2), _SHOP, Quantity(Dimension.MASS, 1_000_000, "kg"), item
        ),
    }
    events = [
        _main(1, d0, ((1, 1000),), 100_000),
        _main(2, d0 + timedelta(days=7), ((1, 1000),), 100_000),
        ConsumptionEvent(
            purchase_id=3,
            store_key=_SHOP,
            kind=PurchaseKind.RECEIPT,
            kind_source="source_default",
            status=PurchaseStatus.SETTLED,
            occurred_on=d0 + timedelta(days=10),
            total_minor=5_000,
            lines=(ConsumptionLine(SkuId(2), 1000),),
        ),
    ]
    raw_with_mix = score_m3_raw(
        events, sku_info, _cal(), on=d0 + timedelta(days=14), cart_store_key=_ODA
    )
    raw_without_receipt = score_m3_raw(
        events[:2], sku_info, _cal(), on=d0 + timedelta(days=14), cart_store_key=_ODA
    )
    assert raw_with_mix[SkuId(1)].virtual_stock == pytest.approx(
        raw_without_receipt[SkuId(1)].virtual_stock
    )


def test_mad_clipping_and_m0_vs_m3_cal_and_zero_demand_guard() -> None:
    d0 = date(2026, 1, 1)
    sku_info = {SkuId(1): ConsumptionSkuInfo(SkuId(1), _ODA)}
    # Regular weekly 2-unit buys with a 10-unit spike at order 5
    events = [
        _main(i + 1, d0 + timedelta(days=7 * i), ((1, 10_000 if i == 4 else 2_000),), 120_000)
        for i in range(8)
    ]
    on_d = d0 + timedelta(days=56)
    m0 = {
        est.sku_id: est
        for est in estimate_staples(
            events, sku_info, _cal(), on=on_d, params=ConsumptionParams(model="m0")
        )
    }
    m3 = {
        est.sku_id: est
        for est in estimate_staples(
            events, sku_info, _cal(), on=on_d, params=ConsumptionParams(model="m3_cal")
        )
    }
    assert SkuId(1) in m0
    assert SkuId(1) in m3
    # MAD clipping holds robust quantity near 2, well below the 10-unit spike
    assert m3[SkuId(1)].robust_quantity <= 4.0
    # Zero demand: empty history returns {}
    assert score_m0([], sku_info, _cal(), on=on_d) == {}
    assert score_m3_raw([], sku_info, _cal(), on=on_d) == {}
    # Reorder-confirmed anchoring reduces virtual stock immediately on missed-free regular buys
    assert m3[SkuId(1)].calibrated_score > 0.0
    assert m0[SkuId(1)].calibrated_score > 0.0


def test_consumption_locked_5y_defaults() -> None:
    params = ConsumptionParams()
    assert params.model == "m0"
    assert params.qty_round_bias == 0.20
