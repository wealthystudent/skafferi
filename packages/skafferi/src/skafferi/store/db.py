# SPDX-License-Identifier: Apache-2.0

"""SQLite database open contract, migrations, lifecycle, and online backup (Spec 01 §3.8, §4.3)."""

import fcntl
import hashlib
import os
import re
import secrets
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Final, Literal, cast

from skafferi.clock import Clock, format_utc
from skafferi.config.home import Home, is_file_decommissioned, read_decommission_file
from skafferi.config.precedence import ConfigError
from skafferi.store.sql import (
    SQL_INSTANCE_STATE_DECOMMISSION,
    SQL_INSTANCE_STATE_INSERT,
    SQL_INSTANCE_STATE_REACTIVATE,
    SQL_INSTANCE_STATE_RESET_ACTIVE,
    SQL_INSTANCE_STATE_SELECT,
    SQL_SCHEMA_MIGRATIONS_INSERT,
    SQL_SCHEMA_MIGRATIONS_SELECT,
)

APPLICATION_ID: Final[int] = 1397440818  # 0x534B4132 ('SKA2')
MIN_SQLITE_VERSION: Final[tuple[int, int, int]] = (3, 38, 0)

_MIGRATIONS_DIR: Final[Path] = Path(__file__).resolve().parent / "migrations"
_MIGRATION_FILE_RE: Final = re.compile(r"^(\d{3,})_[a-z0-9_]+\.sql$")
_TXN_START_RE: Final = re.compile(
    r"^BEGIN(?:\s+(?:DEFERRED|IMMEDIATE|EXCLUSIVE))?(?:\s+TRANSACTION)?\s*;$", re.IGNORECASE
)
_TXN_COMMIT_RE: Final = re.compile(r"^(?:COMMIT|END)(?:\s+TRANSACTION)?\s*;$", re.IGNORECASE)
_TXN_FORBIDDEN_RE: Final = re.compile(
    r"^(?:BEGIN|COMMIT|END|ROLLBACK|SAVEPOINT|RELEASE)\b", re.IGNORECASE
)
_PRAGMA_MODE_FK_RE: Final = re.compile(r"^PRAGMA\s+(?:journal_mode|foreign_keys)\b", re.IGNORECASE)


class DecommissionedError(RuntimeError):
    """Raised when attempting a read-write open against a decommissioned installation."""


class DatabaseError(RuntimeError):
    """Base error for SQLite store invariants and lifecycle failures."""


class SchemaMismatchError(DatabaseError):
    """Raised when an existing database does not match the v2 application_id or migrations."""


class PendingMigrationsError(DatabaseError):
    """Raised when opening read-only against a database with unapplied migrations."""


@dataclass(frozen=True, slots=True)
class InstanceState:
    instance_id: str
    state: Literal["active", "decommissioned"]
    decommissioned_at: str | None
    moved_to_hint: str | None
    updated_at: str


@dataclass(frozen=True, slots=True)
class _MigrationFile:
    version: int
    name: str
    path: Path
    sql: str
    checksum: str


def _discover_migrations(migrations_dir: Path) -> list[_MigrationFile]:
    if not migrations_dir.is_dir():
        raise DatabaseError(f"Migrations directory missing: {migrations_dir}")
    found: list[_MigrationFile] = []
    for entry in sorted(migrations_dir.iterdir()):
        if not entry.is_file():
            continue
        match = _MIGRATION_FILE_RE.fullmatch(entry.name)
        if match is None:
            continue
        version = int(match.group(1))
        raw_bytes = entry.read_bytes()
        found.append(
            _MigrationFile(
                version=version,
                name=entry.name,
                path=entry,
                sql=raw_bytes.decode("utf-8"),
                checksum=hashlib.sha256(raw_bytes).hexdigest(),
            )
        )
    found.sort(key=lambda m: m.version)
    if not found or found[0].version != 1:
        raise DatabaseError(f"Missing initial migration 001_*.sql in {migrations_dir}")
    return found


def _strip_leading_comments(stmt: str) -> str:
    """Strip leading whitespace, '--' line comments, and '/* ... */' block comments."""
    i = 0
    n = len(stmt)
    while i < n:
        ch = stmt[i]
        if ch.isspace():
            i += 1
            continue
        if stmt.startswith("--", i):
            nl = stmt.find("\n", i + 2)
            if nl == -1:
                return ""
            i = nl + 1
            continue
        if stmt.startswith("/*", i):
            end = stmt.find("*/", i + 2)
            if end == -1:
                raise DatabaseError("Unterminated block comment in migration SQL")
            i = end + 2
            continue
        break
    return stmt[i:].strip()


def _split_sql_statements(sql: str) -> list[str]:
    """Split SQL text into individual complete statements, respecting strings and comments."""
    statements: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(sql)
    in_single = False
    in_double = False
    in_line_comment = False
    in_block_comment = False

    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""

        if in_line_comment:
            buf.append(ch)
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue

        if in_block_comment:
            buf.append(ch)
            if ch == "*" and nxt == "/":
                buf.append(nxt)
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue

        if in_single:
            buf.append(ch)
            if ch == "'":
                if nxt == "'":
                    buf.append(nxt)
                    i += 2
                    continue
                in_single = False
            i += 1
            continue

        if in_double:
            buf.append(ch)
            if ch == '"':
                if nxt == '"':
                    buf.append(nxt)
                    i += 2
                    continue
                in_double = False
            i += 1
            continue

        if ch == "-" and nxt == "-":
            buf.append("--")
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            buf.append("/*")
            in_block_comment = True
            i += 2
            continue
        if ch == "'":
            buf.append(ch)
            in_single = True
            i += 1
            continue
        if ch == '"':
            buf.append(ch)
            in_double = True
            i += 1
            continue

        buf.append(ch)
        if ch == ";":
            candidate = "".join(buf)
            if sqlite3.complete_statement(candidate):
                cleaned = _strip_leading_comments(candidate)
                if cleaned:
                    statements.append(cleaned)
                buf = []
        i += 1

    if in_block_comment:
        raise DatabaseError("Unterminated block comment in migration SQL")
    trailing = _strip_leading_comments("".join(buf))
    if trailing:
        raise DatabaseError("Incomplete trailing SQL statement in migration file")
    return statements


def _extract_ddl_statements(sql: str) -> list[str]:
    """Split a migration script and strip only outer BEGIN/COMMIT and leading WAL/FK pragmas."""
    raw_stmts = _split_sql_statements(sql)
    statements: list[str] = []
    seen_body = False
    seen_non_pragma = False
    outer_begin_open = False
    outer_commit_seen = False

    for idx, stmt in enumerate(raw_stmts):
        if outer_commit_seen:
            raise DatabaseError(f"Unexpected statement after COMMIT in migration: {stmt[:40]!r}")

        if not seen_body and _PRAGMA_MODE_FK_RE.match(stmt):
            continue

        if not seen_non_pragma and not outer_begin_open and _TXN_START_RE.match(stmt):
            outer_begin_open = True
            seen_body = True
            continue

        if outer_begin_open and idx == len(raw_stmts) - 1 and _TXN_COMMIT_RE.match(stmt):
            outer_commit_seen = True
            continue

        if _TXN_FORBIDDEN_RE.match(stmt):
            raise DatabaseError(
                f"Forbidden transaction control statement inside migration: {stmt[:40]!r}"
            )

        if not stmt.upper().startswith("PRAGMA "):
            seen_non_pragma = True
            seen_body = True
        statements.append(stmt)

    if outer_begin_open and not outer_commit_seen:
        raise DatabaseError("Migration opened BEGIN without closing COMMIT")
    return statements


def _fsync_dir(directory: Path) -> None:
    dir_fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _chmod_db_files(db_path: Path) -> None:
    for candidate in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
        if candidate.exists():
            os.chmod(candidate, 0o600)


def _ensure_private_db_file(db_path: Path) -> bool:
    """Create db_path with mode 0600 atomically if absent. Returns True if newly created."""
    flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(db_path, flags, 0o600)
    except FileExistsError:
        return False
    os.fchmod(fd, 0o600)
    os.close(fd)
    return True


def _backup_connection(
    source_conn: sqlite3.Connection,
    dest: Path,
    *,
    reset_instance_id: str | None = None,
    reset_updated_at: str | None = None,
    overwrite: bool = True,
) -> Path:
    if not overwrite and (dest.exists() or dest.is_symlink()):
        raise FileExistsError(
            f"Export destination already exists: {dest} (choose a new path or pass --force)"
        )
    if not dest.parent.exists():
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(dest.parent, 0o700)

    tmp_path: Path | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=dest.parent,
            prefix=f".{dest.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
        os.chmod(tmp_path, 0o600)

        dst_conn = sqlite3.connect(str(tmp_path), isolation_level=None)
        source_conn.backup(dst_conn)
        if reset_instance_id is not None and reset_updated_at is not None:
            dst_conn.execute("PRAGMA foreign_keys = ON")
            dst_conn.execute("BEGIN IMMEDIATE")
            try:
                dst_conn.execute(
                    SQL_INSTANCE_STATE_RESET_ACTIVE,
                    (reset_instance_id, reset_updated_at),
                )
            except BaseException:
                _rollback_if_active(dst_conn)
                raise
            else:
                dst_conn.execute("COMMIT")
            dst_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        dst_conn.close()
        dst_conn = None

        for sidecar in (Path(f"{tmp_path}-wal"), Path(f"{tmp_path}-shm")):
            sidecar.unlink(missing_ok=True)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, dest)
        tmp_path = None
        _fsync_dir(dest.parent)
    except BaseException:
        if dst_conn is not None:
            dst_conn.close()
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
            for sidecar in (Path(f"{tmp_path}-wal"), Path(f"{tmp_path}-shm")):
                sidecar.unlink(missing_ok=True)
        raise
    return dest


def _rollback_if_active(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        conn.execute("ROLLBACK")


def _read_instance_state_from_conn(conn: sqlite3.Connection) -> InstanceState:
    row = conn.execute(SQL_INSTANCE_STATE_SELECT).fetchone()
    if row is None:
        raise DatabaseError("instance_state singleton row is missing")
    state_raw = str(row[1])
    if state_raw not in ("active", "decommissioned"):
        raise DatabaseError(f"Invalid instance_state.state: {state_raw!r}")
    return InstanceState(
        instance_id=str(row[0]),
        state=cast(Literal["active", "decommissioned"], state_raw),
        decommissioned_at=None if row[2] is None else str(row[2]),
        moved_to_hint=None if row[3] is None else str(row[3]),
        updated_at=str(row[4]),
    )


def _check_applied_migrations(
    conn: sqlite3.Connection,
    migrations: list[_MigrationFile],
    db_path: Path,
) -> tuple[dict[int, str], list[_MigrationFile]]:
    applied_rows = conn.execute(SQL_SCHEMA_MIGRATIONS_SELECT).fetchall()
    applied = {int(r[0]): str(r[2]) for r in applied_rows}
    known_by_version = {m.version: m for m in migrations}

    unknown = sorted(set(applied) - set(known_by_version))
    if unknown:
        raise SchemaMismatchError(
            f"Database {db_path} has newer unknown migration version(s): {unknown}"
        )
    for version, recorded_checksum in applied.items():
        expected_checksum = known_by_version[version].checksum
        if recorded_checksum != expected_checksum:
            raise SchemaMismatchError(f"Migration {version} checksum mismatch in {db_path}")
    pending = [m for m in migrations if m.version not in applied]
    return applied, pending


class Database:
    """Managed SQLite connection wrapper enforcing transactions, lifecycle, and backups."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        path: Path,
        mode: Literal["rw", "ro"],
        lock_fd: int | None = None,
    ) -> None:
        self._conn: sqlite3.Connection | None = conn
        self._path = path
        self._mode: Literal["rw", "ro"] = mode
        self._savepoint_depth: int = 0
        self._lock_fd: int | None = lock_fd

    @property
    def mode(self) -> Literal["rw", "ro"]:
        return self._mode

    @property
    def path(self) -> Path:
        return self._path

    @property
    def connection(self) -> sqlite3.Connection:
        if self._conn is None:
            raise DatabaseError("Database connection is closed")
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
        if self._lock_fd is not None:
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(self._lock_fd)
                self._lock_fd = None

    def __enter__(self) -> "Database":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Run a write transaction using BEGIN IMMEDIATE (or SAVEPOINT if nested)."""
        if self._mode != "rw":
            raise DatabaseError("Cannot begin write transaction on read-only database")
        conn = self.connection

        if conn.in_transaction:
            self._savepoint_depth += 1
            sp_name = f"skafferi_sp_{self._savepoint_depth}"
            conn.execute(f"SAVEPOINT {sp_name}")
            try:
                yield conn
            except BaseException:
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                raise
            else:
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            finally:
                self._savepoint_depth -= 1
            return

        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            _rollback_if_active(conn)
            raise
        else:
            conn.execute("COMMIT")

    def read_instance_state(self) -> InstanceState:
        return _read_instance_state_from_conn(self.connection)

    def decommission(self, moved_to_hint: str, clock: Clock) -> InstanceState:
        """Mark the singleton instance_state row as decommissioned."""
        if self._mode != "rw":
            raise DatabaseError("Cannot decommission on read-only database")
        now_iso = format_utc(clock.now())
        with self.transaction() as conn:
            conn.execute(SQL_INSTANCE_STATE_DECOMMISSION, (now_iso, moved_to_hint, now_iso))
        return self.read_instance_state()

    def reactivate(
        self,
        expected_instance_id: str,
        new_instance_id: str,
        clock: Clock,
    ) -> InstanceState:
        """Clear decommissioned state and rotate instance_id if expected_instance_id matches."""
        if self._mode != "rw":
            raise DatabaseError("Cannot reactivate on read-only database")
        if not (8 <= len(new_instance_id) <= 64):
            raise DatabaseError("new_instance_id must be between 8 and 64 characters")
        if new_instance_id == expected_instance_id:
            raise DatabaseError("new_instance_id must differ from previous instance_id")
        now_iso = format_utc(clock.now())
        with self.transaction() as conn:
            cur = conn.execute(
                SQL_INSTANCE_STATE_REACTIVATE,
                (new_instance_id, now_iso, expected_instance_id),
            )
            if cur.rowcount != 1:
                raise DatabaseError(
                    f"Cannot reactivate: instance_id mismatch or not decommissioned "
                    f"(expected {expected_instance_id!r})"
                )
        return self.read_instance_state()

    def checkpoint_truncate(self) -> tuple[int, int, int]:
        """Run PRAGMA wal_checkpoint(TRUNCATE) and return (busy, log, checkpointed)."""
        if self._mode != "rw":
            raise DatabaseError("Cannot checkpoint read-only database")
        row = self.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if row is None:
            raise DatabaseError("PRAGMA wal_checkpoint(TRUNCATE) returned no row")
        return (int(row[0]), int(row[1]), int(row[2]))

    def backup_to(self, dest: Path) -> Path:
        """Create a consistent atomic database copy using SQLite's online backup API."""
        return _backup_connection(self.connection, dest)

    def export_to(
        self,
        dest: Path,
        clock: Clock,
        *,
        overwrite: bool = False,
    ) -> tuple[Path, str]:
        """Export an atomic copy with a fresh active instance_id (Spec 01 §4.3)."""
        src_resolved = self._path.resolve()
        dst_resolved = dest.resolve()
        if dst_resolved == src_resolved or (
            dest.exists() and self._path.exists() and os.path.samefile(dest, self._path)
        ):
            raise DatabaseError(f"Refusing to export database over its own source path: {dest}")
        if not overwrite and (dest.exists() or dest.is_symlink()):
            raise FileExistsError(
                f"Export destination already exists: {dest} (choose a new path or pass --force)"
            )
        src_state = self.read_instance_state()
        fresh_id = secrets.token_hex(16)
        while fresh_id == src_state.instance_id:
            fresh_id = secrets.token_hex(16)
        out = _backup_connection(
            self.connection,
            dest,
            reset_instance_id=fresh_id,
            reset_updated_at=format_utc(clock.now()),
            overwrite=overwrite,
        )
        return out, fresh_id


def _format_file_decommissioned_message(home: Home) -> str:
    try:
        marker = read_decommission_file(home)
    except ConfigError:
        marker = None
    if marker is not None and marker.moved_to_hint:
        return (
            f"Installation at {home.root} is decommissioned "
            f"(moved to: {marker.moved_to_hint}; instance_id={marker.instance_id})"
        )
    return f"Installation at {home.root} is decommissioned ({home.decommissioned_file} present)"


def _apply_initial_migration(
    conn: sqlite3.Connection,
    migration: _MigrationFile,
    *,
    clock: Clock,
) -> None:
    now_iso = format_utc(clock.now())
    fresh_instance_id = secrets.token_hex(16)
    statements = _extract_ddl_statements(migration.sql)

    for stmt in statements:
        conn.execute(stmt)
    conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")
    conn.execute(f"PRAGMA user_version = {migration.version}")
    conn.execute(
        SQL_SCHEMA_MIGRATIONS_INSERT,
        (migration.version, migration.name, migration.checksum, now_iso),
    )
    conn.execute(SQL_INSTANCE_STATE_INSERT, (fresh_instance_id, now_iso))


def _apply_pending_migration_txn(
    conn: sqlite3.Connection,
    migration: _MigrationFile,
    *,
    clock: Clock,
) -> None:
    """Apply a pending migration with foreign_keys=OFF and foreign_key_check before COMMIT."""
    now_iso = format_utc(clock.now())
    statements = _extract_ddl_statements(migration.sql)

    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            applied_now = {int(r[0]) for r in conn.execute(SQL_SCHEMA_MIGRATIONS_SELECT).fetchall()}
            if migration.version in applied_now:
                conn.execute("COMMIT")
                return
            for stmt in statements:
                conn.execute(stmt)
            fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
            if fk_issues:
                raise DatabaseError(
                    f"Migration {migration.name} failed foreign_key_check ({len(fk_issues)} rows)"
                )
            conn.execute(f"PRAGMA user_version = {migration.version}")
            conn.execute(
                SQL_SCHEMA_MIGRATIONS_INSERT,
                (migration.version, migration.name, migration.checksum, now_iso),
            )
        except BaseException:
            _rollback_if_active(conn)
            raise
        else:
            conn.execute("COMMIT")
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


def _list_user_tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return [str(r[0]) for r in rows]


def _read_pragma_int(conn: sqlite3.Connection, pragma: str) -> int:
    row = conn.execute(f"PRAGMA {pragma}").fetchone()
    if row is None:
        raise DatabaseError(f"PRAGMA {pragma} returned no row")
    return int(row[0])


def _read_pragma_str(conn: sqlite3.Connection, pragma: str) -> str:
    row = conn.execute(f"PRAGMA {pragma}").fetchone()
    if row is None:
        raise DatabaseError(f"PRAGMA {pragma} returned no row")
    return str(row[0])


def _assert_not_decommissioned(
    conn: sqlite3.Connection,
    db_path: Path,
    *,
    allow_decommissioned: bool,
) -> None:
    inst = _read_instance_state_from_conn(conn)
    if inst.state == "decommissioned" and not allow_decommissioned:
        hint = f" (moved to: {inst.moved_to_hint})" if inst.moved_to_hint else ""
        raise DecommissionedError(
            f"Database {db_path} is decommissioned{hint}; instance_id={inst.instance_id}"
        )


def _acquire_db_shared_lock(home: Home, *, mode: Literal["rw", "ro"]) -> int | None:
    """Acquire shared non-blocking flock on db.lock unless exclusive maintenance lease is held."""
    if mode == "rw":
        home.run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(home.run_dir, 0o700)
    elif not home.run_dir.exists():
        return None
    lock_path = home.run_dir / "db.lock"
    flags = os.O_CREAT | os.O_RDWR if mode == "rw" else os.O_RDONLY
    if mode == "ro" and not lock_path.exists():
        return None
    fd = os.open(lock_path, flags, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        os.close(fd)
        raise DatabaseError(
            f"Database maintenance lease is held on {lock_path}; retry after maintenance finishes"
        ) from exc
    return fd


def _release_db_shared_lock(lock_fd: int | None) -> None:
    if lock_fd is not None:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


def open_database(
    home: Home,
    *,
    mode: Literal["rw", "ro"],
    clock: Clock,
    allow_decommissioned: bool = False,
    migrations_dir: Path | None = None,
    _skip_db_lock: bool = False,
) -> Database:
    """Single choke point opening skafferi.db with WAL, FK, migration, and sentinel checks."""
    if sqlite3.sqlite_version_info < MIN_SQLITE_VERSION:
        raise DatabaseError(
            f"SQLite >= {MIN_SQLITE_VERSION} required, found {sqlite3.sqlite_version_info}"
        )
    if mode not in ("rw", "ro"):
        raise ValueError(f"Invalid database mode: {mode!r}")

    if mode == "rw" and not allow_decommissioned and is_file_decommissioned(home):
        raise DecommissionedError(_format_file_decommissioned_message(home))

    migrations = _discover_migrations(_MIGRATIONS_DIR if migrations_dir is None else migrations_dir)

    if mode == "ro":
        if not home.db_path.exists():
            raise DatabaseError(f"Database file does not exist: {home.db_path}")
        lock_fd = None if _skip_db_lock else _acquire_db_shared_lock(home, mode="ro")
        uri = f"{home.db_path.resolve().as_uri()}?mode=ro"
        try:
            conn = sqlite3.connect(uri, uri=True, isolation_level=None)
        except BaseException:
            _release_db_shared_lock(lock_fd)
            raise
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("PRAGMA temp_store = MEMORY")
            if _read_pragma_int(conn, "foreign_keys") != 1:
                raise DatabaseError("Failed to enable PRAGMA foreign_keys = ON")

            app_id = _read_pragma_int(conn, "application_id")
            if app_id != APPLICATION_ID:
                raise SchemaMismatchError(
                    f"Database {home.db_path} has application_id={app_id} "
                    f"(expected {APPLICATION_ID}); if this is a v1 database, "
                    "migrate it with `skafferi import-v1`"
                )

            journal_mode = _read_pragma_str(conn, "journal_mode").lower()
            if journal_mode != "wal":
                raise DatabaseError(f"Expected PRAGMA journal_mode = wal, got {journal_mode!r}")

            tables = _list_user_tables(conn)
            if "schema_migrations" not in tables:
                raise PendingMigrationsError(
                    f"Database {home.db_path} has no schema_migrations table"
                )
            _applied, pending = _check_applied_migrations(conn, migrations, home.db_path)
            if pending:
                names = ", ".join(m.name for m in pending)
                raise PendingMigrationsError(
                    f"Database {home.db_path} has pending migrations in read-only mode: {names}"
                )
        except BaseException:
            conn.close()
            _release_db_shared_lock(lock_fd)
            raise
        return Database(conn, path=home.db_path, mode="ro", lock_fd=lock_fd)

    # mode == "rw"
    lock_fd = None if _skip_db_lock else _acquire_db_shared_lock(home, mode="rw")
    home.db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(home.db_path.parent, 0o700)

    try:
        _ensure_private_db_file(home.db_path)
        conn = sqlite3.connect(str(home.db_path), isolation_level=None)
    except BaseException:
        _release_db_shared_lock(lock_fd)
        raise
    try:
        conn.execute("PRAGMA busy_timeout = 5000")

        # Inspect identity and tables BEFORE mutating chmod or journal_mode on existing files.
        tables = _list_user_tables(conn)
        app_id = _read_pragma_int(conn, "application_id")
        is_fresh = not tables and app_id == 0

        if not is_fresh:
            if app_id != APPLICATION_ID:
                raise SchemaMismatchError(
                    f"Database {home.db_path} has application_id={app_id} "
                    f"(expected {APPLICATION_ID}); if this is a v1 database, "
                    "migrate it with `skafferi import-v1`"
                )
            if "schema_migrations" not in tables:
                raise SchemaMismatchError(
                    f"Database {home.db_path} is missing schema_migrations table"
                )
            # Refuse decommissioned DBs BEFORE taking any backup or running pending migrations.
            _assert_not_decommissioned(
                conn, home.db_path, allow_decommissioned=allow_decommissioned
            )

        _chmod_db_files(home.db_path)
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute("PRAGMA journal_mode = WAL")

        if is_fresh:
            conn.execute("BEGIN IMMEDIATE")
            try:
                inner_tables = _list_user_tables(conn)
                inner_app_id = _read_pragma_int(conn, "application_id")
                if not inner_tables and inner_app_id == 0:
                    _apply_initial_migration(conn, migrations[0], clock=clock)
                    for mig in migrations[1:]:
                        for stmt in _extract_ddl_statements(mig.sql):
                            conn.execute(stmt)
                        conn.execute(f"PRAGMA user_version = {mig.version}")
                        conn.execute(
                            SQL_SCHEMA_MIGRATIONS_INSERT,
                            (mig.version, mig.name, mig.checksum, format_utc(clock.now())),
                        )
                else:
                    if inner_app_id != APPLICATION_ID:
                        raise SchemaMismatchError(
                            f"Database {home.db_path} changed concurrently during init"
                        )
            except BaseException:
                _rollback_if_active(conn)
                raise
            else:
                conn.execute("COMMIT")
            _chmod_db_files(home.db_path)
        else:
            _applied, pending = _check_applied_migrations(conn, migrations, home.db_path)
            if pending:
                stamp = format_utc(clock.now()).replace("-", "").replace(":", "")
                backup_dest = home.backups_dir / f"pre-migrate-{stamp}-{secrets.token_hex(4)}.db"
                _backup_connection(conn, backup_dest)
                for mig in pending:
                    _apply_pending_migration_txn(conn, mig, clock=clock)
                _chmod_db_files(home.db_path)

        journal_mode = _read_pragma_str(conn, "journal_mode").lower()
        if journal_mode != "wal":
            raise DatabaseError(f"Expected PRAGMA journal_mode = wal, got {journal_mode!r}")
        if _read_pragma_int(conn, "application_id") != APPLICATION_ID:
            raise SchemaMismatchError("Database application_id verification failed")
        if _read_pragma_int(conn, "foreign_keys") != 1:
            raise DatabaseError("PRAGMA foreign_keys verification failed")

        _assert_not_decommissioned(conn, home.db_path, allow_decommissioned=allow_decommissioned)
    except BaseException:
        conn.close()
        _release_db_shared_lock(lock_fd)
        raise

    return Database(conn, path=home.db_path, mode="rw", lock_fd=lock_fd)
