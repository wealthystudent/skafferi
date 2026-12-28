# SPDX-License-Identifier: Apache-2.0

"""Performance & O(1) SQL query-count regression tests for food-selection and cooking-mode paths."""

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from skafferi.app import open_services
from skafferi.cards import render as render_card
from skafferi.cards.html import MAX_HTML_BYTES
from skafferi.clock import FixedClock, format_utc
from skafferi.config.home import Home, init_home
from skafferi.config.write import update_limits, write_starter_config
from skafferi.identity.allergens import Eu14Allergen
from skafferi.identity.ids import HouseholdId, SkuId, StoreKey
from skafferi.locale import get_locale
from skafferi.mcp import McpRuntime
from skafferi.mcp.scrub import scrub_pii, scrub_text
from skafferi.services.views import RecipeIngredientView, RecipeView
from skafferi.store.db import Database
from skafferi.store.domain_repo import (
    upsert_dinner_plan_row,
    upsert_household_member,
    upsert_household_rule,
    upsert_presence_slot,
    upsert_written_recipe,
)
from skafferi.store.sql import (
    SQL_HOUSEHOLD_TRUSTED_SKU_INSERT,
    SQL_OFFER_OBSERVATION_UPSERT,
    SQL_PURCHASE_EVENT_INSERT,
    SQL_PURCHASE_LINE_INSERT,
    SQL_RECIPES_UPSERT,
    SQL_SKU_ALLERGEN_INSERT,
    SQL_SKU_INSERT,
    SQL_SKU_SIMILAR_CANDIDATES,
    SQL_SKU_SIMILARITY_PRIOR_UPSERT,
)

_NOW = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)
_TODAY = date(2026, 11, 16)


def _seed_populated_db(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    num_orders: int = 42,
    num_recipes: int = 205,
    num_skus: int = 1520,
) -> tuple[SkuId, str]:
    now_iso = format_utc(_NOW)
    on_iso = _TODAY.isoformat()

    upsert_household_member(
        db,
        household_id=household_id,
        member_id="adult_1",
        label="Astrid",
        role="adult",
        birth_year=1988,
        portion_factor=1.0,
        diet=(),
        source="stated",
        now=_NOW,
    )
    upsert_household_rule(
        db,
        household_id=household_id,
        rule_id="hard-peanuts",
        kind="exclude",
        pattern="peanuts",
        match_on="eu14",
        eu14_code=Eu14Allergen.PEANUTS,
        severity="hard",
        allow_may_contain=False,
        source="stated",
        now=_NOW,
    )

    sku_ids: list[int] = []
    with db.transaction() as conn:
        for i in range(1, num_skus + 1):
            is_frozen = i == 2
            dept = "fish" if i % 4 == 0 or is_frozen else "produce"
            storage = "frozen" if is_frozen else "chilled"
            name = "Frossen torskefilet" if is_frozen else f"Laks filet {i}"
            concept = "frossen torskefilet" if is_frozen else f"laks filet {i % 30}"
            cur = conn.execute(
                SQL_SKU_INSERT,
                (
                    str(store_key),
                    f"sku-{i}",
                    name,
                    concept,
                    None,
                    f"70380100{i:05d}",
                    0,
                    dept,
                    storage,
                    "explicit",
                    None,
                    None,
                    None,
                    0,
                    "mass",
                    400_000,
                    "pk",
                    1,
                    None,
                    on_iso,
                    on_iso,
                    now_iso,
                    None,
                    None,
                ),
            )
            sid = int(cur.lastrowid or i)
            sku_ids.append(sid)
            conn.execute(
                SQL_OFFER_OBSERVATION_UPSERT,
                (
                    sid,
                    "",
                    on_iso,
                    "catalogue",
                    5_000 + (i % 15) * 300,
                    "NOK",
                    0,
                    1,
                    now_iso,
                    now_iso,
                ),
            )
            level = "contains" if i == 3 else "free"
            # First-party (provider) claims: a Kassal-only FREE never certifies ALLOW on its own.
            conn.execute(
                SQL_SKU_ALLERGEN_INSERT,
                (sid, "peanuts", level, "provider", "active", f"70380100{i:05d}", now_iso, now_iso),
            )

        for i in range(0, 200, 2):
            conn.execute(
                SQL_SKU_SIMILARITY_PRIOR_UPSERT,
                (sku_ids[i], sku_ids[i + 1], "concept", 0.88, now_iso),
            )

        for ord_idx in range(num_orders):
            occ_on = _TODAY - timedelta(days=(num_orders - ord_idx) * 7)
            occ_iso = format_utc(_NOW - timedelta(days=(num_orders - ord_idx) * 7))
            status = "amendable" if ord_idx == num_orders - 1 else "delivered"
            cutoff = format_utc(_NOW + timedelta(hours=6)) if status == "amendable" else None
            cur = conn.execute(
                SQL_PURCHASE_EVENT_INSERT,
                (
                    str(household_id),
                    str(store_key),
                    f"ord-{ord_idx + 1}",
                    "main_order",
                    "inferred",
                    status,
                    occ_iso,
                    occ_on.isoformat(),
                    occ_iso,
                    cutoff,
                    120_000,
                    3_900,
                    "NOK",
                    0,
                    occ_iso,
                    occ_iso if status == "delivered" else None,
                    now_iso,
                    now_iso,
                ),
            )
            pid = int(cur.lastrowid or 0)
            for j in range(10):
                sid = sku_ids[(ord_idx * 7 + j) % 200]
                conn.execute(
                    SQL_PURCHASE_LINE_INSERT,
                    (pid, sid, f"Vare {sid}", 1_000, 5_000, "NOK", 0, None),
                )

        for r_idx in range(1, num_recipes + 1):
            rid = f"fixture:rec-{r_idx}"
            ings = [
                {
                    "sku_id": sku_ids[1]
                    if ing_i == 0 and r_idx % 2 == 1
                    else sku_ids[(r_idx + ing_i) % 100],
                    "name": f"Ingrediens {ing_i + 1}",
                    "display_amount": f"{(ing_i + 1) * 100} g",
                    "portion_quantity_milli": 250,
                    "is_basic": ing_i >= 7,
                    "group_label": "Basis" if ing_i >= 7 else "Hoved",
                }
                for ing_i in range(9)
            ]
            # Recipe 1 includes SKU 3 (contains peanuts) to verify allergy_notes surfacing.
            if r_idx == 1:
                ings[1]["sku_id"] = sku_ids[2]
            conn.execute(
                SQL_RECIPES_UPSERT,
                (
                    str(household_id),
                    rid,
                    "fixture",
                    f"rec-{r_idx}",
                    f"Ovnsbakt laks #{r_idx}",
                    None,
                    "Fixture",
                    25,
                    json.dumps(ings, ensure_ascii=False),
                    json.dumps(["hverdag"]),
                    4.0,
                    4.0,
                    None,
                    "Original kort tekst",
                    json.dumps(["Steg 1", "Steg 2"]),
                    json.dumps(["Originalt tips"]),
                    None,
                    "Enkel",
                    None,
                    None,
                    10 if r_idx == 1 else r_idx % 5,
                    None,
                    None,
                    now_iso,
                    now_iso,
                ),
            )

    upsert_written_recipe(
        db,
        household_id=household_id,
        fingerprint="fp-rec-1",
        recipe_id="fixture:rec-1",
        portions=4.0,
        body={
            "intro": "Saftig ovnsbakt laks med sprøtt skinn og sitron.",
            "steps": [
                "Sett ovnen på 200 °C.",
                "Tørk fisken, krydre godt og stek i 12 minutter.",
            ],
            "tips": ["Avslutt med flaksalt og revet sitronskall."],
        },
        model="test",
        now=_NOW,
    )

    for day_offset in range(7):
        p_date = _TODAY + timedelta(days=day_offset)
        upsert_dinner_plan_row(
            db,
            household_id=household_id,
            plan_date=p_date,
            cycle_anchor_on=_TODAY,
            recipe_id=f"fixture:rec-{day_offset + 1}",
            status="accepted" if day_offset == 0 else "proposed",
            portions=4.0,
            chosen_by="household" if day_offset == 0 else "planner",
            now=_NOW,
        )
        upsert_presence_slot(
            db,
            household_id=household_id,
            slot_date=p_date,
            dinner_needed=True,
            adults_home=2,
            kids_home=1,
            max_prep_minutes=30,
            occasion="normal",
            confidence=0.95,
            evidence=("default",),
            source="stated",
            now=_NOW,
        )

    return SkuId(sku_ids[0]), "fixture:rec-1"


@pytest.mark.asyncio
async def test_food_selection_hot_paths_avoid_n_plus_one_and_return_rich_cards(
    tmp_path: Path,
) -> None:
    clock = FixedClock(_NOW)
    home = Home.from_root(tmp_path)
    init_home(home)
    write_starter_config(home, store="fixture")
    update_limits(
        home.config_toml,
        max_cart_amount="5000.00",
        max_mcp_calls_per_minute=5000,
    )

    with open_services(home, "rw", clock=clock) as services:
        sample_sku_id, sample_recipe_id = _seed_populated_db(
            services.db,
            household_id=services.guards.household_id,
            store_key=StoreKey("fixture"),
        )
        runtime = McpRuntime(services)

        async def _call_and_count(tool_name: str, args: dict[str, object]) -> tuple[int, object]:
            sql_count = 0

            def _trace(_stmt: str) -> None:
                nonlocal sql_count
                sql_count += 1

            services.db.connection.set_trace_callback(_trace)
            res = await runtime.dispatch_tool(
                scope="mcp_chat",
                bucket_key="tok:perf",
                token_id="perf",
                tool_name=tool_name,
                arguments=args,
            )
            services.db.connection.set_trace_callback(None)
            assert res.is_error is False, f"{tool_name} failed: {res.structured_content}"
            return sql_count, res

        # 1. search_recipes across 20 matched recipes with hard allergen rules must stay O(1) SQL.
        q_search, res_search = await _call_and_count(
            "search_recipes", {"query": "laks", "limit": 20, "include_store": False}
        )
        # The loose lookup (aliases, ingredients, categories) adds a fixed catalogue and week read.
        assert q_search <= 13, f"search_recipes regressed to {q_search} SQL queries"
        assert res_search.structured_content is not None  # type: ignore[attr-defined]
        search_rows = res_search.structured_content["results"]  # type: ignore[attr-defined]
        assert len(search_rows) == 20
        verdicts_by_id = {r["recipe_id"]: r["allergen_verdict"] for r in search_rows}
        assert verdicts_by_id["fixture:rec-1"] == "block"
        assert sum(1 for v in verdicts_by_id.values() if v == "allow") == 19

        def _has_html_attachment(res: object) -> bool:
            # The card is a page file named in render, or inline HTML when no file was written.
            render = (getattr(res, "structured_content", None) or {}).get("render")
            if isinstance(render, dict) and Path(str(render["path"])).is_file():
                return True
            return any(
                getattr(getattr(c, "resource", None), "mime_type", None) == "text/html"
                for c in getattr(res, "content", ())
            )

        # 2. get_card(week, include_html=True): single-call rich week overview with deadline & thaw.
        q_week, res_week = await _call_and_count(
            "get_card",
            {"kind": "week", "cycle_anchor_on": _TODAY.isoformat(), "include_html": True},
        )
        assert q_week <= 6, f"get_card(week) regressed to {q_week} SQL queries"
        week_data = res_week.structured_content["data"]  # type: ignore[attr-defined]
        assert week_data["deadline"] is not None
        assert week_data["days"][0]["chosen_by"] == "household"
        assert "Frossen torskefilet" in week_data["days"][0]["thaw"]
        assert _has_html_attachment(res_week)

        # 3. get_dinners(week, include_html=True): shares preloaded rows with zero duplicate SQL.
        q_din_week, res_din_week = await _call_and_count(
            "get_dinners",
            {"cycle_anchor_on": _TODAY.isoformat(), "days": 7, "include_html": True},
        )
        assert q_din_week <= 6, f"get_dinners(week) regressed to {q_din_week} SQL queries"
        assert _has_html_attachment(res_din_week)

        # 4. get_card(recipe, include_html=True): merges written_recipes, thaw, and allergy_notes.
        q_rec, res_rec = await _call_and_count(
            "get_card",
            {
                "kind": "recipe",
                "recipe_id": sample_recipe_id,
                "plan_date": _TODAY.isoformat(),
                "include_html": True,
            },
        )
        assert q_rec <= 10, f"get_card(recipe) regressed to {q_rec} SQL queries"
        rec_data = res_rec.structured_content["data"]  # type: ignore[attr-defined]
        assert "Saftig ovnsbakt laks" in rec_data["intro"]
        assert "Frossen torskefilet" in rec_data["thaw"]
        assert rec_data.get("allergy_notes"), "Expected allergy_notes for blocked ingredient"
        assert _has_html_attachment(res_rec)

        # 5. get_dinners(day, include_html=True): single-call cooking mode without double query.
        q_din_day, res_din_day = await _call_and_count(
            "get_dinners", {"plan_date": _TODAY.isoformat(), "include_html": True}
        )
        assert q_din_day <= 10, f"get_dinners(day) regressed to {q_din_day} SQL queries"
        assert _has_html_attachment(res_din_day)

        # 6. get_card(swap_picker, include_html=True): indexed, safety-filtered, with price_diff.
        q_swap, res_swap = await _call_and_count(
            "get_card",
            {
                "kind": "swap_picker",
                "replacing": "Laks filet 1",
                "sku_id": int(sample_sku_id),
                "include_html": True,
            },
        )
        assert q_swap <= 12, f"get_card(swap_picker) regressed to {q_swap} SQL queries"
        swap_opts = res_swap.structured_content["data"]["options"]  # type: ignore[attr-defined]
        assert len(swap_opts) >= 1
        assert swap_opts[0]["price_diff"] is not None
        assert _has_html_attachment(res_swap)

        # 7. get_situation: stays lean with no duplicate decommission check.
        q_sit, _ = await _call_and_count("get_situation", {})
        # The active cycle and its presence are a fixed number of reads.
        assert q_sit <= 16, f"get_situation regressed to {q_sit} SQL queries"


def test_scrub_unicode_casefold_pair_redacts_both_raw_and_html() -> None:
    labels = ("Groß", "Gross")
    raw = scrub_text("Bestilling til Groß og Gross", member_labels=labels)
    assert "Groß" not in raw
    assert "Gross" not in raw
    html_out = scrub_pii({"html": "<p>Groß &amp; Gross</p>"}, member_labels=labels)
    assert isinstance(html_out, dict)
    assert "Groß" not in str(html_out["html"])
    assert "Gross" not in str(html_out["html"])


def test_oversized_recipe_intro_preserves_allergy_warning_and_plain_text() -> None:
    loc = get_locale("nb")
    view = RecipeView(
        recipe_id="fixture:rec-big",
        title="Peanøttsalat",
        portions="4",
        minutes=15,
        difficulty="Enkel",
        intro="A" * 50_000,
        thaw=(),
        ingredients=(
            RecipeIngredientView(label="Peanøtter", amount="100 g", group="", status="bought"),
        ),
        steps=("Bland alt.",),
        tips=(),
        allergy_notes=("Peanøtter: Blokkert av hard regel",),
    )
    payload = render_card(view, locale=loc, include_html=True)
    assert payload.html is not None
    assert len(payload.html.encode("utf-8")) <= MAX_HTML_BYTES
    assert "Peanøttsalat" in payload.html
    assert "Peanøtter: Blokkert av hard regel" in payload.html
    assert "Peanøtter: Blokkert av hard regel" in payload.text


@pytest.mark.asyncio
async def test_review_regressions_readonly_card_swap_safety_portions_cutoff_and_dedup(
    tmp_path: Path,
) -> None:
    clock = FixedClock(_NOW)
    home = Home.from_root(tmp_path)
    init_home(home)
    write_starter_config(home, store="fixture")
    update_limits(home.config_toml, max_cart_amount="5000.00", max_mcp_calls_per_minute=5000)

    with open_services(home, "rw", clock=clock) as services:
        sample_sku_id, sample_recipe_id = _seed_populated_db(
            services.db,
            household_id=services.guards.household_id,
            store_key=StoreKey("fixture"),
            num_orders=2,
            num_recipes=10,
            num_skus=205,
        )
        hh_id = str(services.guards.household_id)
        now_iso = format_utc(_NOW)

        # Finding 2: Grant trust on a SKU whose GTIN changed; recipe-card read must NOT revoke it.
        peanut_row = services.db.connection.execute(
            "SELECT sku_id FROM sku WHERE name = 'Laks filet 3' LIMIT 1"
        ).fetchone()
        assert peanut_row is not None
        peanut_sid = int(peanut_row[0])
        with services.db.transaction() as conn:
            conn.execute(
                SQL_HOUSEHOLD_TRUSTED_SKU_INSERT,
                (
                    hh_id,
                    peanut_sid,
                    "peanuts",
                    "human_confirmed",
                    "unknown_only",
                    "old-gtin",
                    now_iso,
                    now_iso,
                ),
            )
            # Finding 3 & 8: Add high-score similarity priors (4 methods) to blocked peanut SKU.
            for method in ("concept", "kind_tokens", "provider_alt", "name_overlap"):
                conn.execute(
                    SQL_SKU_SIMILARITY_PRIOR_UPSERT,
                    (int(sample_sku_id), peanut_sid, method, 0.99, now_iso),
                )
            # Finding 6: Insert an expired cutoff earlier than _NOW; week card must skip it.
            conn.execute(
                SQL_PURCHASE_EVENT_INSERT,
                (
                    hh_id,
                    "fixture",
                    "order-expired",
                    "main_order",
                    "inferred",
                    "amendable",
                    format_utc(_NOW - timedelta(days=2)),
                    (_TODAY - timedelta(days=1)).isoformat(),
                    format_utc(_NOW - timedelta(days=1)),
                    format_utc(_NOW - timedelta(hours=2)),
                    10000,
                    0,
                    "NOK",
                    0,
                    format_utc(_NOW - timedelta(days=2)),
                    None,
                    now_iso,
                    now_iso,
                ),
            )

        # Finding 4: Newer 2-portion written_recipe must be ignored by 4-portion card.
        upsert_written_recipe(
            services.db,
            household_id=services.guards.household_id,
            fingerprint="fp-rec1-2p",
            recipe_id=sample_recipe_id,
            portions=2.0,
            body={"intro": "TO PORSJONER FEIL", "steps": ["Stek i 5 min."]},
            model="test",
            now=_NOW + timedelta(minutes=5),
        )
        upsert_written_recipe(
            services.db,
            household_id=services.guards.household_id,
            fingerprint="fp-rec1-4p",
            recipe_id=sample_recipe_id,
            portions=4.0,
            body={"intro": "FIRE PORSJONER OPPDATERT", "steps": ["Stek i 16 min."]},
            model="test",
            now=_NOW + timedelta(minutes=10),
        )

        runtime = McpRuntime(services)
        rec_res = await runtime.dispatch_tool(
            scope="mcp_chat",
            bucket_key="tok:reg",
            token_id="reg",
            tool_name="get_card",
            arguments={
                "kind": "recipe",
                "recipe_id": sample_recipe_id,
                "plan_date": _TODAY.isoformat(),
                "include_html": True,
            },
        )
        assert rec_res.is_error is False
        assert rec_res.structured_content["data"]["intro"] == "FIRE PORSJONER OPPDATERT"  # type: ignore[index]

        # Verify household_trusted_sku was NOT revoked by read-only get_card.
        rev_row = services.db.connection.execute(
            "SELECT revoked_at FROM household_trusted_sku WHERE household_id = ? AND sku_id = ?",
            (hh_id, peanut_sid),
        ).fetchone()
        assert rev_row is not None
        assert rev_row[0] is None

        # Finding 3: swap_picker must exclude the blocked peanut SKU despite 0.99 similarity.
        swap_res = await runtime.dispatch_tool(
            scope="mcp_chat",
            bucket_key="tok:reg",
            token_id="reg",
            tool_name="get_card",
            arguments={
                "kind": "swap_picker",
                "replacing": "Laks filet 1",
                "sku_id": int(sample_sku_id),
            },
        )
        assert swap_res.is_error is False
        swap_titles = [o["title"] for o in swap_res.structured_content["data"]["options"]]  # type: ignore[index]
        assert "Laks filet 3" not in swap_titles

        # Finding 8: SQL_SKU_SIMILAR_CANDIDATES deduplicates multiple methods per candidate SKU.
        sim_rows = services.db.connection.execute(
            SQL_SKU_SIMILAR_CANDIDATES, (int(sample_sku_id), int(sample_sku_id), "fixture", 5)
        ).fetchall()
        sim_ids = [int(r[0]) for r in sim_rows]
        assert len(sim_ids) == len(set(sim_ids))

        # Finding 6: week card skips expired cutoff and uses future cutoff.
        week_res = await runtime.dispatch_tool(
            scope="mcp_chat",
            bucket_key="tok:reg",
            token_id="reg",
            tool_name="get_card",
            arguments={"kind": "week", "cycle_anchor_on": _TODAY.isoformat()},
        )
        assert week_res.is_error is False
        assert week_res.structured_content["data"]["deadline"] is not None  # type: ignore[index]
        assert "10:00" not in str(week_res.structured_content["data"]["deadline"])  # type: ignore[index]

        # Finding 5: provider-only hit that exists locally still gets evaluated for allergens.
        from types import SimpleNamespace

        class _StubRecipes:
            async def search_recipes(self, _query: str, *, limit: int = 20) -> list[object]:
                return [SimpleNamespace(ref="rec-1", title="Provider Hit", prep_minutes=25)][:limit]

        services.meals._provider = SimpleNamespace(recipes=_StubRecipes())  # type: ignore[assignment]
        prov_rows = await services.meals.search_recipes(
            query="unmatched-local-text", limit=5, include_store=True
        )
        assert len(prov_rows) == 1
        assert prov_rows[0]["recipe_id"] == "fixture:rec-1"
        assert prov_rows[0]["allergen_verdict"] == "block"
