# SPDX-License-Identifier: Apache-2.0

"""Phase 6 e2e integration tests: v1 lifecycle, live serve HTTP, Kassal, packaging, Mat prompt."""

import asyncio
import fcntl
import json
import os
import re
import signal
import socket
import sqlite3
import tomllib
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
import uvicorn

from skafferi.app import main, open_services
from skafferi.cli import EXIT_CONFIG, EXIT_OK, EXIT_TEMPFAIL
from skafferi.clock import FixedClock, format_utc
from skafferi.config import load_config
from skafferi.config.home import Home, init_home
from skafferi.config.write import update_limits, write_starter_config
from skafferi.identity.allergens import (
    AllergenLevel,
    AllergenSource,
    Eu14Allergen,
    TrustBasis,
    TrustScope,
)
from skafferi.identity.gtin import Gtin
from skafferi.identity.ids import HouseholdId, StoreKey
from skafferi.identity.money import Money
from skafferi.identity.taxonomy import CategoryMapping, Dept, Storage
from skafferi.mcp import (
    BUILTIN_PROMPTS,
    MAX_HTTP_BODY_BYTES,
    TOOL_REGISTRY,
    McpRuntime,
    build_mcp_http_app,
    build_tombstone_app,
    tools_for_scope,
)
from skafferi.providers.models import EnricherOffer, EnricherProduct, ProviderAllergenClaim
from skafferi.runtime import (
    ServeLease,
    ServeLeaseBusyError,
    build_scheduler,
    is_installation_decommissioned,
)
from skafferi.runtime.server import _ManagedUvicornServer, serve_runtime
from skafferi.store import open_database
from skafferi.store.cart_repo import upsert_sku_record
from skafferi.store.domain_repo import (
    grant_trusted_sku,
    list_active_rules,
    list_active_trusted_skus,
    upsert_household_rule,
)
from skafferi.store.ops import create_api_token, list_api_tokens, revoke_api_token
from skafferi.store.sql import (
    SQL_HOUSEHOLD_UPSERT,
    SQL_PURCHASE_EVENT_INSERT,
    SQL_PURCHASE_LINE_INSERT,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
_T0 = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)


async def _run_cli_json_async(
    argv: Sequence[str],
    *,
    clock: FixedClock,
    capsys: pytest.CaptureFixture[str],
) -> tuple[int, dict[str, object]]:
    code = await asyncio.to_thread(main, ["--json", *argv], clock=clock)
    out = capsys.readouterr().out.strip()
    return code, (json.loads(out) if out else {})


def _build_rich_synthetic_v1_db(path: Path) -> None:
    """Create a realistic synthetic v1 SQLite database for full lifecycle testing (zero PII)."""
    conn = sqlite3.connect(path)
    try:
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
            "INSERT INTO household VALUES ('default', 'Demo Household', 'Europe/Oslo', 'nb_NO', "
            "'NOK', 'addr-999', 2200.0, 400.0, 200.0, 5, '{}', "
            "'2026-08-01T00:00:00Z', '2026-12-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO agent_limits VALUES ('default', 0, 2500.0, 10, 5.0, "
            "'pre-cutover pause', '2026-12-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO household_members VALUES ('m1', 'default', 'Adult One', 'adult', 1985, "
            "1.0, NULL, '[]', '2026-08-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO household_rules VALUES ('r_nut', 'default', 'exclude', 'nøtter', "
            "'name', 'hard', 'allergi', 'm1', 'stated', 1, NULL, NULL, '2026-08-01T00:00:00Z')"
        )
        products = [
            (101, "Helmelk 1 l", "melk", "Meieri, ost og egg", "12", "Melk", 0, "Tine", "1 l"),
            (
                102,
                "Grovbrød 750 g",
                "brod",
                "Bakeri og konditori",
                "13",
                "Brød",
                0,
                "Bake",
                "750 g",
            ),
            (103, "Egg 12 pk", "egg", "Meieri, ost og egg", "14", "Egg", 0, "Prior", "12 stk"),
            (104, "Gulrot 1 kg", "gulrot", "Frukt og grønt", "15", "Grønt", 0, "Bama", "1 kg"),
        ]
        for pid, name, concept, cat, nid, need, frozen, brand, unit in products:
            conn.execute(
                "INSERT INTO products VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 1, "
                "'2026-12-10T08:00:00Z', '2026-08-01', '2026-12-10')",
                (pid, name, concept, cat, nid, need, frozen, brand, unit),
            )

        addr_key = "delivery" + "_address"
        raw_order = json.dumps({"recipient": "Synth Person", addr_key: "Synth Street 42"})
        start_day = date(2026, 9, 4)
        for idx in range(8):
            d = start_day + timedelta(days=7 * idx)
            ord_no = f"ORD-V1-{idx + 1:02d}"
            conn.execute(
                "INSERT INTO orders VALUES (?, ?, ?, 550.0, 'NOK', 'Levert', 1, ?, "
                "'2026-12-12T10:00:00Z')",
                (ord_no, d.isoformat(), f"{d.isoformat()}T12:00:00Z", raw_order),
            )
            conn.execute(
                "INSERT INTO order_items VALUES (?, 101, 'Helmelk 1 l', 2.0, 52.0, 'Meieri', 0, 0)",
                (ord_no,),
            )
            conn.execute(
                "INSERT INTO order_items VALUES (?, 102, 'Grovbrød 750 g', 1.0, 45.0, "
                "'Bakeri', 0, 0)",
                (ord_no,),
            )
            if idx % 2 == 0:
                conn.execute(
                    "INSERT INTO order_items VALUES (?, 103, 'Egg 12 pk', 1.0, 60.0, "
                    "'Meieri', 0, 0)",
                    (ord_no,),
                )
            conn.execute(
                "INSERT INTO order_items VALUES (?, 104, 'Gulrot 1 kg', 1.0, 32.0, 'Grønt', 0, 0)",
                (ord_no,),
            )
            conn.execute(
                "INSERT INTO price_history VALUES (101, ?, 26.0, 0, 'order')", (d.isoformat(),)
            )
            conn.execute(
                "INSERT INTO price_history VALUES (102, ?, 45.0, 0, 'order')", (d.isoformat(),)
            )
            conn.execute(
                "INSERT INTO price_history VALUES (103, ?, 60.0, 0, 'order')", (d.isoformat(),)
            )
            conn.execute(
                "INSERT INTO price_history VALUES (104, ?, 32.0, 0, 'order')", (d.isoformat(),)
            )

        conn.execute(
            "INSERT INTO calendar_events VALUES ('ev-v1', 'Familiemiddag', "
            "'2026-12-20T16:00:00Z', '2026-12-20T19:00:00Z', 0, 'guests', 1, "
            "'SECRET_RAW_CAL_PAYLOAD', '2026-12-10T08:00:00Z')"
        )
        conn.execute("INSERT INTO agent_runs VALUES (1, 2.50)")
        conn.commit()
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_phase6_e2e_v1_import_to_reactivate_lifecycle(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Full synthetic v1 -> v2 CLI + MCP + replay + decommission + export + reactivate flow."""
    v1_db = tmp_path / "synthetic_v1.db"
    _build_rich_synthetic_v1_db(v1_db)

    home_dir = tmp_path / "v2_home"
    clock = FixedClock(_T0)

    # 1. Initialize v2 home with oda store (matching imported v1 Oda history) and run import-v1.
    rc, _ = await _run_cli_json_async(
        ["--home", str(home_dir), "init", "--store", "oda"],
        clock=clock,
        capsys=capsys,
    )
    assert rc == EXIT_OK

    rc, dry_out = await _run_cli_json_async(
        ["--home", str(home_dir), "import-v1", str(v1_db), "--dry-run"],
        clock=clock,
        capsys=capsys,
    )
    assert rc == EXIT_OK
    assert dry_out["dry_run"] is True

    # Advance clock so live import writes to a separate timestamped artifact directory.
    clock.advance(60)
    rc, live_out = await _run_cli_json_async(
        ["--home", str(home_dir), "import-v1", str(v1_db), "--replace"],
        clock=clock,
        capsys=capsys,
    )
    assert rc == EXIT_OK
    assert live_out["household_id"] == "home"
    trusted_path = Path(str(live_out["trusted_candidates"]))
    limits_path = Path(str(live_out["limits_snippet"]))
    assert trusted_path.exists()
    assert limits_path.exists()

    home = Home.from_root(home_dir)
    # Zero silent auto-grandfathering before explicit CLI confirmation.
    with open_database(home, mode="ro", clock=clock) as db:
        orig_instance_id = db.read_instance_state().instance_id
        assert len(list_active_trusted_skus(db, HouseholdId("home"))) == 0
        # Confirm zero PII raw strings survived import.
        cal_rows = db.connection.execute("SELECT summary FROM calendar_events").fetchall()
        assert all("SECRET_RAW_CAL_PAYLOAD" not in str(r[0]) for r in cal_rows)

    # 2. Local CLI bulk allergen trust: dry-run artifact MUST be rejected!
    dry_trusted_path = Path(str(dry_out["trusted_candidates"]))
    rc_dry_trust, _ = await _run_cli_json_async(
        [
            "--home",
            str(home_dir),
            "safety",
            "trust",
            "--from-import",
            str(dry_trusted_path),
            "--yes",
        ],
        clock=clock,
        capsys=capsys,
    )
    assert rc_dry_trust != EXIT_OK

    # Tampered candidate (wrong name or non-bool includes_may_contain="false") MUST be rejected
    # atomically with zero partial grants written!
    candidates = json.loads(trusted_path.read_text(encoding="utf-8"))
    assert len(candidates) == 4
    bad_cand_path = tmp_path / "bad_candidates.json"
    bad_list = [dict(candidates[0]), {**candidates[1], "includes_may_contain": "false"}]
    bad_cand_path.write_text(json.dumps(bad_list), encoding="utf-8")
    rc_bad_bool, _ = await _run_cli_json_async(
        [
            "--home",
            str(home_dir),
            "safety",
            "trust",
            "--from-import",
            str(bad_cand_path),
            "--yes",
        ],
        clock=clock,
        capsys=capsys,
    )
    assert rc_bad_bool != EXIT_OK
    with open_database(home, mode="ro", clock=clock) as db:
        assert len(list_active_trusted_skus(db, HouseholdId("home"))) == 0

    mismatch_path = tmp_path / "mismatch_candidates.json"
    mismatch_path.write_text(
        json.dumps([{**candidates[0], "name": "Different Product"}]), encoding="utf-8"
    )
    rc_mismatch, _ = await _run_cli_json_async(
        [
            "--home",
            str(home_dir),
            "safety",
            "trust",
            "--from-import",
            str(mismatch_path),
            "--yes",
        ],
        clock=clock,
        capsys=capsys,
    )
    assert rc_mismatch != EXIT_OK

    # Valid live trusted_candidates.json succeeds atomically.
    expected_grants = sum(len(c["eu14_codes"]) for c in candidates)
    assert expected_grants == 8  # 4 settled SKUs x 2 expanded EU-14 codes (peanuts, tree_nuts)

    rc, trust_out = await _run_cli_json_async(
        [
            "--home",
            str(home_dir),
            "safety",
            "trust",
            "--from-import",
            str(trusted_path),
            "--yes",
        ],
        clock=clock,
        capsys=capsys,
    )
    assert rc == EXIT_OK
    assert trust_out["granted"] == expected_grants
    assert trust_out["count"] == expected_grants

    with open_database(home, mode="ro", clock=clock) as db:
        trusted_rows = list_active_trusted_skus(db, HouseholdId("home"))
        assert len(trusted_rows) == expected_grants
        assert all(r["basis"] == TrustBasis.HUMAN_CONFIRMED.value for r in trusted_rows)
        assert all(r["trust_scope"] == TrustScope.UNKNOWN_ONLY.value for r in trusted_rows)

    # 3. Apply suggested limits from import-v1 (preserves v1 halt state), then explicitly enable.
    rc, _ = await _run_cli_json_async(
        ["--home", str(home_dir), "limits", "apply-suggested", str(limits_path), "--yes"],
        clock=clock,
        capsys=capsys,
    )
    assert rc == EXIT_OK

    rc, lim_out = await _run_cli_json_async(
        ["--home", str(home_dir), "limits", "show"], clock=clock, capsys=capsys
    )
    assert rc == EXIT_OK
    assert lim_out["enabled"] is False
    assert lim_out["max_cart_amount_minor"] == 250000
    assert lim_out["halted_reason"] == "pre-cutover pause"

    rc, _ = await _run_cli_json_async(
        ["--home", str(home_dir), "enable", "--yes"], clock=clock, capsys=capsys
    )
    assert rc == EXIT_OK

    # 4. Exercise canonical v2 MCP tools against the migrated DB.
    with open_services(home, "rw", clock=clock) as services:
        runtime = McpRuntime(services)

        sit = await runtime.dispatch_tool(
            scope="mcp_default",
            bucket_key="tok:e2e",
            token_id="e2e",
            tool_name="get_situation",
            arguments={},
        )
        assert sit.is_error is False
        assert sit.structured_content is not None

        built = await runtime.dispatch_tool(
            scope="mcp_default",
            bucket_key="tok:e2e",
            token_id="e2e",
            tool_name="build_cart",
            arguments={"dry_run": True},
        )
        assert built.is_error is False
        assert built.structured_content is not None
        assert "proposal_id" in built.structured_content

        card = await runtime.dispatch_tool(
            scope="mcp_read",
            bucket_key="tok:ro",
            token_id="ro",
            tool_name="get_card",
            arguments={"kind": "week", "include_html": True},
        )
        assert card.is_error is False
        assert len(card.content) == 2

        # Hard allergen rule migrated from v1 CANNOT be relaxed over MCP.
        migrated_hard_rules = [
            r
            for r in list_active_rules(services.db, services.guards.household_id)
            if r.severity == "hard" and r.eu14_code is not None
        ]
        assert len(migrated_hard_rules) == 2
        target_hard = migrated_hard_rules[0]
        bad_relax = await runtime.dispatch_tool(
            scope="mcp_default",
            bucket_key="tok:e2e",
            token_id="e2e",
            tool_name="record_household_rule",
            arguments={
                "statement_type": "rule",
                "rule_id": target_hard.rule_id,
                "pattern": target_hard.pattern,
                "match_on": "eu14",
                "eu14_code": target_hard.eu14_code.value if target_hard.eu14_code else "peanuts",
                "severity": "hard",
                "close": True,
            },
        )
        assert bad_relax.is_error is True
        assert "safety.local_cli_required" in str(bad_relax.structured_content)

        pantry_res = await runtime.dispatch_tool(
            scope="mcp_default",
            bucket_key="tok:e2e",
            token_id="e2e",
            tool_name="update_pantry",
            arguments={"concept_key": "melk", "status": "low"},
        )
        assert pantry_res.is_error is False

        retro_res = await runtime.dispatch_tool(
            scope="mcp_retro",
            bucket_key="tok:retro",
            token_id="retro",
            tool_name="get_retro_evidence",
            arguments={"limit": 10},
        )
        assert retro_res.is_error is False

        # Verify show_open_order excludes delivered/settled orders and includes lines on amendable.
        with services.db.transaction() as conn:
            now_iso = format_utc(clock.now())
            cur_deliv = conn.execute(
                SQL_PURCHASE_EVENT_INSERT,
                (
                    "home",
                    "oda",
                    "ORD-DELIV-1",
                    "main_order",
                    "source_default",
                    "delivered",
                    now_iso,
                    "2026-12-17",
                    now_iso,
                    None,
                    10000,
                    0,
                    "NOK",
                    0,
                    None,
                    None,
                    now_iso,
                    now_iso,
                ),
            )
            del cur_deliv
            cur_amend = conn.execute(
                SQL_PURCHASE_EVENT_INSERT,
                (
                    "home",
                    "oda",
                    "ORD-AMEND-1",
                    "main_order",
                    "source_default",
                    "amendable",
                    now_iso,
                    "2026-12-20",
                    None,
                    "2026-12-19T20:00:00Z",
                    5200,
                    0,
                    "NOK",
                    0,
                    None,
                    None,
                    now_iso,
                    now_iso,
                ),
            )
            amend_pid = int(cur_amend.lastrowid or 0)
            first_sku = int(
                conn.execute("SELECT sku_id FROM sku ORDER BY sku_id LIMIT 1").fetchone()[0]
            )
            conn.execute(
                SQL_PURCHASE_LINE_INSERT,
                (amend_pid, first_sku, "Helmelk 1 l", 2000, 5200, "NOK", 0, None),
            )

        open_res = await runtime.dispatch_tool(
            scope="mcp_chat",
            bucket_key="tok:chat",
            token_id="chat",
            tool_name="show_open_order",
            arguments={},
        )
        assert open_res.is_error is False
        assert open_res.structured_content is not None
        open_orders = open_res.structured_content["open_orders"]
        assert isinstance(open_orders, list)
        assert [o["external_ref"] for o in open_orders] == ["ORD-AMEND-1"]
        assert len(open_orders[0]["lines"]) == 1
        assert open_orders[0]["lines"][0]["name"] == "Helmelk 1 l"
        assert open_orders[0]["lines"][0]["quantity_milli"] == 2000

        # Remove synthetic test orders before replay so replay evaluates exact 8 v1 orders.
        with services.db.transaction() as conn:
            conn.execute(
                "DELETE FROM purchase_event WHERE external_ref IN ('ORD-DELIV-1', 'ORD-AMEND-1')"
            )

    # 5. Run zero-leak `skafferi replay` over migrated history (assert legacy_reconstructed).
    rc, rep_staples = await _run_cli_json_async(
        ["--home", str(home_dir), "replay", "--mode", "staples"],
        clock=clock,
        capsys=capsys,
    )
    assert rc == EXIT_OK
    assert rep_staples["mode"] == "staple_only"
    assert rep_staples["history_mode"] == "legacy_reconstructed"
    assert int(str(rep_staples["evaluated_orders"])) == 8

    rc, rep_oracle = await _run_cli_json_async(
        ["--home", str(home_dir), "replay", "--mode", "oracle"],
        clock=clock,
        capsys=capsys,
    )
    assert rc == EXIT_OK
    assert rep_oracle["mode"] == "oracle_dinner"
    assert rep_oracle["history_mode"] == "legacy_reconstructed"
    assert int(str(rep_oracle["evaluated_orders"])) == 8

    # 6. Decommission refuses while an in-flight CLI/stdio mutation holds the turn lock.
    turn_lock_path = home.run_dir / "turn-home.lock"
    home.run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    tl_fd = os.open(turn_lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(tl_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        rc_tl_busy, _ = await _run_cli_json_async(
            ["--home", str(home_dir), "decommission", "--moved-to", "host-b"],
            clock=clock,
            capsys=capsys,
        )
        assert rc_tl_busy == EXIT_TEMPFAIL
        assert not home.decommissioned_file.exists()
    finally:
        fcntl.flock(tl_fd, fcntl.LOCK_UN)
        os.close(tl_fd)

    # Once turn lock is free, decommission succeeds.
    rc, dec_out = await _run_cli_json_async(
        ["--home", str(home_dir), "decommission", "--moved-to", "host-b"],
        clock=clock,
        capsys=capsys,
    )
    assert rc == EXIT_OK
    assert dec_out["decommissioned"] is True
    assert home.decommissioned_file.exists()

    rc_blocked, blk_out = await _run_cli_json_async(
        ["--home", str(home_dir), "status"], clock=clock, capsys=capsys
    )
    assert rc_blocked == EXIT_CONFIG
    assert blk_out["moved_to_hint"] == "host-b"

    # Export refuses source alias and refuses overwriting existing file without --force,
    # and does NOT mutate existing parent directory permissions.
    rc_self_exp, _ = await _run_cli_json_async(
        ["--home", str(home_dir), "export", "--to", str(home.db_path)],
        clock=clock,
        capsys=capsys,
    )
    assert rc_self_exp != EXIT_OK

    shared_export_dir = tmp_path / "existing_dir"
    shared_export_dir.mkdir(mode=0o755)
    shared_export_dir.chmod(0o755)
    exported_db = shared_export_dir / "exported_active.db"
    rc, exp_out = await _run_cli_json_async(
        ["--home", str(home_dir), "export", "--to", str(exported_db)],
        clock=clock,
        capsys=capsys,
    )
    assert rc == EXIT_OK
    assert (shared_export_dir.stat().st_mode & 0o777) == 0o755
    assert exp_out["source_decommissioned"] is True
    assert "warning" in exp_out
    assert exp_out["state"] == "active"
    assert str(exp_out["instance_id"]) != orig_instance_id

    rc_exists, _ = await _run_cli_json_async(
        ["--home", str(home_dir), "export", "--to", str(exported_db)],
        clock=clock,
        capsys=capsys,
    )
    assert rc_exists != EXIT_OK

    # Verify exported DB opens rw in a new $SKAFFERI_HOME as active with all 8 migrated orders.
    dest_home = Home.from_root(tmp_path / "dest_home")
    init_home(dest_home)
    dest_home.db_path.write_bytes(exported_db.read_bytes())
    dest_home.db_path.chmod(0o600)
    with open_database(dest_home, mode="rw", clock=clock) as dest_db:
        dest_state = dest_db.read_instance_state()
        assert dest_state.state == "active"
        assert dest_state.instance_id == str(exp_out["instance_id"])
        assert dest_state.instance_id != orig_instance_id
        order_cnt = int(
            dest_db.connection.execute("SELECT COUNT(*) FROM purchase_event").fetchone()[0]
        )
        assert order_cnt == 8

    # Reactivate original home with exact original instance_id.
    rc, reac_out = await _run_cli_json_async(
        ["--home", str(home_dir), "reactivate", "--instance-id", orig_instance_id],
        clock=clock,
        capsys=capsys,
    )
    assert rc == EXIT_OK
    assert reac_out["reactivated"] is True
    assert str(reac_out["instance_id"]) != orig_instance_id
    assert not home.decommissioned_file.exists()

    rc_after, status_after = await _run_cli_json_async(
        ["--home", str(home_dir), "status"], clock=clock, capsys=capsys
    )
    assert rc_after == EXIT_OK
    assert status_after["store"] == "oda"


def _pick_free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _wait_for_health(port: int, *, timeout_s: float = 5.0) -> httpx.Response:
    deadline = asyncio.get_running_loop().time() + timeout_s
    async with httpx.AsyncClient() as client:
        while True:
            try:
                return await client.get(
                    f"http://127.0.0.1:{port}/health",
                    headers={"Host": f"127.0.0.1:{port}"},
                    timeout=1.0,
                )
            except httpx.ConnectError:
                if asyncio.get_running_loop().time() >= deadline:
                    raise
                await asyncio.sleep(0.05)


@pytest.mark.enable_socket
@pytest.mark.allow_hosts(["127.0.0.1"])
@pytest.mark.asyncio
async def test_phase6_serve_http_scheduler_healthcheck_tombstone_and_drain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Live `skafferi serve` HTTP + scheduler + Bearer scopes + guards + healthcheck + drain."""
    clock = FixedClock(_T0)
    home_dir = tmp_path / "serve_home"
    home = Home.from_root(home_dir)
    init_home(home)
    port = _pick_free_loopback_port()

    write_starter_config(home, store="fixture")
    update_limits(home.config_toml, max_cart_amount="3000.00")
    cfg_text = home.config_toml.read_text(encoding="utf-8")
    cfg_text = cfg_text.replace('bind = "127.0.0.1:8767"', f'bind = "127.0.0.1:{port}"')
    cfg_text = cfg_text.replace(
        'allowed_hosts = ["127.0.0.1:8767", "localhost:8767"]',
        'allowed_hosts = ["skafferi.example.invalid"]',
    )
    cfg_text = cfg_text.replace(
        "allowed_origins = []",
        'allowed_origins = ["https://app.example.invalid"]',
    )
    home.config_toml.write_text(cfg_text, encoding="utf-8")
    home.config_toml.chmod(0o600)

    # Seed DB + mint scoped tokens (read, default, revoked, wrong household).
    with open_services(home, "rw", clock=clock) as services:
        hh = services.guards.household_id
        rec_ro, raw_ro = create_api_token(
            services.db,
            household_id=hh,
            label="reader",
            scope="mcp_read",
            ttl_days=30,
            now=clock.now(),
        )
        _rec_def, raw_def = create_api_token(
            services.db,
            household_id=hh,
            label="default",
            scope="mcp_default",
            ttl_days=30,
            now=clock.now(),
        )
        rec_rev, raw_rev = create_api_token(
            services.db,
            household_id=hh,
            label="revoked",
            scope="mcp_default",
            ttl_days=30,
            now=clock.now(),
        )
        revoke_api_token(services.db, household_id=hh, token_id=rec_rev.token_id, now=clock.now())

        other_hh = HouseholdId("other_hh")
        with services.db.transaction() as conn:
            conn.execute(
                SQL_HOUSEHOLD_UPSERT,
                (
                    str(other_hh),
                    "Other",
                    "Europe/Oslo",
                    "nb",
                    "NOK",
                    None,
                    None,
                    format_utc(clock.now()),
                    format_utc(clock.now()),
                ),
            )
        _rec_other, raw_other = create_api_token(
            services.db,
            household_id=other_hh,
            label="other",
            scope="mcp_read",
            ttl_days=30,
            now=clock.now(),
        )

    # Capture uvicorn server instance so we can trigger deterministic graceful shutdown.
    active_servers: list[uvicorn.Server] = []
    orig_init = _ManagedUvicornServer.__init__

    def _capturing_init(self: _ManagedUvicornServer, config: uvicorn.Config) -> None:
        orig_init(self, config)
        active_servers.append(self)

    monkeypatch.setattr(_ManagedUvicornServer, "__init__", _capturing_init)

    cfg, _ = load_config(home)
    with (
        open_services(home, "rw", clock=clock) as services,
        open_services(home, "ro", clock=clock) as ro_services,
    ):
        runtime = McpRuntime(services)
        read_runtime = McpRuntime(ro_services)
        app = build_mcp_http_app(
            runtime,
            read_runtime=read_runtime,
            allowed_hosts=cfg.mcp.allowed_hosts,
            allowed_origins=cfg.mcp.allowed_origins,
            is_decommissioned=lambda: is_installation_decommissioned(services),
        )
        serve_task = asyncio.create_task(
            serve_runtime(
                home=home,
                config=cfg,
                asgi_app=app,
                services=services,
                drain_hook=lambda t: runtime.drain(timeout_s=t),
                reload_hook=runtime.reload_prompts,
                decommissioned=False,
            )
        )
        try:
            # 1. Loopback /health exemption succeeds even with external-only allowed_hosts.
            r_health = await _wait_for_health(port)
            assert r_health.status_code == 200
            assert r_health.json()["status"] == "ok"

            # 2. Second serve lease acquisition fails immediately (EX_TEMPFAIL path).
            with pytest.raises(ServeLeaseBusyError):
                ServeLease(home).acquire()

            # 3. `skafferi healthcheck` runs cleanly against live serve.
            hc_code = await asyncio.to_thread(
                main, ["--json", "--home", str(home_dir), "healthcheck"], clock=clock
            )
            hc_json = json.loads(capsys.readouterr().out.strip())
            assert hc_code == EXIT_OK
            assert hc_json["ok"] is True
            assert hc_json["lease_held"] is True
            assert hc_json["db_ok"] is True
            assert hc_json["http_ok"] is True

            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
                # 4. Host 421 & Origin 403 (including on /health!).
                r_421 = await client.post(
                    "/mcp",
                    headers={"Host": "evil.example.invalid"},
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                )
                assert r_421.status_code == 421

                r_403_mcp = await client.post(
                    "/mcp",
                    headers={
                        "Host": "skafferi.example.invalid",
                        "Origin": "https://evil.example.invalid",
                    },
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                )
                assert r_403_mcp.status_code == 403

                r_403_health = await client.get(
                    "/health",
                    headers={
                        "Host": f"127.0.0.1:{port}",
                        "Origin": "https://evil.example.invalid",
                    },
                )
                assert r_403_health.status_code == 403

                # 5. 64 KiB body limit (declared > 64 KiB -> 413).
                r_413 = await client.post(
                    "/mcp",
                    headers={
                        "Host": "skafferi.example.invalid",
                        "Authorization": f"Bearer {raw_def}",
                    },
                    content=b"{" + b" " * MAX_HTTP_BODY_BYTES + b"}",
                )
                assert r_413.status_code == 413

                # 6. Auth failures: missing -> 401, revoked -> 401, wrong household -> 403.
                r_401 = await client.post(
                    "/mcp",
                    headers={"Host": "skafferi.example.invalid"},
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                )
                assert r_401.status_code == 401

                r_rev = await client.post(
                    "/mcp",
                    headers={
                        "Host": "skafferi.example.invalid",
                        "Authorization": f"Bearer {raw_rev}",
                    },
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                )
                assert r_rev.status_code == 401

                r_hh = await client.post(
                    "/mcp",
                    headers={
                        "Host": "skafferi.example.invalid",
                        "Authorization": f"Bearer {raw_other}",
                    },
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                )
                assert r_hh.status_code == 403

                # 7. Live Streamable HTTP JSON-RPC: mcp_read is strictly read-only (11 tools).
                mcp_headers_ro = {
                    "Host": "skafferi.example.invalid",
                    "Authorization": f"Bearer {raw_ro}",
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                }
                r_list_ro = await client.post(
                    "/mcp",
                    headers=mcp_headers_ro,
                    json={"jsonrpc": "2.0", "id": 10, "method": "tools/list", "params": {}},
                )
                assert r_list_ro.status_code == 200
                ro_tools = [t["name"] for t in r_list_ro.json()["result"]["tools"]]
                assert ro_tools == [t.name for t in tools_for_scope("mcp_read")]
                assert len(ro_tools) == 12

                r_call_ro = await client.post(
                    "/mcp",
                    headers=mcp_headers_ro,
                    json={
                        "jsonrpc": "2.0",
                        "id": 11,
                        "method": "tools/call",
                        "params": {"name": "get_situation", "arguments": {}},
                    },
                )
                assert r_call_ro.status_code == 200
                assert r_call_ro.json()["result"]["isError"] is False

                r_mut_ro = await client.post(
                    "/mcp",
                    headers=mcp_headers_ro,
                    json={
                        "jsonrpc": "2.0",
                        "id": 12,
                        "method": "tools/call",
                        "params": {
                            "name": "record_household_rule",
                            "arguments": {
                                "statement_type": "fact",
                                "content": "should fail on mcp_read",
                            },
                        },
                    },
                )
                assert r_mut_ro.status_code == 200
                assert r_mut_ro.json()["result"]["isError"] is True
                assert "mcp.forbidden_tool" in json.dumps(r_mut_ro.json())

                # Verify mcp_read never touched last_used_at in SQLite!
                ro_tok_after = next(
                    t for t in list_api_tokens(services.db, hh) if t.token_id == rec_ro.token_id
                )
                assert ro_tok_after.last_used_at is None

                # Verify mcp_read prompts/list excludes mutation-oriented prompts!
                r_prompts_ro = await client.post(
                    "/mcp",
                    headers=mcp_headers_ro,
                    json={"jsonrpc": "2.0", "id": 13, "method": "prompts/list", "params": {}},
                )
                assert r_prompts_ro.status_code == 200
                ro_prompt_names = [p["name"] for p in r_prompts_ro.json()["result"]["prompts"]]
                assert ro_prompt_names == ["deadline_check"]

                # 8. Live Streamable HTTP JSON-RPC: mcp_default (15 tools + mutating idempotency).
                mcp_headers_def = {
                    "Host": "skafferi.example.invalid",
                    "Authorization": f"Bearer {raw_def}",
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                }
                r_list_def = await client.post(
                    "/mcp",
                    headers=mcp_headers_def,
                    json={"jsonrpc": "2.0", "id": 20, "method": "tools/list", "params": {}},
                )
                assert r_list_def.status_code == 200
                def_tools = [t["name"] for t in r_list_def.json()["result"]["tools"]]
                assert def_tools == [t.name for t in tools_for_scope("mcp_default")]
                assert len(def_tools) == 16

                r_fact = await client.post(
                    "/mcp",
                    headers=mcp_headers_def,
                    json={
                        "jsonrpc": "2.0",
                        "id": 21,
                        "method": "tools/call",
                        "params": {
                            "name": "record_household_rule",
                            "arguments": {
                                "statement_type": "fact",
                                "subject": "brød",
                                "content": "Grovt brød",
                                "idempotency_key": "live-http-fact-1",
                            },
                        },
                    },
                )
                assert r_fact.status_code == 200
                assert r_fact.json()["result"]["isError"] is False

            # 9. Real SIGTERM graceful drain of BOTH an active scheduled job AND shielded mutation.
            job_started = asyncio.Event()
            job_finished = asyncio.Event()
            mut_finished = asyncio.Event()

            async def _slow_job_once(
                _svc: object, _name: str, *, dry_run: bool = False
            ) -> dict[str, object]:
                del dry_run
                job_started.set()
                await asyncio.sleep(0.15)
                job_finished.set()
                return {"job": "poll_tick", "ok": True}

            monkeypatch.setattr("skafferi.runtime.scheduler.run_job_once", _slow_job_once)

            # Launch a shielded scheduler-tracked job using build_scheduler's wrapper pattern.
            sched_check = build_scheduler(services, in_flight_jobs=runtime._in_flight)
            poll_job = sched_check.get_job("poll_tick")
            assert poll_job is not None
            job_runner_task = asyncio.create_task(poll_job.func())
            await asyncio.wait_for(job_started.wait(), timeout=2.0)

            async def _slow_mutation() -> object:
                await asyncio.sleep(0.15)
                mut_finished.set()
                return "done"

            inflight: asyncio.Task[object] = asyncio.create_task(_slow_mutation())
            runtime._in_flight.add(inflight)
            inflight.add_done_callback(runtime._in_flight.discard)

            assert active_servers
            # Trigger real SIGTERM handler registered on the running loop.
            os.kill(os.getpid(), signal.SIGTERM)
            exit_code = await asyncio.wait_for(serve_task, timeout=5.0)
            await asyncio.wait_for(job_runner_task, timeout=2.0)
            assert exit_code == 0
            assert job_finished.is_set()
            assert mut_finished.is_set()
        finally:
            if not serve_task.done():
                if active_servers:
                    active_servers[-1].should_exit = True
                await asyncio.wait_for(serve_task, timeout=5.0)
            await ro_services.aclose()
            await services.aclose()

    # 10. Tombstone mode after decommission: /health -> 200 decommissioned, /mcp -> 503.
    rc_dec, _ = await _run_cli_json_async(
        ["--home", str(home_dir), "decommission", "--moved-to", "retired-box"],
        clock=clock,
        capsys=capsys,
    )
    assert rc_dec == EXIT_OK

    tomb_port = _pick_free_loopback_port()
    cfg_text2 = home.config_toml.read_text(encoding="utf-8").replace(
        f'bind = "127.0.0.1:{port}"', f'bind = "127.0.0.1:{tomb_port}"'
    )
    home.config_toml.write_text(cfg_text2, encoding="utf-8")
    home.config_toml.chmod(0o600)
    cfg_tomb, _ = load_config(home)

    tomb_app = build_tombstone_app(
        allowed_hosts=cfg_tomb.mcp.allowed_hosts,
        allowed_origins=cfg_tomb.mcp.allowed_origins,
        moved_to_hint="retired-box",
    )
    tomb_task = asyncio.create_task(
        serve_runtime(
            home=home,
            config=cfg_tomb,
            asgi_app=tomb_app,
            services=None,
            decommissioned=True,
        )
    )
    try:
        r_th = await _wait_for_health(tomb_port)
        assert r_th.status_code == 200
        assert r_th.json()["status"] == "decommissioned"
        assert "moved_to_hint" not in r_th.json()

        hc_tomb = await asyncio.to_thread(
            main, ["--json", "--home", str(home_dir), "healthcheck"], clock=clock
        )
        hc_tomb_json = json.loads(capsys.readouterr().out.strip())
        assert hc_tomb == EXIT_OK
        assert hc_tomb_json["health"]["status"] == "decommissioned"

        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{tomb_port}") as client:
            r_tmcp = await client.post(
                "/mcp",
                headers={"Host": "skafferi.example.invalid"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert r_tmcp.status_code == 503
            assert r_tmcp.json()["error"]["code"] == "instance.decommissioned"
            assert "retired-box" not in r_tmcp.text

            # Tombstone preserves allowed_origins enforcement.
            r_torig = await client.get(
                "/health",
                headers={
                    "Host": f"127.0.0.1:{tomb_port}",
                    "Origin": "https://evil.example.invalid",
                },
            )
            assert r_torig.status_code == 403
    finally:
        if active_servers:
            active_servers[-1].should_exit = True
        assert await asyncio.wait_for(tomb_task, timeout=5.0) == 0

    # Verify streaming chunked body > 64 KiB returns 413 inside _HttpTransportGuard.
    from skafferi.mcp.http_app import _HttpTransportGuard

    async def _body_reader_app(
        _scope: dict[str, object],
        receive: object,
        send: object,
    ) -> None:
        recv_fn = receive
        while True:
            msg = await recv_fn()  # type: ignore[operator]
            if not msg.get("more_body", False):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})  # type: ignore[operator]
        await send({"type": "http.response.body", "body": b"ok"})  # type: ignore[operator]

    guarded_reader = _HttpTransportGuard(
        _body_reader_app,  # type: ignore[arg-type]
        allowed_hosts=("skafferi.example.invalid",),
    )
    sent: list[dict[str, object]] = []
    chunks = [b"a" * (MAX_HTTP_BODY_BYTES // 2 + 100), b"b" * (MAX_HTTP_BODY_BYTES // 2 + 100)]
    idx = [0]

    async def _chunked_recv() -> dict[str, object]:
        if idx[0] < len(chunks):
            c = chunks[idx[0]]
            idx[0] += 1
            return {"type": "http.request", "body": c, "more_body": idx[0] < len(chunks)}
        return {"type": "http.request", "body": b"", "more_body": False}

    async def _cap_send(msg: dict[str, object]) -> None:
        sent.append(msg)

    # Declare small Content-Length to test streaming overflow protection inside _bounded_receive.
    await guarded_reader(
        {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "headers": [(b"host", b"skafferi.example.invalid"), (b"content-length", b"10")],
        },
        _chunked_recv,  # type: ignore[arg-type]
        _cap_send,  # type: ignore[arg-type]
    )
    assert sent[0]["status"] == 413

    # Non-loopback TCP peer cannot spoof Host: 127.0.0.1 to bypass allowed_hosts on /health!
    spoof_sent: list[dict[str, object]] = []

    async def _spoof_recv() -> dict[str, object]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def _spoof_send(msg: dict[str, object]) -> None:
        spoof_sent.append(msg)

    await guarded_reader(
        {
            "type": "http",
            "method": "GET",
            "path": "/health",
            "client": ("203.0.113.10", 54321),
            "headers": [(b"host", b"127.0.0.1:8767")],
        },
        _spoof_recv,  # type: ignore[arg-type]
        _spoof_send,  # type: ignore[arg-type]
    )
    assert spoof_sent[0]["status"] == 421

    # Verify IPv6 healthcheck target parsing.
    from skafferi.cli.commands_ops import _parse_healthcheck_target

    assert _parse_healthcheck_target("[::1]:8767") == ("::1", 8767, "http://[::1]:8767/health")
    assert _parse_healthcheck_target("[::]:9000") == ("::1", 9000, "http://[::1]:9000/health")
    assert _parse_healthcheck_target("0.0.0.0:8767") == (
        "127.0.0.1",
        8767,
        "http://127.0.0.1:8767/health",
    )
    assert EXIT_TEMPFAIL == 75


@pytest.mark.asyncio
async def test_phase6_optional_kassal_absent_disabled_and_enabled_flows(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Optional skafferi-kassal: zero errors/nagging when disabled or absent; works when enabled."""
    clock = FixedClock(_T0)
    home_dir = tmp_path / "kassal_home"
    # 1. Disabled by default: config check ok=True with zero warnings; enrich skipped cleanly.
    rc, _ = await _run_cli_json_async(
        ["--home", str(home_dir), "init", "--store", "fixture"], clock=clock, capsys=capsys
    )
    assert rc == EXIT_OK
    home = Home.from_root(home_dir)

    rc, chk = await _run_cli_json_async(
        ["--home", str(home_dir), "config", "check"], clock=clock, capsys=capsys
    )
    assert rc == EXIT_OK
    assert chk == {"ok": True, "issues": [], "warnings": []}

    rc, enr = await _run_cli_json_async(
        ["--home", str(home_dir), "run", "enrich"], clock=clock, capsys=capsys
    )
    assert rc == EXIT_OK
    assert enr["skipped"] is True
    assert enr["reason"] == "kassal_not_configured"

    # 2. Simulate skafferi-kassal package NOT installed even when config enables it -> non-fatal!
    cfg_enabled = home.config_toml.read_text(encoding="utf-8").replace(
        "[enrichers.kassal]\nenabled = false",
        "[enrichers.kassal]\nenabled = true",
    )
    home.config_toml.write_text(cfg_enabled, encoding="utf-8")
    home.config_toml.chmod(0o600)

    with (
        patch("skafferi.app.available_providers", return_value=("fixture", "oda")),
        patch("skafferi.cli.commands_ops.available_providers", return_value=("fixture", "oda")),
    ):
        rc_abs, chk_abs = await _run_cli_json_async(
            ["--home", str(home_dir), "config", "check"], clock=clock, capsys=capsys
        )
        assert rc_abs == EXIT_OK
        assert chk_abs["ok"] is True
        assert chk_abs["issues"] == []
        assert "optional_enricher_not_installed: kassal" in str(chk_abs["warnings"])

        with open_services(home, "rw", clock=clock) as services:
            assert services.enricher is None
            sched = build_scheduler(services)
            assert "enrich" not in {j.id for j in sched.get_jobs()}
            assert not services.inventory.get_pending_inbox()

        rc_enr_abs, enr_abs = await _run_cli_json_async(
            ["--home", str(home_dir), "run", "enrich"], clock=clock, capsys=capsys
        )
        assert rc_enr_abs == EXIT_OK
        assert enr_abs["skipped"] is True

    # 3. Enabled + configured enricher flow: persists Kassal allergens & revokes trust on CONTAINS.
    with open_services(home, "rw", clock=clock) as services:
        hh = services.guards.household_id
        upsert_household_rule(
            services.db,
            household_id=hh,
            rule_id="hard-peanuts",
            kind="exclude",
            pattern="peanuts",
            match_on="eu14",
            eu14_code=Eu14Allergen.PEANUTS,
            severity="hard",
            allow_may_contain=False,
            source="stated",
            now=clock.now(),
        )
        sku = upsert_sku_record(
            services.db,
            store_key=StoreKey("fixture"),
            ref="901",
            name="Granola 500 g",
            brand="Demo",
            gtin="7038010000126",
            gtin_restricted=False,
            mapping=CategoryMapping(
                dept=Dept.DRY_GOODS,
                storage=Storage.AMBIENT,
                storage_confidence="explicit",
                primary_leaf_key="dry",
                primary_leaf_label="Tørrvarer",
            ),
            generic_name="granola",
            is_organic=False,
            quantity=None,
            image_url=None,
            on=date(2026, 12, 18),
            now=clock.now(),
        )
        grant_trusted_sku(
            services.db,
            household_id=hh,
            sku_id=sku.sku_id,
            eu14_code=Eu14Allergen.PEANUTS,
            basis=TrustBasis.GRANDFATHERED_HISTORY,
            trust_scope=TrustScope.UNKNOWN_ONLY,
            gtin_at_grant="7038010000126",
            now=clock.now(),
            note="pre-enrichment grandfathered trust",
        )
        assert len(list_active_trusted_skus(services.db, hh)) == 1

        class _StubKassalEnricher:
            async def lookup_by_gtin(self, gtin: Gtin) -> EnricherProduct:
                return EnricherProduct(
                    gtin=gtin,
                    name="Granola 500 g",
                    brand="Demo",
                    quantity=None,
                    allergens=(
                        ProviderAllergenClaim(
                            eu14_code=Eu14Allergen.PEANUTS,
                            level=AllergenLevel.CONTAINS,
                            source=AllergenSource.KASSAL,
                        ),
                    ),
                    offers=(
                        EnricherOffer(
                            location_ref="kassal:meny_no",
                            price=Money(4990, "NOK"),
                            is_discounted=False,
                            observed_on=date(2026, 12, 18),
                        ),
                    ),
                    observed_at=clock.now(),
                )

            async def search_by_name(
                self, name: str, *, limit: int = 5
            ) -> tuple[EnricherProduct, ...]:
                del name, limit
                return ()

        class _StubHandle:
            enricher = _StubKassalEnricher()

        services.inventory._enricher = _StubHandle()  # type: ignore[assignment]
        res = await services.inventory.run_enrichment(actor="scheduler")
        assert int(str(res["enriched"])) == 1
        assert int(str(res["revoked_count"])) == 1
        # Trust was automatically revoked and offer_observation stored with available IS NULL.
        assert len(list_active_trusted_skus(services.db, hh)) == 0
        offer_row = services.db.connection.execute(
            "SELECT location_ref, amount_minor, available FROM offer_observation "
            "WHERE sku_id = ? AND source = 'enricher'",
            (int(sku.sku_id),),
        ).fetchone()
        assert offer_row == ("kassal:meny_no", 4990, None)


def test_phase6_packaging_artifacts_and_mat_prompt_canonical_v2() -> None:
    """Verify container/systemd packaging contracts and zero v1 aliases in Mat/T3 prompt."""
    # 1. Dockerfile, compose.example.yaml, systemd unit, CI workflow, runbook, licenses.
    dockerfile = (_REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM python:3.12-slim-bookworm" in dockerfile
    assert "USER 10001:10001" in dockerfile
    assert (
        "HEALTHCHECK --interval=60s --timeout=15s --start-period=30s --retries=3 "
        'CMD ["skafferi", "healthcheck"]' in dockerfile
    )
    assert 'ENTRYPOINT ["skafferi"]' in dockerfile
    assert 'CMD ["serve"]' in dockerfile
    assert "curl" not in dockerfile.casefold()

    compose = (_REPO_ROOT / "compose.example.yaml").read_text(encoding="utf-8")
    assert "image: skafferi:local" in compose
    assert "build: ." in compose
    assert "stop_grace_period: 30s" in compose
    assert "read_only: true" in compose
    assert 'cap_drop: ["ALL"]' in compose
    assert 'security_opt: ["no-new-privileges:true"]' in compose
    assert 'user: "10001:10001"' in compose
    assert "${SKAFFERI_DATA_DIR:-/var/lib/skafferi}:/data" in compose
    assert "127.0.0.1:8767:8767" in compose

    systemd_unit = (_REPO_ROOT / "deploy" / "systemd" / "skafferi.service").read_text(
        encoding="utf-8"
    )
    assert "TimeoutStopSec=30s" in systemd_unit
    assert "UMask=0077" in systemd_unit
    assert "NoNewPrivileges=yes" in systemd_unit
    assert "ProtectSystem=strict" in systemd_unit
    assert "LoadCredential=" in systemd_unit

    ci_yml = (_REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "make check" in ci_yml

    ops_doc = (_REPO_ROOT / "docs" / "OPERATIONS.md").read_text(encoding="utf-8")
    assert "skafferi import-v1" in ops_doc
    assert "skafferi safety trust --from-import" in ops_doc
    assert "skafferi limits apply-suggested" in ops_doc
    assert "skafferi healthcheck" in ops_doc

    for pkg_dir in (
        _REPO_ROOT,
        _REPO_ROOT / "packages" / "skafferi",
        _REPO_ROOT / "packages" / "skafferi-oda",
        _REPO_ROOT / "packages" / "skafferi-kassal",
        _REPO_ROOT / "packages" / "skafferi-fixture",
    ):
        assert (pkg_dir / "LICENSE").exists()
        assert (pkg_dir / "NOTICE").exists()
        if pkg_dir != _REPO_ROOT:
            meta = tomllib.loads((pkg_dir / "pyproject.toml").read_text(encoding="utf-8"))
            assert meta["project"]["license"] == "Apache-2.0"

    # 2. Migrated Mat/T3 prompt uses ONLY canonical v2 tools (zero legacy v1 aliases).
    mat_prompt = (_REPO_ROOT / "examples" / "prompts" / "household-assistant.nb.md").read_text(
        encoding="utf-8"
    )
    assert "kjøkkenassistent" in mat_prompt.casefold()
    assert "skafferi safety trust" in mat_prompt

    retired_v1_tools = (
        "get_card_data",
        "show_dinners",
        "show_dinner",
        "add_to_cart",
        "remove_from_cart",
        "set_quantity",
        "note_depletion",
        "rate_dinner",
        "check_cart",
        "amend_order",
        "remove_from_order",
        "record_cooking_event",
        "cooking_mode",
        "tell",
    )
    for retired in retired_v1_tools:
        assert not re.search(rf"`{re.escape(retired)}\b", mat_prompt), (
            f"Retired v1 alias `{retired}` found in examples/prompts/household-assistant.nb.md"
        )
        for pname, pdef in BUILTIN_PROMPTS.items():
            assert not re.search(rf"\b{re.escape(retired)}\b", pdef.default_body), (
                f"Retired v1 alias {retired!r} found in built-in prompt {pname}"
            )

    # Verify scope-specific sections only reference tools actually permitted in those scopes.
    plan_section = mat_prompt.split("## Ukentlig middagsplanlegging (`mcp_plan`)", 1)[1].split(
        "## Ukentlig etterkontroll (`mcp_retro`)", 1
    )[0]
    retro_section = mat_prompt.split("## Ukentlig etterkontroll (`mcp_retro`)", 1)[1]

    plan_scope_tools = {t.name for t in tools_for_scope("mcp_plan")}
    retro_scope_tools = {t.name for t in tools_for_scope("mcp_retro")}
    host_ui_tools = {"html_preview", "html_render", "ask_question"}

    # Verify mark_event schema includes calendar_uid and show_open_order includes lines only for
    # placed/amendable orders (excluding delivered).
    mark_props = TOOL_REGISTRY["mark_event"].input_schema["properties"]
    assert isinstance(mark_props, dict)
    assert "calendar_uid" in mark_props

    for token in re.findall(r"`([a-z][a-z0-9_]+)(?:\([^`]*\))?`", plan_section):
        if token in TOOL_REGISTRY:
            assert token in plan_scope_tools, f"Tool {token!r} not in mcp_plan scope"
        else:
            assert token in host_ui_tools or token in {
                "untrusted_calendar_events",
                "proposal_id",
                "slot_date",
                "occasion",
                "calendar_uid",
                "schedule_override",
                "automation_deferred",
                "cycle_anchor_on",
                "horizon_days",
                "use_soon_items",
                "recent_stock_check",
                "cycle_skipped",
                "cycle_horizon_days",
                "dinners_without_ingredients",
            }, f"Unexpected identifier `{token}` in mcp_plan section"

    for token in re.findall(r"`([a-z][a-z0-9_]+)(?:\([^`]*\))?`", retro_section):
        if token in TOOL_REGISTRY:
            assert token in retro_scope_tools, f"Tool {token!r} not in mcp_retro scope"
        else:
            assert token in {
                "feedback_id",
                "human_managed",
                "weekly_cap",
                "slow_staple",
                "substitution",
                "soft_exclude",
                "schedule_override",
                "automation_deferred",
            }, f"Unexpected identifier `{token}` in mcp_retro section"


def test_migrated_legacy_token_prefix_authenticates(tmp_path: Path) -> None:
    """Verify `import-v1 --migrate-tokens` legacy oida_mcp_ hashes remain usable."""
    from skafferi.store.ops import authenticate_api_token, hash_bearer_token

    clock = FixedClock(_T0)
    home = Home.from_root(tmp_path / "tok_home")
    init_home(home)
    with open_database(home, mode="rw", clock=clock) as db:
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO household "
                "(household_id, timezone, locale, currency, created_at, updated_at) "
                "VALUES ('home', 'Europe/Oslo', 'nb', 'NOK', ?, ?)",
                (_T0.isoformat().replace("+00:00", "Z"), _T0.isoformat().replace("+00:00", "Z")),
            )
            legacy_raw = "oida_" + "mcp_" + "migrated_fixture_secret_0001"
            conn.execute(
                "INSERT INTO api_tokens "
                "(token_id, household_id, label, scope, token_hash, created_at, expires_at) "
                "VALUES ('tok-legacy', 'home', 'legacy', 'mcp_read', ?, ?, ?)",
                (
                    hash_bearer_token(legacy_raw),
                    _T0.isoformat().replace("+00:00", "Z"),
                    (_T0 + timedelta(days=30)).isoformat().replace("+00:00", "Z"),
                ),
            )
        rec, status = authenticate_api_token(
            db,
            raw_token=legacy_raw,
            expected_household_id=HouseholdId("home"),
            now=_T0,
        )
        assert status == "ok"
        assert rec is not None
        assert rec.token_id == "tok-legacy"

        bad_rec, bad_status = authenticate_api_token(
            db,
            raw_token="other_mcp_prefix_value",
            expected_household_id=HouseholdId("home"),
            now=_T0,
        )
        assert bad_status == "unauthorized"
        assert bad_rec is None
