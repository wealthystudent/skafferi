# SPDX-License-Identifier: Apache-2.0

"""Random multi-week household lives, checked against what a careful human would expect.

Run many seeds by hand with `uv run python packages/skafferi/tests/household_walk.py 0 500 [days]`.
"""

from __future__ import annotations

import asyncio
import logging
import random
import sys
import tempfile
import traceback
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from household_sim import MONDAY, OSLO, HouseholdSim, household_sim

from skafferi.cards.html import render_html
from skafferi.identity import PrincipalAuthority
from skafferi.identity.allergens import AllergenVerdict
from skafferi.identity.ids import SkuId
from skafferi.identity.purchases import PurchaseStatus
from skafferi.locale import get_locale
from skafferi.services.cycles import (
    is_dinner_wanted,
    list_cycle_dinners,
    load_presence_calendar,
    order_cadence_days,
)
from skafferi.services.delivery import resolve_delivery_target
from skafferi.services.guards import ServiceError
from skafferi.store.cart_repo import evaluate_skus_hard_rules, get_sku_by_ref, get_skus_by_ids
from skafferi.store.domain_repo import get_active_schedule_override

STARTS = (
    MONDAY,
    date(2026, 12, 17),  # Christmas and new year
    date(2027, 3, 18),  # clocks go forward on 28 March
    date(2026, 10, 15),  # clocks go back on 25 October
    date(2028, 2, 20),  # leap day
)


class InvariantError(AssertionError):
    pass


def check(ok: bool, message: str, *details: object) -> None:
    if not ok:
        raise InvariantError(" | ".join([message, *map(str, details)]))


@dataclass
class Walk:
    sim: HouseholdSim
    rng: random.Random
    cadence: int
    next_order_on: date
    log: list[str] = field(default_factory=list)
    # What the household decided itself: date -> (recipe_id, status, portions).
    decided: dict[date, tuple[str | None, str, float | None]] = field(default_factory=dict)
    open_orders: list[tuple[str, date, dict[str, int]]] = field(default_factory=list)
    last_delivery: date | None = None
    # Quantities the household set in the store since its last order.
    touched: dict[str, int] = field(default_factory=dict)
    touched_cycle: date | None = None
    own_additions: set[str] = field(default_factory=set)
    emptied: bool = False
    delivered: set[int] = field(default_factory=set)
    at_home: set[int] = field(default_factory=set)
    start: date = MONDAY
    top_ups: list[tuple[str, date, dict[str, int]]] = field(default_factory=list)
    has_rule: bool = False
    is_unsure: bool = False

    def say(self, text: str) -> None:
        self.log.append(f"{self.sim.clock.now():%Y-%m-%d %H:%M} {text}")

    # -- things a household or its assistant does ---------------------------------------------

    async def recipe(self, *, person: bool = True) -> str:
        """Any recipe with known products; the assistant stays clear of what is off the table."""
        svc = self.sim.services
        found = await svc.meals.search_recipes(query="", limit=50, include_store=False)
        ids = [
            str(r["recipe_id"])
            for r in found
            if r["ingredients"]
            and (person or (r["liked"] != -1 and r.get("allergen_verdict") == "allow"))
        ]
        liked = [str(r["recipe_id"]) for r in found if r["liked"] != -1]
        return self.rng.choice(ids or liked or [str(r["recipe_id"]) for r in found])

    async def plan_ahead(self) -> None:
        anchor = max(self.sim.today, self.next_order_on + timedelta(days=self.rng.randint(0, 1)))
        if self.rng.random() < 0.1:  # names the wrong delivery day
            anchor += timedelta(days=self.rng.randint(1, 4))
        span = self.rng.choice((1, 2, 3, 5, 7, 7, self.cadence, self.cadence))
        first = max(self.sim.today, min(anchor, self.next_order_on))
        days = [first + timedelta(days=k) for k in range(span)]
        days = [d for d in days if self.rng.random() < 0.8] or days[:1]
        person = self.rng.random() < 0.3
        selections: list[dict[str, object]] = []
        for d in days:
            if self.rng.random() < 0.1:
                selections.append({"plan_date": d.isoformat(), "status": "skipped"})
                continue
            item: dict[str, object] = {
                "plan_date": d.isoformat(),
                "recipe_id": await self.recipe(person=person),
            }
            if self.rng.random() < 0.2:
                item["portions"] = self.rng.choice((1, 2, 3.5, 6))
            selections.append(item)
        self.say(f"plan anchor={anchor} person={person} {[s['plan_date'] for s in selections]}")
        try:
            await self.sim.services.meals.plan_dinners(
                cycle_anchor_on=anchor, selections=selections, person_chose=person, actor="mcp"
            )
        except ServiceError as exc:
            check(self.has_rule and exc.code == "meals.allergen_blocked", "plan refused", exc)
            self.say(f"plan refused: {exc}")
            return
        if person:
            self.adopt_decisions([date.fromisoformat(str(s["plan_date"])) for s in selections])

    def adopt_decisions(self, days: list[date]) -> None:
        rows = self.sim.plan_rows()
        for d in days:
            row = rows[d.isoformat()]
            self.decided[d] = (
                row["recipe_id"],  # type: ignore[assignment]
                str(row["status"]),
                row["portions"],  # type: ignore[assignment]
            )

    async def edit_one(self) -> None:
        day = self.sim.today + timedelta(days=self.rng.randint(0, 9))
        kind = self.rng.choice(("skip", "swap", "portions", "drop", "bring_back"))
        self.say(f"edit {day} {kind}")
        try:
            if not await self.edit(day, kind):
                return
        except ServiceError as exc:
            check(self.has_rule and exc.code == "meals.allergen_blocked", "edit refused", exc)
            self.say(f"edit refused: {exc}")
            return
        self.adopt_decisions([day])

    async def edit(self, day: date, kind: str) -> bool:
        meals = self.sim.services.meals
        if kind == "skip":
            await meals.edit_dinner(plan_date=day, status="skipped")
        elif kind == "drop":
            await meals.edit_dinner(plan_date=day, status="dropped")
        elif kind in ("swap", "bring_back"):
            await meals.edit_dinner(plan_date=day, recipe_id=await self.recipe())
        elif day.isoformat() in self.sim.plan_rows():
            await meals.edit_dinner(plan_date=day, portions=float(self.rng.randint(1, 8)))
        else:
            return False
        return True

    async def swap_ingredient(self) -> None:
        """The household wants another product in one dinner."""
        rows = self.sim.plan_rows()
        ahead = [d for d in rows if d >= self.sim.today.isoformat() and rows[d]["recipe_id"]]
        if not ahead:
            return
        day = date.fromisoformat(self.rng.choice(ahead))
        sku_id = self.rng.randint(1, 150)
        self.say(f"swap ingredient {day} sku={sku_id}")
        try:
            await self.sim.services.meals.edit_dinner(
                plan_date=day,
                ingredient_sku_id=sku_id,  # type: ignore[arg-type]
            )
        except ServiceError as exc:
            check(exc.code.startswith("meals."), "swap failed", exc.code, exc)
            return
        self.adopt_decisions([day])

    async def top_up(self) -> None:
        """Milk and bread on the way home: says nothing about the week's shop."""
        refs = [f"p{self.rng.randint(1001, 1200)}" for _ in range(self.rng.randint(1, 4))]
        delivery = self.sim.today + timedelta(days=self.rng.choice((0, 0, 1)))
        self.say(f"top-up {sorted(set(refs))} for {delivery}")
        lines = dict.fromkeys(refs, 1000)
        status = PurchaseStatus.DELIVERED if delivery == self.sim.today else PurchaseStatus.PLACED
        ref = f"topup-{self.sim.clock.now().isoformat()}"
        await self.sim.record_order(delivery, lines, status=status, external_ref=ref)
        if status is PurchaseStatus.PLACED:
            self.top_ups.append((ref, delivery, lines))

    async def add_rule(self) -> None:
        """Somebody turns out to be allergic."""
        if self.has_rule:
            return
        match_on, pattern = self.rng.choice(
            (("eu14", "fish"), ("name", "ørret"), ("name", "svin"), ("name", "melk"))
        )
        self.say(f"allergy {match_on} {pattern}")
        await self.sim.services.inventory.manage_rule(
            authority="mcp_agent",
            kind="exclude",
            pattern=pattern,
            match_on=match_on,  # type: ignore[arg-type]
            severity="hard",
        )
        self.has_rule = True
        # Products without a full ingredient list wait for the household from now on.
        self.is_unsure = match_on == "eu14"

    async def rate(self) -> None:
        day = self.sim.today - timedelta(days=self.rng.randint(1, 5))
        if day.isoformat() in self.sim.plan_rows():
            rating = self.rng.choice(("again", "fine", "never"))
            self.say(f"rate {day} {rating}")
            await self.sim.services.meals.edit_dinner(plan_date=day, rating=rating)  # type: ignore[arg-type]

    async def presence(self) -> None:
        start = self.sim.today + timedelta(days=self.rng.randint(0, 10))
        length = self.rng.choice((1, 1, 2, 3, 7, 10, 16))
        kind = self.rng.choice(("away", "away", "covered", "normal", "eating_out", "guests", "few"))
        self.say(f"presence {kind} {start} +{length}")
        svc = self.sim.services.presence
        if kind in ("away", "covered", "normal"):
            await svc.set_absence(
                start_on=start,
                end_on=start + timedelta(days=length - 1),
                kind=kind,  # type: ignore[arg-type]
            )
        else:
            await svc.mark_event(
                slot_date=start,
                occasion="normal" if kind == "few" else kind,  # type: ignore[arg-type]
                adults_home={"guests": self.rng.randint(3, 8), "few": 1}.get(kind),
            )

    async def override(self) -> None:
        inv = self.sim.services.inventory
        active = get_active_schedule_override(
            self.sim.services.db, inv.household_id, on=self.sim.today
        )
        if active is not None and self.rng.random() < 0.5:
            self.say("override closed")
            await inv.manage_schedule_override(close=True)
            return
        target = self.sim.today + timedelta(days=self.rng.randint(1, 9))
        horizon = self.rng.choice((None, 2, 4, 7, 10, 14, 21))
        self.say(f"override target={target} horizon={horizon}")
        await inv.manage_schedule_override(target_delivery_on=target, horizon_days=horizon)
        self.next_order_on = target

    async def touch_store_cart(self) -> None:
        cart = await self.sim.cart_quantities()
        if cart and self.rng.random() < 0.6:
            ref = self.rng.choice(sorted(cart))
            qty = self.rng.choice((0, cart[ref] + 1000))
        else:
            ref, qty = f"p{self.rng.randint(1001, 1060)}", 1000
            if ref in cart:
                return
            self.own_additions.add(ref)
        self.say(f"store cart {ref} -> {qty}")
        await self.sim.set_in_store(ref, qty)
        if qty == 0 and ref in self.own_additions:  # taken back, which refuses nothing
            self.own_additions.discard(ref)
            self.touched.pop(ref, None)
        else:
            self.touched[ref] = qty
        self.touched_cycle = self.sim.services.cart._cycle_info(self.sim.today).window.anchor_on
        self.emptied = self.emptied or await self.is_mostly_gone()

    async def is_mostly_gone(self) -> bool:
        """A small cart counts as emptied once the household takes out what the agent put in."""
        cart = self.sim.services.cart
        hh_id, store = cart.household_id, self.sim.services.config.provider.store
        standing = cart._cart_store.read_standing_baseline(
            hh_id, store, cart._cycle_info(self.sim.today).cycle_id
        )
        live = await self.sim.cart_quantities()
        gone = 0
        for sku_id, _group in standing:
            sku = get_skus_by_ids(self.sim.services.db, [sku_id])[sku_id]
            gone += sku.ref not in live
        return not live or (bool(standing) and gone / len(standing) >= 0.9)

    async def ask_for_item(self) -> None:
        self.say("set_item")
        cart = self.sim.services.cart
        try:
            await cart.set_item_quantity(
                sku_id=self.rng.randint(1, 60),  # type: ignore[arg-type]
                quantity_milli=self.rng.choice((0, 1000, 2000)),
                authority="local_cli",
            )
            self.touched.clear()
        except ServiceError as exc:
            check(not exc.code.startswith("db"), "set_item failed", exc.code, exc)

    # -- the parts of the tool under test -------------------------------------------------------

    async def compose(self) -> None:
        sim = self.sim
        authority: PrincipalAuthority = "local_cli" if self.rng.random() < 0.3 else "mcp_agent"
        proposal, synced = await sim.build_and_sync(authority)
        if synced["status"] == "blocked_mass_empty":
            check(self.emptied, "cart called empty although nobody emptied it")
            self.say("mass empty: household confirms the rebuild")
            proposal, synced = await sim.build_and_sync("local_cli")
        self.say(
            f"compose cycle={proposal['cycle_id']} h={proposal['horizon_days']} "
            f"lines={len(proposal['lines'])} {synced['status']}"  # type: ignore[arg-type]
        )
        if synced["status"] == "blocked_order_placed":
            check(bool(self.open_orders or self.top_ups), "blocked by an order that does not exist")
            return
        check(synced["status"] == "applied", "cart did not sync", synced)
        if self.emptied:  # nothing left to tell an emptied cart from an ordered one
            self.touched.clear()
        self.emptied = False
        anchor = date.fromisoformat(str(proposal["cycle_id"]))
        if self.touched_cycle is not None and (anchor - self.touched_cycle).days >= 7:
            self.touched.clear()  # another week's cart
        after = await sim.cart_quantities()
        for ref, qty in self.touched.items():
            check(after.get(ref, 0) == qty, "undid a store edit", ref, qty, after.get(ref, 0))
        self.check_proposal(proposal)
        sim.clock.advance(60)
        again, second = await sim.build_and_sync(authority)
        check(second["status"] == "applied", "second sync failed", second)
        check(
            second["applied_deltas"] == [],
            "rebuilding changed the cart",
            second["applied_deltas"],
            [ln["name"] for ln in again["lines"]],  # type: ignore[union-attr, index]
        )

    def check_proposal(self, proposal: dict[str, object]) -> None:
        sim = self.sim
        svc = sim.services
        lines: list[dict[str, object]] = proposal["lines"]  # type: ignore[assignment]
        window = svc.cart._cycle_info(sim.today).window
        calendar = load_presence_calendar(
            svc.db,
            household_id=svc.guards.household_id,
            start_on=sim.today - timedelta(days=30),
            end_on=sim.today + timedelta(days=60),
            now=sim.clock.now(),
        )
        home = [
            d
            for k in range(window.horizon_days)
            if (d := window.anchor_on + timedelta(days=k)) >= sim.today
            and calendar.resolve(d).occasion not in ("away", "covered")
        ]
        automatic = [ln for ln in lines if ln["layer"] != "human"]
        if not home:
            check(not automatic, "bought food for a cycle nobody is home", window, automatic)
        dinners = list_cycle_dinners(
            svc.db,
            household_id=svc.guards.household_id,
            store_key=svc.config.provider.store,
            cycle=window,
            now=sim.clock.now(),
        )
        wanted = {
            row.plan_date
            for row, _rec in dinners
            if row.plan_date >= sim.today and is_dinner_wanted(row, calendar)
        }
        skus_wanted = {
            int(str(ing["sku_id"]))
            for row, rec in dinners
            if rec is not None and row.plan_date in wanted
            for ing in rec.ingredients
            if not ing.get("is_basic")
        }
        for ln in lines:
            if ln["layer"] == "dinner":
                check(
                    int(str(ln["sku_id"])) in skus_wanted,
                    "dinner line without a dinner",
                    ln["name"],
                    window,
                    wanted,
                )

        # Every dinner somebody will eat, and nobody has bought yet, is in the cart.
        in_cart = {int(str(ln["sku_id"])) for ln in lines}
        edits = svc.cart._cart_store.read_human_edits(
            svc.guards.household_id, svc.config.provider.store, window.cycle_id
        )
        refused = {int(sku_id) for sku_id, edit in edits.items() if edit[0] in ("removed", "fewer")}
        missing = skus_wanted - in_cart - refused - self.at_home
        check(
            not missing or bool(proposal.get("warnings")),
            "planned dinner not bought",
            window,
            sorted(missing),
            {k: v for k, v in proposal.items() if k != "lines"},
        )
        blocked = [
            ln["name"]
            for ln in automatic
            if evaluate_skus_hard_rules(
                svc.db,
                svc.guards.household_id,
                [SkuId(int(str(ln["sku_id"])))],
                sim.clock.now(),
                persist_revocations=False,
            )[SkuId(int(str(ln["sku_id"])))][0]
            is AllergenVerdict.BLOCK
        ]
        check(not blocked, "bought something nobody may eat", blocked)
        # Staples that just arrived are not bought again before the next week's cart.
        if (
            self.last_delivery is not None
            and 0 <= (sim.today - self.last_delivery).days <= 2
            and (window.end_on - self.last_delivery).days <= 7
            and calendar.home_days_forward(self.last_delivery, window.end_on) <= 7  # no guests
        ):
            again = {
                str(ln["name"])
                for ln in lines
                if ln["layer"] == "staple" and int(str(ln["sku_id"])) in self.delivered
            }
            check(not again, "bought staples twice", again, self.last_delivery)

    async def look_around(self) -> None:
        """Everything the household or the assistant can look at has to render."""
        svc = self.sim.services
        situation = svc.inventory.get_situation()
        cycle = svc.cart._cycle_info(self.sim.today)
        check(situation["cycle_anchor_on"] == cycle.cycle_id, "views disagree on the cycle")
        week = svc.cart.build_week_view()
        check(week.cycle_id == cycle.cycle_id, "week card shows another cycle", week.cycle_id)
        for locale in ("nb", "en"):
            render_html(week, locale=get_locale(locale, tz=OSLO))
        for day in week.days:
            if day.recipe_id is not None:
                svc.cart.build_recipe_view(plan_date=day.plan_date)
        svc.cart.build_stock_check_view()
        svc.cart.explain_cart()
        svc.inventory.get_pantry_context()

    async def check_ready_when_overdue(self) -> None:
        """An overdue shop never reaches the deadline with an empty cart, without a reason."""
        sim = self.sim
        rhythm = 7
        known = self.last_delivery or self.start - timedelta(days=7)
        if (
            (sim.today - known).days < rhythm + 2
            or self.open_orders
            or self.emptied
            or self.is_unsure
        ):
            return
        svc = sim.services
        if get_active_schedule_override(svc.db, svc.guards.household_id, on=sim.today) is not None:
            return
        cadence = order_cadence_days(
            svc.db,
            household_id=svc.guards.household_id,
            store_key=svc.config.provider.store,
            on=sim.today,
        )
        cycle = svc.cart._cycle_info(sim.today).window
        is_bought = cycle.ordered and cycle.covers(sim.today)
        if (sim.today - known).days < cadence + 2 or cycle.anchor_on > sim.today or is_bought:
            return
        calendar = load_presence_calendar(
            svc.db,
            household_id=svc.guards.household_id,
            start_on=sim.today,
            end_on=sim.today + timedelta(days=8),
            now=sim.clock.now(),
        )
        if any(
            calendar.resolve(sim.today + timedelta(days=k)).occasion != "normal" for k in range(8)
        ):
            return
        target = resolve_delivery_target(
            svc.db,
            household_id=svc.guards.household_id,
            store_key=svc.config.provider.store,
            on=sim.today,
            now=sim.clock.now(),
        )
        if (
            target.cycle.planned
            and target.cycle.anchor_on > cycle.anchor_on
            and target.cutoff_at is not None
            and target.cutoff_at - sim.clock.now() > timedelta(hours=4)
        ):
            return  # the next planned delivery is filled before its own deadline
        check(bool(await sim.cart_quantities()), "overdue, at home and nothing in the cart", cycle)

    async def place_order(self) -> None:
        delivery = self.sim.today + timedelta(days=self.rng.choice((0, 1, 1, 2)))
        self.sim.clock.advance(300)
        placed = await self.sim.place_order(delivery)
        self.next_order_on = delivery + timedelta(days=self.cadence)
        if placed is None:
            return
        self.touched.clear()
        self.say(f"order placed for {delivery} ({len(placed[1])} lines)")
        self.open_orders.append((placed[0], delivery, placed[1]))

    async def settle_orders(self) -> None:
        for ref, delivery, lines in list(self.top_ups):
            if delivery <= self.sim.today:
                await self.sim.record_order(delivery, lines, external_ref=ref)
                self.top_ups.remove((ref, delivery, lines))
        for ref, delivery, lines in list(self.open_orders):
            if delivery > self.sim.today:
                if self.rng.random() < 0.03:
                    self.say(f"order {delivery} cancelled")
                    await self.sim.record_order(
                        delivery, lines, status=PurchaseStatus.CANCELLED, external_ref=ref
                    )
                    self.open_orders.remove((ref, delivery, lines))
                    self.next_order_on = self.sim.today
                continue
            left_out = ()
            if self.rng.random() < 0.3:
                left_out = tuple(self.rng.sample(sorted(lines), k=min(2, len(lines))))
                self.say(f"delivered without {left_out}")
            await self.sim.record_order(
                delivery,
                lines,
                status=PurchaseStatus.DELIVERED,
                external_ref=ref,
                left_out=left_out,
            )
            lines = {r: q for r, q in lines.items() if r not in left_out}
            self.last_delivery = delivery
            found = (
                get_sku_by_ref(self.sim.services.db, self.sim.services.config.provider.store, ref)
                for ref in lines
            )
            self.delivered = {int(sku.sku_id) for sku in found if sku is not None}
            self.open_orders = [o for o in self.open_orders if o[0] != ref]

    async def jobs(self, hour: int) -> None:
        names = {7: ("daily", "reconcile"), 16: ("dinner_and_thaw", "ask_daily", "cookbook")}
        for name in (*names.get(hour, ()), "poll_tick", "deadline_guard", "inbox_dispatch"):
            decided = dict(self.decided)
            result = await self.sim.job(name)
            check(not result.get("errors"), f"{name} reported errors", result.get("errors"))
            if name != "deadline_guard" or not result.get("acted"):
                continue
            self.say(f"guard acted: {_brief(result)}")
            check(decided == self.decided, "guard touched household decisions")
            failed = result.get("failure")
            check(
                failed is None
                or (failed == "blocked_mass_empty" and self.emptied)
                or (failed == "meals.allergen_blocked" and self.has_rule)
                or (failed == "allergen.novel_unknown_ask" and self.is_unsure),
                "guard failed",
                result,
            )
            if result.get("proposal_id") is not None and self.last_delivery is not None:
                window = self.sim.services.cart._cycle_info(self.sim.today).window
                shopped_for = self.sim.services.db.connection.execute(
                    "SELECT cycle_id FROM cart_proposals WHERE proposal_id = ?",
                    (result["proposal_id"],),
                ).fetchone()
                gap = (date.fromisoformat(str(shopped_for[0])) - self.last_delivery).days
                svc = self.sim.services
                unbought = list_cycle_dinners(
                    svc.db,
                    household_id=svc.guards.household_id,
                    store_key=svc.config.provider.store,
                    cycle=window,
                    now=self.sim.clock.now(),
                )
                bought_anything = self.sim.services.db.connection.execute(
                    "SELECT 1 FROM proposal_lines WHERE proposal_id = ? AND layer != 'human'",
                    (result["proposal_id"],),
                ).fetchone()
                check(
                    bought_anything is None  # only what the household put there itself
                    or (
                        window.planned
                        and (gap > 0 or not self.decided or len(unbought) > 0 or self.is_unsure)
                    ),
                    "guard shopped again right after a delivery",
                    window,
                    self.last_delivery,
                )

    def check_decisions(self) -> None:
        rows = self.sim.plan_rows()
        for day, (recipe_id, status, portions) in self.decided.items():
            row = rows.get(day.isoformat())
            check(row is not None, "household dinner vanished", day)
            assert row is not None
            check(
                row["recipe_id"] == recipe_id and row["portions"] == portions,
                "household dinner replaced",
                day,
                row,
            )
            ok = {status, "cooked"} if status in ("proposed", "accepted") else {status}
            check(row["status"] in ok, "household status changed", day, status, row["status"])

    async def day(self) -> None:
        await self.settle_orders()
        await self.jobs(7)
        if self.rng.random() < 0.02:
            self.say("household empties the cart")
            await self.sim.empty_cart()
            self.emptied = True
            self.touched.clear()
        actions = (
            (0.25, self.plan_ahead),
            (0.20, self.edit_one),
            (0.10, self.rate),
            (0.12, self.presence),
            (0.05, self.override),
            (0.12, self.touch_store_cart),
            (0.08, self.ask_for_item),
            (0.08, self.top_up),
            (0.06, self.swap_ingredient),
            (0.01, self.add_rule),
        )
        for chance, act in actions:
            if self.rng.random() < chance:
                await act()
                self.check_decisions()
        if self.rng.random() < 0.35:
            await self.compose()
        self.check_decisions()
        self.sim.goto(self.sim.today, 16)
        await self.jobs(16)
        self.check_decisions()
        due = self.sim.today >= self.next_order_on - timedelta(days=1)
        if due and not self.open_orders and self.rng.random() < 0.6:
            await self.place_order()
        self.sim.goto(self.sim.today, 19, 30)
        await self.jobs(19)
        self.check_decisions()
        await self.look_around()
        await self.check_ready_when_overdue()


def _brief(result: dict[str, object]) -> str:
    fallback = result.get("fallback")
    dates = fallback.get("fallback_dates") if isinstance(fallback, dict) else None
    return f"fallback={dates} proposal={result.get('proposal_id')} slot={result.get('slot')}"


async def run_walk(root: Path, seed: int, *, days: int = 35) -> list[str]:
    rng = random.Random(seed)  # noqa: S311
    start = rng.choice(STARTS) + timedelta(days=rng.randint(0, 6))
    members = rng.choice(
        (
            (),
            (("adult", 1.0),),
            (("adult", 1.0), ("adult", 1.0), ("child", 0.6)),
            (("adult", 1.0), ("adult", 1.0), ("child", 0.5), ("child", 0.7), ("child", 0.4)),
        )
    )
    cadence = rng.choice((4, 7, 7, 7, 10, 14))
    async with household_sim(root, today=start, hour=7, ceiling="30000.00", members=members) as sim:
        walk = Walk(
            sim,
            rng,
            cadence,
            next_order_on=start + timedelta(days=rng.randint(0, 3)),
            start=start,
        )
        walk.say(f"seed={seed} cadence={cadence} members={len(members)}")
        try:
            for k in range(days):
                sim.goto(start + timedelta(days=k), 7)
                await walk.day()
        except Exception as exc:
            tail = "\n  ".join(walk.log[-25:])
            raise InvariantError(f"seed {seed}: {type(exc).__name__}: {exc}\n  {tail}") from exc
        return walk.log


def main() -> int:
    logging.disable(logging.WARNING)
    first, last = int(sys.argv[1]), int(sys.argv[2])
    days = int(sys.argv[3]) if len(sys.argv) > 3 else 35
    failures = 0
    for seed in range(first, last):
        with tempfile.TemporaryDirectory() as tmp:
            try:
                asyncio.run(run_walk(Path(tmp), seed, days=days))
            except InvariantError as exc:
                failures += 1
                print(exc, flush=True)
                cause = exc.__cause__
                if cause is not None and not isinstance(cause, InvariantError):
                    print("".join(traceback.format_exception(cause)[-4:]), flush=True)
    print(f"{last - first} seeds, {failures} failures")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
