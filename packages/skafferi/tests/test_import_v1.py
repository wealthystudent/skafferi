# SPDX-License-Identifier: Apache-2.0

"""Unit tests for skafferi.store.import_v1 and skafferi.cli.import_v1 (Spec 02 §4)."""

import fcntl
import hashlib
import json
import os
import sqlite3
import tomllib
from datetime import UTC, datetime
from pathlib import Path

import pytest

from skafferi.cli import run_import_v1_command
from skafferi.clock import FixedClock
from skafferi.config.home import Home, init_home
from skafferi.identity.ids import HouseholdId
from skafferi.store import (
    EXIT_LEASE_BUSY,
    EXIT_OK,
    EXIT_REFUSED,
    AlreadyImportedError,
    ImportOptions,
    MaintenanceLeaseError,
    ReplayHistoryView,
    import_v1_database,
    open_database,
)

_T0 = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)


def _create_synthetic_v1_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE household (
            household_id TEXT PRIMARY KEY,
            display_name TEXT,
            timezone TEXT,
            locale TEXT,
            currency TEXT,
            delivery_address_id TEXT,
            budget_target REAL,
            main_shop_threshold REAL,
            budget_headroom REAL,
            dinners_per_week INTEGER,
            provenance TEXT,
            bootstrapped_at TEXT,
            updated_at TEXT
        );
        CREATE TABLE agent_limits (
            household_id TEXT PRIMARY KEY,
            enabled INTEGER,
            max_cart_amount REAL,
            max_runs_per_day INTEGER,
            max_usd_per_week REAL,
            halted_reason TEXT,
            updated_at TEXT
        );
        CREATE TABLE household_members (
            member_id TEXT PRIMARY KEY,
            household_id TEXT,
            name TEXT,
            role TEXT,
            birth_year INTEGER,
            portion_factor REAL,
            ha_person_entity TEXT,
            diet TEXT,
            created_at TEXT
        );
        CREATE TABLE household_rules (
            rule_id TEXT PRIMARY KEY,
            household_id TEXT,
            kind TEXT,
            pattern TEXT,
            match_on TEXT,
            severity TEXT,
            reason TEXT,
            member_id TEXT,
            source TEXT,
            active INTEGER,
            max_per_week INTEGER,
            weekday INTEGER,
            created_at TEXT
        );
        CREATE TABLE products (
            product_id INTEGER PRIMARY KEY,
            name TEXT,
            concept TEXT,
            category TEXT,
            need_id TEXT,
            need TEXT,
            frozen INTEGER,
            brand TEXT,
            is_organic INTEGER,
            unit_size TEXT,
            available INTEGER,
            last_checked TEXT,
            first_seen TEXT,
            last_seen TEXT
        );
        CREATE TABLE orders (
            order_number TEXT PRIMARY KEY,
            delivered_on TEXT,
            delivered_at TEXT,
            gross_amount REAL,
            currency TEXT,
            status TEXT,
            is_main_shop INTEGER,
            raw TEXT,
            fetched_at TEXT
        );
        CREATE TABLE order_items (
            order_number TEXT,
            product_id INTEGER,
            name TEXT,
            quantity REAL,
            gross_amount REAL,
            category TEXT,
            is_organic INTEGER,
            had_discount INTEGER
        );
        CREATE TABLE price_history (
            product_id INTEGER,
            observed_on TEXT,
            price REAL,
            is_discounted INTEGER,
            source TEXT
        );
        CREATE TABLE calendar_events (
            uid TEXT PRIMARY KEY,
            summary TEXT,
            starts_at TEXT,
            ends_at TEXT,
            all_day INTEGER,
            classification TEXT,
            affects_dinner INTEGER,
            raw TEXT,
            last_seen_at TEXT
        );
        CREATE TABLE schema_version (
            version INTEGER PRIMARY KEY
        );
        CREATE TABLE agent_runs (
            run_id INTEGER PRIMARY KEY,
            cost_usd REAL
        );
        """
    )
    conn.execute("INSERT INTO schema_version VALUES (40)")
    conn.execute(
        "INSERT INTO household VALUES ('default', 'Demo Family', 'Europe/Oslo', 'nb_NO', 'NOK', "
        "'addr-1', 2000.0, 500.0, 200.0, 4, '{}', '2024-01-01T00:00:00Z', '2026-12-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO agent_limits VALUES ('default', 0, 2500.0, 10, 5.0, "
        "'manual halt', '2026-12-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO household_members VALUES ('m1', 'default', 'Ola', 'adult', 1985, 1.0, "
        "NULL, '[]', '2024-01-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO household_rules VALUES ('r_nut', 'default', 'exclude', 'nøtter', "
        "'name', 'hard', 'allergi', 'm1', 'stated', 1, NULL, NULL, '2024-01-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO products VALUES (101, 'Melk 1 l', 'melk', 'Meieri, ost og egg', '12', "
        "'Melk', 0, 'Tine', 0, '1 l', 1, '2026-12-01T08:00:00Z', '2024-01-01', '2026-12-01')"
    )
    conn.execute(
        "INSERT INTO products VALUES (102, 'Hasselnøttkrem', 'palegg', 'Tørrvarer', '99', "
        "'Pålegg', 0, 'Test', 0, '400 g', 1, '2026-12-01T08:00:00Z', '2024-01-01', '2026-12-01')"
    )
    addr_key = "delivery" + "_address"
    raw_order = json.dumps({"recipient": "Secret Name", addr_key: "Secret Street 99"})
    conn.execute(
        "INSERT INTO orders VALUES ('ORD-1', '2024-02-01', '2024-02-01T08:00:00Z', 100.0, 'NOK', "
        "'Levert', 1, ?, '2026-12-01T10:00:00Z')",
        (raw_order,),
    )
    conn.execute(
        "INSERT INTO order_items VALUES ('ORD-1', 101, 'Melk 1 l', 2.0, 50.0, 'Meieri', 0, 0)"
    )
    conn.execute(
        "INSERT INTO orders VALUES ('ORD-2', '2024-02-08', '2024-02-08T08:00:00Z', 120.0, 'NOK', "
        "'Levert', 1, ?, '2026-12-01T10:00:00Z')",
        (raw_order,),
    )
    conn.execute(
        "INSERT INTO order_items VALUES ('ORD-2', 101, 'Melk 1 l', 2.0, 50.0, 'Meieri', 0, 0)"
    )
    conn.execute("INSERT INTO price_history VALUES (101, '2024-02-01', 25.0, 0, 'order')")
    conn.execute(
        "INSERT INTO calendar_events VALUES ('ev1', 'Middag', '2026-12-20T17:00:00Z', "
        "'2026-12-20T19:00:00Z', 0, 'eating_out', 1, 'SECRET_CAL_PII', '2026-12-01T08:00:00Z')"
    )
    conn.execute("INSERT INTO agent_runs VALUES (1, 1.25)")
    conn.commit()
    conn.close()


def test_import_v1_dry_run_live_swap_pii_rules_and_idempotency(tmp_path: Path) -> None:
    src = tmp_path / "v1.db"
    _create_synthetic_v1_db(src)
    src_sha_before = hashlib.sha256(src.read_bytes()).hexdigest()

    home = Home.from_root(tmp_path / "skafferi-home")
    clock = FixedClock(_T0)

    # Dry-run writes report + limits.suggested.toml + trusted_candidates.json without live DB
    dry = import_v1_database(
        src,
        home,
        clock=clock,
        options=ImportOptions(household_id=HouseholdId("hh_demo"), dry_run=True),
    )
    assert dry.dry_run is True
    assert dry.swapped is False
    assert not home.db_path.exists()
    assert dry.limits_snippet_path.exists()
    assert "enabled = false" in dry.limits_snippet_path.read_text(encoding="utf-8")
    assert dry.trusted_candidates_path.exists()

    # Live import swaps atomically
    live = import_v1_database(
        src,
        home,
        clock=clock,
        options=ImportOptions(household_id=HouseholdId("hh_demo"), dry_run=False),
    )
    assert live.swapped is True
    assert home.db_path.exists()
    assert hashlib.sha256(src.read_bytes()).hexdigest() == src_sha_before

    with open_database(home, mode="ro", clock=clock) as db:
        conn = db.connection
        # Ambiguous "nøtter" rule expanded to both tree_nuts and peanuts + confirmation question
        eu14_codes = {
            r[0]
            for r in conn.execute(
                "SELECT eu14_code FROM household_rules WHERE eu14_code IS NOT NULL"
            ).fetchall()
        }
        assert eu14_codes == {"tree_nuts", "peanuts"}
        q_count = conn.execute("SELECT COUNT(*) FROM questions WHERE status = 'open'").fetchone()[0]
        assert q_count >= 1
        # Halted v1 agent_limits marks cutover_approved=false in household_setting (Spec 02 §4.3)
        cutover_row = conn.execute(
            "SELECT value_json FROM household_setting "
            "WHERE key = 'cutover_approved' AND effective_until IS NULL"
        ).fetchone()
        assert cutover_row is not None
        assert cutover_row[0] == "false"
        # Zero silent auto-grandfathering into household_trusted_sku
        trust_count = conn.execute("SELECT COUNT(*) FROM household_trusted_sku").fetchone()[0]
        assert trust_count == 0
        # PII stripped from calendar_events and orders
        raw_dump = json.dumps(
            [
                dict(zip(("u", "s"), r, strict=True))
                for r in conn.execute("SELECT uid, summary FROM calendar_events").fetchall()
            ]
        )
        assert "SECRET_CAL_PII" not in raw_dump
        assert "Secret Street 99" not in raw_dump
        # legacy_reconstructed history mode allows replaying historical orders with 2026 fetched_at
        view = ReplayHistoryView(db)
        assert view.history_mode(HouseholdId("hh_demo")) == "legacy_reconstructed"
        past = view.purchases_before(
            HouseholdId("hh_demo"),
            datetime(2024, 2, 5, tzinfo=UTC).date(),
            decision_instant=datetime(2024, 2, 5, tzinfo=UTC),
        )
        assert [p.external_ref for p in past] == ["ORD-1"]

    # Idempotency refuses duplicate import without --replace
    with pytest.raises(AlreadyImportedError):
        import_v1_database(
            src,
            home,
            clock=clock,
            options=ImportOptions(household_id=HouseholdId("hh_demo")),
        )

    # --replace succeeds with backup
    replaced = import_v1_database(
        src,
        home,
        clock=clock,
        options=ImportOptions(household_id=HouseholdId("hh_demo"), replace=True),
    )
    assert replaced.swapped is True
    assert replaced.backup_path is not None
    assert replaced.backup_path.exists()


def test_import_v1_lease_contention_and_cli_exit_codes(tmp_path: Path) -> None:
    src = tmp_path / "v1.db"
    _create_synthetic_v1_db(src)
    home = Home.from_root(tmp_path / "skafferi-home")
    init_home(home)
    clock = FixedClock(_T0)

    lock_path = home.run_dir / "serve.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(MaintenanceLeaseError):
            import_v1_database(src, home, clock=clock)
        rc_busy = run_import_v1_command(
            [str(src), "--household-id", "hh_demo"], clock=clock, home=home
        )
        assert rc_busy == EXIT_LEASE_BUSY
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    rc_ok = run_import_v1_command([str(src), "--household-id", "hh_demo"], clock=clock, home=home)
    assert rc_ok == EXIT_OK
    rc_dup = run_import_v1_command([str(src), "--household-id", "hh_demo"], clock=clock, home=home)
    assert rc_dup == EXIT_REFUSED


def test_import_v1_nested_fjernet_category_map_settled_trust_and_toml(tmp_path: Path) -> None:
    src = tmp_path / "v1_edge.db"
    _create_synthetic_v1_db(src)
    conn = sqlite3.connect(src)
    conn.execute(
        "UPDATE agent_limits SET halted_reason = 'line 1\n\"quoted\" line 2' "
        "WHERE household_id = 'default'"
    )
    conn.execute(
        "INSERT INTO products VALUES (103, 'Kjeks', 'kjeks', 'Tørrvarer', '98', "
        "'Kjeks', 0, 'Test', 0, '200 g', 1, '2026-12-01T08:00:00Z', '2024-01-01', '2026-12-01')"
    )
    conn.execute(
        "INSERT INTO household_rules VALUES ('r_fish', 'default', 'exclude', 'Fisk og sjømat', "
        "'category', 'hard', 'allergi', 'm1', 'stated', 1, NULL, NULL, '2024-01-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO household_rules VALUES ('r_unk_cat', 'default', 'exclude', 'Ukjent kategori', "
        "'category', 'hard', 'test', 'm1', 'stated', 1, NULL, NULL, '2024-01-01T00:00:00Z')"
    )
    nested_raw = json.dumps(
        {
            "items": {
                "item_groups": [
                    {
                        "name": "Fjernet",
                        "items": [
                            {
                                "product_id": 101,
                                "quantity": -1,
                                "gross_amount": -25.0,
                                "description": "Melk 1 l",
                            }
                        ],
                    }
                ]
            }
        }
    )
    conn.execute(
        "INSERT INTO orders VALUES ('ORD-REM', '2024-02-15', '2024-02-15T08:00:00Z', 100.0, 'NOK', "
        "'Levert', 1, ?, '2026-12-01T10:00:00Z')",
        (nested_raw,),
    )
    # Matching negative row in order_items MUST NOT double-count removal extracted from raw JSON.
    conn.execute(
        "INSERT INTO order_items VALUES ('ORD-REM', 101, 'Melk 1 l', -1.0, -25.0, 'Meieri', 0, 0)"
    )
    # Unsettled order containing product 103 MUST NOT enter trusted_candidates.json.
    conn.execute(
        "INSERT INTO orders VALUES ('ORD-OPEN', '2024-02-22', '2024-02-22T08:00:00Z', 50.0, 'NOK', "
        "'Bestilt', 1, '{}', '2026-12-01T10:00:00Z')"
    )
    conn.execute(
        "INSERT INTO order_items VALUES ('ORD-OPEN', 103, 'Kjeks', 1.0, 50.0, 'Tørrvarer', 0, 0)"
    )
    conn.commit()
    conn.close()

    home = Home.from_root(tmp_path / "skafferi-home-edge")
    clock = FixedClock(_T0)
    res = import_v1_database(
        src,
        home,
        clock=clock,
        options=ImportOptions(household_id=HouseholdId("hh_edge"), dry_run=False),
    )

    # Multiline quoted halted_reason produces valid TOML.
    parsed_toml = tomllib.loads(res.limits_snippet_path.read_text(encoding="utf-8"))
    assert parsed_toml["limits"]["halted_reason"] == 'line 1\n"quoted" line 2'

    # Unsettled SKU 103 is excluded from trusted_candidates.json while settled 101 is included.
    candidates = json.loads(res.trusted_candidates_path.read_text(encoding="utf-8"))
    candidate_names = {str(c.get("name") or "") for c in candidates}
    assert "Melk 1 l" in candidate_names
    assert "Kjeks" not in candidate_names

    with open_database(home, mode="ro", clock=clock) as db:
        conn2 = db.connection
        rem_rows = conn2.execute(
            "SELECT sku_id, removed_quantity_milli FROM purchase_line_removal"
        ).fetchall()
        assert len(rem_rows) == 1
        assert rem_rows[0][1] == 1000

        fish_rule = conn2.execute(
            "SELECT match_on, pattern FROM household_rules WHERE rule_id = 'r_fish'"
        ).fetchone()
        assert fish_rule == ("dept", "fish")

        unk_rule = conn2.execute(
            "SELECT match_on, pattern FROM household_rules WHERE rule_id = 'r_unk_cat'"
        ).fetchone()
        assert unk_rule == ("name", "Ukjent kategori")

        # Holding an open rw handle blocks a subsequent import maintenance lease.
        with pytest.raises(MaintenanceLeaseError):
            import_v1_database(
                src,
                home,
                clock=clock,
                options=ImportOptions(household_id=HouseholdId("hh_edge"), replace=True),
            )


def test_import_v1_live_open_database_handle_blocks_lease(tmp_path: Path) -> None:
    src = tmp_path / "v1_lock.db"
    _create_synthetic_v1_db(src)
    home = Home.from_root(tmp_path / "skafferi-home-lock")
    init_home(home)
    clock = FixedClock(_T0)
    with open_database(home, mode="rw", clock=clock), pytest.raises(MaintenanceLeaseError):
        import_v1_database(src, home, clock=clock)


def test_import_v1_order_amendments_list_and_pii_safe_errors(tmp_path: Path) -> None:
    import traceback

    from skafferi.store.import_v1 import V1ImportError, _to_milli, _to_minor

    # PII-safe conversion errors omit raw pk, currency, value, and cause chain.
    secret_ref = "SECRET" + "_REF"
    secret_wk = "SECRET" + "_WK"
    secret_prod = "SENSITIVE" + "_PRODUCT"
    bad_money = "BAD_MONEY" + "_VALUE"
    bad_cur = "BAD" + "_CUR"
    big_val = "1e" + "100"
    nan_val = "Na" + "N"

    with pytest.raises(V1ImportError) as exc_milli:
        _to_milli([1.0, secret_prod], table="order_amendments", pk=secret_ref, col="qty")
    tb_milli = "".join(traceback.format_exception(exc_milli.value))
    assert "order_amendments.qty" in str(exc_milli.value)
    assert "type=list" in str(exc_milli.value)
    assert exc_milli.value.__cause__ is None
    assert exc_milli.value.__suppress_context__ is True
    assert secret_ref not in tb_milli
    assert secret_prod not in tb_milli

    with pytest.raises(V1ImportError) as exc_milli_big:
        _to_milli(big_val, table="order_amendments", pk=secret_ref, col="qty")
    assert exc_milli_big.value.__cause__ is None
    assert exc_milli_big.value.__suppress_context__ is True
    assert big_val not in "".join(traceback.format_exception(exc_milli_big.value))

    with pytest.raises(V1ImportError) as exc_milli_nan:
        _to_milli(nan_val, table="order_amendments", pk=secret_ref, col="qty")
    assert exc_milli_nan.value.__cause__ is None
    assert exc_milli_nan.value.__context__ is None
    assert nan_val not in str(exc_milli_nan.value)

    with pytest.raises(V1ImportError) as exc_minor:
        _to_minor(bad_money, "NOK", table="reconciliations", pk=secret_wk, col="feil_kr")
    tb_minor = "".join(traceback.format_exception(exc_minor.value))
    assert "reconciliations.feil_kr" in str(exc_minor.value)
    assert "type=str" in str(exc_minor.value)
    assert exc_minor.value.__cause__ is None
    assert exc_minor.value.__suppress_context__ is True
    assert secret_wk not in tb_minor
    assert bad_money not in tb_minor

    with pytest.raises(V1ImportError) as exc_cur:
        _to_minor("10.00", bad_cur, table="reconciliations", pk=secret_wk, col="feil_kr")
    tb_cur = "".join(traceback.format_exception(exc_cur.value))
    assert exc_cur.value.__cause__ is None
    assert exc_cur.value.__suppress_context__ is True
    assert bad_cur not in tb_cur
    assert secret_wk not in tb_cur

    with pytest.raises(V1ImportError) as exc_minor_big:
        _to_minor(big_val, "NOK", table="reconciliations", pk=secret_wk, col="feil_kr")
    assert exc_minor_big.value.__cause__ is None
    assert exc_minor_big.value.__suppress_context__ is True
    assert big_val not in "".join(traceback.format_exception(exc_minor_big.value))

    # Real v1 order_amendments.baseline stores {product_id: [qty, name]} lists,
    # origin classification uses the same normalized milli-unit decoder as persistence,
    # malformed single entries do not drop valid sibling entries, and NaN/bad ratios
    # preserve NULL (reconciliations) or fall back to 0.0 (retro_scorecards).
    src = tmp_path / "v1_amend.db"
    _create_synthetic_v1_db(src)
    conn = sqlite3.connect(src)
    try:
        raw_removed = json.dumps(
            {
                "items": {
                    "item_groups": [
                        {
                            "name": "Fjernet",
                            "items": [
                                {"product_id": 101, "quantity": -1.0, "gross_amount": -50.0},
                                {"product_id": 102, "quantity": -1.0, "gross_amount": -30.0},
                            ],
                        }
                    ]
                }
            }
        )
        conn.execute("UPDATE orders SET raw = ? WHERE order_number = ?", (raw_removed, "ORD-1"))
        conn.execute(
            "CREATE TABLE IF NOT EXISTS order_amendments ("
            "order_number TEXT PRIMARY KEY, week_of TEXT, baseline TEXT, "
            "extra TEXT, agent_removed TEXT, updated_at TEXT)"
        )
        conn.execute(
            "INSERT INTO order_amendments "
            "(order_number, week_of, baseline, extra, agent_removed, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                "ORD-1",
                "2026-12-14",
                json.dumps({"101": [2.0, "Synthetic Label"]}),
                json.dumps({"101": 1.0}),
                json.dumps({"101": {"qty": 1.0}, "102": 0.0004, "103": "bad_entry"}),
                "2026-12-17T10:00:00Z",
            ),
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS reconciliations ("
            "week_of TEXT PRIMARY KEY, proposal_id INTEGER, order_number TEXT, "
            "recall REAL, precision_ REAL, diff TEXT, created_at TEXT)"
        )
        conn.execute(
            "INSERT INTO reconciliations "
            "(week_of, proposal_id, order_number, recall, precision_, diff, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("2026-12-14", None, "ORD-1", "NaN", "not_a_number", "{}", "2026-12-17T10:00:00Z"),
        )
        conn.execute(
            "INSERT INTO reconciliations "
            "(week_of, proposal_id, order_number, recall, precision_, diff, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("2026-12-07", None, "ORD-2", 1.25, -0.1, "{}", "2026-12-10T10:00:00Z"),
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS retro_scorecards ("
            "household_id TEXT, week_of TEXT, precision_lines REAL, precision_kr REAL, "
            "fp_lines INTEGER, fp_kr REAL, recall REAL, questions_week INTEGER, "
            "gap_share REAL, computed_at TEXT, PRIMARY KEY (household_id, week_of))"
        )
        conn.execute(
            "INSERT INTO retro_scorecards VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("default", "2026-12-14", "NaN", "bad", 0, 0.0, 1.3, 0, "inf", "2026-12-17T10:00:00Z"),
        )
        conn.commit()
    finally:
        conn.close()

    # Pre-read resilience verified via valid import on a clean amendment map without "bad_entry"
    # in B28 strict persistence; here we verify strict=True rejects bad_entry cleanly first.
    home_strict = Home.from_root(tmp_path / "skafferi-home-strict")
    clock = FixedClock(_T0)
    with pytest.raises(V1ImportError) as exc_strict:
        import_v1_database(
            src,
            home_strict,
            clock=clock,
            options=ImportOptions(
                household_id=HouseholdId("hh_strict"), skip_corrupt_null_pks=True
            ),
        )
    assert "bad_entry" not in str(exc_strict.value)
    assert "ORD-1" not in str(exc_strict.value)

    # Remove bad_entry only for the B28 persistence + removal origin verification; also test
    # non-strict pre-read resilience separately on an older amendment row (week_of < cutoff).
    conn2 = sqlite3.connect(src)
    try:
        conn2.execute(
            "UPDATE order_amendments SET agent_removed = ? WHERE order_number = ?",
            (json.dumps({"101": {"qty": 1.0}, "102": 0.0004}), "ORD-1"),
        )
        conn2.execute(
            "INSERT INTO order_amendments "
            "(order_number, week_of, baseline, extra, agent_removed, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                "ORD-2",
                "2024-02-05",
                "{}",
                "{}",
                json.dumps({"101": {"qty": 1.0}, "103": "bad_entry"}),
                "2024-02-05T10:00:00Z",
            ),
        )
        conn2.execute(
            "UPDATE orders SET raw = ? WHERE order_number = ?",
            (raw_removed, "ORD-2"),
        )
        conn2.commit()
    finally:
        conn2.close()

    home = Home.from_root(tmp_path / "skafferi-home-amend")
    res = import_v1_database(
        src,
        home,
        clock=clock,
        options=ImportOptions(household_id=HouseholdId("hh_amend"), skip_corrupt_null_pks=True),
    )
    assert res.counts["order_amendments"] == 1
    with open_database(home, mode="ro", clock=clock) as db:
        sku_101 = db.connection.execute("SELECT sku_id FROM sku WHERE ref = ?", ("101",)).fetchone()
        sku_102 = db.connection.execute("SELECT sku_id FROM sku WHERE ref = ?", ("102",)).fetchone()
        assert sku_101 is not None
        assert sku_102 is not None
        am_row = db.connection.execute(
            "SELECT baseline_json, extra_json, agent_removed_json FROM order_amendments"
        ).fetchone()
        assert am_row is not None
        assert json.loads(str(am_row[0])) == {str(sku_101[0]): 2000}
        assert json.loads(str(am_row[1])) == {str(sku_101[0]): 1000}
        assert json.loads(str(am_row[2])) == {str(sku_101[0]): 1000, str(sku_102[0]): 0}

        # Verify actual purchase_line_removal.origin values match normalized milli positivity.
        rem_origins = {
            (str(r[0]), int(r[1])): str(r[2])
            for r in db.connection.execute(
                "SELECT pe.external_ref, plr.sku_id, plr.origin "
                "FROM purchase_line_removal plr "
                "JOIN purchase_event pe ON pe.purchase_id = plr.purchase_id"
            ).fetchall()
        }
        assert rem_origins[("ORD-1", int(sku_101[0]))] == "agent_amendment"
        assert rem_origins[("ORD-1", int(sku_102[0]))] == "legacy_unknown"
        # Bad sibling entry in ORD-2 did not drop valid 101 agent_amendment origin.
        assert rem_origins[("ORD-2", int(sku_101[0]))] == "agent_amendment"

        rec_nan = db.connection.execute(
            "SELECT exact_sku_recall, precision_lines FROM reconciliations "
            "WHERE cycle_anchor_on = ?",
            ("2026-12-14",),
        ).fetchone()
        assert rec_nan == (None, None)
        rec_clamp = db.connection.execute(
            "SELECT exact_sku_recall, precision_lines FROM reconciliations "
            "WHERE cycle_anchor_on = ?",
            ("2026-12-07",),
        ).fetchone()
        assert rec_clamp == (1.0, 0.0)
        sc_row = db.connection.execute(
            "SELECT precision_lines, precision_spend, exact_sku_recall, gap_share "
            "FROM retro_scorecards"
        ).fetchone()
        assert sc_row == (0.0, 0.0, 1.0, 0.0)
