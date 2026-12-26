# SPDX-License-Identifier: Apache-2.0

"""SQLite persistence for cycle-gated poll_state, durable WAF/auth halts, and capability probes."""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

from skafferi.clock import format_utc, parse_utc
from skafferi.identity.ids import HouseholdId, StoreKey
from skafferi.store.db import Database, DatabaseError
from skafferi.store.sql import (
    SQL_INBOX_ERROR_DEDUP,
    SQL_INBOX_ITEM_UPSERT,
    SQL_POLL_STATE_SELECT,
    SQL_POLL_STATE_UPSERT,
)
from skafferi.transport.polling import (
    PollingPhase,
    PollTaskState,
    advance_auth_or_waf_halt,
    clear_auth_or_waf_halt,
    format_poll_detail_json,
    parse_poll_detail_json,
)

STORE_POLL_TASKS: Final[tuple[str, ...]] = ("cart", "orders", "slots", "catalogue")
ERROR_DEDUP_DAYS: Final[int] = 7


@dataclass(frozen=True, slots=True)
class PollStateRecord:
    household_id: HouseholdId
    task_key: str
    ok: bool
    last_run_at: datetime
    last_ok_at: datetime | None
    duration_ms: int | None
    error_code: str | None
    detail_json: str

    def task_state(self) -> PollTaskState:
        return parse_poll_detail_json(self.detail_json, error_code=self.error_code)


def capability_probe_task_key(store_key: StoreKey, capability: str) -> str:
    """Return canonical poll_state task_key for dynamic capability probes (Spec 04 §1.4)."""
    cleaned = capability.strip()
    if not cleaned:
        raise ValueError("capability must be non-empty")
    return f"probe:{store_key}:{cleaned}"


def store_poll_task_keys(store_key: StoreKey) -> tuple[str, ...]:
    """Return all store-scoped poll_state task keys (calendar remains strictly separate)."""
    return tuple(f"{task}:{store_key}" for task in STORE_POLL_TASKS)


def load_poll_record(
    db: Database,
    household_id: HouseholdId,
    task_key: str,
) -> PollStateRecord | None:
    """Load a poll_state row for (household_id, task_key), or None if never recorded."""
    row = db.connection.execute(SQL_POLL_STATE_SELECT, (str(household_id), task_key)).fetchone()
    if row is None:
        return None
    return PollStateRecord(
        household_id=HouseholdId(str(row[0])),
        task_key=str(row[1]),
        ok=bool(int(row[2])),
        last_run_at=parse_utc(str(row[3])),
        last_ok_at=parse_utc(str(row[4])) if row[4] is not None else None,
        duration_ms=int(row[5]) if row[5] is not None else None,
        error_code=str(row[6]) if row[6] is not None else None,
        detail_json=str(row[7]),
    )


def save_poll_state(
    db: Database,
    *,
    household_id: HouseholdId,
    task_key: str,
    ok: bool,
    now: datetime,
    state: PollTaskState,
    duration_ms: int | None = None,
    error_code: str | None = None,
) -> PollStateRecord:
    """Persist a cycle-gated PollTaskState row inside a transaction."""
    now_iso = format_utc(now)
    last_ok_iso = now_iso if ok else None
    detail_json = format_poll_detail_json(state)
    with db.transaction() as conn:
        conn.execute(
            SQL_POLL_STATE_UPSERT,
            (
                str(household_id),
                task_key,
                1 if ok else 0,
                now_iso,
                last_ok_iso,
                duration_ms,
                error_code,
                detail_json,
            ),
        )
    loaded = load_poll_record(db, household_id, task_key)
    if loaded is None:
        raise DatabaseError(f"Failed to reload saved poll_state row for {task_key!r}")
    return loaded


def record_provider_halt(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    now: datetime,
    error_code: str,
    retry_after_utc: datetime | None = None,
    deadline_within_halt: bool = False,
) -> tuple[PollStateRecord, ...]:
    """Halt all store-scoped poll tasks (leaving calendar unaffected) and raise one inbox alert."""
    now_iso = format_utc(now)
    dedup_since = format_utc(now - timedelta(days=ERROR_DEDUP_DAYS))
    task_keys = store_poll_task_keys(store_key)

    with db.transaction() as conn:
        for task_key in task_keys:
            prev_row = conn.execute(SQL_POLL_STATE_SELECT, (str(household_id), task_key)).fetchone()
            prev_state = parse_poll_detail_json(str(prev_row[7])) if prev_row is not None else None
            halted = advance_auth_or_waf_halt(
                prev_state,
                now=now,
                retry_after_utc=retry_after_utc,
            )
            conn.execute(
                SQL_POLL_STATE_UPSERT,
                (
                    str(household_id),
                    task_key,
                    0,
                    now_iso,
                    None,
                    None,
                    error_code,
                    format_poll_detail_json(halted),
                ),
            )

        # F2 7-day error dedup before raising inbox alert.
        already = conn.execute(
            SQL_INBOX_ERROR_DEDUP, (str(household_id), error_code, dedup_since)
        ).fetchone()
        if already is None:
            safe_store = "".join(ch for ch in str(store_key).lower() if ch.isalnum()) or "store"
            item_id = f"halt:{store_key}:{error_code}"
            fp = hashlib.sha256(
                f"{household_id}:{store_key}:{error_code}:{deadline_within_halt}".encode()
            ).hexdigest()[:32]
            kind = "transport_halt_urgent" if deadline_within_halt else "transport_halt"
            notify_tag = f"skafferi-halt-{safe_store}"
            conn.execute(
                SQL_INBOX_ITEM_UPSERT,
                (
                    str(household_id),
                    item_id,
                    fp,
                    "error",
                    kind,
                    notify_tag,
                    error_code,
                    now_iso,
                ),
            )

    records: list[PollStateRecord] = []
    for task_key in task_keys:
        rec = load_poll_record(db, household_id, task_key)
        if rec is None:
            raise DatabaseError(f"Failed to reload halted poll_state row for {task_key!r}")
        records.append(rec)
    return tuple(records)


def clear_provider_halt(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    phase: PollingPhase,
    now: datetime,
) -> tuple[PollStateRecord, ...]:
    """Clear AuthOrWafHalted across all store poll tasks after operator recovery."""
    now_iso = format_utc(now)
    task_keys = store_poll_task_keys(store_key)
    with db.transaction() as conn:
        for task_key in task_keys:
            prev_row = conn.execute(SQL_POLL_STATE_SELECT, (str(household_id), task_key)).fetchone()
            prev_state = parse_poll_detail_json(str(prev_row[7])) if prev_row is not None else None
            cleared = clear_auth_or_waf_halt(prev_state, phase=phase, now=now)
            conn.execute(
                SQL_POLL_STATE_UPSERT,
                (
                    str(household_id),
                    task_key,
                    1,
                    now_iso,
                    now_iso,
                    None,
                    None,
                    format_poll_detail_json(cleared),
                ),
            )
    records: list[PollStateRecord] = []
    for task_key in task_keys:
        rec = load_poll_record(db, household_id, task_key)
        if rec is None:
            raise DatabaseError(f"Failed to reload cleared poll_state row for {task_key!r}")
        records.append(rec)
    return tuple(records)


def is_provider_halted(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    now: datetime,
) -> tuple[bool, datetime | None]:
    """Return (halted, backoff_until) across store tasks from durable poll_state."""
    now_utc = now.astimezone(UTC)
    max_until: datetime | None = None
    indefinite_halt = False

    for task_key in store_poll_task_keys(store_key):
        rec = load_poll_record(db, household_id, task_key)
        if rec is None:
            continue
        state = rec.task_state()
        if state.phase is not PollingPhase.AUTH_OR_WAF_HALTED:
            continue
        if state.backoff_until is None:
            indefinite_halt = True
        elif now_utc < state.backoff_until and (
            max_until is None or state.backoff_until > max_until
        ):
            max_until = state.backoff_until

    if indefinite_halt:
        return True, max_until
    if max_until is not None:
        return True, max_until
    return False, None


class SqliteWafBreaker:
    """Durable WafBreakerStore backed by SQLite poll_state so 6h WAF halts survive restarts."""

    def __init__(
        self,
        db: Database,
        *,
        household_id: HouseholdId,
        store_key: StoreKey,
    ) -> None:
        self._db = db
        self._household_id = household_id
        self._store_key = store_key

    def _task_key(self, budget_key: str) -> str:
        return f"waf:{budget_key}"

    def get_blocked_until(self, budget_key: str, now: datetime) -> datetime | None:
        now_utc = now.astimezone(UTC)
        rec = load_poll_record(self._db, self._household_id, self._task_key(budget_key))
        if rec is not None:
            state = rec.task_state()
            if (
                state.phase is PollingPhase.AUTH_OR_WAF_HALTED
                and state.backoff_until is not None
                and now_utc < state.backoff_until
            ):
                return state.backoff_until
        halted, until = is_provider_halted(
            self._db,
            household_id=self._household_id,
            store_key=self._store_key,
            now=now,
        )
        if halted and until is not None and now_utc < until:
            return until
        return None

    def set_blocked_until(self, budget_key: str, blocked_until: datetime, now: datetime) -> None:
        state = advance_auth_or_waf_halt(None, now=now, retry_after_utc=blocked_until)
        save_poll_state(
            self._db,
            household_id=self._household_id,
            task_key=self._task_key(budget_key),
            ok=False,
            now=now,
            state=state,
            error_code="transport.waf_blocked",
        )
        record_provider_halt(
            self._db,
            household_id=self._household_id,
            store_key=self._store_key,
            now=now,
            error_code="transport.waf_blocked",
            retry_after_utc=blocked_until,
        )


def save_capability_probe(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    capability: str,
    ok: bool,
    detail: Mapping[str, object],
    checked_at: datetime,
) -> PollStateRecord:
    """Persist a dynamic capability probe outcome in poll_state (Spec 04 §1.4)."""
    task_key = capability_probe_task_key(store_key, capability)
    now_iso = format_utc(checked_at)
    last_ok_iso = now_iso if ok else None
    detail_json = json.dumps(dict(detail), ensure_ascii=False, sort_keys=True, default=str)
    with db.transaction() as conn:
        conn.execute(
            SQL_POLL_STATE_UPSERT,
            (
                str(household_id),
                task_key,
                1 if ok else 0,
                now_iso,
                last_ok_iso,
                None,
                None if ok else "provider.probe_failed",
                detail_json,
            ),
        )
    loaded = load_poll_record(db, household_id, task_key)
    if loaded is None:
        raise DatabaseError(f"Failed to reload saved poll_state row for {task_key!r}")
    return loaded


def is_capability_probed_ok(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    capability: str,
) -> bool:
    """Return True iff the dynamic capability probe passed (poll_state.ok == 1)."""
    record = load_poll_record(db, household_id, capability_probe_task_key(store_key, capability))
    return record is not None and record.ok
