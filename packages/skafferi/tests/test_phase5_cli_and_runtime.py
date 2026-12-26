# SPDX-License-Identifier: Apache-2.0

"""Phase 5 tests: Local CLI, safety commands, optional Kassal, runtime scheduler, lifecycle."""

import io
import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from skafferi.app import main, open_services
from skafferi.cli import EXIT_CONFIG, EXIT_ERROR, EXIT_OK, EXIT_TEMPFAIL
from skafferi.clock import FixedClock
from skafferi.config.home import Home
from skafferi.identity.ids import StoreKey
from skafferi.identity.taxonomy import CategoryMapping, Dept, Storage
from skafferi.runtime import ServeLease, ServeLeaseBusyError, build_scheduler, is_serve_lease_held
from skafferi.services.guards import ServiceError
from skafferi.store.cart_repo import upsert_sku_record
from skafferi.store.domain_repo import list_active_members, list_active_rules, upsert_household_rule
from skafferi.store.poll_state import is_provider_halted, record_provider_halt


def _run_json(
    argv: list[str], *, clock: FixedClock, capsys: pytest.CaptureFixture[str]
) -> tuple[int, dict[str, object]]:
    code = main(["--json", *argv], clock=clock)
    out = capsys.readouterr().out.strip()
    return code, (json.loads(out) if out else {})


def test_cli_init_config_limits_kill_tokens_auth_and_optional_kassal(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FixedClock(datetime(2026, 11, 16, 10, 0, tzinfo=UTC))
    home_dir = tmp_path / "skafferi_home"

    code, ver = _run_json(["version"], clock=clock, capsys=capsys)
    assert code == EXIT_OK
    assert "version" in ver

    code, init_out = _run_json(
        ["--home", str(home_dir), "init", "--store", "fixture"],
        clock=clock,
        capsys=capsys,
    )
    assert code == EXIT_OK
    assert init_out["instance_id"]

    # config check & show (fixture store + Kassal disabled -> ok=True, zero nagging!)
    code, check_out = _run_json(
        ["--home", str(home_dir), "config", "check"], clock=clock, capsys=capsys
    )
    assert code == EXIT_OK
    assert check_out["ok"] is True

    code, show_out = _run_json(
        ["--home", str(home_dir), "config", "show"], clock=clock, capsys=capsys
    )
    assert code == EXIT_OK
    assert show_out["enrichers"] == {"kassal_enabled": False}

    # limits requires TTY or --yes
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    code_no_tty, _ = _run_json(
        ["--home", str(home_dir), "limits", "set", "max_cart_amount", "2500.00"],
        clock=clock,
        capsys=capsys,
    )
    assert code_no_tty == EXIT_ERROR

    code_set, _ = _run_json(
        ["--home", str(home_dir), "limits", "set", "max_cart_amount", "2500.00", "--yes"],
        clock=clock,
        capsys=capsys,
    )
    assert code_set == EXIT_OK

    code_kill, _ = _run_json(
        ["--home", str(home_dir), "kill", "--reason", "vacation", "--yes"],
        clock=clock,
        capsys=capsys,
    )
    assert code_kill == EXIT_OK

    code_lim, lim_out = _run_json(
        ["--home", str(home_dir), "limits", "show"], clock=clock, capsys=capsys
    )
    assert code_lim == EXIT_OK
    assert lim_out["enabled"] is False
    assert lim_out["halted_reason"] == "vacation"
    assert lim_out["max_cart_amount_minor"] == 250000

    code_en, _ = _run_json(["--home", str(home_dir), "enable", "--yes"], clock=clock, capsys=capsys)
    assert code_en == EXIT_OK

    # token create / list / revoke
    tok_out_file = tmp_path / "token.txt"
    code_tc, tc_out = _run_json(
        [
            "--home",
            str(home_dir),
            "token",
            "create",
            "--label",
            "chat",
            "--scope",
            "mcp_default",
            "--out-file",
            str(tok_out_file),
        ],
        clock=clock,
        capsys=capsys,
    )
    assert code_tc == EXIT_OK
    assert (tok_out_file.stat().st_mode & 0o777) == 0o600
    tok_id = str(tc_out["token_id"])

    code_tl, tl_out = _run_json(
        ["--home", str(home_dir), "token", "list"], clock=clock, capsys=capsys
    )
    assert code_tl == EXIT_OK
    tokens = tl_out["tokens"]
    assert isinstance(tokens, list)
    assert len(tokens) == 1
    assert "token_hash" not in tokens[0]

    code_tr, tr_out = _run_json(
        ["--home", str(home_dir), "token", "revoke", tok_id],
        clock=clock,
        capsys=capsys,
    )
    assert code_tr == EXIT_OK
    assert tr_out["revoked"] is True

    # auth set reads from stdin and writes 0600 file
    monkeypatch.setattr("sys.stdin", io.StringIO("super-secret-value\n"))
    code_as, as_out = _run_json(
        ["--home", str(home_dir), "auth", "set", "demo_secret"],
        clock=clock,
        capsys=capsys,
    )
    assert code_as == EXIT_OK
    sec_path = Path(str(as_out["path"]))
    assert (sec_path.stat().st_mode & 0o777) == 0o600
    assert sec_path.read_text(encoding="utf-8").strip() == "super-secret-value"

    # auth test clears AuthOrWafHalted on success
    home = Home.from_root(home_dir)
    with open_services(home, "rw", clock=clock) as services:
        record_provider_halt(
            services.db,
            household_id=services.guards.household_id,
            store_key=StoreKey("fixture"),
            now=clock.now(),
            error_code="transport.auth_failed",
        )
        assert is_provider_halted(
            services.db,
            household_id=services.guards.household_id,
            store_key=StoreKey("fixture"),
            now=clock.now(),
        )[0]
    code_at, at_out = _run_json(
        ["--home", str(home_dir), "auth", "test"], clock=clock, capsys=capsys
    )
    assert code_at == EXIT_OK
    assert at_out["authenticated"] is True
    with open_services(home, "ro", clock=clock) as services:
        assert not is_provider_halted(
            services.db,
            household_id=services.guards.household_id,
            store_key=StoreKey("fixture"),
            now=clock.now(),
        )[0]

    # Strictly optional Kassal: `skafferi run enrich` skips cleanly with zero error or nagging.
    code_enr, enr_out = _run_json(
        ["--home", str(home_dir), "run", "enrich"],
        clock=clock,
        capsys=capsys,
    )
    assert code_enr == EXIT_OK
    assert enr_out["skipped"] is True
    assert enr_out["reason"] == "kassal_not_configured"
    with open_services(home, "ro", clock=clock) as services:
        assert services.enricher is None
        assert not any(
            "kassal" in str(item).casefold() or "enrich" in str(item).casefold()
            for item in services.inventory.get_pending_inbox()
        )
        sched = build_scheduler(services)
        job_ids = {j.id for j in sched.get_jobs()}
        assert "enrich" not in job_ids
        assert "poll_tick" in job_ids


def test_cli_safety_household_receipt_card_status_and_decommission_lifecycle(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    clock = FixedClock(datetime(2026, 11, 16, 10, 0, tzinfo=UTC))
    home_dir = tmp_path / "skafferi_home"
    code, init_out = _run_json(
        ["--home", str(home_dir), "init", "--store", "fixture"],
        clock=clock,
        capsys=capsys,
    )
    assert code == EXIT_OK
    instance_id = str(init_out["instance_id"])

    home = Home.from_root(home_dir)
    # household.toml apply & diff-close
    home.household_toml.write_text(
        "schema = 1\n"
        "[settings]\n"
        "dinners_per_week = 5\n"
        'budget_target = "2200.00"\n'
        "[members.adult1]\n"
        'role = "adult"\n'
        'label = "Voksen"\n'
        "[[allergies]]\n"
        'id = "alg-nut"\n'
        'kind = "exclude"\n'
        'severity = "hard"\n'
        'match_on = "eu14"\n'
        'pattern = "peanuts"\n',
        encoding="utf-8",
    )
    code_ha, ha_out = _run_json(
        ["--home", str(home_dir), "household", "apply"],
        clock=clock,
        capsys=capsys,
    )
    assert code_ha == EXIT_OK
    assert ha_out["members_applied"] == 1
    assert ha_out["rules_applied"] == 1

    # Seed SKU and MCP-sourced rule to ensure household apply preserves non-file rows.
    with open_services(home, "rw", clock=clock) as services:
        hh = services.guards.household_id
        sku = upsert_sku_record(
            services.db,
            store_key=StoreKey("fixture"),
            ref="501",
            name="Havremelk 1L",
            brand="Oatly",
            gtin="7394376616013",
            gtin_restricted=False,
            mapping=CategoryMapping(
                dept=Dept.DAIRY,
                storage=Storage.CHILLED,
                storage_confidence="explicit",
                primary_leaf_key="dairy",
                primary_leaf_label="Meieri",
            ),
            generic_name="havremelk",
            is_organic=False,
            quantity=None,
            image_url=None,
            on=date(2026, 11, 16),
            now=clock.now(),
        )
        upsert_household_rule(
            services.db,
            household_id=hh,
            rule_id="mcp-soft-1",
            kind="exclude",
            pattern="rosiner",
            match_on="name",
            eu14_code=None,
            severity="soft",
            source="stated",
            now=clock.now(),
        )
        sku_id_int = int(sku.sku_id)

    # Local-CLI-only safety trust (single + --from-import) and rule-relax
    code_st, st_out = _run_json(
        [
            "--home",
            str(home_dir),
            "safety",
            "trust",
            str(sku_id_int),
            "--eu14",
            "peanuts",
            "--yes",
        ],
        clock=clock,
        capsys=capsys,
    )
    assert code_st == EXIT_OK
    assert st_out["count"] == 1
    assert "package label" in str(st_out["notice"])

    trust_toml = tmp_path / "trust_import.toml"
    trust_toml.write_text(
        f'[[trust]]\nsku_id = {sku_id_int}\neu14 = "milk"\nlevel = "free"\n',
        encoding="utf-8",
    )
    code_sti, sti_out = _run_json(
        [
            "--home",
            str(home_dir),
            "safety",
            "trust",
            "--from-import",
            str(trust_toml),
            "--yes",
        ],
        clock=clock,
        capsys=capsys,
    )
    assert code_sti == EXIT_OK
    assert sti_out["count"] == 1
    assert "package label" in str(sti_out["notice"])

    code_rlx, _ = _run_json(
        [
            "--home",
            str(home_dir),
            "safety",
            "rule-relax",
            "alg-nut",
            "--allow-may-contain",
            "--yes",
        ],
        clock=clock,
        capsys=capsys,
    )
    assert code_rlx == EXIT_OK
    with open_services(home, "ro", clock=clock) as services:
        rules = {r.rule_id: r for r in list_active_rules(services.db, services.guards.household_id)}
        assert rules["alg-nut"].allow_may_contain is True
        assert "mcp-soft-1" in rules
        assert len(list_active_members(services.db, services.guards.household_id)) == 1

    # Receipt import (stock_only)
    receipt_csv = tmp_path / "rema.csv"
    receipt_csv.write_text(
        "receipt_id,date,store_branch,gtin,name,quantity,amount_nok\n"
        "rcp-1,2026-11-15,rema-01,7394376616013,Havremelk 1L,2,59.80\n",
        encoding="utf-8",
    )
    code_rcp, rcp_out = _run_json(
        [
            "--home",
            str(home_dir),
            "receipt",
            "import",
            str(receipt_csv),
            "--store",
            "rema_receipt",
            "--format",
            "auto",
        ],
        clock=clock,
        capsys=capsys,
    )
    assert code_rcp == EXIT_OK
    assert rcp_out["receipts_ingested"] == 1

    # status, card, log, run jobs
    code_s, s_out = _run_json(["--home", str(home_dir), "status"], clock=clock, capsys=capsys)
    assert code_s == EXIT_OK
    assert s_out["store"] == "fixture"

    code_c, c_out = _run_json(
        ["--home", str(home_dir), "card", "week", "--html"],
        clock=clock,
        capsys=capsys,
    )
    assert code_c == EXIT_OK
    assert c_out["kind"] == "week"
    assert isinstance(c_out["html"], str)

    code_l, l_out = _run_json(["--home", str(home_dir), "log"], clock=clock, capsys=capsys)
    assert code_l == EXIT_OK
    assert isinstance(l_out["entries"], list)

    code_pt, pt_out = _run_json(
        ["--home", str(home_dir), "run", "poll_tick"],
        clock=clock,
        capsys=capsys,
    )
    assert code_pt == EXIT_OK
    assert pt_out["job"] == "poll_tick"

    # Export, decommission, sentinel exit 78 enforcement, reactivate
    backup_path = tmp_path / "backup.db"
    code_exp, _ = _run_json(
        ["--home", str(home_dir), "export", "--to", str(backup_path)],
        clock=clock,
        capsys=capsys,
    )
    assert code_exp == EXIT_OK
    assert backup_path.exists()

    code_dec, dec_out = _run_json(
        ["--home", str(home_dir), "decommission", "--moved-to", "new-nas"],
        clock=clock,
        capsys=capsys,
    )
    assert code_dec == EXIT_OK
    assert dec_out["decommissioned"] is True

    # Blocked command while decommissioned exits 78 printing moved_to_hint!
    code_blk, blk_out = _run_json(["--home", str(home_dir), "status"], clock=clock, capsys=capsys)
    assert code_blk == EXIT_CONFIG
    assert blk_out["moved_to_hint"] == "new-nas"

    # Allowed while decommissioned: decommission status & export
    code_ds, ds_out = _run_json(
        ["--home", str(home_dir), "decommission", "status"],
        clock=clock,
        capsys=capsys,
    )
    assert code_ds == EXIT_OK
    assert ds_out["file_decommissioned"] is True

    backup_dec = tmp_path / "backup_dec.db"
    code_exp2, _ = _run_json(
        ["--home", str(home_dir), "export", "--to", str(backup_dec)],
        clock=clock,
        capsys=capsys,
    )
    assert code_exp2 == EXIT_OK
    assert backup_dec.exists()

    # Reactivate refused with exit 75 while serve lease is held; succeeds once released.
    with ServeLease(home):
        assert is_serve_lease_held(home) is True
        with pytest.raises(ServeLeaseBusyError):
            ServeLease(home).acquire()
        code_busy, _ = _run_json(
            ["--home", str(home_dir), "reactivate", "--instance-id", instance_id],
            clock=clock,
            capsys=capsys,
        )
        assert code_busy == EXIT_TEMPFAIL

    assert is_serve_lease_held(home) is False
    code_re, re_out = _run_json(
        ["--home", str(home_dir), "reactivate", "--instance-id", instance_id],
        clock=clock,
        capsys=capsys,
    )
    assert code_re == EXIT_OK
    assert re_out["reactivated"] is True
    assert re_out["instance_id"] != instance_id

    # After reactivation, status works again!
    code_after, _ = _run_json(["--home", str(home_dir), "status"], clock=clock, capsys=capsys)
    assert code_after == EXIT_OK


@pytest.mark.asyncio
async def test_amend_order_blocks_mcp_agent_authority(tmp_path: Path) -> None:
    clock = FixedClock(datetime(2026, 11, 16, 10, 0, tzinfo=UTC))
    home_dir = tmp_path / "skafferi_home"
    assert main(["--home", str(home_dir), "init", "--store", "fixture"], clock=clock) == EXIT_OK
    home = Home.from_root(home_dir)
    with open_services(home, "rw", clock=clock) as services:
        with pytest.raises(ServiceError) as exc_info:
            await services.cart.amend_order(
                external_ref="ORD-1",
                removals_by_sku={},
                authority="mcp_agent",
            )
        assert exc_info.value.code == "safety.local_cli_required"
