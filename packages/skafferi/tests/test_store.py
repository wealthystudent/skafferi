# SPDX-License-Identifier: Apache-2.0

"""Unit tests for skafferi.store (open_database, WAL/FK/STRICT, migrations, backup)."""

import os
import shutil
import sqlite3
import stat
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from skafferi.clock import FixedClock
from skafferi.config import DecommissionMarker, init_home, resolve_home
from skafferi.config.write import clear_decommission_file, write_decommission_file
from skafferi.store import (
    APPLICATION_ID,
    DatabaseError,
    DecommissionedError,
    PendingMigrationsError,
    SchemaMismatchError,
    SqliteBudgetLedger,
    open_database,
)
from skafferi.transport.budgets import BudgetLedger
from skafferi.transport.client import TransportClient
from skafferi.transport.errors import BudgetExhaustedError
from skafferi.transport.policy import BudgetQuota, TransportPolicy

_T0 = datetime(2026, 12, 18, 20, 0, 0, tzinfo=UTC)
_BUILTIN_MIGRATIONS = (
    Path(__file__).resolve().parents[1] / "src" / "skafferi" / "store" / "migrations"
)


def test_fresh_open_sets_wal_fk_strict_application_id_and_metadata(tmp_path: Path) -> None:
    home = resolve_home(cli_home=tmp_path / "skafferi")
    init_home(home)
    clock = FixedClock(_T0)

    with open_database(home, mode="rw", clock=clock) as db:
        assert db.mode == "rw"
        assert stat.S_IMODE(home.db_path.stat().st_mode) == 0o600

        conn = db.connection
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA application_id").fetchone()[0] == APPLICATION_ID
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2

        mig_rows = conn.execute(
            "SELECT version, name, checksum, applied_at FROM schema_migrations ORDER BY version"
        ).fetchall()
        assert len(mig_rows) == 2
        assert mig_rows[1][1] == "002_recipe_cards.sql"
        assert mig_rows[0][0] == 1
        assert mig_rows[0][1] == "001_initial.sql"
        assert len(mig_rows[0][2]) == 64
        assert mig_rows[0][3] == "2026-12-18T20:00:00Z"

        inst = db.read_instance_state()
        assert inst.state == "active"
        assert len(inst.instance_id) == 32
        assert inst.decommissioned_at is None

        # STRICT enforcement: non-integer into INTEGER column fails
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO transport_budgets ("
                "budget_key, minute_window, minute_count, hour_window, "
                "hour_count, day_window, day_count, updated_at"
                ") VALUES ('k', 'm', 'not-an-int', 'h', 0, 'd', 0, '2026-12-18T20:00:00Z')"
            )

        # Foreign-key enforcement: missing parent store fails
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO sku (store_key, ref, name, concept_key, dept, storage) "
                "VALUES ('nonexistent', 'r1', 'Milk', 'milk', 'dairy', 'chilled')"
            )


def test_transaction_commit_rollback_and_nested_savepoint(tmp_path: Path) -> None:
    home = resolve_home(cli_home=tmp_path / "skafferi")
    init_home(home)
    clock = FixedClock(_T0)

    def _insert_and_abort(db_obj: object, store_key: str, kind: str, name: str) -> None:
        assert isinstance(db_obj, type(db))
        with db_obj.transaction() as tx_conn:
            tx_conn.execute(
                "INSERT INTO store (store_key, kind, display_name, currency, created_at) "
                "VALUES (?, ?, ?, 'NOK', '2026-12-18T20:00:00Z')",
                (store_key, kind, name),
            )
            raise RuntimeError(f"abort {store_key}")

    with open_database(home, mode="rw", clock=clock) as db:
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO store (store_key, kind, display_name, currency, created_at) "
                "VALUES ('oda', 'cart_store', 'Oda', 'NOK', '2026-12-18T20:00:00Z')"
            )
            # Nested savepoint rolls back without rolling back outer transaction
            with pytest.raises(RuntimeError, match="abort other"):
                _insert_and_abort(db, "other", "fixture", "Other")

        keys = [r[0] for r in db.connection.execute("SELECT store_key FROM store").fetchall()]
        assert keys == ["oda"]

        # Outer transaction rollback
        with pytest.raises(RuntimeError, match="abort kassal"):
            _insert_and_abort(db, "kassal", "enricher", "Kassal")

        keys = [r[0] for r in db.connection.execute("SELECT store_key FROM store").fetchall()]
        assert keys == ["oda"]


def test_v1_database_rejected_with_import_v1_hint(tmp_path: Path) -> None:
    home = resolve_home(cli_home=tmp_path / "skafferi")
    init_home(home)
    clock = FixedClock(_T0)

    # Simulate a v1 database (application_id = 0, existing table)
    v1_conn = sqlite3.connect(str(home.db_path))
    v1_conn.execute("CREATE TABLE orders (order_number TEXT PRIMARY KEY)")
    v1_conn.commit()
    v1_conn.close()
    os.chmod(home.db_path, 0o600)

    with pytest.raises(SchemaMismatchError, match="skafferi import-v1"):
        open_database(home, mode="rw", clock=clock)

    with pytest.raises(SchemaMismatchError, match="skafferi import-v1"):
        open_database(home, mode="ro", clock=clock)


def test_ro_mode_blocks_writes_and_rejects_pending_migrations(tmp_path: Path) -> None:
    home = resolve_home(cli_home=tmp_path / "skafferi")
    init_home(home)
    clock = FixedClock(_T0)

    with open_database(home, mode="rw", clock=clock):
        pass

    # Normal ro open succeeds and rejects writes
    with open_database(home, mode="ro", clock=clock) as ro_db:
        assert ro_db.mode == "ro"
        assert ro_db.read_instance_state().state == "active"
        with pytest.raises(DatabaseError, match="read-only"), ro_db.transaction():
            pass
        with pytest.raises(sqlite3.OperationalError):
            ro_db.connection.execute(
                "INSERT INTO store (store_key, kind, display_name, currency, created_at) "
                "VALUES ('oda', 'cart_store', 'Oda', 'NOK', '2026-12-18T20:00:00Z')"
            )

    # Copy migrations dir and add a synthetic later migration
    mig_dir = tmp_path / "migrations"
    shutil.copytree(_BUILTIN_MIGRATIONS, mig_dir)
    (mig_dir / "009_add_note_table.sql").write_text(
        "CREATE TABLE migration_test_note (id INTEGER PRIMARY KEY, note TEXT NOT NULL) STRICT;\n",
        encoding="utf-8",
    )

    # Read-only open fails cleanly on pending migration
    with pytest.raises(PendingMigrationsError, match=r"009_add_note_table\.sql"):
        open_database(home, mode="ro", clock=clock, migrations_dir=mig_dir)

    # Read-write open backs up into backups/ first, then applies pending migration
    clock.advance(60)
    with open_database(home, mode="rw", clock=clock, migrations_dir=mig_dir) as rw_db:
        backups = list(home.backups_dir.glob("pre-migrate-*.db"))
        assert len(backups) == 1
        assert stat.S_IMODE(backups[0].stat().st_mode) == 0o600
        assert rw_db.connection.execute("PRAGMA user_version").fetchone()[0] == 9
        tables = {
            r[0]
            for r in rw_db.connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert "migration_test_note" in tables


def test_decommission_both_sentinels_and_reactivation(tmp_path: Path) -> None:
    home = resolve_home(cli_home=tmp_path / "skafferi")
    init_home(home)
    clock = FixedClock(_T0)

    with open_database(home, mode="rw", clock=clock) as db:
        original_id = db.read_instance_state().instance_id
        clock.advance(10)
        decomm = db.decommission("new-box", clock)
        assert decomm.state == "decommissioned"
        assert decomm.moved_to_hint == "new-box"
        assert decomm.decommissioned_at == "2026-12-18T20:00:10Z"

    # DB sentinel blocks rw open
    with pytest.raises(DecommissionedError, match="new-box"):
        open_database(home, mode="rw", clock=clock)

    # File sentinel also blocks rw open (even independently)
    write_decommission_file(
        home,
        DecommissionMarker(
            decommissioned_at="2026-12-18T20:00:10Z",
            instance_id=original_id,
            moved_to_hint="file-hint",
        ),
    )
    with pytest.raises(DecommissionedError, match="file-hint"):
        open_database(home, mode="rw", clock=clock)

    # Read-only open still works for `decommission status` / `export`
    with open_database(home, mode="ro", clock=clock) as ro_db:
        assert ro_db.read_instance_state().state == "decommissioned"

    # Reactivation requires allow_decommissioned=True and matching instance_id
    clock.advance(20)
    with open_database(home, mode="rw", clock=clock, allow_decommissioned=True) as db:
        with pytest.raises(DatabaseError, match="mismatch"):
            db.reactivate("wrong-instance-id", "abcdef0123456789", clock)
        reactivated = db.reactivate(original_id, "abcdef0123456789abcdef0123456789", clock)
        assert reactivated.state == "active"
        assert reactivated.instance_id == "abcdef0123456789abcdef0123456789"
        assert reactivated.decommissioned_at is None
        assert reactivated.moved_to_hint is None

    # File sentinel alone STILL blocks rw until unlinked
    with pytest.raises(DecommissionedError, match="file-hint"):
        open_database(home, mode="rw", clock=clock)

    clear_decommission_file(home)

    # Now normal rw open succeeds again
    with open_database(home, mode="rw", clock=clock) as db:
        assert db.read_instance_state().state == "active"


def test_checkpoint_and_online_backup(tmp_path: Path) -> None:
    home = resolve_home(cli_home=tmp_path / "skafferi")
    init_home(home)
    clock = FixedClock(_T0)

    with open_database(home, mode="rw", clock=clock) as db:
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO store (store_key, kind, display_name, currency, created_at) "
                "VALUES ('oda', 'cart_store', 'Oda', 'NOK', '2026-12-18T20:00:00Z')"
            )

        backup_path = tmp_path / "export" / "copy.db"
        returned = db.backup_to(backup_path)
        assert returned == backup_path
        assert stat.S_IMODE(backup_path.stat().st_mode) == 0o600

        busy, _log, _ckpt = db.checkpoint_truncate()
        assert busy == 0

    # Verify backup is a complete, independent SQLite DB
    conn = sqlite3.connect(str(backup_path))
    try:
        assert conn.execute("PRAGMA application_id").fetchone()[0] == APPLICATION_ID
        row = conn.execute("SELECT display_name FROM store WHERE store_key = 'oda'").fetchone()
        assert row == ("Oda",)
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_sqlite_budget_ledger_persists_across_reopen_and_rollovers(tmp_path: Path) -> None:
    home = resolve_home(cli_home=tmp_path / "skafferi")
    init_home(home)
    clock = FixedClock(_T0)
    policy = TransportPolicy(
        budget_key="provider:example",
        allowed_hosts=frozenset({"example.invalid"}),
        quota=BudgetQuota(per_minute=2, per_hour=10, per_day=20, background_reserve_share=0.15),
    )

    def _ok_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(_ok_handler)

    def _public_dns(_host: str, _port: int) -> tuple[str, ...]:
        return ("93.184.216.34",)

    with open_database(home, mode="rw", clock=clock) as db:
        ledger = SqliteBudgetLedger(db)
        assert isinstance(ledger, BudgetLedger)
        async with TransportClient(
            policy=policy,
            clock=clock,
            ledger=ledger,
            httpx_transport=transport,
            dns_resolver=_public_dns,
        ) as client:
            resp1 = await client.request("GET", "https://example.invalid/a")
            assert resp1.status_code == 200
            assert not db.connection.in_transaction
            resp2 = await client.request("GET", "https://example.invalid/b")
            assert resp2.status_code == 200
            assert not db.connection.in_transaction

    # Reopen DB: minute count=2 must persist and block a 3rd call
    with open_database(home, mode="rw", clock=clock) as db:
        ledger = SqliteBudgetLedger(db)
        async with TransportClient(
            policy=policy,
            clock=clock,
            ledger=ledger,
            httpx_transport=transport,
            dns_resolver=_public_dns,
        ) as client:
            with pytest.raises(BudgetExhaustedError) as exc_info:
                await client.request("GET", "https://example.invalid/c")
            assert exc_info.value.window == "minute"

        # Roll over minute window -> succeeds again
        clock.advance(60)
        decision_min = ledger.consume(
            budget_key="provider:example",
            now=clock.now(),
            quota=policy.quota,
            lane="interactive",
        )
        assert decision_min.allowed is True
        assert decision_min.count == 1
        assert not db.connection.in_transaction

        # Background lane stops at floor(10 * 0.85) == 8 in the hour window
        # Consume until hour_count reaches 8 (currently 3: 2 from first minute + 1 just now)
        for _ in range(5):
            d = ledger.consume(
                budget_key="provider:example",
                now=clock.now(),
                quota=BudgetQuota(per_minute=20, per_hour=10, per_day=20),
                lane="background",
            )
            assert d.allowed is True
            clock.advance(60)
        blocked_bg = ledger.consume(
            budget_key="provider:example",
            now=clock.now(),
            quota=BudgetQuota(per_minute=20, per_hour=10, per_day=20),
            lane="background",
        )
        assert blocked_bg.allowed is False
        assert blocked_bg.window == "hour"
        assert blocked_bg.limit == 8

        # Interactive lane still gets remaining 2 calls (8 -> 10)
        allowed_int = ledger.consume(
            budget_key="provider:example",
            now=clock.now(),
            quota=BudgetQuota(per_minute=20, per_hour=10, per_day=20),
            lane="interactive",
        )
        assert allowed_int.allowed is True

        # Roll over hour window -> hour count resets, day count continues
        clock.advance(3600)
        d_hour = ledger.consume(
            budget_key="provider:example",
            now=clock.now(),
            quota=BudgetQuota(per_minute=20, per_hour=10, per_day=20),
            lane="interactive",
        )
        assert d_hour.allowed is True
        assert d_hour.count == 1

        # Roll over day window -> all windows reset
        clock.advance(86400)
        d_day = ledger.consume(
            budget_key="provider:example",
            now=clock.now(),
            quota=BudgetQuota(per_minute=20, per_hour=10, per_day=20),
            lane="interactive",
        )
        assert d_day.allowed is True
        assert d_day.count == 1

        # Nested transaction call must fail instead of silently downgrading to a SAVEPOINT.
        with (
            db.transaction(),
            pytest.raises(DatabaseError, match="outside any active SQLite transaction"),
        ):
            ledger.consume(
                budget_key="provider:example",
                now=clock.now(),
                quota=BudgetQuota(per_minute=20, per_hour=10, per_day=20),
                lane="interactive",
            )


def test_store_review_regressions(tmp_path: Path) -> None:
    from skafferi.store.db import _extract_ddl_statements, _split_sql_statements

    # _extract_ddl_statements rejects mid-script transaction control and preserves literals.
    with pytest.raises(DatabaseError, match="Forbidden transaction control"):
        _extract_ddl_statements("CREATE TABLE a (id INT); COMMIT; CREATE TABLE b (id INT);")
    stmts = _split_sql_statements("CREATE TABLE t (s TEXT DEFAULT 'line1;\nCOMMIT;\nline2');")
    assert len(stmts) == 1
    assert "COMMIT;" in stmts[0]

    # Foreign database is not chmodded or switched to WAL before identity mismatch error.
    foreign_home = resolve_home(cli_home=tmp_path / "foreign")
    init_home(foreign_home)
    raw = sqlite3.connect(str(foreign_home.db_path))
    raw.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
    raw.commit()
    raw.close()
    os.chmod(foreign_home.db_path, 0o644)
    clock = FixedClock(_T0)
    with pytest.raises(SchemaMismatchError):
        open_database(foreign_home, mode="rw", clock=clock)
    assert stat.S_IMODE(foreign_home.db_path.stat().st_mode) == 0o644
    chk = sqlite3.connect(str(foreign_home.db_path))
    assert chk.execute("PRAGMA journal_mode").fetchone()[0] != "wal"
    chk.close()

    # Decommissioned DB is refused before any backup or pending migration runs.
    dec_home = resolve_home(cli_home=tmp_path / "dec")
    init_home(dec_home)
    with open_database(dec_home, mode="rw", clock=clock) as db:
        db.decommission(moved_to_hint="other", clock=clock)
    # Remove file sentinel so only DB state marks it decommissioned.
    if dec_home.decommissioned_file.exists():
        dec_home.decommissioned_file.unlink()
    mig_dir = tmp_path / "migs"
    mig_dir.mkdir()
    src_init = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "skafferi"
        / "store"
        / "migrations"
        / "001_initial.sql"
    )
    (mig_dir / "001_initial.sql").write_bytes(src_init.read_bytes())
    (mig_dir / "002_extra.sql").write_text(
        "CREATE TABLE extra_check (id INTEGER PRIMARY KEY) STRICT;\n",
        encoding="utf-8",
    )
    backups_before = list(dec_home.backups_dir.iterdir())
    with pytest.raises(DecommissionedError):
        open_database(dec_home, mode="rw", clock=clock, migrations_dir=mig_dir)
    backups_after = list(dec_home.backups_dir.iterdir())
    assert backups_after == backups_before
    raw_dec = sqlite3.connect(str(dec_home.db_path))
    extra_tbl = raw_dec.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'extra_check'"
    ).fetchone()
    raw_dec.close()
    assert extra_tbl is None

    # reactivate() refuses to touch an active install.
    active_home = resolve_home(cli_home=tmp_path / "active")
    init_home(active_home)
    with open_database(active_home, mode="rw", clock=clock) as db:
        before_id = db.read_instance_state().instance_id
        with pytest.raises(DatabaseError):
            db.reactivate(before_id, "new-instance-id-9999", clock)
        assert db.read_instance_state().instance_id == before_id

    # mode="ro" rejects a non-WAL database.
    non_wal = resolve_home(cli_home=tmp_path / "nonwal")
    init_home(non_wal)
    with open_database(non_wal, mode="rw", clock=clock):
        pass
    rw_raw = sqlite3.connect(str(non_wal.db_path))
    rw_raw.execute("PRAGMA journal_mode=DELETE")
    rw_raw.close()
    with pytest.raises(DatabaseError, match="journal_mode = wal"):
        open_database(non_wal, mode="ro", clock=clock)
