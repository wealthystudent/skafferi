# SPDX-License-Identifier: Apache-2.0

"""Reproducible benchmark for food selection, week dinners, and cooking-mode hot paths."""

import asyncio
import json
import statistics
import tempfile
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from skafferi.app import open_services
from skafferi.clock import FixedClock, format_utc
from skafferi.config.home import Home, init_home
from skafferi.config.write import update_limits, write_starter_config
from skafferi.identity.allergens import Eu14Allergen
from skafferi.identity.ids import HouseholdId, SkuId, StoreKey
from skafferi.mcp import McpRuntime
from skafferi.store.db import Database
from skafferi.store.domain_repo import (
    create_question,
    insert_learned_lesson,
    upsert_dinner_plan_row,
    upsert_household_member,
    upsert_household_rule,
    upsert_presence_slot,
)
from skafferi.store.sql import (
    SQL_HOUSEHOLD_TRUSTED_SKU_INSERT,
    SQL_OFFER_OBSERVATION_UPSERT,
    SQL_PANTRY_CONFIRM_UPSERT,
    SQL_PURCHASE_EVENT_INSERT,
    SQL_PURCHASE_LINE_INSERT,
    SQL_RECIPES_UPSERT,
    SQL_SKU_ALLERGEN_INSERT,
    SQL_SKU_INSERT,
    SQL_SKU_SIMILARITY_PRIOR_UPSERT,
)

BENCH_NOW = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)
BENCH_TODAY = date(2026, 11, 16)


def populate_realistic_db(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    num_orders: int = 45,
    num_recipes: int = 220,
    num_skus: int = 1600,
) -> tuple[SkuId, str]:
    """Populate realistic orders, recipes, SKUs, allergens, similarity priors, and weekly plan."""
    now = BENCH_NOW
    now_iso = format_utc(now)
    on_iso = BENCH_TODAY.isoformat()

    # Household members (exercising PII scrubbing in MCP runtime)
    for idx, (mid, lbl, role) in enumerate(
        (
            ("adult_1", "Astrid", "adult"),
            ("adult_2", "Henrik", "adult"),
            ("child_1", "Oskar", "child"),
        )
    ):
        upsert_household_member(
            db,
            household_id=household_id,
            member_id=mid,
            label=lbl,
            role=role,  # type: ignore[arg-type]
            birth_year=1986 + idx * 14,
            portion_factor=1.0 if role == "adult" else 0.6,
            diet=(),
            source="stated",
            now=now,
        )

    # Hard allergen rules (exercising allergen evaluation on every recipe/product search)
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
        now=now,
    )
    upsert_household_rule(
        db,
        household_id=household_id,
        rule_id="hard-tree-nuts",
        kind="exclude",
        pattern="tree_nuts",
        match_on="eu14",
        eu14_code=Eu14Allergen.TREE_NUTS,
        severity="hard",
        allow_may_contain=False,
        source="stated",
        now=now,
    )

    depts = (
        ("fish", "chilled", "Laks filet"),
        ("fish", "frozen", "Frossen torskefilet"),
        ("meat", "chilled", "Kyllingfilet"),
        ("meat", "chilled", "Karbonadedeig"),
        ("produce", "chilled", "Brokkoli"),
        ("produce", "chilled", "Gulrot"),
        ("dairy", "chilled", "Tine Helmelk"),
        ("dairy", "chilled", "Rømme"),
        ("dry_goods", "ambient", "Fullkornspasta"),
        ("dry_goods", "ambient", "Jasminris"),
        ("dry_goods", "ambient", "Hakkede tomater"),
        ("bakery", "ambient", "Surdeigsbrød"),
    )

    sku_ids: list[int] = []
    with db.transaction() as conn:
        for i in range(1, num_skus + 1):
            dept, storage, base_name = depts[i % len(depts)]
            variant = i // len(depts) + 1
            name = f"{base_name} {variant}"
            concept = f"{base_name.lower()} {variant % 25}"
            cur = conn.execute(
                SQL_SKU_INSERT,
                (
                    str(store_key),
                    f"sku-{i}",
                    name,
                    concept,
                    "Merke" if i % 2 == 0 else None,
                    f"70380100{i:05d}",
                    0,
                    dept,
                    storage,
                    "explicit",
                    f"cat:{dept}",
                    dept,
                    base_name.lower(),
                    1 if i % 5 == 0 else 0,
                    "mass" if dept in ("fish", "meat", "produce") else "volume",
                    400_000 + (i % 6) * 100_000,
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

            # Offer observation (multiple historical observations per SKU for first 300 SKUs)
            price = 2_490 + (i % 40) * 350
            conn.execute(
                SQL_OFFER_OBSERVATION_UPSERT,
                (sid, "", on_iso, "catalogue", price, "NOK", 0, 1, now_iso, now_iso),
            )
            if i <= 300:
                prev_on = (BENCH_TODAY - timedelta(days=7)).isoformat()
                prev_iso = format_utc(now - timedelta(days=7))
                conn.execute(
                    SQL_OFFER_OBSERVATION_UPSERT,
                    (sid, "", prev_on, "order", price - 100, "NOK", 0, 1, prev_iso, prev_iso),
                )

            # Allergen claims + trust grants
            level = "contains" if i % 47 == 0 else "free"
            conn.execute(
                SQL_SKU_ALLERGEN_INSERT,
                (sid, "peanuts", level, "kassal", "active", f"70380100{i:05d}", now_iso, now_iso),
            )
            conn.execute(
                SQL_SKU_ALLERGEN_INSERT,
                (
                    sid,
                    "tree_nuts",
                    "free",
                    "kassal",
                    "active",
                    f"70380100{i:05d}",
                    now_iso,
                    now_iso,
                ),
            )
            if i % 10 == 0:
                conn.execute(
                    SQL_HOUSEHOLD_TRUSTED_SKU_INSERT,
                    (
                        str(household_id),
                        sid,
                        "peanuts",
                        "human_confirmed",
                        "unknown_only",
                        f"70380100{i:05d}",
                        now_iso,
                        "checked",
                    ),
                )

        # Similarity priors linking pairs of SKUs (exercises similarity warning checks)
        for i in range(0, min(600, len(sku_ids) - 2), 2):
            conn.execute(
                SQL_SKU_SIMILARITY_PRIOR_UPSERT,
                (sku_ids[i], sku_ids[i + 1], "concept", 0.85, now_iso),
            )
            if i + 2 < len(sku_ids):
                conn.execute(
                    SQL_SKU_SIMILARITY_PRIOR_UPSERT,
                    (sku_ids[i], sku_ids[i + 2], "name_overlap", 0.78, now_iso),
                )

        # 45 historical orders + 1 active amendable order with cutoff_at
        for ord_idx in range(num_orders):
            occ_on = BENCH_TODAY - timedelta(days=(num_orders - ord_idx) * 7)
            occ_iso = format_utc(now - timedelta(days=(num_orders - ord_idx) * 7))
            status = "amendable" if ord_idx == num_orders - 1 else "delivered"
            cutoff = format_utc(now + timedelta(hours=18)) if status == "amendable" else None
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
                    185_000,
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
            for j in range(25):
                sid = sku_ids[(ord_idx * 17 + j * 3) % 400]
                conn.execute(
                    SQL_PURCHASE_LINE_INSERT,
                    (pid, sid, f"Vare {sid}", 1_000, 4_500, "NOK", 0, None),
                )

        # 220 recipes with 10 ingredients each, steps, tips
        dish_prefixes = (
            "Ovnsbakt laks med sitron og brokkoli",
            "Kremet torskegryte med fennikel",
            "Kylling tikka masala med ris",
            "Pasta bolognese med urter",
            "Wok med kylling og sprø grønnsaker",
            "Fiskesuppe med rotgrønnsaker",
            "Laks teriyaki med sesam og agurk",
            "Taco med karbonadedeig og avokado",
            "Lasagne med salat",
            "Stekt ris med grønnsaker og egg",
        )
        for r_idx in range(1, num_recipes + 1):
            base_title = dish_prefixes[r_idx % len(dish_prefixes)]
            title = f"{base_title} #{r_idx}"
            rid = f"fixture:rec-{r_idx}"
            # Include 10 ingredients per recipe (including a frozen one on odd recipes)
            ings = []
            for ing_i in range(10):
                sid = sku_ids[(r_idx * 5 + ing_i) % 500]
                if ing_i == 0 and r_idx % 2 == 1:
                    sid = sku_ids[1]  # index 1 -> i=2 -> fish/frozen
                ings.append(
                    {
                        "sku_id": sid,
                        "name": f"Ingrediens {ing_i + 1} ({sid})",
                        "display_amount": f"{(ing_i + 1) * 50} g",
                        "portion_quantity_milli": 250,
                        "is_basic": ing_i >= 7,
                        "group_label": "Basis" if ing_i >= 7 else "Hoved",
                    }
                )
            steps = [
                "Forvarm ovnen til 200 °C og kutt alle grønnsaker i jevne biter.",
                "Tørk fisken eller kjøttet godt med kjøkkenpapir og krydre med salt og pepper.",
                "Varm opp en stekepanne med olje på middels høy varme til den er rykende varm.",
                "Stek hovedråvaren i 3-4 minutter på hver side til gyllen skorpe.",
                "Kok opp saus eller tilbehør og smak til med syre og ferske urter.",
                "La retten hvile i 3 minutter før servering og topp med sprø finish.",
            ]
            tips = [
                "Press fersk sitron over rett før servering for friskhet.",
                "Rester holder seg godt i kjøleskap i 2 dager.",
            ]
            conn.execute(
                SQL_RECIPES_UPSERT,
                (
                    str(household_id),
                    rid,
                    "fixture",
                    f"rec-{r_idx}",
                    title,
                    None,
                    "Fixture",
                    20 + (r_idx % 5) * 5,
                    json.dumps(ings, ensure_ascii=False),
                    json.dumps(["hverdag", "fisk" if "laks" in title.lower() else "kjapp"]),
                    4.0,
                    4.0,
                    None,
                    "Rask og smakfull hverdagsmiddag med gode råvarer.",
                    json.dumps(steps, ensure_ascii=False),
                    json.dumps(tips, ensure_ascii=False),
                    None,
                    "Enkel",
                    None,
                    None,
                    r_idx % 8,
                    on_iso if r_idx <= 10 else None,
                    1 if r_idx % 3 == 0 else None,
                    now_iso,
                    now_iso,
                ),
            )

        # Pantry rows
        for p_idx in range(30):
            conn.execute(
                SQL_PANTRY_CONFIRM_UPSERT,
                (
                    str(household_id),
                    f"pantry_item_{p_idx}",
                    None,
                    500 + p_idx * 100,
                    None,
                    None,
                    now_iso,
                    500 + p_idx * 100,
                    0.8,
                    now_iso,
                ),
            )

    # Plan 7 days of dinners
    statuses = ("accepted", "proposed", "accepted", "cooked", "proposed", "skipped", "proposed")
    for day_offset in range(7):
        p_date = BENCH_TODAY + timedelta(days=day_offset)
        st = statuses[day_offset]
        upsert_dinner_plan_row(
            db,
            household_id=household_id,
            plan_date=p_date,
            cycle_anchor_on=BENCH_TODAY,
            recipe_id=None if st == "skipped" else f"fixture:rec-{day_offset + 1}",
            status=st,  # type: ignore[arg-type]
            portions=None if st == "skipped" else 4.0,
            chosen_by="household" if st == "accepted" else "planner",
            now=now,
        )
        upsert_presence_slot(
            db,
            household_id=household_id,
            slot_date=p_date,
            dinner_needed=(st != "skipped"),
            adults_home=2,
            kids_home=1,
            max_prep_minutes=30 if day_offset < 5 else None,
            occasion="away" if day_offset == 5 else "normal",
            confidence=0.95,
            evidence=("default",),
            source="stated",
            now=now,
        )

    create_question(
        db,
        household_id=household_id,
        subject="pantry:melk",
        question_text="Har dere nok melk til fredag?",
        currency="NOK",
        options=("Har nok", "Lite igjen", "Tomt"),
        expected_value_minor=3500,
        now=now,
    )
    insert_learned_lesson(
        db,
        household_id=household_id,
        lesson_id="les-bench-1",
        kind="weekly_cap",
        target_table="product_policy",
        target_key="brokkoli",
        summary_reason_code="learning.lesson_filed",
        summary_params={},
        summary_text="Begrenset brokkoli til maks 2 per uke",
        evidence={},
        prior_state={},
        now=now,
    )

    return SkuId(sku_ids[0]), "fixture:rec-1"


async def run_benchmark(*, iterations: int = 25) -> dict[str, dict[str, float | int]]:
    clock = FixedClock(BENCH_NOW)
    with tempfile.TemporaryDirectory(prefix="skafferi-bench-") as tmp:
        home = Home.from_root(Path(tmp))
        init_home(home)
        write_starter_config(home, store="fixture")
        update_limits(
            home.config_toml,
            max_cart_amount="5000.00",
            max_mcp_calls_per_minute=10_000,
            max_mcp_mutations_per_minute=10_000,
        )

        with open_services(home, "rw", clock=clock) as services:
            sample_sku_id, sample_recipe_id = populate_realistic_db(
                services.db,
                household_id=services.guards.household_id,
                store_key=StoreKey("fixture"),
            )
            runtime = McpRuntime(services)

            cases: list[tuple[str, str, dict[str, object]]] = [
                (
                    "get_dinners(day, html)",
                    "get_dinners",
                    {"plan_date": BENCH_TODAY.isoformat(), "include_html": True},
                ),
                (
                    "get_dinners(week, html)",
                    "get_dinners",
                    {"cycle_anchor_on": BENCH_TODAY.isoformat(), "days": 7, "include_html": True},
                ),
                (
                    "get_card(week, html)",
                    "get_card",
                    {
                        "kind": "week",
                        "cycle_anchor_on": BENCH_TODAY.isoformat(),
                        "include_html": True,
                    },
                ),
                (
                    "get_card(recipe, html)",
                    "get_card",
                    {
                        "kind": "recipe",
                        "recipe_id": sample_recipe_id,
                        "plan_date": BENCH_TODAY.isoformat(),
                        "include_html": True,
                    },
                ),
                (
                    "search_recipes(laks, 20)",
                    "search_recipes",
                    {"query": "laks", "limit": 20, "include_store": False},
                ),
                (
                    "get_card(swap_picker, html)",
                    "get_card",
                    {
                        "kind": "swap_picker",
                        "replacing": "Laks filet 1",
                        "sku_id": int(sample_sku_id),
                        "include_html": True,
                    },
                ),
                (
                    "get_situation",
                    "get_situation",
                    {},
                ),
            ]

            bench_id = "bench"
            results: dict[str, dict[str, float | int]] = {}
            for label, tool_name, args in cases:
                # Warmup + count SQL statements on one execution
                sql_count = 0

                def _trace(_stmt: str) -> None:
                    nonlocal sql_count
                    sql_count += 1

                services.db.connection.set_trace_callback(_trace)
                res = await runtime.dispatch_tool(
                    scope="mcp_chat",
                    bucket_key="tok:bench",
                    token_id=bench_id,
                    tool_name=tool_name,
                    arguments=args,
                )
                services.db.connection.set_trace_callback(None)
                if res.is_error:
                    raise RuntimeError(f"Benchmark case {label} failed: {res.structured_content}")

                timings_ms: list[float] = []
                for _ in range(iterations):
                    t0 = time.perf_counter()
                    r = await runtime.dispatch_tool(
                        scope="mcp_chat",
                        bucket_key="tok:bench",
                        token_id=bench_id,
                        tool_name=tool_name,
                        arguments=args,
                    )
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    if r.is_error:
                        raise RuntimeError(f"Benchmark case {label} failed: {r.structured_content}")
                    timings_ms.append(dt_ms)

                timings_ms.sort()
                p50 = statistics.median(timings_ms)
                p95_idx = min(len(timings_ms) - 1, round(0.95 * (len(timings_ms) - 1)))
                p95 = timings_ms[p95_idx]
                results[label] = {
                    "sql_queries": sql_count,
                    "p50_ms": round(p50, 3),
                    "p95_ms": round(p95, 3),
                }

            return results


def main() -> int:
    res = asyncio.run(run_benchmark(iterations=30))
    print(f"{'Operation':<30} {'SQL':>6} {'p50 (ms)':>10} {'p95 (ms)':>10}")
    print("-" * 60)
    for label, stats in res.items():
        sq = stats["sql_queries"]
        p50 = stats["p50_ms"]
        p95 = stats["p95_ms"]
        print(f"{label:<30} {sq:>6} {p50:>10.3f} {p95:>10.3f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
