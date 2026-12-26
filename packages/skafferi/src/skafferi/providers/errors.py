# SPDX-License-Identifier: Apache-2.0

"""Typed exception hierarchy for skafferi.providers."""


class ProviderError(Exception):
    """Base error for all provider lifecycle and runtime failures."""


class ProviderApiMismatch(ProviderError):
    """Raised when a provider factory's api_version does not match PROVIDER_API_VERSION."""

    def __init__(self, name: str, found: int, expected: int) -> None:
        self.name = name
        self.found = found
        self.expected = expected
        super().__init__(f"Provider {name!r} exposes api_version={found}, expected {expected}")


class ProviderLoadError(ProviderError):
    """Raised when a provider cannot be discovered, validated, or loaded."""


class ProviderCapabilityUnavailable(ProviderError):
    """Raised when an operation requires a capability the active provider does not offer."""

    def __init__(self, store_key: str, capability: str) -> None:
        self.store_key = store_key
        self.capability = capability
        super().__init__(f"Provider {store_key!r} does not support capability {capability!r}")


class ProviderTransientError(ProviderError):
    """Raised for transient upstream errors (5xx, timeouts); never fabricates unavailability."""


class ProviderAuthError(ProviderError):
    """Raised when provider authentication fails or credentials are missing."""


class ProviderCartDriftError(ProviderError):
    """Raised when live cart quantity drifted from expected_live_milli before writing."""

    def __init__(
        self,
        ref: str,
        *,
        expected_milli: int,
        actual_milli: int,
        scope: str = "slot",
    ) -> None:
        self.ref = ref
        self.expected_milli = expected_milli
        self.actual_milli = actual_milli
        self.scope = scope
        super().__init__(
            f"Live cart quantity drifted for {ref!r} ({scope}): "
            f"expected {expected_milli} milli, observed {actual_milli} milli"
        )
