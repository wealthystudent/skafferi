# SPDX-License-Identifier: Apache-2.0

"""Composition root wiring config, store, providers, calendar, notify, MCP, runtime, and CLI."""

import asyncio
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Literal
from zoneinfo import ZoneInfo

from skafferi.calendar import (
    CalDavCalendarSource,
    CalendarSource,
    HaCalendarSource,
    IcsCalendarSource,
    NullCalendarSource,
    build_caldav_transport_policy,
    build_ha_calendar_transport_policy,
    build_ics_transport_policy,
)
from skafferi.cli import EXIT_TEMPFAIL, CliRunners, run_cli
from skafferi.clock import Clock, SystemClock, format_utc
from skafferi.config import ConfigError, is_file_decommissioned, load_config, read_decommission_file
from skafferi.config.home import Home
from skafferi.config.model import AppConfig
from skafferi.config.secrets import SecretStore
from skafferi.identity.ids import StoreKind
from skafferi.mcp import (
    ALL_SCOPES,
    McpRuntime,
    McpScope,
    build_mcp_http_app,
    build_tombstone_app,
    run_mcp_remote,
    run_mcp_stdio,
)
from skafferi.notify import (
    HaRestNotifier,
    Notifier,
    NullNotifier,
    WebhookNotifier,
    build_ha_notify_transport_policy,
    build_webhook_transport_policy,
)
from skafferi.providers.context import ProviderContext, ProviderHandle
from skafferi.providers.registry import available as available_providers
from skafferi.providers.registry import load as load_provider_factory
from skafferi.runtime import (
    ServeLease,
    ServeLeaseBusyError,
    is_installation_decommissioned,
    is_serve_lease_held,
    run_job_once,
    serve_runtime,
)
from skafferi.services import (
    ServiceContainer,
    attach_durable_transport_guards,
    build_services,
    make_capability_probe_gate,
)
from skafferi.store.budgets import SqliteBudgetLedger
from skafferi.store.db import Database, DecommissionedError, open_database
from skafferi.store.sql import SQL_HOUSEHOLD_UPSERT, SQL_STORE_UPSERT
from skafferi.transport import BudgetQuota, TransportClient, TransportPolicy

_PROFILE_TO_SCOPE: dict[str, McpScope] = {
    "read": "mcp_read",
    "default": "mcp_default",
    "plan": "mcp_plan",
    "retro": "mcp_retro",
    "chat": "mcp_chat",
    "full": "mcp_full",
    "mcp_read": "mcp_read",
    "mcp_default": "mcp_default",
    "mcp_plan": "mcp_plan",
    "mcp_retro": "mcp_retro",
    "mcp_chat": "mcp_chat",
    "mcp_full": "mcp_full",
}


def _seed_store_and_household(
    db: Database,
    *,
    config: AppConfig,
    provider: ProviderHandle | None,
    clock: Clock,
) -> None:
    if db.mode != "rw":
        return
    now_iso = format_utc(clock.now())
    desc = provider.descriptor if provider is not None else None
    with db.transaction() as conn:
        conn.execute(
            SQL_STORE_UPSERT,
            (
                str(config.provider.store),
                desc.kind.value if desc is not None else StoreKind.CART_STORE.value,
                desc.display_name if desc is not None else str(config.provider.store).title(),
                config.household.currency,
                now_iso,
            ),
        )
        conn.execute(
            SQL_HOUSEHOLD_UPSERT,
            (
                str(config.household.id),
                str(config.household.id),
                config.household.timezone,
                config.household.locale,
                config.household.currency,
                None,
                None,
                now_iso,
                now_iso,
            ),
        )


def _quota_for(config: AppConfig, budget_key: str, default: BudgetQuota) -> BudgetQuota:
    override = config.transport.budgets.get(budget_key)
    if override is None:
        return default
    return BudgetQuota(
        per_minute=override.per_minute,
        per_hour=override.per_hour,
        per_day=override.per_day,
    )


def _build_primary_provider(
    *,
    home: Home,
    config: AppConfig,
    db: Database,
    clock: Clock,
    tz: ZoneInfo,
    secrets: SecretStore,
) -> ProviderHandle | None:
    store_name = str(config.provider.store)
    if store_name not in available_providers():
        return None
    factory = load_provider_factory(store_name, allow_fixture=(store_name == "fixture"))
    desc = factory.descriptor
    budget_key = f"provider:{store_name}"
    allowed_hosts = desc.link_hosts | desc.image_hosts
    is_cart_store = desc.kind is StoreKind.CART_STORE
    policy = TransportPolicy(
        budget_key=budget_key,
        allowed_hosts=allowed_hosts,
        allowed_mutations=desc.allowed_mutations,
        forbidden_paths=desc.forbidden_paths,
        quota=_quota_for(
            config, budget_key, BudgetQuota(per_minute=30, per_hour=300, per_day=1500)
        ),
        contact=config.transport.contact,
        honor_etag=True,
        use_cookies=is_cart_store,
        cookie_hosts=desc.link_hosts if is_cart_store else frozenset(),
        allow_unauthorized_retry=is_cart_store,
    )
    ledger = SqliteBudgetLedger(db) if db.mode == "rw" else None
    transport = TransportClient(policy, clock, ledger)
    if db.mode == "rw":
        attach_durable_transport_guards(
            db,
            transport,
            household_id=config.household.id,
            store_key=desc.store_key,
        )
    allowed_secrets = (
        (config.provider.oda.email_secret, config.provider.oda.password_secret)
        if store_name == "oda"
        else ()
    )
    provider_config: dict[str, object] = {
        "capability_probe_gate": make_capability_probe_gate(
            db, household_id=config.household.id, store_key=desc.store_key
        ),
    }
    if store_name == "fixture":
        provider_config["fixture_cart_state_path"] = home.root / "fixture_cart.json"
    ctx = ProviderContext(
        store_key=desc.store_key,
        transport=transport,
        clock=clock,
        timezone=tz,
        secrets=secrets.scoped(allowed_secrets),
        config=provider_config,
        household_currency=config.household.currency,
    )
    return factory(ctx)


def _build_optional_kassal_enricher(
    *,
    config: AppConfig,
    db: Database,
    clock: Clock,
    tz: ZoneInfo,
    secrets: SecretStore,
) -> ProviderHandle | None:
    """Strictly optional Kassal enricher: returns None if disabled, absent, or unconfigured."""
    if not config.enrichers.kassal.enabled:
        return None
    if "kassal" not in available_providers():
        return None
    secret_name = config.enrichers.kassal.api_key_secret
    if secrets.get(secret_name) is None:
        return None

    factory = load_provider_factory("kassal", allow_fixture=False)
    desc = factory.descriptor
    budget_key = "enricher:kassal"
    policy = TransportPolicy(
        budget_key=budget_key,
        allowed_hosts=frozenset({"kassal.app"}),
        quota=_quota_for(config, budget_key, BudgetQuota(per_minute=20, per_hour=120, per_day=500)),
        contact=config.transport.contact,
        honor_etag=True,
        use_cookies=False,
        allow_unauthorized_retry=False,
    )
    ledger = SqliteBudgetLedger(db) if db.mode == "rw" else None
    transport = TransportClient(policy, clock, ledger)
    if db.mode == "rw":
        attach_durable_transport_guards(
            db,
            transport,
            household_id=config.household.id,
            store_key=desc.store_key,
        )
    ctx = ProviderContext(
        store_key=desc.store_key,
        transport=transport,
        clock=clock,
        timezone=tz,
        secrets=secrets.scoped((secret_name,)),
        config={"budget_lane": "background"},
        household_currency=config.household.currency,
    )
    return factory(ctx)


def _build_calendar_source(
    *,
    config: AppConfig,
    db: Database,
    clock: Clock,
    tz: ZoneInfo,
    secrets: SecretStore,
) -> CalendarSource:
    cal = config.calendar
    ledger = SqliteBudgetLedger(db) if db.mode == "rw" else None
    hh_id = config.household.id

    if cal.source == "ics" and cal.ics is not None:
        url_sec = secrets.get(cal.ics.url_secret)
        if url_sec is None:
            raise ConfigError(
                f"calendar.source = 'ics' requires secret {cal.ics.url_secret!r}; "
                f"run `skafferi auth set {cal.ics.url_secret}`"
            )
        policy = build_ics_transport_policy(
            household_id=str(hh_id),
            allowed_hosts=cal.ics.allowed_hosts,
            ics_url=url_sec.reveal(),
            contact=config.transport.contact,
            allow_private_ips=cal.ics.allow_private_ips,
        )
        return IcsCalendarSource(
            slug=cal.slug,
            url=url_sec.reveal(),
            transport=TransportClient(policy, clock, ledger),
            clock=clock,
            timezone=tz,
        )
    if cal.source == "caldav" and cal.caldav is not None:
        pwd_sec = secrets.get(cal.caldav.password_secret)
        if pwd_sec is None:
            raise ConfigError(
                f"calendar.source = 'caldav' requires secret {cal.caldav.password_secret!r}; "
                f"run `skafferi auth set {cal.caldav.password_secret}`"
            )
        policy = build_caldav_transport_policy(
            household_id=str(hh_id),
            collection_url=cal.caldav.url,
            contact=config.transport.contact,
        )
        return CalDavCalendarSource(
            slug=cal.slug,
            url=cal.caldav.url,
            username=cal.caldav.username,
            password=pwd_sec.reveal(),
            transport=TransportClient(policy, clock, ledger),
            clock=clock,
            timezone=tz,
        )
    if cal.source == "ha" and cal.ha is not None:
        tok_sec = secrets.get(cal.ha.token_secret)
        if tok_sec is None:
            raise ConfigError(
                f"calendar.source = 'ha' requires secret {cal.ha.token_secret!r}; "
                f"run `skafferi auth set {cal.ha.token_secret}`"
            )
        policy = build_ha_calendar_transport_policy(
            household_id=str(hh_id),
            base_url=cal.ha.base_url,
            entity_id=cal.ha.entity_id,
            contact=config.transport.contact,
        )
        return HaCalendarSource(
            base_url=cal.ha.base_url,
            entity_id=cal.ha.entity_id,
            token=tok_sec.reveal(),
            transport=TransportClient(policy, clock, ledger),
            clock=clock,
            timezone=tz,
        )
    return NullCalendarSource(clock)


def _build_notifier(
    *,
    config: AppConfig,
    db: Database,
    clock: Clock,
    secrets: SecretStore,
) -> Notifier:
    ncfg = config.notify
    ledger = SqliteBudgetLedger(db) if db.mode == "rw" else None
    hh_id = config.household.id

    if ncfg.backend == "ha" and ncfg.ha is not None:
        tok_sec = secrets.get(ncfg.ha.token_secret)
        if tok_sec is None:
            raise ConfigError(
                f"notify.backend = 'ha' requires secret {ncfg.ha.token_secret!r}; "
                f"run `skafferi auth set {ncfg.ha.token_secret}`"
            )
        services_list = tuple(s for s in (ncfg.ha.service, ncfg.ha.dinner_service) if s)
        policy = build_ha_notify_transport_policy(
            household_id=str(hh_id),
            base_url=ncfg.ha.base_url,
            services=services_list,
            contact=config.transport.contact,
        )
        return HaRestNotifier(
            base_url=ncfg.ha.base_url,
            service=ncfg.ha.service,
            token=tok_sec.reveal(),
            dinner_service=ncfg.ha.dinner_service,
            transport=TransportClient(policy, clock, ledger),
        )
    if ncfg.backend == "webhook" and ncfg.webhook is not None:
        url_sec = secrets.get(ncfg.webhook.url_secret)
        if url_sec is None:
            raise ConfigError(
                f"notify.backend = 'webhook' requires secret {ncfg.webhook.url_secret!r}; "
                f"run `skafferi auth set {ncfg.webhook.url_secret}`"
            )
        policy = build_webhook_transport_policy(
            household_id=str(hh_id),
            webhook_url=url_sec.reveal(),
            allowed_hosts=ncfg.webhook.allowed_hosts,
            contact=config.transport.contact,
            allow_private_ips=ncfg.webhook.allow_private_ips,
        )
        return WebhookNotifier(
            url=url_sec.reveal(),
            fmt=ncfg.webhook.format,
            supports_replace=ncfg.webhook.supports_replace,
            transport=TransportClient(policy, clock, ledger),
        )
    return NullNotifier()


@contextmanager
def open_services(
    home: Home,
    mode: Literal["rw", "ro"] = "rw",
    *,
    clock: Clock | None = None,
) -> Iterator[ServiceContainer]:
    """Open config, database, adapters, and unified ServiceContainer, closing cleanly on exit."""
    eff_clock = clock or SystemClock()
    config, _prov = load_config(home)
    tz = ZoneInfo(config.household.timezone)
    secrets = SecretStore(home)
    db = open_database(home, mode=mode, clock=eff_clock)
    services: ServiceContainer | None = None
    try:
        provider = _build_primary_provider(
            home=home, config=config, db=db, clock=eff_clock, tz=tz, secrets=secrets
        )
        enricher = _build_optional_kassal_enricher(
            config=config, db=db, clock=eff_clock, tz=tz, secrets=secrets
        )
        _seed_store_and_household(db, config=config, provider=provider, clock=eff_clock)
        calendar = _build_calendar_source(
            config=config, db=db, clock=eff_clock, tz=tz, secrets=secrets
        )
        notifier = _build_notifier(config=config, db=db, clock=eff_clock, secrets=secrets)
        services = build_services(
            config=config,
            db=db,
            clock=eff_clock,
            provider=provider,
            enricher=enricher,
            calendar=calendar,
            notifier=notifier,
        )
        yield services
    finally:
        if services is not None:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                asyncio.run(services.aclose())
        db.close()


async def _run_serve(home: Home, *, clock: Clock) -> int:
    config, _ = load_config(home)
    decommissioned_flag = [is_file_decommissioned(home)]
    moved_hint: str | None = None
    if decommissioned_flag[0]:
        marker = read_decommission_file(home)
        moved_hint = marker.moved_to_hint if marker is not None else None

    if decommissioned_flag[0]:
        tombstone = build_tombstone_app(
            allowed_hosts=config.mcp.allowed_hosts,
            allowed_origins=config.mcp.allowed_origins,
            moved_to_hint=moved_hint,
        )
        try:
            return await serve_runtime(
                home=home,
                config=config,
                asgi_app=tombstone,
                services=None,
                decommissioned=True,
            )
        except ServeLeaseBusyError:
            return EXIT_TEMPFAIL

    try:
        with (
            open_services(home, "rw", clock=clock) as services,
            open_services(home, "ro", clock=clock) as ro_services,
        ):
            runtime = McpRuntime(services)
            read_runtime = McpRuntime(ro_services)
            app = build_mcp_http_app(
                runtime,
                read_runtime=read_runtime,
                allowed_hosts=config.mcp.allowed_hosts,
                allowed_origins=config.mcp.allowed_origins,
                is_decommissioned=lambda: (
                    decommissioned_flag[0] or is_installation_decommissioned(services)
                ),
            )

            def _reload_both() -> None:
                runtime.reload_prompts()
                read_runtime.reload_prompts()

            try:
                return await serve_runtime(
                    home=home,
                    config=config,
                    asgi_app=app,
                    services=services,
                    drain_hook=lambda t: runtime.drain(timeout_s=t),
                    reload_hook=_reload_both,
                    on_decommissioned=lambda: decommissioned_flag.__setitem__(0, True),
                    decommissioned=False,
                )
            finally:
                await ro_services.aclose()
                await services.aclose()
    except DecommissionedError as exc:
        tombstone = build_tombstone_app(
            allowed_hosts=config.mcp.allowed_hosts,
            allowed_origins=config.mcp.allowed_origins,
            moved_to_hint=str(exc),
        )
        try:
            return await serve_runtime(
                home=home,
                config=config,
                asgi_app=tombstone,
                services=None,
                decommissioned=True,
            )
        except ServeLeaseBusyError:
            return EXIT_TEMPFAIL
    except ServeLeaseBusyError:
        return EXIT_TEMPFAIL


async def _run_mcp_stdio(home: Home, raw_scope: str, *, clock: Clock) -> int:
    scope = _PROFILE_TO_SCOPE.get(raw_scope)
    if scope is None or scope not in ALL_SCOPES:
        raise ValueError(f"Unknown MCP scope: {raw_scope}")
    mode: Literal["rw", "ro"] = "ro" if scope == "mcp_read" else "rw"
    with open_services(home, mode, clock=clock) as services:
        try:
            await run_mcp_stdio(services, scope=scope)
        finally:
            await services.aclose()
    return 0


def build_cli_runners(*, clock: Clock | None = None) -> CliRunners:
    """Construct CliRunners binding skafferi.cli to skafferi.mcp and skafferi.runtime."""
    eff_clock = clock or SystemClock()

    @contextmanager
    def _lease(home: Home) -> Iterator[None]:
        with ServeLease(home):
            yield

    return CliRunners(
        open_services=lambda home, mode: open_services(home, mode, clock=eff_clock),
        run_job=lambda svc, job, dry: run_job_once(svc, job, dry_run=dry),
        run_serve=lambda home: _run_serve(home, clock=eff_clock),
        run_mcp_stdio=lambda home, scope: _run_mcp_stdio(home, scope, clock=eff_clock),
        run_mcp_remote=lambda url, tok: run_mcp_remote(url=url, token_file=tok, clock=eff_clock),
        is_serve_busy=is_serve_lease_held,
        acquire_serve_lease=_lease,
    )


def main(argv: Sequence[str] | None = None, *, clock: Clock | None = None) -> int:
    """CLI entry point (`skafferi = skafferi.app:main`)."""
    eff_clock = clock or SystemClock()
    runners = build_cli_runners(clock=eff_clock)
    return run_cli(argv, runners=runners, clock=eff_clock)


__all__ = ["build_cli_runners", "main", "open_services"]
