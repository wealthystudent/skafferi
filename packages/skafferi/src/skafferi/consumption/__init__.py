# SPDX-License-Identifier: Apache-2.0

"""Stateless consumption engine: causal M0 (launch default) and opt-in M3-cal."""

from typing import Final

from skafferi.consumption.calibrator import CausalPAVACalibrator
from skafferi.consumption.classification import (
    classify_purchases,
    compute_otsu_threshold,
    estimate_horizon_home_days,
)
from skafferi.consumption.engine import (
    compute_member_shares,
    estimate_staples,
    score_m0,
    score_m3_raw,
)
from skafferi.consumption.models import (
    CalibrationPair,
    ClassifiedEvent,
    ConsumptionEvent,
    ConsumptionLine,
    ConsumptionSkuInfo,
    KindSource,
    StapleEstimate,
)
from skafferi.consumption.params import ConsumptionModel, ConsumptionParams, ReceiptMode

REASON_CODES: Final[frozenset[str]] = frozenset(
    {
        "consumption.staple_due",
        "consumption.staple_stock_covered",
        "consumption.staple_cold_start_held",
        "consumption.staple_abandoned_decayed",
    }
)

__all__ = [
    "REASON_CODES",
    "CalibrationPair",
    "CausalPAVACalibrator",
    "ClassifiedEvent",
    "ConsumptionEvent",
    "ConsumptionLine",
    "ConsumptionModel",
    "ConsumptionParams",
    "ConsumptionSkuInfo",
    "KindSource",
    "ReceiptMode",
    "StapleEstimate",
    "classify_purchases",
    "compute_member_shares",
    "compute_otsu_threshold",
    "estimate_horizon_home_days",
    "estimate_staples",
    "score_m0",
    "score_m3_raw",
]
