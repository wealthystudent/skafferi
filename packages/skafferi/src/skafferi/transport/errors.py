# SPDX-License-Identifier: Apache-2.0

"""Typed exception hierarchy for skafferi.transport."""

from datetime import datetime


class TransportError(Exception):
    """Base error for all transport-level failures."""


class ForbiddenPathError(TransportError):
    """Raised when a URL path, query, or mutation violates allowlist or denylist policy."""

    def __init__(self, budget_key: str, path: str, reason: str = "") -> None:
        self.budget_key = budget_key
        self.path = path
        self.reason = reason
        detail = f": {reason}" if reason else ""
        super().__init__(f"Forbidden request path for {budget_key!r}: {path!r}{detail}")


class ForbiddenHostError(TransportError):
    """Raised when a request target host, scheme, origin, or resolved IP is disallowed."""

    def __init__(self, host: str, reason: str = "") -> None:
        self.host = host
        self.reason = reason
        detail = f": {reason}" if reason else ""
        super().__init__(f"Forbidden host {host!r}{detail}")


class ForbiddenRedirectError(TransportError):
    """Raised when a redirect is forbidden (mutation redirect, cross-origin cookies, hop cap)."""

    def __init__(self, method: str, target: str) -> None:
        self.method = method
        self.target = target
        super().__init__(f"Forbidden redirect on {method} to {target!r}")


class BudgetExhaustedError(TransportError):
    """Raised when a transport budget window or Retry-After cap blocks the request."""

    def __init__(
        self,
        budget_key: str,
        lane: str,
        window: str,
        retry_after_seconds: int,
    ) -> None:
        self.budget_key = budget_key
        self.lane = lane
        self.window = window
        self.retry_after_seconds = retry_after_seconds
        super().__init__(
            f"Budget exhausted for {budget_key!r} (lane={lane}, window={window}, "
            f"retry_after={retry_after_seconds}s)"
        )


class WafChallengeError(TransportError):
    """Raised when an explicit WAF/bot-challenge trips the 6-hour circuit breaker."""

    def __init__(
        self,
        budget_key: str,
        status_code: int,
        retry_after_utc: datetime,
    ) -> None:
        self.budget_key = budget_key
        self.status_code = status_code
        self.retry_after_utc = retry_after_utc
        super().__init__(
            f"WAF challenge ({status_code}) for {budget_key!r}; "
            f"halted until {retry_after_utc.isoformat()}"
        )


class AuthFailedError(TransportError):
    """Raised on hard-stop 401/403 authentication failure."""

    def __init__(self, budget_key: str, status_code: int) -> None:
        self.budget_key = budget_key
        self.status_code = status_code
        super().__init__(f"Authentication failed ({status_code}) for {budget_key!r}")


class ResponseTooLargeError(TransportError):
    """Raised when a response body exceeds policy.max_response_bytes."""

    def __init__(self, budget_key: str, max_bytes: int) -> None:
        self.budget_key = budget_key
        self.max_bytes = max_bytes
        super().__init__(f"Response exceeded max_response_bytes ({max_bytes}) for {budget_key!r}")


class TransportHttpError(TransportError):
    """Raised for transport-layer HTTP errors not handled by specialized exceptions."""

    def __init__(self, status_code: int, message: str = "") -> None:
        self.status_code = status_code
        self.message = message
        detail = f": {message}" if message else ""
        super().__init__(f"Transport HTTP error {status_code}{detail}")


class TransportNetworkError(TransportError):
    """Raised for transient network, timeout, TLS, or protocol failures."""

    def __init__(self, budget_key: str, message: str = "") -> None:
        self.budget_key = budget_key
        self.message = message
        detail = f": {message}" if message else ""
        super().__init__(f"Transport network error for {budget_key!r}{detail}")
