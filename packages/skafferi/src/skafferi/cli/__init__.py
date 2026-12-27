# SPDX-License-Identifier: Apache-2.0

"""Local CLI parser, decommission sentinel enforcement, and command dispatcher (Spec 04 §6)."""

import argparse
import asyncio
from collections.abc import Sequence
from pathlib import Path

from skafferi.cli.commands_domain import (
    cmd_amend,
    cmd_card,
    cmd_household_apply,
    cmd_import_v1,
    cmd_log,
    cmd_receipt_import,
    cmd_replay,
    cmd_run_job,
    cmd_safety_rule_relax,
    cmd_safety_trust,
    cmd_status,
)
from skafferi.cli.commands_ops import (
    cmd_auth_probe,
    cmd_auth_set,
    cmd_auth_test,
    cmd_config_check,
    cmd_config_show,
    cmd_decommission,
    cmd_export,
    cmd_healthcheck,
    cmd_init,
    cmd_limits,
    cmd_preflight,
    cmd_reactivate,
    cmd_token,
    cmd_version,
)
from skafferi.cli.commands_recipes import add_recipes_parser, cmd_recipes
from skafferi.cli.import_v1 import build_import_v1_parser, run_import_v1_command
from skafferi.cli.runners import (
    EXIT_CONFIG,
    EXIT_ERROR,
    EXIT_OK,
    EXIT_TEMPFAIL,
    EXIT_USAGE,
    YES_HELP,
    CliRunners,
    emit_output,
)
from skafferi.clock import Clock
from skafferi.config import is_file_decommissioned, read_decommission_file, resolve_home
from skafferi.config.home import Home
from skafferi.store.db import open_database

__all__ = [
    "EXIT_CONFIG",
    "EXIT_ERROR",
    "EXIT_OK",
    "EXIT_TEMPFAIL",
    "EXIT_USAGE",
    "CliRunners",
    "build_import_v1_parser",
    "build_parser",
    "run_cli",
    "run_import_v1_command",
]


def _is_decommission_allowed(args: argparse.Namespace) -> bool:
    cmd = str(getattr(args, "cmd", ""))
    if cmd in ("version", "export", "reactivate", "serve", "healthcheck"):
        return True
    return cmd == "decommission" and getattr(args, "decommission_cmd", None) == "status"


def _check_decommission_sentinel(home: Home, *, clock: Clock) -> str | None:
    """Return moved_to_hint if either DECOMMISSIONED file or DB state is decommissioned."""
    if is_file_decommissioned(home):
        marker = read_decommission_file(home)
        return marker.moved_to_hint if marker is not None else "Installation is decommissioned"
    if home.db_path.exists():
        try:
            db = open_database(home, mode="ro", clock=clock, allow_decommissioned=True)
            try:
                st = db.read_instance_state()
                if st.state == "decommissioned":
                    return st.moved_to_hint or "Installation is decommissioned"
            finally:
                db.close()
        except Exception:
            return None
    return None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="skafferi",
        description=(
            "Self-hosted grocery planner for one household, driven by an AI assistant over MCP"
        ),
    )
    parser.add_argument("--home", type=Path, default=None, help="Override $SKAFFERI_HOME directory")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON output")

    sub = parser.add_subparsers(dest="cmd", required=True)

    # version
    sub.add_parser("version", help="Print Skafferi version")

    # init
    p_init = sub.add_parser("init", help="Initialize $SKAFFERI_HOME, config.toml, and skafferi.db")
    p_init.add_argument("--household-id", default="home")
    p_init.add_argument("--timezone", default="Europe/Oslo")
    p_init.add_argument("--locale", choices=["nb", "en"], default="nb")
    p_init.add_argument("--currency", default="NOK")
    p_init.add_argument("--store", default="oda")
    p_init.add_argument(
        "--demo",
        action="store_true",
        help="Populate the offline fixture store with synthetic history, dinners, and a cart",
    )

    # preflight
    sub.add_parser("preflight", help="Check config, secrets, limits, database, and provider auth")

    # config
    p_cfg = sub.add_parser("config", help="Validate or inspect configuration")
    cfg_sub = p_cfg.add_subparsers(dest="config_cmd", required=True)
    cfg_sub.add_parser("check", help="Validate config.toml, permissions, and secret presence")
    cfg_sub.add_parser("show", help="Show resolved non-secret configuration")

    # limits + kill/enable shortcuts
    p_lim = sub.add_parser("limits", help="Inspect or update config.toml [limits] (CLI-only)")
    lim_sub = p_lim.add_subparsers(dest="limits_cmd", required=True)
    lim_sub.add_parser("show")
    p_lim_en = lim_sub.add_parser("enable")
    p_lim_en.add_argument("--yes", action="store_true", help=YES_HELP)
    p_lim_dis = lim_sub.add_parser("disable")
    p_lim_dis.add_argument("--reason", default="halted by operator")
    p_lim_dis.add_argument("--yes", action="store_true", help=YES_HELP)
    p_lim_set = lim_sub.add_parser("set")
    p_lim_set.add_argument("key")
    p_lim_set.add_argument("value")
    p_lim_set.add_argument("--yes", action="store_true", help=YES_HELP)
    p_lim_clr = lim_sub.add_parser("clear")
    p_lim_clr.add_argument("key")
    p_lim_clr.add_argument("--yes", action="store_true", help=YES_HELP)
    p_lim_sug = lim_sub.add_parser("apply-suggested")
    p_lim_sug.add_argument("path")
    p_lim_sug.add_argument("--yes", action="store_true", help=YES_HELP)

    p_kill = sub.add_parser("kill", help="Immediate kill switch (shortcut for limits disable)")
    p_kill.add_argument("--reason", default="halted by operator")
    p_kill.add_argument("--yes", action="store_true", help=YES_HELP)

    p_enable = sub.add_parser("enable", help="Re-enable writes (shortcut for limits enable)")
    p_enable.add_argument("--yes", action="store_true", help=YES_HELP)

    # token
    p_tok = sub.add_parser("token", help="Manage scoped MCP bearer tokens")
    tok_sub = p_tok.add_subparsers(dest="token_cmd", required=True)
    p_tok_cr = tok_sub.add_parser("create")
    p_tok_cr.add_argument("--label", required=True)
    p_tok_cr.add_argument("--scope", required=True)
    p_tok_cr.add_argument("--ttl-days", type=int, default=None)
    p_tok_cr.add_argument("--out-file", default=None)
    tok_sub.add_parser("list")
    p_tok_rev = tok_sub.add_parser("revoke")
    p_tok_rev.add_argument("token_id")

    # auth
    p_auth = sub.add_parser("auth", help="Manage provider credentials and verify sessions")
    auth_sub = p_auth.add_subparsers(dest="auth_cmd", required=True)
    p_auth_set = auth_sub.add_parser("set")
    p_auth_set.add_argument("secret_name")
    p_auth_test = auth_sub.add_parser("test")
    p_auth_test.add_argument("--provider", default=None)
    p_auth_probe = auth_sub.add_parser("probe")
    p_auth_probe.add_argument("--provider", default=None)

    # household
    p_hh = sub.add_parser("household", help="Manage household.toml")
    hh_sub = p_hh.add_subparsers(dest="household_cmd", required=True)
    p_hh_apply = hh_sub.add_parser("apply")
    p_hh_apply.add_argument("--dry-run", action="store_true")
    p_hh_apply.add_argument("--file", default=None)
    p_hh_apply.add_argument("--yes", action="store_true", help=YES_HELP)

    # receipt
    p_rec = sub.add_parser("receipt", help="Import physical-store receipts (stock_only)")
    rec_sub = p_rec.add_subparsers(dest="receipt_cmd", required=True)
    p_rec_imp = rec_sub.add_parser("import")
    p_rec_imp.add_argument("path")
    p_rec_imp.add_argument("--store", required=True)
    p_rec_imp.add_argument(
        "--format", choices=["auto", "json", "csv", "trumf", "rema", "coop"], default="auto"
    )
    p_rec_imp.add_argument("--dry-run", action="store_true")

    # import-v1
    p_v1 = sub.add_parser("import-v1", help="One-way migration from a v1 SQLite database")
    p_v1.add_argument("source_db")
    p_v1.add_argument("--dry-run", action="store_true")
    p_v1.add_argument("--replace", action="store_true")
    p_v1.add_argument("--household-id", default=None)
    p_v1.add_argument("--migrate-tokens", action="store_true")
    p_v1.add_argument("--skip-corrupt-null-pks", action="store_true")

    # replay
    p_rep = sub.add_parser("replay", help="Run zero-leak historical basket replay")
    p_rep.add_argument("--from", dest="from_date", default=None)
    p_rep.add_argument("--to", dest="to_date", default=None)
    p_rep.add_argument("--mode", choices=["staples", "oracle"], default="staples")

    # run
    p_run = sub.add_parser("run", help="Run one scheduler job synchronously")
    p_run.add_argument("job_name")
    p_run.add_argument("--dry-run", action="store_true")

    # serve
    sub.add_parser("serve", help="Run scheduler + hardened Streamable HTTP MCP server")

    # mcp
    p_mcp = sub.add_parser("mcp", help="Run MCP stdio server or remote HTTP bridge")
    p_mcp.add_argument("mode", nargs="?", choices=["stdio"], default=None)
    p_mcp.add_argument("--scope", default="mcp_default")
    p_mcp.add_argument("--remote", default=None)
    p_mcp.add_argument("--token-file", default=None)

    # status / card / log / healthcheck
    sub.add_parser("status", help="Inspect household situation and health")
    p_card = sub.add_parser("card", help="Render a structured card locally")
    p_card.add_argument("kind")
    p_card.add_argument("--date", default=None)
    p_card.add_argument("--recipe-id", default=None)
    p_card.add_argument("--sku-id", type=int, default=None)
    p_card.add_argument("--replacing", default="")
    p_card.add_argument("--html", action="store_true")
    add_recipes_parser(sub)
    p_log = sub.add_parser("log", help="Show recent action_log entries")
    p_log.add_argument("--limit", type=int, default=30)
    sub.add_parser("healthcheck", help="Check serve lease, DB readability, and /health")

    # safety (local-CLI-only human confirmation surface)
    p_safe = sub.add_parser("safety", help="Local-CLI-only allergen trust and hard-rule controls")
    safe_sub = p_safe.add_subparsers(dest="safety_cmd", required=True)
    p_trust = safe_sub.add_parser("trust")
    p_trust.add_argument("sku_id", nargs="?", type=int, default=None)
    p_trust.add_argument("--eu14", default=None)
    p_trust.add_argument("--level", choices=["free", "may_contain", "contains"], default="free")
    p_trust.add_argument("--includes-may-contain", action="store_true")
    p_trust.add_argument("--note", default=None)
    p_trust.add_argument("--from-import", default=None)
    p_trust.add_argument("--yes", action="store_true", help=YES_HELP)

    p_relax = safe_sub.add_parser("rule-relax")
    p_relax.add_argument("rule_id")
    p_relax.add_argument("--close", action="store_true")
    p_relax.add_argument("--allow-may-contain", action="store_true")
    p_relax.add_argument("--reason", default=None)
    p_relax.add_argument("--yes", action="store_true", help=YES_HELP)

    # amend (local-CLI-only post-checkout removal)
    p_amend = sub.add_parser("amend", help="Local-CLI-only post-checkout order item removal")
    p_amend.add_argument("order_ref")
    p_amend.add_argument("--remove", action="append", required=True)
    p_amend.add_argument("--yes", action="store_true", help=YES_HELP)

    # export / decommission / reactivate
    p_exp = sub.add_parser("export", help="Create a consistent SQLite backup")
    p_exp.add_argument("--to", required=True)
    p_exp.add_argument(
        "--force", action="store_true", help="Overwrite an existing destination file"
    )

    p_dec = sub.add_parser("decommission", help="Decommission this installation or inspect status")
    p_dec.add_argument("decommission_cmd", nargs="?", choices=["status"], default=None)
    p_dec.add_argument("--moved-to", default=None)

    p_reac = sub.add_parser("reactivate", help="Reactivate a decommissioned installation")
    p_reac.add_argument("--instance-id", required=True)

    return parser


def run_cli(
    argv: Sequence[str] | None,
    *,
    runners: CliRunners,
    clock: Clock,
) -> int:
    """Parse arguments, enforce decommission sentinel, and dispatch local CLI command."""
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_USAGE

    if args.cmd == "version":
        return cmd_version(args)

    home = resolve_home(cli_home=args.home)

    if not _is_decommission_allowed(args):
        moved_hint = _check_decommission_sentinel(home, clock=clock)
        if moved_hint is not None:
            emit_output(
                {"error": "instance.decommissioned", "moved_to_hint": moved_hint},
                as_json=bool(args.json),
            )
            return EXIT_CONFIG

    try:
        if args.cmd == "init":
            return cmd_init(args, home=home, clock=clock, runners=runners)
        if args.cmd == "preflight":
            return asyncio.run(cmd_preflight(args, home=home, runners=runners))
        if args.cmd == "config":
            if args.config_cmd == "check":
                return cmd_config_check(args, home=home)
            return cmd_config_show(args, home=home)
        if args.cmd == "limits":
            return cmd_limits(args, home=home)
        if args.cmd == "kill":
            args.limits_cmd = "disable"
            return cmd_limits(args, home=home)
        if args.cmd == "enable":
            args.limits_cmd = "enable"
            return cmd_limits(args, home=home)
        if args.cmd == "token":
            return cmd_token(args, home=home, clock=clock)
        if args.cmd == "auth":
            if args.auth_cmd == "set":
                return cmd_auth_set(args, home=home)
            if args.auth_cmd == "test":
                return asyncio.run(cmd_auth_test(args, home=home, runners=runners))
            return asyncio.run(cmd_auth_probe(args, home=home, runners=runners))
        if args.cmd == "household":
            return asyncio.run(cmd_household_apply(args, home=home, runners=runners))
        if args.cmd == "receipt":
            return asyncio.run(cmd_receipt_import(args, home=home, runners=runners))
        if args.cmd == "import-v1":
            return cmd_import_v1(args, home=home, clock=clock, runners=runners)
        if args.cmd == "replay":
            return cmd_replay(args, home=home, runners=runners)
        if args.cmd == "run":
            return asyncio.run(cmd_run_job(args, home=home, runners=runners))
        if args.cmd == "serve":
            return asyncio.run(runners.run_serve(home))
        if args.cmd == "mcp":
            if args.remote:
                tok_file = (
                    Path(str(args.token_file))
                    if args.token_file
                    else home.secrets_dir / "mcp_remote_token"
                )
                return asyncio.run(runners.run_mcp_remote(str(args.remote), tok_file))
            return asyncio.run(runners.run_mcp_stdio(home, str(args.scope)))
        if args.cmd == "status":
            return cmd_status(args, home=home, runners=runners)
        if args.cmd == "card":
            return cmd_card(args, home=home, runners=runners)
        if args.cmd == "recipes":
            return cmd_recipes(args, home=home, runners=runners)
        if args.cmd == "log":
            return cmd_log(args, home=home, runners=runners)
        if args.cmd == "healthcheck":
            return asyncio.run(cmd_healthcheck(args, home=home, clock=clock, runners=runners))
        if args.cmd == "safety":
            if args.safety_cmd == "trust":
                return asyncio.run(cmd_safety_trust(args, home=home, runners=runners))
            return asyncio.run(cmd_safety_rule_relax(args, home=home, runners=runners))
        if args.cmd == "amend":
            return asyncio.run(cmd_amend(args, home=home, runners=runners))
        if args.cmd == "export":
            return cmd_export(args, home=home, clock=clock)
        if args.cmd == "decommission":
            return cmd_decommission(args, home=home, clock=clock, runners=runners)
        if args.cmd == "reactivate":
            return cmd_reactivate(args, home=home, clock=clock, runners=runners)
    except PermissionError as exc:
        emit_output(
            {"error": "cli.permission_denied", "message": str(exc)}, as_json=bool(args.json)
        )
        return EXIT_ERROR
    except Exception as exc:
        emit_output({"error": "cli.error", "message": str(exc)}, as_json=bool(args.json))
        return EXIT_ERROR

    return EXIT_USAGE
