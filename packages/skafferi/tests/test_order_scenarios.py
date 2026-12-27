# SPDX-License-Identifier: Apache-2.0

"""Orders, moved deliveries and changed plans, played through the real services."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import household_sim as sim_module
import pytest
from household_sim import MONDAY, HouseholdSim, household_sim

from skafferi.clock import format_utc
from skafferi.identity.cart_contract import CartGatewayError
from skafferi.identity.ids import SkuId
from skafferi.identity.purchases import PurchaseStatus
from skafferi.mcp.registry import McpCallContext, _h_record_household_rule, _h_sync_cart
from skafferi.presence.calendar import CalendarEvent, ClassifiedBy
from skafferi.providers.errors import ProviderTransientError
from skafferi.providers.models import CartLineTarget
from skafferi.services.cycles import (
    CycleWindow,
    PlannedDinner,
    list_cycle_dinners,
    load_presence_calendar,
)
from skafferi.services.delivery import DeliveryTarget, resolve_delivery_target
from skafferi.services.guards import ServiceError
from skafferi.store.cart_repo import get_sku_by_id
from skafferi.store.domain_repo import (
    Provenance,
    list_open_inbox_items,
    upsert_calendar_events,
    upsert_household_setting,
)
from skafferi.store.sql import SQL_POLL_STATE_UPSERT

pytestmark = pytest.mark.asyncio


def day(offset: int) -> date:
    return MONDAY + timedelta(days=offset)


def skus(proposal: dict[str, object], layer: str) -> set[int]:
    lines: list[dict[str, object]] = proposal["lines"]  # type: ignore[assignment]
    return {int(str(ln["sku_id"])) for ln in lines if ln["layer"] == layer}


def to_buy(sim: HouseholdSim, anchor: date = MONDAY) -> dict[date, PlannedDinner]:
    dinners = list_cycle_dinners(
        sim.services.db,
        household_id=sim.services.guards.household_id,
        store_key=sim.services.config.provider.store,
        cycle=CycleWindow(anchor, 7),
        now=sim.clock.now(),
    )
    return {row.plan_date: (row, rec) for row, rec in dinners}


def target(sim: HouseholdSim) -> DeliveryTarget:
    return resolve_delivery_target(
        sim.services.db,
        household_id=sim.services.guards.household_id,
        store_key=sim.services.config.provider.store,
        on=sim.today,
        now=sim.clock.now(),
    )


def open_slots(sim: HouseholdSim, *slots: tuple[date, int]) -> None:
    """Let the store offer these days, each with its cutoff this many hours from now."""
    now = format_utc(sim.clock.now())
    offered = [
        {
            "delivery_date": on.isoformat(),
            "cutoff_at": format_utc(sim.clock.now() + timedelta(hours=hours)),
            "is_selected": False,
        }
        for on, hours in slots
    ]
    with sim.services.db.transaction() as conn:
        conn.execute(
            SQL_POLL_STATE_UPSERT,
            ("home", "slots:fixture", 1, now, now, None, None, json.dumps({"slots": offered})),
        )


async def order_week(sim: HouseholdSim, delivery: date) -> tuple[str, dict[str, int]]:
    sim.clock.advance(120)
    placed = await sim.place_order(delivery)
    assert placed is not None
    return placed


async def two_product_dinner(sim: HouseholdSim, on: date) -> None:
    own = await sim.services.meals.save_own_dinner(
        title="Two products",
        ingredients=[
            {"sku_id": 20, "quantity": 1, "unit": "pack"},
            {"sku_id": 167, "quantity": 1, "unit": "pack"},
        ],
    )
    await sim.services.meals.edit_dinner(plan_date=on, recipe_id=str(own["recipe_id"]), portions=4)


# -- what an order did and did not buy ------------------------------------------------------------


async def test_this_weeks_order_does_not_buy_next_week(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(MONDAY, [day(k) for k in range(7)], person=True)
        await sim.plan(day(7), [day(k) for k in range(7, 14)], person=True)
        await sim.build_and_sync()
        ref, lines = await order_week(sim, day(0))
        sim.goto(day(1))
        await sim.record_order(day(0), lines, external_ref=ref)
        assert not to_buy(sim)
        assert len(to_buy(sim, day(7))) == 7


async def test_half_a_dinner_bought_leaves_the_other_half(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await two_product_dinner(sim, day(2))
        assert {20, 167} <= skus(await sim.build(cycle_anchor_on=MONDAY), "dinner")
        sim.clock.advance(120)
        await sim.record_order(day(1), {"p1020": 1000})
        assert skus(await sim.build(cycle_anchor_on=MONDAY), "dinner") == {167}


async def test_one_of_two_packs_missing_is_bought_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(MONDAY, [day(k) for k in range(1, 7)])
        proposal, _synced = await sim.build_and_sync(cycle_anchor_on=MONDAY)
        lines: list[dict[str, object]] = proposal["lines"]  # type: ignore[assignment]
        double = next(
            ln for ln in lines if ln["layer"] == "dinner" and int(str(ln["quantity_milli"])) == 2000
        )
        sku = get_sku_by_id(sim.services.db, SkuId(int(str(double["sku_id"]))))
        assert sku is not None
        ref, bought = await order_week(sim, day(1))
        record = sim_module.upsert_provider_purchase

        def leave_out_one(*args: object, detail: object, **kwargs: object) -> object:
            fewer = tuple(
                replace(r, removed_quantity_milli=1000)
                for r in detail.removals  # type: ignore[attr-defined]
            )
            return record(*args, detail=replace(detail, removals=fewer), **kwargs)  # type: ignore[arg-type, type-var]

        monkeypatch.setattr(sim_module, "upsert_provider_purchase", leave_out_one)
        sim.goto(day(1), 14)
        await sim.record_order(day(1), bought, external_ref=ref, left_out=(sku.ref,))
        again = await sim.build(cycle_anchor_on=MONDAY)
        dinner_lines = [ln for ln in again["lines"] if ln["layer"] == "dinner"]  # type: ignore[attr-defined]
        assert {(ln["sku_id"], ln["quantity_milli"]) for ln in dinner_lines} == {
            (double["sku_id"], 1000)
        }


async def test_cancelled_order_no_longer_counts_for_an_edited_dinner(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(MONDAY, [day(2)])
        await sim.build_and_sync()
        ref, lines = await order_week(sim, day(1))
        sim.goto(MONDAY, 14)
        await sim.services.meals.edit_dinner(plan_date=day(2), portions=8)
        assert to_buy(sim)[day(2)][0].portions == 4
        await sim.record_order(day(1), lines, status=PurchaseStatus.CANCELLED, external_ref=ref)
        assert to_buy(sim)[day(2)][0].portions == 8


async def test_small_order_leaves_the_standing_cart_ours(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(MONDAY, [day(k) for k in range(7)])
        await sim.build_and_sync()
        few = dict(list((await sim.cart_quantities()).items())[:3])
        sim.clock.advance(120)
        await sim.record_order(MONDAY, few, external_ref="on-the-side")
        sim.clock.advance(120)
        await sim.services.meals.edit_dinner(plan_date=day(2), status="skipped")
        proposal, synced = await sim.build_and_sync()
        assert synced["status"] == "applied"
        assert synced["human_lines_preserved"] == []
        assert len(await sim.cart_quantities()) == len(proposal["lines"])  # type: ignore[arg-type]


async def test_ingredient_picked_after_paying_is_still_bought(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await two_product_dinner(sim, day(3))
        await sim.build_and_sync(cycle_anchor_on=MONDAY)
        ref, lines = await order_week(sim, day(1))
        sim.goto(day(1), 14)
        await sim.record_order(day(1), lines, external_ref=ref)
        assert not to_buy(sim)
        await sim.services.meals.edit_dinner(plan_date=day(3), ingredient_sku_id=SkuId(1))
        _row, recipe = to_buy(sim)[day(3)]
        assert recipe is not None
        assert [i["sku_id"] for i in recipe.ingredients] == [1]


async def test_swap_can_be_taken_back(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await two_product_dinner(sim, day(3))
        edit = sim.services.meals.edit_dinner
        await edit(plan_date=day(3), ingredient_sku_id=SkuId(166))
        swapped = to_buy(sim)[day(3)][1]
        await edit(plan_date=day(3), ingredient_sku_id=SkuId(167))
        back = to_buy(sim)[day(3)][1]
        assert swapped is not None
        assert back is not None
        assert 166 in {i["sku_id"] for i in swapped.ingredients}
        assert 167 in {i["sku_id"] for i in back.ingredients}


# -- deliveries that move -------------------------------------------------------------------------


async def test_moving_a_delivery_away_and_back_keeps_the_cart_clean(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        move = sim.services.inventory.manage_schedule_override
        await sim.plan(MONDAY, [day(k) for k in range(7)])
        for start in (0, 1, 0):
            sim.clock.advance(120)
            await move(target_delivery_on=day(start), horizon_days=7 - start)
            if len(await sim.cart_quantities()) and start == 0:
                await sim.services.meals.edit_dinner(plan_date=day(2), status="skipped")
            proposal, synced = await sim.build_and_sync()
            assert synced["status"] == "applied"
        assert len(await sim.cart_quantities()) == len(proposal["lines"])  # type: ignore[arg-type]


async def test_household_plan_replaces_a_week_that_was_only_filled_in(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        for hour in (12, 16):
            sim.goto(MONDAY, hour)
            await sim.job("poll_tick")
            await sim.job("deadline_guard")
        assert await sim.cart_quantities()
        sim.goto(MONDAY, 18)
        await sim.plan(day(3), [day(k) for k in range(3, 10)], person=True)
        proposal = await sim.build()
        assert proposal["cycle_id"] == day(3).isoformat()
        assert skus(proposal, "dinner")


async def test_food_too_late_for_a_dinner_is_not_bought(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(MONDAY, [day(k) for k in range(1, 7)])
        await two_product_dinner(sim, MONDAY)
        open_slots(sim, (day(3), 2))
        result = await sim.job("deadline_guard")
        assert result["proposal_id"] is not None
        lines = sim.services.db.connection.execute(
            "SELECT sku_id FROM proposal_lines WHERE proposal_id = ?", (result["proposal_id"],)
        ).fetchall()
        assert 167 not in {int(r[0]) for r in lines}


async def test_only_an_earlier_slot_left_is_used(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(day(1), [day(1), day(2), day(3)])
        open_slots(sim, (MONDAY, 2))
        assert target(sim).delivery_on == MONDAY


async def test_plan_for_three_weeks_becomes_three_deliveries(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(MONDAY, [day(k) for k in range(20)])
        anchors = {str(r["cycle_anchor_on"]) for r in sim.plan_rows().values()}
        assert anchors == {day(k).isoformat() for k in (0, 7, 14)}
        assert (await sim.build())["horizon_days"] == 7


async def test_asking_for_a_longer_cart_takes_in_the_next_week(tmp_path: Path) -> None:
    async with household_sim(tmp_path, ceiling="50000.00") as sim:
        await sim.plan(MONDAY, [day(k) for k in range(14)])
        week = skus(await sim.build(), "dinner")
        both, synced = await sim.build_and_sync(horizon_days=14)
        assert synced["status"] == "applied"
        assert week < skus(both, "dinner")


# -- the guard ------------------------------------------------------------------------------------


@pytest.mark.parametrize("delivery", [0, 8])
async def test_small_open_order_does_not_stop_the_weekly_shop(
    tmp_path: Path, delivery: int
) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(day(1), [day(1), day(2), day(3)])
        await sim.record_order(day(delivery), {"p1001": 1000}, status=PurchaseStatus.PLACED)
        open_slots(sim, (day(1), 2))
        assert (await sim.job("deadline_guard"))["proposal_id"] is not None
        assert await sim.cart_quantities()


async def test_cart_built_but_not_synced_is_still_outdated(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(MONDAY, [day(k) for k in range(7)])
        await sim.build_and_sync()
        sim.clock.advance(120)
        await sim.services.meals.edit_dinner(plan_date=day(2), status="skipped")
        await sim.build()
        assert sim.services.cart.is_cart_outdated(MONDAY.isoformat())
        await sim.build_and_sync()
        assert not sim.services.cart.is_cart_outdated(MONDAY.isoformat())


async def test_looking_ahead_changes_nothing(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        found = await sim.services.meals.search_recipes(query="ørret", limit=1, include_store=False)
        await sim.services.meals.plan_dinners(
            cycle_anchor_on=MONDAY,
            selections=[{"plan_date": day(1).isoformat(), "recipe_id": found[0]["recipe_id"]}],
        )
        await sim.services.inventory.manage_rule(
            authority="mcp_agent", kind="exclude", pattern="fish", match_on="eu14", severity="hard"
        )
        before = sim.plan_rows()
        open_slots(sim, (day(1), 2))
        await sim_module.run_job_once(sim.services, "deadline_guard", dry_run=True)
        assert sim.plan_rows() == before


async def test_cart_is_emptied_when_the_family_goes_away(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(MONDAY, [day(k) for k in range(7)])
        await sim.build_and_sync()
        await sim.set_in_store("p1300", 1000)
        sim.clock.advance(120)
        await sim.away(MONDAY, day(7))
        await sim.job("deadline_guard")
        assert set(await sim.cart_quantities()) == {"p1300"}


async def test_dinner_planned_after_paying_is_pointed_out(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(day(1), [day(k) for k in range(1, 5)], person=True)
        await sim.build_and_sync()
        await order_week(sim, day(1))
        sim.goto(MONDAY, 12)
        await sim.plan(day(1), [day(5)], person=True)
        for hour in range(13, 20):
            sim.goto(MONDAY, hour)
            await sim.job("deadline_guard")
        items = list_open_inbox_items(sim.services.db, sim.services.guards.household_id)
        assert any(i.item_id.startswith("unbought:") for i in items)


async def test_portions_setting_makes_a_built_cart_stale(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(MONDAY, [day(k) for k in range(7)])
        proposal = await sim.build()
        sim.clock.advance(120)
        upsert_household_setting(
            sim.services.db,
            household_id=sim.services.guards.household_id,
            key="recipe_portions",
            value=8,
            provenance=Provenance.STATED,
            source="mcp",
            now=sim.clock.now(),
        )
        with pytest.raises(ServiceError) as failed:
            await sim.services.cart.sync_proposal(
                proposal_id=int(str(proposal["proposal_id"])), authority="mcp_agent"
            )
        assert failed.value.code == "cart.stale_inputs"


async def test_ended_week_cannot_be_shopped(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        with pytest.raises(ServiceError) as failed:
            await sim.build(cycle_anchor_on=day(-14), horizon_days=7)
        assert failed.value.code == "cart.cycle_in_past"


# -- people and dinners ---------------------------------------------------------------------------


async def test_swapped_in_product_must_be_allowed(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await two_product_dinner(sim, day(3))
        await sim.services.inventory.manage_rule(
            authority="mcp_agent",
            kind="exclude",
            pattern="Helmelk 1 l",
            match_on="name",
            severity="hard",
        )
        with pytest.raises(ServiceError) as failed:
            await sim.services.meals.edit_dinner(plan_date=day(3), ingredient_sku_id=SkuId(1))
        assert failed.value.code == "meals.allergen_blocked"


async def test_trip_for_one_lowers_every_day_and_survives_a_sync(tmp_path: Path) -> None:
    members = (("adult", 1.0), ("adult", 1.0))
    async with household_sim(tmp_path, members=members) as sim:
        presence = sim.services.presence
        start = datetime(2027, 1, 4, 8, tzinfo=UTC)
        trip = CalendarEvent(
            uid="trip",
            summary="Trip",
            starts_at=start,
            ends_at=start + timedelta(days=2),
            all_day=False,
        )
        upsert_calendar_events(
            sim.services.db,
            household_id=sim.services.guards.household_id,
            source_key=presence._calendar.source_key,
            events=(trip,),
            window=presence._window(sim.today),
            complete=True,
            now=sim.clock.now(),
        )
        await presence.mark_event(
            slot_date=MONDAY, occasion="normal", adults_home=1, calendar_uid="trip"
        )
        for _sync in range(2):
            slots = presence.get_slots_range(MONDAY, day(1))
            assert [s["adults_home"] for s in slots] == [1, 1]
            presence._recompute_calendar_presence(
                window=presence._window(sim.today), now=sim.clock.now()
            )


async def test_long_round_spreads_dinners_over_its_weeks(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.services.meals.run_deterministic_fallback_plan(
            cycle_anchor_on=MONDAY, horizon_days=14
        )
        planned = [date.fromisoformat(d) for d in sim.plan_rows()]
        assert sum(d < day(7) for d in planned) == 5
        assert sum(d >= day(7) for d in planned) == 5


async def test_only_a_child_at_home_uses_less(tmp_path: Path) -> None:
    async with household_sim(tmp_path, members=(("adult", 1.0), ("adult", 1.0))) as sim:
        await sim.services.presence.mark_event(
            slot_date=MONDAY, occasion="normal", adults_home=0, kids_home=1
        )
        calendar = load_presence_calendar(
            sim.services.db,
            household_id=sim.services.guards.household_id,
            start_on=MONDAY,
            end_on=MONDAY,
            now=sim.clock.now(),
        )
        assert calendar.resolve(MONDAY).home_factor < 1.0


async def test_a_line_above_the_limit_is_capped_instead_of_blocking(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        own = await sim.services.meals.save_own_dinner(
            title="A feast", ingredients=[{"sku_id": 20, "quantity": 60, "unit": "pack"}]
        )
        await sim.services.meals.edit_dinner(
            plan_date=day(2), recipe_id=str(own["recipe_id"]), portions=4
        )
        proposal = await sim.build(cycle_anchor_on=MONDAY)
        assert "composer.line_capped" in json.dumps(proposal)
        await sim.build_and_sync(cycle_anchor_on=MONDAY)
        limit = int(sim.services.config.limits.max_line_quantity)
        assert (await sim.cart_quantities())["p1020"] == limit * 1000


async def test_later_evening_of_a_half_bought_dinner_is_bought_whole(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await two_product_dinner(sim, day(2))
        rid = str(sim.plan_rows()[day(2).isoformat()]["recipe_id"])
        sim.clock.advance(120)
        await sim.record_order(day(1), {"p1020": 1000})
        sim.clock.advance(120)
        await sim.services.meals.edit_dinner(plan_date=day(4), recipe_id=rid, portions=4)
        lines: list[dict[str, object]] = (await sim.build(cycle_anchor_on=MONDAY))["lines"]  # type: ignore[assignment]
        wanted = {int(str(ln["sku_id"])): ln["quantity_milli"] for ln in lines}
        assert wanted[20] == 1000
        assert wanted[167] == 2000


@pytest.mark.parametrize(
    ("quantity", "unit", "base_portions", "packs"),
    [(3, "pack", 4, 3), (3, "pk", 4, 3), (0.9, "l", 4, 3), (600, "ml", 8, 1), (2, None, 2, 4)],
)
async def test_own_dinner_buys_the_amount_that_was_written(
    tmp_path: Path, quantity: float, unit: str | None, base_portions: float, packs: int
) -> None:
    async with household_sim(tmp_path) as sim:  # product 20 is a 0.3 l pack
        own = await sim.services.meals.save_own_dinner(
            title="Soup",
            ingredients=[{"sku_id": 20, "quantity": quantity, "unit": unit}],
            base_portions=base_portions,
        )
        await sim.services.meals.edit_dinner(
            plan_date=day(2), recipe_id=str(own["recipe_id"]), portions=4
        )
        lines: list[dict[str, object]] = (await sim.build(cycle_anchor_on=MONDAY))["lines"]  # type: ignore[assignment]
        assert {ln["quantity_milli"] for ln in lines if ln["sku_id"] == 20} == {packs * 1000}


# -- changes around a cart that is already in the store ------------------------------------------


async def test_new_allergy_empties_the_cart_and_silences_the_dinner(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await two_product_dinner(sim, day(1))
        await sim.build_and_sync(cycle_anchor_on=MONDAY)
        product = get_sku_by_id(sim.services.db, SkuId(167))
        assert product is not None
        await sim.services.inventory.manage_rule(
            authority="mcp_agent",
            kind="exclude",
            pattern=product.name,
            match_on="name",
            severity="hard",
        )
        open_slots(sim, (MONDAY, 2))
        assert (await sim.job("deadline_guard"))["failure"] == "meals.allergen_blocked"
        assert "p1167" not in await sim.cart_quantities()
        sim.goto(day(1), 16)
        await sim.job("dinner_and_thaw")
        items = [
            i.item_id
            for i in list_open_inbox_items(sim.services.db, sim.services.guards.household_id)
        ]
        assert any(i.startswith("deadline_failed:") for i in items)
        assert not any(i.startswith("dinner:") for i in items)


async def test_slot_moved_past_a_dinner_takes_its_food_out(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await two_product_dinner(sim, day(1))
        await sim.plan(MONDAY, [day(4)], person=True)
        open_slots(sim, (day(1), 2))
        await sim.job("deadline_guard")
        assert "p1167" in await sim.cart_quantities()
        sim.clock.advance(120)
        open_slots(sim, (day(3), 2))
        await sim.job("deadline_guard")
        assert "p1167" not in await sim.cart_quantities()


async def test_assistant_is_told_when_the_slot_comes_too_late(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await two_product_dinner(sim, day(1))
        await sim.plan(MONDAY, [day(5)], person=True)
        proposal = await sim.build(cycle_anchor_on=MONDAY)
        household = sim.services.guards.household_id
        ctx = McpCallContext(
            household, "test", "mcp_full", "mcp_agent", sim.clock.now(), sim.today, True, None
        )
        args = {
            "proposal_id": proposal["proposal_id"],
            "reserve_slot": True,
            "target_delivery_on": day(4).isoformat(),
        }
        data = (await _h_sync_cart(sim.services, ctx, args)).data
        assert data["dinners_missed_by_slot"] == [day(1).isoformat()]


async def test_failed_write_never_claims_what_the_household_adds_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(MONDAY, [day(k) for k in range(7)])
        proposal = await sim.build(cycle_anchor_on=MONDAY)
        first: dict[str, object] = proposal["lines"][0]  # type: ignore[index]
        assert sim.services.provider is not None
        cart = sim.services.provider.cart
        assert cart is not None

        async def refuse(_targets: object) -> None:
            raise ProviderTransientError("the store said no")

        with monkeypatch.context() as patch:
            patch.setattr(cart, "set_lines", refuse)
            with pytest.raises((ServiceError, CartGatewayError)):
                await sim.services.cart.sync_proposal(
                    proposal_id=int(str(proposal["proposal_id"])), authority="local_cli"
                )
        product = get_sku_by_id(sim.services.db, SkuId(int(str(first["sku_id"]))))
        assert product is not None
        sim.clock.advance(120)
        await sim.set_in_store(product.ref, int(str(first["quantity_milli"])))
        await sim.away(MONDAY, day(6))
        await sim.build_and_sync(cycle_anchor_on=MONDAY)
        assert set(await sim.cart_quantities()) == {product.ref}


async def test_replacement_for_a_missing_product_is_enough(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        own = await sim.services.meals.save_own_dinner(
            title="Three products", ingredients=[{"sku_id": s} for s in (1, 20, 167)]
        )
        await sim.services.meals.edit_dinner(plan_date=day(4), recipe_id=str(own["recipe_id"]))
        await sim.build_and_sync(cycle_anchor_on=MONDAY)
        ref, lines = await order_week(sim, day(1))
        sim.goto(day(1), 14)
        await sim.record_order(day(1), lines, external_ref=ref, left_out=("p1167",))
        assert skus(await sim.build(cycle_anchor_on=MONDAY), "dinner") == {167}
        sim.clock.advance(120)
        await sim.record_order(day(2), {"p1167": 1000})
        assert not to_buy(sim)


async def test_three_small_orders_buy_a_dinner_together(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        own = await sim.services.meals.save_own_dinner(
            title="Three products", ingredients=[{"sku_id": s} for s in (1, 20, 167)]
        )
        await sim.services.meals.edit_dinner(plan_date=day(4), recipe_id=str(own["recipe_id"]))
        for k, ref in enumerate(("p1001", "p1020", "p1167"), start=1):
            sim.clock.advance(120)
            await sim.record_order(day(k), {ref: 1000}, status=PurchaseStatus.PLACED)
        assert not to_buy(sim)


async def test_cooking_for_more_after_paying_buys_the_rest(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(MONDAY, [day(3)], person=True)
        await sim.build_and_sync(cycle_anchor_on=MONDAY)
        await order_week(sim, day(1))
        sim.goto(MONDAY, 13)
        upsert_household_setting(
            sim.services.db,
            household_id=sim.services.guards.household_id,
            key="recipe_portions",
            value=8,
            provenance=Provenance.STATED,
            source="mcp",
            now=sim.clock.now(),
        )
        assert to_buy(sim)[day(3)][0].portions == 4


async def test_confirmed_trip_wins_over_a_chosen_dinner(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await two_product_dinner(sim, day(3))
        await sim.plan(MONDAY, [day(5)], person=True)
        presence = sim.services.presence
        start = datetime(2027, 1, 7, tzinfo=UTC)
        trip = CalendarEvent(
            uid="trip",
            summary="Away",
            starts_at=start,
            ends_at=start + timedelta(hours=23),
            all_day=True,
        )
        upsert_calendar_events(
            sim.services.db,
            household_id=sim.services.guards.household_id,
            source_key=presence._calendar.source_key,
            events=(trip,),
            window=presence._window(sim.today),
            complete=True,
            now=sim.clock.now(),
        )
        await presence.mark_event(
            slot_date=day(3),
            occasion="away",
            calendar_uid="trip",
            classified_by=ClassifiedBy.HUMAN,
        )
        assert not {20, 167} & skus(await sim.build(cycle_anchor_on=MONDAY), "dinner")


async def test_change_in_the_second_week_of_a_long_order_is_pointed_out(tmp_path: Path) -> None:
    async with household_sim(tmp_path, ceiling="50000.00") as sim:
        await sim.plan(MONDAY, [day(k) for k in range(1, 14)], person=True)
        await sim.build_and_sync(horizon_days=14)
        await order_week(sim, day(1))
        sim.goto(MONDAY, 16)
        await two_product_dinner(sim, day(10))
        await sim.job("deadline_guard")
        items = list_open_inbox_items(sim.services.db, sim.services.guards.household_id)
        assert any(i.item_id.startswith("unbought:") for i in items)


# -- several short plans in a row -----------------------------------------------------------------


async def test_delivery_after_the_last_dinner_shops_for_the_next_ones(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(day(1), [day(1)])
        await sim.plan(day(3), [day(3), day(4)])
        await sim.build_and_sync()
        sim.goto(day(1), 15)
        open_slots(sim, (day(2), 3))
        assert target(sim).cycle.anchor_on == day(3)
        await sim.job("deadline_guard")
        in_cart = await sim.cart_quantities()
        assert in_cart
        sim.goto(day(2), 8)
        await sim.build_and_sync()
        assert (await sim.cart_quantities()).keys() == in_cart.keys()


async def test_week_with_all_dinners_past_gives_way_to_the_next(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(MONDAY, [day(k) for k in range(4)])
        await sim.plan(day(7), [day(k) for k in range(7, 11)])
        await sim.build_and_sync()
        sim.goto(day(3))
        assert (await sim.build())["cycle_id"] == MONDAY.isoformat()
        sim.goto(day(4))
        assert (await sim.build())["cycle_id"] == day(7).isoformat()


async def test_cart_filled_again_after_emptying_is_not_held_back_later(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(MONDAY, [MONDAY, day(1)])
        await sim.plan(day(3), [day(3), day(4)])
        await sim.build_and_sync()
        await sim.empty_cart()
        sim.clock.advance(60)
        _proposal, held = await sim.build_and_sync("mcp_agent")
        assert held["status"] == "blocked_mass_empty"
        await sim.build_and_sync("local_cli")
        sim.goto(day(2))
        proposal, synced = await sim.build_and_sync("mcp_agent")
        assert (proposal["cycle_id"], synced["status"]) == (day(3).isoformat(), "applied")


async def test_cart_that_filled_halfway_is_finished_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(MONDAY, [day(k) for k in range(1, 6)])
        open_slots(sim, (day(1), 3))
        assert sim.services.provider is not None
        cart = sim.services.provider.cart
        assert cart is not None
        fill = cart.set_lines

        async def break_off(targets: list[object]) -> None:
            await fill(targets[:1])  # type: ignore[arg-type]
            raise ProviderTransientError("connection lost")

        with monkeypatch.context() as patch:
            patch.setattr(cart, "set_lines", break_off)
            assert (await sim.job("deadline_guard"))["failure"]
        assert len(await sim.cart_quantities()) == 1
        sim.clock.advance(900)
        assert (await sim.job("deadline_guard"))["failure"] is None
        assert len(await sim.cart_quantities()) > 5


async def test_taking_out_the_only_product_does_not_stop_the_weekly_cart(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.services.cart.set_item_quantity(
            sku_id=SkuId(300), quantity_milli=1000, authority="mcp_agent"
        )
        await sim.empty_cart()
        sim.clock.advance(60)
        await sim.plan(MONDAY, [day(k) for k in range(5)])
        _proposal, synced = await sim.build_and_sync("mcp_agent")
        assert synced["status"] == "applied"


async def test_ordering_the_only_product_does_not_stop_the_weekly_cart(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.services.cart.set_item_quantity(
            sku_id=SkuId(300), quantity_milli=1000, authority="mcp_agent"
        )
        sim.clock.advance(120)
        await sim.record_order(day(2), {"p1300": 1000}, status=PurchaseStatus.PLACED)
        await sim.set_in_store("p1300", 0)
        await sim.plan(day(2), [day(k) for k in range(2, 7)])
        _proposal, synced = await sim.build_and_sync("mcp_agent")
        assert synced["status"] == "applied"


async def test_missing_product_in_one_of_several_small_orders_is_bought(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        own = await sim.services.meals.save_own_dinner(
            title="Three products", ingredients=[{"sku_id": s} for s in (1, 20, 167)]
        )
        await sim.services.meals.edit_dinner(plan_date=day(4), recipe_id=str(own["recipe_id"]))
        for k, ref in enumerate(("p1001", "p1020", "p1167"), start=1):
            sim.clock.advance(120)
            await sim.record_order(day(k), {ref: 1000}, left_out=(ref,) if k == 1 else ())
        assert skus(await sim.build(cycle_anchor_on=MONDAY), "dinner") == {1}


# -- longer stories --------------------------------------------------------------------------------


async def forbid(sim: HouseholdSim, pattern: str) -> dict[str, object]:
    ctx = McpCallContext(
        sim.services.guards.household_id,
        "test",
        "mcp_full",
        "mcp_agent",
        sim.clock.now(),
        sim.today,
        True,
        None,
    )
    args = {"statement_type": "rule", "match_on": "name", "severity": "hard", "pattern": pattern}
    return dict((await _h_record_household_rule(sim.services, ctx, args)).data)


def inbox(sim: HouseholdSim) -> set[str]:
    items = list_open_inbox_items(sim.services.db, sim.services.guards.household_id)
    return {i.item_id for i in items}


async def test_new_allergy_leaves_the_cart_right_away(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await two_product_dinner(sim, day(3))
        await sim.build_and_sync(cycle_anchor_on=MONDAY)
        said = await forbid(sim, "seifilet")
        assert said["cart_removed"]
        assert not said["cart_still_blocked"]
        assert "p1167" not in await sim.cart_quantities()
        assert (await forbid(sim, "Seifilet"))["rule_id"] == said["rule_id"]


async def test_new_allergy_is_pointed_out_in_a_paid_order(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await two_product_dinner(sim, day(3))
        await sim.build_and_sync(cycle_anchor_on=MONDAY)
        await order_week(sim, day(2))
        assert (await forbid(sim, "seifilet"))["open_order_blocked"]
        await sim.job("deadline_guard")
        assert any(i.startswith("blocked_order:") for i in inbox(sim))


async def test_household_is_told_which_dinner_the_delivery_misses(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await two_product_dinner(sim, day(1))
        await sim.plan(MONDAY, [day(4)], person=True)
        open_slots(sim, (day(1), 2))
        await sim.job("deadline_guard")
        sim.clock.advance(120)
        open_slots(sim, (day(2), 2))
        await sim.job("deadline_guard")
        assert f"missed_dinner:{day(1).isoformat()}" in inbox(sim)


async def test_stated_delivery_day_is_kept(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await two_product_dinner(sim, day(1))
        await sim.plan(MONDAY, [day(5)], person=True)
        await sim.build_and_sync("mcp_agent", cycle_anchor_on=MONDAY, delivery_on=day(3))
        open_slots(sim, (day(1), 2), (day(3), 50))
        assert target(sim).delivery_on == day(3)
        await sim.job("deadline_guard")
        assert "p1167" not in await sim.cart_quantities()


async def test_next_weeks_order_does_not_replace_what_is_missing_now(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await two_product_dinner(sim, day(6))
        await sim.build_and_sync(cycle_anchor_on=MONDAY)
        ref, lines = await order_week(sim, day(0))
        sim.goto(MONDAY, 16)
        await sim.record_order(MONDAY, lines, external_ref=ref, left_out=("p1167",))
        sim.goto(day(4))
        await two_product_dinner(sim, day(8))
        await sim.build_and_sync(cycle_anchor_on=day(7))
        await order_week(sim, day(6))
        assert set(to_buy(sim)) == {day(6)}


async def test_another_pack_size_keeps_the_amount(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        own = await sim.services.meals.save_own_dinner(
            title="Chicken and mince",
            ingredients=[
                {"sku_id": 175, "quantity": 800, "unit": "gram"},  # sold as 400 g
                {"sku_id": 182, "quantity": 400, "unit": "g"},
                {"sku_id": 128, "quantity": 2, "unit": "stk"},  # onions, sold as 1 kg
            ],
        )
        await sim.services.meals.edit_dinner(
            plan_date=day(2), recipe_id=str(own["recipe_id"]), portions=4
        )
        await sim.services.meals.edit_dinner(plan_date=day(2), ingredient_sku_id=SkuId(177))
        lines: list[dict[str, object]] = (await sim.build(cycle_anchor_on=MONDAY))["lines"]  # type: ignore[assignment]
        dinner = {ln["sku_id"]: ln["quantity_milli"] for ln in lines if ln["layer"] == "dinner"}
        assert dinner == {177: 1000, 182: 1000, 128: 1000}


async def test_unknown_unit_is_refused(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        with pytest.raises(ServiceError, match="Unknown unit"):
            await sim.services.meals.save_own_dinner(
                title="X", ingredients=[{"sku_id": 20, "quantity": 2, "unit": "never"}]
            )


async def test_staple_taken_out_before_paying_stays_out(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(day(1), [day(k) for k in range(1, 8)])
        proposal, _synced = await sim.build_and_sync()
        staple = min(skus(proposal, "staple"))
        product = get_sku_by_id(sim.services.db, SkuId(staple))
        assert product is not None
        await sim.set_in_store(product.ref, 0)
        ref, lines = await order_week(sim, day(1))
        sim.goto(day(1), 14)
        await sim.record_order(day(1), lines, external_ref=ref)
        sim.goto(day(1), 20)
        assert staple not in skus(await sim.build(), "staple")


# -- last review -----------------------------------------------------------------------------------


async def test_order_moved_past_the_dinner_no_longer_feeds_it(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await two_product_dinner(sim, day(3))
        await sim.build_and_sync(cycle_anchor_on=day(0))
        ref, lines = await order_week(sim, day(1))
        sim.goto(day(0), 14)
        await sim.services.meals.edit_dinner(plan_date=day(3), portions=8)
        assert to_buy(sim)[day(3)][0].portions == 4
        await sim.record_order(day(4), lines, status=PurchaseStatus.PLACED, external_ref=ref)
        assert to_buy(sim)[day(3)][0].portions == 8


async def test_new_round_ends_where_the_next_planned_one_starts(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(day(0), [day(0)], person=True)
        await sim.build_and_sync()
        await sim.plan(day(6), [day(6), day(7)], person=True)
        sim.goto(day(0), 15)
        open_slots(sim, (day(1), 3))
        cycle = target(sim).cycle
        assert (cycle.anchor_on, cycle.horizon_days) == (day(1), 5)
        acted = await sim.job("deadline_guard")
        assert acted["fallback"] is not None
        rows = sim.plan_rows()
        assert len({day(k).isoformat() for k in range(1, 6)} & rows.keys()) >= 3
        assert rows[day(6).isoformat()]["cycle_anchor_on"] == day(6).isoformat()
        dinner_lines = sim.services.db.connection.execute(
            "SELECT COUNT(*) FROM proposal_lines WHERE proposal_id = ? AND layer = 'dinner'",
            (acted["proposal_id"],),
        ).fetchone()
        assert dinner_lines[0] > 0


@pytest.mark.parametrize("is_added_first", [True, False])
async def test_pack_from_a_list_leaves_the_rest_of_the_need(
    tmp_path: Path, is_added_first: bool
) -> None:
    async with household_sim(tmp_path) as sim:
        own = await sim.services.meals.save_own_dinner(
            title="Three packs", ingredients=[{"sku_id": 20, "quantity": 3, "unit": "pack"}]
        )
        await sim.services.meals.edit_dinner(
            plan_date=day(3), recipe_id=own["recipe_id"], portions=4
        )
        if not is_added_first:
            await sim.build_and_sync()
        assert sim.services.provider is not None
        assert sim.services.provider.cart is not None
        await sim.services.provider.cart.set_lines(
            [CartLineTarget(ref="p1020", target_quantity_milli=1000, from_list_ref="ours")]
        )
        for _ in range(3):
            sim.clock.advance(60)
            await sim.build_and_sync("mcp_agent")
            assert (await sim.cart_quantities())["p1020"] == 3000


async def test_a_few_wishes_do_not_pass_for_the_weeks_shop(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await two_product_dinner(sim, day(2))
        wishes = {f"p{1000 + k}" for k in range(2, 8)}
        for ref in wishes:
            await sim.set_in_store(ref, 1000)
        await sim.job("poll_tick")
        open_slots(sim, (day(1), 3))
        await sim.job("deadline_guard")
        assert wishes | {"p1020", "p1167"} <= (await sim.cart_quantities()).keys()


async def test_skipped_evening_does_not_shorten_the_cart_before_it(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(day(0), [day(0), day(1)], person=True)
        await sim.plan(day(3), [day(3)])
        await sim.services.meals.edit_dinner(plan_date=day(3), status="skipped")
        await sim.plan(day(7), [day(7), day(8)], person=True)
        assert (await sim.build())["horizon_days"] == 7
