# SPDX-License-Identifier: Apache-2.0

"""Household profile, provenance monotonicity, and rule types."""

from dataclasses import dataclass
from enum import IntEnum, StrEnum
from typing import Final

from skafferi.identity.allergens import Eu14Allergen


class Provenance(IntEnum):
    DEFAULT = 0
    INFERRED = 1
    OBSERVED = 2
    STATED = 3


class RuleKind(StrEnum):
    EXCLUDE = "exclude"
    PREFER = "prefer"
    REQUIRE = "require"
    LIMIT = "limit"


class RuleMatchOn(StrEnum):
    EU14 = "eu14"
    NAME = "name"
    CONCEPT = "concept"
    DEPT = "dept"
    DINNER_KIND = "dinner_kind"
    RECIPE = "recipe"


class RuleSeverity(StrEnum):
    HARD = "hard"
    SOFT = "soft"


KNOWN_HOUSEHOLD_SETTING_KEYS: Final[frozenset[str]] = frozenset(
    {
        "budget_target_minor",
        "budget_headroom_minor",
        "main_shop_threshold_minor",
        "dinners_per_week",
        "recipe_portions",
        "order_cadence_days",
        "order_weekday",
        "deadline_weekday",
        "deadline_time",
        "slot_deadline_time",
        "preferred_delivery_hour",
        "dinner_time",
        "organic_policy",
        "organic_share",
        "unattended_delivery",
        "household_toml_sha256",
        "v1_import_digest",
        "import_history_mode",
        "cutover_approved",
    }
)


def can_overwrite_provenance(existing: Provenance, incoming: Provenance) -> bool:
    """Enforce F21 monotonicity: lower provenance never overwrites higher provenance."""
    return incoming >= existing


@dataclass(frozen=True, slots=True)
class HouseholdRule:
    rule_id: str
    kind: RuleKind
    pattern: str
    match_on: RuleMatchOn
    severity: RuleSeverity
    eu14_code: Eu14Allergen | None = None
    allow_may_contain: bool = False
    max_per_week: int | None = None
    weekday: int | None = None
    member_id: str | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        if (self.match_on is RuleMatchOn.EU14) != (self.eu14_code is not None):
            raise ValueError("eu14_code must be set iff match_on == RuleMatchOn.EU14")
        if self.max_per_week is not None and self.max_per_week < 0:
            raise ValueError(f"max_per_week must be >= 0, got {self.max_per_week}")
        if self.weekday is not None and not (0 <= self.weekday <= 6):
            raise ValueError(f"weekday must be in 0..6, got {self.weekday}")
