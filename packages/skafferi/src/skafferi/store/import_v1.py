# SPDX-License-Identifier: Apache-2.0

"""One-way read-only-source v1-to-v2 SQLite importer (Spec 02 §4)."""

import fcntl
import hashlib
import json
import math
import os
import re
import sqlite3
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, DecimalException, InvalidOperation, localcontext
from pathlib import Path
from typing import Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from skafferi.clock import Clock, format_utc
from skafferi.config.home import Home, init_home, is_file_decommissioned
from skafferi.identity.allergens import (
    Eu14Allergen,
    fold_text,
    scan_lexicon_allergens,
)
from skafferi.identity.ids import HouseholdId, SkuId, validate_household_id
from skafferi.identity.money import CURRENCY_EXPONENTS, Money
from skafferi.identity.quantity import Dimension, parse_quantity
from skafferi.identity.taxonomy import DEFAULT_STORAGE_BY_DEPT, Dept, Storage
from skafferi.store.db import (
    DatabaseError,
    DecommissionedError,
    open_database,
)

IMPORTER_VERSION: Final[str] = "2.0.0"
EXIT_OK: Final[int] = 0
EXIT_LEASE_BUSY: Final[int] = 75
EXIT_REFUSED: Final[int] = 78

_ODA_CATEGORIES_PATH: Final[Path] = Path(__file__).resolve().parent / "data" / "oda_categories.toml"
_NOTIFY_TAG_SLUG_RE: Final = re.compile(r"[^a-z0-9-]+")
_THREAD_ID_RE: Final = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_F12_FACT_KEYWORDS: Final[tuple[str, ...]] = (
    "hver uke",
    "alltid",
    "aldri",
    "allergi",
    "maks",
    "minst",
)
_EU14_ALIASES: Final[dict[str, Eu14Allergen]] = {
    "gluten": Eu14Allergen.GLUTEN,
    "coliaki": Eu14Allergen.GLUTEN,
    "hvete": Eu14Allergen.GLUTEN,
    "krepsdyr": Eu14Allergen.CRUSTACEANS,
    "skalldyr": Eu14Allergen.CRUSTACEANS,
    "egg": Eu14Allergen.EGGS,
    "fisk": Eu14Allergen.FISH,
    "peanott": Eu14Allergen.PEANUTS,
    "peanotter": Eu14Allergen.PEANUTS,
    "jordnott": Eu14Allergen.PEANUTS,
    "peanut": Eu14Allergen.PEANUTS,
    "soya": Eu14Allergen.SOYBEANS,
    "soy": Eu14Allergen.SOYBEANS,
    "melk": Eu14Allergen.MILK,
    "mjolk": Eu14Allergen.MILK,
    "milk": Eu14Allergen.MILK,
    "trenott": Eu14Allergen.TREE_NUTS,
    "trenotter": Eu14Allergen.TREE_NUTS,
    "treenut": Eu14Allergen.TREE_NUTS,
    "selleri": Eu14Allergen.CELERY,
    "sennep": Eu14Allergen.MUSTARD,
    "sesam": Eu14Allergen.SESAME,
    "sulfitt": Eu14Allergen.SULPHITES,
    "sulfitter": Eu14Allergen.SULPHITES,
    "lupin": Eu14Allergen.LUPIN,
    "blotdyr": Eu14Allergen.MOLLUSCS,
    "skjell": Eu14Allergen.MOLLUSCS,
}
_AMBIGUOUS_NUT_ALIASES: Final[frozenset[str]] = frozenset({"nott", "notter", "nut", "nuts"})
_VALID_OCCASIONS: Final[frozenset[str]] = frozenset(
    {"normal", "eating_out", "guests", "time_squeezed", "away", "covered", "event"}
)
_VALID_OFFER_SOURCES: Final[frozenset[str]] = frozenset(
    {"order", "receipt", "catalogue", "enricher"}
)
_VALID_MIGRATED_TOKEN_SCOPES: Final[frozenset[str]] = frozenset(
    {"mcp_chat", "mcp_plan", "mcp_retro"}
)
_NULL_PK_TABLES: Final[tuple[tuple[str, str], ...]] = (
    ("agent_limits", "household_id"),
    ("api_tokens", "token_id"),
    ("calendar_events", "uid"),
    ("dinner_plan", "plan_date"),
    ("household", "household_id"),
    ("household_members", "member_id"),
    ("household_rules", "rule_id"),
    ("learned_lessons", "lesson_id"),
    ("order_amendments", "order_number"),
    ("orders", "order_number"),
    ("pantry", "concept"),
    ("pantry_usage", "concept"),
    ("presence_slots", "slot_date"),
    ("product_policy", "policy_id"),
    ("recipes", "recipe_id"),
    ("reconciliations", "week_of"),
    ("recurring_meals", "meal_id"),
    ("written_recipes", "fingerprint"),
)
_DURABLE_TABLES: Final[frozenset[str]] = frozenset(
    {
        "agent_limits",
        "dinner_plan",
        "facts",
        "feedback",
        "household",
        "household_members",
        "household_rules",
        "order_items",
        "order_recipes",
        "orders",
        "pantry",
        "pantry_usage",
        "presence_slots",
        "price_history",
        "product_policy",
        "products",
        "recipes",
        "recurring_meals",
        "substitutions",
        "written_recipes",
    }
)
_OPERATIONAL_TABLES: Final[frozenset[str]] = frozenset(
    {
        "api_tokens",
        "calendar_events",
        "cart_baseline",
        "cart_edits",
        "cart_proposals",
        "dinner_pages",
        "implicit_signals",
        "inbox_state",
        "learned_lessons",
        "messages",
        "order_amendments",
        "proposal_lines",
        "questions",
        "reconciliations",
        "retro_scorecards",
    }
)
_DROPPED_TABLES: Final[frozenset[str]] = frozenset(
    {
        "agent_actions",
        "agent_runs",
        "agent_turns",
        "burn_rates",
        "cart_snapshot",
        "cart_suggestions",
        "context_digests",
        "delivery_slots",
        "discoveries",
        "mcp_idempotency",
        "oda_checks",
        "refresh_log",
        "schema_version",
    }
)


class V1ImportError(DatabaseError):
    """Raised when a v1 SQLite database fails import validation or repair rules."""


class AlreadyImportedError(V1ImportError):
    """Raised when target skafferi.db already has a v1_import_digest and --replace is absent."""


class MaintenanceLeaseError(RuntimeError):
    """Raised when serve.lock or any turn-*.lock is currently held."""


@dataclass(frozen=True, slots=True)
class ImportOptions:
    """Options controlling one v1-to-v2 SQLite import."""

    household_id: HouseholdId | None = None
    dry_run: bool = False
    replace: bool = False
    keep_staging: bool = False
    migrate_tokens: bool = False
    skip_corrupt_null_pks: bool = False
    calendar_source_key: str = "ha:legacy"
    message_days: int = 30


@dataclass(frozen=True, slots=True)
class ImportResult:
    """Summary returned after a dry-run or live v1-to-v2 import."""

    dry_run: bool
    swapped: bool
    household_id: HouseholdId
    artifact_dir: Path
    source_digest_sha256: str
    report_json_path: Path
    report_md_path: Path
    limits_snippet_path: Path
    trusted_candidates_path: Path
    backup_path: Path | None
    counts: dict[str, int]
    warnings: tuple[str, ...]
    trusted_candidate_count: int
    f12_fact_audit_count: int


@dataclass(frozen=True, slots=True)
class _CategoryData:
    merch_trees: frozenset[str]
    root_to_dept: dict[str, Dept]
    pack_units: dict[str, tuple[Dimension, int]]


def _load_category_data() -> _CategoryData:
    raw = tomllib.loads(_ODA_CATEGORIES_PATH.read_text(encoding="utf-8"))
    merch = frozenset(
        str(x).strip().casefold() for x in raw.get("merchandising_trees", {}).get("names", [])
    )
    root_map = {
        str(k).strip().casefold(): Dept(str(v)) for k, v in raw.get("root_to_dept", {}).items()
    }
    pack_units = {
        str(k).strip().casefold(): (Dimension(str(v[0])), int(v[1]))
        for k, v in raw.get("pack_units", {}).items()
    }
    return _CategoryData(merch_trees=merch, root_to_dept=root_map, pack_units=pack_units)


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(65536):
            h.update(chunk)
    return h.hexdigest()


@contextmanager
def acquire_maintenance_lease(home: Home) -> Iterator[None]:
    """Acquire exclusive non-blocking flocks on serve.lock, db.lock, and all turn-*.lock files."""
    home.run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(home.run_dir, 0o700)
    lock_paths = [home.run_dir / "serve.lock", home.run_dir / "db.lock"]
    lock_paths.extend(sorted(home.run_dir.glob("turn-*.lock")))

    fds: list[int] = []
    try:
        for lp in lock_paths:
            fd = os.open(lp, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                os.close(fd)
                raise MaintenanceLeaseError(
                    f"Active lock held on {lp}; stop skafferi serve and active turns before import"
                ) from exc
            fds.append(fd)
        yield
    finally:
        for fd in reversed(fds):
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


def _as_int(value: object, default: int = 0) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, Decimal):
        return int(value)
    return int(str(value))


def _as_float(value: object, default: float = 0.0) -> float:
    if value is None:
        return default
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, int | float | Decimal):
        return float(value)
    return float(str(value))


def _to_minor(value: object, currency: str, *, table: str, pk: object, col: str) -> int:
    _ = pk
    if value is None:
        return 0
    try:
        dec = Decimal(str(value))
        if not dec.is_finite():
            raise V1ImportError(f"Non-finite money value at {table}.{col}")
        return Money.from_decimal(dec, currency).amount_minor
    except V1ImportError:
        raise
    except (InvalidOperation, DecimalException, ValueError, OverflowError):
        raise V1ImportError(
            f"Invalid money decimal at {table}.{col} (type={type(value).__name__})"
        ) from None


def _to_milli(value: object, *, table: str, pk: object, col: str) -> int:
    _ = pk
    try:
        dec = Decimal(str(value))
        if not dec.is_finite():
            raise V1ImportError(f"Non-finite quantity at {table}.{col}")
        with localcontext() as ctx:
            ctx.prec = max(ctx.prec, len(str(dec)) + 16)
            return int((dec * Decimal(1000)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except V1ImportError:
        raise
    except (InvalidOperation, DecimalException, ValueError, OverflowError):
        raise V1ImportError(
            f"Invalid quantity decimal at {table}.{col} (type={type(value).__name__})"
        ) from None


def _decode_amendment_qty_map(
    raw_str: object,
    *,
    order_pk: object,
    strict: bool,
) -> dict[int, int]:
    """Decode v1 order_amendments JSON maps into normalized non-negative milli units."""
    try:
        parsed = json.loads(str(raw_str or "{}"))
    except ValueError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    decoded: dict[int, int] = {}
    for k, v in parsed.items():
        if not str(k).isdigit():
            continue
        raw_qty: object = v
        if isinstance(v, list):
            if not v:
                continue
            raw_qty = v[0]
        elif isinstance(v, dict):
            raw_qty = v.get("quantity", v.get("qty"))
        if raw_qty is None:
            continue
        try:
            qty_milli = max(0, _to_milli(raw_qty, table="order_amendments", pk=order_pk, col="qty"))
        except V1ImportError:
            if strict:
                raise
            continue
        decoded[int(str(k))] = qty_milli
    return decoded


def _parse_clamped_ratio(value: object, *, default: float | None) -> float | None:
    """Parse a finite legacy ratio clamped to [0.0, 1.0]; fall back to `default`."""
    if value is None:
        return default
    try:
        num = float(str(value)) if not isinstance(value, (int, float)) else float(value)
    except (ValueError, TypeError):
        return default
    if not math.isfinite(num):
        return default
    return max(0.0, min(1.0, num))


def _canon_recipe_id(raw_id: object, source: str | None) -> str:
    text = str(raw_id).strip()
    if text.startswith(("oda:", "own:")):
        return text
    if source == "oda" or text.isdigit():
        return f"oda:{text}"
    return f"own:{text}"


def _parse_iso_utc_or_none(raw: object) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return format_utc(dt)


def _normalize_locale(raw: object) -> str:
    text = str(raw or "nb").strip().casefold()
    if text.startswith("en"):
        return "en"
    return "nb"


def _slug_notify_tag(item_id: str) -> str:
    slug = _NOTIFY_TAG_SLUG_RE.sub("-", item_id.casefold()).strip("-")
    if not slug:
        slug = "item"
    return f"skafferi-{slug[:64]}"


def _list_tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return {str(r[0]) for r in rows}


def _table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def _fetch_dicts(
    conn: sqlite3.Connection,
    table: str,
    tables: set[str],
    *,
    order_by: str | None = None,
) -> list[dict[str, object]]:
    if table not in tables:
        return []
    cols = _table_columns(conn, table)
    if not cols:
        return []
    sql = f"SELECT {', '.join(cols)} FROM {table}"  # noqa: S608
    if order_by:
        sql += f" ORDER BY {order_by}"
    return [dict(zip(cols, row, strict=True)) for row in conn.execute(sql).fetchall()]


def _map_category(
    category: object,
    need_id: object,
    need_label: object,
    frozen_flag: object,
    cat_data: _CategoryData,
) -> tuple[str, str, str, str | None, str | None]:
    dept = Dept.OTHER
    if category is not None:
        parts = [p.strip() for p in str(category).split(">") if p.strip()]
        for part in parts:
            lowered = part.casefold()
            if lowered in cat_data.merch_trees:
                continue
            if dept is Dept.OTHER and lowered in cat_data.root_to_dept:
                dept = cat_data.root_to_dept[lowered]
    if frozen_flag:
        storage = Storage.FROZEN
        confidence = "explicit"
    else:
        storage = DEFAULT_STORAGE_BY_DEPT[dept]
        confidence = "inferred_from_dept"
    leaf_key = str(need_id) if need_id is not None else None
    leaf_lbl = None if need_label is None else str(need_label)
    return dept.value, storage.value, confidence, leaf_key, leaf_lbl


def _format_limits_toml(
    *,
    stamp_iso: str,
    source_hh: str,
    target_hh: HouseholdId,
    enabled: bool,
    halted_reason: str,
    max_cart_amount_str: str | None,
    artifact_name: str,
) -> str:
    lines = [
        (
            f"# Generated by skafferi import-v1 at {stamp_iso} "
            f"from v1 agent_limits ({source_hh} -> {target_hh})."
        ),
        "# Review these values, then apply locally with:",
        (
            f'#   skafferi limits apply-suggested "$SKAFFERI_HOME/import/'
            f'{artifact_name}/limits.suggested.toml"'
        ),
        "",
        "[limits]",
        f"enabled = {'true' if enabled else 'false'}",
        f"halted_reason = {json.dumps(halted_reason, ensure_ascii=False)}",
    ]
    if max_cart_amount_str is not None:
        lines.append(f'max_cart_amount = "{max_cart_amount_str}"')
    else:
        lines.append('# max_cart_amount = "2500.00"  # unset in v1; stays fail-closed until set')
    return "\n".join(lines) + "\n"


def _write_private_text(path: Path, text: str) -> None:
    flags = os.O_CREAT | os.O_TRUNC | os.O_WRONLY
    fd = os.open(path, flags, 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(path, 0o600)


def _check_existing_digest(home: Home, clock: Clock) -> tuple[bool, str | None]:
    if not home.db_path.exists():
        return False, None
    with open_database(home, mode="ro", clock=clock, _skip_db_lock=True) as db:
        row = db.connection.execute(
            "SELECT value_json FROM household_setting "
            "WHERE key = 'v1_import_digest' AND effective_until IS NULL LIMIT 1"
        ).fetchone()
    if row is None:
        return False, None
    return True, str(row[0])


def _snapshot_v1_source(source_db: Path, dest_snapshot: Path) -> str:
    if not source_db.exists():
        raise V1ImportError(f"Source v1 database does not exist: {source_db}")
    uri = f"{source_db.resolve().as_uri()}?mode=ro"
    src_conn = sqlite3.connect(uri, uri=True, isolation_level=None)
    try:
        app_id = int(src_conn.execute("PRAGMA application_id").fetchone()[0])
        if app_id != 0:
            raise V1ImportError(
                f"Source DB {source_db} has application_id={app_id} (expected 0 for v1)"
            )
        tables = _list_tables(src_conn)
        if "schema_version" not in tables:
            raise V1ImportError(f"Source DB {source_db} is missing v1 schema_version table")
        dst_conn = sqlite3.connect(str(dest_snapshot), isolation_level=None)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
    finally:
        src_conn.close()
    os.chmod(dest_snapshot, 0o600)
    return _sha256_file(dest_snapshot)


def _select_source_household(
    src_conn: sqlite3.Connection,
    tables: set[str],
    requested: HouseholdId | None,
) -> tuple[str, HouseholdId]:
    rows = _fetch_dicts(src_conn, "household", tables, order_by="household_id")
    if not rows:
        if requested is None:
            return "default", HouseholdId("home")
        return "default", requested
    distinct_ids = [str(r["household_id"]) for r in rows if r.get("household_id") is not None]
    if len(distinct_ids) > 1 and requested is None:
        raise V1ImportError(
            f"Multiple households found in v1 DB ({distinct_ids}); specify --household-id"
        )
    if requested is not None and str(requested) in distinct_ids:
        return str(requested), requested
    source_hh = distinct_ids[0] if distinct_ids else "default"
    if requested is not None:
        return source_hh, requested
    target = HouseholdId("home") if source_hh == "default" else validate_household_id(source_hh)
    return source_hh, target


def _extract_raw_removals_and_cutoff(
    raw_json: object,
    currency: str,
    order_number: str,
) -> tuple[list[tuple[int, int, int, str]], str | None]:
    """Extract negative Fjernet lines and cutoff_at from orders.raw, then discard raw."""
    if not raw_json:
        return [], None
    try:
        parsed = json.loads(str(raw_json))
    except ValueError:
        return [], None
    if not isinstance(parsed, dict):
        return [], None

    cutoff = _parse_iso_utc_or_none(
        parsed.get("cutoff_at") or parsed.get("editable_until") or parsed.get("deadline_at")
    )
    removals: list[tuple[int, int, int, str]] = []
    candidate_entries: list[tuple[dict[str, object], str]] = []

    raw_items = parsed.get("items")
    if isinstance(raw_items, dict):
        item_groups = raw_items.get("item_groups")
        if isinstance(item_groups, list):
            for grp in item_groups:
                if not isinstance(grp, dict):
                    continue
                group_name = str(grp.get("name") or "")
                grp_items = grp.get("items")
                if isinstance(grp_items, list):
                    candidate_entries.extend(
                        (entry, group_name) for entry in grp_items if isinstance(entry, dict)
                    )
    elif isinstance(raw_items, list):
        candidate_entries.extend((entry, "") for entry in raw_items if isinstance(entry, dict))

    for key in ("groups", "lines"):
        bucket = parsed.get(key)
        if not isinstance(bucket, list):
            continue
        candidate_entries.extend((entry, "") for entry in bucket if isinstance(entry, dict))

    for entry, group_name in candidate_entries:
        status_text = " ".join(
            part
            for part in (
                str(entry.get("status") or ""),
                group_name,
                str(entry.get("description") or ""),
            )
            if part
        ).casefold()
        raw_qty = entry.get("quantity")
        raw_pid = entry.get("product_id") or entry.get("id")
        if raw_pid is None or raw_qty is None:
            continue
        try:
            qty_val = Decimal(str(raw_qty))
        except InvalidOperation:
            continue
        if qty_val >= 0 and "fjernet" not in status_text:
            continue
        try:
            pid = int(str(raw_pid))
        except ValueError:
            continue
        abs_qty_milli = max(
            1, abs(_to_milli(qty_val, table="orders", pk=order_number, col="raw.qty"))
        )
        raw_amt = entry.get("gross_amount") or entry.get("gross_price") or 0
        gross_minor = abs(
            _to_minor(raw_amt, currency, table="orders", pk=order_number, col="raw.gross")
        )
        origin = (
            "stockout_credit"
            if "utsolgt" in status_text or "credit" in status_text
            else "legacy_unknown"
        )
        removals.append((pid, abs_qty_milli, gross_minor, origin))
    return removals, cutoff


def _run_staging_import(
    src_conn: sqlite3.Connection,
    staging_home: Home,
    *,
    options: ImportOptions,
    clock: Clock,
    source_digest: str,
    artifact_dir: Path,
    stamp_iso: str,
    artifact_name: str,
) -> tuple[
    dict[str, int],
    list[str],
    str,
    list[dict[str, object]],
    list[dict[str, object]],
    HouseholdId,
    str,
]:
    now_dt = clock.now()
    now_iso = format_utc(now_dt)
    tables = _list_tables(src_conn)
    cat_data = _load_category_data()
    warnings: list[str] = []
    counts: dict[str, int] = dict.fromkeys(
        sorted(_DURABLE_TABLES | _OPERATIONAL_TABLES | _DROPPED_TABLES), 0
    )

    # 1. Count dropped tables & capture lifetime LLM cost summary
    dropped_usd_total = Decimal("0")
    for tbl in sorted(_DROPPED_TABLES):
        if tbl in tables:
            cnt = int(src_conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])  # noqa: S608
            counts[tbl] = cnt
            if tbl == "agent_runs":
                cols = _table_columns(src_conn, "agent_runs")
                if "cost_usd" in cols:
                    for (val,) in src_conn.execute("SELECT cost_usd FROM agent_runs").fetchall():
                        if val is not None:
                            d = Decimal(str(val))
                            if d.is_finite():
                                dropped_usd_total += d

    # 2. Nullable single-column TEXT PK scan (Spec 02 §4.3 item 2)
    null_pk_hits: list[str] = []
    for tbl, pk_col in _NULL_PK_TABLES:
        if tbl not in tables:
            continue
        if pk_col not in _table_columns(src_conn, tbl):
            continue
        null_cnt = int(
            src_conn.execute(f"SELECT COUNT(*) FROM {tbl} WHERE {pk_col} IS NULL").fetchone()[0]  # noqa: S608
        )
        if null_cnt > 0:
            msg = f"{tbl}.{pk_col} has {null_cnt} NULL primary key row(s)"
            null_pk_hits.append(msg)
    if null_pk_hits and not options.skip_corrupt_null_pks:
        raise V1ImportError("NULL primary keys detected: " + "; ".join(null_pk_hits))
    warnings.extend(f"skipped corrupt NULL PKs: {h}" for h in null_pk_hits)

    source_hh, target_hh = _select_source_household(src_conn, tables, options.household_id)
    hh_rows = [
        r
        for r in _fetch_dicts(src_conn, "household", tables, order_by="household_id")
        if str(r.get("household_id")) == source_hh
    ]
    hh_row = hh_rows[0] if hh_rows else {}
    currency = str(hh_row.get("currency") or "NOK").upper()
    tz_name = str(hh_row.get("timezone") or "Europe/Oslo")
    try:
        tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        raise V1ImportError(f"Invalid household timezone in v1 DB: {tz_name!r}") from exc
    d0 = now_dt.astimezone(tz).date()

    # Read agent_limits for limits.suggested.toml (NEVER inserted into SQLite!)
    lim_rows = [
        r
        for r in _fetch_dicts(src_conn, "agent_limits", tables, order_by="household_id")
        if str(r.get("household_id")) == source_hh
    ]
    counts["agent_limits"] = len(lim_rows)
    lim_enabled = True
    lim_halted = ""
    lim_max_str: str | None = None
    if lim_rows:
        lr = lim_rows[0]
        lim_enabled = bool(lr.get("enabled", 1))
        lim_halted = str(lr.get("halted_reason") or "")
        raw_max = lr.get("max_cart_amount")
        if raw_max is not None:
            exp = CURRENCY_EXPONENTS.get(currency, 2)
            dec_max = Decimal(str(raw_max))
            if not dec_max.is_finite():
                raise V1ImportError(f"Non-finite agent_limits.max_cart_amount: {raw_max!r}")
            q = Decimal("1").scaleb(-exp)
            lim_max_str = str(dec_max.quantize(q, rounding=ROUND_HALF_UP))
        raw_usd = lr.get("max_usd_per_week")
        if raw_usd is not None:
            rounded_usd = Decimal(str(raw_usd)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            warnings.append(f"dropped v1 agent_limits.max_usd_per_week={rounded_usd}")
    if dropped_usd_total > 0:
        total_usd = dropped_usd_total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        warnings.append(f"dropped v1 agent_runs lifetime cost_usd={total_usd}")

    limits_toml = _format_limits_toml(
        stamp_iso=stamp_iso,
        source_hh=source_hh,
        target_hh=target_hh,
        enabled=lim_enabled,
        halted_reason=lim_halted,
        max_cart_amount_str=lim_max_str,
        artifact_name=artifact_name,
    )

    # Open fresh staging DB and execute entire migration in ONE BEGIN IMMEDIATE transaction
    trusted_candidates: list[dict[str, object]] = []
    f12_audit: list[dict[str, object]] = []
    sku_map: dict[int, int] = {}
    sku_meta_for_trust: dict[int, tuple[str, str | None]] = {}
    purchase_map: dict[str, int] = {}
    known_recipe_ids: set[str] = set()
    migrated_proposal_ids: set[int] = set()
    agent_removed_by_order: dict[str, set[int]] = {}

    with open_database(staging_home, mode="rw", clock=clock) as dst_db:
        with dst_db.transaction() as conn:
            # Seed store('oda')
            conn.execute(
                "INSERT INTO store (store_key, kind, display_name, currency, created_at) "
                "VALUES ('oda', 'cart_store', 'Oda', ?, ?)",
                (currency, now_iso),
            )

            # A2. household -> household + household_setting
            boot_at = _parse_iso_utc_or_none(hh_row.get("bootstrapped_at"))
            upd_at = _parse_iso_utc_or_none(hh_row.get("updated_at")) or now_iso
            created_at = boot_at or upd_at
            conn.execute(
                "INSERT INTO household ("
                "household_id, display_name, timezone, locale, currency, "
                "delivery_address_ref, bootstrapped_at, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(target_hh),
                    None if hh_row.get("display_name") is None else str(hh_row["display_name"]),
                    tz_name,
                    _normalize_locale(hh_row.get("locale")),
                    currency,
                    None
                    if hh_row.get("delivery_address_id") is None
                    else str(hh_row["delivery_address_id"]),
                    boot_at,
                    created_at,
                    upd_at,
                ),
            )
            counts["household"] = 1 if hh_row else 0

            prov_raw = hh_row.get("provenance")
            prov_map: dict[str, str] = {}
            if prov_raw:
                try:
                    loaded = json.loads(str(prov_raw))
                    if isinstance(loaded, dict):
                        prov_map = {str(k): str(v) for k, v in loaded.items()}
                except ValueError:
                    prov_map = {}

            def _insert_setting(key: str, val: object, prov: str = "observed") -> None:
                norm_prov = (
                    prov if prov in ("default", "inferred", "observed", "stated") else "observed"
                )
                conn.execute(
                    "INSERT INTO household_setting ("
                    "household_id, key, value_json, provenance, source, "
                    "effective_from, effective_until, created_at"
                    ") VALUES (?, ?, ?, ?, 'v1_import', ?, NULL, ?)",
                    (str(target_hh), key, json.dumps(val), norm_prov, created_at, now_iso),
                )

            scalar_cols = (
                "order_weekday",
                "order_cadence_days",
                "deadline_weekday",
                "deadline_time",
                "dinner_time",
                "dinners_per_week",
                "organic_share",
                "organic_policy",
                "preferred_delivery_hour",
                "slot_deadline_time",
                "unattended_delivery",
                "recipe_portions",
            )
            for col in scalar_cols:
                if col in hh_row and hh_row[col] is not None:
                    _insert_setting(col, hh_row[col], prov_map.get(col, "observed"))
            for old_col, new_key in (
                ("budget_target", "budget_target_minor"),
                ("main_shop_threshold", "main_shop_threshold_minor"),
                ("budget_headroom", "budget_headroom_minor"),
            ):
                if old_col in hh_row and hh_row[old_col] is not None:
                    minor = _to_minor(
                        hh_row[old_col], currency, table="household", pk=source_hh, col=old_col
                    )
                    _insert_setting(new_key, minor, prov_map.get(old_col, "observed"))

            # Mandatory import markers (Spec 02 §4.3 items 9-10)
            _insert_setting("import_history_mode", "legacy_reconstructed", "stated")
            _insert_setting(
                "v1_import_digest",
                {
                    "source_sha256": source_digest,
                    "household_id": str(target_hh),
                    "importer_version": IMPORTER_VERSION,
                    "imported_at": now_iso,
                },
                "stated",
            )
            if not lim_enabled:
                _insert_setting("cutover_approved", False, "stated")

            # A3. household_members -> household_member (+ diet rules)
            member_rows = _fetch_dicts(src_conn, "household_members", tables, order_by="member_id")
            migrated_members: set[str] = set()
            extra_diet_rules: list[tuple[str, str, str]] = []
            for mr in member_rows:
                if mr.get("member_id") is None or str(mr.get("household_id")) != source_hh:
                    continue
                mid = str(mr["member_id"])
                role = str(mr.get("role") or "adult")
                if role not in ("adult", "child", "guest"):
                    warnings.append(f"mapped unknown member role {role!r} on {mid} to 'adult'")
                    role = "adult"
                pf = max(0.1, _as_float(mr.get("portion_factor"), 1.0))
                m_created = _parse_iso_utc_or_none(mr.get("created_at")) or created_at
                diet_text = str(mr.get("diet") or "[]")
                conn.execute(
                    "INSERT INTO household_member ("
                    "household_id, member_id, label, role, birth_year, portion_factor, "
                    "external_entity_ref, diet_json, source, effective_from, "
                    "effective_until, created_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'v1_import', ?, NULL, ?)",
                    (
                        str(target_hh),
                        mid,
                        str(mr.get("name") or mid),
                        role,
                        mr.get("birth_year"),
                        pf,
                        None if mr.get("ha_person_entity") is None else str(mr["ha_person_entity"]),
                        diet_text,
                        m_created,
                        m_created,
                    ),
                )
                migrated_members.add(mid)
                counts["household_members"] += 1
                try:
                    diet_items = json.loads(diet_text)
                except ValueError:
                    diet_items = []
                if isinstance(diet_items, list):
                    for d_idx, item in enumerate(diet_items):
                        val = str(item).strip()
                        if val and val.casefold() not in ("omnivore", "altetende", "none", ""):
                            extra_diet_rules.append((f"diet:{mid}:{d_idx}", mid, val))

            # A4. household_rules -> household_rules (+ EU-14 alias expansion + ambiguous nuts)
            active_eu14_rules: list[str] = []
            seen_rule_ids: set[str] = set()

            def _insert_rule(
                rule_id: str,
                kind: str,
                pattern: str,
                match_on: str,
                eu14_code: str | None,
                severity: str,
                max_per_week: object,
                weekday: object,
                member_id: str | None,
                reason: str | None,
                source: str,
                eff_from: str,
                eff_until: str | None,
            ) -> None:
                if rule_id in seen_rule_ids:
                    return
                seen_rule_ids.add(rule_id)
                conn.execute(
                    "INSERT INTO household_rules ("
                    "household_id, rule_id, kind, pattern, match_on, eu14_code, severity, "
                    "allow_may_contain, max_per_week, weekday, member_id, reason, source, "
                    "effective_from, effective_until, created_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        str(target_hh),
                        rule_id[:64],
                        kind,
                        pattern,
                        match_on,
                        eu14_code,
                        severity,
                        max_per_week,
                        weekday,
                        member_id,
                        reason,
                        source,
                        eff_from,
                        eff_until,
                        eff_from,
                    ),
                )
                if (
                    eff_until is None
                    and kind == "exclude"
                    and severity == "hard"
                    and match_on == "eu14"
                    and eu14_code is not None
                ):
                    active_eu14_rules.append(eu14_code)

            def _emit_expanded_rule(
                rule_id: str,
                kind: str,
                pattern: str,
                raw_match_on: str,
                severity: str,
                max_per_week: object,
                weekday: object,
                member_id: str | None,
                reason: str | None,
                source: str,
                eff_from: str,
                eff_until: str | None,
            ) -> None:
                match_on = {"category": "dept", "dinner": "dinner_kind"}.get(
                    raw_match_on, raw_match_on
                )
                if match_on not in ("eu14", "name", "concept", "dept", "dinner_kind", "recipe"):
                    match_on = "name"
                folded = fold_text(pattern).strip()
                if match_on == "dept":
                    raw_cat_key = pattern.strip().casefold()
                    dept_values = {d.value for d in Dept}
                    mapped_dept = cat_data.root_to_dept.get(raw_cat_key)
                    if mapped_dept is not None:
                        pattern = mapped_dept.value
                    elif raw_cat_key in dept_values:
                        pattern = raw_cat_key
                    elif kind == "exclude" and severity == "hard":
                        match_on = "name"
                        q_msg = (
                            f"Ukjent kategoriregel '{pattern}' ble beholdt som navnesøk; "
                            "bekreft riktig avdeling via CLI."
                        )
                        conn.execute(
                            "INSERT INTO questions ("
                            "household_id, subject, question_reason_code, question_params_json, "
                            "question_text, expected_value_minor, currency, status, created_at"
                            ") VALUES (?, ?, 'legacy.v1_text', ?, ?, 0, ?, 'open', ?)",
                            (
                                str(target_hh),
                                rule_id,
                                json.dumps({"text": q_msg}),
                                q_msg,
                                currency,
                                now_iso,
                            ),
                        )
                        warnings.append(
                            f"unmappable hard category rule {rule_id!r} ({pattern!r}) "
                            "kept on match_on='name' pending CLI review"
                        )
                if kind == "exclude" and severity == "hard" and folded in _AMBIGUOUS_NUT_ALIASES:
                    _insert_rule(
                        f"{rule_id}_tree_nuts",
                        kind,
                        pattern,
                        "eu14",
                        "tree_nuts",
                        severity,
                        max_per_week,
                        weekday,
                        member_id,
                        reason,
                        source,
                        eff_from,
                        eff_until,
                    )
                    _insert_rule(
                        f"{rule_id}_peanuts",
                        kind,
                        pattern,
                        "eu14",
                        "peanuts",
                        severity,
                        max_per_week,
                        weekday,
                        member_id,
                        reason,
                        source,
                        eff_from,
                        eff_until,
                    )
                    q_msg = (
                        f"Regel for '{pattern}' dekker både trenøtter og peanøtter; "
                        "bekreft via CLI om en kan fjernes."
                    )
                    conn.execute(
                        "INSERT INTO questions ("
                        "household_id, subject, question_reason_code, question_params_json, "
                        "question_text, expected_value_minor, currency, status, created_at"
                        ") VALUES (?, ?, 'legacy.v1_text', ?, ?, 0, ?, 'open', ?)",
                        (
                            str(target_hh),
                            rule_id,
                            json.dumps({"text": q_msg}),
                            q_msg,
                            currency,
                            now_iso,
                        ),
                    )
                    warnings.append(
                        f"expanded ambiguous hard rule {rule_id!r} ({pattern!r}) "
                        "to tree_nuts + peanuts"
                    )
                    return
                if (
                    kind == "exclude"
                    and severity == "hard"
                    and "laktose" not in folded
                    and "lactose" not in folded
                    and folded in _EU14_ALIASES
                ):
                    code = _EU14_ALIASES[folded]
                    _insert_rule(
                        rule_id,
                        kind,
                        pattern,
                        "eu14",
                        code.value,
                        severity,
                        max_per_week,
                        weekday,
                        member_id,
                        reason,
                        source,
                        eff_from,
                        eff_until,
                    )
                    return
                if match_on == "eu14":
                    code_opt = _EU14_ALIASES.get(folded)
                    if code_opt is not None:
                        _insert_rule(
                            rule_id,
                            kind,
                            pattern,
                            "eu14",
                            code_opt.value,
                            severity,
                            max_per_week,
                            weekday,
                            member_id,
                            reason,
                            source,
                            eff_from,
                            eff_until,
                        )
                        return
                    match_on = "name"
                _insert_rule(
                    rule_id,
                    kind,
                    pattern,
                    match_on,
                    None,
                    severity,
                    max_per_week,
                    weekday,
                    member_id,
                    reason,
                    source,
                    eff_from,
                    eff_until,
                )

            rule_rows = _fetch_dicts(src_conn, "household_rules", tables, order_by="rule_id")
            for rr in rule_rows:
                if rr.get("rule_id") is None or str(rr.get("household_id")) != source_hh:
                    continue
                rid = str(rr["rule_id"])
                kind = str(rr.get("kind") or "exclude")
                if kind not in ("exclude", "prefer", "require", "limit"):
                    continue
                sev = str(rr.get("severity") or "soft")
                if sev not in ("hard", "soft"):
                    sev = "soft"
                src_raw = str(rr.get("source") or "v1_import")
                src_val = src_raw if src_raw in ("stated", "learned", "v1_import") else "v1_import"
                eff_from = _parse_iso_utc_or_none(rr.get("created_at")) or created_at
                eff_until = None if bool(rr.get("active", 1)) else now_iso
                mem_id = None if rr.get("member_id") is None else str(rr["member_id"])
                if mem_id is not None and mem_id not in migrated_members:
                    mem_id = None
                _emit_expanded_rule(
                    rid,
                    kind,
                    str(rr.get("pattern") or ""),
                    str(rr.get("match_on") or "name"),
                    sev,
                    rr.get("max_per_week"),
                    rr.get("weekday"),
                    mem_id,
                    None if rr.get("reason") is None else str(rr["reason"]),
                    src_val,
                    eff_from,
                    eff_until,
                )
                counts["household_rules"] += 1

            for d_rule_id, d_mid, d_pat in extra_diet_rules:
                _emit_expanded_rule(
                    d_rule_id,
                    "exclude",
                    d_pat,
                    "name",
                    "hard",
                    None,
                    None,
                    d_mid,
                    f"diet:{d_mid}",
                    "v1_import",
                    created_at,
                    None,
                )

            # A5. products -> sku (+ lexicon allergen scan + weak concept similarity prior)
            product_rows = _fetch_dicts(src_conn, "products", tables, order_by="product_id")
            skus_by_concept: dict[str, list[int]] = {}
            for pr in product_rows:
                if pr.get("product_id") is None:
                    continue
                pid = int(str(pr["product_id"]))
                name = str(pr.get("name") or f"SKU {pid}")
                concept = str(pr.get("concept") or fold_text(name))
                dept_s, stor_s, stor_conf, cat_key, cat_lbl = _map_category(
                    pr.get("category"),
                    pr.get("need_id"),
                    pr.get("need"),
                    pr.get("frozen"),
                    cat_data,
                )
                qty = None
                if pr.get("unit_size"):
                    qty = parse_quantity(str(pr["unit_size"]), extra_units=cat_data.pack_units)
                if qty is None:
                    qty = parse_quantity(name, extra_units=cat_data.pack_units)
                cur = conn.execute(
                    "INSERT INTO sku ("
                    "store_key, ref, name, concept_key, brand, gtin, gtin_restricted, "
                    "dept, storage, storage_confidence, store_category_key, store_category_label, "
                    "generic_name, is_organic, qty_dimension, qty_amount_milli, qty_sale_unit, "
                    "qty_pack_count, image_url, first_seen_on, last_seen_on, last_checked_at, "
                    "last_unavailable_at, sold_out_announced_at"
                    ") VALUES ('oda', ?, ?, ?, ?, NULL, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                    "?, ?, ?, ?, ?, ?)",
                    (
                        str(pid),
                        name,
                        concept,
                        None if pr.get("brand") is None else str(pr["brand"]),
                        dept_s,
                        stor_s,
                        stor_conf,
                        cat_key,
                        cat_lbl,
                        None if pr.get("generic_name") is None else str(pr["generic_name"]),
                        1 if pr.get("is_organic") else 0,
                        qty.dimension.value if qty is not None else None,
                        qty.amount_milli if qty is not None else None,
                        qty.sale_unit if qty is not None else None,
                        qty.pack_count if qty is not None else 1,
                        None if pr.get("image_url") is None else str(pr["image_url"]),
                        pr.get("first_seen"),
                        pr.get("last_seen"),
                        _parse_iso_utc_or_none(pr.get("last_checked")),
                        _parse_iso_utc_or_none(pr.get("last_unavailable")),
                        _parse_iso_utc_or_none(pr.get("sold_out_announced")),
                    ),
                )
                sku_id = int(cur.lastrowid or 0)
                sku_map[pid] = sku_id
                sku_meta_for_trust[sku_id] = (name, None)
                skus_by_concept.setdefault(concept, []).append(sku_id)
                counts["products"] += 1

                # Deterministic lexicon allergen scan (NEVER emits free)
                for claim in scan_lexicon_allergens(SkuId(sku_id), name, now_dt):
                    conn.execute(
                        "INSERT OR IGNORE INTO sku_allergen ("
                        "sku_id, eu14_code, level, source, claim_status, "
                        "gtin_at_observation, observed_at, known_at"
                        ") VALUES (?, ?, ?, 'lexicon', 'active', NULL, ?, ?)",
                        (sku_id, claim.eu14_code.value, claim.level.value, now_iso, now_iso),
                    )

                # Upsert availability snapshot if last_checked present
                lc_iso = _parse_iso_utc_or_none(pr.get("last_checked"))
                if lc_iso is not None:
                    lc_on = lc_iso[:10]
                    avail = 1 if bool(pr.get("available", 1)) else 0
                    conn.execute(
                        "INSERT INTO offer_observation ("
                        "sku_id, location_ref, observed_on, source, amount_minor, currency, "
                        "is_discounted, available, observed_at, known_at"
                        ") VALUES (?, '', ?, 'catalogue', NULL, ?, 0, ?, ?, ?) "
                        "ON CONFLICT(sku_id, location_ref, observed_on, source) DO UPDATE SET "
                        "available = excluded.available, observed_at = excluded.observed_at",
                        (sku_id, lc_on, currency, avail, lc_iso, lc_iso),
                    )

            # Weak concept similarity priors (NEVER fabricate item_sku rows!)
            for ids in skus_by_concept.values():
                if 2 <= len(ids) <= 20:
                    sorted_ids = sorted(ids)
                    for i, sid_a in enumerate(sorted_ids):
                        for sid_b in sorted_ids[i + 1 :]:
                            conn.execute(
                                "INSERT OR IGNORE INTO sku_similarity_prior "
                                "(sku_a_id, sku_b_id, method, score, computed_at) "
                                "VALUES (?, ?, 'concept', 0.6, ?)",
                                (sid_a, sid_b, now_iso),
                            )

            def _ensure_sku(pid: int, fallback_name: str = "") -> int:
                if pid in sku_map:
                    return sku_map[pid]
                name = fallback_name or f"SKU {pid}"
                cur = conn.execute(
                    "INSERT INTO sku ("
                    "store_key, ref, name, concept_key, dept, storage, storage_confidence"
                    ") VALUES ('oda', ?, ?, ?, 'other', 'ambient', 'inferred_from_dept')",
                    (str(pid), name, fold_text(name)),
                )
                sid = int(cur.lastrowid or 0)
                sku_map[pid] = sid
                sku_meta_for_trust[sid] = (name, None)
                warnings.append(f"created stub sku for missing product_id={pid}")
                return sid

            # Pre-read order_amendments agent_removed_json for removal origin classification
            amend_rows = _fetch_dicts(src_conn, "order_amendments", tables, order_by="order_number")
            for ar in amend_rows:
                if ar.get("order_number") is None:
                    continue
                onum = str(ar["order_number"])
                decoded_removed = _decode_amendment_qty_map(
                    ar.get("agent_removed"), order_pk=onum, strict=False
                )
                agent_removed_by_order[onum] = {
                    pid for pid, qty_milli in decoded_removed.items() if qty_milli > 0
                }

            # A6. orders -> purchase_event (+ raw extraction then discard raw PII)
            order_rows = _fetch_dicts(src_conn, "orders", tables, order_by="order_number")
            raw_removals_pending: list[tuple[int, int, int, int, str]] = []
            settled_purchase_ids: set[int] = set()
            for orow in order_rows:
                if orow.get("order_number") is None:
                    continue
                onum = str(orow["order_number"])
                ord_cur = str(orow.get("currency") or currency).upper()
                occ_on_raw = orow.get("delivered_on")
                occ_on_str = None if occ_on_raw is None else str(occ_on_raw)
                occ_at = _parse_iso_utc_or_none(orow.get("delivered_at"))
                fetched_at = _parse_iso_utc_or_none(orow.get("fetched_at")) or now_iso
                status_raw = str(orow.get("status") or "").casefold()
                if "kansell" in status_raw or "cancel" in status_raw:
                    status = "cancelled"
                elif "levert" in status_raw or "delivered" in status_raw or "settled" in status_raw:
                    if occ_on_str is not None and date.fromisoformat(occ_on_str) <= d0 - timedelta(
                        days=3
                    ):
                        status = "settled"
                    else:
                        status = "delivered"
                elif "amend" in status_raw or "open" in status_raw or "pågår" in status_raw:
                    status = "amendable"
                else:
                    status = "placed"

                extracted_rems, cutoff_at = _extract_raw_removals_and_cutoff(
                    orow.get("raw"), ord_cur, onum
                )
                total_minor = _to_minor(
                    orow.get("gross_amount"), ord_cur, table="orders", pk=onum, col="gross_amount"
                )
                kind = "main_order" if bool(orow.get("is_main_shop", 1)) else "top_up"
                is_closed = status in ("delivered", "settled", "cancelled")
                cur = conn.execute(
                    "INSERT INTO purchase_event ("
                    "household_id, store_key, external_ref, kind, kind_source, status, "
                    "ordered_at, occurred_on, occurred_at, cutoff_at, total_minor, "
                    "delivery_fee_minor, currency, is_special_event, pantry_absorbed_at, "
                    "settled_at, fetched_at, known_at"
                    ") VALUES (?, 'oda', ?, ?, 'inferred', ?, NULL, ?, ?, ?, ?, 0, ?, 0, ?, ?, "
                    "?, ?)",
                    (
                        str(target_hh),
                        onum,
                        kind,
                        status,
                        occ_on_str,
                        occ_at,
                        cutoff_at if not is_closed else None,
                        total_minor,
                        ord_cur,
                        fetched_at if is_closed else None,
                        fetched_at if is_closed else None,
                        fetched_at,
                        fetched_at,
                    ),
                )
                purchase_id = int(cur.lastrowid or 0)
                purchase_map[onum] = purchase_id
                if status == "settled":
                    settled_purchase_ids.add(purchase_id)
                counts["orders"] += 1

                agent_rems = agent_removed_by_order.get(onum, set())
                for r_pid, r_qty, r_gross, r_orig in extracted_rems:
                    orig = "agent_amendment" if r_pid in agent_rems else r_orig
                    raw_removals_pending.append((purchase_id, r_pid, r_qty, r_gross, orig))

            extracted_removal_pairs: set[tuple[int, int]] = set()
            for purchase_id, r_pid, r_qty, r_gross, orig in raw_removals_pending:
                sid = _ensure_sku(r_pid)
                extracted_removal_pairs.add((purchase_id, sid))
                conn.execute(
                    "INSERT INTO purchase_line_removal ("
                    "purchase_id, sku_id, removed_quantity_milli, removed_gross_minor, origin"
                    ") VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(purchase_id, sku_id, origin) DO UPDATE SET "
                    "removed_quantity_milli = purchase_line_removal.removed_quantity_milli "
                    "+ excluded.removed_quantity_milli, "
                    "removed_gross_minor = purchase_line_removal.removed_gross_minor "
                    "+ excluded.removed_gross_minor",
                    (purchase_id, sid, r_qty, r_gross, orig),
                )

            # A7. order_items -> purchase_line (<= 0 routed to purchase_line_removal)
            oi_rows = _fetch_dicts(
                src_conn, "order_items", tables, order_by="order_number, product_id"
            )
            settled_purchase_skus: set[int] = set()
            for oir in oi_rows:
                onum = str(oir["order_number"])
                if onum not in purchase_map:
                    continue
                purchase_id = purchase_map[onum]
                pid = int(str(oir["product_id"]))
                sid = _ensure_sku(pid, str(oir.get("name") or ""))
                qty_milli = _to_milli(
                    oir.get("quantity"), table="order_items", pk=f"{onum}:{pid}", col="quantity"
                )
                gross_minor = _to_minor(
                    oir.get("gross_amount"),
                    currency,
                    table="order_items",
                    pk=f"{onum}:{pid}",
                    col="gross_amount",
                )
                if qty_milli <= 0:
                    if qty_milli < 0 and (purchase_id, sid) not in extracted_removal_pairs:
                        agent_rems = agent_removed_by_order.get(onum, set())
                        orig = "agent_amendment" if pid in agent_rems else "legacy_unknown"
                        conn.execute(
                            "INSERT INTO purchase_line_removal ("
                            "purchase_id, sku_id, removed_quantity_milli, "
                            "removed_gross_minor, origin"
                            ") VALUES (?, ?, ?, ?, ?) "
                            "ON CONFLICT(purchase_id, sku_id, origin) DO UPDATE SET "
                            "removed_quantity_milli = purchase_line_removal.removed_quantity_milli "
                            "+ excluded.removed_quantity_milli, "
                            "removed_gross_minor = purchase_line_removal.removed_gross_minor "
                            "+ excluded.removed_gross_minor",
                            (purchase_id, sid, abs(qty_milli), abs(gross_minor), orig),
                        )
                    continue
                conn.execute(
                    "INSERT INTO purchase_line ("
                    "purchase_id, sku_id, name_at_purchase, quantity_milli, "
                    "gross_minor, currency, had_discount, from_recipe_id"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
                    (
                        purchase_id,
                        sid,
                        str(oir.get("name") or ""),
                        qty_milli,
                        max(0, gross_minor),
                        currency,
                        1 if oir.get("had_discount") else 0,
                    ),
                )
                if purchase_id in settled_purchase_ids:
                    settled_purchase_skus.add(sid)
                counts["order_items"] += 1

            # A15. recipes -> recipes (remapping embedded product_id -> sku_id)
            rec_rows = _fetch_dicts(src_conn, "recipes", tables, order_by="recipe_id")
            for rcr in rec_rows:
                if rcr.get("recipe_id") is None:
                    continue
                src_name = str(rcr.get("source") or "oda")
                rid = _canon_recipe_id(rcr["recipe_id"], src_name)
                store_ref = rid.split(":", 1)[1] if src_name == "oda" and ":" in rid else None
                ing_text = str(rcr.get("ingredients") or "[]")
                try:
                    ing_parsed = json.loads(ing_text)
                    if isinstance(ing_parsed, list):
                        for item in ing_parsed:
                            if isinstance(item, dict) and item.get("product_id") is not None:
                                p_int = int(str(item["product_id"]))
                                item["sku_id"] = _ensure_sku(p_int, str(item.get("name") or ""))
                                item["store_ref"] = str(p_int)
                        ing_text = json.dumps(ing_parsed, ensure_ascii=False)
                except (ValueError, TypeError):
                    ing_text = "[]"
                r_created = _parse_iso_utc_or_none(rcr.get("created_at")) or now_iso
                conn.execute(
                    "INSERT OR IGNORE INTO recipes ("
                    "household_id, recipe_id, source, store_ref, title, url, provider_name, "
                    "prep_minutes, ingredients_json, kinds_json, base_portions, default_portions, "
                    "store_list_ref, lead, steps_json, tips_json, amounts_json, difficulty, "
                    "image_url, household_version_json, times_used, last_used_on, liked, "
                    "created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                    "?, ?, ?)",
                    (
                        str(target_hh),
                        rid,
                        src_name,
                        store_ref,
                        str(rcr.get("title") or rid),
                        rcr.get("url"),
                        rcr.get("provider"),
                        rcr.get("prep_minutes"),
                        ing_text,
                        str(rcr.get("kinds") or "[]"),
                        rcr.get("base_portions"),
                        rcr.get("default_portions"),
                        None if rcr.get("oda_list_id") is None else str(rcr["oda_list_id"]),
                        rcr.get("lead"),
                        rcr.get("steps"),
                        rcr.get("tips"),
                        rcr.get("amounts"),
                        rcr.get("difficulty"),
                        rcr.get("image_url"),
                        rcr.get("household_version"),
                        _as_int(rcr.get("times_used"), 0),
                        rcr.get("last_used_on"),
                        rcr.get("liked"),
                        r_created,
                        r_created,
                    ),
                )
                known_recipe_ids.add(rid)
                counts["recipes"] += 1

            def _ensure_recipe(
                rid: str, title: str | None = None, provider: str | None = None
            ) -> None:
                if rid in known_recipe_ids:
                    return
                src_val = "oda" if rid.startswith("oda:") else "own"
                sref = rid.split(":", 1)[1] if src_val == "oda" and ":" in rid else None
                conn.execute(
                    "INSERT INTO recipes ("
                    "household_id, recipe_id, source, store_ref, title, provider_name, "
                    "ingredients_json, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, '[]', ?, ?)",
                    (
                        str(target_hh),
                        rid,
                        src_val,
                        sref,
                        title or "Oda recipe",
                        provider,
                        now_iso,
                        now_iso,
                    ),
                )
                known_recipe_ids.add(rid)

            # A8. order_recipes -> purchase_recipe (INTEGER recipe_id -> 'oda:<id>')
            or_rows = _fetch_dicts(
                src_conn, "order_recipes", tables, order_by="order_number, recipe_id"
            )
            for orr in or_rows:
                onum = str(orr["order_number"])
                if onum not in purchase_map:
                    continue
                rid = f"oda:{int(str(orr['recipe_id']))}"
                _ensure_recipe(
                    rid,
                    None if orr.get("title") is None else str(orr["title"]),
                    None if orr.get("provider") is None else str(orr["provider"]),
                )
                conn.execute(
                    "INSERT INTO purchase_recipe ("
                    "purchase_id, household_id, recipe_id, title_at_purchase, provider_name"
                    ") VALUES (?, ?, ?, ?, ?)",
                    (
                        purchase_map[onum],
                        str(target_hh),
                        rid,
                        orr.get("title"),
                        orr.get("provider"),
                    ),
                )
                counts["order_recipes"] += 1

            # A9. price_history -> offer_observation
            ph_rows = _fetch_dicts(
                src_conn, "price_history", tables, order_by="product_id, observed_on, source"
            )
            for phr in ph_rows:
                pid = int(str(phr["product_id"]))
                sid = _ensure_sku(pid)
                obs_on = str(phr["observed_on"])
                obs_at = f"{obs_on}T00:00:00Z"
                raw_src = str(phr.get("source") or "catalogue")
                if raw_src in _VALID_OFFER_SOURCES:
                    src_val = raw_src
                else:
                    src_val = "other"
                    warnings.append(f"mapped unknown price_history.source {raw_src!r} to 'other'")
                price_minor = (
                    None
                    if phr.get("price") is None
                    else _to_minor(
                        phr["price"],
                        currency,
                        table="price_history",
                        pk=f"{pid}:{obs_on}",
                        col="price",
                    )
                )
                conn.execute(
                    "INSERT INTO offer_observation ("
                    "sku_id, location_ref, observed_on, source, amount_minor, currency, "
                    "is_discounted, available, observed_at, known_at"
                    ") VALUES (?, '', ?, ?, ?, ?, ?, NULL, ?, ?) "
                    "ON CONFLICT(sku_id, location_ref, observed_on, source) DO UPDATE SET "
                    "amount_minor = excluded.amount_minor, is_discounted = excluded.is_discounted",
                    (
                        sid,
                        obs_on,
                        src_val,
                        price_minor,
                        currency,
                        1 if phr.get("is_discounted") else 0,
                        obs_at,
                        obs_at,
                    ),
                )
                counts["price_history"] += 1

            # A10. product_policy -> product_policy (deduplicate duplicate active rows!)
            pp_rows = [
                r
                for r in _fetch_dicts(
                    src_conn, "product_policy", tables, order_by="created_at DESC, policy_id DESC"
                )
                if r.get("policy_id") is not None and str(r.get("household_id")) == source_hh
            ]
            active_sku_key_seen: dict[tuple[str, int], str] = {}
            active_concept_key_seen: dict[tuple[str, str], str] = {}
            for ppr in pp_rows:
                pol_id = str(ppr["policy_id"])
                pol_kind = str(ppr["policy"])
                if pol_kind not in ("human_managed", "slow_staple", "weekly_cap", "keep_on_hand"):
                    continue
                eff_from = _parse_iso_utc_or_none(ppr.get("created_at")) or now_iso
                is_active = bool(ppr.get("active", 1))
                eff_until = None if is_active else now_iso

                sid_val: int | None = None
                cp_val: str | None = None
                if ppr.get("product_id") is not None:
                    sid_val = _ensure_sku(int(str(ppr["product_id"])))
                    if is_active:
                        dedup_k = (pol_kind, sid_val)
                        if dedup_k in active_sku_key_seen:
                            eff_until = active_sku_key_seen[dedup_k]
                            warnings.append(f"closed duplicate active product_policy {pol_id}")
                        else:
                            active_sku_key_seen[dedup_k] = eff_from
                elif ppr.get("concept_pattern") is not None:
                    cp_val = str(ppr["concept_pattern"])
                    if is_active:
                        dedup_c = (pol_kind, cp_val)
                        if dedup_c in active_concept_key_seen:
                            eff_until = active_concept_key_seen[dedup_c]
                            warnings.append(f"closed duplicate active product_policy {pol_id}")
                        else:
                            active_concept_key_seen[dedup_c] = eff_from
                else:
                    continue

                pref_sid = (
                    _ensure_sku(int(str(ppr["prefer_product_id"])))
                    if ppr.get("prefer_product_id") is not None
                    else None
                )
                src_raw = str(ppr.get("source") or "v1_import")
                src_val = src_raw if src_raw in ("stated", "learned", "v1_import") else "v1_import"
                conn.execute(
                    "INSERT INTO product_policy ("
                    "household_id, policy_id, policy, sku_id, concept_pattern, group_key, "
                    "prefer_sku_id, bulk_threshold_milli, weeks_per_unit, "
                    "max_units_per_week_milli, "
                    "min_units_per_week_milli, member_min_units_milli, keep_units_milli, "
                    "reason, source, effective_from, effective_until, created_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        str(target_hh),
                        pol_id,
                        pol_kind,
                        sid_val,
                        cp_val,
                        ppr.get("group_key"),
                        pref_sid,
                        None
                        if ppr.get("bulk_threshold") is None
                        else _to_milli(
                            ppr["bulk_threshold"],
                            table="product_policy",
                            pk=pol_id,
                            col="bulk_threshold",
                        ),
                        ppr.get("weeks_per_unit"),
                        None
                        if ppr.get("max_units_per_week") is None
                        else _to_milli(
                            ppr["max_units_per_week"],
                            table="product_policy",
                            pk=pol_id,
                            col="max_units_per_week",
                        ),
                        None
                        if ppr.get("min_units_per_week") is None
                        else _to_milli(
                            ppr["min_units_per_week"],
                            table="product_policy",
                            pk=pol_id,
                            col="min_units_per_week",
                        ),
                        None
                        if ppr.get("member_min_units") is None
                        else _to_milli(
                            ppr["member_min_units"],
                            table="product_policy",
                            pk=pol_id,
                            col="member_min_units",
                        ),
                        None
                        if ppr.get("keep_units") is None
                        else _to_milli(
                            ppr["keep_units"], table="product_policy", pk=pol_id, col="keep_units"
                        ),
                        ppr.get("reason"),
                        src_val,
                        eff_from,
                        eff_until,
                        eff_from,
                    ),
                )
                counts["product_policy"] += 1

            # A11. substitutions -> substitutions
            sub_rows = _fetch_dicts(
                src_conn, "substitutions", tables, order_by="from_product_id, to_product_id"
            )
            for sr in sub_rows:
                fp = int(str(sr["from_product_id"]))
                tp = int(str(sr["to_product_id"]))
                if fp == tp:
                    warnings.append(f"skipped self-loop substitution {fp}->{tp}")
                    continue
                fs = _ensure_sku(fp)
                ts = _ensure_sku(tp)
                reason = str(sr.get("reason") or "discontinued")
                if reason not in ("discontinued", "seasonal", "size_change", "user", "learned"):
                    reason = "learned" if "learn" in reason else "discontinued"
                sub_src = "stated" if reason == "user" else "catalogue"
                eff_from = _parse_iso_utc_or_none(sr.get("created_at")) or now_iso
                conf = max(0.01, min(1.0, _as_float(sr.get("confidence"), 0.5)))
                conn.execute(
                    "INSERT INTO substitutions ("
                    "household_id, from_sku_id, to_sku_id, reason, confidence, source, "
                    "effective_from, effective_until, created_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?)",
                    (str(target_hh), fs, ts, reason, conf, sub_src, eff_from, eff_from),
                )
                counts["substitutions"] += 1

            # A12. pantry -> pantry
            for pr_row in _fetch_dicts(src_conn, "pantry", tables, order_by="concept"):
                if pr_row.get("concept") is None:
                    continue
                concept = str(pr_row["concept"])
                est_m = max(
                    0,
                    _to_milli(
                        pr_row.get("estimated_units") or 0,
                        table="pantry",
                        pk=concept,
                        col="estimated_units",
                    ),
                )
                conf_m = (
                    None
                    if pr_row.get("confirmed_units") is None
                    else max(
                        0,
                        _to_milli(
                            pr_row["confirmed_units"],
                            table="pantry",
                            pk=concept,
                            col="confirmed_units",
                        ),
                    )
                )
                conn.execute(
                    "INSERT INTO pantry ("
                    "household_id, concept_key, item_id, estimated_units_milli, "
                    "residual_dimension, residual_amount_milli, last_confirmed_at, "
                    "confirmed_units_milli, confidence, updated_at"
                    ") VALUES (?, ?, NULL, ?, NULL, NULL, ?, ?, ?, ?)",
                    (
                        str(target_hh),
                        concept,
                        est_m,
                        _parse_iso_utc_or_none(pr_row.get("last_confirmed")),
                        conf_m,
                        max(0.0, min(1.0, _as_float(pr_row.get("confidence"), 0.5))),
                        _parse_iso_utc_or_none(pr_row.get("updated_at")) or now_iso,
                    ),
                )
                counts["pantry"] += 1

            # A13. pantry_usage -> pantry_usage
            for pu_row in _fetch_dicts(src_conn, "pantry_usage", tables, order_by="concept"):
                if pu_row.get("concept") is None:
                    continue
                concept = str(pu_row["concept"])
                df = (
                    None
                    if pu_row.get("per_dinner") is None
                    else max(0.25, min(4.0, _as_float(pu_row["per_dinner"], 1.0)))
                )
                pw_m = _to_milli(
                    pu_row.get("per_week") or 0, table="pantry_usage", pk=concept, col="per_week"
                )
                conn.execute(
                    "INSERT INTO pantry_usage ("
                    "household_id, concept_key, dinner_factor, per_week_milli, "
                    "observations, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        str(target_hh),
                        concept,
                        df,
                        pw_m,
                        max(0, _as_int(pu_row.get("observations"), 0)),
                        _parse_iso_utc_or_none(pu_row.get("updated_at")) or now_iso,
                    ),
                )
                counts["pantry_usage"] += 1

            # A14. presence_slots -> presence_slots (all stated + upcoming calendar >= D0)
            for ps_row in _fetch_dicts(src_conn, "presence_slots", tables, order_by="slot_date"):
                if ps_row.get("slot_date") is None:
                    continue
                sd_str = str(ps_row["slot_date"])
                ps_src = str(ps_row.get("source") or "calendar")
                if ps_src != "stated" and sd_str < d0.isoformat():
                    continue
                ps_src_norm = "stated" if ps_src == "stated" else "calendar"
                occ = str(ps_row.get("occasion") or "normal")
                if occ not in _VALID_OCCASIONS:
                    warnings.append(
                        f"mapped unknown presence occasion {occ!r} on {sd_str} to 'normal'"
                    )
                    occ = "normal"
                comp_at = _parse_iso_utc_or_none(ps_row.get("computed_at")) or now_iso
                conn.execute(
                    "INSERT INTO presence_slots ("
                    "household_id, slot_date, dinner_needed, adults_home, kids_home, "
                    "max_prep_minutes, occasion, confidence, evidence_json, source, "
                    "effective_from, effective_until, computed_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)",
                    (
                        str(target_hh),
                        sd_str,
                        1 if ps_row.get("dinner_needed", 1) else 0,
                        max(0, _as_int(ps_row.get("adults_home"), 2)),
                        max(0, _as_int(ps_row.get("kids_home"), 0)),
                        ps_row.get("max_prep_minutes"),
                        occ,
                        max(0.0, min(1.0, _as_float(ps_row.get("confidence"), 0.5))),
                        str(ps_row.get("evidence") or "[]"),
                        ps_src_norm,
                        comp_at,
                        comp_at,
                    ),
                )
                counts["presence_slots"] += 1

            # A16. dinner_plan -> dinner_plan
            for dp_row in _fetch_dicts(src_conn, "dinner_plan", tables, order_by="plan_date"):
                if dp_row.get("plan_date") is None:
                    continue
                rid_val: str | None = None
                if dp_row.get("recipe_id") is not None:
                    rid_val = _canon_recipe_id(dp_row["recipe_id"], None)
                    _ensure_recipe(rid_val)
                st = str(dp_row.get("status") or "proposed")
                if st not in ("proposed", "accepted", "skipped", "dropped", "cooked"):
                    st = "proposed"
                cb_raw = dp_row.get("chosen_by")
                cb: str | None = None
                if cb_raw is not None:
                    cb_s = str(cb_raw)
                    cb = cb_s if cb_s in ("household", "planner", "fallback") else "planner"
                rat_raw = dp_row.get("rating")
                rat = str(rat_raw) if rat_raw in ("again", "fine", "never") else None
                rationale_json = (
                    None
                    if dp_row.get("rationale") is None
                    else json.dumps(
                        {"code": "legacy.v1_text", "params": {"text": str(dp_row["rationale"])}}
                    )
                )
                dp_created = _parse_iso_utc_or_none(dp_row.get("created_at")) or now_iso
                conn.execute(
                    "INSERT INTO dinner_plan ("
                    "household_id, plan_date, cycle_anchor_on, recipe_id, status, "
                    "rationale_json, portions, adjustments_json, chosen_by, rating, "
                    "created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        str(target_hh),
                        str(dp_row["plan_date"]),
                        str(dp_row.get("week_of") or dp_row["plan_date"]),
                        rid_val,
                        st,
                        rationale_json,
                        dp_row.get("portions"),
                        dp_row.get("adjustments"),
                        cb,
                        rat,
                        dp_created,
                        dp_created,
                    ),
                )
                counts["dinner_plan"] += 1

            # A17. recurring_meals -> recurring_meals
            for rm_row in _fetch_dicts(src_conn, "recurring_meals", tables, order_by="meal_id"):
                if rm_row.get("meal_id") is None or str(rm_row.get("household_id")) != source_hh:
                    continue
                upd = _parse_iso_utc_or_none(rm_row.get("updated_at")) or now_iso
                src_raw = str(rm_row.get("source") or "v1_import")
                rm_src = (
                    src_raw if src_raw in ("stated", "household_toml", "v1_import") else "v1_import"
                )
                conn.execute(
                    "INSERT INTO recurring_meals ("
                    "household_id, meal_id, name, per_weekday_json, member_ids_json, "
                    "source, effective_from, effective_until, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        str(target_hh),
                        str(rm_row["meal_id"]),
                        str(rm_row.get("name") or rm_row["meal_id"]),
                        str(rm_row.get("per_weekday") or "{}"),
                        rm_row.get("member_ids"),
                        rm_src,
                        upd,
                        None if bool(rm_row.get("active", 1)) else now_iso,
                        upd,
                    ),
                )
                counts["recurring_meals"] += 1

            # A18. written_recipes -> written_recipes
            for wr_row in _fetch_dicts(src_conn, "written_recipes", tables, order_by="fingerprint"):
                if wr_row.get("fingerprint") is None or wr_row.get("recipe_id") is None:
                    continue
                rid = _canon_recipe_id(wr_row["recipe_id"], None)
                if rid not in known_recipe_ids:
                    warnings.append(
                        f"skipped written_recipes {wr_row['fingerprint']} with missing recipe {rid}"
                    )
                    continue
                conn.execute(
                    "INSERT INTO written_recipes ("
                    "household_id, fingerprint, recipe_id, portions, body_json, "
                    "model, attempts, last_attempt_at, created_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        str(target_hh),
                        str(wr_row["fingerprint"]),
                        rid,
                        wr_row.get("portions"),
                        wr_row.get("body"),
                        wr_row.get("model"),
                        max(0, _as_int(wr_row.get("attempts"), 0)),
                        _parse_iso_utc_or_none(wr_row.get("last_attempt")),
                        _parse_iso_utc_or_none(wr_row.get("created_at")) or now_iso,
                    ),
                )
                counts["written_recipes"] += 1

            # A19. facts -> facts (two-pass insert so superseded_by FK holds + F12 audit)
            fact_rows = _fetch_dicts(src_conn, "facts", tables, order_by="fact_id ASC")
            pending_supersede: list[tuple[int, int]] = []
            migrated_fact_ids: set[int] = set()
            for fr in fact_rows:
                fid = int(str(fr["fact_id"]))
                src_raw = str(fr.get("source") or "observed")
                f_src = (
                    src_raw
                    if src_raw in ("observed", "asked", "inferred", "stated")
                    else "observed"
                )
                active = 1 if fr.get("active", 1) else 0
                value_str = str(fr.get("value") or "")
                conn.execute(
                    "INSERT INTO facts ("
                    "fact_id, household_id, subject, predicate, value, confidence, "
                    "source, evidence_json, learned_at, superseded_by, active"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)",
                    (
                        fid,
                        str(target_hh),
                        str(fr.get("subject") or ""),
                        str(fr.get("predicate") or ""),
                        value_str,
                        max(0.0, min(1.0, _as_float(fr.get("confidence"), 0.5))),
                        f_src,
                        fr.get("evidence"),
                        _parse_iso_utc_or_none(fr.get("learned_at")) or now_iso,
                        active,
                    ),
                )
                migrated_fact_ids.add(fid)
                counts["facts"] += 1
                if fr.get("superseded_by") is not None:
                    pending_supersede.append((fid, int(str(fr["superseded_by"]))))
                if active:
                    folded_val = fold_text(value_str)
                    matched_kw = [kw for kw in _F12_FACT_KEYWORDS if kw in folded_val]
                    if matched_kw:
                        f12_audit.append(
                            {
                                "fact_id": fid,
                                "subject": str(fr.get("subject") or ""),
                                "predicate": str(fr.get("predicate") or ""),
                                "matched_keywords": matched_kw,
                            }
                        )
            for fid, sup_id in pending_supersede:
                if sup_id in migrated_fact_ids:
                    conn.execute(
                        "UPDATE facts SET superseded_by = ? WHERE fact_id = ?", (sup_id, fid)
                    )

            # A20. feedback -> feedback (detach run_id -> action_id = NULL)
            for fb_row in _fetch_dicts(src_conn, "feedback", tables, order_by="feedback_id"):
                if str(fb_row.get("household_id")) != source_hh:
                    continue
                conn.execute(
                    "INSERT INTO feedback ("
                    "feedback_id, household_id, channel, author, anchor_kind, anchor_id, "
                    "choice, words, status, outcome, became_json, action_id, reading, "
                    "missing, gap_class, fixed_in, note, told_at, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        int(str(fb_row["feedback_id"])),
                        str(target_hh),
                        str(fb_row.get("channel") or "cli"),
                        fb_row.get("author"),
                        str(fb_row.get("anchor_kind") or "general"),
                        fb_row.get("anchor_id"),
                        fb_row.get("choice"),
                        fb_row.get("words"),
                        str(fb_row.get("status") or "open"),
                        fb_row.get("outcome"),
                        fb_row.get("became"),
                        fb_row.get("reading"),
                        fb_row.get("missing"),
                        fb_row.get("gap_class"),
                        fb_row.get("fixed_in"),
                        fb_row.get("note"),
                        _parse_iso_utc_or_none(fb_row.get("told_at")),
                        _parse_iso_utc_or_none(fb_row.get("created_at")) or now_iso,
                        _parse_iso_utc_or_none(fb_row.get("updated_at")),
                    ),
                )
                counts["feedback"] += 1

            # B21. api_tokens (dropped by default; opt-in --migrate-tokens)
            if options.migrate_tokens:
                for tok in _fetch_dicts(src_conn, "api_tokens", tables, order_by="token_id"):
                    if tok.get("token_id") is None or str(tok.get("household_id")) != source_hh:
                        continue
                    scope = str(tok.get("scope") or "")
                    exp_iso = _parse_iso_utc_or_none(tok.get("expires_at"))
                    if (
                        tok.get("revoked_at") is not None
                        or scope not in _VALID_MIGRATED_TOKEN_SCOPES
                        or exp_iso is None
                        or exp_iso <= now_iso
                    ):
                        continue
                    conn.execute(
                        "INSERT INTO api_tokens ("
                        "token_id, household_id, label, scope, token_hash, "
                        "created_at, expires_at, revoked_at, last_used_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?)",
                        (
                            str(tok["token_id"]),
                            str(target_hh),
                            str(tok.get("label") or tok["token_id"]),
                            scope,
                            str(tok["token_hash"]),
                            _parse_iso_utc_or_none(tok.get("created_at")) or now_iso,
                            exp_iso,
                            _parse_iso_utc_or_none(tok.get("last_used_at")),
                        ),
                    )
                    counts["api_tokens"] += 1

            # B22. calendar_events (upcoming only; raw dropped!)
            d0_utc = f"{d0.isoformat()}T00:00:00Z"
            for ce_row in _fetch_dicts(src_conn, "calendar_events", tables, order_by="uid"):
                if ce_row.get("uid") is None:
                    continue
                ends_iso = _parse_iso_utc_or_none(ce_row.get("ends_at"))
                if ends_iso is None or ends_iso < d0_utc:
                    continue
                starts_iso = _parse_iso_utc_or_none(ce_row.get("starts_at")) or ends_iso
                summary = str(ce_row.get("summary") or "")[:200]
                sum_sha = hashlib.sha256(summary.encode("utf-8")).hexdigest()
                cls_raw = ce_row.get("classification")
                cls_val = str(cls_raw) if cls_raw in _VALID_OCCASIONS else None
                cls_by = "model" if cls_val is not None else None
                cls_at = _parse_iso_utc_or_none(ce_row.get("classified_at"))
                attr_json = ce_row.get("attribution")
                g_adults = 0
                g_kids = 0
                if attr_json:
                    try:
                        attr_d = json.loads(str(attr_json))
                        if isinstance(attr_d, dict):
                            g_adults = max(0, int(attr_d.get("guests_adults") or 0))
                            g_kids = max(0, int(attr_d.get("guests_children") or 0))
                    except (ValueError, TypeError):
                        pass
                conn.execute(
                    "INSERT INTO calendar_events ("
                    "household_id, source_key, uid, summary, summary_sha256, starts_at, ends_at, "
                    "all_day, classification, classified_by, classified_at, affects_dinner, "
                    "guests_adults, guests_children, confidence, attribution_json, "
                    "last_seen_at, tombstoned_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                    (
                        str(target_hh),
                        options.calendar_source_key,
                        str(ce_row["uid"]),
                        summary,
                        sum_sha,
                        starts_iso,
                        ends_iso,
                        1 if ce_row.get("all_day") else 0,
                        cls_val,
                        cls_by,
                        cls_at,
                        1 if ce_row.get("affects_dinner") else 0,
                        g_adults,
                        g_kids,
                        ce_row.get("confidence"),
                        None if attr_json is None else str(attr_json),
                        cls_at or now_iso,
                    ),
                )
                counts["calendar_events"] += 1

            # B25. cart_proposals -> cart_proposals (select active + last 26 written + referenced)
            all_props = _fetch_dicts(src_conn, "cart_proposals", tables, order_by="proposal_id ASC")
            baseline_rows = _fetch_dicts(
                src_conn, "cart_baseline", tables, order_by="product_id ASC"
            )
            recon_rows = _fetch_dicts(src_conn, "reconciliations", tables, order_by="week_of ASC")
            ref_prop_ids: set[int] = set()
            for br in baseline_rows:
                if br.get("proposal_id") is not None:
                    ref_prop_ids.add(int(str(br["proposal_id"])))
            for rcr in recon_rows:
                if rcr.get("proposal_id") is not None:
                    ref_prop_ids.add(int(str(rcr["proposal_id"])))
            written_last_26 = {
                int(str(p["proposal_id"]))
                for p in [x for x in all_props if x.get("dry_run") == 0][-26:]
            }
            cutoff_prop_date = (d0 - timedelta(days=14)).isoformat()
            latest_cycle_anchor = d0.isoformat()

            for cp_row in all_props:
                pid_prop = int(str(cp_row["proposal_id"]))
                week_of = str(cp_row.get("week_of") or d0.isoformat())
                if week_of > latest_cycle_anchor:
                    latest_cycle_anchor = week_of
                if not (
                    week_of >= cutoff_prop_date
                    or pid_prop in written_last_26
                    or pid_prop in ref_prop_ids
                ):
                    continue
                total_minor = _to_minor(
                    cp_row.get("total_amount"),
                    currency,
                    table="cart_proposals",
                    pk=pid_prop,
                    col="total_amount",
                )
                conn.execute(
                    "INSERT INTO cart_proposals ("
                    "proposal_id, household_id, store_key, cycle_id, cycle_anchor_on, "
                    "horizon_days, total_minor, delivery_fee_minor, currency, item_count, "
                    "dry_run, created_at"
                    ") VALUES (?, ?, 'oda', ?, ?, 7, ?, 0, ?, ?, ?, ?)",
                    (
                        pid_prop,
                        str(target_hh),
                        f"legacy-{week_of}",
                        week_of,
                        total_minor,
                        currency,
                        max(0, _as_int(cp_row.get("item_count"), 0)),
                        1 if cp_row.get("dry_run", 1) else 0,
                        _parse_iso_utc_or_none(cp_row.get("created_at")) or now_iso,
                    ),
                )
                migrated_proposal_ids.add(pid_prop)
                counts["cart_proposals"] += 1

            # B26. proposal_lines (+ backfill pre-007 proposals from items JSON)
            pl_rows = _fetch_dicts(
                src_conn, "proposal_lines", tables, order_by="proposal_id, product_id"
            )
            props_with_pl: set[int] = set()
            for pl in pl_rows:
                prop_id = int(str(pl["proposal_id"]))
                if prop_id not in migrated_proposal_ids:
                    continue
                qty_m = _to_milli(
                    pl.get("quantity") or 0, table="proposal_lines", pk=prop_id, col="quantity"
                )
                if qty_m <= 0:
                    continue
                sid = _ensure_sku(int(str(pl["product_id"])), str(pl.get("name") or ""))
                up_m = (
                    None
                    if pl.get("unit_price") is None
                    else _to_minor(
                        pl["unit_price"],
                        currency,
                        table="proposal_lines",
                        pk=prop_id,
                        col="unit_price",
                    )
                )
                reason_raw = pl.get("reason")
                r_code = "legacy.v1_text" if reason_raw is not None else None
                r_params = json.dumps({"text": str(reason_raw)}) if reason_raw is not None else None
                conn.execute(
                    "INSERT INTO proposal_lines ("
                    "proposal_id, sku_id, name_snapshot, quantity_milli, layer, source, "
                    "reason_code, reason_params_json, unit_price_minor, currency, locked, "
                    "confidence, score"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        prop_id,
                        sid,
                        str(pl.get("name") or ""),
                        qty_m,
                        str(pl.get("layer") or "staple"),
                        str(pl.get("source") or "v1_import"),
                        r_code,
                        r_params,
                        up_m,
                        currency,
                        1 if pl.get("locked") else 0,
                        pl.get("confidence"),
                        pl.get("score"),
                    ),
                )
                props_with_pl.add(prop_id)
                counts["proposal_lines"] += 1

            for cp_row in all_props:
                pid_prop = int(str(cp_row["proposal_id"]))
                if pid_prop not in migrated_proposal_ids or pid_prop in props_with_pl:
                    continue
                try:
                    items_parsed = json.loads(str(cp_row.get("items") or "[]"))
                except ValueError:
                    items_parsed = []
                if not isinstance(items_parsed, list):
                    continue
                for item in items_parsed:
                    if not isinstance(item, dict) or item.get("product_id") is None:
                        continue
                    qty_m = _to_milli(
                        item.get("quantity") or 0,
                        table="cart_proposals",
                        pk=pid_prop,
                        col="items.qty",
                    )
                    if qty_m <= 0:
                        continue
                    sid = _ensure_sku(int(str(item["product_id"])), str(item.get("name") or ""))
                    conn.execute(
                        "INSERT OR IGNORE INTO proposal_lines ("
                        "proposal_id, sku_id, name_snapshot, quantity_milli, layer, source, "
                        "unit_price_minor, currency, locked"
                        ") VALUES (?, ?, ?, ?, ?, 'v1_import', NULL, ?, 0)",
                        (
                            pid_prop,
                            sid,
                            str(item.get("name") or ""),
                            qty_m,
                            str(item.get("layer") or "staple"),
                            currency,
                        ),
                    )
                    counts["proposal_lines"] += 1

            # B23. cart_baseline -> cart_baseline
            base_cycle_id = f"legacy-{latest_cycle_anchor}"
            for br in baseline_rows:
                sid = _ensure_sku(int(str(br["product_id"])))
                prop_ref = (
                    int(str(br["proposal_id"]))
                    if br.get("proposal_id") is not None
                    and int(str(br["proposal_id"])) in migrated_proposal_ids
                    else None
                )
                qty_m = max(
                    0,
                    _to_milli(
                        br.get("quantity") or 0,
                        table="cart_baseline",
                        pk=br["product_id"],
                        col="quantity",
                    ),
                )
                conn.execute(
                    "INSERT INTO cart_baseline ("
                    "household_id, store_key, cycle_id, sku_id, group_ref, quantity_milli, "
                    "proposal_id, from_recipe_id, from_list_ref, written_at"
                    ") VALUES (?, 'oda', ?, ?, '', ?, ?, NULL, NULL, ?)",
                    (
                        str(target_hh),
                        base_cycle_id,
                        sid,
                        qty_m,
                        prop_ref,
                        _parse_iso_utc_or_none(br.get("written_at")) or now_iso,
                    ),
                )
                counts["cart_baseline"] += 1

            # B24. cart_edits -> human_cart_edits (last 182 days)
            edits_cutoff = (d0 - timedelta(days=182)).isoformat()
            for ce_r in _fetch_dicts(
                src_conn, "cart_edits", tables, order_by="week_of, product_id"
            ):
                week_of = str(ce_r.get("week_of") or "")
                if week_of < edits_cutoff or str(ce_r.get("household_id")) != source_hh:
                    continue
                sid = _ensure_sku(int(str(ce_r["product_id"])), str(ce_r.get("name") or ""))
                edit_val = str(ce_r.get("edit") or "removed")
                if edit_val not in ("removed", "added", "fewer", "more"):
                    continue
                conn.execute(
                    "INSERT INTO human_cart_edits ("
                    "household_id, store_key, cycle_id, expected_delivery_on, sku_id, "
                    "name_snapshot, edit, agent_quantity_milli, human_quantity_milli, "
                    "acknowledged, origin, seen_at"
                    ") VALUES (?, 'oda', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        str(target_hh),
                        f"legacy-{week_of}",
                        week_of,
                        sid,
                        ce_r.get("name"),
                        edit_val,
                        None
                        if ce_r.get("agent_quantity") is None
                        else max(
                            0,
                            _to_milli(
                                ce_r["agent_quantity"],
                                table="cart_edits",
                                pk=week_of,
                                col="agent_quantity",
                            ),
                        ),
                        None
                        if ce_r.get("human_quantity") is None
                        else max(
                            0,
                            _to_milli(
                                ce_r["human_quantity"],
                                table="cart_edits",
                                pk=week_of,
                                col="human_quantity",
                            ),
                        ),
                        1 if ce_r.get("acknowledged") else 0,
                        str(ce_r.get("origin") or "cart")
                        if str(ce_r.get("origin") or "cart") in ("cart", "order", "desk")
                        else "cart",
                        _parse_iso_utc_or_none(ce_r.get("seen_at")) or now_iso,
                    ),
                )
                counts["cart_edits"] += 1

            # B27. dinner_pages -> dinner_pages (plan_date >= D0 - 7d)
            dp_cutoff = (d0 - timedelta(days=7)).isoformat()
            for pg_row in _fetch_dicts(
                src_conn, "dinner_pages", tables, order_by="plan_date, recipe_id"
            ):
                pd = str(pg_row.get("plan_date") or "")
                if pd < dp_cutoff:
                    continue
                rid = _canon_recipe_id(pg_row["recipe_id"], None)
                _ensure_recipe(rid)
                conn.execute(
                    "INSERT INTO dinner_pages ("
                    "household_id, plan_date, recipe_id, store_key, cycle_anchor_on, "
                    "list_ref, title, description, products_json, state, image_done, "
                    "checked_at, written_at"
                    ") VALUES (?, ?, ?, 'oda', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        str(target_hh),
                        pd,
                        rid,
                        str(pg_row.get("week_of") or pd),
                        None if pg_row.get("list_id") is None else str(pg_row["list_id"]),
                        pg_row.get("title"),
                        pg_row.get("description"),
                        pg_row.get("products"),
                        str(pg_row.get("state") or "ours")
                        if str(pg_row.get("state") or "ours") in ("ours", "theirs", "gone")
                        else "ours",
                        1 if pg_row.get("image_done") else 0,
                        _parse_iso_utc_or_none(pg_row.get("checked_at")),
                        _parse_iso_utc_or_none(pg_row.get("written_at")),
                    ),
                )
                counts["dinner_pages"] += 1

            # B28. order_amendments -> order_amendments (week_of >= D0 - 14d)
            am_cutoff = (d0 - timedelta(days=14)).isoformat()
            for ar in amend_rows:
                if ar.get("order_number") is None:
                    continue
                wk = str(ar.get("week_of") or "")
                if wk < am_cutoff:
                    continue

                def _remap_qty_map(raw_str: object, order_pk: object) -> str:
                    decoded = _decode_amendment_qty_map(raw_str, order_pk=order_pk, strict=True)
                    remapped: dict[str, int] = {}
                    for pid, qty_milli in decoded.items():
                        sid_k = _ensure_sku(pid)
                        remapped[str(sid_k)] = qty_milli
                    return json.dumps(remapped)

                conn.execute(
                    "INSERT INTO order_amendments ("
                    "household_id, store_key, external_ref, cycle_id, cycle_anchor_on, "
                    "baseline_json, extra_json, agent_removed_json, updated_at"
                    ") VALUES (?, 'oda', ?, ?, ?, ?, ?, ?, ?)",
                    (
                        str(target_hh),
                        str(ar["order_number"]),
                        f"legacy-{wk}",
                        wk,
                        _remap_qty_map(ar.get("baseline"), ar["order_number"]),
                        _remap_qty_map(ar.get("extra"), ar["order_number"]),
                        _remap_qty_map(ar.get("agent_removed"), ar["order_number"]),
                        _parse_iso_utc_or_none(ar.get("updated_at")) or now_iso,
                    ),
                )
                counts["order_amendments"] += 1

            # B29. implicit_signals (last 84 days)
            sig_cutoff = format_utc(now_dt - timedelta(days=84))
            for sg in _fetch_dicts(src_conn, "implicit_signals", tables, order_by="signal_id"):
                if str(sg.get("household_id")) != source_hh:
                    continue
                cr = _parse_iso_utc_or_none(sg.get("created_at")) or now_iso
                if cr < sig_cutoff:
                    continue
                sid_opt = (
                    _ensure_sku(int(str(sg["product_id"])))
                    if sg.get("product_id") is not None
                    else None
                )
                rid_opt = (
                    _canon_recipe_id(sg["recipe_id"], None)
                    if sg.get("recipe_id") is not None
                    else None
                )
                conn.execute(
                    "INSERT INTO implicit_signals ("
                    "signal_id, household_id, kind, source, anchor_kind, anchor_id, "
                    "sku_id, recipe_id, cycle_anchor_on, detail_json, created_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        int(str(sg["signal_id"])),
                        str(target_hh),
                        str(sg.get("kind") or "unknown"),
                        "body" if str(sg.get("source")) == "body" else "mcp",
                        str(sg.get("anchor_kind") or "general"),
                        sg.get("anchor_id"),
                        sid_opt,
                        rid_opt,
                        sg.get("week_of"),
                        sg.get("detail_json"),
                        cr,
                    ),
                )
                counts["implicit_signals"] += 1

            # B30. inbox_state -> inbox_items
            inbox_cutoff = format_utc(now_dt - timedelta(days=30))
            for ix in _fetch_dicts(src_conn, "inbox_state", tables, order_by="item_id"):
                if str(ix.get("household_id")) != source_hh:
                    continue
                notified = _parse_iso_utc_or_none(ix.get("notified_at"))
                ignored = _parse_iso_utc_or_none(ix.get("ignored_at"))
                thread_raw = ix.get("thread_id")
                if not (
                    (notified and notified >= inbox_cutoff)
                    or ignored is not None
                    or thread_raw is not None
                ):
                    continue
                item_id = str(ix["item_id"])
                level = (
                    "error"
                    if item_id.startswith("error:")
                    else ("warning" if item_id.startswith("budget:") else "info")
                )
                thread_val: str | None = None
                if thread_raw is not None:
                    t_str = str(thread_raw)
                    if _THREAD_ID_RE.fullmatch(t_str) and ".." not in t_str:
                        thread_val = t_str
                    else:
                        warnings.append(f"nulled invalid legacy thread_id on inbox item {item_id}")
                first_seen = (
                    _parse_iso_utc_or_none(ix.get("first_seen_at"))
                    or notified
                    or ignored
                    or now_iso
                )
                conn.execute(
                    "INSERT INTO inbox_items ("
                    "household_id, item_id, fingerprint, level, kind, notify_tag, "
                    "error_code, first_seen_at, claimed_at, notified_at, ignored_at, "
                    "opened_at, resolved_at, thread_id"
                    ") VALUES (?, ?, ?, ?, 'legacy', ?, NULL, ?, NULL, ?, ?, ?, NULL, ?)",
                    (
                        str(target_hh),
                        item_id,
                        str(ix.get("fingerprint") or ""),
                        level,
                        _slug_notify_tag(item_id),
                        first_seen,
                        notified,
                        ignored,
                        _parse_iso_utc_or_none(ix.get("opened_at")),
                        thread_val,
                    ),
                )
                counts["inbox_state"] += 1

            # B31. learned_lessons -> learned_lessons
            ll_cutoff = format_utc(now_dt - timedelta(days=30))
            for ll in _fetch_dicts(src_conn, "learned_lessons", tables, order_by="lesson_id"):
                if ll.get("lesson_id") is None or str(ll.get("household_id")) != source_hh:
                    continue
                undone = _parse_iso_utc_or_none(ll.get("undone_at"))
                if undone is not None and undone < ll_cutoff:
                    continue
                kind = str(ll.get("kind") or "")
                if kind not in (
                    "human_managed",
                    "weekly_cap",
                    "slow_staple",
                    "substitution",
                    "soft_exclude",
                ):
                    continue
                summary = str(ll.get("summary_nb") or "")
                try:
                    prior_obj = json.loads(str(ll.get("prior_state_json") or "{}"))
                    if isinstance(prior_obj, dict):
                        prior_obj["v1_imported"] = True
                    else:
                        prior_obj = {"v1_imported": True}
                except ValueError:
                    prior_obj = {"v1_imported": True}
                conn.execute(
                    "INSERT INTO learned_lessons ("
                    "household_id, lesson_id, kind, target_table, target_key, "
                    "summary_reason_code, summary_params_json, summary_text, "
                    "evidence_json, prior_state_json, created_at, shown_in_summary_at, undone_at"
                    ") VALUES (?, ?, ?, ?, ?, 'legacy.v1_text', ?, ?, ?, ?, ?, ?, ?)",
                    (
                        str(target_hh),
                        str(ll["lesson_id"]),
                        kind,
                        str(ll.get("target_table") or ""),
                        str(ll.get("target_key") or ""),
                        json.dumps({"text": summary}),
                        summary,
                        str(ll.get("evidence_json") or "{}"),
                        json.dumps(prior_obj),
                        _parse_iso_utc_or_none(ll.get("created_at")) or now_iso,
                        _parse_iso_utc_or_none(ll.get("shown_in_summary_at")),
                        undone,
                    ),
                )
                counts["learned_lessons"] += 1

            # B32. messages -> messages (detach run_id -> action_id = NULL)
            msg_cutoff = format_utc(now_dt - timedelta(days=options.message_days))
            for mg in _fetch_dicts(src_conn, "messages", tables, order_by="message_id"):
                if str(mg.get("household_id")) != source_hh:
                    continue
                cr = _parse_iso_utc_or_none(mg.get("created_at")) or now_iso
                if cr < msg_cutoff:
                    continue
                ch = str(mg.get("channel") or "cli")
                if ch not in ("mcp", "cli", "notification", "t3", "assist", "ui"):
                    ch = "cli"
                role = "user" if str(mg.get("role")) == "user" else "agent"
                conn.execute(
                    "INSERT INTO messages ("
                    "message_id, household_id, role, content, channel, author, "
                    "action_id, created_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, NULL, ?)",
                    (
                        int(str(mg["message_id"])),
                        str(target_hh),
                        role,
                        str(mg.get("content") or ""),
                        ch,
                        mg.get("author"),
                        cr,
                    ),
                )
                counts["messages"] += 1

            # B33. questions -> questions
            q_cutoff = format_utc(now_dt - timedelta(days=30))
            for qr in _fetch_dicts(src_conn, "questions", tables, order_by="question_id"):
                if str(qr.get("household_id")) != source_hh:
                    continue
                st = str(qr.get("status") or "open")
                exp_iso = _parse_iso_utc_or_none(qr.get("expires_at"))
                ans_iso = _parse_iso_utc_or_none(qr.get("answered_at"))
                keep = (st == "open" and (exp_iso is None or exp_iso > now_iso)) or (
                    st == "answered" and ans_iso is not None and ans_iso >= q_cutoff
                )
                if not keep:
                    continue
                q_text = str(qr.get("question") or "")
                ev_minor = max(
                    0,
                    _to_minor(
                        qr.get("expected_value") or 0,
                        currency,
                        table="questions",
                        pk=qr["question_id"],
                        col="expected_value",
                    ),
                )
                conn.execute(
                    "INSERT INTO questions ("
                    "question_id, household_id, subject, question_reason_code, "
                    "question_params_json, "
                    "question_text, options_json, form_json, expected_value_minor, currency, "
                    "status, answer, answered_by, answered_at, asked_via, asked_at, "
                    "expires_at, created_at"
                    ") VALUES (?, ?, ?, 'legacy.v1_text', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                    "?, ?, ?)",
                    (
                        int(str(qr["question_id"])),
                        str(target_hh),
                        qr.get("subject"),
                        json.dumps({"text": q_text}),
                        q_text,
                        qr.get("options"),
                        qr.get("form"),
                        ev_minor,
                        currency,
                        st if st in ("open", "answered", "expired", "withdrawn") else "open",
                        qr.get("answer"),
                        qr.get("answered_by"),
                        ans_iso,
                        qr.get("asked_via"),
                        _parse_iso_utc_or_none(qr.get("asked_at")),
                        exp_iso,
                        _parse_iso_utc_or_none(qr.get("created_at")) or now_iso,
                    ),
                )
                counts["questions"] += 1

            # B34. reconciliations -> reconciliations
            for rc in recon_rows:
                if rc.get("week_of") is None:
                    continue
                wk = str(rc["week_of"])
                prop_ref = (
                    int(str(rc["proposal_id"]))
                    if rc.get("proposal_id") is not None
                    and int(str(rc["proposal_id"])) in migrated_proposal_ids
                    else None
                )
                pur_ref = (
                    purchase_map.get(str(rc["order_number"]))
                    if rc.get("order_number") is not None
                    else None
                )
                diff_str = str(rc.get("diff") or "{}")
                unw_minor: int | None = None
                hh_add_minor = 0
                try:
                    diff_obj = json.loads(diff_str)
                    hl = diff_obj.get("headline") if isinstance(diff_obj, dict) else None
                    if isinstance(hl, dict):
                        if hl.get("feil_kr") is not None:
                            unw_minor = max(
                                0,
                                _to_minor(
                                    hl["feil_kr"],
                                    currency,
                                    table="reconciliations",
                                    pk=wk,
                                    col="diff.feil_kr",
                                ),
                            )
                        if hl.get("egne_kr") is not None:
                            hh_add_minor = max(
                                0,
                                _to_minor(
                                    hl["egne_kr"],
                                    currency,
                                    table="reconciliations",
                                    pk=wk,
                                    col="diff.egne_kr",
                                ),
                            )
                except ValueError:
                    pass
                recall_val = _parse_clamped_ratio(rc.get("recall"), default=None)
                prec_val = _parse_clamped_ratio(rc.get("precision_"), default=None)
                conn.execute(
                    "INSERT INTO reconciliations ("
                    "household_id, cycle_id, cycle_anchor_on, proposal_id, write_id, purchase_id, "
                    "exact_sku_recall, equivalent_fulfillment, precision_lines, "
                    "unwanted_spend_minor, "
                    "household_added_minor, unresolved_ingredients, currency, diff_json, created_at"
                    ") VALUES (?, ?, ?, ?, NULL, ?, ?, NULL, ?, ?, ?, 0, ?, ?, ?)",
                    (
                        str(target_hh),
                        f"legacy-{wk}",
                        wk,
                        prop_ref,
                        pur_ref,
                        recall_val,
                        prec_val,
                        unw_minor,
                        hh_add_minor,
                        currency,
                        diff_str,
                        _parse_iso_utc_or_none(rc.get("created_at")) or now_iso,
                    ),
                )
                counts["reconciliations"] += 1

            # B35. retro_scorecards -> retro_scorecards
            for sc in _fetch_dicts(src_conn, "retro_scorecards", tables, order_by="week_of"):
                if str(sc.get("household_id")) != source_hh:
                    continue
                wk = str(sc["week_of"])
                fp_minor = max(
                    0,
                    _to_minor(
                        sc.get("fp_kr") or 0, currency, table="retro_scorecards", pk=wk, col="fp_kr"
                    ),
                )
                conn.execute(
                    "INSERT INTO retro_scorecards ("
                    "household_id, cycle_id, cycle_anchor_on, precision_lines, precision_spend, "
                    "fp_lines, fp_spend_minor, currency, exact_sku_recall, equivalent_fulfillment, "
                    "unresolved_ingredients, questions_period, gap_share, computed_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, ?, ?, ?)",
                    (
                        str(target_hh),
                        f"legacy-{wk}",
                        wk,
                        _parse_clamped_ratio(sc.get("precision_lines"), default=0.0) or 0.0,
                        _parse_clamped_ratio(sc.get("precision_kr"), default=0.0) or 0.0,
                        max(0, _as_int(sc.get("fp_lines"), 0)),
                        fp_minor,
                        currency,
                        _parse_clamped_ratio(sc.get("recall"), default=0.0) or 0.0,
                        max(0, _as_int(sc.get("questions_week"), 0)),
                        _parse_clamped_ratio(sc.get("gap_share"), default=0.0) or 0.0,
                        _parse_iso_utc_or_none(sc.get("computed_at")) or now_iso,
                    ),
                )
                counts["retro_scorecards"] += 1

            # Trusted SKU candidates list ONLY (ZERO silent auto-grandfathering!)
            if active_eu14_rules:
                unique_codes = sorted(set(active_eu14_rules))
                sku_ref_by_id = {v: str(k) for k, v in sku_map.items()}
                for sid in sorted(settled_purchase_skus):
                    s_name, s_gtin = sku_meta_for_trust.get(sid, (f"SKU {sid}", None))
                    trusted_candidates.append(
                        {
                            "sku_id": sid,
                            "store_key": "oda",
                            "ref": sku_ref_by_id.get(sid),
                            "name": s_name,
                            "gtin": s_gtin,
                            "household_id": str(target_hh),
                            "source_digest_sha256": source_digest,
                            "dry_run": options.dry_run,
                            "eu14_codes": unique_codes,
                            "basis": "human_confirmed_required",
                        }
                    )

        # Verify staging DB before swap
        fk_issues = dst_db.connection.execute("PRAGMA foreign_key_check").fetchall()
        if fk_issues:
            raise V1ImportError(f"Staging DB failed PRAGMA foreign_key_check: {fk_issues[:5]}")
        integ = str(dst_db.connection.execute("PRAGMA integrity_check").fetchone()[0])
        if integ.lower() != "ok":
            raise V1ImportError(f"Staging DB failed PRAGMA integrity_check: {integ!r}")
        dst_db.checkpoint_truncate()

    # fsync staging DB file
    fd = os.open(staging_home.db_path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

    _ = artifact_dir
    return counts, warnings, limits_toml, trusted_candidates, f12_audit, target_hh, source_hh


def _render_report_md(
    *,
    stamp_iso: str,
    source_hh: str,
    target_hh: HouseholdId,
    source_digest: str,
    dry_run: bool,
    counts: dict[str, int],
    warnings: list[str],
    trusted_candidates: list[dict[str, object]],
    f12_audit: list[dict[str, object]],
    limits_toml: str,
) -> str:
    lines = [
        "# skafferi v1-to-v2 Import Report",
        "",
        f"- **Timestamp (UTC):** `{stamp_iso}`",
        f"- **Mode:** `{'dry-run' if dry_run else 'live'}`",
        f"- **Household:** `{source_hh}` -> `{target_hh}`",
        f"- **Source snapshot SHA-256:** `{source_digest}`",
        "- **History mode:** `legacy_reconstructed`",
        f"- **Trusted SKU candidates (CLI approval required):** `{len(trusted_candidates)}`",
        f"- **F12 facts audit items:** `{len(f12_audit)}`",
        "",
        "## Row Counts",
        "",
        "| Table | Rows |",
        "|---|---:|",
    ]
    lines.extend(f"| `{tbl}` | {counts[tbl]} |" for tbl in sorted(counts) if counts[tbl] > 0)
    if warnings:
        lines.extend(["", "## Warnings", ""])
        lines.extend(f"- {w}" for w in warnings)
    if f12_audit:
        lines.extend(["", "## F12 Facts Audit Checklist", ""])
        lines.extend(
            f"- fact `{item['fact_id']}` ({item['subject']}.{item['predicate']}): "
            f"{item['matched_keywords']}"
            for item in f12_audit
        )
    lines.extend(
        ["", "## Suggested Limits Snippet", "", "```toml", limits_toml.rstrip(), "```", ""]
    )
    return "\n".join(lines)


def import_v1_database(
    source_db: Path,
    home: Home,
    *,
    clock: Clock,
    options: ImportOptions | None = None,
) -> ImportResult:
    """Import a v1 oida.db into home.db_path using .backup(), lease, and atomic swap."""
    opts = options if options is not None else ImportOptions()
    if is_file_decommissioned(home):
        raise DecommissionedError(f"Installation at {home.root} is decommissioned")

    init_home(home)
    stamp_dt = clock.now()
    stamp_iso = format_utc(stamp_dt)
    artifact_name = stamp_iso.replace("-", "").replace(":", "")
    artifact_dir = home.import_dir / artifact_name
    artifact_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(artifact_dir, 0o700)

    snapshot_path = artifact_dir / "source_snapshot.db"
    staging_root = artifact_dir / "_staging_home"
    staging_home = Home.from_root(staging_root)
    limits_path = artifact_dir / "limits.suggested.toml"
    trusted_path = artifact_dir / "trusted_candidates.json"
    report_json_path = artifact_dir / "report.json"
    report_md_path = artifact_dir / "report.md"

    with acquire_maintenance_lease(home):
        if not opts.dry_run:
            already, prior = _check_existing_digest(home, clock)
            if already and not opts.replace:
                raise AlreadyImportedError(
                    f"Database {home.db_path} was already imported ({prior}); "
                    "pass --replace to rebuild"
                )

        source_digest = _snapshot_v1_source(source_db, snapshot_path)
        init_home(staging_home)

        snap_conn = sqlite3.connect(
            f"{snapshot_path.resolve().as_uri()}?mode=ro",
            uri=True,
            isolation_level=None,
        )
        try:
            (
                counts,
                warnings,
                limits_toml,
                trusted_candidates,
                f12_audit,
                target_hh,
                source_hh,
            ) = _run_staging_import(
                snap_conn,
                staging_home,
                options=opts,
                clock=clock,
                source_digest=source_digest,
                artifact_dir=artifact_dir,
                stamp_iso=stamp_iso,
                artifact_name=artifact_name,
            )
        finally:
            snap_conn.close()

        _write_private_text(limits_path, limits_toml)
        _write_private_text(
            trusted_path,
            json.dumps(trusted_candidates, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        )
        report_payload: dict[str, object] = {
            "importer_version": IMPORTER_VERSION,
            "timestamp": stamp_iso,
            "dry_run": opts.dry_run,
            "source_household_id": source_hh,
            "target_household_id": str(target_hh),
            "source_digest_sha256": source_digest,
            "history_mode": "legacy_reconstructed",
            "counts": counts,
            "warnings": warnings,
            "trusted_candidates_count": len(trusted_candidates),
            "f12_fact_audit": f12_audit,
        }
        _write_private_text(
            report_json_path,
            json.dumps(report_payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        )
        _write_private_text(
            report_md_path,
            _render_report_md(
                stamp_iso=stamp_iso,
                source_hh=source_hh,
                target_hh=target_hh,
                source_digest=source_digest,
                dry_run=opts.dry_run,
                counts=counts,
                warnings=warnings,
                trusted_candidates=trusted_candidates,
                f12_audit=f12_audit,
                limits_toml=limits_toml,
            ),
        )

        backup_path: Path | None = None
        swapped = False
        if not opts.dry_run:
            if home.db_path.exists():
                backup_dest = home.backups_dir / f"pre-import-{artifact_name}.db"
                with open_database(home, mode="rw", clock=clock, _skip_db_lock=True) as existing_db:
                    busy, log_frames, ckpt_frames = existing_db.checkpoint_truncate()
                    if busy != 0 or ckpt_frames < log_frames:
                        raise MaintenanceLeaseError(
                            f"WAL checkpoint incomplete (busy={busy}, "
                            f"checkpointed={ckpt_frames}/{log_frames}); aborting swap"
                        )
                    existing_db.backup_to(backup_dest)
                backup_path = backup_dest
            for sidecar in (Path(f"{home.db_path}-wal"), Path(f"{home.db_path}-shm")):
                sidecar.unlink(missing_ok=True)
            os.replace(staging_home.db_path, home.db_path)
            os.chmod(home.db_path, 0o600)
            _fsync_dir(home.root)
            swapped = True
        elif not opts.keep_staging:
            for candidate in (
                staging_home.db_path,
                Path(f"{staging_home.db_path}-wal"),
                Path(f"{staging_home.db_path}-shm"),
            ):
                candidate.unlink(missing_ok=True)

        _fsync_dir(artifact_dir)

    return ImportResult(
        dry_run=opts.dry_run,
        swapped=swapped,
        household_id=target_hh,
        artifact_dir=artifact_dir,
        source_digest_sha256=source_digest,
        report_json_path=report_json_path,
        report_md_path=report_md_path,
        limits_snippet_path=limits_path,
        trusted_candidates_path=trusted_path,
        backup_path=backup_path,
        counts=counts,
        warnings=tuple(warnings),
        trusted_candidate_count=len(trusted_candidates),
        f12_fact_audit_count=len(f12_audit),
    )


__all__ = [
    "EXIT_LEASE_BUSY",
    "EXIT_OK",
    "EXIT_REFUSED",
    "IMPORTER_VERSION",
    "AlreadyImportedError",
    "ImportOptions",
    "ImportResult",
    "MaintenanceLeaseError",
    "V1ImportError",
    "acquire_maintenance_lease",
    "import_v1_database",
]
