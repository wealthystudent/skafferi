# SPDX-License-Identifier: Apache-2.0

"""Exact integer-minor-unit headroom budget solver (Spec 03 §6.3, fixing F16)."""

import statistics
from collections.abc import Sequence
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Final

from skafferi.composer.models import BudgetOutcome, BudgetStatus, CheaperMealCandidate, ProposalLine
from skafferi.identity.money import Money
from skafferi.identity.reason import Reason

DEFAULT_HEADROOM_SHARE: Final[Decimal] = Decimal("0.10")
MAX_HEADROOM_SHARE: Final[Decimal] = Decimal("0.35")
MIN_PRICED_SHARE: Final[float] = 0.80


def line_total_minor(unit_price_minor: int, quantity_milli: int) -> int:
    """Compute exact rounded minor-unit line total: round(unit_price_minor * qty / 1000)."""
    if unit_price_minor < 0 or quantity_milli < 0:
        raise ValueError("unit_price_minor and quantity_milli must be >= 0")
    with localcontext() as ctx:
        ctx.prec = max(
            ctx.prec,
            len(str(unit_price_minor)) + len(str(quantity_milli)) + 16,
        )
        return int(
            (Decimal(unit_price_minor) * Decimal(quantity_milli) / Decimal(1000)).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )


def compute_headroom_minor(
    budget_target_minor: int | None,
    *,
    stated_headroom_minor: int | None = None,
    recent_household_added_minor: Sequence[int] = (),
) -> int:
    """Compute headroom using stated > median(last 4 <= 35%) > 10% default."""
    if stated_headroom_minor is not None:
        return max(0, stated_headroom_minor)
    if budget_target_minor is None or budget_target_minor <= 0:
        return 0
    cap = int(
        (Decimal(budget_target_minor) * MAX_HEADROOM_SHARE).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
    )
    if recent_household_added_minor:
        last4 = list(recent_household_added_minor[-4:])
        med = round(float(statistics.median(last4)))
        return max(0, min(med, cap))
    return int(
        (Decimal(budget_target_minor) * DEFAULT_HEADROOM_SHARE).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
    )


def solve_budget(
    lines: Sequence[ProposalLine],
    *,
    currency: str,
    budget_target_minor: int | None,
    stated_headroom_minor: int | None = None,
    recent_household_added_minor: Sequence[int] = (),
    max_cart_amount_minor: int | None = None,
    household_cart_minor: int = 0,
    delivery_fee_minor: int = 0,
    cheaper_meal_candidates: Sequence[CheaperMealCandidate] = (),
) -> tuple[tuple[ProposalLine, ...], BudgetOutcome]:
    """Solve soft target and hard ceiling deterministically in exact integer minor units."""
    headroom_minor = compute_headroom_minor(
        budget_target_minor,
        stated_headroom_minor=stated_headroom_minor,
        recent_household_added_minor=recent_household_added_minor,
    )
    plan_ceiling_minor = (
        max(0, budget_target_minor - headroom_minor) if budget_target_minor is not None else None
    )

    reasons: list[Reason] = []
    dropped: list[ProposalLine] = []
    active = list(lines)

    # Under a hard ceiling, drop unpriced unlocked lines first.
    if max_cart_amount_minor is not None:
        kept_after_unpriced: list[ProposalLine] = []
        for ln in active:
            if not ln.locked and ln.unit_price_minor is None:
                dropped.append(
                    ProposalLine(
                        sku_id=ln.sku_id,
                        store_ref=ln.store_ref,
                        name_snapshot=ln.name_snapshot,
                        quantity_milli=ln.quantity_milli,
                        layer=ln.layer,
                        source=ln.source,
                        reason=Reason("composer.unpriced_unlocked_dropped"),
                        unit_price_minor=ln.unit_price_minor,
                        currency=ln.currency,
                        locked=ln.locked,
                        confidence=ln.confidence,
                        score=ln.score,
                        from_recipe_id=ln.from_recipe_id,
                    )
                )
            else:
                kept_after_unpriced.append(ln)
        if dropped:
            reasons.append(Reason("composer.unpriced_unlocked_dropped"))
        active = kept_after_unpriced

    soft_agent_ceiling: int | None = None
    if budget_target_minor is not None and plan_ceiling_minor is not None:
        remaining_soft = budget_target_minor - household_cart_minor - delivery_fee_minor
        soft_agent_ceiling = max(0, min(plan_ceiling_minor, remaining_soft))

    hard_agent_ceiling: int | None = None
    if max_cart_amount_minor is not None:
        hard_agent_ceiling = max_cart_amount_minor - household_cart_minor - delivery_fee_minor

    if soft_agent_ceiling is not None and hard_agent_ceiling is not None:
        effective_ceiling: int | None = min(soft_agent_ceiling, max(0, hard_agent_ceiling))
    elif soft_agent_ceiling is not None:
        effective_ceiling = soft_agent_ceiling
    elif hard_agent_ceiling is not None:
        effective_ceiling = max(0, hard_agent_ceiling)
    else:
        effective_ceiling = None

    def _agent_total(items: Sequence[ProposalLine]) -> int:
        return sum(
            line_total_minor(ln.unit_price_minor, ln.quantity_milli)
            for ln in items
            if ln.unit_price_minor is not None
        )

    # Deterministic trimming of unlocked priced lines ONLY (never locked lines).
    trimmed_any = False
    if effective_ceiling is not None:
        total = _agent_total(active)
        while total > effective_ceiling:
            trimmable = [
                (idx, ln)
                for idx, ln in enumerate(active)
                if not ln.locked and ln.unit_price_minor is not None
            ]
            if not trimmable:
                break
            drop_idx, drop_ln = min(
                trimmable,
                key=lambda pair: (
                    pair[1].score,
                    -(pair[1].unit_price_minor or 0),
                    pair[1].sku_id,
                ),
            )
            active.pop(drop_idx)
            if drop_ln.unit_price_minor is None:
                continue
            total -= line_total_minor(drop_ln.unit_price_minor, drop_ln.quantity_milli)
            trimmed_any = True
            dropped.append(
                ProposalLine(
                    sku_id=drop_ln.sku_id,
                    store_ref=drop_ln.store_ref,
                    name_snapshot=drop_ln.name_snapshot,
                    quantity_milli=drop_ln.quantity_milli,
                    layer=drop_ln.layer,
                    source=drop_ln.source,
                    reason=Reason("composer.trimmed_for_budget"),
                    unit_price_minor=drop_ln.unit_price_minor,
                    currency=drop_ln.currency,
                    locked=drop_ln.locked,
                    confidence=drop_ln.confidence,
                    score=drop_ln.score,
                    from_recipe_id=drop_ln.from_recipe_id,
                )
            )
    if trimmed_any:
        reasons.append(Reason("composer.trimmed_for_budget"))

    agent_total_minor = _agent_total(active)
    total_count = len(active)
    priced_count = sum(1 for ln in active if ln.unit_price_minor is not None)
    priced_share = (priced_count / total_count) if total_count > 0 else 1.0
    if total_count > 0 and priced_share < MIN_PRICED_SHARE:
        reasons.append(
            Reason("composer.low_price_coverage", {"priced_share_pct": int(priced_share * 100)})
        )

    status: BudgetStatus = "ok"
    hold_cart_write = False
    ranked_meals: tuple[CheaperMealCandidate, ...] = ()

    if max_cart_amount_minor is not None and (
        household_cart_minor + delivery_fee_minor > max_cart_amount_minor
    ):
        status = "infeasible_hard_ceiling_human_only"
        hold_cart_write = True
        active = [ln for ln in active if ln.layer == "human"]
        agent_total_minor = _agent_total(active)
        reasons.append(
            Reason(
                "composer.hard_ceiling_human_only",
                {"ceiling": Money(max_cart_amount_minor, currency)},
            )
        )
    elif (
        max_cart_amount_minor is not None
        and household_cart_minor + delivery_fee_minor + agent_total_minor > max_cart_amount_minor
    ):
        status = "infeasible_hard_ceiling_locked_meals"
        hold_cart_write = True
        ranked_meals = tuple(
            sorted(
                cheaper_meal_candidates,
                key=lambda c: (-c.savings_minor, c.estimated_cost_minor, c.recipe_id),
            )
        )
        reasons.append(
            Reason(
                "composer.locked_lines_exceed_budget",
                {"ceiling": Money(max_cart_amount_minor, currency)},
            )
        )
    elif (
        budget_target_minor is not None
        and household_cart_minor + delivery_fee_minor >= budget_target_minor
    ):
        status = "soft_target_exceeded_human"
        reasons.append(
            Reason(
                "composer.budget_exhausted_by_household",
                {
                    "household_spend": Money(household_cart_minor + delivery_fee_minor, currency),
                    "target": Money(budget_target_minor, currency),
                },
            )
        )

    active.sort(key=lambda ln: (0 if ln.locked else 1, -ln.score, ln.sku_id))
    outcome = BudgetOutcome(
        status=status,
        budget_target_minor=budget_target_minor,
        headroom_minor=headroom_minor,
        plan_ceiling_minor=plan_ceiling_minor,
        effective_agent_ceiling_minor=effective_ceiling,
        household_cart_minor=household_cart_minor,
        delivery_fee_minor=delivery_fee_minor,
        agent_total_minor=agent_total_minor,
        priced_share=priced_share,
        currency=currency,
        hold_cart_write=hold_cart_write,
        dropped_lines=tuple(dropped),
        reasons=tuple(reasons),
        cheaper_meal_candidates=ranked_meals,
    )
    return tuple(active), outcome
