# SPDX-License-Identifier: Apache-2.0

"""Skipped, partial, offset and long weeks, played through the real services."""

from __future__ import annotations

import logging
from datetime import date, timedelta
from pathlib import Path

import pytest
from household_sim import MONDAY, HouseholdSim, household_sim
from household_walk import run_walk

from skafferi.identity.ids import SkuId
from skafferi.identity.purchases import PurchaseStatus
from skafferi.mcp.server import McpRuntime
from skafferi.services.cycles import order_cadence_days
from skafferi.services.delivery import DeliveryTarget, resolve_delivery_target
from skafferi.services.guards import ServiceError
from skafferi.store.cart_repo import get_skus_by_ids

pytestmark = pytest.mark.asyncio


def day(offset: int) -> date:
    return MONDAY + timedelta(days=offset)


def names(proposal: dict[str, object], layer: str) -> set[str]:
    lines: list[dict[str, object]] = proposal["lines"]  # type: ignore[assignment]
    return {str(ln["name"]) for ln in lines if ln["layer"] == layer}


def quantities(proposal: dict[str, object]) -> dict[int, int]:
    lines: list[dict[str, object]] = proposal["lines"]  # type: ignore[assignment]
    return {int(str(ln["sku_id"])): int(str(ln["quantity_milli"])) for ln in lines}


async def to_deadline(sim: HouseholdSim, delivery: date) -> dict[str, object]:
    """Run the guard hourly, as the scheduler does, up to the evening before a delivery."""
    acted: dict[str, object] = {}
    for hour in range(11, 23):
        sim.goto(delivery - timedelta(days=1), hour)
        await sim.job("poll_tick")
        result = await sim.job("deadline_guard")
        if result.get("proposal_id") is not None or result.get("failure"):
            acted = result
    return acted


# -- skipping -------------------------------------------------------------------------------------


async def test_skipped_meal_is_not_bought_and_not_replanned(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(MONDAY, [day(k) for k in range(7)])
        full = names(await sim.build(), "dinner")
        await sim.services.meals.edit_dinner(plan_date=day(3), status="skipped")
        assert names(await sim.build(), "dinner") < full
        await sim.plan(MONDAY, [day(k) for k in range(7)])
        await sim.services.meals.run_deterministic_fallback_plan(cycle_anchor_on=MONDAY)
        assert sim.plan_rows()[day(3).isoformat()]["status"] == "skipped"


async def test_whole_week_away_buys_nothing_and_next_week_is_normal(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(MONDAY, [day(k) for k in range(7)])
        await sim.away(MONDAY, day(6))
        assert (await sim.build())["lines"] == []
        await sim.job("poll_tick")
        assert (await sim.job("deadline_guard"))["acted"] is False
        sim.goto(day(6))
        await sim.plan(day(7), [day(k) for k in range(7, 14)])
        proposal = await sim.build()
        assert proposal["cycle_id"] == day(7).isoformat()
        assert names(proposal, "dinner")
        assert names(proposal, "staple")


@pytest.mark.parametrize("kind", ["away", "covered"])
async def test_partly_absent_week_buys_only_for_the_evenings_at_home(
    tmp_path: Path, kind: str
) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(MONDAY, [day(k) for k in range(7)])
        full = names(await sim.build(), "dinner")
        await sim.away(MONDAY, day(4), kind)
        some = names(await sim.build(), "dinner")
        assert some
        assert some < full
        await sim.away(MONDAY, day(4), "normal")
        assert names(await sim.build(), "dinner") == full


async def test_several_missed_weeks_then_back(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.away(MONDAY, day(20))
        sim.goto(day(20))
        await sim.plan(day(21), [day(21), day(22), day(23)])
        proposal, synced = await sim.build_and_sync()
        assert synced["status"] == "applied"
        assert proposal["cycle_id"] == day(21).isoformat()
        assert names(proposal, "staple")


# -- weeks that start elsewhere or have another length ---------------------------------------------


async def test_offset_week_follows_the_planned_anchor(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        thursday = day(3)
        await sim.plan(thursday, [thursday + timedelta(days=k) for k in range(7)])
        situation = sim.services.inventory.get_situation()
        proposal = await sim.build()
        assert situation["cycle_anchor_on"] == thursday.isoformat() == proposal["cycle_id"]
        assert sim.services.cart.build_week_view().cycle_id == thursday.isoformat()
        assert names(proposal, "dinner")


async def test_short_week_does_not_swallow_the_next_one(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(MONDAY, [day(0), day(1), day(2)])
        await sim.plan(day(3), [day(k) for k in range(3, 10)])
        assert (await sim.build())["horizon_days"] == 3


@pytest.mark.parametrize("horizon", [10, 14, 21])
async def test_long_horizon_covers_every_dinner(tmp_path: Path, horizon: int) -> None:
    async with household_sim(tmp_path, ceiling="50000.00") as sim:
        await sim.services.inventory.manage_schedule_override(
            target_delivery_on=MONDAY, horizon_days=horizon
        )
        await sim.plan(MONDAY, [day(k) for k in range(horizon)])
        proposal = await sim.build()
        assert proposal["horizon_days"] == horizon
        await sim.services.meals.edit_dinner(plan_date=day(horizon - 1), status="dropped")
        assert proposal["lines"] != (await sim.build())["lines"]


async def test_dinners_past_a_week_extend_the_cycle(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(MONDAY, [day(k) for k in range(10)])
        assert (await sim.build())["horizon_days"] == 10


# -- the deadline guard ----------------------------------------------------------------------------


async def test_guard_fills_an_unplanned_week(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        acted = await to_deadline(sim, day(1))
        assert acted["failure"] is None
        assert len(await sim.cart_quantities()) > 5


async def test_guard_waits_while_the_next_delivery_is_far_off(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.record_order(MONDAY, {"p1001": 1000, "p1002": 1000, "p1003": 1000})
        await sim.job("poll_tick")
        assert (await sim.job("deadline_guard")).get("proposal_id") is None
        assert await sim.cart_quantities() == {}


async def test_guard_fills_the_cart_although_one_item_was_asked_for(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.services.cart.set_item_quantity(
            sku_id=SkuId(7), quantity_milli=1000, authority="local_cli"
        )
        await to_deadline(sim, day(1))
        assert len(await sim.cart_quantities()) > 5


async def test_guard_says_so_when_every_dinner_is_blocked(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        fish = await sim.services.meals.search_recipes(query="ørret", limit=1, include_store=False)
        rid = str(fish[0]["recipe_id"])
        await sim.services.meals.edit_dinner(plan_date=day(1), recipe_id=rid)
        await sim.services.meals.plan_dinners(
            cycle_anchor_on=day(1), selections=[{"plan_date": day(2).isoformat(), "recipe_id": rid}]
        )
        await sim.services.inventory.manage_rule(
            authority="mcp_agent", kind="exclude", pattern="fish", match_on="eu14", severity="hard"
        )
        acted = await to_deadline(sim, day(1))
        assert acted["failure"] == "meals.allergen_blocked"
        rows = sim.plan_rows()
        assert rows[day(1).isoformat()]["recipe_id"] == rid
        assert rows[day(2).isoformat()]["recipe_id"] != rid


# -- orders ----------------------------------------------------------------------------------------


async def test_nothing_is_bought_twice_after_a_delivery(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(MONDAY, [day(k) for k in range(7)])
        await sim.build_and_sync()
        placed = await sim.place_order(MONDAY)
        assert placed is not None
        ref, lines = placed
        sim.goto(MONDAY, 14)
        await sim.record_order(MONDAY, lines, external_ref=ref)
        assert (await sim.build())["lines"] == []
        await sim.services.meals.edit_dinner(
            plan_date=day(4), recipe_id=(await sim.recipe_ids())[-1]
        )
        proposal, synced = await sim.build_and_sync()
        assert synced["status"] == "applied"
        assert names(proposal, "dinner")
        assert not names(proposal, "staple")


async def test_early_delivery_still_counts_for_the_week(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(day(3), [day(k) for k in range(3, 10)])
        await sim.build_and_sync()
        sim.clock.advance(300)
        placed = await sim.place_order(day(2))
        assert placed is not None
        sim.goto(day(2), 14)
        await sim.record_order(day(2), placed[1], external_ref=placed[0])
        sim.goto(day(3))
        assert (await sim.build())["lines"] == []


async def test_cancelled_order_is_shopped_again(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(day(1), [day(k) for k in range(1, 8)])
        await sim.build_and_sync()
        before = await sim.cart_quantities()
        sim.clock.advance(300)
        placed = await sim.place_order(day(1))
        assert placed is not None
        sim.clock.advance(300)
        await sim.record_order(
            day(1), placed[1], status=PurchaseStatus.CANCELLED, external_ref=placed[0]
        )
        _, synced = await sim.build_and_sync("mcp_agent")
        assert synced["status"] == "applied"
        assert await sim.cart_quantities() == before


async def test_store_edits_survive_a_rebuild(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(MONDAY, [day(k) for k in range(7)])
        await sim.build_and_sync()
        cart = await sim.cart_quantities()
        gone, more = sorted(cart)[:2]
        await sim.set_in_store(gone, 0)
        await sim.set_in_store(more, cart[more] + 2000)
        for _ in range(3):
            sim.clock.advance(60)
            await sim.build_and_sync()
        after = await sim.cart_quantities()
        assert gone not in after
        assert after[more] == cart[more] + 2000


async def test_emptied_cart_waits_for_the_household(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(MONDAY, [day(k) for k in range(7)])
        await sim.build_and_sync()
        await sim.empty_cart()
        sim.clock.advance(60)
        _, agent = await sim.build_and_sync("mcp_agent")
        assert agent["status"] == "blocked_mass_empty"
        assert await sim.cart_quantities() == {}
        _, household = await sim.build_and_sync("local_cli")
        assert household["status"] == "applied"
        assert await sim.cart_quantities()


async def deliver(sim: HouseholdSim, delivery: date, *, left_out: tuple[str, ...] = ()) -> None:
    """Pay for the cart now and receive it on `delivery`."""
    sim.clock.advance(300)
    placed = await sim.place_order(delivery)
    assert placed is not None
    sim.goto(delivery, 17)
    await sim.record_order(delivery, placed[1], external_ref=placed[0], left_out=left_out)


async def top_up(sim: HouseholdSim, delivery: date) -> None:
    ref = f"topup-{delivery}"
    await sim.record_order(delivery, {"p1048": 1000, "p1055": 1000}, external_ref=ref)


def target(sim: HouseholdSim) -> DeliveryTarget:
    svc = sim.services
    return resolve_delivery_target(
        svc.db,
        household_id=svc.guards.household_id,
        store_key=svc.config.provider.store,
        on=sim.today,
        now=sim.clock.now(),
    )


async def test_top_up_neither_buys_the_week_nor_sets_the_rhythm(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        for k in range(4):
            await top_up(sim, day(-25 + 7 * k))
        await sim.job("daily")
        await sim.plan(day(1), [day(k) for k in range(1, 8)])
        await sim.build_and_sync()
        sim.clock.advance(300)
        await top_up(sim, day(0))
        assert (await sim.build_and_sync())[1]["status"] == "applied"
        await deliver(sim, day(1))
        svc = sim.services
        rhythm = order_cadence_days(
            svc.db,
            household_id=svc.guards.household_id,
            store_key=svc.config.provider.store,
            on=sim.today,
        )
        assert rhythm == 7.0
        sim.goto(day(4))
        await sim.job("poll_tick")
        assert target(sim).cycle.anchor_on == day(8)


@pytest.mark.parametrize("horizon", [3, 14])
async def test_next_delivery_is_due_when_the_last_one_runs_out(
    tmp_path: Path, horizon: int
) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.services.inventory.manage_schedule_override(
            target_delivery_on=day(1), horizon_days=horizon
        )
        await sim.plan(day(1), [day(1 + k) for k in range(horizon)])
        await sim.build_and_sync()
        await deliver(sim, day(1))
        sim.goto(day(horizon))
        await sim.job("poll_tick")
        assert target(sim).cycle.anchor_on == day(1 + horizon)


async def test_covered_week_gets_no_delivery(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(day(1), [day(k) for k in range(1, 8)])
        await sim.build_and_sync()
        await deliver(sim, day(1))
        await sim.away(day(8), day(14), "covered")
        for k in range(7, 12):
            sim.goto(day(k), 17)
            await sim.job("poll_tick")
            assert (await sim.job("deadline_guard"))["acted"] is False


async def test_dinners_before_the_named_delivery_are_bought_first(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        days = [day(k) for k in range(1, 5)]
        result = await sim.services.meals.plan_dinners(
            cycle_anchor_on=day(8),
            selections=[
                {"plan_date": d.isoformat(), "recipe_id": rid}
                for d, rid in zip(days, await sim.recipe_ids(4), strict=True)
            ],
        )
        assert result["earlier_cycle_dates"] == [d.isoformat() for d in days]
        proposal = await sim.build()
        assert proposal["cycle_id"] == day(1).isoformat()
        assert names(proposal, "dinner")


async def test_guard_plans_nothing_for_evenings_before_the_delivery(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(day(1), [day(k) for k in range(1, 5)])
        await sim.build_and_sync()
        sim.goto(day(5), 16)
        await sim.job("poll_tick")
        await sim.job("deadline_guard")
        assert day(5).isoformat() not in sim.plan_rows()


async def test_moving_bought_dinners_to_another_week_buys_nothing_twice(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(day(1), [day(k) for k in range(1, 8)])
        await sim.build_and_sync()
        await deliver(sim, day(1))
        sim.goto(day(2))
        await sim.plan(day(4), [day(k) for k in range(4, 8)])
        assert not names(await sim.build(), "dinner")


async def test_unpaid_short_week_is_followed_by_a_full_round(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(MONDAY, [day(0), day(1), day(2)])
        await sim.build_and_sync()
        for offset in range(4):  # nobody pays, so the delivery slips a day at a time
            sim.goto(day(offset), 17)
            await sim.job("poll_tick")
            await sim.job("deadline_guard")
        window = sim.services.cart._cycle_info(sim.today).window
        assert window.anchor_on == day(3)
        planned = [d for d in sim.plan_rows() if d > day(3).isoformat()]
        assert len(planned) >= 4
        assert len(await sim.cart_quantities()) > 10


async def test_an_evening_only_skipped_gets_no_delivery_of_its_own(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(day(1), [day(1)])
        await sim.services.meals.edit_dinner(plan_date=day(1), status="skipped")
        await sim.plan(day(7), [day(k) for k in range(7, 12)])
        proposal, synced = await sim.build_and_sync()
        assert synced["status"] == "applied"
        assert proposal["cycle_id"] == day(7).isoformat()
        assert names(proposal, "dinner")


async def test_guard_refreshes_a_cart_made_for_dinners_that_have_passed(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(day(1), [day(k) for k in range(1, 5)])
        await sim.build_and_sync()
        stale = await sim.cart_quantities()
        await to_deadline(sim, day(4))
        assert await sim.cart_quantities() != stale


async def test_dinner_nobody_bought_food_for_is_not_marked_cooked(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(day(1), [day(1), day(2)])
        await sim.build_and_sync()
        sim.goto(day(4), 16)
        await sim.job("dinner_and_thaw")
        assert {r["status"] for r in sim.plan_rows().values()} == {"proposed"}


async def test_what_the_store_left_out_is_bought_again(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(day(1), [day(3)])
        lines: list[dict[str, object]] = (await sim.build_and_sync())[0]["lines"]  # type: ignore[assignment]
        food = next(int(str(ln["sku_id"])) for ln in lines if ln["layer"] == "dinner")
        sku = get_skus_by_ids(sim.services.db, [SkuId(food)])[SkuId(food)]
        await deliver(sim, day(1), left_out=(sku.ref,))
        assert list(quantities(await sim.build())) == [food]


async def test_more_guests_after_paying_buys_only_the_extra(tmp_path: Path) -> None:
    async with household_sim(tmp_path, members=(("adult", 1.0), ("adult", 1.0))) as sim:
        await sim.plan(day(1), [day(3)])
        first = quantities((await sim.build_and_sync())[0])
        await deliver(sim, day(1))
        assert not names(await sim.build(), "dinner")
        await sim.services.presence.mark_event(slot_date=day(3), occasion="guests", adults_home=8)
        extra = await sim.build()
        assert names(extra, "dinner")
        assert set(quantities(extra)) <= set(first)


async def test_override_covers_dinners_planned_for_a_later_delivery(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(day(5), [day(5), day(6)])
        await sim.services.inventory.manage_schedule_override(
            target_delivery_on=day(1), horizon_days=10
        )
        assert names(await sim.build(), "dinner")


async def test_item_added_after_paying_does_not_hide_the_order(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.plan(day(1), [day(k) for k in range(1, 8)])
        await sim.build_and_sync()
        sim.clock.advance(300)
        assert await sim.place_order(day(2)) is not None
        sim.clock.advance(300)
        await sim.services.cart.set_item_quantity(
            sku_id=SkuId(48), quantity_milli=1000, authority="local_cli"
        )
        assert (await sim.build_and_sync("mcp_agent"))[1]["status"] == "blocked_order_placed"


async def test_new_allergy_that_empties_the_cart_is_reported(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        await sim.services.inventory.manage_rule(
            authority="mcp_agent", kind="exclude", pattern="fish", match_on="eu14", severity="hard"
        )
        assert (await to_deadline(sim, day(1)))["failure"] == "allergen.novel_unknown_ask"


async def test_dinner_without_known_products_is_pointed_out(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        found = await sim.services.meals.search_recipes(query="", limit=50, include_store=False)
        empty = next(str(r["recipe_id"]) for r in found if not r["ingredients"])
        await sim.services.meals.edit_dinner(plan_date=day(1), recipe_id=empty)
        assert (await sim.build())["dinners_without_ingredients"] == [day(1).isoformat()]


# -- people ----------------------------------------------------------------------------------------


async def test_guests_and_a_missing_adult_change_the_amounts(tmp_path: Path) -> None:
    async with household_sim(tmp_path, members=(("adult", 1.0), ("adult", 1.0))) as sim:
        await sim.plan(MONDAY, [day(k) for k in range(7)])
        usual = sum(quantities(await sim.build()).values())
        presence = sim.services.presence
        for k in range(7):
            await presence.mark_event(slot_date=day(k), occasion="guests", adults_home=6)
        assert sum(quantities(await sim.build()).values()) > usual
        for k in range(7):
            await presence.mark_event(slot_date=day(k), occasion="normal", adults_home=1)
        assert sum(quantities(await sim.build()).values()) < usual


async def test_never_again_clears_planner_evenings_only(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        meals = sim.services.meals
        rid = (await sim.recipe_ids())[0]
        await meals.plan_dinners(
            cycle_anchor_on=MONDAY,
            selections=[{"plan_date": day(k).isoformat(), "recipe_id": rid} for k in (0, 2)],
        )
        await meals.edit_dinner(plan_date=day(4), recipe_id=rid)
        sim.goto(day(1))
        result = await meals.edit_dinner(plan_date=MONDAY, rating="never")
        assert result["still_planned_dates"] == [day(4).isoformat()]
        rows = sim.plan_rows()
        assert rows[day(2).isoformat()]["status"] == "dropped"
        assert rows[day(4).isoformat()]["recipe_id"] == rid
        with pytest.raises(ServiceError, match="never wants"):
            await meals.plan_dinners(
                cycle_anchor_on=MONDAY,
                selections=[{"plan_date": day(5).isoformat(), "recipe_id": rid}],
            )


async def test_swapped_ingredient_is_the_one_that_is_bought(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        meals = sim.services.meals
        own = await meals.save_own_dinner(
            title="Two milks", ingredients=[{"sku_id": 1, "portion_quantity_milli": 500}]
        )
        rid = str(own["recipe_id"])
        for k in (0, 1):
            await meals.edit_dinner(plan_date=day(k), recipe_id=rid)
        result = await meals.edit_dinner(plan_date=MONDAY, ingredient_sku_id=SkuId(2))
        assert result["ingredient_echo"]
        bought = quantities(await sim.build())
        assert {1, 2} <= set(bought)


async def test_own_dinner_buys_a_whole_pack_each(tmp_path: Path) -> None:
    async with household_sim(tmp_path, members=(("adult", 1.0),) * 4) as sim:
        own = await sim.services.meals.save_own_dinner(
            title="Steaks", ingredients=[{"sku_id": 1, "portion_quantity_milli": 1000}]
        )
        await sim.services.meals.edit_dinner(plan_date=MONDAY, recipe_id=str(own["recipe_id"]))
        assert quantities(await sim.build())[1] >= 4000


async def test_undoing_cooked_takes_back_the_use(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        meals = sim.services.meals
        rid = (await sim.recipe_ids())[0]

        def uses() -> int:
            row = sim.services.db.connection.execute(
                "SELECT times_used FROM recipes WHERE recipe_id = ?", (rid,)
            ).fetchone()
            return int(row[0])

        before = uses()
        await meals.edit_dinner(plan_date=MONDAY, recipe_id=rid)
        await meals.edit_dinner(plan_date=MONDAY, status="cooked")
        assert uses() == before + 1
        await meals.edit_dinner(plan_date=MONDAY, status="skipped")
        assert uses() == before


# -- the assistant's door --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("plan_dinners", {"cycle_anchor_on": "2027-01-04", "selections": [{"recipe_id": "x"}]}),
        (
            "plan_dinners",
            {"cycle_anchor_on": "2027-01-04", "selections": [{"plan_date": "2027-01-04"}]},
        ),
        ("plan_dinners", {"cycle_anchor_on": "2027-01-04", "selections": [{"plan_date": "soon"}]}),
        ("save_own_dinner", {"title": "X", "ingredients": [], "base_portions": -5}),
        ("save_own_dinner", {"title": "X", "ingredients": [{"sku_id": 999999}]}),
        ("save_own_dinner", {"title": "X", "ingredients": [{"sku_id": "milk"}]}),
        ("set_cart_item", {"sku_id": 1, "quantity": float("nan")}),
        ("set_cart_item", {"sku_id": 1, "quantity": float("inf")}),
        (
            "record_household_rule",
            {"statement_type": "rule", "kind": "prefer", "pattern": "taco", "weekday": 99},
        ),
        (
            "record_household_rule",
            {"statement_type": "policy", "policy": "slow_staple", "sku_id": 424242},
        ),
        ("search_products", {"query": "melk", "limit": -5}),
        ("edit_dinner", {"plan_date": "2027-01-04", "portions": 0}),
    ],
)
async def test_bad_tool_arguments_get_a_clear_answer(
    tmp_path: Path, tool: str, arguments: dict[str, object]
) -> None:
    async with household_sim(tmp_path) as sim:
        result = await McpRuntime(sim.services).dispatch_tool(
            scope="mcp_full", bucket_key="t", token_id="t", tool_name=tool, arguments=arguments
        )
        assert result.is_error
        assert "internal_error" not in str(result)


# -- whole lives -----------------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(8))
async def test_random_household_weeks(
    tmp_path: Path, seed: int, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.ERROR)
    assert await run_walk(tmp_path, seed, days=28)
