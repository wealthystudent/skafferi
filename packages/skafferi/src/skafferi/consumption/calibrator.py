# SPDX-License-Identifier: Apache-2.0

"""Strictly causal binned PAVA isotonic probability calibrator (Spec 03 §3.7)."""

import math
from collections.abc import Sequence
from datetime import date, datetime

from skafferi.consumption.models import CalibrationPair
from skafferi.consumption.params import ConsumptionParams


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


class CausalPAVACalibrator:
    """Online monotone calibrator mapping raw M3 scores to calibrated repurchase probabilities."""

    def __init__(self, params: ConsumptionParams) -> None:
        self._params = params

    def _validate_zero_leak(
        self,
        history: Sequence[CalibrationPair],
        *,
        on: date,
        decision_instant: datetime | None,
    ) -> None:
        for pair in history:
            if pair.order_date >= on:
                raise ValueError(
                    f"Zero-leak violation: calibration pair date {pair.order_date} >= {on}"
                )
            if decision_instant is not None:
                if pair.settled_at is None:
                    raise ValueError(
                        "Zero-leak violation: calibration pair missing settled_at "
                        "under decision_instant"
                    )
                if pair.settled_at >= decision_instant:
                    raise ValueError(
                        f"Zero-leak violation: pair settled_at {pair.settled_at} >= "
                        f"{decision_instant}"
                    )

    def fit_curve(
        self,
        history: Sequence[CalibrationPair],
        *,
        on: date,
        decision_instant: datetime | None = None,
    ) -> tuple[float, ...] | None:
        """Fit the pooled monotone bin heights strictly from past main orders < on.

        Returns None during cold start (< cal_min_orders distinct main orders).
        """
        self._validate_zero_leak(history, on=on, decision_instant=decision_instant)

        order_dates = sorted({pair.order_date for pair in history})
        if len(order_dates) < self._params.cal_min_orders:
            return None

        allowed_dates = set(order_dates[-self._params.cal_window_orders :])
        n_bins = self._params.cal_n_bins
        hits = [0.0] * n_bins
        counts = [0.0] * n_bins

        for pair in history:
            if pair.order_date not in allowed_dates:
                continue
            s = _clamp(pair.raw_score, 0.0, 1.0)
            b = min(n_bins - 1, max(0, math.floor(n_bins * s)))
            counts[b] += 1.0
            if pair.bought:
                hits[b] += 1.0

        prior_w = self._params.cal_prior_weight
        skept = self._params.cal_skepticism

        # Blocks: [numerator_hits, denominator_weight, bin_count]
        blocks: list[list[float]] = []
        for b in range(n_bins):
            midpoint = (b + 0.5) / n_bins
            h = hits[b] + prior_w * (skept * midpoint)
            w = counts[b] + prior_w
            blocks.append([h, w, 1.0])
            while len(blocks) >= 2:
                prev_h, prev_w, prev_c = blocks[-2]
                cur_h, cur_w, cur_c = blocks[-1]
                if (prev_h / prev_w) > (cur_h / cur_w):
                    blocks[-2] = [prev_h + cur_h, prev_w + cur_w, prev_c + cur_c]
                    blocks.pop()
                else:
                    break

        curve: list[float] = []
        for h, w, bin_count in blocks:
            value = _clamp(h / w, 0.0, 1.0)
            curve.extend([value] * int(bin_count))
        return tuple(curve)

    def calibrate_score(
        self,
        raw_score: float,
        curve: tuple[float, ...] | None,
    ) -> float:
        """Apply fitted monotone curve (or skeptical cold-start shrink) to raw_score."""
        s = _clamp(raw_score, 0.0, 1.0)
        if curve is None:
            return _clamp(self._params.cal_skepticism * s, 0.0, 1.0)
        if s <= 0.0:
            return 0.0

        n_bins = len(curve)
        mu0 = 0.5 / n_bins
        if s <= mu0:
            return _clamp(curve[0] * (s / mu0), 0.0, 1.0)

        mu_last = (n_bins - 0.5) / n_bins
        if s >= mu_last:
            return _clamp(curve[-1], 0.0, 1.0)

        pos = s * n_bins - 0.5
        i0 = math.floor(pos)
        i0 = max(0, min(n_bins - 2, i0))
        frac = pos - i0
        return _clamp(curve[i0] + frac * (curve[i0 + 1] - curve[i0]), 0.0, 1.0)

    def calibrate_all(
        self,
        history: Sequence[CalibrationPair],
        scores: dict[int, float],
        *,
        on: date,
        decision_instant: datetime | None = None,
    ) -> dict[int, float]:
        """Fit curve once on history and calibrate all scores deterministically."""
        curve = self.fit_curve(history, on=on, decision_instant=decision_instant)
        return {sku_id: self.calibrate_score(raw, curve) for sku_id, raw in sorted(scores.items())}
