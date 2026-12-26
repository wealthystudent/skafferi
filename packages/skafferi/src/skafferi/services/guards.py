# SPDX-License-Identifier: Apache-2.0

"""Service guards: reentrant turn lock, sentinel check, live [limits], and action_log."""

import asyncio
import contextvars
import fcntl
import hashlib
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import date, datetime
from pathlib import Path
from typing import TypeVar
from zoneinfo import ZoneInfo

from skafferi.clock import Clock
from skafferi.config.home import Home, is_file_decommissioned, read_decommission_file
from skafferi.config.model import LimitsConfig, LiveLimitsReader
from skafferi.config.precedence import ConfigError
from skafferi.identity.cart_contract import LimitsSnapshot
from skafferi.identity.ids import HouseholdId
from skafferi.store.db import Database
from skafferi.store.domain_repo import upsert_inbox_item
from skafferi.store.ops import ActorKind, canonical_args_sha256, record_action_log

T = TypeVar("T")

_TURN_LOCK_DEPTH: contextvars.ContextVar[int] = contextvars.ContextVar(
    "skafferi_turn_lock_depth", default=0
)


class ServiceError(RuntimeError):
    """Typed domain/application error with machine-readable error code."""

    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        details: Mapping[str, object] | None = None,
    ) -> None:
        super().__init__(message or code)
        self.code = code
        self.details: dict[str, object] = dict(details) if details is not None else {}


class TurnLock:
    """Per-household advisory flock + asyncio.Lock, reentrant via ContextVar."""

    def __init__(self, lock_path: Path) -> None:
        self._lock_path = lock_path
        self._async_lock = asyncio.Lock()

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[None]:
        depth = _TURN_LOCK_DEPTH.get()
        if depth > 0:
            token = _TURN_LOCK_DEPTH.set(depth + 1)
            try:
                yield
            finally:
                _TURN_LOCK_DEPTH.reset(token)
            return

        async with self._async_lock:
            self._lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(self._lock_path.parent, 0o700)
            flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(self._lock_path, flags, 0o600)
            try:
                os.fchmod(fd, 0o600)
                await asyncio.to_thread(fcntl.flock, fd, fcntl.LOCK_EX)
                token = _TURN_LOCK_DEPTH.set(1)
                try:
                    yield
                finally:
                    _TURN_LOCK_DEPTH.reset(token)
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


class ServiceGuards:
    """Centralized guard enforcing turn lock, sentinel, stat-cached [limits], and action_log."""

    def __init__(
        self,
        *,
        home: Home,
        db: Database,
        clock: Clock,
        limits_reader: LiveLimitsReader,
        household_id: HouseholdId,
        timezone: ZoneInfo,
    ) -> None:
        self._home = home
        self._db = db
        self._clock = clock
        self._limits_reader = limits_reader
        self._household_id = household_id
        self._timezone = timezone
        self._turn_lock = TurnLock(home.run_dir / f"turn-{household_id}.lock")

    @property
    def household_id(self) -> HouseholdId:
        return self._household_id

    @property
    def timezone(self) -> ZoneInfo:
        return self._timezone

    @property
    def clock(self) -> Clock:
        return self._clock

    @property
    def turn_lock(self) -> TurnLock:
        return self._turn_lock

    def is_decommissioned(self) -> tuple[bool, str]:
        """Check $SKAFFERI_HOME/DECOMMISSIONED and SQLite instance_state.state (Spec 01 §4.3)."""
        if is_file_decommissioned(self._home):
            try:
                marker = read_decommission_file(self._home)
                hint = marker.moved_to_hint if marker is not None else ""
            except ConfigError:
                hint = ""
            return True, hint
        inst = self._db.read_instance_state()
        if inst.state == "decommissioned":
            return True, inst.moved_to_hint or ""
        return False, ""

    def read_limits_config(self) -> LimitsConfig:
        """Read stat-cached [limits] from config.toml (always fails closed)."""
        return self._limits_reader.read()

    def snapshot_limits(self, *, now: datetime | None = None) -> LimitsSnapshot:
        """Build LimitsSnapshot combining sentinel + live [limits], logging invalid-limits inbox."""
        decomm, hint = self.is_decommissioned()
        cfg = self.read_limits_config()
        if cfg.halted_reason == "config.limits_invalid" and self._db.mode == "rw":
            at = now if now is not None else self._clock.now()
            fp = hashlib.sha256(b"config.limits_invalid").hexdigest()[:24]
            upsert_inbox_item(
                self._db,
                household_id=self._household_id,
                item_id="config:limits_invalid",
                fingerprint=fp,
                level="error",
                kind="config_error",
                notify_tag="skafferi-config-limits",
                error_code="config.limits_invalid",
                now=at,
            )
        return LimitsSnapshot(
            enabled=cfg.enabled and not decomm,
            halted_reason=hint if decomm else cfg.halted_reason,
            max_cart_amount=cfg.max_cart_amount,
            max_line_quantity=cfg.max_line_quantity,
            decommissioned=decomm,
        )

    async def run_mutating(
        self,
        *,
        actor: ActorKind,
        scope: str | None,
        tool_or_job: str,
        handler: Callable[[datetime, date, LimitsSnapshot], Awaitable[T]],
        args_for_hash: Mapping[str, object] | None = None,
        idempotency_key: str | None = None,
        allow_when_kill_switched: bool = False,
        summarize: Callable[[T], Mapping[str, object]] | None = None,
    ) -> T:
        """Execute a mutating operation under turn lock, sentinel, kill-switch, and action_log."""
        started_mono = self._clock.monotonic()
        args_sha = canonical_args_sha256(args_for_hash) if args_for_hash is not None else None
        async with self._turn_lock.acquire():
            now = self._clock.now()
            on = now.astimezone(self._timezone).date()
            decomm, hint = self.is_decommissioned()
            if decomm:
                self._log_action(
                    actor=actor,
                    scope=scope,
                    tool_or_job=tool_or_job,
                    mutating=True,
                    ok=False,
                    error_code="instance.decommissioned",
                    idempotency_key=idempotency_key,
                    args_sha256=args_sha,
                    summary={"moved_to": hint},
                    duration_ms=int((self._clock.monotonic() - started_mono) * 1000),
                    now=now,
                )
                raise ServiceError(
                    "instance.decommissioned",
                    f"Installation is decommissioned ({hint})"
                    if hint
                    else "Installation is decommissioned",
                    details={"moved_to": hint},
                )

            limits = self.snapshot_limits(now=now)
            if not limits.enabled and not allow_when_kill_switched:
                self._log_action(
                    actor=actor,
                    scope=scope,
                    tool_or_job=tool_or_job,
                    mutating=True,
                    ok=False,
                    error_code="blocked_kill_switch",
                    idempotency_key=idempotency_key,
                    args_sha256=args_sha,
                    summary={"halted_reason": limits.halted_reason},
                    duration_ms=int((self._clock.monotonic() - started_mono) * 1000),
                    now=now,
                )
                raise ServiceError(
                    "blocked_kill_switch",
                    limits.halted_reason or "Automated mutations are disabled by [limits]",
                    details={"halted_reason": limits.halted_reason},
                )

            try:
                result = await handler(now, on, limits)
            except ServiceError as exc:
                self._log_action(
                    actor=actor,
                    scope=scope,
                    tool_or_job=tool_or_job,
                    mutating=True,
                    ok=False,
                    error_code=exc.code,
                    idempotency_key=idempotency_key,
                    args_sha256=args_sha,
                    summary=exc.details,
                    duration_ms=int((self._clock.monotonic() - started_mono) * 1000),
                    now=now,
                )
                raise
            except Exception as exc:
                self._log_action(
                    actor=actor,
                    scope=scope,
                    tool_or_job=tool_or_job,
                    mutating=True,
                    ok=False,
                    error_code=type(exc).__name__,
                    idempotency_key=idempotency_key,
                    args_sha256=args_sha,
                    summary={"error": type(exc).__name__},
                    duration_ms=int((self._clock.monotonic() - started_mono) * 1000),
                    now=now,
                )
                raise

            summary = summarize(result) if summarize is not None else {"ok": True}
            self._log_action(
                actor=actor,
                scope=scope,
                tool_or_job=tool_or_job,
                mutating=True,
                ok=True,
                error_code=None,
                idempotency_key=idempotency_key,
                args_sha256=args_sha,
                summary=summary,
                duration_ms=int((self._clock.monotonic() - started_mono) * 1000),
                now=now,
            )
            return result

    def _log_action(
        self,
        *,
        actor: ActorKind,
        scope: str | None,
        tool_or_job: str,
        mutating: bool,
        ok: bool,
        error_code: str | None,
        idempotency_key: str | None,
        args_sha256: str | None,
        summary: Mapping[str, object] | None,
        duration_ms: int,
        now: datetime,
    ) -> None:
        if self._db.mode != "rw":
            return
        record_action_log(
            self._db,
            household_id=self._household_id,
            actor=actor,
            scope=scope,
            tool_or_job=tool_or_job,
            mutating=mutating,
            ok=ok,
            error_code=error_code,
            idempotency_key=idempotency_key,
            args_sha256=args_sha256,
            result_summary=summary,
            duration_ms=duration_ms,
            created_at=now,
        )
