# SPDX-License-Identifier: Apache-2.0

"""F21 continuous provenance-monotonic re-estimation (Spec 03 §8.6)."""

import statistics
from collections.abc import Mapping, Sequence
from decimal import ROUND_HALF_UP, Decimal

from skafferi.identity.household import Provenance, can_overwrite_provenance
from skafferi.learning.models import ReestimationProposal

_MAX_HEADROOM_SHARE = Decimal("0.35")
_BUDGET_DRIFT_ALERT_SHARE = Decimal("0.10")


def compute_reestimations(
    *,
    otsu_threshold_minor: int | None,
    main_order_gaps_days: Sequence[float],
    delivery_hours: Sequence[int],
    recent_household_added_minor: Sequence[int],
    budget_target_minor: int | None,
    organic_share: float | None,
    recent_median_spend_minor: int | None = None,
    existing_provenance: Mapping[str, Provenance] | None = None,
) -> tuple[ReestimationProposal, ...]:
    """Propose OBSERVED setting updates without ever overwriting STATED settings."""
    prov_map = existing_provenance or {}
    proposals: list[ReestimationProposal] = []

    def _add(key: str, value: object) -> None:
        existing = prov_map.get(key, Provenance.DEFAULT)
        proposals.append(
            ReestimationProposal(
                key=key,
                proposed_value=value,
                provenance=Provenance.OBSERVED,
                apply_allowed=can_overwrite_provenance(existing, Provenance.OBSERVED),
                existing_provenance=existing,
            )
        )

    if otsu_threshold_minor is not None and otsu_threshold_minor > 0:
        _add("main_shop_threshold_minor", otsu_threshold_minor)

    if main_order_gaps_days:
        last_12 = list(main_order_gaps_days[-12:])
        med_gap = round(float(statistics.median(last_12)), 2)
        if med_gap > 0.0:
            _add("order_cadence_days", med_gap)

    if len(delivery_hours) >= 4:
        last_52 = sorted(delivery_hours[-52:])
        # Low median per Spec 03 §8.6
        low_med = last_52[(len(last_52) - 1) // 2]
        _add("preferred_delivery_hour", low_med)

    if recent_household_added_minor and budget_target_minor is not None and budget_target_minor > 0:
        last_4 = list(recent_household_added_minor[-4:])
        cap = int(
            (Decimal(budget_target_minor) * _MAX_HEADROOM_SHARE).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )
        headroom = max(0, min(round(float(statistics.median(last_4))), cap))
        _add("budget_headroom_minor", headroom)

    if organic_share is not None:
        _add("organic_share", round(max(0.0, min(1.0, organic_share)), 4))

    # budget_target_minor is stated-only / bounded drift alert (never silently rewritten).
    if (
        budget_target_minor is not None
        and budget_target_minor > 0
        and recent_median_spend_minor is not None
        and recent_median_spend_minor > 0
    ):
        diff = abs(recent_median_spend_minor - budget_target_minor)
        threshold = (Decimal(budget_target_minor) * _BUDGET_DRIFT_ALERT_SHARE).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
        if diff > int(threshold):
            proposals.append(
                ReestimationProposal(
                    key="budget_target_minor",
                    proposed_value=recent_median_spend_minor,
                    provenance=Provenance.OBSERVED,
                    apply_allowed=False,
                    drift_alert=True,
                    existing_provenance=prov_map.get("budget_target_minor", Provenance.STATED),
                )
            )

    return tuple(proposals)
