# SPDX-License-Identifier: Apache-2.0

"""Read-only aggregate 5-year diagnostic over a v1 oida.db (Spec 03 §10.1).

Strictly opens the source v1 database read-only, stages a temporary v2 conversion
in an ephemeral directory (deleted on exit), runs zero-leak replay across M0 and
M3-cal plus sensitivity sweeps over the 11 [AWAITING 5Y DIAGNOSTIC] parameters,
and emits strictly PII-free aggregate JSON (zero names, refs, dates, or addresses).
"""

import argparse
import json
import statistics
import sys
import tempfile
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from skafferi.clock import FixedClock, format_utc
from skafferi.config.home import Home
from skafferi.consumption import ConsumptionParams, compute_otsu_threshold
from skafferi.identity.allergens import SkuSafetyProfile, TrustedSkuGrant
from skafferi.identity.household import HouseholdRule
from skafferi.identity.ids import HouseholdId, SkuId, StoreKey
from skafferi.identity.purchases import PurchaseKind
from skafferi.inventory import ProductPolicy, SubstitutionRule
from skafferi.meals import RecipeRecord, RecurringMealRecord
from skafferi.presence import MemberPresence, PresenceSlotRecord
from skafferi.replay import (
    HistoryMode,
    OfferAsOf,
    PurchaseSnapshot,
    ReplayConfig,
    ReplaySkuSnapshot,
    run_replay,
)
from skafferi.store import (
    ImportOptions,
    ReplayHistoryView,
    import_v1_database,
    open_database,
)


class _CachedReadOnlyHistoryView:
    """Memoizing wrapper around ReplayHistoryView for immutable mode='ro' sweeps."""

    def __init__(self, inner: ReplayHistoryView) -> None:
        self._inner = inner
        self._history_mode: dict[HouseholdId, HistoryMode] = {}
        self._catalog: Mapping[SkuId, ReplaySkuSnapshot] | None = None
        self._recipes: dict[HouseholdId, Mapping[str, RecipeRecord]] = {}
        self._targets: dict[tuple[HouseholdId, StoreKey | None], tuple[PurchaseSnapshot, ...]] = {}
        self._purchases_before: dict[
            tuple[HouseholdId, date, str | None], tuple[PurchaseSnapshot, ...]
        ] = {}
        self._offers: dict[
            tuple[tuple[SkuId, ...], date, str | None, str], Mapping[SkuId, OfferAsOf]
        ] = {}
        self._settings: dict[tuple[HouseholdId, str], Mapping[str, object]] = {}
        self._members: dict[tuple[HouseholdId, str], tuple[MemberPresence, ...]] = {}
        self._rules: dict[tuple[HouseholdId, str], tuple[HouseholdRule, ...]] = {}
        self._policies: dict[tuple[HouseholdId, str], tuple[ProductPolicy, ...]] = {}
        self._subs: dict[tuple[HouseholdId, str], tuple[SubstitutionRule, ...]] = {}
        self._trusted: dict[tuple[HouseholdId, str], tuple[TrustedSkuGrant, ...]] = {}
        self._presence: dict[
            tuple[HouseholdId, date, date, str], tuple[PresenceSlotRecord, ...]
        ] = {}
        self._recurring: dict[tuple[HouseholdId, str], tuple[RecurringMealRecord, ...]] = {}
        self._oracle: dict[int, tuple[RecipeRecord, ...]] = {}
        self._safety: dict[
            tuple[HouseholdId, tuple[SkuId, ...], str], Mapping[SkuId, SkuSafetyProfile]
        ] = {}

    def history_mode(self, household_id: HouseholdId) -> HistoryMode:
        if household_id not in self._history_mode:
            self._history_mode[household_id] = self._inner.history_mode(household_id)
        return self._history_mode[household_id]

    def catalog(self) -> Mapping[SkuId, ReplaySkuSnapshot]:
        if self._catalog is None:
            self._catalog = self._inner.catalog()
        return self._catalog

    def recipes(self, household_id: HouseholdId) -> Mapping[str, RecipeRecord]:
        if household_id not in self._recipes:
            self._recipes[household_id] = self._inner.recipes(household_id)
        return self._recipes[household_id]

    def target_orders(
        self, household_id: HouseholdId, *, store_key: StoreKey | None = None
    ) -> tuple[PurchaseSnapshot, ...]:
        key = (household_id, store_key)
        if key not in self._targets:
            self._targets[key] = self._inner.target_orders(household_id, store_key=store_key)
        return self._targets[key]

    def purchases_before(
        self,
        household_id: HouseholdId,
        cutoff_on: date,
        *,
        decision_instant: datetime | None = None,
    ) -> tuple[PurchaseSnapshot, ...]:
        key = (
            household_id,
            cutoff_on,
            None if decision_instant is None else format_utc(decision_instant),
        )
        if key not in self._purchases_before:
            self._purchases_before[key] = self._inner.purchases_before(
                household_id, cutoff_on, decision_instant=decision_instant
            )
        return self._purchases_before[key]

    def offers_as_of(
        self,
        sku_ids: Sequence[SkuId],
        cutoff_on: date,
        *,
        decision_instant: datetime | None = None,
        location_ref: str = "",
    ) -> Mapping[SkuId, OfferAsOf]:
        key = (
            tuple(sku_ids),
            cutoff_on,
            None if decision_instant is None else format_utc(decision_instant),
            location_ref,
        )
        if key not in self._offers:
            self._offers[key] = self._inner.offers_as_of(
                sku_ids,
                cutoff_on,
                decision_instant=decision_instant,
                location_ref=location_ref,
            )
        return self._offers[key]

    def settings_as_of(
        self, household_id: HouseholdId, cutoff_at: datetime
    ) -> Mapping[str, object]:
        key = (household_id, format_utc(cutoff_at))
        if key not in self._settings:
            self._settings[key] = self._inner.settings_as_of(household_id, cutoff_at)
        return self._settings[key]

    def members_as_of(
        self, household_id: HouseholdId, cutoff_at: datetime
    ) -> tuple[MemberPresence, ...]:
        key = (household_id, format_utc(cutoff_at))
        if key not in self._members:
            self._members[key] = self._inner.members_as_of(household_id, cutoff_at)
        return self._members[key]

    def rules_as_of(
        self, household_id: HouseholdId, cutoff_at: datetime
    ) -> tuple[HouseholdRule, ...]:
        key = (household_id, format_utc(cutoff_at))
        if key not in self._rules:
            self._rules[key] = self._inner.rules_as_of(household_id, cutoff_at)
        return self._rules[key]

    def policies_as_of(
        self, household_id: HouseholdId, cutoff_at: datetime
    ) -> tuple[ProductPolicy, ...]:
        key = (household_id, format_utc(cutoff_at))
        if key not in self._policies:
            self._policies[key] = self._inner.policies_as_of(household_id, cutoff_at)
        return self._policies[key]

    def substitutions_as_of(
        self, household_id: HouseholdId, cutoff_at: datetime
    ) -> tuple[SubstitutionRule, ...]:
        key = (household_id, format_utc(cutoff_at))
        if key not in self._subs:
            self._subs[key] = self._inner.substitutions_as_of(household_id, cutoff_at)
        return self._subs[key]

    def trusted_skus_as_of(
        self, household_id: HouseholdId, cutoff_at: datetime
    ) -> tuple[TrustedSkuGrant, ...]:
        key = (household_id, format_utc(cutoff_at))
        if key not in self._trusted:
            self._trusted[key] = self._inner.trusted_skus_as_of(household_id, cutoff_at)
        return self._trusted[key]

    def presence_as_of(
        self,
        household_id: HouseholdId,
        start_on: date,
        end_on: date,
        cutoff_at: datetime,
    ) -> tuple[PresenceSlotRecord, ...]:
        key = (household_id, start_on, end_on, format_utc(cutoff_at))
        if key not in self._presence:
            self._presence[key] = self._inner.presence_as_of(
                household_id, start_on, end_on, cutoff_at
            )
        return self._presence[key]

    def recurring_meals_as_of(
        self, household_id: HouseholdId, cutoff_at: datetime
    ) -> tuple[RecurringMealRecord, ...]:
        key = (household_id, format_utc(cutoff_at))
        if key not in self._recurring:
            self._recurring[key] = self._inner.recurring_meals_as_of(household_id, cutoff_at)
        return self._recurring[key]

    def oracle_recipes_for(self, purchase_id: int) -> tuple[RecipeRecord, ...]:
        if purchase_id not in self._oracle:
            self._oracle[purchase_id] = self._inner.oracle_recipes_for(purchase_id)
        return self._oracle[purchase_id]

    def safety_profiles_as_of(
        self,
        household_id: HouseholdId,
        sku_ids: Sequence[SkuId],
        cutoff_at: datetime,
    ) -> Mapping[SkuId, SkuSafetyProfile]:
        key = (household_id, tuple(sku_ids), format_utc(cutoff_at))
        if key not in self._safety:
            self._safety[key] = self._inner.safety_profiles_as_of(household_id, sku_ids, cutoff_at)
        return self._safety[key]


def _summarize_report(label: str, report: Any) -> dict[str, object]:
    return {
        "label": label,
        "model": report.model,
        "evaluated_orders": report.evaluated_orders,
        "precision_lines": round(report.precision_lines, 4),
        "exact_sku_recall": round(report.exact_sku_recall, 4),
        "unwanted_spend_pct": round(report.unwanted_spend_pct, 4),
        "unwanted_spend_per_order_minor": round(report.unwanted_spend_per_order_minor, 1),
        "overbuy_units_per_order": round(report.overbuy_units_per_order, 3),
        "tp_qty_mae": round(report.tp_qty_mae, 4),
        "brier_score": None if report.brier_score is None else round(report.brier_score, 4),
        "ece_ge_050": None if report.ece_ge_050 is None else round(report.ece_ge_050, 4),
    }


def _percentile(sorted_vals: Sequence[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    pos = (len(sorted_vals) - 1) * pct
    low = int(pos)
    high = min(len(sorted_vals) - 1, low + 1)
    frac = pos - low
    return sorted_vals[low] + frac * (sorted_vals[high] - sorted_vals[low])


def run_diagnostic(
    v1_db_path: Path,
    *,
    now_utc: datetime | None = None,
    progress: bool = False,
) -> dict[str, object]:
    """Run read-only aggregate replay diagnostics over a v1 database snapshot."""
    ref_time = now_utc if now_utc is not None else datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
    clock = FixedClock(ref_time)
    store_key = StoreKey("oda")

    with tempfile.TemporaryDirectory(prefix="skafferi_diag_5y_") as tmp_dir:
        tmp_home = Home.from_root(Path(tmp_dir) / "home")
        result = import_v1_database(
            v1_db_path,
            tmp_home,
            clock=clock,
            options=ImportOptions(dry_run=False, skip_corrupt_null_pks=True),
        )
        hh_id = result.household_id

        with open_database(tmp_home, mode="ro", clock=clock) as db:
            view = _CachedReadOnlyHistoryView(ReplayHistoryView(db))
            targets = view.target_orders(hh_id, store_key=store_key)
            main_dates = sorted(p.occurred_on for p in targets)
            span_days = (main_dates[-1] - main_dates[0]).days if len(main_dates) >= 2 else 0
            if progress:
                print(
                    f"[diag] imported main_orders={len(targets)} span_days={span_days}",
                    file=sys.stderr,
                    flush=True,
                )
            gaps = [
                float((main_dates[i] - main_dates[i - 1]).days) for i in range(1, len(main_dates))
            ]
            gaps_sorted = sorted(gaps)
            totals = [p.total_minor for p in targets if p.total_minor > 0]
            otsu = compute_otsu_threshold(totals)

            run_specs: list[tuple[str, ConsumptionParams, float]] = [
                ("m0_theta_0.70", ConsumptionParams(model="m0"), 0.70),
                (
                    "m3_cal_theta_0.70",
                    ConsumptionParams(model="m3_cal", qty_round_bias=0.20),
                    0.70,
                ),
                *[
                    (f"m3_cal_theta_{theta:.2f}", ConsumptionParams(model="m3_cal"), theta)
                    for theta in (0.60, 0.65, 0.70, 0.75, 0.80)
                ],
                *[
                    (
                        f"m3_cal_halflife_{halflife:.1f}",
                        ConsumptionParams(model="m3_cal", recency_halflife=halflife),
                        0.70,
                    )
                    for halflife in (4.0, 6.0)
                ],
                *[
                    (
                        f"m3_cal_qty_bias_{bias:.2f}",
                        ConsumptionParams(model="m3_cal", qty_round_bias=bias),
                        0.70,
                    )
                    for bias in (0.20, 0.35, 0.50)
                ],
                *[
                    (
                        f"m3_cal_miss_g{miss_grace}_d{miss_decay:.2f}",
                        ConsumptionParams(
                            model="m3_cal", miss_grace=miss_grace, miss_decay=miss_decay
                        ),
                        0.70,
                    )
                    for miss_grace in (1, 2)
                    for miss_decay in (0.50, 0.75)
                ],
                *[
                    (
                        f"m3_cal_prior_{prior_a:.2f}_{prior_b:.2f}",
                        ConsumptionParams(model="m3_cal", prior_a=prior_a, prior_b=prior_b),
                        0.70,
                    )
                    for prior_a, prior_b in ((0.20, 1.30), (0.35, 1.15), (0.50, 1.00))
                ],
                *[
                    (
                        f"m3_cal_stock_{mid_r:.2f}_{veto_r:.2f}",
                        ConsumptionParams(
                            model="m3_cal", stock_mid_ratio=mid_r, stock_veto_ratio=veto_r
                        ),
                        0.70,
                    )
                    for mid_r, veto_r in ((0.45, 0.65), (0.55, 0.75), (0.65, 0.85))
                ],
                *[
                    (
                        f"m3_cal_cal_{prior_w:.0f}_{skep:.2f}",
                        ConsumptionParams(
                            model="m3_cal", cal_prior_weight=prior_w, cal_skepticism=skep
                        ),
                        0.70,
                    )
                    for prior_w, skep in ((4.0, 0.90), (8.0, 0.95), (12.0, 1.00))
                ],
            ]

            total_runs = len(run_specs)
            summaries: list[dict[str, object]] = []
            for done, (label, c_params, theta) in enumerate(run_specs, start=1):
                rep = run_replay(
                    view,
                    hh_id,
                    config=ReplayConfig(
                        mode="staple_only",
                        store_key=store_key,
                        consumption_params=c_params,
                        confidence_floor=theta,
                    ),
                )
                summaries.append(_summarize_report(label, rep))
                if progress:
                    print(
                        f"[diag] completed {done}/{total_runs} {label}",
                        file=sys.stderr,
                        flush=True,
                    )

            m0_summary = summaries[0]
            m3_summary = summaries[1]
            sweeps = summaries[2:]

            all_non_main_topups = (
                sum(
                    1
                    for p in view.purchases_before(hh_id, main_dates[-1] + timedelta(days=1))
                    if p.kind is PurchaseKind.TOP_UP
                )
                if main_dates
                else 0
            )

            # Strictly PII-free aggregate output (zero names, refs, dates, or addresses).
            return {
                "schema_version": 1,
                "history_mode": view.history_mode(hh_id),
                "order_summary": {
                    "main_order_count": len(targets),
                    "top_up_count": all_non_main_topups,
                    "span_days": (main_dates[-1] - main_dates[0]).days
                    if len(main_dates) >= 2
                    else 0,
                    "gap_min_days": min(gaps_sorted) if gaps_sorted else 0.0,
                    "gap_p25_days": round(_percentile(gaps_sorted, 0.25), 2),
                    "gap_median_days": round(float(statistics.median(gaps_sorted)), 2)
                    if gaps_sorted
                    else 0.0,
                    "gap_p75_days": round(_percentile(gaps_sorted, 0.75), 2),
                    "gap_max_days": max(gaps_sorted) if gaps_sorted else 0.0,
                    "gap_pct_non_7d": round(sum(1 for g in gaps if g != 7.0) / len(gaps), 4)
                    if gaps
                    else 0.0,
                    "otsu_threshold_minor": otsu,
                    "spend_ratio_max_min": round(max(totals) / min(totals), 2)
                    if totals and min(totals) > 0
                    else 0.0,
                },
                "baselines": {
                    "m0_theta_0.70": m0_summary,
                    "m3_cal_theta_0.70": m3_summary,
                },
                "sweeps": sweeps,
                "swept_parameter_keys": [
                    "consumption.theta_cold_warm",
                    "consumption.cal_prior_weight_skepticism",
                    "consumption.recency_halflife",
                    "consumption.prior_a_b",
                    "consumption.stock_mid_slope_veto",
                    "consumption.miss_grace_decay",
                    "consumption.qty_round_bias",
                ],
                "deferred_runtime_parameter_keys": [
                    "consumption.carryover_cap_mode",
                    "consumption.seasonality_window",
                    "inventory.chilled_residual_max_days",
                    "learning.ramp_ewma_halflife_band",
                ],
                "awaiting_5y_diagnostic_keys": [
                    "consumption.theta_cold_warm",
                    "consumption.cal_prior_weight_skepticism",
                    "consumption.recency_halflife",
                    "consumption.prior_a_b",
                    "consumption.stock_mid_slope_veto",
                    "consumption.miss_grace_decay",
                    "consumption.qty_round_bias",
                    "consumption.carryover_cap_mode",
                    "consumption.seasonality_window",
                    "inventory.chilled_residual_max_days",
                    "learning.ramp_ewma_halflife_band",
                ],
            }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only aggregate 5-year diagnostic over a v1 oida.db"
    )
    parser.add_argument("--v1-db", type=Path, required=True, help="Path to read-only v1 oida.db")
    parser.add_argument(
        "--out", type=Path, default=None, help="Optional output path for aggregate JSON"
    )
    parser.add_argument(
        "--progress",
        action="store_true",
        help="Print PII-free progress lines to stderr",
    )
    args = parser.parse_args(argv)
    payload = run_diagnostic(args.v1_db, progress=args.progress)
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    if args.out is not None:
        args.out.write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
