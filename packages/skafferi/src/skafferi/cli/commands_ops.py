# SPDX-License-Identifier: Apache-2.0

"""Operational CLI commands: init, config, limits, tokens, auth, export, lifecycle, healthcheck."""

import argparse
import asyncio
import fcntl
import getpass
import ipaddress
import json
import os
import sys
import tempfile
import urllib.parse
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from skafferi import __version__
from skafferi.cli.runners import (
    EXIT_CONFIG,
    EXIT_ERROR,
    EXIT_OK,
    EXIT_TEMPFAIL,
    CliRunners,
    emit_output,
    require_tty_or_yes,
)
from skafferi.clock import Clock, format_utc
from skafferi.config import (
    check_home_permissions,
    init_home,
    load_config,
    read_decommission_file,
)
from skafferi.config.home import DecommissionMarker, Home
from skafferi.config.secrets import SecretStore
from skafferi.config.write import (
    ConfigReadOnlyError,
    apply_suggested_limits,
    clear_decommission_file,
    update_limits,
    write_decommission_file,
    write_secret_file,
    write_starter_config,
)
from skafferi.providers.registry import available as available_providers
from skafferi.services.ingestion import seed_fixture_demo
from skafferi.store.db import Database, open_database
from skafferi.store.ops import (
    TokenScope,
    create_api_token,
    list_api_tokens,
    revoke_api_token,
)
from skafferi.store.poll_state import clear_provider_halt, save_capability_probe
from skafferi.store.sql import SQL_HOUSEHOLD_UPSERT, SQL_STORE_UPSERT
from skafferi.transport import BudgetQuota, TransportClient, TransportPolicy
from skafferi.transport.polling import PollingPhase

_VALID_SCOPES: dict[str, TokenScope] = {
    "mcp_read": "mcp_read",
    "mcp_default": "mcp_default",
    "mcp_plan": "mcp_plan",
    "mcp_retro": "mcp_retro",
    "mcp_chat": "mcp_chat",
    "mcp_full": "mcp_full",
    "read": "mcp_read",
    "default": "mcp_default",
    "plan": "mcp_plan",
    "retro": "mcp_retro",
    "chat": "mcp_chat",
    "full": "mcp_full",
}


@contextmanager
def _acquire_turn_lock_nonblocking(home: Home) -> Iterator[None]:
    """Acquire non-blocking exclusive flock on run/turn-<household_id>.lock."""
    hh_id = "home"
    if home.config_toml.exists():
        try:
            cfg, _ = load_config(home)
            hh_id = str(cfg.household.id)
        except Exception:
            hh_id = "home"
    home.run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(home.run_dir, 0o700)
    lock_path = home.run_dir / f"turn-{hh_id}.lock"
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(
                f"Active mutation holds household turn lock ({lock_path}); retry after it finishes"
            ) from exc
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _write_private_token_file(out_path: Path, raw_token: str) -> None:
    """Atomically write a bearer token with mode 0600 from creation (never world-readable)."""
    if out_path.is_symlink():
        raise PermissionError(f"Refusing to write token to symlink: {out_path}")
    if not out_path.parent.exists():
        out_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(out_path.parent, 0o700)
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(
            dir=out_path.parent, prefix=f".{out_path.name}.", suffix=".tmp"
        )
        tmp_path = Path(tmp_name)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(raw_token + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        os.replace(tmp_path, out_path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _parse_healthcheck_target(bind: str) -> tuple[str, int, str]:
    """Return (loopback_host, port, url) supporting IPv4 and IPv6 binds."""
    raw = bind.strip()
    if raw.startswith("["):
        end = raw.find("]")
        host_part = raw[1:end] if end > 0 else "::1"
        port = (
            int(raw[end + 2 :]) if end > 0 and end + 2 < len(raw) and raw[end + 1] == ":" else 8767
        )
        if ":" in host_part:
            return "::1", port, f"http://[::1]:{port}/health"
        return "127.0.0.1", port, f"http://127.0.0.1:{port}/health"
    if ":" in raw:
        host_part, port_s = raw.rsplit(":", 1)
        port = int(port_s)
        if host_part in ("::1", "::"):
            return "::1", port, f"http://[::1]:{port}/health"
        return "127.0.0.1", port, f"http://127.0.0.1:{port}/health"
    return "127.0.0.1", 8767, "http://127.0.0.1:8767/health"


def cmd_version(args: argparse.Namespace) -> int:
    emit_output({"version": __version__}, as_json=bool(args.json))
    return EXIT_OK


async def _populate_demo(
    home: Home,
    runners: CliRunners,
) -> dict[str, object]:
    from datetime import timedelta

    with runners.open_services(home, "rw") as services:
        if services.provider is None:
            raise RuntimeError("Fixture provider package skafferi-fixture is not installed")
        now = services.clock.now()
        on = now.astimezone(services.timezone).date()
        seed_counts = await seed_fixture_demo(
            services.db,
            household_id=services.guards.household_id,
            store_key=services.config.provider.store,
            provider=services.provider,
            on=on,
            now=now,
        )
        await runners.run_job(services, "poll_tick", False)
        stored_recipes = await services.meals.search_recipes(query="", limit=4, include_store=False)
        dinners_planned = 0
        if stored_recipes:
            selections = [
                {
                    "plan_date": (on + timedelta(days=idx)).isoformat(),
                    "recipe_id": str(rec["recipe_id"]),
                    "status": "accepted",
                }
                for idx, rec in enumerate(stored_recipes[:4])
            ]
            await services.meals.plan_dinners(
                cycle_anchor_on=on,
                selections=selections,
                person_chose=True,
                actor="cli",
            )
            dinners_planned = len(selections)
        prop = await services.cart.build_proposal(
            cycle_anchor_on=on,
            horizon_days=7,
            dry_run=False,
            actor="cli",
        )
        raw_pid = prop.get("proposal_id")
        sync_status: str | None = None
        if isinstance(raw_pid, int):
            sync_res = await services.cart.sync_proposal(
                proposal_id=raw_pid,
                authority="local_cli",
                dry_run=False,
                actor="cli",
            )
            sync_status = str(sync_res.get("status") or "")
        return {
            **seed_counts,
            "dinners_planned": dinners_planned,
            "proposal_id": raw_pid,
            "sync_status": sync_status,
        }


def cmd_init(
    args: argparse.Namespace,
    *,
    home: Home,
    clock: Clock,
    runners: CliRunners | None = None,
) -> int:
    demo = bool(getattr(args, "demo", False))
    store = str(args.store)
    if demo and store != "fixture":
        emit_output(
            {"error": "--demo is only supported with --store fixture"},
            as_json=bool(args.json),
        )
        return EXIT_CONFIG
    if demo and (home.config_toml.exists() or home.db_path.exists()):
        emit_output(
            {
                "error": (
                    "--demo requires a fresh empty $SKAFFERI_HOME directory "
                    "(refusing to modify an existing config.toml or skafferi.db)"
                )
            },
            as_json=bool(args.json),
        )
        return EXIT_CONFIG

    init_home(home)
    if not home.config_toml.exists():
        write_starter_config(
            home,
            household_id=str(args.household_id),
            timezone=str(args.timezone),
            locale=str(args.locale),
            currency=str(args.currency),
            store=store,
        )
    if demo:
        update_limits(home.config_toml, enabled=True, max_cart_amount="4000.00")

    db = open_database(home, mode="rw", clock=clock)
    try:
        cfg, _ = load_config(home)
        now_iso = format_utc(clock.now())
        store_key_str = str(cfg.provider.store)
        store_kind = "fixture" if store_key_str == "fixture" else "cart_store"
        with db.transaction() as conn:
            conn.execute(
                SQL_STORE_UPSERT,
                (
                    store_key_str,
                    store_kind,
                    store_key_str.title(),
                    cfg.household.currency,
                    now_iso,
                ),
            )
            conn.execute(
                SQL_HOUSEHOLD_UPSERT,
                (
                    str(cfg.household.id),
                    str(cfg.household.id),
                    cfg.household.timezone,
                    cfg.household.locale,
                    cfg.household.currency,
                    None,
                    None,
                    now_iso,
                    now_iso,
                ),
            )
        state = db.read_instance_state()
    finally:
        db.close()

    payload: dict[str, object] = {
        "home": str(home.root),
        "config": str(home.config_toml),
        "db": str(home.db_path),
        "instance_id": state.instance_id,
    }
    if demo and runners is not None:
        try:
            payload["demo"] = asyncio.run(_populate_demo(home, runners))
        except RuntimeError as exc:
            emit_output({"error": str(exc)}, as_json=bool(args.json))
            return EXIT_CONFIG
    emit_output(payload, as_json=bool(args.json))
    return EXIT_OK


async def cmd_preflight(
    args: argparse.Namespace,
    *,
    home: Home,
    runners: CliRunners,
) -> int:
    """Run one-command readiness check: config, secrets, limits, DB, provider auth, backups."""
    issues: list[str] = list(check_home_permissions(home))
    warnings: list[str] = []
    checks: dict[str, object] = {}

    cfg = None
    try:
        cfg, _ = load_config(home)
        checks["config"] = "ok"
    except Exception as exc:
        issues.append(f"config: {exc}")
        checks["config"] = "error"

    if cfg is not None:
        secrets_store = SecretStore(home)
        if str(cfg.provider.store) == "oda":
            missing = [
                sname
                for sname in (cfg.provider.oda.email_secret, cfg.provider.oda.password_secret)
                if secrets_store.get(sname) is None
            ]
            if missing:
                issues.extend(f"missing_secret: {s}" for s in missing)
        if not cfg.limits.enabled:
            warnings.append(f"kill_switch_active: {cfg.limits.halted_reason or 'writes disabled'}")
        if cfg.limits.max_cart_amount is None:
            warnings.append(
                "max_cart_amount_unset: run `skafferi limits set max_cart_amount <amount>` "
                "before syncing a cart"
            )
        checks["limits"] = {
            "enabled": cfg.limits.enabled,
            "max_cart_amount_configured": cfg.limits.max_cart_amount is not None,
        }
        if cfg.notify.backend == "ha" and cfg.notify.ha is not None:
            if secrets_store.get(cfg.notify.ha.token_secret) is None:
                issues.append(f"missing_secret: {cfg.notify.ha.token_secret}")
        elif cfg.notify.backend == "webhook" and cfg.notify.webhook is not None:
            if secrets_store.get(cfg.notify.webhook.url_secret) is None:
                issues.append(f"missing_secret: {cfg.notify.webhook.url_secret}")
        elif cfg.notify.backend == "none":
            warnings.append("notify_backend_none: push alerts are disabled")
        checks["notify"] = cfg.notify.backend
        checks["calendar"] = cfg.calendar.source

    if not issues and cfg is not None:
        try:
            with runners.open_services(home, "ro") as services:
                sku_cnt = services.db.connection.execute("SELECT COUNT(*) FROM sku").fetchone()
                order_cnt = services.db.connection.execute(
                    "SELECT COUNT(*) FROM purchase_event"
                ).fetchone()
                checks["database"] = {
                    "ok": True,
                    "skus": int(sku_cnt[0]) if sku_cnt is not None else 0,
                    "orders": int(order_cnt[0]) if order_cnt is not None else 0,
                }
                if services.provider is None:
                    issues.append(f"provider_not_installed: {cfg.provider.store}")
                    checks["provider"] = {"ok": False}
                else:
                    auth_ok = await services.provider.verify_auth()
                    checks["provider"] = {
                        "store": str(services.provider.descriptor.store_key),
                        "authenticated": auth_ok,
                    }
                    if not auth_ok:
                        issues.append(
                            f"provider_auth_failed: {services.provider.descriptor.store_key}"
                        )
        except Exception as exc:
            issues.append(f"runtime: {exc}")

    backups = sorted(home.backups_dir.glob("*.db")) if home.backups_dir.exists() else []
    checks["backups"] = {"count": len(backups), "latest": backups[-1].name if backups else None}
    if not backups:
        warnings.append("no_backups_yet: run `skafferi run daily` or `skafferi export --to PATH`")

    ok = len(issues) == 0
    emit_output(
        {"ok": ok, "checks": checks, "issues": issues, "warnings": warnings},
        as_json=bool(args.json),
    )
    return EXIT_OK if ok else EXIT_CONFIG


_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


def _is_non_public_ip_literal(host: str) -> bool:
    try:
        addr = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT_NET:
        return True
    return not addr.is_global


def _check_secret_url(
    raw_url: str,
    *,
    label: str,
    allowed_hosts: tuple[str, ...],
    allow_private_ips: bool,
) -> list[str]:
    """Validate a secret URL (ICS/webhook) without ever echoing the secret URL."""
    try:
        parsed = urllib.parse.urlsplit(raw_url.strip())
        port = parsed.port
    except ValueError:
        return [f"invalid_secret_url: {label} is not a valid URL"]
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    errs: list[str] = []
    if scheme not in ("https", "http") or not host:
        return [f"invalid_secret_url: {label} must be a valid http(s) URL"]
    if port is not None and not (1 <= port <= 65535):
        return [f"invalid_secret_url: {label} has out-of-range port"]
    if parsed.username is not None or parsed.password is not None:
        errs.append(f"invalid_secret_url: {label} must not contain userinfo")
    if scheme != "https":
        errs.append(f"insecure_secret_url: {label} must use https (http is rejected at runtime)")
    if not allow_private_ips and _is_non_public_ip_literal(host):
        errs.append(
            f"private_ip_disallowed: {label} uses a non-public IP without allow_private_ips = true"
        )
    allowed = {h.strip().lower() for h in allowed_hosts if h.strip()}
    if allowed and host not in allowed:
        errs.append(f"host_not_allowed: {label} host is not in allowed_hosts")
    return errs


def cmd_config_check(args: argparse.Namespace, *, home: Home) -> int:
    issues: list[str] = list(check_home_permissions(home))
    warnings: list[str] = []
    cfg = None
    try:
        cfg, _prov = load_config(home)
    except Exception as exc:
        issues.append(f"config: {exc}")

    if cfg is not None:
        secrets_store = SecretStore(home)
        if str(cfg.provider.store) == "oda":
            issues.extend(
                f"missing_secret: {sname}"
                for sname in (cfg.provider.oda.email_secret, cfg.provider.oda.password_secret)
                if secrets_store.get(sname) is None
            )
        if cfg.enrichers.kassal.enabled:
            if "kassal" not in available_providers():
                warnings.append("optional_enricher_not_installed: kassal")
            elif secrets_store.get(cfg.enrichers.kassal.api_key_secret) is None:
                warnings.append(f"optional_missing_secret: {cfg.enrichers.kassal.api_key_secret}")
        if not cfg.mcp.allowed_hosts:
            issues.append("mcp.allowed_hosts must be non-empty")

        # Calendar adapter preflight (no secret values echoed).
        cal = cfg.calendar
        if cal.source == "ics" and cal.ics is not None:
            sec = secrets_store.get(cal.ics.url_secret)
            if sec is None:
                issues.append(f"missing_secret: {cal.ics.url_secret}")
            else:
                issues.extend(
                    _check_secret_url(
                        sec.reveal(),
                        label=f"calendar.ics ({cal.ics.url_secret})",
                        allowed_hosts=cal.ics.allowed_hosts,
                        allow_private_ips=cal.ics.allow_private_ips,
                    )
                )
        elif cal.source == "caldav" and cal.caldav is not None:
            if secrets_store.get(cal.caldav.password_secret) is None:
                issues.append(f"missing_secret: {cal.caldav.password_secret}")
            parsed_cd = urllib.parse.urlsplit(cal.caldav.url)
            if parsed_cd.scheme.lower() != "https":
                issues.append("calendar.caldav.url must use https")
        elif cal.source == "ha" and cal.ha is not None:
            if secrets_store.get(cal.ha.token_secret) is None:
                issues.append(f"missing_secret: {cal.ha.token_secret}")
            parsed_ha = urllib.parse.urlsplit(cal.ha.base_url)
            if parsed_ha.scheme.lower() != "https":
                issues.append("calendar.ha.base_url must use https")
            if parsed_ha.port == 8123:
                warnings.append(
                    "calendar.ha points directly at port 8123; prefer a scoped policy proxy "
                    "or read-only ICS feed over an unscoped HA long-lived access token"
                )

        # Notification adapter preflight (no secret values echoed).
        ncfg = cfg.notify
        if ncfg.backend == "ha" and ncfg.ha is not None:
            if secrets_store.get(ncfg.ha.token_secret) is None:
                issues.append(f"missing_secret: {ncfg.ha.token_secret}")
            parsed_nha = urllib.parse.urlsplit(ncfg.ha.base_url)
            if parsed_nha.scheme.lower() != "https":
                issues.append("notify.ha.base_url must use https")
            if parsed_nha.port == 8123:
                warnings.append(
                    "notify.ha points directly at port 8123; prefer a scoped policy proxy "
                    "or HA webhook automation over an unscoped HA long-lived access token"
                )
            for field_label, svc_name in (
                ("notify.ha.service", ncfg.ha.service),
                ("notify.ha.dinner_service", ncfg.ha.dinner_service),
            ):
                if svc_name and not (
                    svc_name.startswith(("mobile_app_", "persistent_notification"))
                    or svc_name == "notify"
                ):
                    warnings.append(
                        f"{field_label}={svc_name!r} does not start with 'mobile_app_'; "
                        "verify exact HA notify service name in Developer Tools -> Actions"
                    )
        elif ncfg.backend == "webhook" and ncfg.webhook is not None:
            sec = secrets_store.get(ncfg.webhook.url_secret)
            if sec is None:
                issues.append(f"missing_secret: {ncfg.webhook.url_secret}")
            else:
                issues.extend(
                    _check_secret_url(
                        sec.reveal(),
                        label=f"notify.webhook ({ncfg.webhook.url_secret})",
                        allowed_hosts=ncfg.webhook.allowed_hosts,
                        allow_private_ips=ncfg.webhook.allow_private_ips,
                    )
                )

    ok = len(issues) == 0
    emit_output({"ok": ok, "issues": issues, "warnings": warnings}, as_json=bool(args.json))
    return EXIT_OK if ok else EXIT_CONFIG


def cmd_config_show(args: argparse.Namespace, *, home: Home) -> int:
    cfg, provenance = load_config(home)
    payload: dict[str, object] = {
        "home": str(home.root),
        "household": {
            "id": str(cfg.household.id),
            "timezone": cfg.household.timezone,
            "locale": cfg.household.locale,
            "currency": cfg.household.currency,
        },
        "provider": {"store": str(cfg.provider.store)},
        "enrichers": {"kassal_enabled": cfg.enrichers.kassal.enabled},
        "calendar": {"source": cfg.calendar.source, "window_days": cfg.calendar.window_days},
        "notify": {
            "backend": cfg.notify.backend,
            "link_mode": cfg.notify.link_mode,
            "quiet_hours": cfg.notify.quiet_hours,
            "max_per_day": cfg.notify.max_per_day,
        },
        "mcp": {
            "bind": cfg.mcp.bind,
            "allowed_hosts": list(cfg.mcp.allowed_hosts),
            "allowed_origins": list(cfg.mcp.allowed_origins),
            "profile": cfg.mcp.profile,
        },
        "limits": {
            "enabled": cfg.limits.enabled,
            "halted_reason": cfg.limits.halted_reason,
            "max_cart_amount_minor": (
                cfg.limits.max_cart_amount.amount_minor if cfg.limits.max_cart_amount else None
            ),
            "max_line_quantity": cfg.limits.max_line_quantity,
            "max_mcp_calls_per_minute": cfg.limits.max_mcp_calls_per_minute,
            "max_mcp_mutations_per_minute": cfg.limits.max_mcp_mutations_per_minute,
        },
        "provenance": provenance,
    }
    emit_output(payload, as_json=bool(args.json))
    return EXIT_OK


def _limits_confirmation(args: argparse.Namespace, sub: str) -> tuple[str, str]:
    """Return (typed target, one-line summary) for a mutating limits subcommand."""
    if sub == "enable":
        return "enable", "re-enable cart and order writes"
    if sub == "disable":
        reason = str(getattr(args, "reason", None) or "halted by operator")
        return "disable", f"halt all cart and order writes (reason: {reason})"
    if sub == "set":
        return str(args.value), f"set limits.{args.key} = {args.value}"
    if sub == "clear":
        return str(args.key), f"clear limits.{args.key}"
    path = Path(str(getattr(args, "path", "")))
    return path.name, f"apply suggested limits from {path}"


def cmd_limits(args: argparse.Namespace, *, home: Home) -> int:
    sub = str(args.limits_cmd)
    if sub == "show":
        cfg, _ = load_config(home)
        emit_output(
            {
                "enabled": cfg.limits.enabled,
                "halted_reason": cfg.limits.halted_reason,
                "max_cart_amount_minor": (
                    cfg.limits.max_cart_amount.amount_minor
                    if cfg.limits.max_cart_amount is not None
                    else None
                ),
                "currency": cfg.household.currency,
                "max_line_quantity": cfg.limits.max_line_quantity,
                "max_mcp_calls_per_minute": cfg.limits.max_mcp_calls_per_minute,
                "max_mcp_mutations_per_minute": cfg.limits.max_mcp_mutations_per_minute,
            },
            as_json=bool(args.json),
        )
        return EXIT_OK

    target, summary = _limits_confirmation(args, sub)
    suggested_text: str | None = None
    if sub == "apply-suggested":
        try:
            suggested_text = Path(str(args.path)).read_text(encoding="utf-8")
        except OSError as exc:
            emit_output({"error": str(exc)}, as_json=bool(args.json))
            return EXIT_CONFIG
        summary = f"{summary}\n{suggested_text}"
    require_tty_or_yes(
        yes=bool(args.yes), action=f"skafferi limits {sub}", target=target, summary=summary
    )
    try:
        if sub == "enable":
            update_limits(home.config_toml, enabled=True, halted_reason="")
        elif sub == "disable":
            reason = str(args.reason or "halted by operator")
            update_limits(home.config_toml, enabled=False, halted_reason=reason)
        elif sub == "set":
            key = str(args.key)
            val = str(args.value)
            if key == "max_cart_amount":
                update_limits(home.config_toml, max_cart_amount=val)
            elif key == "max_line_quantity":
                update_limits(home.config_toml, max_line_quantity=int(val))
            elif key == "max_mcp_calls_per_minute":
                update_limits(home.config_toml, max_mcp_calls_per_minute=int(val))
            elif key == "max_mcp_mutations_per_minute":
                update_limits(home.config_toml, max_mcp_mutations_per_minute=int(val))
            else:
                emit_output({"error": f"Unknown limits key: {key}"}, as_json=bool(args.json))
                return EXIT_ERROR
        elif sub == "clear":
            key = str(args.key)
            if key != "max_cart_amount":
                emit_output(
                    {"error": "Only max_cart_amount may be cleared"}, as_json=bool(args.json)
                )
                return EXIT_ERROR
            update_limits(home.config_toml, clear_max_cart_amount=True)
        elif sub == "apply-suggested":
            apply_suggested_limits(home.config_toml, Path(str(args.path)), text=suggested_text)
    except ConfigReadOnlyError as exc:
        emit_output({"error": str(exc)}, as_json=bool(args.json))
        return EXIT_CONFIG

    emit_output({"ok": True, "action": f"limits.{sub}"}, as_json=bool(args.json))
    return EXIT_OK


def cmd_token(args: argparse.Namespace, *, home: Home, clock: Clock) -> int:
    sub = str(args.token_cmd)
    cfg, _ = load_config(home)
    mode: Literal["rw", "ro"] = "ro" if sub == "list" else "rw"
    db = open_database(home, mode=mode, clock=clock)
    try:
        if sub == "list":
            rows = list_api_tokens(db, cfg.household.id)
            emit_output(
                {
                    "tokens": [
                        {
                            "token_id": r.token_id,
                            "label": r.label,
                            "scope": r.scope,
                            "created_at": format_utc(r.created_at),
                            "expires_at": format_utc(r.expires_at),
                            "last_used_at": format_utc(r.last_used_at) if r.last_used_at else None,
                            "revoked_at": format_utc(r.revoked_at) if r.revoked_at else None,
                        }
                        for r in rows
                    ]
                },
                as_json=bool(args.json),
            )
            return EXIT_OK

        if sub == "create":
            raw_scope = str(args.scope)
            scope = _VALID_SCOPES.get(raw_scope)
            if scope is None:
                emit_output({"error": f"Unknown scope: {raw_scope}"}, as_json=bool(args.json))
                return EXIT_ERROR
            ttl_days = int(args.ttl_days or cfg.mcp.token_ttl_days)
            now = clock.now()
            rec, raw_token = create_api_token(
                db,
                household_id=cfg.household.id,
                label=str(args.label),
                scope=scope,
                ttl_days=ttl_days,
                now=now,
            )
            out_file = getattr(args, "out_file", None)
            if out_file:
                out_path = Path(str(out_file))
                _write_private_token_file(out_path, raw_token)
                emit_output(
                    {
                        "token_id": rec.token_id,
                        "scope": rec.scope,
                        "written_to": str(out_path),
                    },
                    as_json=bool(args.json),
                )
            else:
                emit_output(
                    {
                        "token_id": rec.token_id,
                        "scope": rec.scope,
                        "token": raw_token,
                        "expires_at": format_utc(rec.expires_at),
                    },
                    as_json=bool(args.json),
                )
            return EXIT_OK

        if sub == "revoke":
            revoked = revoke_api_token(
                db,
                household_id=cfg.household.id,
                token_id=str(args.token_id),
                now=clock.now(),
            )
            emit_output(
                {"token_id": str(args.token_id), "revoked": revoked},
                as_json=bool(args.json),
            )
            return EXIT_OK if revoked else EXIT_ERROR
    finally:
        db.close()
    return EXIT_ERROR


def cmd_auth_set(args: argparse.Namespace, *, home: Home) -> int:
    name = str(args.secret_name)
    if sys.stdin.isatty():
        value = getpass.getpass(f"Enter secret for {name}: ")
    else:
        value = sys.stdin.readline().rstrip("\r\n")
    if not value:
        emit_output({"error": "Secret value must be non-empty"}, as_json=bool(args.json))
        return EXIT_ERROR
    dest = write_secret_file(home, name, value)
    emit_output({"secret": name, "path": str(dest), "saved": True}, as_json=bool(args.json))
    return EXIT_OK


async def cmd_auth_test(
    args: argparse.Namespace,
    *,
    home: Home,
    runners: CliRunners,
) -> int:
    target = str(getattr(args, "provider", None) or "")
    with runners.open_services(home, "rw") as services:
        handle = services.enricher if target == "kassal" else services.provider
        if handle is None:
            emit_output(
                {"ok": False, "error": f"Provider {target or 'primary'!r} is not configured"},
                as_json=bool(args.json),
            )
            return EXIT_ERROR
        ok = await handle.verify_auth()
        if ok:
            clear_provider_halt(
                services.db,
                household_id=services.guards.household_id,
                store_key=handle.descriptor.store_key,
                phase=PollingPhase.PLANNING_OPEN,
                now=services.clock.now(),
            )
        emit_output(
            {
                "provider": str(handle.descriptor.store_key),
                "authenticated": ok,
            },
            as_json=bool(args.json),
        )
        return EXIT_OK if ok else EXIT_ERROR


async def cmd_auth_probe(
    args: argparse.Namespace,
    *,
    home: Home,
    runners: CliRunners,
) -> int:
    with runners.open_services(home, "rw") as services:
        if services.provider is None:
            emit_output({"ok": False, "error": "No primary provider"}, as_json=bool(args.json))
            return EXIT_ERROR
        now = services.clock.now()
        results = (
            await services.provider.dinner_pages.probe_capabilities()
            if services.provider.dinner_pages is not None
            else ()
        )
        for probe in results:
            save_capability_probe(
                services.db,
                household_id=services.guards.household_id,
                store_key=services.provider.descriptor.store_key,
                capability=probe.capability,
                ok=probe.ok,
                detail={"detail": probe.detail},
                checked_at=now,
            )
        emit_output(
            {
                "provider": str(services.provider.descriptor.store_key),
                "probes": [
                    {"capability": p.capability, "ok": p.ok, "detail": p.detail} for p in results
                ],
            },
            as_json=bool(args.json),
        )
        return EXIT_OK


def cmd_export(args: argparse.Namespace, *, home: Home, clock: Clock) -> int:
    dest = Path(str(args.to))
    force = bool(getattr(args, "force", False))
    db = open_database(home, mode="ro", clock=clock, allow_decommissioned=True)
    try:
        src_state = db.read_instance_state()
        out_path, fresh_instance_id = db.export_to(dest, clock, overwrite=force)
    finally:
        db.close()
    source_decommissioned = src_state.state == "decommissioned"
    payload: dict[str, object] = {
        "exported_to": str(out_path),
        "instance_id": fresh_instance_id,
        "state": "active",
        "source_decommissioned": source_decommissioned,
    }
    if source_decommissioned:
        warning = (
            "WARNING: Exported from a decommissioned installation; verify destination "
            "configuration and activation before starting `skafferi serve`."
        )
        payload["warning"] = warning
        if not args.json:
            print(warning, file=sys.stderr)
    emit_output(payload, as_json=bool(args.json))
    return EXIT_OK


def cmd_decommission(
    args: argparse.Namespace,
    *,
    home: Home,
    clock: Clock,
    runners: CliRunners,
) -> int:
    sub = getattr(args, "decommission_cmd", None)
    if sub == "status":
        marker = read_decommission_file(home)
        db_state = None
        if home.db_path.exists():
            db = open_database(home, mode="ro", clock=clock, allow_decommissioned=True)
            try:
                st = db.read_instance_state()
                db_state = {
                    "instance_id": st.instance_id,
                    "state": st.state,
                    "decommissioned_at": st.decommissioned_at,
                    "moved_to_hint": st.moved_to_hint,
                }
            finally:
                db.close()
        emit_output(
            {
                "file_decommissioned": marker is not None,
                "file_marker": (
                    {
                        "instance_id": marker.instance_id,
                        "decommissioned_at": marker.decommissioned_at,
                        "moved_to_hint": marker.moved_to_hint,
                    }
                    if marker is not None
                    else None
                ),
                "db_state": db_state,
            },
            as_json=bool(args.json),
        )
        return EXIT_OK

    moved_to = str(getattr(args, "moved_to", "") or "").strip()
    if not moved_to:
        emit_output({"error": "--moved-to is required"}, as_json=bool(args.json))
        return EXIT_ERROR
    try:
        lease_cm = runners.acquire_serve_lease(home)
        with lease_cm, _acquire_turn_lock_nonblocking(home):
            db = open_database(home, mode="rw", clock=clock)
            try:
                st = db.decommission(moved_to, clock)
            finally:
                db.close()
            write_decommission_file(
                home,
                DecommissionMarker(
                    instance_id=st.instance_id,
                    decommissioned_at=st.decommissioned_at or format_utc(clock.now()),
                    moved_to_hint=moved_to,
                ),
            )
    except RuntimeError as exc:
        emit_output({"error": str(exc)}, as_json=bool(args.json))
        return EXIT_TEMPFAIL
    emit_output(
        {
            "decommissioned": True,
            "instance_id": st.instance_id,
            "moved_to_hint": moved_to,
        },
        as_json=bool(args.json),
    )
    return EXIT_OK


def cmd_reactivate(
    args: argparse.Namespace,
    *,
    home: Home,
    clock: Clock,
    runners: CliRunners,
) -> int:
    expected_id = str(args.instance_id).strip()
    if not expected_id:
        emit_output({"error": "--instance-id is required"}, as_json=bool(args.json))
        return EXIT_ERROR
    try:
        lease_cm = runners.acquire_serve_lease(home)
        with lease_cm, _acquire_turn_lock_nonblocking(home):
            db: Database = open_database(home, mode="rw", clock=clock, allow_decommissioned=True)
            try:
                cur_state = db.read_instance_state()
                if cur_state.state == "active" and cur_state.instance_id == expected_id:
                    # Recover from file-only DECOMMISSIONED marker when DB is still active.
                    st = cur_state
                else:
                    new_id = f"inst_{uuid.uuid4().hex[:16]}"
                    st = db.reactivate(expected_id, new_id, clock)
            finally:
                db.close()
            clear_decommission_file(home)
    except RuntimeError as exc:
        emit_output({"error": str(exc)}, as_json=bool(args.json))
        return EXIT_TEMPFAIL

    emit_output(
        {
            "reactivated": True,
            "instance_id": st.instance_id,
            "state": st.state,
        },
        as_json=bool(args.json),
    )
    return EXIT_OK


async def cmd_healthcheck(
    args: argparse.Namespace,
    *,
    home: Home,
    clock: Clock,
    runners: CliRunners,
) -> int:
    cfg, _ = load_config(home)
    lease_held = runners.is_serve_busy(home)
    db_ok = False
    try:
        db = open_database(home, mode="ro", clock=clock, allow_decommissioned=True)
        try:
            db.read_instance_state()
            db_ok = True
        finally:
            db.close()
    except Exception:
        db_ok = False

    probe_host, port, url = _parse_healthcheck_target(cfg.mcp.bind)
    http_ok = False
    http_status = None
    health_payload: dict[str, object] = {}

    policy = TransportPolicy(
        budget_key="healthcheck:loopback",
        allowed_hosts=frozenset({probe_host}),
        allowed_origins=frozenset({("http", probe_host, port)}),
        allow_loopback_http=True,
        allow_private_ips=True,
        allow_unauthorized_retry=False,
        honor_etag=False,
        use_cookies=False,
        max_get_redirects=0,
        timeout_seconds=3.0,
        quota=BudgetQuota(per_minute=60, per_hour=600, per_day=3000),
    )
    try:
        async with TransportClient(policy, clock=clock) as client:
            resp = await client.request("GET", url, lane="interactive")
            http_status = resp.status_code
            if resp.status_code == 200:
                parsed = json.loads(resp.body.decode("utf-8"))
                if isinstance(parsed, dict):
                    health_payload = parsed
                    http_ok = parsed.get("status") in ("ok", "degraded", "decommissioned")
    except Exception as exc:
        health_payload = {"error": str(exc)}

    overall = lease_held and db_ok and http_ok
    emit_output(
        {
            "ok": overall,
            "lease_held": lease_held,
            "db_ok": db_ok,
            "http_ok": http_ok,
            "http_status": http_status,
            "health": health_payload,
        },
        as_json=bool(args.json),
    )
    return EXIT_OK if overall else EXIT_ERROR
