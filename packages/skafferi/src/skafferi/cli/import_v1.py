# SPDX-License-Identifier: Apache-2.0

"""CLI hook prep for `skafferi import-v1` (wired into skafferi.app in Phase 5)."""

import argparse
from collections.abc import Sequence
from pathlib import Path

from skafferi.clock import Clock
from skafferi.config.home import Home, resolve_home
from skafferi.identity.ids import validate_household_id
from skafferi.store import (
    EXIT_LEASE_BUSY,
    EXIT_OK,
    EXIT_REFUSED,
    AlreadyImportedError,
    DecommissionedError,
    ImportOptions,
    MaintenanceLeaseError,
    V1ImportError,
    import_v1_database,
)


def build_import_v1_parser(
    parser: argparse.ArgumentParser | None = None,
) -> argparse.ArgumentParser:
    """Configure an ArgumentParser for `skafferi import-v1`."""
    p = parser if parser is not None else argparse.ArgumentParser(prog="skafferi import-v1")
    p.add_argument("source_db", type=Path, help="Path to read-only v1 oida.db")
    p.add_argument("--home", type=Path, default=None, help="Override SKAFFERI_HOME directory")
    p.add_argument("--household-id", default=None, help="Target HouseholdId")
    p.add_argument("--dry-run", action="store_true", help="Stage and report without swapping")
    p.add_argument("--replace", action="store_true", help="Backup and rebuild existing v2 DB")
    p.add_argument("--keep-staging", action="store_true", help="Keep staging.db on dry-run")
    p.add_argument(
        "--migrate-tokens",
        action="store_true",
        help="Opt in to migrating active mcp_chat/mcp_plan/mcp_retro tokens",
    )
    p.add_argument(
        "--skip-corrupt-null-pks",
        action="store_true",
        help="Skip legacy rows with NULL single-column TEXT primary keys",
    )
    p.add_argument("--calendar-source-key", default="ha:legacy")
    p.add_argument("--message-days", type=int, default=30)
    return p


def run_import_v1_command(
    argv: Sequence[str],
    *,
    clock: Clock,
    home: Home | None = None,
) -> int:
    """Execute the `skafferi import-v1` CLI command hook and return standard exit code."""
    parser = build_import_v1_parser()
    args = parser.parse_args(list(argv))
    target_home = home if home is not None else resolve_home(args.home)
    hh_id = validate_household_id(args.household_id) if args.household_id else None
    opts = ImportOptions(
        household_id=hh_id,
        dry_run=bool(args.dry_run),
        replace=bool(args.replace),
        keep_staging=bool(args.keep_staging),
        migrate_tokens=bool(args.migrate_tokens),
        skip_corrupt_null_pks=bool(args.skip_corrupt_null_pks),
        calendar_source_key=str(args.calendar_source_key),
        message_days=int(args.message_days),
    )
    try:
        result = import_v1_database(args.source_db, target_home, clock=clock, options=opts)
    except (AlreadyImportedError, DecommissionedError) as exc:
        print(f"error: {exc}")
        return EXIT_REFUSED
    except MaintenanceLeaseError as exc:
        print(f"error: {exc}")
        return EXIT_LEASE_BUSY
    except V1ImportError as exc:
        print(f"error: {exc}")
        return 1

    status = "dry-run complete" if result.dry_run else "import complete"
    print(f"{status}: {result.report_md_path}")
    return EXIT_OK
