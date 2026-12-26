# SPDX-License-Identifier: Apache-2.0

"""CLI hook prep for `skafferi receipt import` (wired into skafferi.app in Phase 5)."""

import argparse
from collections.abc import Sequence
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo

from skafferi.clock import Clock
from skafferi.config.home import Home, resolve_home
from skafferi.identity.ids import validate_household_id, validate_store_key
from skafferi.providers.receipts import ReceiptFormat
from skafferi.services.ingestion import ingest_receipt_bundle_file
from skafferi.store.db import DatabaseError, DecommissionedError, open_database
from skafferi.store.sql import SQL_HOUSEHOLD_GET


def build_receipt_import_parser(
    parser: argparse.ArgumentParser | None = None,
) -> argparse.ArgumentParser:
    """Configure an ArgumentParser for `skafferi receipt import`."""
    p = parser if parser is not None else argparse.ArgumentParser(prog="skafferi receipt import")
    p.add_argument("bundle_path", type=Path, help="Path to exported receipt JSON/CSV bundle")
    p.add_argument(
        "--store",
        required=True,
        help="Receipt source store_key (e.g. trumf_receipt, rema_receipt, coop_receipt)",
    )
    p.add_argument("--display-name", default=None, help="Display name for receipt store")
    p.add_argument(
        "--format",
        dest="fmt",
        default="auto",
        choices=("auto", "json", "csv", "trumf", "rema", "coop"),
        help="Receipt export format (default: auto)",
    )
    p.add_argument("--household-id", default="home", help="Target HouseholdId (default: home)")
    p.add_argument("--home", type=Path, default=None, help="Override SKAFFERI_HOME directory")
    return p


def run_receipt_import_command(
    argv: Sequence[str],
    *,
    clock: Clock,
    home: Home | None = None,
) -> int:
    """Execute `skafferi receipt import` CLI hook and return standard exit code."""
    parser = build_receipt_import_parser()
    args = parser.parse_args(list(argv))
    target_home = home if home is not None else resolve_home(args.home)
    hh_id = validate_household_id(str(args.household_id))
    store_key = validate_store_key(str(args.store))
    display_name = str(args.display_name or store_key.replace("_", " ").title())
    fmt = cast(ReceiptFormat, str(args.fmt))

    try:
        with open_database(target_home, mode="rw", clock=clock) as db:
            hh_row = db.connection.execute(SQL_HOUSEHOLD_GET, (str(hh_id),)).fetchone()
            if hh_row is None:
                print(f"error: household {hh_id!r} not found")
                return 1
            tz = ZoneInfo(str(hh_row[2]))
            currency = str(hh_row[4])
            results = ingest_receipt_bundle_file(
                db,
                household_id=hh_id,
                store_key=store_key,
                display_name=display_name,
                path=args.bundle_path,
                fmt=fmt,
                currency=currency,
                tz=tz,
                now=clock.now(),
            )
    except (DecommissionedError, DatabaseError, ValueError, OSError) as exc:
        print(f"error: {exc}")
        return 1

    imported = sum(1 for r in results if not r.already_existed)
    skipped = sum(1 for r in results if r.already_existed)
    links = sum(r.gtin_links_created for r in results)
    print(f"receipts imported={imported} skipped={skipped} gtin_links={links}")
    return 0
