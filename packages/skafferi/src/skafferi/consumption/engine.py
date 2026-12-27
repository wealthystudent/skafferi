# SPDX-License-Identifier: Apache-2.0

"""Stateless consumption engine implementing causal M0 (default) and opt-in M3-cal."""

import itertools
import math
import statistics
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime

from skafferi.consumption.calibrator import CausalPAVACalibrator
from skafferi.consumption.classification import classify_purchases, estimate_horizon_home_days
from skafferi.consumption.models import (
    CalibrationPair,
    ClassifiedEvent,
    ConsumptionEvent,
    ConsumptionLine,
    ConsumptionSkuInfo,
    StapleEstimate,
)
from skafferi.consumption.params import ConsumptionParams
from skafferi.identity.cart_contract import RefusalSignal
from skafferi.identity.ids import ItemId, SkuId, StoreKey
from skafferi.identity.purchases import PurchaseKind
from skafferi.identity.quantity import Dimension, UsageRate
from skafferi.identity.reason import Reason
from skafferi.presence import PresenceCalendar

_EPS_RATE = 1e-4


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _weighted_median(values: Sequence[float], weights: Sequence[float]) -> float:
    if not values:
        return 0.0
    paired = sorted(zip(values, weights, strict=True), key=lambda pair: pair[0])
    total = sum(w for _, w in paired)
    if total <= 0.0:
        return paired[len(paired) // 2][0]
    half = 0.5 * total
    acc = 0.0
    for val, w in paired:
        acc += w
        if acc >= half:
            return val
    return paired[-1][0]


def _ewma(values: Sequence[float], halflife: float) -> float:
    if not values:
        return 0.0
    decay = 0.5 ** (1.0 / halflife)
    weight = 1.0
    total = 0.0
    weighted = 0.0
    for value in reversed(values):
        weighted += value * weight
        total += weight
        weight *= decay
    return weighted / total if total > 0.0 else 0.0


def _build_entity_mapping(
    sku_info: Mapping[SkuId, ConsumptionSkuInfo],
    classified: Sequence[ClassifiedEvent],
    *,
    cart_store_key: StoreKey | None,
) -> tuple[dict[SkuId, tuple[SkuId, ...]], dict[SkuId, Dimension | None]]:
    """Map each target cart SKU to its strongly-linked inflow SKUs and shared Dimension.

    Pools across `item_id` ONLY when every linked SKU with observed inflows shares one
    non-NULL Dimension. Otherwise restricts strictly to same-SKU sale units.
    """
    seen_skus: set[SkuId] = set()
    for ce in classified:
        for ln in ce.event.lines:
            seen_skus.add(ln.sku_id)

    item_groups: dict[ItemId, list[SkuId]] = defaultdict(list)
    for sid in sorted(seen_skus):
        info = sku_info.get(sid)
        if info is not None and info.item_id is not None:
            item_groups[info.item_id].append(sid)

    entity_members: dict[SkuId, tuple[SkuId, ...]] = {}
    entity_dim: dict[SkuId, Dimension | None] = {}

    for sid in sorted(seen_skus):
        info = sku_info.get(sid)
        if cart_store_key is not None and info is not None and info.store_key != cart_store_key:
            continue
        if info is None or info.item_id is None or info.quantity is None:
            entity_members[sid] = (sid,)
            entity_dim[sid] = None
            continue
        siblings = item_groups.get(info.item_id, [sid])
        dims: set[Dimension] = set()
        all_sized = True
        for sib in siblings:
            s_info = sku_info.get(sib)
            if s_info is None or s_info.quantity is None:
                all_sized = False
                break
            dims.add(s_info.quantity.dimension)
        if all_sized and len(dims) == 1:
            entity_members[sid] = tuple(sorted(siblings))
            entity_dim[sid] = next(iter(dims))
        else:
            entity_members[sid] = (sid,)
            entity_dim[sid] = None

    return entity_members, entity_dim


def _daily_inflows(
    classified: Sequence[ClassifiedEvent],
    members: frozenset[SkuId],
    target_sku_id: SkuId,
    shared_dim: Dimension | None,
    sku_info: Mapping[SkuId, ConsumptionSkuInfo],
) -> tuple[list[tuple[date, float, bool]], dict[date, float], set[date]]:
    """Aggregate stock and rate inflows by date in target SKU sale-unit equivalents."""
    target_info = sku_info.get(target_sku_id)
    target_amt = (
        target_info.quantity.amount_milli
        if shared_dim is not None and target_info is not None and target_info.quantity is not None
        else None
    )

    qty_by_day: dict[date, float] = defaultdict(float)
    rate_qty_by_day: dict[date, float] = defaultdict(float)
    mid_by_day: dict[date, bool] = defaultdict(bool)
    main_has_day: dict[date, bool] = defaultdict(bool)
    bought_main_dates: set[date] = set()

    for ce in classified:
        if not ce.is_stock_inflow:
            continue
        ev_qty = 0.0
        for ln in ce.event.lines:
            if ln.sku_id not in members:
                continue
            if shared_dim is not None and target_amt is not None:
                l_info = sku_info.get(ln.sku_id)
                if l_info is None or l_info.quantity is None:
                    continue
                if l_info.quantity.dimension is not shared_dim:
                    continue
                ev_qty += l_info.quantity.for_units(ln.quantity_milli).amount_milli / target_amt
            else:
                ev_qty += ln.quantity_milli / 1000.0
        if ev_qty <= 0.0:
            continue
        d = ce.event.occurred_on
        qty_by_day[d] += ev_qty
        if ce.is_rate_inflow:
            rate_qty_by_day[d] += ev_qty
        if ce.is_cadence_main:
            main_has_day[d] = True
            bought_main_dates.add(d)
        elif ce.effective_kind in (PurchaseKind.RECEIPT, PurchaseKind.TOP_UP):
            mid_by_day[d] = True

    daily = [
        (d, qty_by_day[d], bool(mid_by_day.get(d, False) and not main_has_day.get(d, False)))
        for d in sorted(qty_by_day)
    ]
    return daily, dict(rate_qty_by_day), bought_main_dates


def _daily_inflows_from_indexed(
    classified: Sequence[ClassifiedEvent],
    sku_lines: Sequence[tuple[int, ConsumptionLine]],
    target_sku_id: SkuId,
    shared_dim: Dimension | None,
    sku_info: Mapping[SkuId, ConsumptionSkuInfo],
) -> tuple[list[tuple[date, float, bool]], dict[date, float], set[date]]:
    """Pre-indexed single-SKU equivalent of `_daily_inflows`."""
    if not sku_lines:
        return [], {}, set()
    target_info = sku_info.get(target_sku_id)
    target_amt = (
        target_info.quantity.amount_milli
        if shared_dim is not None and target_info is not None and target_info.quantity is not None
        else None
    )

    qty_by_day: dict[date, float] = defaultdict(float)
    rate_qty_by_day: dict[date, float] = defaultdict(float)
    mid_by_day: dict[date, bool] = defaultdict(bool)
    main_has_day: dict[date, bool] = defaultdict(bool)
    bought_main_dates: set[date] = set()

    pos = 0
    total = len(sku_lines)
    while pos < total:
        ev_idx = sku_lines[pos][0]
        ce = classified[ev_idx]
        ev_qty = 0.0
        while pos < total and sku_lines[pos][0] == ev_idx:
            ln = sku_lines[pos][1]
            pos += 1
            if shared_dim is not None and target_amt is not None:
                l_info = sku_info.get(ln.sku_id)
                if l_info is None or l_info.quantity is None:
                    continue
                if l_info.quantity.dimension is not shared_dim:
                    continue
                ev_qty += l_info.quantity.for_units(ln.quantity_milli).amount_milli / target_amt
            else:
                ev_qty += ln.quantity_milli / 1000.0
        if ev_qty <= 0.0:
            continue
        d = ce.event.occurred_on
        qty_by_day[d] += ev_qty
        if ce.is_rate_inflow:
            rate_qty_by_day[d] += ev_qty
        if ce.is_cadence_main:
            main_has_day[d] = True
            bought_main_dates.add(d)
        elif ce.effective_kind in (PurchaseKind.RECEIPT, PurchaseKind.TOP_UP):
            mid_by_day[d] = True

    daily = [
        (d, qty_by_day[d], bool(mid_by_day.get(d, False) and not main_has_day.get(d, False)))
        for d in sorted(qty_by_day)
    ]
    return daily, dict(rate_qty_by_day), bought_main_dates


@dataclass(frozen=True, slots=True)
class _M3EntityStats:
    raw_score: float
    r_hat: float
    q_rob: float
    g_med: float
    s_t: float
    dos_t: float
    c_t: float
    missed: int
    p_active: float
    p_cond: float
    p_stock: float
    p_due: float
    qty_units: int


def _compute_m3_entity_stats(
    daily: Sequence[tuple[date, float, bool]],
    rate_inflow_by_day: Mapping[date, float],
    bought_main_dates: set[date],
    main_dates: Sequence[date],
    calendar: PresenceCalendar,
    *,
    on: date,
    target_horizon: float,
    params: ConsumptionParams,
    refusal_signal: RefusalSignal | None,
    horizon_by_main_date: Mapping[date, float] | None = None,
) -> _M3EntityStats:
    """Compute M3 raw probability, rate, stock, and sizing stats for one entity."""
    n_ev = len(daily)
    quantities = [q for _, q, _ in daily]
    q_med = float(statistics.median(quantities))
    if n_ev >= 3:
        mad_q = float(statistics.median(abs(q - q_med) for q in quantities))
        q_cap = q_med + params.mad_clip_sigma * max(1.4826 * mad_q, 0.5)
        q_clipped = [min(q, q_cap) for q in quantities]
    else:
        q_clipped = list(quantities)

    q_recent = q_clipped[-params.qty_window :]
    m_q = len(q_recent)
    w_q = [0.5 ** ((m_q - 1 - i) / params.qty_halflife) for i in range(m_q)]
    q_rob = max(1.0, _weighted_median(q_recent, w_q))

    # Complete entity main-order intervals only for consumption rate r_hat (Spec 03 §3.4)
    # Special-event inflows feed virtual stock only, never r_hat.
    entity_main_dates = sorted(bought_main_dates)
    interval_rates: list[float] = []
    main_gaps: list[float] = []

    if len(entity_main_dates) >= 2:
        for idx in range(len(entity_main_dates) - 1):
            d_start = entity_main_dates[idx]
            d_end = entity_main_dates[idx + 1]
            g_k = calendar.home_days_backward(d_start, d_end)
            main_gaps.append(max(1.0, g_k))
            q_interval = sum(q for d, q in rate_inflow_by_day.items() if d_start <= d < d_end)
            interval_rates.append(q_interval / max(1.0, g_k))

    if interval_rates:
        r_med = float(statistics.median(interval_rates))
        if len(interval_rates) >= 3:
            mad_r = float(statistics.median(abs(r - r_med) for r in interval_rates))
            r_cap = r_med + params.mad_clip_sigma * max(1.4826 * mad_r, 0.05 * r_med)
            r_clipped = [min(r, r_cap) for r in interval_rates]
        else:
            r_clipped = list(interval_rates)
        r_recent = r_clipped[-params.rate_window :]
        m_r = len(r_recent)
        w_r = [0.5 ** ((m_r - 1 - k) / params.recency_halflife) for k in range(m_r)]
        r_hat = max(_EPS_RATE, _weighted_median(r_recent, w_r))
        g_recent = main_gaps[-params.rate_window :]
        g_med = float(statistics.median(g_recent)) if g_recent else max(target_horizon, 7.0)
    else:
        g_med = max(target_horizon, 7.0)
        r_hat = max(_EPS_RATE, q_rob / g_med)

    # Closed-loop virtual stock with reorder-confirmed stock anchoring (Spec 03 §3.5)
    s_cap = max(params.stock_cap_q_mult * q_rob, r_hat * params.stock_cap_days)
    t_pack = q_rob / max(r_hat, _EPS_RATE)

    stock = 0.0
    last_d: date | None = None
    last_main_inflow_d: date | None = None
    inflow_idx = 0

    def _apply_inflow(d: date, q: float, is_mid: bool) -> None:
        nonlocal stock, last_d, last_main_inflow_d
        if last_d is not None and d > last_d:
            stock = max(0.0, stock - r_hat * calendar.home_days_backward(last_d, d))
        if (
            not is_mid
            and last_main_inflow_d is not None
            and d > last_main_inflow_d
            and calendar.home_days_backward(last_main_inflow_d, d)
            >= params.reorder_anchor_cycle_frac * t_pack
        ):
            stock = min(stock, params.reorder_anchor_buffer_frac * q_rob)
        stock = min(stock + q, s_cap)
        last_d = d
        if not is_mid:
            last_main_inflow_d = d

    # Main-order-only opportunity accounting (Spec 03 §3.5 item 4)
    w_buy = 0.0
    w_opp = 0.0
    missed = 0
    first_d = daily[0][0]
    eligible_mains = [md for md in main_dates if md >= first_d]
    n_main_elig = len(eligible_mains)

    for j, md in enumerate(eligible_mains):
        while inflow_idx < n_ev and daily[inflow_idx][0] < md:
            d_i, q_i, is_mid_i = daily[inflow_idx]
            _apply_inflow(d_i, q_i, is_mid_i)
            inflow_idx += 1

        if last_d is not None and md > last_d:
            stock = max(0.0, stock - r_hat * calendar.home_days_backward(last_d, md))
            last_d = md

        if horizon_by_main_date is not None and md in horizon_by_main_date:
            h_j = horizon_by_main_date[md]
        else:
            prior_mains = [pm for pm in main_dates if pm < md]
            h_j = estimate_horizon_home_days(prior_mains, calendar, params=params)
        dos_j = stock / max(r_hat, _EPS_RATE)
        w_j = 0.5 ** ((n_main_elig - 1 - j) / params.recency_halflife)

        if md in bought_main_dates:
            w_buy += w_j
            w_opp += w_j
            missed = 0
        elif dos_j < params.stock_mid_ratio * h_j:
            w_opp += w_j
            missed += 1

        while inflow_idx < n_ev and daily[inflow_idx][0] == md:
            d_i, q_i, is_mid_i = daily[inflow_idx]
            _apply_inflow(d_i, q_i, is_mid_i)
            inflow_idx += 1

    # Absorb remaining inflows strictly before `on` (including receipts/top-ups after last main)
    while inflow_idx < n_ev:
        d_i, q_i, is_mid_i = daily[inflow_idx]
        _apply_inflow(d_i, q_i, is_mid_i)
        inflow_idx += 1

    # Advance virtual stock to target delivery date `on`
    if last_d is None:
        raise ValueError("daily inflows must be non-empty")
    s_t = max(0.0, stock - r_hat * calendar.home_days_backward(last_d, on))
    dos_t = s_t / max(r_hat, _EPS_RATE)
    c_t = dos_t / max(target_horizon, 1.0)
    tau_t = calendar.home_days_backward(daily[-1][0], on)

    # Stock depletion urgency p_stock (Spec 03 §3.6 item 1)
    z = _clamp(params.stock_slope * (c_t - params.stock_mid_ratio), -50.0, 50.0)
    p_stock = 1.0 / (1.0 + math.exp(z))

    # Weibull renewal blend p_due (Spec 03 §3.6 item 2)
    all_main_gaps: list[float] = []
    if len(entity_main_dates) >= 2:
        for idx in range(1, len(entity_main_dates)):
            g = calendar.home_days_backward(entity_main_dates[idx - 1], entity_main_dates[idx])
            if g > 0.5:
                all_main_gaps.append(g)

    if len(entity_main_dates) >= 3 and n_ev >= 3 and len(all_main_gaps) >= 2:
        recent_gaps = all_main_gaps[-10:]
        mu_g = float(statistics.median(recent_gaps))
        mean_g = statistics.mean(recent_gaps)
        cv_g = _clamp(statistics.pstdev(recent_gaps) / max(mean_g, 1.0), 0.2, 1.0)
        k_w = _clamp(cv_g**-1.086, 1.1, 3.5)
        eta_w = max(1.0, mu_g / math.gamma(1.0 + 1.0 / k_w))
        arg = max(0.0, tau_t + 0.5 * target_horizon) / eta_w
        f_weib = 1.0 - math.exp(-(arg**k_w))
        blended = params.weibull_stock_weight * p_stock + params.weibull_blend_weight * f_weib
        p_due = min(blended, p_stock) if c_t >= params.stock_veto_ratio else blended
    else:
        p_due = p_stock

    p_cond = (w_buy + params.prior_a) / (w_opp + params.prior_a + params.prior_b)
    p_active = math.exp(-params.miss_decay * max(0, missed - params.miss_grace))

    # Anti-double-counting refusal dampening BEFORE PAVA calibration (Spec 03 §8.3)
    if refusal_signal is not None:
        if missed >= 2:
            p_active = min(p_active, refusal_signal.keep_factor)
        else:
            p_active = p_active * refusal_signal.keep_factor

    raw_score = _clamp(p_cond * p_due * p_active, 0.0, 1.0)

    # Horizon-scaled quantity sizing with zero-demand guard (Spec 03 §3.8)
    d_net = max(0.0, r_hat * target_horizon - s_t)
    if d_net <= 0.0:
        qty_units = 0
    else:
        q_rate = max(1, math.floor(d_net + params.qty_round_bias))
        q_cap_h = max(1, round(q_rob * max(1.0, target_horizon / max(g_med, 1.0))))
        if target_horizon <= 1.25 * g_med and n_ev >= 3:
            q_cap_h = min(q_cap_h, max(1, round(q_rob)))
        qty_units = min(q_rate, q_cap_h)

    return _M3EntityStats(
        raw_score=raw_score,
        r_hat=r_hat,
        q_rob=q_rob,
        g_med=g_med,
        s_t=s_t,
        dos_t=dos_t,
        c_t=c_t,
        missed=missed,
        p_active=p_active,
        p_cond=p_cond,
        p_stock=p_stock,
        p_due=p_due,
        qty_units=qty_units,
    )


def _make_usage_rate(
    sku_info: Mapping[SkuId, ConsumptionSkuInfo],
    sku_id: SkuId,
    shared_dim: Dimension | None,
    r_hat: float,
    observations: int,
    confidence: float,
) -> UsageRate:
    units_milli = max(0, round(r_hat * 1000.0))
    info = sku_info.get(sku_id)
    if shared_dim is not None and info is not None and info.quantity is not None:
        milli_per_day = max(0, round(r_hat * info.quantity.amount_milli))
        return UsageRate(
            dimension=shared_dim,
            milli_per_home_day=milli_per_day,
            units_per_home_day_milli=units_milli,
            observations=observations,
            confidence=_clamp(confidence, 0.0, 1.0),
        )
    return UsageRate(
        dimension=None,
        milli_per_home_day=None,
        units_per_home_day_milli=units_milli,
        observations=observations,
        confidence=_clamp(confidence, 0.0, 1.0),
    )


def _reason_for_m3(
    calibrated_score: float,
    cover_ratio: float,
    missed: int,
    observations: int,
    params: ConsumptionParams,
) -> Reason:
    if observations < 2:
        return Reason("consumption.staple_cold_start_held")
    if missed > params.miss_grace and calibrated_score < params.theta_cold:
        return Reason("consumption.staple_abandoned_decayed")
    if cover_ratio >= params.stock_veto_ratio:
        return Reason("consumption.staple_stock_covered")
    return Reason("consumption.staple_due")


def _score_m3_raw_map(
    classified: Sequence[ClassifiedEvent],
    sku_info: Mapping[SkuId, ConsumptionSkuInfo],
    calendar: PresenceCalendar,
    *,
    on: date,
    target_horizon: float,
    params: ConsumptionParams,
    cart_store_key: StoreKey | None,
    refusal_signals: Mapping[SkuId, RefusalSignal] | None,
) -> dict[SkuId, StapleEstimate]:
    main_events = [ce for ce in classified if ce.is_cadence_main]
    main_dates = sorted({ce.event.occurred_on for ce in main_events})
    entity_members, entity_dim = _build_entity_mapping(
        sku_info, classified, cart_store_key=cart_store_key
    )

    inflow_lines_by_sku: dict[SkuId, list[tuple[int, ConsumptionLine]]] = defaultdict(list)
    for idx, ce in enumerate(classified):
        if not ce.is_stock_inflow:
            continue
        for ln in ce.event.lines:
            inflow_lines_by_sku[ln.sku_id].append((idx, ln))

    horizon_by_main_date = {
        md: estimate_horizon_home_days(main_dates[:idx_m], calendar, params=params)
        for idx_m, md in enumerate(main_dates)
    }

    out: dict[SkuId, StapleEstimate] = {}
    for sku_id in sorted(entity_members):
        members = frozenset(entity_members[sku_id])
        shared_dim = entity_dim[sku_id]
        if len(members) == 1:
            daily, rate_inflow_by_day, bought_main_dates = _daily_inflows_from_indexed(
                classified,
                inflow_lines_by_sku.get(sku_id, ()),
                sku_id,
                shared_dim,
                sku_info,
            )
        else:
            rel_indices = sorted(
                {ev_idx for m in members for ev_idx, _ in inflow_lines_by_sku.get(m, ())}
            )
            daily, rate_inflow_by_day, bought_main_dates = _daily_inflows(
                [classified[i] for i in rel_indices],
                members,
                sku_id,
                shared_dim,
                sku_info,
            )
        if not daily:
            continue

        signal = refusal_signals.get(sku_id) if refusal_signals is not None else None
        stats = _compute_m3_entity_stats(
            daily,
            rate_inflow_by_day,
            bought_main_dates,
            main_dates,
            calendar,
            on=on,
            target_horizon=target_horizon,
            params=params,
            refusal_signal=signal,
            horizon_by_main_date=horizon_by_main_date,
        )
        confidence = 1.0 - math.exp(-len(daily) / 4.0)
        usage = _make_usage_rate(sku_info, sku_id, shared_dim, stats.r_hat, len(daily), confidence)
        reason = _reason_for_m3(stats.raw_score, stats.c_t, stats.missed, len(daily), params)
        out[sku_id] = StapleEstimate(
            sku_id=sku_id,
            raw_score=stats.raw_score,
            calibrated_score=stats.raw_score,
            recommended_quantity_milli=stats.qty_units * 1000,
            usage_rate=usage,
            days_of_supply=stats.dos_t,
            cover_ratio=stats.c_t,
            missed_due_cycles=stats.missed,
            p_active=stats.p_active,
            p_cond=stats.p_cond,
            p_stock=stats.p_stock,
            p_due=stats.p_due,
            robust_quantity=stats.q_rob,
            median_gap_days=stats.g_med,
            virtual_stock=stats.s_t,
            reason=reason,
        )
    return out


def score_m3_raw(
    events: Sequence[ConsumptionEvent],
    sku_info: Mapping[SkuId, ConsumptionSkuInfo],
    calendar: PresenceCalendar,
    *,
    on: date,
    target_horizon: float | None = None,
    params: ConsumptionParams | None = None,
    cart_store_key: StoreKey | None = None,
    refusal_signals: Mapping[SkuId, RefusalSignal] | None = None,
) -> dict[SkuId, StapleEstimate]:
    """Compute uncalibrated M3 raw staple scores strictly from events occurred_on < on."""
    cfg = params if params is not None else ConsumptionParams(model="m3_cal")
    classified = classify_purchases(events, on=on, params=cfg, cart_store_key=cart_store_key)
    main_dates = sorted({ce.event.occurred_on for ce in classified if ce.is_cadence_main})
    horizon = (
        target_horizon
        if target_horizon is not None
        else estimate_horizon_home_days(main_dates, calendar, params=cfg)
    )
    return _score_m3_raw_map(
        classified,
        sku_info,
        calendar,
        on=on,
        target_horizon=horizon,
        params=cfg,
        cart_store_key=cart_store_key,
        refusal_signals=refusal_signals,
    )


def _m0_calibrate(
    main_baskets: Sequence[frozenset[SkuId]],
    *,
    window: int,
    cal_orders: int,
    prior_weight: float,
) -> dict[int, float]:
    recent = list(main_baskets[-(cal_orders + window) :])
    hits: dict[int, int] = defaultdict(int)
    seen: dict[int, int] = defaultdict(int)
    for idx in range(window, len(recent)):
        counts: dict[SkuId, int] = defaultdict(int)
        for basket in recent[idx - window : idx]:
            for sku_id in basket:
                counts[sku_id] += 1
        target_basket = recent[idx]
        for sku_id, k in counts.items():
            seen[k] += 1
            if sku_id in target_basket:
                hits[k] += 1
    return {
        k: (hits[k] + prior_weight * (k / window)) / (seen[k] + prior_weight)
        for k in range(window + 1)
    }


def score_m0(
    events: Sequence[ConsumptionEvent],
    sku_info: Mapping[SkuId, ConsumptionSkuInfo],
    calendar: PresenceCalendar,
    *,
    on: date,
    target_horizon: float | None = None,
    params: ConsumptionParams | None = None,
    cart_store_key: StoreKey | None = None,
    refusal_signals: Mapping[SkuId, RefusalSignal] | None = None,
) -> dict[SkuId, StapleEstimate]:
    """Causal zero-leak port of v1 fixed-window M0 staple estimator (Spec 03 §1.3)."""
    cfg = params if params is not None else ConsumptionParams(model="m0")
    classified = classify_purchases(events, on=on, params=cfg, cart_store_key=cart_store_key)
    main_events = [ce for ce in classified if ce.is_cadence_main]
    if not main_events:
        return {}

    main_dates_all = sorted({ce.event.occurred_on for ce in main_events})
    horizon = (
        target_horizon
        if target_horizon is not None
        else estimate_horizon_home_days(main_dates_all, calendar, params=cfg)
    )
    coverage_weeks = max(horizon / 7.0, 1e-4)
    cap_scale = max(1.0, coverage_weeks)

    # Group main-order baskets by date (sorted)
    baskets_by_date: dict[date, set[SkuId]] = defaultdict(set)
    for ce in main_events:
        for ln in ce.event.lines:
            info = sku_info.get(ln.sku_id)
            if cart_store_key is not None and info is not None and info.store_key != cart_store_key:
                continue
            baskets_by_date[ce.event.occurred_on].add(ln.sku_id)

    ordered_baskets = [frozenset(baskets_by_date[d]) for d in sorted(baskets_by_date)]
    cal_table = _m0_calibrate(
        ordered_baskets,
        window=cfg.m0_window_orders,
        cal_orders=cfg.m0_cal_orders,
        prior_weight=cfg.m0_cal_prior_weight,
    )

    window_dates = main_dates_all[-cfg.m0_window_orders :]
    window_date_set = set(window_dates)
    total_orders = len(window_dates)
    position_of = {d: i for i, d in enumerate(window_dates)}
    # Home-days, so a vacation inside the window does not read as lower usage.
    span_weeks = max(calendar.home_days_backward(window_dates[0], window_dates[-1]) / 7.0, 1.0)

    by_sku_day: dict[SkuId, dict[date, float]] = defaultdict(lambda: defaultdict(float))
    for ce in main_events:
        if ce.event.occurred_on not in window_date_set:
            continue
        for ln in ce.event.lines:
            info = sku_info.get(ln.sku_id)
            if cart_store_key is not None and info is not None and info.store_key != cart_store_key:
                continue
            by_sku_day[ln.sku_id][ce.event.occurred_on] += ln.quantity_milli / 1000.0

    # Also track last purchase date across ALL historical main orders for usage rate info
    out: dict[SkuId, StapleEstimate] = {}
    for sku_id in sorted(by_sku_day):
        day_map = by_sku_day[sku_id]
        dates = sorted(day_map)
        quantities = [day_map[d] for d in dates]
        gaps = [calendar.home_days_backward(a, b) for a, b in itertools.pairwise(dates)]
        median_gap = float(statistics.median(gaps)) if gaps else None
        cv = 0.0
        if len(gaps) > 1:
            mean_gap = statistics.mean(gaps)
            if mean_gap > 0.0:
                cv = statistics.pstdev(gaps) / mean_gap

        units_per_week = sum(quantities) / span_weeks
        typical = _ewma(quantities, cfg.m0_ewma_halflife)
        recent_low = min(quantities[-cfg.m0_recent_low_purchases :])
        recency = statistics.mean((position_of[d] + 1) / total_orders for d in dates)
        order_rate = len(dates) / total_orders

        elapsed = calendar.home_days_backward(dates[-1], on)
        due = min(elapsed / median_gap, cfg.m0_max_due) if median_gap and median_gap > 0 else 1.0
        raw_score = order_rate * due * (0.55 + 0.45 * recency)

        bought_in = min(cfg.m0_window_orders, max(0, round(order_rate * cfg.m0_window_orders)))
        cal_prob = _clamp(cal_table.get(bought_in, 0.0), 0.0, 1.0)
        if refusal_signals is not None and sku_id in refusal_signals:
            cal_prob = _clamp(cal_prob * refusal_signals[sku_id].keep_factor, 0.0, 1.0)

        weeks = coverage_weeks
        if median_gap is not None and median_gap > 10.0:
            weeks = max(coverage_weeks, median_gap / 7.0)
        qty_raw = max(1, round(units_per_week * weeks))
        if cap_scale == 1.0:
            typical_cap = max(1, round(typical * 2.0))
            recent_cap = max(1, round(recent_low))
        else:
            typical_cap = max(1, round(typical * 2.0 * cap_scale))
            recent_cap = max(1, round(recent_low * cap_scale))
        qty_units = min(qty_raw, typical_cap, recent_cap)

        r_hat = max(_EPS_RATE, units_per_week / 7.0)
        regularity = 1.0 / (1.0 + cv)
        evidence = 1.0 - math.exp(-len(dates) / 4.0)
        confidence = _clamp(regularity * evidence, 0.0, 1.0)
        info = sku_info.get(sku_id)
        shared_dim = (
            info.quantity.dimension if info is not None and info.quantity is not None else None
        )
        usage = _make_usage_rate(sku_info, sku_id, shared_dim, r_hat, len(dates), confidence)
        reason = (
            Reason("consumption.staple_cold_start_held")
            if len(dates) < 2
            else Reason("consumption.staple_due")
        )
        out[sku_id] = StapleEstimate(
            sku_id=sku_id,
            raw_score=_clamp(raw_score, 0.0, 1.0),
            calibrated_score=cal_prob,
            recommended_quantity_milli=qty_units * 1000,
            usage_rate=usage,
            days_of_supply=0.0,
            cover_ratio=0.0,
            missed_due_cycles=0,
            p_active=1.0,
            p_cond=order_rate,
            p_stock=min(1.0, due / cfg.m0_max_due),
            p_due=min(1.0, due / cfg.m0_max_due),
            robust_quantity=typical,
            median_gap_days=median_gap if median_gap is not None else max(horizon, 7.0),
            virtual_stock=0.0,
            reason=reason,
        )
    return out


def _build_walk_forward_cal_history(
    classified: Sequence[ClassifiedEvent],
    sku_info: Mapping[SkuId, ConsumptionSkuInfo],
    calendar: PresenceCalendar,
    *,
    params: ConsumptionParams,
    cart_store_key: StoreKey | None,
    decision_instant: datetime | None = None,
) -> list[CalibrationPair]:
    """Compute strictly causal calibration pairs for past main orders on the fly."""
    main_events = [ce for ce in classified if ce.is_cadence_main]
    if decision_instant is not None:
        main_events = [
            ce
            for ce in main_events
            if ce.event.settled_at is not None and ce.event.settled_at < decision_instant
        ]
    main_dates = sorted({ce.event.occurred_on for ce in main_events})
    if len(main_dates) < 2:
        return []

    target_dates = main_dates[-params.cal_window_orders :]
    raw_events = [ce.event for ce in classified]
    pairs: list[CalibrationPair] = []

    for d_k in target_dates:
        prior_events = [ev for ev in raw_events if ev.occurred_on < d_k]
        if not prior_events:
            continue
        actual_skus: set[SkuId] = set()
        day_settled: list[datetime] = []
        for ce in main_events:
            if ce.event.occurred_on == d_k:
                if ce.event.settled_at is not None:
                    day_settled.append(ce.event.settled_at)
                for ln in ce.event.lines:
                    actual_skus.add(ln.sku_id)
        settled_ts = max(day_settled) if day_settled else None
        raw_map = score_m3_raw(
            prior_events,
            sku_info,
            calendar,
            on=d_k,
            params=params,
            cart_store_key=cart_store_key,
        )
        pairs.extend(
            CalibrationPair(
                order_date=d_k,
                raw_score=est.raw_score,
                bought=sku_id in actual_skus,
                settled_at=settled_ts,
            )
            for sku_id, est in sorted(raw_map.items())
        )
    return pairs


def estimate_staples(
    events: Sequence[ConsumptionEvent],
    sku_info: Mapping[SkuId, ConsumptionSkuInfo],
    calendar: PresenceCalendar,
    *,
    on: date,
    target_horizon: float | None = None,
    params: ConsumptionParams | None = None,
    cart_store_key: StoreKey | None = None,
    calibration_history: Sequence[CalibrationPair] | None = None,
    decision_instant: datetime | None = None,
    refusal_signals: Mapping[SkuId, RefusalSignal] | None = None,
) -> tuple[StapleEstimate, ...]:
    """Compute ranked staple estimates using M0 (default) or opt-in M3-cal."""
    cfg = params if params is not None else ConsumptionParams()
    if cfg.model == "m0":
        raw_estimates = score_m0(
            events,
            sku_info,
            calendar,
            on=on,
            target_horizon=target_horizon,
            params=cfg,
            cart_store_key=cart_store_key,
            refusal_signals=refusal_signals,
        )
        estimates = list(raw_estimates.values())
    else:
        classified = classify_purchases(events, on=on, params=cfg, cart_store_key=cart_store_key)
        main_dates = sorted({ce.event.occurred_on for ce in classified if ce.is_cadence_main})
        horizon = (
            target_horizon
            if target_horizon is not None
            else estimate_horizon_home_days(main_dates, calendar, params=cfg)
        )
        raw_map = _score_m3_raw_map(
            classified,
            sku_info,
            calendar,
            on=on,
            target_horizon=horizon,
            params=cfg,
            cart_store_key=cart_store_key,
            refusal_signals=refusal_signals,
        )
        calibrator = CausalPAVACalibrator(cfg)
        history = (
            list(calibration_history)
            if calibration_history is not None
            else _build_walk_forward_cal_history(
                classified,
                sku_info,
                calendar,
                params=cfg,
                cart_store_key=cart_store_key,
                decision_instant=decision_instant,
            )
        )
        curve = calibrator.fit_curve(history, on=on, decision_instant=decision_instant)
        estimates = []
        for _sku_id, est in sorted(raw_map.items()):
            cal_score = calibrator.calibrate_score(est.raw_score, curve)
            reason = _reason_for_m3(
                cal_score,
                est.cover_ratio,
                est.missed_due_cycles,
                est.usage_rate.observations,
                cfg,
            )
            estimates.append(
                StapleEstimate(
                    sku_id=est.sku_id,
                    raw_score=est.raw_score,
                    calibrated_score=cal_score,
                    recommended_quantity_milli=est.recommended_quantity_milli,
                    usage_rate=est.usage_rate,
                    days_of_supply=est.days_of_supply,
                    cover_ratio=est.cover_ratio,
                    missed_due_cycles=est.missed_due_cycles,
                    p_active=est.p_active,
                    p_cond=est.p_cond,
                    p_stock=est.p_stock,
                    p_due=est.p_due,
                    robust_quantity=est.robust_quantity,
                    median_gap_days=est.median_gap_days,
                    virtual_stock=est.virtual_stock,
                    reason=reason,
                )
            )

    estimates.sort(key=lambda e: (-e.calibrated_score, -e.raw_score, e.sku_id))
    return tuple(estimates)


def compute_member_shares(
    events: Sequence[ConsumptionEvent],
    member_sku_ids: Sequence[SkuId],
    *,
    on: date,
    params: ConsumptionParams | None = None,
    cart_store_key: StoreKey | None = None,
    window_orders: int = 8,
) -> dict[SkuId, float]:
    """Sum recent main-order units bought per member SKU strictly before `on`."""
    if not member_sku_ids:
        return {}
    cfg = params if params is not None else ConsumptionParams()
    classified = classify_purchases(events, on=on, params=cfg, cart_store_key=cart_store_key)
    main_events = [ce for ce in classified if ce.is_cadence_main]
    main_dates = sorted({ce.event.occurred_on for ce in main_events})
    if not main_dates:
        return {}
    cutoff_dates = set(main_dates[-window_orders:])
    members = set(member_sku_ids)
    totals: dict[SkuId, float] = defaultdict(float)
    for ce in main_events:
        if ce.event.occurred_on not in cutoff_dates:
            continue
        for ln in ce.event.lines:
            if ln.sku_id in members:
                totals[ln.sku_id] += ln.quantity_milli / 1000.0
    return dict(sorted(totals.items()))
