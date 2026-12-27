# SPDX-License-Identifier: Apache-2.0

"""ServiceContainer facade assembling all application services over one Database and Clock."""

from dataclasses import dataclass
from zoneinfo import ZoneInfo

from skafferi.calendar.models import CalendarSource
from skafferi.clock import Clock
from skafferi.config.home import Home
from skafferi.config.model import AppConfig, LiveLimitsReader
from skafferi.locale import Locale, get_locale
from skafferi.notify.models import Notifier
from skafferi.providers.context import ProviderHandle
from skafferi.services.cart import CartService
from skafferi.services.guards import ServiceGuards
from skafferi.services.inventory import InventoryService
from skafferi.services.meals import MealsService
from skafferi.services.notify_gate import NotifyGate
from skafferi.services.presence import PresenceService
from skafferi.services.recipes import RecipeService
from skafferi.services.retro import RetroService
from skafferi.store.db import Database


@dataclass(frozen=True, slots=True)
class ServiceContainer:
    """Unified application service bundle for skafferi.mcp, skafferi.cli, and skafferi.runtime."""

    config: AppConfig
    home: Home
    db: Database
    clock: Clock
    timezone: ZoneInfo
    locale: Locale
    provider: ProviderHandle | None
    enricher: ProviderHandle | None
    calendar: CalendarSource
    notifier: Notifier
    guards: ServiceGuards
    notify_gate: NotifyGate
    presence: PresenceService
    inventory: InventoryService
    meals: MealsService
    recipes: RecipeService
    cart: CartService
    retro: RetroService

    async def aclose(self) -> None:
        if self.provider is not None:
            await self.provider.aclose()
        if self.enricher is not None:
            await self.enricher.aclose()
        await self.calendar.aclose()
        await self.notifier.aclose()


def build_services(
    *,
    config: AppConfig,
    db: Database,
    clock: Clock,
    provider: ProviderHandle | None,
    enricher: ProviderHandle | None,
    calendar: CalendarSource,
    notifier: Notifier,
) -> ServiceContainer:
    """Assemble the unified Phase 5 service layer."""
    tz = ZoneInfo(config.household.timezone)
    loc = get_locale(config.household.locale, tz=tz)
    limits_reader = LiveLimitsReader(config.home.config_toml)
    guards = ServiceGuards(
        home=config.home,
        db=db,
        clock=clock,
        limits_reader=limits_reader,
        household_id=config.household.id,
        timezone=tz,
    )
    notify_gate = NotifyGate(
        db=db,
        household_id=config.household.id,
        config=config.notify,
        notifier=notifier,
        timezone=tz,
        provider_link_hosts=provider.link_hosts if provider is not None else frozenset(),
    )
    presence = PresenceService(
        db=db,
        guards=guards,
        calendar=calendar,
        calendar_config=config.calendar,
    )
    inventory = InventoryService(
        db=db,
        guards=guards,
        store_key=config.provider.store,
        currency=config.household.currency,
        calendar_config=config.calendar,
        enricher=enricher,
        enricher_enabled=config.enrichers.kassal.enabled,
    )
    recipes = RecipeService(db=db, guards=guards, store_key=config.provider.store)
    meals = MealsService(
        db=db,
        guards=guards,
        store_key=config.provider.store,
        provider=provider,
        recipes=recipes,
    )
    cart = CartService(
        db=db,
        guards=guards,
        store_key=config.provider.store,
        currency=config.household.currency,
        locale_code=config.household.locale,
        consumption_model=config.consumption.model,
        provider=provider,
    )
    retro = RetroService(
        db=db,
        guards=guards,
        store_key=config.provider.store,
        currency=config.household.currency,
    )
    return ServiceContainer(
        config=config,
        home=config.home,
        db=db,
        clock=clock,
        timezone=tz,
        locale=loc,
        provider=provider,
        enricher=enricher,
        calendar=calendar,
        notifier=notifier,
        guards=guards,
        notify_gate=notify_gate,
        presence=presence,
        inventory=inventory,
        meals=meals,
        recipes=recipes,
        cart=cart,
        retro=retro,
    )
