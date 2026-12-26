# SPDX-License-Identifier: Apache-2.0

"""Zero-leak temporal replay harness and frozen KPI reporting (Spec 03 §9)."""

from typing import Final

from skafferi.replay.harness import ReplayConfig, run_replay
from skafferi.replay.metrics import (
    OrderReplayOutcome,
    ReplayMode,
    ReplayReport,
    aggregate_report,
)
from skafferi.replay.ports import (
    AllergenClaimSnapshot,
    HistoryMode,
    HistoryView,
    InMemoryHistoryView,
    OfferAsOf,
    PurchaseLineSnapshot,
    PurchaseSnapshot,
    ReplaySkuSnapshot,
)

REASON_CODES: Final[frozenset[str]] = frozenset(
    {
        "replay.zero_leak_verified",
        "replay.mode_staple_only",
        "replay.mode_oracle_dinner",
        "replay.mode_chronological_learning",
    }
)

__all__ = [
    "REASON_CODES",
    "AllergenClaimSnapshot",
    "HistoryMode",
    "HistoryView",
    "InMemoryHistoryView",
    "OfferAsOf",
    "OrderReplayOutcome",
    "PurchaseLineSnapshot",
    "PurchaseSnapshot",
    "ReplayConfig",
    "ReplayMode",
    "ReplayReport",
    "ReplaySkuSnapshot",
    "aggregate_report",
    "run_replay",
]
