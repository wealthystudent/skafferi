# SPDX-License-Identifier: Apache-2.0

"""Pure domain models for skafferi.learning (Spec 03 §8)."""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

from skafferi.identity.household import Provenance
from skafferi.identity.ids import ItemId, SkuId
from skafferi.identity.reason import Reason

LineCause = Literal[
    "kept",
    "fewer",
    "more",
    "removed",
    "taken_off_order",
    "dinner_dropped",
    "dinner_component",
    "swapped",
    "blind_spot",
]
LessonKind = Literal["human_managed", "weekly_cap", "slow_staple", "substitution", "soft_exclude"]


@dataclass(frozen=True, slots=True)
class LearningParams:
    """Governance-tagged defaults for skafferi.learning (Spec 03 §8.3-§8.5, §10.1)."""

    prior_alpha: float = 2.0
    prior_beta: float = 0.5
    decay_gamma: float = 0.90
    pattern_count: int = 2
    leave_out_below: float = 0.50
    learned_swap_confidence: float = 0.70
    quantity_epsilon_milli: int = 10
    rebuy_after_har_nok_days: int = 14
    max_soft_exclude_share: float = 0.25
    max_auto_sub_price_ratio: float = 1.15
    # [DEFERRED TO POST-CUTOVER] — F14 smoothed confidence ramp with hysteresis (Spec 03 §10.1)
    ramp_ewma_halflife: float = 4.0
    ramp_init: float = 0.70
    ramp_min_deliveries: int = 3
    ramp_warm_entry: float = 0.82
    ramp_cold_exit: float = 0.74
    # [LOCKED BY 5Y DIAGNOSTIC] — calibrated on a private diagnostic (Spec 03 §3.9, §10.1)
    theta_cold: float = 0.70
    theta_warm: float = 0.60


@dataclass(frozen=True, slots=True)
class ReconcileLine:
    """Per-SKU reconciliation outcome."""

    sku_id: SkuId
    cause: LineCause
    layer: str
    proposed_milli: int
    ordered_milli: int
    unit_price_minor: int
    unwanted_minor: int
    instead_sku_id: SkuId | None = None
    strong_swap: bool = False


@dataclass(frozen=True, slots=True)
class ReconciliationResult:
    """Deterministic post-delivery reconciliation with frozen non-gameable KPIs (F8)."""

    cycle_id: str
    cycle_anchor_on: date
    proposal_id: int | None
    write_id: str | None
    purchase_id: int
    currency: str
    proposed_lines: int
    ordered_lines: int
    fp_lines: int
    proposed_spend_minor: int
    unwanted_spend_minor: int
    household_added_minor: int
    unresolved_ingredients: int
    exact_sku_recall: float | None
    equivalent_fulfillment: float | None
    precision_lines: float | None
    precision_spend: float | None
    lines: tuple[ReconcileLine, ...]
    created_at: datetime


@dataclass(frozen=True, slots=True)
class RetroScorecard:
    """Cycle scorecard mirroring retro_scorecards table."""

    cycle_id: str
    cycle_anchor_on: date
    precision_lines: float
    precision_spend: float
    fp_lines: int
    fp_spend_minor: int
    currency: str
    exact_sku_recall: float
    equivalent_fulfillment: float | None
    unresolved_ingredients: int
    questions_period: int
    gap_share: float
    computed_at: datetime


@dataclass(frozen=True, slots=True)
class ImplicitSignalDraft:
    """Idempotent body-observed signal draft."""

    kind: str
    source: Literal["body", "mcp"]
    anchor_kind: str
    anchor_id: str
    sku_id: SkuId | None
    cycle_anchor_on: date
    detail: dict[str, object]


@dataclass(frozen=True, slots=True)
class PosteriorState:
    """Time-decayed Beta posterior + refusal/cap/swap counts per SKU (F19)."""

    sku_id: SkuId
    alpha: float
    beta: float
    refusal_count: int
    fewer_count: int = 0
    qty_cap_milli: int | None = None
    swap_target_sku_id: SkuId | None = None
    swap_count: int = 0
    last_event_on: date | None = None
    last_cycle_id: str | None = None

    @property
    def p_keep(self) -> float:
        return self.alpha / (self.alpha + self.beta)


@dataclass(frozen=True, slots=True)
class EvidenceSignal:
    """Minimal stored signal record for lesson evidence-gate checks."""

    signal_id: int
    kind: str
    source: Literal["body", "mcp"]
    cycle_anchor_on: date | None
    sku_id: SkuId | None
    name: str | None = None


@dataclass(frozen=True, slots=True)
class EvidenceFeedback:
    """Minimal stored feedback record for lesson evidence-gate checks."""

    feedback_id: int
    channel: str
    anchor_kind: str
    anchor_sku_id: SkuId | None


@dataclass(frozen=True, slots=True)
class LearnedLessonDraft:
    """Guarded self-learning lesson draft with undo snapshot."""

    lesson_id: str
    kind: LessonKind
    target_table: str
    target_key: str
    summary_text: str
    evidence: dict[str, object]
    prior_state: dict[str, object]
    reason: Reason


@dataclass(frozen=True, slots=True)
class RampState:
    """F14 EWMA smoothed confidence ramp output."""

    mode: Literal["cold", "warm"]
    theta: float
    ewma_precision_spend: float
    settled_count: int
    reason: Reason


@dataclass(frozen=True, slots=True)
class ReestimationProposal:
    """F21 provenance-monotonic household_setting update proposal."""

    key: str
    proposed_value: object
    provenance: Provenance
    apply_allowed: bool
    drift_alert: bool = False
    existing_provenance: Provenance = Provenance.DEFAULT


@dataclass(frozen=True, slots=True)
class SwapLookupSku:
    """Minimal SKU attributes for F8 swap pairing."""

    sku_id: SkuId
    item_id: ItemId | None = None
    group_key: str | None = None
