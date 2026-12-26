# SPDX-License-Identifier: Apache-2.0

"""State-transition debounced budget watch (Spec 03 §7.4)."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Literal

from skafferi.composer import ProposalLine, line_total_minor
from skafferi.identity.money import Money
from skafferi.identity.reason import Reason

BAND: Final[float] = 0.10
MAX_LINES: Final[int] = 6

BudgetWatchState = Literal["ok", "trim", "add"]


@dataclass(frozen=True, slots=True)
class BudgetWatchResult:
    """Budget-watch verdict and debounced alert transition."""

    state: BudgetWatchState
    should_notify: bool
    reason: Reason | None
    suggested_trim_lines: tuple[ProposalLine, ...] = ()


def evaluate_budget_watch(
    *,
    live_total_minor: int,
    target_minor: int,
    plan_ceiling_minor: int,
    currency: str,
    their_cuts_minor: int = 0,
    proposal_lines: Sequence[ProposalLine] = (),
    human_edited_sku_ids: frozenset[int] = frozenset(),
    previous_state: BudgetWatchState = "ok",
    proposal_dry_run: bool = False,
    order_placed: bool = False,
) -> BudgetWatchResult:
    """Evaluate budget drift with state-transition debouncing (Spec 03 §7.4)."""
    if proposal_dry_run or order_placed or target_minor <= 0:
        return BudgetWatchResult(state="ok", should_notify=False, reason=None)

    upper = round(target_minor * (1.0 + BAND))
    lower = round(plan_ceiling_minor * (1.0 - BAND))

    if live_total_minor > upper:
        state: BudgetWatchState = "trim"
        candidates = sorted(
            (
                ln
                for ln in proposal_lines
                if not ln.locked
                and ln.layer not in ("dinner", "human")
                and int(ln.sku_id) not in human_edited_sku_ids
                and ln.unit_price_minor is not None
            ),
            key=lambda ln: (ln.score, -(ln.unit_price_minor or 0), ln.sku_id),
        )
        chosen: list[ProposalLine] = []
        running = live_total_minor
        for ln in candidates:
            if len(chosen) >= MAX_LINES or running <= target_minor:
                break
            chosen.append(ln)
            running -= line_total_minor(ln.unit_price_minor or 0, ln.quantity_milli)
        return BudgetWatchResult(
            state=state,
            should_notify=state != previous_state,
            reason=Reason("cart_sync.budget_watch_trim", {"target": Money(target_minor, currency)}),
            suggested_trim_lines=tuple(chosen),
        )

    if live_total_minor < lower:
        room_minor = plan_ceiling_minor - live_total_minor
        if room_minor > max(0, their_cuts_minor):
            state = "add"
            return BudgetWatchResult(
                state=state,
                should_notify=state != previous_state,
                reason=Reason(
                    "cart_sync.budget_watch_add", {"target": Money(target_minor, currency)}
                ),
            )

    return BudgetWatchResult(state="ok", should_notify=False, reason=None)
