# SPDX-License-Identifier: Apache-2.0

"""Frozen non-gameable KPI formulas and canonical JSON digest (Spec 03 §9.3, §9.5)."""

import hashlib
import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Literal

from skafferi.composer import BudgetStatus
from skafferi.consumption import ConsumptionModel, ReceiptMode
from skafferi.identity.ids import SkuId
from skafferi.replay.ports import HistoryMode

ReplayMode = Literal["staple_only", "oracle_dinner", "chronological_learning"]


def _r6(value: float) -> float:
    return round(value, 6)


@dataclass(frozen=True, slots=True)
class OrderReplayOutcome:
    """Single evaluated main-order result."""

    order_index: int
    external_ref: str
    order_date: date
    predicted_lines: int
    actual_lines: int
    tp_exact: int
    swapped: int
    fp: int
    proposed_spend_minor: int
    unwanted_spend_minor: int
    overbuy_units: float
    qty_abs_errors: tuple[float, ...]
    unresolved_ingredients: int
    budget_status: BudgetStatus
    budget_violation: bool
    locked_dinners_total: int
    locked_dinners_kept: int
    predicted_skus: tuple[SkuId, ...]
    fp_skus: tuple[SkuId, ...]
    tp_skus: tuple[SkuId, ...]
    calibration_pairs: tuple[tuple[float, bool], ...] = ()


@dataclass(frozen=True, slots=True)
class ReplayReport:
    """Complete reproducible replay report over evaluated main orders."""

    mode: ReplayMode
    model: ConsumptionModel
    receipt_mode: ReceiptMode
    history_mode: HistoryMode
    currency: str
    evaluated_orders: int
    total_predicted_lines: int
    total_tp_exact: int
    total_swapped: int
    total_fp: int
    total_actual_lines: int
    precision_lines: float
    exact_sku_recall: float
    equivalent_fulfillment: float
    unwanted_spend_minor: int
    proposed_spend_minor: int
    unwanted_spend_per_order_minor: float
    unwanted_spend_pct: float
    overbuy_units_per_order: float
    tp_qty_mae: float
    unresolved_ingredients: int
    brier_score: float | None
    ece_ge_050: float | None
    budget_violations: int
    infeasible_orders: int
    dinners_kept_pct: float
    orders_1_to_5_fp_per_order: float
    otsu_threshold_minor: int | None
    outcomes: tuple[OrderReplayOutcome, ...]

    def to_canonical_dict(self) -> dict[str, object]:
        return {
            "mode": self.mode,
            "model": self.model,
            "receipt_mode": self.receipt_mode,
            "history_mode": self.history_mode,
            "currency": self.currency,
            "evaluated_orders": self.evaluated_orders,
            "total_predicted_lines": self.total_predicted_lines,
            "total_tp_exact": self.total_tp_exact,
            "total_swapped": self.total_swapped,
            "total_fp": self.total_fp,
            "total_actual_lines": self.total_actual_lines,
            "precision_lines": _r6(self.precision_lines),
            "exact_sku_recall": _r6(self.exact_sku_recall),
            "equivalent_fulfillment": _r6(self.equivalent_fulfillment),
            "unwanted_spend_minor": self.unwanted_spend_minor,
            "proposed_spend_minor": self.proposed_spend_minor,
            "unwanted_spend_per_order_minor": _r6(self.unwanted_spend_per_order_minor),
            "unwanted_spend_pct": _r6(self.unwanted_spend_pct),
            "overbuy_units_per_order": _r6(self.overbuy_units_per_order),
            "tp_qty_mae": _r6(self.tp_qty_mae),
            "unresolved_ingredients": self.unresolved_ingredients,
            "brier_score": None if self.brier_score is None else _r6(self.brier_score),
            "ece_ge_050": None if self.ece_ge_050 is None else _r6(self.ece_ge_050),
            "budget_violations": self.budget_violations,
            "infeasible_orders": self.infeasible_orders,
            "dinners_kept_pct": _r6(self.dinners_kept_pct),
            "orders_1_to_5_fp_per_order": _r6(self.orders_1_to_5_fp_per_order),
            "otsu_threshold_minor": self.otsu_threshold_minor,
            "outcomes": [
                {
                    "order_index": o.order_index,
                    "external_ref": o.external_ref,
                    "order_date": o.order_date.isoformat(),
                    "predicted_lines": o.predicted_lines,
                    "actual_lines": o.actual_lines,
                    "tp_exact": o.tp_exact,
                    "swapped": o.swapped,
                    "fp": o.fp,
                    "proposed_spend_minor": o.proposed_spend_minor,
                    "unwanted_spend_minor": o.unwanted_spend_minor,
                    "overbuy_units": _r6(o.overbuy_units),
                    "unresolved_ingredients": o.unresolved_ingredients,
                    "budget_status": o.budget_status,
                    "budget_violation": o.budget_violation,
                    "locked_dinners_total": o.locked_dinners_total,
                    "locked_dinners_kept": o.locked_dinners_kept,
                    "predicted_skus": [int(s) for s in o.predicted_skus],
                    "fp_skus": [int(s) for s in o.fp_skus],
                    "tp_skus": [int(s) for s in o.tp_skus],
                }
                for o in self.outcomes
            ],
        }

    def to_canonical_json(self) -> str:
        return json.dumps(
            self.to_canonical_dict(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )

    def digest(self) -> str:
        return hashlib.sha256(self.to_canonical_json().encode("utf-8")).hexdigest()


def _calibration_diagnostics(
    pairs: Sequence[tuple[float, bool]],
    *,
    n_bins: int = 10,
) -> tuple[float | None, float | None]:
    if not pairs:
        return None, None
    brier = sum((p - (1.0 if y else 0.0)) ** 2 for p, y in pairs) / len(pairs)

    high_pairs = [(p, y) for p, y in pairs if p >= 0.50]
    if not high_pairs:
        return brier, 0.0
    bin_counts = [0] * n_bins
    bin_p_sum = [0.0] * n_bins
    bin_y_sum = [0.0] * n_bins
    for p, y in high_pairs:
        idx = min(n_bins - 1, max(0, math.floor(((p - 0.50) / 0.50) * n_bins)))
        bin_counts[idx] += 1
        bin_p_sum[idx] += p
        bin_y_sum[idx] += 1.0 if y else 0.0
    total_high = len(high_pairs)
    ece = 0.0
    for idx in range(n_bins):
        if bin_counts[idx] == 0:
            continue
        avg_p = bin_p_sum[idx] / bin_counts[idx]
        avg_y = bin_y_sum[idx] / bin_counts[idx]
        ece += (bin_counts[idx] / total_high) * abs(avg_p - avg_y)
    return brier, ece


def aggregate_report(
    outcomes: Sequence[OrderReplayOutcome],
    *,
    mode: ReplayMode,
    model: ConsumptionModel,
    receipt_mode: ReceiptMode,
    history_mode: HistoryMode,
    currency: str,
    otsu_threshold_minor: int | None,
) -> ReplayReport:
    """Aggregate per-order outcomes into frozen ReplayReport KPIs."""
    n = len(outcomes)
    tot_pred = sum(o.predicted_lines for o in outcomes)
    tot_tp = sum(o.tp_exact for o in outcomes)
    tot_swap = sum(o.swapped for o in outcomes)
    tot_fp = sum(o.fp for o in outcomes)
    tot_act = sum(o.actual_lines for o in outcomes)
    tot_unw = sum(o.unwanted_spend_minor for o in outcomes)
    tot_prop_spend = sum(o.proposed_spend_minor for o in outcomes)
    tot_overbuy = sum(o.overbuy_units for o in outcomes)
    tot_unres = sum(o.unresolved_ingredients for o in outcomes)

    all_qty_errs = [err for o in outcomes for err in o.qty_abs_errors]
    tp_qty_mae = (sum(all_qty_errs) / len(all_qty_errs)) if all_qty_errs else 0.0
    precision_lines = (tot_tp / tot_pred) if tot_pred > 0 else 1.0
    exact_recall = (tot_tp / tot_act) if tot_act > 0 else 0.0
    equiv_recall = ((tot_tp + tot_swap) / tot_act) if tot_act > 0 else 0.0
    unw_pct = (tot_unw / tot_prop_spend) if tot_prop_spend > 0 else 0.0
    unw_per_ord = (tot_unw / n) if n > 0 else 0.0
    overbuy_per_ord = (tot_overbuy / n) if n > 0 else 0.0

    cal_pairs = [pair for o in outcomes if o.order_index >= 6 for pair in o.calibration_pairs]
    brier, ece = _calibration_diagnostics(cal_pairs)

    budget_violations = sum(1 for o in outcomes if o.budget_violation)
    infeasible = sum(
        1
        for o in outcomes
        if o.budget_status
        in ("infeasible_hard_ceiling_human_only", "infeasible_hard_ceiling_locked_meals")
    )
    din_total = sum(o.locked_dinners_total for o in outcomes)
    din_kept = sum(o.locked_dinners_kept for o in outcomes)
    din_pct = (100.0 * din_kept / din_total) if din_total > 0 else 100.0

    early = [o for o in outcomes if 1 <= o.order_index <= 5]
    early_fp_per_ord = (sum(o.fp for o in early) / len(early)) if early else 0.0

    return ReplayReport(
        mode=mode,
        model=model,
        receipt_mode=receipt_mode,
        history_mode=history_mode,
        currency=currency,
        evaluated_orders=n,
        total_predicted_lines=tot_pred,
        total_tp_exact=tot_tp,
        total_swapped=tot_swap,
        total_fp=tot_fp,
        total_actual_lines=tot_act,
        precision_lines=precision_lines,
        exact_sku_recall=exact_recall,
        equivalent_fulfillment=equiv_recall,
        unwanted_spend_minor=tot_unw,
        proposed_spend_minor=tot_prop_spend,
        unwanted_spend_per_order_minor=unw_per_ord,
        unwanted_spend_pct=unw_pct,
        overbuy_units_per_order=overbuy_per_ord,
        tp_qty_mae=tp_qty_mae,
        unresolved_ingredients=tot_unres,
        brier_score=brier,
        ece_ge_050=ece,
        budget_violations=budget_violations,
        infeasible_orders=infeasible,
        dinners_kept_pct=din_pct,
        orders_1_to_5_fp_per_order=early_fp_per_ord,
        otsu_threshold_minor=otsu_threshold_minor,
        outcomes=tuple(outcomes),
    )
