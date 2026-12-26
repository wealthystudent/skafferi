# SPDX-License-Identifier: Apache-2.0

"""Operational SQLite repositories: api_tokens, action_log, and mcp_idempotency."""

import hashlib
import hmac
import json
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, Literal, cast

from skafferi.clock import format_utc, parse_utc
from skafferi.identity.ids import HouseholdId
from skafferi.store.db import Database
from skafferi.store.sql import (
    SQL_ACTION_LOG_INSERT,
    SQL_ACTION_LOG_LIST_RECENT,
    SQL_ACTION_LOG_PRUNE_OLD,
    SQL_API_TOKEN_GET_BY_HASH,
    SQL_API_TOKEN_INSERT,
    SQL_API_TOKEN_LIST_FOR_HOUSEHOLD,
    SQL_API_TOKEN_REVOKE,
    SQL_API_TOKEN_TOUCH_LAST_USED,
    SQL_MCP_IDEMPOTENCY_GET,
    SQL_MCP_IDEMPOTENCY_INSERT,
    SQL_MCP_IDEMPOTENCY_PRUNE_OLD,
)

TokenScope = Literal["mcp_read", "mcp_default", "mcp_full", "mcp_chat", "mcp_plan", "mcp_retro"]
ActorKind = Literal["mcp", "scheduler", "cli", "system"]

VALID_TOKEN_SCOPES: Final[frozenset[str]] = frozenset(
    {"mcp_read", "mcp_default", "mcp_full", "mcp_chat", "mcp_plan", "mcp_retro"}
)
TOKEN_PREFIX: Final[str] = "skafferi_mcp_"  # noqa: S105
_ACCEPTED_TOKEN_PREFIXES: Final[tuple[str, ...]] = (
    TOKEN_PREFIX,
    "oida_mcp_",
)  # legacy v1 --migrate-tokens hashes use oida_mcp_
TOKEN_TOUCH_INTERVAL_SECONDS: Final[int] = 300


class IdempotencyConflictError(ValueError):
    """Raised when an idempotency key is reused with different canonical arguments."""


@dataclass(frozen=True, slots=True)
class ApiTokenRecord:
    token_id: str
    household_id: HouseholdId
    label: str
    scope: TokenScope
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None
    last_used_at: datetime | None


@dataclass(frozen=True, slots=True)
class ActionLogEntry:
    action_id: int
    household_id: HouseholdId
    actor: ActorKind
    scope: str | None
    tool_or_job: str
    mutating: bool
    ok: bool
    error_code: str | None
    idempotency_key: str | None
    args_sha256: str | None
    result_summary_json: str | None
    duration_ms: int | None
    created_at: datetime


def hash_bearer_token(raw_token: str) -> str:
    """Return hex SHA-256 hash of a raw bearer token."""
    return hashlib.sha256(raw_token.encode()).hexdigest()


def canonical_args_sha256(args: Mapping[str, object]) -> str:
    """Compute a deterministic SHA-256 hex digest over canonical tool arguments."""
    raw = json.dumps(dict(args), ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def create_api_token(
    db: Database,
    *,
    household_id: HouseholdId,
    label: str,
    scope: TokenScope,
    ttl_days: int,
    now: datetime,
) -> tuple[ApiTokenRecord, str]:
    """Mint a scoped bearer token, persisting only its SHA-256 hash (Spec 04 §6.1)."""
    if scope not in VALID_TOKEN_SCOPES:
        raise ValueError(f"Unsupported token scope: {scope!r}")
    if ttl_days < 1:
        raise ValueError(f"ttl_days must be >= 1, got {ttl_days}")
    cleaned_label = label.strip()
    if not cleaned_label:
        raise ValueError("Token label must be non-empty")

    token_id = f"tok_{secrets.token_hex(8)}"
    raw_secret = secrets.token_urlsafe(32)
    raw_token = f"{TOKEN_PREFIX}{raw_secret}"
    token_hash = hash_bearer_token(raw_token)

    created_utc = now.astimezone(UTC)
    expires_utc = created_utc + timedelta(days=ttl_days)
    with db.transaction() as conn:
        conn.execute(
            SQL_API_TOKEN_INSERT,
            (
                token_id,
                str(household_id),
                cleaned_label,
                scope,
                token_hash,
                format_utc(created_utc),
                format_utc(expires_utc),
            ),
        )

    record = ApiTokenRecord(
        token_id=token_id,
        household_id=household_id,
        label=cleaned_label,
        scope=scope,
        created_at=created_utc,
        expires_at=expires_utc,
        revoked_at=None,
        last_used_at=None,
    )
    return record, raw_token


def list_api_tokens(db: Database, household_id: HouseholdId) -> tuple[ApiTokenRecord, ...]:
    """List token metadata for a household (never returning hashes)."""
    rows = db.connection.execute(SQL_API_TOKEN_LIST_FOR_HOUSEHOLD, (str(household_id),)).fetchall()
    return tuple(
        ApiTokenRecord(
            token_id=str(r[0]),
            household_id=HouseholdId(str(r[1])),
            label=str(r[2]),
            scope=cast(TokenScope, str(r[3])),
            created_at=parse_utc(str(r[4])),
            expires_at=parse_utc(str(r[5])),
            revoked_at=parse_utc(str(r[6])) if r[6] is not None else None,
            last_used_at=parse_utc(str(r[7])) if r[7] is not None else None,
        )
        for r in rows
    )


def revoke_api_token(
    db: Database,
    *,
    household_id: HouseholdId,
    token_id: str,
    now: datetime,
) -> bool:
    """Revoke an active token. Returns True iff a row was revoked."""
    with db.transaction() as conn:
        cur = conn.execute(
            SQL_API_TOKEN_REVOKE,
            (format_utc(now), str(household_id), token_id),
        )
        return cur.rowcount == 1


def authenticate_api_token(
    db: Database,
    *,
    raw_token: str,
    expected_household_id: HouseholdId,
    now: datetime,
) -> tuple[ApiTokenRecord | None, Literal["ok", "unauthorized", "forbidden"]]:
    """Validate bearer token in constant time against household_id, expiry, and revocation."""
    if not raw_token.startswith(_ACCEPTED_TOKEN_PREFIXES):
        return None, "unauthorized"
    candidate_hash = hash_bearer_token(raw_token)
    row = db.connection.execute(SQL_API_TOKEN_GET_BY_HASH, (candidate_hash,)).fetchone()
    if row is None:
        return None, "unauthorized"

    stored_hash = str(row[4])
    if not hmac.compare_digest(candidate_hash, stored_hash):
        return None, "unauthorized"

    revoked_at = parse_utc(str(row[7])) if row[7] is not None else None
    expires_at = parse_utc(str(row[6]))
    now_utc = now.astimezone(UTC)
    if revoked_at is not None or expires_at <= now_utc:
        return None, "unauthorized"

    token_hh = HouseholdId(str(row[1]))
    if token_hh != expected_household_id:
        return None, "forbidden"

    last_used = parse_utc(str(row[8])) if row[8] is not None else None
    should_touch = (
        db.mode == "rw"
        and str(row[3]) != "mcp_read"
        and (
            last_used is None
            or (now_utc - last_used).total_seconds() >= TOKEN_TOUCH_INTERVAL_SECONDS
        )
    )
    if should_touch:
        with db.transaction() as conn:
            conn.execute(SQL_API_TOKEN_TOUCH_LAST_USED, (format_utc(now_utc), str(row[0])))
        last_used = now_utc

    rec = ApiTokenRecord(
        token_id=str(row[0]),
        household_id=token_hh,
        label=str(row[2]),
        scope=cast(TokenScope, str(row[3])),
        created_at=parse_utc(str(row[5])),
        expires_at=expires_at,
        revoked_at=revoked_at,
        last_used_at=last_used,
    )
    return rec, "ok"


def record_action_log(
    db: Database,
    *,
    household_id: HouseholdId,
    actor: ActorKind,
    scope: str | None,
    tool_or_job: str,
    mutating: bool,
    ok: bool,
    error_code: str | None,
    idempotency_key: str | None,
    args_sha256: str | None,
    result_summary: Mapping[str, object] | None,
    duration_ms: int | None,
    created_at: datetime,
) -> int:
    """Append an action_log audit record and return its action_id."""
    summary_json = (
        json.dumps(dict(result_summary), ensure_ascii=False, sort_keys=True, default=str)
        if result_summary is not None
        else None
    )
    with db.transaction() as conn:
        cur = conn.execute(
            SQL_ACTION_LOG_INSERT,
            (
                str(household_id),
                actor,
                scope,
                tool_or_job,
                1 if mutating else 0,
                1 if ok else 0,
                error_code,
                idempotency_key,
                args_sha256,
                summary_json,
                max(0, duration_ms) if duration_ms is not None else None,
                format_utc(created_at),
            ),
        )
        return int(cur.lastrowid or 0)


def list_recent_actions(
    db: Database,
    household_id: HouseholdId,
    *,
    limit: int = 50,
) -> tuple[ActionLogEntry, ...]:
    """Return recent action_log rows newest-first."""
    rows = db.connection.execute(
        SQL_ACTION_LOG_LIST_RECENT,
        (str(household_id), max(1, min(limit, 500))),
    ).fetchall()
    return tuple(
        ActionLogEntry(
            action_id=int(r[0]),
            household_id=HouseholdId(str(r[1])),
            actor=cast(ActorKind, str(r[2])),
            scope=str(r[3]) if r[3] is not None else None,
            tool_or_job=str(r[4]),
            mutating=bool(int(r[5])),
            ok=bool(int(r[6])),
            error_code=str(r[7]) if r[7] is not None else None,
            idempotency_key=str(r[8]) if r[8] is not None else None,
            args_sha256=str(r[9]) if r[9] is not None else None,
            result_summary_json=str(r[10]) if r[10] is not None else None,
            duration_ms=int(r[11]) if r[11] is not None else None,
            created_at=parse_utc(str(r[12])),
        )
        for r in rows
    )


def prune_old_action_logs(
    db: Database,
    household_id: HouseholdId,
    *,
    now: datetime,
    retention_days: int = 90,
) -> int:
    """Delete action_log rows older than retention_days."""
    cutoff = format_utc(now.astimezone(UTC) - timedelta(days=retention_days))
    with db.transaction() as conn:
        cur = conn.execute(SQL_ACTION_LOG_PRUNE_OLD, (str(household_id), cutoff))
        return int(cur.rowcount)


def lookup_mcp_idempotency(
    db: Database,
    *,
    household_id: HouseholdId,
    scope: str,
    tool: str,
    idempotency_key: str,
    args_sha256: str,
) -> str | None:
    """Return cached result_json on matching args_sha256, raise on conflict, or None."""
    row = db.connection.execute(
        SQL_MCP_IDEMPOTENCY_GET,
        (str(household_id), scope, tool, idempotency_key),
    ).fetchone()
    if row is None:
        return None
    stored_sha = str(row[0])
    if stored_sha != args_sha256:
        raise IdempotencyConflictError(
            f"Idempotency key {idempotency_key!r} already used with different arguments"
        )
    return str(row[1])


def store_mcp_idempotency(
    db: Database,
    *,
    household_id: HouseholdId,
    scope: str,
    tool: str,
    idempotency_key: str,
    args_sha256: str,
    result_json: str,
    created_at: datetime,
) -> None:
    """Persist a completed idempotent MCP response."""
    with db.transaction() as conn:
        conn.execute(
            SQL_MCP_IDEMPOTENCY_INSERT,
            (
                str(household_id),
                scope,
                tool,
                idempotency_key,
                args_sha256,
                result_json,
                format_utc(created_at),
            ),
        )


def prune_expired_idempotency(
    db: Database,
    *,
    now: datetime,
    retention_days: int = 7,
) -> int:
    """Prune mcp_idempotency rows older than retention_days (Spec 04 §5.4)."""
    cutoff = format_utc(now.astimezone(UTC) - timedelta(days=retention_days))
    with db.transaction() as conn:
        cur = conn.execute(SQL_MCP_IDEMPOTENCY_PRUNE_OLD, (cutoff,))
        return int(cur.rowcount)
