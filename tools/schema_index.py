# SPDX-License-Identifier: Apache-2.0

"""Compare the migrated schema (001_initial.sql and later) against Spec 02 §3.3."""

import argparse
import re
import sqlite3
import sys
from pathlib import Path

DEFAULT_DDL = Path("packages/skafferi/src/skafferi/store/migrations/001_initial.sql")
DEFAULT_SPEC = Path("docs/spec/02-identity-and-schema.md")

_INDEX_HEADING = "### 3.3 Canonical Table and Column Index"
_NEXT_HEADING = "### 3.4"
_ROW_RE = re.compile(r"^\| `([a-z0-9_]+)` \|.*?\| ([^|]+) \|$", re.MULTILINE)
_COL_RE = re.compile(r"`([a-z0-9_]+)`")


def load_ddl_schema(ddl_path: Path) -> tuple[dict[str, list[str]], list[str]]:
    """Apply the initial DDL and every later migration next to it, in order."""
    later = sorted(
        p for p in ddl_path.parent.glob("[0-9][0-9][0-9]_*.sql") if p.name > ddl_path.name
    )
    conn = sqlite3.connect(":memory:")
    try:
        for path in (ddl_path, *later):
            conn.executescript(path.read_text(encoding="utf-8"))
        rows = conn.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name"
        ).fetchall()
        non_strict: list[str] = []
        schema: dict[str, list[str]] = {}
        for name, create_sql in rows:
            if not isinstance(create_sql, str) or not create_sql.rstrip().endswith("STRICT"):
                non_strict.append(str(name))
            cols = [str(r[1]) for r in conn.execute(f'PRAGMA table_info("{name}")').fetchall()]
            schema[str(name)] = cols
        return schema, non_strict
    finally:
        conn.close()


def load_spec_index(spec_path: Path) -> dict[str, list[str]]:
    text = spec_path.read_text(encoding="utf-8")
    after = text.split(_INDEX_HEADING, maxsplit=1)[1]
    section = after.split(_NEXT_HEADING, maxsplit=1)[0]
    index: dict[str, list[str]] = {}
    for match in _ROW_RE.finditer(section):
        table = match.group(1)
        cols = _COL_RE.findall(match.group(2))
        index[table] = cols
    return index


def compare_schema_and_spec(ddl_path: Path, spec_path: Path) -> list[str]:
    ddl, non_strict = load_ddl_schema(ddl_path)
    spec = load_spec_index(spec_path)
    errors: list[str] = []
    if non_strict:
        errors.append(f"Non-STRICT tables: {', '.join(non_strict)}")
    missing_from_spec = sorted(set(ddl) - set(spec))
    extra_in_spec = sorted(set(spec) - set(ddl))
    if missing_from_spec:
        errors.append(f"Tables in DDL missing from Spec 02 §3.3: {', '.join(missing_from_spec)}")
    if extra_in_spec:
        errors.append(f"Tables in Spec 02 §3.3 missing from DDL: {', '.join(extra_in_spec)}")
    errors.extend(
        f"Column mismatch in {table}: DDL={ddl[table]} spec={spec[table]}"
        for table in sorted(set(ddl) & set(spec))
        if ddl[table] != spec[table]
    )
    return errors


def format_index(ddl_path: Path) -> str:
    schema, _ = load_ddl_schema(ddl_path)
    lines: list[str] = []
    for table in sorted(schema):
        cols = ", ".join(f"`{col}`" for col in schema[table])
        lines.append(f"| `{table}` | {cols} |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ddl", type=Path, default=DEFAULT_DDL)
    parser.add_argument("--spec", type=Path, default=DEFAULT_SPEC)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true", help="Verify DDL matches Spec 02 §3.3")
    group.add_argument("--print", dest="do_print", action="store_true", help="Print table index")
    args = parser.parse_args(argv)

    if args.do_print:
        print(format_index(args.ddl))
        return 0

    errors = compare_schema_and_spec(args.ddl, args.spec)
    for err in errors:
        print(err, file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
