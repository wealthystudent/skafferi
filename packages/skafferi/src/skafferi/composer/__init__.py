# SPDX-License-Identifier: Apache-2.0

"""Declarative 14-stage basket composer and exact-Money headroom budget solver."""

from typing import Final

from skafferi.composer.allocation import DinnerAllocationResult, allocate_dinner_stock
from skafferi.composer.budget import (
    DEFAULT_HEADROOM_SHARE,
    MAX_HEADROOM_SHARE,
    MIN_PRICED_SHARE,
    compute_headroom_minor,
    line_total_minor,
    solve_budget,
)
from skafferi.composer.models import (
    BudgetOutcome,
    BudgetStatus,
    CartProposal,
    CheaperMealCandidate,
    HumanEditSnapshot,
    OfferSnapshot,
    ProposalLayer,
    ProposalLine,
)
from skafferi.composer.pipeline import ComposeInputs, compose_basket

REASON_CODES: Final[frozenset[str]] = frozenset(
    {
        "composer.budget_exhausted_by_household",
        "composer.hard_ceiling_human_only",
        "composer.locked_lines_exceed_budget",
        "composer.unpriced_unlocked_dropped",
        "composer.trimmed_for_budget",
        "composer.low_price_coverage",
        "composer.locked_line_sold_out",
        "composer.line_capped",
        "composer.substitution_target_sold_out",
    }
)

__all__ = [
    "DEFAULT_HEADROOM_SHARE",
    "MAX_HEADROOM_SHARE",
    "MIN_PRICED_SHARE",
    "REASON_CODES",
    "BudgetOutcome",
    "BudgetStatus",
    "CartProposal",
    "CheaperMealCandidate",
    "ComposeInputs",
    "DinnerAllocationResult",
    "HumanEditSnapshot",
    "OfferSnapshot",
    "ProposalLayer",
    "ProposalLine",
    "allocate_dinner_stock",
    "compose_basket",
    "compute_headroom_minor",
    "line_total_minor",
    "solve_budget",
]
