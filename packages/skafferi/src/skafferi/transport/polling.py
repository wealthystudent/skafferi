# SPDX-License-Identifier: Apache-2.0

"""Adaptive cycle-gated polling phase state machine and cadence table."""

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from typing import Final, Literal
from zoneinfo import ZoneInfo

from skafferi.clock import format_utc, parse_utc

PollingTask = Literal["cart", "orders", "slots", "catalogue", "calendar"]

WAF_HALT_HOURS: Final[int] = 6
DEFAULT_TRANSIENT_BACKOFF_MINUTES: Final[int] = 15


class PollingPhase(StrEnum):
    IDLE_POST_DELIVERY = "idle_post_delivery"
    PLANNING_OPEN = "planning_open"
    DEADLINE_APPROACHING = "deadline_approaching"
    ORDER_AMENDABLE = "order_amendable"
    ORDER_IN_FLIGHT = "order_in_flight"
    QUIET_HOURS = "quiet_hours"
    AUTH_OR_WAF_HALTED = "auth_or_waf_halted"


@dataclass(frozen=True, slots=True)
class PollTaskState:
    """Serialized state held inside poll_state.detail_json (Spec 04 §2.4)."""

    phase: PollingPhase
    next_due_at: datetime | None = None
    unchanged_streak: int = 0
    backoff_until: datetime | None = None
    last_run_at: datetime | None = None
    etag_meta: Mapping[str, str] = field(default_factory=dict)
    extra: Mapping[str, object] = field(default_factory=dict)


def _parse_opt_utc(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return parse_utc(raw)
    except ValueError:
        return None


_HALT_ERROR_CODES: Final[frozenset[str]] = frozenset(
    {"transport.waf_blocked", "transport.auth_failed", "provider.auth_failed"}
)


def parse_poll_detail_json(
    detail_json: str,
    *,
    error_code: str | None = None,
) -> PollTaskState:
    """Parse poll_state.detail_json into a PollTaskState (fail-closed on halt error_codes)."""
    try:
        raw: object = json.loads(detail_json) if detail_json.strip() else {}
    except json.JSONDecodeError:
        raw = {}
    if not isinstance(raw, dict):
        raw = {}

    fallback_phase = (
        PollingPhase.AUTH_OR_WAF_HALTED
        if error_code in _HALT_ERROR_CODES
        else PollingPhase.PLANNING_OPEN
    )
    phase_raw = raw.get("phase")
    try:
        phase = PollingPhase(str(phase_raw)) if phase_raw is not None else fallback_phase
    except ValueError:
        phase = fallback_phase

    streak_raw = raw.get("unchanged_streak", 0)
    unchanged_streak = (
        streak_raw
        if isinstance(streak_raw, int) and not isinstance(streak_raw, bool) and streak_raw >= 0
        else 0
    )

    etag_raw = raw.get("etag_meta")
    etag_meta: dict[str, str] = {}
    if isinstance(etag_raw, dict):
        etag_meta = {str(k): str(v) for k, v in etag_raw.items() if isinstance(v, str)}

    reserved = {
        "phase",
        "next_due_at",
        "unchanged_streak",
        "backoff_until",
        "last_run_at",
        "etag_meta",
    }
    extra = {str(k): v for k, v in raw.items() if k not in reserved}

    return PollTaskState(
        phase=phase,
        next_due_at=_parse_opt_utc(raw.get("next_due_at")),
        unchanged_streak=unchanged_streak,
        backoff_until=_parse_opt_utc(raw.get("backoff_until")),
        last_run_at=_parse_opt_utc(raw.get("last_run_at")),
        etag_meta=etag_meta,
        extra=extra,
    )


def format_poll_detail_json(state: PollTaskState) -> str:
    """Serialize PollTaskState deterministically for poll_state.detail_json."""
    payload: dict[str, object] = {
        "phase": state.phase.value,
        "next_due_at": format_utc(state.next_due_at) if state.next_due_at is not None else None,
        "unchanged_streak": state.unchanged_streak,
        "backoff_until": (
            format_utc(state.backoff_until) if state.backoff_until is not None else None
        ),
        "last_run_at": format_utc(state.last_run_at) if state.last_run_at is not None else None,
        "etag_meta": dict(sorted(state.etag_meta.items())),
    }
    for key in sorted(state.extra):
        if key not in payload:
            payload[key] = state.extra[key]
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def is_task_due(
    state: PollTaskState | None,
    *,
    phase: PollingPhase,
    task: PollingTask,
    now: datetime,
    cart_minutes: int = 10,
    orders_minutes: int = 60,
    catalogue_hours: int = 12,
    calendar_minutes: int = 60,
    cart_empty: bool = False,
) -> bool:
    """Return True iff `task` is allowed and due to run at `now`."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    cadence = cadence_minutes(
        phase,
        task,
        cart_minutes=cart_minutes,
        orders_minutes=orders_minutes,
        catalogue_hours=catalogue_hours,
        calendar_minutes=calendar_minutes,
        unchanged_streak=(
            state.unchanged_streak if state is not None and state.phase is phase else 0
        ),
        cart_empty=cart_empty,
    )
    if cadence is None:
        return False
    if state is None:
        return True
    if (
        state.phase is PollingPhase.AUTH_OR_WAF_HALTED
        and task != "calendar"
        and (state.backoff_until is None or now < state.backoff_until)
    ):
        return False
    if state.backoff_until is not None and now < state.backoff_until:
        return False

    effective_due = state.next_due_at
    if state.phase is not phase and state.last_run_at is not None:
        recomputed = state.last_run_at.astimezone(UTC) + timedelta(minutes=cadence)
        effective_due = recomputed if effective_due is None else min(effective_due, recomputed)
    return not (effective_due is not None and now < effective_due)


def advance_poll_success(
    previous: PollTaskState | None,
    *,
    phase: PollingPhase,
    task: PollingTask,
    now: datetime,
    changed: bool,
    cart_minutes: int = 10,
    orders_minutes: int = 60,
    catalogue_hours: int = 12,
    calendar_minutes: int = 60,
    cart_empty: bool = False,
    etag_meta: Mapping[str, str] | None = None,
    extra: Mapping[str, object] | None = None,
) -> PollTaskState:
    """Compute the next PollTaskState after a successful poll."""
    prev_streak = previous.unchanged_streak if previous is not None else 0
    new_streak = 0 if changed else prev_streak + 1
    cadence = cadence_minutes(
        phase,
        task,
        cart_minutes=cart_minutes,
        orders_minutes=orders_minutes,
        catalogue_hours=catalogue_hours,
        calendar_minutes=calendar_minutes,
        unchanged_streak=new_streak,
        cart_empty=cart_empty,
    )
    now_utc = now.astimezone(UTC)
    next_due = now_utc + timedelta(minutes=cadence) if cadence is not None else None
    merged_etag = (
        dict(etag_meta)
        if etag_meta is not None
        else (dict(previous.etag_meta) if previous is not None else {})
    )
    merged_extra = (
        dict(extra) if extra is not None else (dict(previous.extra) if previous is not None else {})
    )
    return PollTaskState(
        phase=phase,
        next_due_at=next_due,
        unchanged_streak=new_streak,
        backoff_until=None,
        last_run_at=now_utc,
        etag_meta=merged_etag,
        extra=merged_extra,
    )


def advance_poll_backoff(
    previous: PollTaskState | None,
    *,
    phase: PollingPhase,
    now: datetime,
    retry_after_seconds: int | None = None,
) -> PollTaskState:
    """Compute the next PollTaskState after a transient or rate-limit backoff."""
    wait_seconds = (
        retry_after_seconds
        if retry_after_seconds is not None and retry_after_seconds > 0
        else DEFAULT_TRANSIENT_BACKOFF_MINUTES * 60
    )
    now_utc = now.astimezone(UTC)
    until = now_utc + timedelta(seconds=wait_seconds)
    return PollTaskState(
        phase=phase,
        next_due_at=until,
        unchanged_streak=previous.unchanged_streak if previous is not None else 0,
        backoff_until=until,
        last_run_at=now_utc,
        etag_meta=dict(previous.etag_meta) if previous is not None else {},
        extra=dict(previous.extra) if previous is not None else {},
    )


def advance_auth_or_waf_halt(
    previous: PollTaskState | None,
    *,
    now: datetime,
    retry_after_utc: datetime | None = None,
) -> PollTaskState:
    """Transition a task into AuthOrWafHalted (>= 6h on WAF, or until auth recovery)."""
    now_utc = now.astimezone(UTC)
    until = retry_after_utc.astimezone(UTC) if retry_after_utc is not None else None
    if until is not None:
        min_waf_until = now_utc + timedelta(hours=WAF_HALT_HOURS)
        if until < min_waf_until:
            until = min_waf_until
    return PollTaskState(
        phase=PollingPhase.AUTH_OR_WAF_HALTED,
        next_due_at=until,
        unchanged_streak=previous.unchanged_streak if previous is not None else 0,
        backoff_until=until,
        last_run_at=now_utc,
        etag_meta=dict(previous.etag_meta) if previous is not None else {},
        extra=dict(previous.extra) if previous is not None else {},
    )


def clear_auth_or_waf_halt(
    previous: PollTaskState | None,
    *,
    phase: PollingPhase,
    now: datetime,
) -> PollTaskState:
    """Clear AuthOrWafHalted after operator `skafferi auth test` succeeds."""
    return PollTaskState(
        phase=phase,
        next_due_at=now.astimezone(UTC),
        unchanged_streak=0,
        backoff_until=None,
        last_run_at=previous.last_run_at if previous is not None else None,
        etag_meta=dict(previous.etag_meta) if previous is not None else {},
        extra=dict(previous.extra) if previous is not None else {},
    )


def parse_active_hours(window: str) -> tuple[time, time]:
    """Parse 'HH:MM-HH:MM' into (start_time, end_time)."""
    parts = window.strip().split("-")
    if len(parts) != 2:
        raise ValueError(f"Invalid active_hours window: {window!r}")
    start_raw, end_raw = parts[0].strip(), parts[1].strip()
    return (time.fromisoformat(start_raw), time.fromisoformat(end_raw))


def is_within_active_hours(local_time: time, active_start: time, active_end: time) -> bool:
    """Return True if local_time lies in [active_start, active_end)."""
    if active_start == active_end:
        return True
    if active_start < active_end:
        return active_start <= local_time < active_end
    return local_time >= active_start or local_time < active_end


def cadence_minutes(
    phase: PollingPhase,
    task: PollingTask,
    *,
    cart_minutes: int = 10,
    orders_minutes: int = 60,
    catalogue_hours: int = 12,
    calendar_minutes: int = 60,
    unchanged_streak: int = 0,
    cart_empty: bool = False,
) -> int | None:
    """Return polling cadence in minutes for (phase, task), or None when paused/stopped."""
    catalogue_minutes = catalogue_hours * 60

    if phase is PollingPhase.QUIET_HOURS:
        return None

    if phase is PollingPhase.AUTH_OR_WAF_HALTED:
        return calendar_minutes if task == "calendar" else None

    if task == "calendar":
        return calendar_minutes

    if phase is PollingPhase.IDLE_POST_DELIVERY:
        if task == "cart":
            return None if cart_empty else 240
        if task == "orders":
            return 360
        if task == "slots":
            return 720
        return 1440  # catalogue

    if phase is PollingPhase.PLANNING_OPEN:
        if task == "cart":
            return max(cart_minutes, 30) if unchanged_streak >= 3 else cart_minutes
        if task == "orders":
            return orders_minutes
        if task == "slots":
            return 240
        return catalogue_minutes

    if phase is PollingPhase.DEADLINE_APPROACHING:
        if task == "cart":
            return min(cart_minutes, 10)
        if task in ("orders", "slots"):
            return 30
        return 120  # catalogue

    if phase is PollingPhase.ORDER_AMENDABLE:
        if task in ("cart", "orders"):
            return 30
        if task == "slots":
            return None
        return catalogue_minutes

    # PollingPhase.ORDER_IN_FLIGHT
    if task == "orders":
        return 240
    if task == "catalogue":
        return 1440
    return None


def compute_phase(
    *,
    now: datetime,
    tz: ZoneInfo,
    auth_or_waf_halted: bool = False,
    has_placed_order: bool = False,
    order_cutoff_at: datetime | None = None,
    order_occurred_on: date | None = None,
    next_cutoff_at: datetime | None = None,
    cycle_open: bool = False,
    cart_non_empty: bool = False,
    active_hours: str = "07:00-22:00",
    deadline_window_hours: int = 12,
    settled_after_days: int = 3,
) -> PollingPhase:
    """Deterministically compute the active PollingPhase from current cycle and order state."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")

    if auth_or_waf_halted:
        return PollingPhase.AUTH_OR_WAF_HALTED

    local_now = now.astimezone(tz)

    if has_placed_order:
        if order_cutoff_at is not None and now < order_cutoff_at:
            return PollingPhase.ORDER_AMENDABLE
        if order_occurred_on is not None:
            if local_now.date() < order_occurred_on + timedelta(days=settled_after_days):
                return PollingPhase.ORDER_IN_FLIGHT
        elif order_cutoff_at is not None and now >= order_cutoff_at:
            return PollingPhase.ORDER_IN_FLIGHT

    if next_cutoff_at is not None:
        deadline_start = next_cutoff_at - timedelta(hours=deadline_window_hours)
        if deadline_start <= now < next_cutoff_at:
            return PollingPhase.DEADLINE_APPROACHING

    if cycle_open or cart_non_empty:
        active_start, active_end = parse_active_hours(active_hours)
        if not is_within_active_hours(local_now.time(), active_start, active_end):
            return PollingPhase.QUIET_HOURS
        return PollingPhase.PLANNING_OPEN

    return PollingPhase.IDLE_POST_DELIVERY
