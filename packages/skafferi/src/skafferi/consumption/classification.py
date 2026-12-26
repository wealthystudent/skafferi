# SPDX-License-Identifier: Apache-2.0

"""Causal 1D Otsu main-shop classification, channel separation, and horizon estimation."""

import statistics
from collections.abc import Sequence
from datetime import date

from skafferi.consumption.models import ClassifiedEvent, ConsumptionEvent
from skafferi.consumption.params import ConsumptionParams
from skafferi.identity.ids import StoreKey
from skafferi.identity.purchases import PurchaseKind, PurchaseStatus
from skafferi.presence import PresenceCalendar


def compute_otsu_threshold(
    values: Sequence[int],
    *,
    min_orders: int = 12,
    min_cluster_share: float = 0.15,
    min_separation: float = 1.8,
) -> int | None:
    """Return causal 1D Otsu split threshold on integer minor-unit totals, or None."""
    positives = sorted(v for v in values if v > 0)
    n = len(positives)
    if n < min_orders:
        return None

    total_sum = sum(positives)
    low_sum = 0
    best_var = -1.0
    best_idx = -1

    for idx in range(n - 1):
        low_sum += positives[idx]
        low_count = idx + 1
        high_count = n - low_count
        if positives[idx] == positives[idx + 1]:
            continue
        w_low = low_count / n
        mu_low = low_sum / low_count
        mu_high = (total_sum - low_sum) / high_count
        between_var = w_low * (1.0 - w_low) * (mu_high - mu_low) ** 2
        if between_var > best_var:
            best_var = between_var
            best_idx = idx

    if best_idx < 0:
        return None

    low = positives[: best_idx + 1]
    high = positives[best_idx + 1 :]
    if min(len(low), len(high)) / n < min_cluster_share:
        return None
    mu_low = sum(low) / len(low)
    mu_high = sum(high) / len(high)
    if mu_low <= 0.0 or (mu_high / mu_low) < min_separation:
        return None
    return round((low[-1] + high[0]) / 2.0)


def classify_purchases(
    events: Sequence[ConsumptionEvent],
    *,
    on: date,
    params: ConsumptionParams,
    cart_store_key: StoreKey | None = None,
) -> tuple[ClassifiedEvent, ...]:
    """Filter strictly to occurred_on < on, separate channels, and classify main vs top-up."""
    eligible = [
        ev for ev in events if ev.occurred_on < on and ev.status is not PurchaseStatus.CANCELLED
    ]
    eligible.sort(key=lambda ev: (ev.occurred_on, ev.purchase_id))

    if cart_store_key is not None:
        cart_candidates = [
            ev
            for ev in eligible
            if ev.store_key == cart_store_key
            and ev.kind is not PurchaseKind.RECEIPT
            and not ev.is_special_event
            and ev.total_minor > 0
        ]
    else:
        cart_candidates = [
            ev
            for ev in eligible
            if ev.kind is not PurchaseKind.RECEIPT
            and not ev.is_special_event
            and ev.total_minor > 0
        ]

    recent_totals = [ev.total_minor for ev in cart_candidates[-params.otsu_lookback :]]
    threshold = compute_otsu_threshold(
        recent_totals,
        min_orders=params.min_orders_for_threshold,
        min_cluster_share=params.min_cluster_share,
        min_separation=params.min_separation,
    )

    cold_cutoff: float | None = None
    if threshold is None and params.cold_otsu_min_orders <= len(recent_totals) < (
        params.min_orders_for_threshold
    ):
        med = float(statistics.median(recent_totals))
        candidate_cut = params.cold_otsu_median_frac * med
        qualifying = sum(1 for v in recent_totals if v >= candidate_cut)
        if qualifying >= 2:
            cold_cutoff = candidate_cut

    classified: list[ClassifiedEvent] = []
    for ev in eligible:
        if ev.kind is PurchaseKind.RECEIPT:
            if params.receipt_mode == "none":
                continue
            if params.receipt_mode == "mixed":
                # Deliberate A3 regression ablation mode only (never used in production).
                classified.append(
                    ClassifiedEvent(
                        event=ev,
                        effective_kind=PurchaseKind.MAIN_ORDER,
                        is_cadence_main=not ev.is_special_event,
                        is_stock_inflow=True,
                    )
                )
            else:
                classified.append(
                    ClassifiedEvent(
                        event=ev,
                        effective_kind=PurchaseKind.RECEIPT,
                        is_cadence_main=False,
                        is_stock_inflow=True,
                    )
                )
            continue

        if ev.is_special_event:
            classified.append(
                ClassifiedEvent(
                    event=ev,
                    effective_kind=ev.kind,
                    is_cadence_main=False,
                    is_stock_inflow=True,
                    is_rate_inflow=False,
                )
            )
            continue

        if cart_store_key is not None and ev.store_key != cart_store_key:
            classified.append(
                ClassifiedEvent(
                    event=ev,
                    effective_kind=ev.kind,
                    is_cadence_main=False,
                    is_stock_inflow=True,
                    is_rate_inflow=True,
                )
            )
            continue

        if ev.kind_source == "stated":
            eff_kind = ev.kind
        elif threshold is not None:
            eff_kind = (
                PurchaseKind.MAIN_ORDER if ev.total_minor >= threshold else PurchaseKind.TOP_UP
            )
        elif cold_cutoff is not None:
            eff_kind = (
                PurchaseKind.MAIN_ORDER if ev.total_minor >= cold_cutoff else PurchaseKind.TOP_UP
            )
        else:
            eff_kind = PurchaseKind.MAIN_ORDER

        classified.append(
            ClassifiedEvent(
                event=ev,
                effective_kind=eff_kind,
                is_cadence_main=eff_kind is PurchaseKind.MAIN_ORDER,
                is_stock_inflow=True,
            )
        )

    return tuple(classified)


def estimate_horizon_home_days(
    main_dates: Sequence[date],
    calendar: PresenceCalendar,
    *,
    params: ConsumptionParams,
) -> float:
    """Estimate causal coverage horizon H_t from recent inter-main-order home-day gaps."""
    unique_dates = sorted(set(main_dates))
    if len(unique_dates) < 2:
        return params.horizon_default_days

    recent = unique_dates[-(params.horizon_lookback + 1) :]
    gaps: list[float] = []
    for idx in range(1, len(recent)):
        gap = calendar.home_days_backward(recent[idx - 1], recent[idx])
        if gap > 0.5:
            gaps.append(gap)

    if not gaps:
        return params.horizon_default_days

    med = float(statistics.median(gaps))
    return max(params.horizon_min_days, min(params.horizon_max_days, med))
