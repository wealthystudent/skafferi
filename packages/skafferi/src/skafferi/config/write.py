# SPDX-License-Identifier: Apache-2.0

"""CLI-only atomic TOML and secret file writers (Spec 01 §3.3, §4.3).

This module MUST ONLY be imported by skafferi.cli (enforced by import-linter
contract `limits-writer-cli-only`). It is the sole importer of `tomlkit`.
"""

import errno
import fcntl
import os
import stat
import tempfile
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import tomlkit
from tomlkit.items import Table

from skafferi.config.home import DecommissionMarker, Home, init_home
from skafferi.config.model import parse_limits_table, parse_money_decimal_str
from skafferi.config.precedence import ConfigError
from skafferi.config.secrets import validate_secret_name
from skafferi.identity.ids import validate_household_id, validate_store_key
from skafferi.identity.money import CURRENCY_RE

_READ_ONLY_ERRNOS = frozenset({errno.EROFS, errno.EACCES, errno.EPERM})


class ConfigReadOnlyError(OSError):
    """Raised when config.toml or its parent directory is mounted or marked read-only."""


def _fsync_dir(directory: Path) -> None:
    dir_fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _atomic_write_text(path: Path, content: str, *, mode: int = 0o600) -> None:
    """Atomically write UTF-8 text with chmod, fsync, os.replace, and parent dir fsync."""
    parent = path.parent
    if path.exists():
        st = path.lstat()
        if (st.st_mode & 0o200) == 0:
            raise ConfigReadOnlyError(
                f"Cannot write {path}: file is read-only ({oct(stat.S_IMODE(st.st_mode))}); "
                "edit it directly on the host"
            )

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            os.chmod(tmp_path, mode)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
        _fsync_dir(parent)
    except OSError as exc:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        if isinstance(exc, PermissionError) or exc.errno in _READ_ONLY_ERRNOS:
            raise ConfigReadOnlyError(
                f"Cannot write {path}: read-only filesystem or permission denied; "
                "edit it directly on the host"
            ) from exc
        raise


def write_starter_config(
    home: Home,
    *,
    household_id: str = "home",
    timezone: str = "Europe/Oslo",
    locale: str = "nb",
    currency: str = "NOK",
    store: str = "oda",
) -> Path:
    """Write a starter config.toml with enabled=true and max_cart_amount commented out."""
    try:
        validated_hid = validate_household_id(household_id)
        validated_store = validate_store_key(store)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc

    try:
        ZoneInfo(timezone)
    except ZoneInfoNotFoundError as exc:
        raise ConfigError(f"Invalid timezone: {timezone!r}") from exc

    if locale not in ("nb", "en"):
        raise ConfigError(f"Invalid locale: {locale!r} (expected 'nb' or 'en')")
    if not CURRENCY_RE.fullmatch(currency):
        raise ConfigError(f"Invalid ISO-4217 currency: {currency!r}")

    init_home(home)

    provider_extra = ""
    if validated_store == "oda":
        provider_extra = (
            '\n[provider.oda]\nemail_secret = "oda_email"\npassword_secret = "oda_password"\n'
        )

    starter = (
        "schema = 1\n"
        "\n"
        "[household]\n"
        f'id = "{validated_hid}"\n'
        f'timezone = "{timezone}"\n'
        f'locale = "{locale}"\n'
        f'currency = "{currency}"\n'
        "\n"
        "[limits]\n"
        "enabled = true\n"
        'halted_reason = ""\n'
        '# max_cart_amount = "2500.00"   # or run `skafferi limits set max_cart_amount ...`\n'
        "max_line_quantity = 24\n"
        "max_mcp_calls_per_minute = 60\n"
        "max_mcp_mutations_per_minute = 20\n"
        "\n"
        "[provider]\n"
        f'store = "{validated_store}"\n'
        f"{provider_extra}"
        "\n"
        "[enrichers.kassal]\n"
        "enabled = false\n"
        'api_key_secret = "kassal_api_key"\n'
        "\n"
        "[transport]\n"
        'contact = ""\n'
        "\n"
        "[polling]\n"
        'active_hours = "07:00-22:00"\n'
        "cart_minutes = 10\n"
        "orders_minutes = 60\n"
        "catalogue_hours = 12\n"
        "calendar_minutes = 60\n"
        "\n"
        "[calendar]\n"
        'source = "none"\n'
        'slug = "default"\n'
        "window_days = 14\n"
        "\n"
        "[notify]\n"
        'backend = "none"\n'
        'link_mode = "informational"\n'
        "card_links = false\n"
        "provider_links = true\n"
        'client_url_template = ""\n'
        'environment_id = "local"\n'
        'allowed_link_schemes = ["https", "t3-thread"]\n'
        "hold_minutes = 45\n"
        "late_hours = 12\n"
        'quiet_hours = "22:00-07:00"\n'
        "max_per_day = 6\n"
        "\n"
        "[mcp]\n"
        'bind = "127.0.0.1:8767"\n'
        'allowed_hosts = ["127.0.0.1:8767", "localhost:8767"]\n'
        "allowed_origins = []\n"
        'profile = "default"\n'
        "token_ttl_days = 90\n"
        "\n"
        "[logging]\n"
        'level = "info"\n'
        'format = "json"\n'
    )
    _atomic_write_text(home.config_toml, starter, mode=0o600)
    return home.config_toml


@contextmanager
def _config_write_lock(config_path: Path) -> Iterator[None]:
    """Serialize read-modify-write-replace operations on config.toml via flock."""
    lock_path = config_path.parent / f".{config_path.name}.lock"
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        if isinstance(exc, PermissionError) or exc.errno in _READ_ONLY_ERRNOS:
            raise ConfigReadOnlyError(
                f"Cannot lock {config_path}: read-only filesystem or permission denied; "
                "edit it directly on the host"
            ) from exc
        raise
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def update_limits(
    config_path: Path,
    *,
    enabled: bool | None = None,
    halted_reason: str | None = None,
    max_cart_amount: str | None = None,
    clear_max_cart_amount: bool = False,
    max_line_quantity: int | None = None,
    max_mcp_calls_per_minute: int | None = None,
    max_mcp_mutations_per_minute: int | None = None,
) -> None:
    """Update [limits] in config.toml atomically while preserving comments via tomlkit."""
    if max_cart_amount is not None and clear_max_cart_amount:
        raise ConfigError("Cannot specify both max_cart_amount and clear_max_cart_amount=True")

    normalized_amount: str | None = None
    if max_cart_amount is not None:
        parse_money_decimal_str(max_cart_amount, field_name="limits.max_cart_amount")
        normalized_amount = max_cart_amount.strip()

    for name, val in (
        ("max_line_quantity", max_line_quantity),
        ("max_mcp_calls_per_minute", max_mcp_calls_per_minute),
        ("max_mcp_mutations_per_minute", max_mcp_mutations_per_minute),
    ):
        if val is not None and (isinstance(val, bool) or val < 1):
            raise ConfigError(f"limits.{name} must be an integer >= 1, got {val!r}")

    with _config_write_lock(config_path):
        try:
            doc = tomlkit.parse(config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ConfigError(f"Failed to read {config_path}: {exc}") from exc

        if "limits" in doc:
            limits_tbl = cast(Table, doc["limits"])
        else:
            limits_tbl = tomlkit.table()
            doc["limits"] = limits_tbl

        if enabled is not None:
            limits_tbl["enabled"] = bool(enabled)
        if halted_reason is not None:
            limits_tbl["halted_reason"] = halted_reason
        if normalized_amount is not None:
            limits_tbl["max_cart_amount"] = normalized_amount
        elif clear_max_cart_amount and "max_cart_amount" in limits_tbl:
            del limits_tbl["max_cart_amount"]
        if max_line_quantity is not None:
            limits_tbl["max_line_quantity"] = max_line_quantity
        if max_mcp_calls_per_minute is not None:
            limits_tbl["max_mcp_calls_per_minute"] = max_mcp_calls_per_minute
        if max_mcp_mutations_per_minute is not None:
            limits_tbl["max_mcp_mutations_per_minute"] = max_mcp_mutations_per_minute

        _atomic_write_text(config_path, tomlkit.dumps(doc), mode=0o600)


def apply_suggested_limits(
    config_path: Path, suggested_path: Path, *, text: str | None = None
) -> None:
    """Validate a limits.suggested.toml snippet and apply it to config.toml."""
    try:
        if text is None:
            text = suggested_path.read_text(encoding="utf-8")
        raw = tomllib.loads(text)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Failed to parse suggested limits {suggested_path}: {exc}") from exc

    extra = sorted(set(raw) - {"limits"})
    if extra:
        raise ConfigError(f"Unexpected top-level key(s) in {suggested_path}: {', '.join(extra)}")
    if "limits" not in raw or not isinstance(raw["limits"], dict):
        raise ConfigError(f"Missing [limits] table in {suggested_path}")

    # Validate strict schema and decimal string rules before writing.
    parse_limits_table(raw["limits"], currency="NOK")
    tbl = raw["limits"]

    has_amount = "max_cart_amount" in tbl
    update_limits(
        config_path,
        enabled=tbl.get("enabled"),
        halted_reason=tbl.get("halted_reason"),
        max_cart_amount=tbl["max_cart_amount"] if has_amount else None,
        clear_max_cart_amount=not has_amount,
        max_line_quantity=tbl.get("max_line_quantity"),
        max_mcp_calls_per_minute=tbl.get("max_mcp_calls_per_minute"),
        max_mcp_mutations_per_minute=tbl.get("max_mcp_mutations_per_minute"),
    )


def write_secret_file(home: Home, name: str, value: str) -> Path:
    """Write a single secret file under $SKAFFERI_HOME/secrets/<name> with mode 0600."""
    validate_secret_name(name)
    home.secrets_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(home.secrets_dir, 0o700)
    target = home.secrets_dir / name
    _atomic_write_text(target, f"{value.rstrip('\r\n')}\n", mode=0o600)
    return target


def write_decommission_file(home: Home, marker: DecommissionMarker) -> Path:
    """Write $SKAFFERI_HOME/DECOMMISSIONED atomically with mode 0600."""
    doc = tomlkit.document()
    doc["decommissioned_at"] = marker.decommissioned_at
    doc["instance_id"] = marker.instance_id
    doc["moved_to_hint"] = marker.moved_to_hint
    _atomic_write_text(home.decommissioned_file, tomlkit.dumps(doc), mode=0o600)
    return home.decommissioned_file


def clear_decommission_file(home: Home) -> None:
    """Remove $SKAFFERI_HOME/DECOMMISSIONED if present."""
    try:
        home.decommissioned_file.unlink(missing_ok=True)
        if home.root.exists():
            _fsync_dir(home.root)
    except OSError as exc:
        if isinstance(exc, PermissionError) or exc.errno in _READ_ONLY_ERRNOS:
            raise ConfigReadOnlyError(
                f"Cannot remove {home.decommissioned_file}: read-only or permission denied"
            ) from exc
        raise
