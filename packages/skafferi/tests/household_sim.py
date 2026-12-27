# SPDX-License-Identifier: Apache-2.0

"""Synthetic household driven through the real services with a controllable clock."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from skafferi.app import open_services
from skafferi.clock import FixedClock
from skafferi.config.home import Home
from skafferi.config.write import update_limits, write_starter_config
from skafferi.identity import PrincipalAuthority
from skafferi.identity.money import Money
from skafferi.identity.purchases import PurchaseStatus
from skafferi.providers.models import (
    CartLineTarget,
    ProviderCart,
    ProviderPurchaseDetail,
    ProviderPurchaseLine,
    ProviderPurchaseRemoval,
)
from skafferi.runtime.scheduler import run_job_once
from skafferi.services import ServiceContainer
from skafferi.services.ingestion import seed_fixture_demo, upsert_provider_purchase
from skafferi.store.domain_repo import upsert_household_member

OSLO = ZoneInfo("Europe/Oslo")
MONDAY = date(2027, 1, 4)


@dataclass
class HouseholdSim:
    services: ServiceContainer
    clock: FixedClock
    orders: list[tuple[date, dict[str, int]]] = field(default_factory=list)
    ordered_at: dict[str, datetime] = field(default_factory=dict)

    @property
    def today(self) -> date:
        return self.clock.now().astimezone(OSLO).date()

    def goto(self, day: date, hour: int = 10, minute: int = 0) -> None:
        target = datetime.combine(day, time(hour, minute), tzinfo=OSLO).astimezone(UTC)
        delta = (target - self.clock.now()).total_seconds()
        if delta < 0:
            raise ValueError(f"cannot move the clock back to {target}")
        self.clock.advance(delta)

    async def recipe_ids(self, limit: int = 12) -> list[str]:
        found = await self.services.meals.search_recipes(query="", limit=limit, include_store=False)
        return [str(r["recipe_id"]) for r in found]

    async def plan(self, anchor: date, days: list[date], *, person: bool = False) -> None:
        recipes = await self.recipe_ids()
        await self.services.meals.plan_dinners(
            cycle_anchor_on=anchor,
            selections=[
                {"plan_date": d.isoformat(), "recipe_id": recipes[d.toordinal() % len(recipes)]}
                for d in days
            ],
            person_chose=person,
            actor="mcp",
        )

    async def away(self, start: date, end: date, kind: str = "away") -> None:
        await self.services.presence.set_absence(
            start_on=start,
            end_on=end,
            kind=kind,  # type: ignore[arg-type]
        )

    async def build(self, **kwargs: object) -> dict[str, object]:
        kwargs.setdefault("dry_run", False)
        return await self.services.cart.build_proposal(actor="mcp", **kwargs)  # type: ignore[arg-type]

    async def build_and_sync(
        self, authority: PrincipalAuthority = "local_cli", **kwargs: object
    ) -> tuple[dict[str, object], dict[str, object]]:
        proposal = await self.build(**kwargs)
        synced = await self.services.cart.sync_proposal(
            proposal_id=int(str(proposal["proposal_id"])),
            authority=authority,
            dry_run=False,
            actor="cli" if authority == "local_cli" else "mcp",
        )
        return proposal, synced

    async def cart(self) -> ProviderCart:
        assert self.services.provider is not None
        assert self.services.provider.cart is not None
        return await self.services.provider.cart.read_cart()

    async def cart_quantities(self) -> dict[str, int]:
        return {ln.ref: ln.quantity_milli for ln in (await self.cart()).lines}

    async def set_in_store(self, ref: str, quantity_milli: int) -> None:
        """Change the cart in the store app, outside the agent."""
        assert self.services.provider is not None
        assert self.services.provider.cart is not None
        await self.services.provider.cart.set_lines(
            [CartLineTarget(ref=ref, target_quantity_milli=quantity_milli)]
        )

    async def empty_cart(self) -> None:
        assert self.services.provider is not None
        assert self.services.provider.cart is not None
        cart = await self.cart()
        targets = [
            CartLineTarget(
                ref=ln.ref,
                target_quantity_milli=0,
                from_recipe_ref=ln.from_recipe_ref,
                from_list_ref=ln.from_list_ref,
            )
            for group in cart.groups
            for ln in group.lines
        ]
        targets += [CartLineTarget(ref=ln.ref, target_quantity_milli=0) for ln in cart.lines]
        await self.services.provider.cart.set_lines(targets)

    async def record_order(
        self,
        delivery: date,
        lines: dict[str, int],
        *,
        status: PurchaseStatus = PurchaseStatus.DELIVERED,
        settled: bool = False,
        external_ref: str | None = None,
        left_out: tuple[str, ...] = (),
    ) -> int:
        """Ingest one order the way polling does; pass `external_ref` to update an earlier one."""
        provider = self.services.provider
        assert provider is not None
        assert provider.catalog is not None
        at = datetime.combine(delivery, time(8, 0), tzinfo=OSLO).astimezone(UTC)
        out: list[ProviderPurchaseLine] = []
        for ref, qty in sorted(lines.items()):
            product = await provider.catalog.get_product(ref)
            assert product is not None
            assert product.unit_price is not None
            out.append(
                ProviderPurchaseLine(
                    ref=ref,
                    name_at_purchase=product.name,
                    quantity_milli=qty,
                    gross=Money(product.unit_price.amount_minor * qty // 1000, "NOK"),
                    had_discount=False,
                )
            )
        total = sum(ln.gross.amount_minor for ln in out)
        detail = ProviderPurchaseDetail(
            external_ref=external_ref or f"sim-{delivery.isoformat()}-{len(self.orders)}",
            kind_hint=None,
            status=status,
            ordered_at=self.ordered_at.setdefault(
                external_ref or f"sim-{delivery.isoformat()}-{len(self.orders)}",
                min(at - timedelta(hours=18), self.clock.now())
                if status is PurchaseStatus.DELIVERED
                else self.clock.now(),
            ),
            occurred_on=delivery,
            occurred_at=at,
            cutoff_at=at - timedelta(hours=12),
            total=Money(total, "NOK"),
            delivery_fee=Money.zero("NOK"),
            lines=tuple(out),
            removals=tuple(
                ProviderPurchaseRemoval(
                    ref=ln.ref, removed_quantity_milli=ln.quantity_milli, removed_gross=ln.gross
                )
                for ln in out
                if ln.ref in left_out
            ),
            recipes=(),
            fetched_at=self.clock.now(),
            location_ref="",
        )
        if external_ref is None:
            self.orders.append((delivery, dict(lines)))
        purchase_id, _changed = upsert_provider_purchase(
            self.services.db,
            household_id=self.services.guards.household_id,
            store_key=self.services.config.provider.store,
            summary=None,
            detail=detail,
            provider=provider,
            on=self.today,
            now=self.clock.now(),
            mark_settled=settled,
        )
        return purchase_id

    async def checkout(self, delivery: date) -> dict[str, int]:
        """The household pays for whatever is in the cart; the store empties it."""
        lines = await self.cart_quantities()
        if lines:
            await self.record_order(delivery, lines)
            await self.empty_cart()
        return lines

    async def place_order(self, delivery: date) -> tuple[str, dict[str, int]] | None:
        """Pay for the cart now for a later delivery; None when the cart is empty."""
        lines = await self.cart_quantities()
        if not lines:
            return None
        ref = f"sim-{delivery.isoformat()}-{len(self.orders)}"
        await self.record_order(delivery, lines, status=PurchaseStatus.PLACED)
        await self.empty_cart()
        return ref, lines

    async def job(self, name: str) -> dict[str, object]:
        return await run_job_once(self.services, name)

    def plan_rows(self) -> dict[str, dict[str, object]]:
        cur = self.services.db.connection.execute("SELECT * FROM dinner_plan ORDER BY plan_date")
        cols = [c[0] for c in cur.description]
        return {str(r["plan_date"]): r for r in (dict(zip(cols, x, strict=True)) for x in cur)}


@asynccontextmanager
async def household_sim(
    root: Path,
    *,
    today: date = MONDAY,
    hour: int = 10,
    ceiling: str = "9000.00",
    members: tuple[tuple[str, float], ...] = (),
) -> AsyncIterator[HouseholdSim]:
    """Open a seeded fixture household: catalogue, weekly history up to a week ago, recipes."""
    clock = FixedClock(datetime.combine(today, time(hour, 0), tzinfo=OSLO))
    home = Home.from_root(root / "skafferi-home")
    write_starter_config(
        home,
        household_id="home",
        timezone="Europe/Oslo",
        locale="en",
        currency="NOK",
        store="fixture",
    )
    update_limits(home.config_toml, enabled=True, max_cart_amount=ceiling)
    with open_services(home, "rw", clock=clock) as services:
        assert services.provider is not None
        await seed_fixture_demo(
            services.db,
            household_id=services.guards.household_id,
            store_key=services.config.provider.store,
            provider=services.provider,
            on=today,
            now=clock.now(),
        )
        for idx, (role, factor) in enumerate(members):
            upsert_household_member(
                services.db,
                household_id=services.guards.household_id,
                member_id=f"m{idx}",
                label=f"Member {idx}",
                role=role,  # type: ignore[arg-type]
                birth_year=None,
                portion_factor=factor,
                diet=(),
                source="stated",
                now=clock.now(),
            )
        yield HouseholdSim(services=services, clock=clock)
