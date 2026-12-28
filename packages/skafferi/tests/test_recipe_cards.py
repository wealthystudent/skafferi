# SPDX-License-Identifier: Apache-2.0

"""Recipe cards: lookup, scaling, checks, allergy gates, page escaping, polish queue, MCP flow.

All data is synthetic.
"""

import json
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from household_sim import MONDAY, household_sim

from skafferi.app import open_services
from skafferi.cards.recipe_page import estimate_height, render_recipe_page, script_safe_json
from skafferi.clock import FixedClock
from skafferi.config.home import Home, init_home
from skafferi.config.write import update_limits, write_starter_config
from skafferi.identity.allergens import AllergenRuleSpec, Eu14Allergen
from skafferi.inventory.models import PantryEntry
from skafferi.mcp import McpRuntime
from skafferi.meals.recipe_card import (
    check_card,
    parse_card,
    plain_card,
    round_amount,
    show_card,
)
from skafferi.meals.recipe_lookup import LookupRecipe, find_recipes, parse_day
from skafferi.services.guards import ServiceError
from skafferi.store.domain_repo import (
    get_latest_written_recipe,
    list_open_inbox_items,
    upsert_dinner_plan_row,
    upsert_household_rule,
    upsert_pantry_entry,
    upsert_recipe,
    upsert_written_recipe,
)
from skafferi.store.recipe_cards import (
    claim_next_job,
    get_job,
    get_latest_card,
    latest_job_for_recipe,
)

# Sunday 2026-12-27, 10:00 in Oslo.
_NOW = datetime(2026, 12, 27, 9, 0, tzinfo=UTC)
_TODAY = date(2026, 12, 27)


def _card(**over: object) -> dict[str, object]:
    body: dict[str, object] = {
        "title": "Testkaker",
        "lead": "Enkle kaker til test.",
        "minutes": 30,
        "portions": 4,
        "groups": [
            {
                "name": "Røre",
                "items": [
                    {"id": "mel", "name": "hvetemel", "amount": 250, "unit": "g"},
                    {"id": "egg", "name": "egg", "amount": 2, "unit": ""},
                    {"id": "melk", "name": "melk", "amount": 3, "unit": "dl"},
                    {"id": "smor", "name": "smør", "amount": 60, "unit": "g", "note": "smeltet"},
                    {"id": "sukker", "name": "sukker", "amount": 0.75, "unit": "ss"},
                ],
            },
            {"name": "Steking", "items": [{"id": "olje", "name": "olje", "basic": True}]},
        ],
        "steps": [
            {"text": "Visp [[mel]], [[sukker]], [[egg]] og [[melk]] til en glatt røre."},
            {"text": "Rør inn [[smor:40]] og la røra hvile.", "minutes": 10},
            {
                "text": "Stek i [[smor:20]] og litt [[olje]] på middels varme.",
                "minutes": 3,
                "tip": "Snu når kantene har satt seg.",
            },
        ],
    }
    body.update(over)
    return body


# ---------------------------------------------------------------- lookup


_CATALOG = (
    LookupRecipe("r-laks", "Ovnsbakt laks med sitron", ingredients=("laks", "sitron")),
    LookupRecipe("r-torsk", "Torsk i form", ingredients=("torskefilet", "purre")),
    LookupRecipe(
        "r-pann",
        "Amerikanske pannekaker",
        recipe_type="breakfast",
        aliases=("pannekaker", "amerikanske pannekaker", "pancakes"),
        ingredients=("hvetemel", "kulturmelk", "egg"),
    ),
    LookupRecipe(
        "r-rot",
        "Ovnsbakt middag med kylling",
        ingredients=("kyllinglår", "gulrot", "pastinakk", "kålrot"),
    ),
    LookupRecipe("r-kaffe", "Kaffe på kanne", recipe_type="drink", aliases=("kaffe",)),
    LookupRecipe("r-pann-middag", "Pannekaker med syltetøy", ingredients=("hvetemel", "melk")),
    LookupRecipe("r-suppe1", "Tomatsuppe", ingredients=("tomat",)),
    LookupRecipe("r-suppe2", "Linsesuppe", ingredients=("linser",)),
)
_WEEK = {_TODAY: "r-rot", _TODAY + timedelta(days=2): "r-torsk"}


@pytest.mark.parametrize(
    ("query", "kind", "expected"),
    [
        ("today's recipe", "day", _TODAY),
        ("dagens oppskrift", "day", _TODAY),
        ("hva blir det i morgen", "day", _TODAY + timedelta(days=1)),
        ("tuesday", "day", _TODAY + timedelta(days=2)),
        ("oppskriften på tirsdag", "day", _TODAY + timedelta(days=2)),
        ("30.12", "day", date(2026, 12, 30)),
        ("30. desember", "day", date(2026, 12, 30)),
    ],
)
def test_lookup_days_in_both_languages(query: str, kind: str, expected: date) -> None:
    res = find_recipes(query, today=_TODAY, catalog=_CATALOG, week=_WEEK)
    assert res.kind == kind
    assert res.plan_date == expected


@pytest.mark.parametrize(
    ("query", "rid"),
    [
        ("the fish one this week", "r-torsk"),
        ("fiskeretten denne uka", "r-torsk"),
        ("the pancakes I make", "r-pann"),
        ("pannekakene jeg lager", "r-pann"),
        ("American pancakes", "r-pann"),
        ("root vegetables", "r-rot"),
        ("rotgrønnsaker", "r-rot"),
        ("pannekaker med syltetøy", "r-pann-middag"),
        ("salmon", "r-laks"),
        ("laks", "r-laks"),
        ("coffee", "r-kaffe"),
    ],
)
def test_lookup_words_categories_and_aliases(query: str, rid: str) -> None:
    res = find_recipes(query, today=_TODAY, catalog=_CATALOG, week=_WEEK)
    assert res.kind == "match", res
    assert res.recipe_ids == (rid,)


def test_planned_dish_wins_a_tie() -> None:
    catalog = (
        LookupRecipe("r-wok", "Nudelwok med grønnsaker og egg"),
        LookupRecipe("r-laks-wok", "Laksefilet med asiatisk pesto og nudelwok"),
    )
    res = find_recipes("nudelwok", today=_TODAY, catalog=catalog, week={_TODAY: "r-wok"})
    assert res.recipe_ids == ("r-wok",)
    assert find_recipes("nudelwok", today=_TODAY, catalog=catalog, week={}).kind == "choices"


def test_lookup_choices_and_none() -> None:
    soups = find_recipes("soup", today=_TODAY, catalog=_CATALOG, week=_WEEK)
    assert soups.kind == "choices"
    assert set(soups.recipe_ids) == {"r-suppe1", "r-suppe2"}
    fish_any_time = find_recipes("fisk", today=_TODAY, catalog=_CATALOG, week={})
    assert fish_any_time.kind == "choices"
    assert find_recipes("cinnamon rolls", today=_TODAY, catalog=_CATALOG, week=_WEEK).kind == (
        "none"
    )
    assert find_recipes("kanelboller", today=_TODAY, catalog=_CATALOG, week=_WEEK).kind == "none"


def test_named_dish_wins_over_the_day() -> None:
    # Today's dinner is the chicken; a new bake today is not that dinner.
    res = find_recipes("Jeg lager kanelboller i dag", today=_TODAY, catalog=_CATALOG, week=_WEEK)
    assert res.kind == "none"
    res = find_recipes("pancakes today", today=_TODAY, catalog=_CATALOG, week=_WEEK)
    assert res.recipe_ids == ("r-pann",)
    # The day still decides when its planned dish is what was named.
    res = find_recipes("fisken på tirsdag", today=_TODAY, catalog=_CATALOG, week=_WEEK)
    assert res.kind == "day"
    assert res.plan_date == _TODAY + timedelta(days=2)


def test_parse_day_prefers_planned_weekday() -> None:
    planned = (date(2026, 12, 25),)
    assert parse_day("fredag", today=_TODAY, plan_days=planned) == date(2026, 12, 25)
    assert parse_day("friday", today=_TODAY) == date(2027, 1, 1)
    assert parse_day("pancakes", today=_TODAY) is None


# --------------------------------------------------------------- scaling


def test_scaling_rounds_like_a_cook_and_steps_add_up() -> None:
    card = parse_card(_card())
    same = show_card(card)
    flat = {i.id: i.amount for _, items in same.groups for i in items}
    assert flat["sukker"] == "¾ ss"
    assert flat["melk"] == "3 dl"
    assert "**40 g** smør" in same.steps[1].text
    assert same.groups[0][1][3].name == "Smør, smeltet"

    big = show_card(card, 6)
    flat6 = {i.id: i.amount for _, items in big.groups for i in items}
    assert flat6["egg"] == "3"
    assert flat6["mel"] == "375 g"
    assert flat6["melk"] == "4½ dl"
    assert flat6["smor"] == "90 g"
    parts = [int(m) for s in big.steps for m in re.findall(r"\*\*(\d+) g\*\* smør", s.text)]
    assert sum(parts) == 90

    small = show_card(card, 1)
    flat1 = {i.id: i.amount for _, items in small.groups for i in items}
    assert flat1["egg"] == "1"  # whole eggs, never half
    assert flat1["mel"] == "65 g"  # 5 g steps
    assert small.portions_label == "1 porsjon"

    assert round_amount(2.4, "", "egg") == 2.0
    assert round_amount(0.37, "ts") == 0.25
    assert round_amount(7.2, "g") == 7.0


# ---------------------------------------------------------------- checks


def test_checks_catch_unused_refs_amounts_and_length() -> None:
    assert check_card(parse_card(_card())) == []
    bad = _card(
        steps=[
            {"text": "Visp [[mel]] og [[ukjent]]."},
            {"text": "Rør inn [[smor:10]]. " + "ord " * 60},
        ]
    )
    codes = {i.code for i in check_card(parse_card(bad))}
    assert {"ref", "unused", "amounts", "step_length"} <= codes


def test_allergy_check_fails_closed() -> None:
    card = parse_card(_card())
    eggs = AllergenRuleSpec("r-egg", "", match_on="eu14", eu14_code=Eu14Allergen.EGGS)
    assert any(i.code == "allergy" for i in check_card(card, hard_rules=[eggs]))
    # A garnish only named in a step still counts.
    nuts = AllergenRuleSpec("r-nut", "", match_on="eu14", eu14_code=Eu14Allergen.PEANUTS)
    sneaky = _card(
        steps=[
            *_card()["steps"],  # type: ignore[list-item]
            {"text": "Strø over hakkede peanøtter."},
        ]
    )
    assert any(i.code == "allergy" for i in check_card(parse_card(sneaky), hard_rules=[nuts]))
    # A rule that text cannot judge blocks the card instead of passing it.
    dept = AllergenRuleSpec("r-dept", "fish", match_on="dept")
    assert any(i.code == "allergy_unknown" for i in check_card(card, hard_rules=[dept]))


# ------------------------------------------------------------------ page


def test_page_escapes_script_breakouts() -> None:
    evil = _card(title="Kake </script><script>alert(1)</script>", lead='a & b "<b>"')
    page = render_recipe_page(show_card(parse_card(evil)))
    block = page.split('<script type="application/json" id="recipe">', 1)[1].split("</script>")[0]
    assert "<" not in block
    assert ">" not in block
    data = json.loads(block)
    assert data["title"].startswith("Kake </script>")
    assert "<title>Kake &lt;/script&gt;" in page
    assert "http" not in block
    assert script_safe_json({"x": "\u2028"}) == '{"x":"\\u2028"}'
    assert "default-src 'none'" in page
    assert 80 <= estimate_height(show_card(parse_card(evil))) <= 2000


# ------------------------------------------------------------- services


def _home(tmp_path: Path) -> tuple[Home, FixedClock]:
    clock = FixedClock(_NOW)
    home = Home.from_root(tmp_path)
    init_home(home)
    write_starter_config(home, store="fixture")
    update_limits(home.config_toml, max_cart_amount="5000.00")
    with open_services(home, "rw", clock=clock):
        pass
    return home, clock


def _recipe(services: object, rid: str, title: str, **kw: object) -> None:
    upsert_recipe(
        services.db,  # type: ignore[attr-defined]
        household_id=services.guards.household_id,  # type: ignore[attr-defined]
        recipe_id=rid,
        source="own",
        title=title,
        ingredients=kw.pop("ingredients", [{"name": "hvetemel", "display_amount": "250 g"}]),  # type: ignore[arg-type]
        now=_NOW,
        steps=kw.pop("steps", ["Bland alt.", "Stek."]),  # type: ignore[arg-type]
        **kw,  # type: ignore[arg-type]
    )


def test_portions_no_longer_hide_polish(tmp_path: Path) -> None:
    home, clock = _home(tmp_path)
    with open_services(home, "rw", clock=clock) as services:
        hh = services.guards.household_id
        _recipe(services, "own:wok", "Nudelwok")
        upsert_written_recipe(
            services.db,
            household_id=hh,
            fingerprint="legacy-4",
            recipe_id="own:wok",
            portions=4.0,
            body={"intro": "Polert tekst.", "steps": ["Polert steg."]},
            model="legacy",
            now=_NOW,
        )
        assert get_latest_written_recipe(services.db, hh, "own:wok", portions=3.0) is not None
        upsert_dinner_plan_row(
            services.db,
            household_id=hh,
            plan_date=_TODAY,
            cycle_anchor_on=_TODAY,
            recipe_id="own:wok",
            status="accepted",
            portions=3.0,
            chosen_by="household",
            now=_NOW,
        )
        view = services.cart.build_recipe_view(plan_date=_TODAY)
        assert view.steps == ("Polert steg.",)
        shown = services.recipes.show(query="i dag")
        assert shown.shown is not None
        assert shown.shown.steps[0].text == "Polert steg."
        assert shown.shown.portions == 3.0


@pytest.mark.asyncio
async def test_planner_rejects_non_dinners(tmp_path: Path) -> None:
    home, clock = _home(tmp_path)
    with open_services(home, "rw", clock=clock) as services:
        services.recipes.import_card(_card(), recipe_id="own:kaker", recipe_type="baking")
        assert services.recipes.recipe_type("own:kaker") == "baking"
        plan = services.meals.plan_dinners(
            cycle_anchor_on=_TODAY,
            selections=[{"plan_date": _TODAY.isoformat(), "recipe_id": "own:kaker"}],
            person_chose=False,
            actor="scheduler",
        )
        with pytest.raises(ServiceError) as exc:
            await plan
        assert exc.value.code == "meals.not_a_dinner"
        assert not services.meals._is_dinner("own:kaker")


@pytest.mark.asyncio
async def test_fallback_planner_never_picks_baking(tmp_path: Path) -> None:
    async with household_sim(tmp_path) as sim:
        services = sim.services
        rows = services.db.connection.execute("SELECT recipe_id FROM recipes").fetchall()
        ids = sorted(str(r[0]) for r in rows)
        # Every recipe but one becomes baking: only that one may be planned.
        for rid in ids[1:]:
            services.recipes.change_recipe(rid, recipe_type="baking")
        await services.meals.run_deterministic_fallback_plan(cycle_anchor_on=MONDAY)
        planned = {
            str(r[0])
            for r in services.db.connection.execute(
                "SELECT recipe_id FROM dinner_plan WHERE recipe_id IS NOT NULL"
            ).fetchall()
        }
        assert planned == {ids[0]}


def test_new_dinner_is_queued_for_polish_and_writer_saves_versions(tmp_path: Path) -> None:
    home, clock = _home(tmp_path)
    with open_services(home, "rw", clock=clock) as services:
        hh = services.guards.household_id
        _recipe(services, "own:gryte", "Gryte")
        queued = services.recipes.ensure_polished(["own:gryte"])
        assert queued == ["own:gryte"]
        assert services.recipes.ensure_polished(["own:gryte"]) == []  # already queued
        brief = services.recipes.claim()
        assert brief is not None
        assert brief.kind == "polish"
        assert "Dish: Gryte" in brief.prompt
        assert "AGENTS" not in brief.prompt
        assert len(brief.prompt) < 2000
        # A card that fails the checks is not saved.
        res = services.recipes.save_result(brief.job_id, _card(steps=[]), model="m")
        assert res["saved"] is False
        res = services.recipes.save_result(brief.job_id, _card(), model="m")
        assert res["saved"] is True
        assert get_latest_card(services.db, hh, "own:gryte") is not None
        # A permanent change makes a new version; undo brings the old one back.
        services.recipes.change_recipe("own:gryte", instruction="mindre sukker")
        edit = services.recipes.claim()
        assert edit is not None
        assert edit.kind == "edit"
        assert "mindre sukker" in edit.prompt
        services.recipes.save_result(edit.job_id, _card(title="Gryte med mindre sukker"), model="m")
        assert services.recipes.show(recipe_id="own:gryte").shown.title.endswith("sukker")  # type: ignore[union-attr]
        services.recipes.change_recipe("own:gryte", undo=True)
        assert services.recipes.show(recipe_id="own:gryte").shown.title == "Testkaker"  # type: ignore[union-attr]


def test_fallback_writer_marks_rewrite_and_failures_retry(tmp_path: Path) -> None:
    home, clock = _home(tmp_path)
    with open_services(home, "rw", clock=clock) as services:
        hh = services.guards.household_id
        _recipe(services, "own:a", "A")
        services.recipes.enqueue("own:a", "polish")
        job = services.recipes.claim()
        assert job is not None
        out = services.recipes.fail(job.job_id, "claude unavailable")
        assert out["status"] == "queued"
        assert claim_next_job(services.db, now=_NOW) is None  # backing off
        clock.advance(600)
        again = services.recipes.claim()
        assert again is not None
        assert again.job_id == job.job_id
        services.recipes.save_result(again.job_id, _card(), model="neon", fallback=True)
        stored = get_latest_card(services.db, hh, "own:a")
        assert stored is not None
        assert stored.needs_rewrite
        nxt = latest_job_for_recipe(services.db, hh, "own:a")
        assert nxt is not None
        assert nxt.kind == "rewrite"
        assert nxt.status == "queued"
        # Shown in the meantime, still in the same template.
        assert services.recipes.show(recipe_id="own:a").state == "rewrite"


def test_allergy_rule_added_later_blocks_showing(tmp_path: Path) -> None:
    home, clock = _home(tmp_path)
    with open_services(home, "rw", clock=clock) as services:
        services.recipes.import_card(_card(), recipe_id="own:k", recipe_type="baking")
        assert services.recipes.show(recipe_id="own:k").status == "shown"
        upsert_household_rule(
            services.db,
            household_id=services.guards.household_id,
            rule_id="allergy-egg",
            kind="exclude",
            pattern="egg",
            match_on="eu14",
            eu14_code=Eu14Allergen.EGGS,
            severity="hard",
            source="stated",
            now=_NOW,
        )
        blocked = services.recipes.show(recipe_id="own:k")
        assert blocked.status == "blocked"
        assert blocked.shown is None
        res = services.recipes.import_card(_card(), recipe_id="own:k2", recipe_type="baking")
        assert res["saved"] is False


@pytest.mark.asyncio
async def test_missing_line_creates_no_pending_state(tmp_path: Path) -> None:
    home, clock = _home(tmp_path)
    with open_services(home, "rw", clock=clock) as services:
        hh = services.guards.household_id
        services.recipes.import_card(
            _card(), recipe_id="own:k", recipe_type="breakfast", aliases=["testkaker"]
        )
        for concept, units in (("melk", 0), ("smør", 2000)):
            upsert_pantry_entry(
                services.db,
                household_id=hh,
                entry=PantryEntry(concept, units, 0.9, _NOW, last_confirmed_at=_NOW),
            )
        inbox_before = len(list_open_inbox_items(services.db, hh))
        q_before = services.db.connection.execute("SELECT COUNT(*) FROM questions").fetchone()[0]

        runtime = McpRuntime(services)
        res = await runtime.dispatch_tool(
            scope="mcp_chat",
            bucket_key="tok:t",
            token_id="t",
            tool_name="show_recipe",
            arguments={"query": "testkakene"},
        )
        data = res.structured_content  # type: ignore[attr-defined]
        assert res.is_error is False, data
        assert data["found"] is True
        assert data["missing"] == ["Melk"]
        assert "<" not in json.dumps(data)  # never the HTML
        page = Path(data["render"]["path"]).read_text(encoding="utf-8")
        assert '"missing":true' in page
        assert data["render"]["height"] >= 80

        assert len(list_open_inbox_items(services.db, hh)) == inbox_before
        assert (
            services.db.connection.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
            == q_before
        )
        assert latest_job_for_recipe(services.db, hh, "own:k") is None

        add = await runtime.dispatch_tool(
            scope="mcp_chat",
            bucket_key="tok:t",
            token_id="t",
            tool_name="add_missing_to_cart",
            arguments={"recipe_id": "own:k"},
        )
        added = add.structured_content  # type: ignore[attr-defined]
        assert added["added"] == []
        assert added["not_added"] == [{"name": "melk", "reason": "no known product"}]


@pytest.mark.asyncio
async def test_show_recipe_not_found_and_choices(tmp_path: Path) -> None:
    home, clock = _home(tmp_path)
    with open_services(home, "rw", clock=clock) as services:
        runtime = McpRuntime(services)
        res = await runtime.dispatch_tool(
            scope="mcp_chat",
            bucket_key="tok:t",
            token_id="t",
            tool_name="show_recipe",
            arguments={"query": "kanelboller"},
        )
        data = res.structured_content  # type: ignore[attr-defined]
        assert data["found"] is False
        assert "write_recipe" in data["next"]


# ------------------------------------------------------- review fixes


def test_allergy_checks_lead_serves_and_scoped_exemptions() -> None:
    milk = AllergenRuleSpec("r-milk", "", match_on="eu14", eu14_code=Eu14Allergen.MILK)
    cream = _card(lead="Server med pisket kremfløte.")
    assert any(i.code == "allergy" for i in check_card(parse_card(cream), hard_rules=[milk]))
    either = _card()
    either["groups"][0]["items"][3]["name"] = "melkefri margarin eller smør"  # type: ignore[index]
    assert any(i.code == "allergy" for i in check_card(parse_card(either), hard_rules=[milk]))


def test_last_step_part_is_the_exact_remainder() -> None:
    body = _card()
    body["steps"][1]["text"] = "Rør inn [[smor:2]] og la røra hvile."  # type: ignore[index]
    body["steps"][2]["text"] = "Stek i [[smor:58]] og litt [[olje]]."  # type: ignore[index]
    shown = show_card(parse_card(body), 2)
    total = next(i.amount for _, items in shown.groups for i in items if i.id == "smor")
    parts = [int(m) for s in shown.steps for m in re.findall(r"\*\*(\d+) g\*\* smør", s.text)]
    assert total == f"{sum(parts)} g"


def test_stale_job_is_retired_and_late_worker_refused(tmp_path: Path) -> None:
    home, clock = _home(tmp_path)
    with open_services(home, "rw", clock=clock) as services:
        _recipe(services, "own:a", "A")
        services.recipes.enqueue("own:a", "polish")
        first = services.recipes.claim()
        assert first is not None
        # The worker crashes; meanwhile the user asks for a change.
        services.recipes.change_recipe("own:a", instruction="mindre salt")
        clock.advance(31 * 60)
        edit = services.recipes.claim()
        assert edit is not None
        assert edit.kind == "edit"
        assert get_job(services.db, first.job_id).status == "failed"  # type: ignore[union-attr]
        # The same job reclaimed after a crash refuses the old run's answer.
        services.recipes.fail(edit.job_id, "crash", attempt=edit.attempt)
        clock.advance(600)
        again = services.recipes.claim()
        assert again is not None
        assert again.attempt == edit.attempt + 1
        with pytest.raises(ServiceError):
            services.recipes.save_result(edit.job_id, _card(), model="m", attempt=edit.attempt)
        assert services.recipes.save_result(
            again.job_id, _card(), model="m", attempt=again.attempt
        )["saved"]


def test_legacy_recipe_view_uses_the_card_and_its_allergy_gate(tmp_path: Path) -> None:
    home, clock = _home(tmp_path)
    with open_services(home, "rw", clock=clock) as services:
        services.recipes.import_card(_card(), recipe_id="own:k", recipe_type="baking")
        view = services.cart.build_recipe_view(recipe_id="own:k")
        assert view.steps[0].startswith("Visp 250 g hvetemel")
        assert all("{" not in s for s in view.steps)
        upsert_household_rule(
            services.db,
            household_id=services.guards.household_id,
            rule_id="allergy-egg",
            kind="exclude",
            pattern="egg",
            match_on="eu14",
            eu14_code=Eu14Allergen.EGGS,
            severity="hard",
            source="stated",
            now=_NOW,
        )
        assert services.cart.build_recipe_view(recipe_id="own:k").steps == ()


@pytest.mark.asyncio
async def test_change_recipe_finishes_outside_the_turn_lock(tmp_path: Path) -> None:
    home, clock = _home(tmp_path)
    with open_services(home, "rw", clock=clock) as services:
        services.recipes.import_card(_card(), recipe_id="own:k", recipe_type="dinner")
        seen: list[bool] = []
        real_show = services.recipes.show

        def spy(**kw: object) -> object:
            seen.append(services.guards.turn_lock._async_lock.locked())
            return real_show(**kw)  # type: ignore[arg-type]

        services.recipes.show = spy  # type: ignore[method-assign]
        res = await McpRuntime(services).dispatch_tool(
            scope="mcp_chat",
            bucket_key="tok:t",
            token_id="t",
            tool_name="change_recipe",
            arguments={"recipe_id": "own:k", "type": "baking", "portions": 2},
        )
        data = res.structured_content  # type: ignore[attr-defined]
        assert data.get("found") is True, data
        assert data["changed"]["type"] == "baking"
        assert data["portions"] == 2.0
        assert seen == [False]


@pytest.mark.parametrize(
    ("query", "rid"),
    [
        ("kan jeg få se på laksen", "r-laks"),
        ("let me see the pancakes", "r-pann"),
        ("pannekakeoppskriften", "r-pann"),
        ("fiskemiddagen denne uka", "r-torsk"),
        ("frokost", "r-pann"),
        ("breakfast", "r-pann"),
    ],
)
def test_lookup_polite_phrasing_compounds_and_types(query: str, rid: str) -> None:
    res = find_recipes(query, today=_TODAY, catalog=_CATALOG, week=_WEEK)
    assert res.recipe_ids == (rid,), res


def test_lookup_dinner_question_and_false_months() -> None:
    for q in ("hva skal vi ha til middag i dag?", "what do we have for dinner tonight?"):
        assert find_recipes(q, today=_TODAY, catalog=_CATALOG, week=_WEEK).plan_date == _TODAY
    assert parse_day("dessert 2", today=_TODAY) is None
    assert parse_day("4 marinert kylling", today=_TODAY) is None
    assert parse_day("2. mai", today=_TODAY) == date(2027, 5, 2)


def test_small_scaled_parts_never_show_zero() -> None:
    body = _card()
    body["steps"][0]["text"] = "Visp [[mel]], [[sukker:0.5]], [[egg]] og [[melk]]."  # type: ignore[index]
    body["steps"][1]["text"] = "Rør inn [[smor:40]] og [[sukker:0.25]]."  # type: ignore[index]
    shown = show_card(parse_card(body), 1)
    assert all("**0" not in s.text for s in shown.steps)


# ------------------------------------------------- stored tips and render paths


@pytest.mark.parametrize(
    ("steps", "tips", "expected"),
    [
        (["Bland alt.", "Stek."], [], [None, None]),
        (["Bland alt."], ["Bruk smør."], ["Bruk smør."]),
        (
            ["Kok pasta.", "Stek reker.", "Vend sammen.", "Server."],
            ["Spar litt pastavann."],
            [None, None, None, "Spar litt pastavann."],
        ),
        (["Bland alt.", "Stek."], ["Bruk smør.", "Server varm."], [None, None]),
        (["Bland alt.", "Stek."], ["  ", "Server   varm."], [None, "Server varm."]),
    ],
)
def test_plain_card_places_stored_tips(
    steps: list[str], tips: list[str], expected: list[str | None]
) -> None:
    card = plain_card(
        title="Test",
        lead=None,
        minutes=None,
        portions=2,
        ingredients=[{"name": "pasta", "display_amount": "200 g"}],
        steps=steps,
        tips=tips,
    )
    assert [s.tip for s in card.steps] == expected
    assert render_recipe_page(show_card(card, 2))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("steps", "tips"),
    [
        (["Kok pasta.", "Stek reker.", "Vend sammen."], []),
        (["Kok pasta.", "Stek reker.", "Vend sammen."], ["Spar litt pastavann."]),
        (["Kok pasta.", "Stek reker.", "Vend sammen."], ["Spar pastavann.", "Bruk sitron."]),
    ],
)
async def test_todays_plain_recipe_shows_by_query_date_and_id(
    tmp_path: Path, steps: list[str], tips: list[str]
) -> None:
    home, clock = _home(tmp_path)
    with open_services(home, "rw", clock=clock) as services:
        hh = services.guards.household_id
        rid = "own:rekepasta"
        _recipe(services, rid, "Rekepasta", steps=steps, tips=tips)
        upsert_dinner_plan_row(
            services.db,
            household_id=hh,
            plan_date=_TODAY,
            cycle_anchor_on=_TODAY,
            recipe_id=rid,
            status="accepted",
            portions=3.0,
            chosen_by="household",
            now=_NOW,
        )
        runtime = McpRuntime(services)
        for args in (
            {"query": "dagens oppskrift"},
            {"plan_date": _TODAY.isoformat()},
            {"recipe_id": rid},
        ):
            res = await runtime.dispatch_tool(
                scope="mcp_chat",
                bucket_key="tok:t",
                token_id="t",
                tool_name="show_recipe",
                arguments=args,
            )
            data = res.structured_content  # type: ignore[attr-defined]
            assert res.is_error is False, data
            assert data["found"] is True
            text = res.content[0].text  # type: ignore[union-attr]
            assert f'"path": "{data["render"]["path"]}"' in text.splitlines()[-1]
            assert text.splitlines()[-1].startswith("html_render ")
            assert len(res.content) == 1
            page = Path(data["render"]["path"]).read_text(encoding="utf-8")
            assert "Vend sammen" in page


def test_polished_tips_on_different_steps_render() -> None:
    body = _card()
    steps = body["steps"]
    assert isinstance(steps, list)
    steps[0] = {**steps[0], "tip": "Sikt melet."}
    card = parse_card(body)
    assert [s.tip for s in card.steps] == ["Sikt melet.", None, "Snu når kantene har satt seg."]
    page = render_recipe_page(show_card(card, 4))
    assert "Sikt melet." in page
    assert "Snu når kantene" in page


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["week", "recipe", "stock_check", "swap_picker", "cart_summary"])
async def test_get_card_gives_path_in_text_without_html(tmp_path: Path, kind: str) -> None:
    home, clock = _home(tmp_path)
    with open_services(home, "rw", clock=clock) as services:
        _recipe(services, "own:k", "Testkaker")
        upsert_dinner_plan_row(
            services.db,
            household_id=services.guards.household_id,
            plan_date=_TODAY,
            cycle_anchor_on=_TODAY,
            recipe_id="own:k",
            status="accepted",
            portions=3.0,
            chosen_by="household",
            now=_NOW,
        )
        runtime = McpRuntime(services)
        args: dict[str, object] = {"kind": kind, "include_html": True}
        if kind == "recipe":
            args["recipe_id"] = "own:k"
        res = await runtime.dispatch_tool(
            scope="mcp_chat", bucket_key="tok:t", token_id="t", tool_name="get_card", arguments=args
        )
        data = res.structured_content  # type: ignore[attr-defined]
        assert res.is_error is False, data
        render = data["render"]
        assert Path(render["path"]).is_file()
        assert render["height"] >= 80
        assert render["title"]
        assert len(res.content) == 1  # no HTML copy
        line = res.content[0].text.splitlines()[-1]  # type: ignore[union-attr]
        assert json.loads(line.removeprefix("html_render ")) == {
            k: render[k] for k in ("path", "height", "title")
        }

        ro = await runtime.dispatch_tool(
            scope="mcp_read", bucket_key="tok:r", token_id="r", tool_name="get_card", arguments=args
        )
        assert ro.is_error is False
        assert "render" not in ro.structured_content  # type: ignore[operator]
        assert ro.content[1].type == "resource"  # read-only callers keep the inline HTML


@pytest.mark.asyncio
async def test_card_html_kept_when_no_file_can_be_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, clock = _home(tmp_path)
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("SKAFFERI_CARDS_DIR", str(blocker / "cards"))
    with open_services(home, "rw", clock=clock) as services:
        runtime = McpRuntime(services)
        res = await runtime.dispatch_tool(
            scope="mcp_chat",
            bucket_key="tok:t",
            token_id="t",
            tool_name="get_card",
            arguments={"kind": "week", "include_html": True},
        )
        assert res.is_error is False
        assert "render" not in res.structured_content  # type: ignore[operator]
        assert res.content[1].type == "resource"
        assert "html_render" not in res.content[0].text  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_get_dinners_and_explain_cart_write_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, clock = _home(tmp_path)
    monkeypatch.setenv("SKAFFERI_CARDS_HOST_DIR", "/host/cards")
    with open_services(home, "rw", clock=clock) as services:
        runtime = McpRuntime(services)
        for tool, args in (
            ("get_dinners", {"include_html": True}),
            ("explain_cart", {"include_html": True}),
        ):
            res = await runtime.dispatch_tool(
                scope="mcp_chat", bucket_key="tok:t", token_id="t", tool_name=tool, arguments=args
            )
            data = res.structured_content  # type: ignore[attr-defined]
            assert res.is_error is False, data
            assert data["render"]["path"].startswith("/host/cards/card-")
            assert len(res.content) == 1
            assert "/host/cards/card-" in res.content[0].text  # type: ignore[union-attr]
