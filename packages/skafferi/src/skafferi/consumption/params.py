# SPDX-License-Identifier: Apache-2.0

"""Governance-tagged parameter defaults for skafferi.consumption (Spec 03 §3.9, §10.1)."""

from dataclasses import dataclass
from typing import Literal

ConsumptionModel = Literal["m0", "m3_cal"]
ReceiptMode = Literal["stock_only", "none", "mixed"]


@dataclass(frozen=True, slots=True)
class ConsumptionParams:
    """Complete parameter surface for M0 (launch default) and M3-cal (opt-in)."""

    model: ConsumptionModel = "m0"
    receipt_mode: ReceiptMode = "stock_only"

    # [VALIDATED ON FIXTURE+SYNTHETIC]
    horizon_lookback: int = 8
    horizon_min_days: float = 2.0
    horizon_max_days: float = 28.0
    horizon_default_days: float = 7.0

    otsu_lookback: int = 250
    min_orders_for_threshold: int = 12
    min_cluster_share: float = 0.15
    min_separation: float = 1.8
    cold_otsu_min_orders: int = 4
    cold_otsu_median_frac: float = 0.40

    mad_clip_sigma: float = 2.5
    qty_window: int = 8
    qty_halflife: float = 4.0
    rate_window: int = 10
    stock_cap_q_mult: float = 3.5
    stock_cap_days: float = 42.0
    reorder_anchor_cycle_frac: float = 0.60
    reorder_anchor_buffer_frac: float = 0.20
    weibull_stock_weight: float = 0.70
    weibull_blend_weight: float = 0.30

    cal_n_bins: int = 20
    cal_window_orders: int = 40
    cal_min_orders: int = 5

    # M0 baseline parameters (causal port of v1 staples.py)
    m0_window_orders: int = 6
    m0_ewma_halflife: float = 6.0
    m0_max_due: float = 2.2
    m0_cal_orders: int = 40
    m0_cal_prior_weight: float = 10.0
    m0_recent_low_purchases: int = 3

    # [LOCKED BY 5Y DIAGNOSTIC] — calibrated on a private diagnostic (Spec 03 §3.9, §10.1)
    cal_prior_weight: float = 8.0
    cal_skepticism: float = 0.95
    theta_cold: float = 0.70
    theta_warm: float = 0.60
    recency_halflife: float = 6.0
    prior_a: float = 0.35
    prior_b: float = 1.15
    stock_mid_ratio: float = 0.55
    stock_slope: float = 6.0
    stock_veto_ratio: float = 0.75
    miss_grace: int = 1
    miss_decay: float = 0.75
    qty_round_bias: float = 0.20

    # [DEFERRED TO POST-CUTOVER] — not swept in staple_only 5y diagnostic (Spec 03 §10.1)
    carryover_cap_mode: Literal["unbounded_to_stock_cap"] = "unbounded_to_stock_cap"
    seasonality_window: int | None = None
