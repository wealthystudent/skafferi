# SPDX-License-Identifier: Apache-2.0

"""F14 EWMA smoothed confidence ramp with hysteresis (Spec 03 §8.5)."""

from collections.abc import Sequence
from typing import Literal

from skafferi.identity.reason import Reason
from skafferi.learning.models import LearningParams, RampState


def compute_confidence_ramp(
    precision_spend_history: Sequence[float | None],
    *,
    previous_mode: Literal["cold", "warm"] = "cold",
    params: LearningParams | None = None,
) -> RampState:
    """Compute smoothed cold/warm threshold with hysteresis band [0.74, 0.82].

    None entries represent unscored empty-proposal cycles and are skipped.
    """
    cfg = params if params is not None else LearningParams()
    scored = [val for val in precision_spend_history if val is not None]
    alpha = 1.0 - (0.5 ** (1.0 / cfg.ramp_ewma_halflife))
    ewma = cfg.ramp_init
    for value in scored:
        clamped = max(0.0, min(1.0, value))
        ewma = (1.0 - alpha) * ewma + alpha * clamped

    count = len(scored)
    if previous_mode == "warm":
        mode: Literal["cold", "warm"] = "cold" if ewma < cfg.ramp_cold_exit else "warm"
    elif count >= cfg.ramp_min_deliveries and ewma >= cfg.ramp_warm_entry:
        mode = "warm"
    else:
        mode = "cold"

    theta = cfg.theta_warm if mode == "warm" else cfg.theta_cold
    reason = Reason("learning.ramp_warm" if mode == "warm" else "learning.ramp_cold")
    return RampState(
        mode=mode,
        theta=theta,
        ewma_precision_spend=ewma,
        settled_count=count,
        reason=reason,
    )
