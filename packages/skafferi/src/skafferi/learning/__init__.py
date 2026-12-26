# SPDX-License-Identifier: Apache-2.0

"""Learning engine: reconciliation, F8 KPIs, F19 posteriors, lessons, F14 ramp, F21."""

from typing import Final

from skafferi.learning.lessons import (
    ALLOWED_LESSON_KINDS,
    LESSON_SIGNAL_KINDS,
    mark_lesson_undone_reason,
    validate_and_draft_lesson,
)
from skafferi.learning.models import (
    EvidenceFeedback,
    EvidenceSignal,
    ImplicitSignalDraft,
    LearnedLessonDraft,
    LearningParams,
    LessonKind,
    LineCause,
    PosteriorState,
    RampState,
    ReconcileLine,
    ReconciliationResult,
    ReestimationProposal,
    RetroScorecard,
    SwapLookupSku,
)
from skafferi.learning.posteriors import (
    apply_anti_double_count,
    to_learned_swaps,
    to_refusal_signals,
    update_posteriors,
)
from skafferi.learning.ramp import compute_confidence_ramp
from skafferi.learning.reconcile import build_scorecard, extract_body_signals, reconcile_delivery
from skafferi.learning.reestimate import compute_reestimations

REASON_CODES: Final[frozenset[str]] = frozenset(
    {
        "learning.refusal_dampened",
        "learning.refusal_omitted",
        "learning.qty_capped",
        "learning.swap_learned",
        "learning.lesson_filed",
        "learning.lesson_undone",
        "learning.ramp_warm",
        "learning.ramp_cold",
    }
)

__all__ = [
    "ALLOWED_LESSON_KINDS",
    "LESSON_SIGNAL_KINDS",
    "REASON_CODES",
    "EvidenceFeedback",
    "EvidenceSignal",
    "ImplicitSignalDraft",
    "LearnedLessonDraft",
    "LearningParams",
    "LessonKind",
    "LineCause",
    "PosteriorState",
    "RampState",
    "ReconcileLine",
    "ReconciliationResult",
    "ReestimationProposal",
    "RetroScorecard",
    "SwapLookupSku",
    "apply_anti_double_count",
    "build_scorecard",
    "compute_confidence_ramp",
    "compute_reestimations",
    "extract_body_signals",
    "mark_lesson_undone_reason",
    "reconcile_delivery",
    "to_learned_swaps",
    "to_refusal_signals",
    "update_posteriors",
    "validate_and_draft_lesson",
]
