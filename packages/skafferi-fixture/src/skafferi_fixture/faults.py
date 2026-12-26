# SPDX-License-Identifier: Apache-2.0

"""Deterministic fault-injection configuration for offline fixture contract tests."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from skafferi.providers.errors import ProviderTransientError
from skafferi.transport.errors import AuthFailedError, WafChallengeError


@dataclass(slots=True)
class FaultConfig:
    """Mutable fault-injection hooks controlling FixtureProvider behaviour."""

    auth_failure: bool = False
    auth_failure_status: int = 401
    waf_challenge: bool = False
    sold_out_refs: set[str] = field(default_factory=set)
    anonymous_empty_cart: bool = False
    partial_write_fail_after: int | None = None
    stuck_grouped_recipe_refs: set[str] = field(default_factory=set)
    unparseable_cutoff_orders: set[str] = field(default_factory=set)
    transient_error_on: set[str] = field(default_factory=set)

    def check(
        self,
        operation: str,
        *,
        now: datetime,
        budget_key: str = "provider:fixture",
    ) -> None:
        """Raise configured auth, WAF, or transient errors for an operation."""
        if self.waf_challenge:
            raise WafChallengeError(budget_key, 403, now + timedelta(hours=6))
        if self.auth_failure:
            if self.auth_failure_status not in {401, 403}:
                raise ValueError(
                    f"auth_failure_status must be 401 or 403, got {self.auth_failure_status!r}"
                )
            raise AuthFailedError(budget_key, self.auth_failure_status)
        if operation in self.transient_error_on:
            raise ProviderTransientError(f"Injected transient error on {operation}")
