# SPDX-License-Identifier: Apache-2.0

"""Contract test: EXPLAIN-check every SQL statement constant against 001_initial.sql."""

import re
import sqlite3
from pathlib import Path

from skafferi.store import sql as sql_mod

_MIGRATIONS = Path(__file__).resolve().parents[2] / "src" / "skafferi" / "store" / "migrations"
_DDL_PATH = _MIGRATIONS / "001_initial.sql"


def _apply_all(conn: sqlite3.Connection) -> None:
    for path in sorted(_MIGRATIONS.glob("[0-9][0-9][0-9]_*.sql")):
        conn.executescript(path.read_text(encoding="utf-8"))


_NAMED_PARAM_RE = re.compile(r":([A-Za-z_][A-Za-z0-9_]*)")


def _strip_sql_literals(statement: str) -> str:
    return re.sub(r"'(?:''|[^'])*'", "''", statement)


def _dummy_params(statement: str) -> list[None] | dict[str, None]:
    stripped = _strip_sql_literals(statement)
    named = _NAMED_PARAM_RE.findall(stripped)
    if named:
        return dict.fromkeys(named, None)
    return [None] * stripped.count("?")


def test_all_sql_constants_are_registered() -> None:
    module_constants = {
        name
        for name, val in vars(sql_mod).items()
        if name.startswith("SQL_") and isinstance(val, str)
    }
    assert set(sql_mod.ALL_SQL_STATEMENTS) == module_constants
    assert len(sql_mod.ALL_SQL_STATEMENTS) >= 35


def test_every_sql_statement_explains_cleanly() -> None:
    conn = sqlite3.connect(":memory:")
    try:
        _apply_all(conn)
        for name, stmt in sorted(sql_mod.ALL_SQL_STATEMENTS.items()):
            params = _dummy_params(stmt)
            rows = conn.execute(f"EXPLAIN {stmt}", params).fetchall()
            assert rows, f"EXPLAIN returned no bytecode rows for {name}"
    finally:
        conn.close()


def test_calendar_unclassified_overlap_catches_in_progress_multiday_trip() -> None:
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(_DDL_PATH.read_text(encoding="utf-8"))
        conn.execute(
            sql_mod.SQL_HOUSEHOLD_UPSERT,
            (
                "home",
                None,
                "Europe/Oslo",
                "nb",
                "NOK",
                None,
                None,
                "2026-12-01T00:00:00Z",
                "2026-12-01T00:00:00Z",
            ),
        )
        # Trip started before window.start (2026-12-10) and ends inside window (2026-12-12).
        conn.execute(
            "INSERT INTO calendar_events ("
            "household_id, source_key, uid, summary, summary_sha256, "
            "starts_at, ends_at, last_seen_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "home",
                "ics:default",
                "trip-1",
                "Cabin trip",
                "abc",
                "2026-12-08T00:00:00Z",
                "2026-12-12T00:00:00Z",
                "2026-12-10T00:00:00Z",
            ),
        )
        # Parameters: household_id, window.end (starts_at < ?), window.start (ends_at > ?)
        rows = conn.execute(
            sql_mod.SQL_CALENDAR_UNCLASSIFIED_OVERLAP,
            ("home", "2026-12-24T00:00:00Z", "2026-12-10T00:00:00Z"),
        ).fetchall()
        assert len(rows) == 1
        assert rows[0][0] == "trip-1"
    finally:
        conn.close()


def test_inbox_claim_thread_clears_notified_at_only_when_thread_changes() -> None:
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(_DDL_PATH.read_text(encoding="utf-8"))
        conn.execute(
            sql_mod.SQL_HOUSEHOLD_UPSERT,
            (
                "home",
                None,
                "Europe/Oslo",
                "nb",
                "NOK",
                None,
                None,
                "2026-12-01T00:00:00Z",
                "2026-12-01T00:00:00Z",
            ),
        )
        conn.execute(
            "INSERT INTO inbox_items ("
            "household_id, item_id, fingerprint, level, kind, "
            "notify_tag, first_seen_at, notified_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "home",
                "item-1",
                "fp-1",
                "warning",
                "question",
                "skafferi-item-1",
                "2026-12-10T08:00:00Z",
                "2026-12-10T09:00:00Z",
            ),
        )
        # First claim changes thread_id from NULL -> thread-a, so notified_at clears to NULL.
        conn.execute(
            sql_mod.SQL_INBOX_CLAIM_THREAD,
            ("thread-a", "2026-12-10T09:05:00Z", "thread-a", "home", "item-1", "fp-1"),
        )
        row = conn.execute(
            "SELECT thread_id, notified_at FROM inbox_items "
            "WHERE household_id = 'home' AND item_id = 'item-1'"
        ).fetchone()
        assert row == ("thread-a", None)

        # Simulate NotifyGate stamping notified_at after linked push.
        conn.execute(
            "UPDATE inbox_items SET notified_at = '2026-12-10T09:06:00Z' WHERE item_id = 'item-1'"
        )
        # Re-claiming with same thread_id preserves notified_at.
        conn.execute(
            sql_mod.SQL_INBOX_CLAIM_THREAD,
            ("thread-a", "2026-12-10T09:10:00Z", "thread-a", "home", "item-1", "fp-1"),
        )
        row = conn.execute(
            "SELECT thread_id, notified_at FROM inbox_items "
            "WHERE household_id = 'home' AND item_id = 'item-1'"
        ).fetchone()
        assert row == ("thread-a", "2026-12-10T09:06:00Z")
    finally:
        conn.close()
