# SPDX-License-Identifier: Apache-2.0

"""Per-token_id sliding-window rate limiter for MCP calls (Spec 04 §5.4)."""

import math
from collections import deque

from skafferi.clock import Clock

_WINDOW_SECONDS = 60.0


class McpRateLimiter:
    """Sliding 60s window rate limiter keyed by token_id (or 'stdio:local')."""

    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._all_calls: dict[str, deque[float]] = {}
        self._mutations: dict[str, deque[float]] = {}

    def check_and_record(
        self,
        bucket_key: str,
        *,
        mutating: bool,
        max_calls_per_minute: int,
        max_mutations_per_minute: int,
    ) -> tuple[bool, int]:
        """Return (allowed, retry_after_seconds) and record the call if allowed."""
        now_m = self._clock.monotonic()
        cutoff = now_m - _WINDOW_SECONDS

        all_q = self._all_calls.setdefault(bucket_key, deque())
        while all_q and all_q[0] <= cutoff:
            all_q.popleft()

        mut_q = self._mutations.setdefault(bucket_key, deque())
        while mut_q and mut_q[0] <= cutoff:
            mut_q.popleft()

        if len(all_q) >= max(1, max_calls_per_minute):
            wait_s = max(1, math.ceil(_WINDOW_SECONDS - (now_m - all_q[0])))
            return False, wait_s

        if mutating and len(mut_q) >= max(1, max_mutations_per_minute):
            wait_s = max(1, math.ceil(_WINDOW_SECONDS - (now_m - mut_q[0])))
            return False, wait_s

        all_q.append(now_m)
        if mutating:
            mut_q.append(now_m)
        return True, 0
