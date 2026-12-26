# SPDX-License-Identifier: Apache-2.0

"""Guarded self-learning lesson validation and deterministic undo state (Spec 03 §8.4)."""

import hashlib
import json
from collections.abc import Sequence
from typing import Final

from skafferi.identity.allergens import AllergenVerdict
from skafferi.identity.ids import SkuId
from skafferi.identity.reason import Reason
from skafferi.learning.models import (
    EvidenceFeedback,
    EvidenceSignal,
    LearnedLessonDraft,
    LearningParams,
    LessonKind,
)

ALLOWED_LESSON_KINDS: Final[frozenset[str]] = frozenset(
    {"human_managed", "weekly_cap", "slow_staple", "substitution", "soft_exclude"}
)
LESSON_SIGNAL_KINDS: Final[dict[str, frozenset[str]]] = {
    "human_managed": frozenset(
        {"cart_removed", "cart_taken_off_order", "cart_dinner_component", "stand_in_rejected"}
    ),
    "weekly_cap": frozenset({"cart_fewer", "cart_removed", "cart_taken_off_order"}),
    "slow_staple": frozenset({"cart_removed", "rebought_after_har_nok"}),
    "substitution": frozenset({"cart_swapped"}),
    "soft_exclude": frozenset(
        {"cart_removed", "cart_taken_off_order", "cart_dinner_component", "stand_in_rejected"}
    ),
}
_MODEL_CHANNELS: Final[frozenset[str]] = frozenset({"mcp", "t3", "model"})


def _parse_lesson_kind(kind: str) -> LessonKind:
    if kind == "human_managed":
        return "human_managed"
    if kind == "weekly_cap":
        return "weekly_cap"
    if kind == "slow_staple":
        return "slow_staple"
    if kind == "substitution":
        return "substitution"
    if kind == "soft_exclude":
        return "soft_exclude"
    raise ValueError(f"Lesson kind not allowed: {kind!r}")


def validate_and_draft_lesson(
    *,
    kind: str,
    target_sku_id: SkuId | None,
    target_pattern: str | None,
    to_sku_id: SkuId | None = None,
    summary_text: str,
    signals: Sequence[EvidenceSignal] = (),
    feedback: EvidenceFeedback | None = None,
    used_signal_ids: frozenset[int] = frozenset(),
    used_feedback_ids: frozenset[int] = frozenset(),
    has_user_substitution: bool = False,
    target_allergen_verdict: AllergenVerdict = AllergenVerdict.ALLOW,
    from_price_minor: int | None = None,
    to_price_minor: int | None = None,
    soft_exclude_match_count: int = 0,
    catalogue_size: int = 0,
    prior_state: dict[str, object] | None = None,
    params: LearningParams | None = None,
) -> LearnedLessonDraft:
    """Validate evidence gate and safety bounds, returning a deterministic LearnedLessonDraft."""
    cfg = params if params is not None else LearningParams()
    lesson_kind = _parse_lesson_kind(kind)
    clean_summary = summary_text.strip()
    if not clean_summary:
        raise ValueError("Lesson summary_text must be non-empty")

    evidence: dict[str, object]
    if feedback is not None:
        if feedback.feedback_id in used_feedback_ids:
            raise ValueError("Feedback already used by an active lesson")
        if feedback.channel in _MODEL_CHANNELS:
            raise ValueError("Model-authored feedback cannot justify an auto-filed lesson")
        if feedback.anchor_kind != "line":
            raise ValueError("Explicit feedback must be anchored to a line")
        if target_sku_id is not None and feedback.anchor_sku_id != target_sku_id:
            raise ValueError("Feedback anchor SKU does not match lesson target SKU")
        evidence = {"mode": "explicit_feedback", "feedback_id": feedback.feedback_id}
    else:
        allowed_sigs = LESSON_SIGNAL_KINDS[kind]
        valid = [
            s
            for s in signals
            if s.signal_id not in used_signal_ids
            and s.source == "body"
            and s.kind in allowed_sigs
            and s.cycle_anchor_on is not None
            and (target_sku_id is None or s.sku_id == target_sku_id)
            and (
                target_pattern is None
                or (s.name is not None and target_pattern.casefold() in s.name.casefold())
            )
        ]
        distinct_cycles = sorted(
            {s.cycle_anchor_on.isoformat() for s in valid if s.cycle_anchor_on}
        )
        if len(distinct_cycles) < 2:
            raise ValueError(
                "Auto-lesson requires >= 2 distinct body-observed cycles, "
                f"found {len(distinct_cycles)}"
            )
        evidence = {
            "mode": "body_signals",
            "signal_ids": sorted(s.signal_id for s in valid),
            "cycles": distinct_cycles,
        }

    # Kind-specific safety bounds
    if kind == "substitution":
        if has_user_substitution:
            raise ValueError("Cannot override user-stated substitution")
        if target_allergen_verdict is not AllergenVerdict.ALLOW:
            raise ValueError("Substitution target violates hard rule or EU-14 allergen gate")
        if (
            from_price_minor is not None
            and to_price_minor is not None
            and from_price_minor > 0
            and to_price_minor > from_price_minor * cfg.max_auto_sub_price_ratio
        ):
            raise ValueError("Auto-substitution target exceeds +15% price increase bound")
        target_table = "substitutions"
        target_key = f"{target_sku_id}->{to_sku_id}"
    elif kind == "soft_exclude":
        pat = (target_pattern or "").strip()
        if len(pat) < 3:
            raise ValueError("soft_exclude pattern must be at least 3 characters")
        if (
            catalogue_size >= 20
            and (soft_exclude_match_count / catalogue_size) > cfg.max_soft_exclude_share
        ):
            raise ValueError("soft_exclude pattern matches > 25% of catalogue")
        target_table = "household_rules"
        target_key = pat
    else:
        target_table = "product_policy"
        target_key = f"auto:{kind}:{target_sku_id}"

    id_payload = json.dumps(
        {"kind": kind, "table": target_table, "key": target_key, "evidence": evidence},
        sort_keys=True,
        separators=(",", ":"),
    )
    lesson_id = f"les_{hashlib.sha256(id_payload.encode('utf-8')).hexdigest()[:12]}"
    return LearnedLessonDraft(
        lesson_id=lesson_id,
        kind=lesson_kind,
        target_table=target_table,
        target_key=target_key,
        summary_text=clean_summary,
        evidence=evidence,
        prior_state=dict(prior_state or {"existed": False}),
        reason=Reason("learning.lesson_filed", {"summary": clean_summary}),
    )


def mark_lesson_undone_reason() -> Reason:
    return Reason("learning.lesson_undone")
