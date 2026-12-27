# SPDX-License-Identifier: Apache-2.0

"""Tests for photo stock checks, unified stock allocation, allergen safety, and composer wiring."""

import json
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from skafferi.app import open_services
from skafferi.clock import FixedClock, format_utc
from skafferi.composer import allocate_dinner_stock
from skafferi.config.home import Home, init_home
from skafferi.config.write import update_limits, write_starter_config
from skafferi.identity.allergens import Eu14Allergen, TrustBasis, TrustScope
from skafferi.identity.ids import HouseholdId, SkuId, StoreKey
from skafferi.identity.money import Money
from skafferi.identity.purchases import PurchaseKind, PurchaseStatus
from skafferi.identity.quantity import Dimension, Quantity
from skafferi.identity.taxonomy import CategoryMapping, Dept, Storage
from skafferi.inventory import InventorySku, PantryEntry, PantryUsage, apply_stock_report
from skafferi.mcp import McpRuntime
from skafferi.meals.models import (
    DinnerPlanEntry,
    MealSkuInfo,
    RecipeIngredient,
    RecipeRecord,
)
from skafferi.presence import PresenceCalendar
from skafferi.providers.models import ProviderPurchaseDetail, ProviderPurchaseLine
from skafferi.services.guards import ServiceError
from skafferi.store.cart_repo import upsert_sku_record
from skafferi.store.domain_repo import (
    get_pantry_entry,
    get_pantry_usage,
    grant_trusted_sku,
    list_pantry_entries,
    upsert_dinner_plan_row,
    upsert_household_rule,
    upsert_pantry_entry,
    upsert_pantry_usage,
    upsert_product_policy,
    upsert_recipe,
)
from skafferi.store.sql import (
    SQL_OFFER_OBSERVATION_UPSERT,
    SQL_PURCHASE_EVENT_INSERT,
    SQL_PURCHASE_LINE_INSERT,
)

_T0 = datetime(2026, 12, 15, 18, 0, tzinfo=UTC)  # Tuesday


def _setup_home(tmp_path: Path, clock: FixedClock, *, model: str = "m0") -> Home:
    home = Home.from_root(tmp_path)
    init_home(home)
    write_starter_config(home, store="fixture")
    if model != "m0":
        raw = home.config_toml.read_text(encoding="utf-8")
        raw += f'\n[consumption]\nmodel = "{model}"\n'
        home.config_toml.write_text(raw, encoding="utf-8")
    update_limits(home.config_toml, max_cart_amount="5000.00")
    with open_services(home, "rw", clock=clock):
        pass
    return home


def _add_sku(
    db: object,
    *,
    ref: str,
    name: str,
    dept: Dept,
    storage: Storage,
    qty: Quantity | None = None,
    price_minor: int = 3500,
    on: date = date(2026, 12, 15),
    now: datetime = _T0,
) -> SkuId:
    stored = upsert_sku_record(
        db,  # type: ignore[arg-type]
        store_key=StoreKey("fixture"),
        ref=ref,
        name=name,
        brand=None,
        gtin=None,
        gtin_restricted=False,
        mapping=CategoryMapping(
            dept=dept,
            storage=storage,
            storage_confidence="explicit",
            primary_leaf_key=dept.value,
            primary_leaf_label=dept.value,
        ),
        generic_name=name.lower(),
        is_organic=False,
        quantity=qty,
        image_url=None,
        on=on,
        now=now,
    )
    now_iso = format_utc(now)
    with db.transaction() as conn:  # type: ignore[attr-defined]
        conn.execute(
            SQL_OFFER_OBSERVATION_UPSERT,
            (
                int(stored.sku_id),
                "",
                on.isoformat(),
                "catalogue",
                price_minor,
                "NOK",
                0,
                1,
                now_iso,
                now_iso,
            ),
        )
    return stored.sku_id


def _seed_orders(
    db: object,
    *,
    household_id: HouseholdId,
    sku_id: SkuId,
    sku_name: str,
    dates: list[date],
    qty_milli: int = 1000,
    gross_minor: int = 4000,
) -> None:
    with db.transaction() as conn:  # type: ignore[attr-defined]
        for idx, d in enumerate(dates):
            iso = f"{d.isoformat()}T12:00:00Z"
            cur = conn.execute(
                SQL_PURCHASE_EVENT_INSERT,
                (
                    str(household_id),
                    "fixture",
                    f"ord-{sku_id}-{idx}",
                    "main_order",
                    "stated",
                    "delivered",
                    iso,
                    d.isoformat(),
                    iso,
                    None,
                    gross_minor,
                    0,
                    "NOK",
                    0,
                    iso,
                    iso,
                    iso,
                    iso,
                ),
            )
            pid = int(cur.lastrowid or 0)
            conn.execute(
                SQL_PURCHASE_LINE_INSERT,
                (pid, int(sku_id), sku_name, qty_milli, gross_minor, "NOK", 0, None),
            )


@pytest.mark.asyncio
async def test_provisional_photo_session_guards_and_atomic_confirm_idempotency(
    tmp_path: Path,
) -> None:
    clock = FixedClock(_T0)
    home = _setup_home(tmp_path, clock)
    with open_services(home, "rw", clock=clock) as services:
        milk_id = _add_sku(
            services.db,
            ref="milk-1",
            name="Lettmelk 1L",
            dept=Dept.DAIRY,
            storage=Storage.CHILLED,
            qty=Quantity(Dimension.VOLUME, 1_000_000, "l"),
        )
        pasta_id = _add_sku(
            services.db,
            ref="pasta-1",
            name="Spaghetti 500g",
            dept=Dept.DRY_GOODS,
            storage=Storage.AMBIENT,
            qty=Quantity(Dimension.MASS, 500_000, "g"),
        )
        runtime = McpRuntime(services)

        # 1. Provisional path MUST reject empty, discarded, units_milli=0, and image URLs.
        for bad_item in (
            {"sku_id": int(milk_id), "status": "empty"},
            {"sku_id": int(milk_id), "status": "discarded"},
            {"sku_id": int(milk_id), "status": "have_enough", "units_milli": 0},
            {"concept_key": "https://example.com/fridge.jpg", "status": "have_enough"},
        ):
            bad_res = await runtime.dispatch_tool(
                scope="mcp_chat",
                bucket_key="tok:photo",
                token_id="photo",
                tool_name="update_pantry",
                arguments={"mode": "provisional", "items": [bad_item]},
            )
            assert bad_res.is_error is True

        # 2. Valid provisional batch writes ZERO rows to pantry and deduplicates overlapping shots.
        prov = await runtime.dispatch_tool(
            scope="mcp_chat",
            bucket_key="tok:photo",
            token_id="photo",
            tool_name="update_pantry",
            arguments={
                "mode": "provisional",
                "zone": "fridge",
                "idempotency_key": "scan-turn-1",
                "items": [
                    {"sku_id": int(milk_id), "status": "have_enough", "units_milli": 2000},
                    # Overlapping second angle of same carton: must take min (1000), not sum (3000).
                    {"sku_id": int(milk_id), "status": "have_enough", "units_milli": 1000},
                    {
                        "sku_id": int(pasta_id),
                        "status": "have_enough",
                        "residual_fraction": 0.5,
                        "use_soon": True,
                    },
                    {"concept_key": "mystisk-boks", "status": "have_enough"},
                ],
            },
        )
        assert prov.is_error is False, prov.structured_content
        assert prov.structured_content is not None
        assert prov.structured_content["mode"] == "provisional"
        assert prov.structured_content["staged_count"] == 2
        assert len(prov.structured_content["unmatched"]) == 1
        # Zero live pantry mutations until confirmed.
        assert list_pantry_entries(services.db, services.guards.household_id) == {}
        staged_by_c = {it["concept_key"]: it for it in prov.structured_content["items"]}
        assert staged_by_c["lettmelk 1l"]["units_milli"] == 1000

        session_id = str(prov.structured_content["session_id"])
        base_rev = str(prov.structured_content["base_revision"])

        # 3. Confirming promotes staged items + answer override atomically with idempotency.
        clock.advance(60)
        confirm_args: dict[str, object] = {
            "mode": "confirm",
            "session_id": session_id,
            "base_revision": base_rev,
            "strict_revision": True,
            "idempotency_key": "confirm-turn-2",
            "items": [
                # Follow-up answer overrides pasta to low.
                {"sku_id": int(pasta_id), "status": "low", "use_soon": False},
            ],
        }
        c1 = await runtime.dispatch_tool(
            scope="mcp_chat",
            bucket_key="tok:photo",
            token_id="photo",
            tool_name="update_pantry",
            arguments=confirm_args,
        )
        assert c1.is_error is False, c1.structured_content
        assert c1.structured_content is not None
        assert c1.structured_content["applied_count"] == 2

        # Exact retry with same idempotency_key returns cached output cleanly.
        c2 = await runtime.dispatch_tool(
            scope="mcp_chat",
            bucket_key="tok:photo",
            token_id="photo",
            tool_name="update_pantry",
            arguments=confirm_args,
        )
        assert c2.is_error is False
        assert c2.structured_content == c1.structured_content

        # Mismatched args with same idempotency_key fail with conflict.
        c_bad = await runtime.dispatch_tool(
            scope="mcp_chat",
            bucket_key="tok:photo",
            token_id="photo",
            tool_name="update_pantry",
            arguments={**confirm_args, "strict_revision": False},
        )
        assert c_bad.is_error is True
        assert "mcp.idempotency_conflict" in str(c_bad.structured_content)

        # Verify persisted pantry state + zero photo contamination in pantry_usage.
        milk_entry = get_pantry_entry(services.db, services.guards.household_id, "lettmelk 1l")
        pasta_entry = get_pantry_entry(services.db, services.guards.household_id, "spaghetti 500g")
        assert milk_entry is not None
        assert milk_entry.estimated_units_milli == 1000
        assert milk_entry.residual_dimension is Dimension.VOLUME
        assert milk_entry.residual_amount_milli == 1_000_000
        assert pasta_entry is not None
        assert pasta_entry.estimated_units_milli == 250
        assert pasta_entry.confirmed_units_milli is None  # coarse low does NOT pin empty
        assert get_pantry_usage(services.db, services.guards.household_id, "lettmelk 1l") is None
        assert get_pantry_usage(services.db, services.guards.household_id, "spaghetti 500g") is None

        # 4. Strict revision check blocks stale confirmation when pantry changed.
        stale_confirm = await runtime.dispatch_tool(
            scope="mcp_chat",
            bucket_key="tok:photo",
            token_id="photo",
            tool_name="update_pantry",
            arguments={
                "mode": "confirm",
                "base_revision": base_rev,
                "strict_revision": True,
                "items": [{"sku_id": int(milk_id), "status": "have_enough"}],
            },
        )
        assert stale_confirm.is_error is True
        assert "pantry.revision_conflict" in str(stale_confirm.structured_content)


@pytest.mark.asyncio
async def test_chronology_guards_late_receipt_and_delayed_photo(tmp_path: Path) -> None:
    clock = FixedClock(_T0)
    home = _setup_home(tmp_path, clock)
    with open_services(home, "rw", clock=clock) as services:
        hh = services.guards.household_id
        oat_id = _add_sku(
            services.db,
            ref="oat-1",
            name="Havremelk 1L",
            dept=Dept.DAIRY,
            storage=Storage.CHILLED,
            qty=Quantity(Dimension.VOLUME, 1_000_000, "l"),
        )
        # User confirms 1 pack at _T0 (2026-12-15 18:00Z).
        await services.inventory.note_depletion(
            concept_key="havremelk 1l",
            level="have_enough",
            sku_id=oat_id,
            units_milli=1000,
        )

        # Late receipt from earlier that morning (10:00Z < 18:00Z) must NOT double-credit pantry.
        receipt = ProviderPurchaseDetail(
            external_ref="rema-old-1",
            kind_hint=PurchaseKind.RECEIPT,
            status=PurchaseStatus.SETTLED,
            ordered_at=None,
            occurred_on=date(2026, 12, 15),
            occurred_at=datetime(2026, 12, 15, 10, 0, tzinfo=UTC),
            cutoff_at=None,
            total=Money(2900, "NOK"),
            delivery_fee=Money(0, "NOK"),
            lines=(
                ProviderPurchaseLine(
                    ref="rema-oat",
                    name_at_purchase="Havremelk 1L",
                    quantity_milli=2000,
                    gross=Money(2900, "NOK"),
                    had_discount=False,
                ),
            ),
            removals=(),
            recipes=(),
            fetched_at=_T0,
        )
        await services.inventory.ingest_receipt(store_key=StoreKey("rema"), detail=receipt)
        after_receipt = get_pantry_entry(services.db, hh, "havremelk 1l")
        assert after_receipt is not None
        assert after_receipt.estimated_units_milli == 1000

        # Delayed photo taken BEFORE _T0 must be skipped as stale instead of overwriting _T0.
        delayed = await services.inventory.update_pantry_batch(
            mode="confirm",
            observed_at=_T0 - timedelta(hours=4),
            items=[{"sku_id": int(oat_id), "status": "have_enough", "units_milli": 3000}],
        )
        assert delayed["applied_count"] == 0
        assert len(delayed["skipped_stale"]) == 1  # type: ignore[arg-type]
        still_one = get_pantry_entry(services.db, hh, "havremelk 1l")
        assert still_one is not None
        assert still_one.estimated_units_milli == 1000


def test_residual_preservation_shelf_life_and_learning_isolation() -> None:
    cal = PresenceCalendar((), at=_T0)
    sku = InventorySku(
        sku_id=SkuId(1),
        store_key=StoreKey("fixture"),
        name="Fløte 3dl",
        concept_key="fløte 3dl",
        dept=Dept.DAIRY,
        storage=Storage.CHILLED,
        quantity=Quantity(Dimension.VOLUME, 300_000, "ml"),
    )
    # Aging chilled residual (22 days old > 21d) must NOT be extended on coarse preserve.
    old_entry = PantryEntry(
        concept_key="fløte 3dl",
        estimated_units_milli=1000,
        confidence=0.65,
        updated_at=_T0 - timedelta(days=22),
        residual_dimension=Dimension.VOLUME,
        residual_amount_milli=150_000,
    )
    prior_usage = PantryUsage(
        concept_key="fløte 3dl",
        dinner_factor=1.75,
        per_week_milli=500,
        observations=3,
        updated_at=_T0 - timedelta(days=22),
    )

    updated, next_u = apply_stock_report(
        old_entry,
        prior_usage,
        concept_key="fløte 3dl",
        status="have_enough",
        on=_T0.date(),
        observed_at=_T0,
        calendar=cal,
        sku=sku,
        allow_learning=False,
    )
    assert updated.residual_dimension is None
    assert updated.residual_amount_milli is None
    assert next_u is None  # photo/non-learning never touches PantryUsage

    # Regression #3: discarded + residual_action='replace' MUST raise ValueError.
    with pytest.raises(ValueError, match="residual_action='clear'"):
        apply_stock_report(
            old_entry,
            prior_usage,
            concept_key="fløte 3dl",
            status="discarded",
            on=_T0.date(),
            observed_at=_T0,
            calendar=cal,
            sku=sku,
            residual_action="replace",
        )
    # Regression #3: residual_action='replace' without explicit units/fraction MUST fail.
    with pytest.raises(ValueError, match="explicit units_milli or residual_fraction"):
        apply_stock_report(
            old_entry,
            prior_usage,
            concept_key="fløte 3dl",
            status="have_enough",
            on=_T0.date(),
            observed_at=_T0,
            calendar=cal,
            sku=sku,
            residual_action="replace",
        )
    # Regression #3: repeated preserve respects original residual_observed_at (no shelf-life reset).
    fresh_entry = PantryEntry(
        concept_key="fløte 3dl",
        estimated_units_milli=1000,
        confidence=0.85,
        updated_at=_T0 - timedelta(days=1),
        residual_dimension=Dimension.VOLUME,
        residual_amount_milli=150_000,
    )
    preserved_expired, _ = apply_stock_report(
        fresh_entry,
        prior_usage,
        concept_key="fløte 3dl",
        status="have_enough",
        on=_T0.date(),
        observed_at=_T0,
        calendar=cal,
        sku=sku,
        residual_observed_at=_T0 - timedelta(days=25),
    )
    assert preserved_expired.residual_dimension is None
    assert preserved_expired.residual_amount_milli is None

    # Explicit manual empty report trains usage AND preserves dinner_factor.
    empty_entry, trained_u = apply_stock_report(
        old_entry,
        prior_usage,
        concept_key="fløte 3dl",
        status="empty",
        on=_T0.date(),
        observed_at=_T0,
        calendar=cal,
        sku=sku,
        allow_learning=True,
        burn_per_week=0.5,
    )
    assert empty_entry.confirmed_units_milli == 0
    assert empty_entry.residual_dimension is None
    assert trained_u is not None
    assert trained_u.dinner_factor == 1.75
    assert trained_u.observations == 4

    # Discarded clears stock + residual without setting confirmed_units_milli=0.
    disc_entry, disc_u = apply_stock_report(
        old_entry,
        prior_usage,
        concept_key="fløte 3dl",
        status="discarded",
        on=_T0.date(),
        observed_at=_T0,
        calendar=cal,
        sku=sku,
        allow_learning=True,
    )
    assert disc_entry.estimated_units_milli == 0
    assert disc_entry.confirmed_units_milli is None
    assert disc_entry.residual_dimension is None
    assert disc_u is None


def test_unified_allocation_ledger_mixed_dinners_expiry_and_allergen_gate() -> None:
    cal = PresenceCalendar((), at=_T0)
    chicken_id = SkuId(10)
    pasta_id = SkuId(11)
    nut_sauce_id = SkuId(12)
    skus = {
        chicken_id: MealSkuInfo(
            sku_id=chicken_id,
            name="Kyllingfilet 400g",
            concept_key="kyllingfilet 400g",
            dept=Dept.MEAT,
            storage=Storage.CHILLED,
            quantity=Quantity(Dimension.MASS, 400_000, "g"),
        ),
        pasta_id: MealSkuInfo(
            sku_id=pasta_id,
            name="Penne 500g",
            concept_key="penne 500g",
            dept=Dept.DRY_GOODS,
            storage=Storage.AMBIENT,
            quantity=Quantity(Dimension.MASS, 500_000, "g"),
        ),
        nut_sauce_id: MealSkuInfo(
            sku_id=nut_sauce_id,
            name="Sataysaus",
            concept_key="sataysaus",
            dept=Dept.DRY_GOODS,
            storage=Storage.AMBIENT,
            quantity=Quantity(Dimension.VOLUME, 250_000, "ml"),
        ),
    }
    recipes = {
        "own-tue": RecipeRecord(
            recipe_id="own-tue",
            source="own",
            title="Kyllinggryte",
            ingredients=(
                RecipeIngredient(
                    sku_id=chicken_id, name="Kyllingfilet", portion_quantity_milli=250
                ),
            ),
        ),
        "store-wed": RecipeRecord(
            recipe_id="store-wed",
            source="oda",
            title="Kyllingpasta",
            ingredients=(
                RecipeIngredient(
                    sku_id=chicken_id, name="Kyllingfilet", portion_quantity_milli=250
                ),
                RecipeIngredient(
                    sku_id=pasta_id,
                    name="Penne",
                    portion_quantity_milli=100,
                    measure_per_portion_milli=100_000,
                ),
            ),
        ),
        "store-sun": RecipeRecord(
            recipe_id="store-sun",
            source="oda",
            title="Søndagskylling",
            ingredients=(
                RecipeIngredient(
                    sku_id=chicken_id, name="Kyllingfilet", portion_quantity_milli=250
                ),
                RecipeIngredient(sku_id=nut_sauce_id, name="Sataysaus", portion_quantity_milli=250),
            ),
        ),
    }
    plan = (
        DinnerPlanEntry(
            plan_date=date(2026, 12, 16),  # +1d (fresh)
            cycle_anchor_on=date(2026, 12, 15),
            recipe_id="own-tue",
            status="accepted",
            chosen_by="household",
            portions=4.0,
        ),
        DinnerPlanEntry(
            plan_date=date(2026, 12, 17),  # +2d (fresh, but 1 pack already consumed!)
            cycle_anchor_on=date(2026, 12, 15),
            recipe_id="store-wed",
            status="accepted",
            chosen_by="planner",
            portions=4.0,
        ),
        DinnerPlanEntry(
            plan_date=date(2026, 12, 20),  # +5d (> 3d chilled fresh ceiling!)
            cycle_anchor_on=date(2026, 12, 15),
            recipe_id="store-sun",
            status="accepted",
            chosen_by="planner",
            portions=4.0,
        ),
    )
    pantry = {
        # 1 pack chicken confirmed via photo at _T0 (2026-12-15)
        "kyllingfilet 400g": PantryEntry(
            concept_key="kyllingfilet 400g",
            estimated_units_milli=1000,
            confirmed_units_milli=1000,
            last_confirmed_at=_T0,
            confidence=0.9,
            updated_at=_T0,
        ),
        # Insufficient pasta residual (150g < 400g needed) must NOT trigger cupboard fallback.
        "penne 500g": PantryEntry(
            concept_key="penne 500g",
            estimated_units_milli=1000,
            confirmed_units_milli=1000,
            last_confirmed_at=_T0,
            residual_dimension=Dimension.MASS,
            residual_amount_milli=150_000,
            confidence=0.9,
            updated_at=_T0,
        ),
        # Photo-confirmed sauce whose SKU is NOT ALLOWed under hard peanut rule!
        "sataysaus": PantryEntry(
            concept_key="sataysaus",
            estimated_units_milli=1000,
            confirmed_units_milli=1000,
            last_confirmed_at=_T0,
            confidence=0.9,
            updated_at=_T0,
        ),
    }

    res = allocate_dinner_stock(
        plan,
        recipes,
        skus,
        cal,
        pantry=pantry,
        hard_allergen_active=True,
        allowed_sku_ids=frozenset({chicken_id, pasta_id}),  # nut_sauce_id is NOT allowed!
        photo_confirmed_concepts=frozenset({"kyllingfilet 400g", "sataysaus"}),
        stock_exact_sku={
            "kyllingfilet 400g": chicken_id,
            "sataysaus": nut_sauce_id,
        },
    )
    by_key = {(n.recipe_id, n.sku_id): n for n in res.needs}
    # Tuesday own dinner consumes the 1 chicken pack.
    assert by_key[("own-tue", chicken_id)].at_home is True
    # Wednesday store dinner MUST buy chicken (cannot double-allocate the same pack!).
    assert by_key[("store-wed", chicken_id)].at_home is False
    assert by_key[("store-wed", chicken_id)].quantity_milli == 1000
    # Insufficient residual on pasta (150g < 400g) must NOT skip purchase via cupboard fallback.
    assert by_key[("store-wed", pasta_id)].at_home is False
    # Sunday chicken (+5d > 3d fresh ceiling) AND non-ALLOWed sataysaus must stay at_home=False!
    assert by_key[("store-sun", chicken_id)].at_home is False
    assert by_key[("store-sun", nut_sauce_id)].at_home is False
    # Remaining pantry chicken has 0 units and confirmed_units_milli=None (no false forced restock).
    rem_chicken = res.remaining_pantry["kyllingfilet 400g"]
    assert rem_chicken.estimated_units_milli == 0
    assert rem_chicken.confirmed_units_milli is None


@pytest.mark.asyncio
async def test_composer_hydration_tue_to_thu_cycle_stale_sync_and_context_perf(
    tmp_path: Path,
) -> None:
    # Tuesday 19:00Z weekly plan -> Thursday 08:00Z photo stock check -> rebuild -> sync.
    tue = datetime(2026, 12, 15, 19, 0, tzinfo=UTC)
    clock = FixedClock(tue)
    home = _setup_home(tmp_path, clock, model="m0")

    with open_services(home, "rw", clock=clock) as services:
        hh = services.guards.household_id
        milk_id = _add_sku(
            services.db,
            ref="milk",
            name="Tine Lettmelk",
            dept=Dept.DAIRY,
            storage=Storage.CHILLED,
            qty=Quantity(Dimension.VOLUME, 1_000_000, "l"),
            price_minor=2400,
            on=tue.date(),
            now=tue,
        )
        oil_id = _add_sku(
            services.db,
            ref="oil",
            name="Olivenolje 500ml",
            dept=Dept.DRY_GOODS,
            storage=Storage.AMBIENT,
            qty=Quantity(Dimension.VOLUME, 500_000, "ml"),
            price_minor=11900,
            on=tue.date(),
            now=tue,
        )
        fish_id = _add_sku(
            services.db,
            ref="fish",
            name="Laks 400g",
            dept=Dept.FISH,
            storage=Storage.CHILLED,
            qty=Quantity(Dimension.MASS, 400_000, "g"),
            price_minor=9900,
            on=tue.date(),
            now=tue,
        )
        # Seed weekly milk purchases (staple) and slower olive oil purchases (stocktake candidate).
        weekly_dates = [tue.date() - timedelta(days=7 * i) for i in range(6, 0, -1)]
        _seed_orders(
            services.db,
            household_id=hh,
            sku_id=milk_id,
            sku_name="Tine Lettmelk",
            dates=weekly_dates,
        )
        slow_dates = [tue.date() - timedelta(days=d) for d in (110, 80, 50, 22)]
        _seed_orders(
            services.db,
            household_id=hh,
            sku_id=oil_id,
            sku_name="Olivenolje 500ml",
            dates=slow_dates,
            gross_minor=11900,
        )
        upsert_product_policy(
            services.db,
            household_id=hh,
            policy_id="slow:oil",
            policy="slow_staple",
            sku_id=oil_id,
            concept_pattern=None,
            weeks_per_unit=4.0,
            source="stated",
            now=tue,
        )
        upsert_recipe(
            services.db,
            household_id=hh,
            recipe_id="oda:laks-1",
            source="oda",
            title="Ovnsbakt laks",
            ingredients=[
                {
                    "sku_id": int(fish_id),
                    "name": "Laks 400g",
                    "portion_quantity_milli": 250,
                    "is_basic": False,
                }
            ],
            now=tue,
        )
        upsert_dinner_plan_row(
            services.db,
            household_id=hh,
            plan_date=date(2026, 12, 18),
            cycle_anchor_on=tue.date(),
            recipe_id="oda:laks-1",
            status="accepted",
            chosen_by="planner",
            portions=4.0,
            now=tue,
        )

        # Tuesday build includes milk staple + salmon dinner.
        prop1 = await services.cart.build_proposal(dry_run=True, actor="mcp", scope="mcp_plan")
        p1_sids = {int(str(ln["sku_id"])) for ln in prop1["lines"]}  # type: ignore[union-attr]
        assert int(milk_id) in p1_sids
        assert int(fish_id) in p1_sids
        assert prop1["cycle_id"] == tue.date().isoformat()

        # Advance to Thursday morning (2 days later, before evening cutoff).
        thu = datetime(2026, 12, 17, 8, 0, tzinfo=UTC)
        clock.advance((thu - tue).total_seconds())
        runtime = McpRuntime(services)

        # Grounding read stays fast, bounded in bytes & SQL count, and resolves Tuesday's cycle!
        sql_count = 0

        def _trace(_stmt: str) -> None:
            nonlocal sql_count
            sql_count += 1

        services.db.connection.set_trace_callback(_trace)
        t_start = time.perf_counter()
        ctx_res = await runtime.dispatch_tool(
            scope="mcp_chat",
            bucket_key="tok:ctx",
            token_id="ctx",
            tool_name="get_pantry_context",
            arguments={"storage": "all", "max_items": 100, "max_bytes": 16000},
        )
        elapsed_ms = (time.perf_counter() - t_start) * 1000.0
        services.db.connection.set_trace_callback(None)
        assert ctx_res.is_error is False, ctx_res.structured_content
        assert ctx_res.structured_content is not None
        assert sql_count <= 26, f"get_pantry_context used {sql_count} SQL queries"
        assert elapsed_ms < 250.0, f"get_pantry_context took {elapsed_ms:.1f}ms"
        payload_bytes = len(json.dumps(ctx_res.structured_content).encode("utf-8"))
        assert payload_bytes <= 20_000
        assert ctx_res.structured_content["cycle"]["cycle_anchor_on"] == tue.date().isoformat()
        # Real stocktake candidate (Olivenolje) + upcoming dinner perishable (Laks) both surfaced!
        cand_ids = {c["sku_id"] for c in ctx_res.structured_content["stocktake_candidates"]}
        assert int(oil_id) in cand_ids
        dinner_ids = {d["sku_id"] for d in ctx_res.structured_content["upcoming_dinner_needs"]}
        assert int(fish_id) in dinner_ids

        # Stock check card ALSO uses real select_stocktake_candidates with last_bought_on!
        sc_view = services.cart.build_stock_check_view()
        assert any(it.last_bought_on is not None for it in sc_view.items)

        # User confirms photo stock: 2 cartons milk at home, olive oil is low -> pantry mutated.
        clock.advance(60)
        await services.inventory.update_pantry_batch(
            mode="confirm",
            origin="photo",
            items=[
                {"sku_id": int(milk_id), "status": "have_enough", "units_milli": 2000},
                {"sku_id": int(oil_id), "status": "low"},
            ],
        )

        # Syncing Tuesday's OLD proposal after Thursday's pantry update MUST fail with stale_inputs.
        with pytest.raises(ServiceError) as exc_info:
            await services.cart.sync_proposal(
                proposal_id=int(str(prop1["proposal_id"])),
                authority="mcp_agent",
                dry_run=True,
                actor="mcp",
            )
        assert exc_info.value.code == "cart.stale_inputs"

        # Rebuilding on Thursday keeps Tuesday's cycle, suppresses milk, and replenishes low oil!
        clock.advance(60)
        prop2 = await services.cart.build_proposal(dry_run=True, actor="mcp", scope="mcp_chat")
        assert prop2["cycle_id"] == tue.date().isoformat()
        p2_sids = {int(str(ln["sku_id"])) for ln in prop2["lines"]}  # type: ignore[union-attr]
        assert int(milk_id) not in p2_sids  # suppressed by confirmed photo stock!
        assert int(oil_id) in p2_sids  # delegated slow_staple confirmed low re-enters cart!
        assert int(fish_id) in p2_sids  # dinner preserved!

        # Dry-run sync preview runs cleanly against Tuesday's active cycle on fresh proposal.
        sync_preview = await services.cart.sync_proposal(
            proposal_id=int(str(prop2["proposal_id"])),
            authority="mcp_agent",
            dry_run=True,
            actor="mcp",
        )
        assert sync_preview["cycle_id"] == tue.date().isoformat()
        assert sync_preview["proposal_id"] == prop2["proposal_id"]
        assert "applied_deltas" in sync_preview


@pytest.mark.asyncio
async def test_batch_25_items_beats_mutation_limit_and_rolls_back_atomically_on_idempotency_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FixedClock(_T0)
    home = _setup_home(tmp_path, clock)
    with open_services(home, "rw", clock=clock) as services:
        sids = [
            _add_sku(
                services.db,
                ref=f"bulk-{i}",
                name=f"Vare {i}",
                dept=Dept.DRY_GOODS,
                storage=Storage.AMBIENT,
            )
            for i in range(25)
        ]
        runtime = McpRuntime(services)

        # 1. Inject failure inside store_mcp_idempotency: entire pantry write MUST roll back!
        import skafferi.mcp.server as mcp_server_mod

        def _boom(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("simulated idempotency disk fault")

        monkeypatch.setattr(mcp_server_mod, "store_mcp_idempotency", _boom)
        failed = await runtime.dispatch_tool(
            scope="mcp_chat",
            bucket_key="tok:atomic",
            token_id="atomic",
            tool_name="update_pantry",
            arguments={
                "mode": "confirm",
                "idempotency_key": "atomic-rollback-1",
                "items": [{"sku_id": int(sids[0]), "status": "have_enough"}],
            },
        )
        assert failed.is_error is True
        # ZERO rows committed in pantry because transaction rolled back atomically!
        assert list_pantry_entries(services.db, services.guards.household_id) == {}

        # Restore real store_mcp_idempotency.
        monkeypatch.undo()

        # 2. Confirm 25 items in ONE single batch call (default max_mcp_mutations_per_minute=20).
        batch_res = await runtime.dispatch_tool(
            scope="mcp_chat",
            bucket_key="tok:atomic",
            token_id="atomic",
            tool_name="update_pantry",
            arguments={
                "mode": "confirm",
                "idempotency_key": "batch-25-ok",
                "items": [{"sku_id": int(sid), "status": "have_enough"} for sid in sids],
            },
        )
        assert batch_res.is_error is False, batch_res.structured_content
        assert batch_res.structured_content is not None
        assert batch_res.structured_content["applied_count"] == 25
        assert len(list_pantry_entries(services.db, services.guards.household_id)) == 25

        # Regression #12: failure audit row persisted in action_log AFTER transactional rollback.
        err_rows = services.db.connection.execute(
            "SELECT ok, error_code FROM action_log WHERE tool_or_job = 'update_pantry' AND ok = 0"
        ).fetchall()
        assert len(err_rows) >= 1


@pytest.mark.asyncio
async def test_review_regressions_basic_allergen_session_replay_backdated_stale_and_scope(
    tmp_path: Path,
) -> None:
    tue = datetime(2026, 12, 15, 19, 0, tzinfo=UTC)
    clock = FixedClock(tue)
    home = _setup_home(tmp_path, clock)
    with open_services(home, "rw", clock=clock) as services:
        hh = services.guards.household_id
        # Regression #1: basic ingredient MUST NOT bypass hard allergen gate.
        peanut_oil = SkuId(99)
        basic_res = allocate_dinner_stock(
            (
                DinnerPlanEntry(
                    plan_date=date(2026, 12, 16),
                    cycle_anchor_on=date(2026, 12, 15),
                    recipe_id="r-basic",
                    status="accepted",
                    chosen_by="planner",
                    portions=4.0,
                ),
            ),
            {
                "r-basic": RecipeRecord(
                    recipe_id="r-basic",
                    source="oda",
                    title="Wok",
                    ingredients=(
                        RecipeIngredient(
                            sku_id=peanut_oil,
                            name="Peanøttolje",
                            portion_quantity_milli=50,
                            is_basic=True,
                        ),
                    ),
                )
            },
            {
                peanut_oil: MealSkuInfo(
                    sku_id=peanut_oil,
                    name="Peanøttolje",
                    concept_key="peanøttolje",
                    dept=Dept.DRY_GOODS,
                    storage=Storage.AMBIENT,
                )
            },
            PresenceCalendar((), at=tue),
            hard_allergen_active=True,
            allowed_sku_ids=frozenset(),
        )
        assert basic_res.needs[0].at_home is False
        assert basic_res.needs[0].quantity_milli == 1000

        # Regression #8: stock observed AFTER dinner date MUST NOT cover earlier dinner.
        late_stock = allocate_dinner_stock(
            (
                DinnerPlanEntry(
                    plan_date=date(2026, 12, 15),
                    cycle_anchor_on=date(2026, 12, 15),
                    recipe_id="r-early",
                    status="accepted",
                    chosen_by="planner",
                    portions=4.0,
                ),
            ),
            {
                "r-early": RecipeRecord(
                    recipe_id="r-early",
                    source="own",
                    title="Tirsdag",
                    ingredients=(
                        RecipeIngredient(
                            sku_id=SkuId(1), name="Kylling", portion_quantity_milli=250
                        ),
                    ),
                )
            },
            {
                SkuId(1): MealSkuInfo(
                    sku_id=SkuId(1),
                    name="Kylling",
                    concept_key="kylling",
                    dept=Dept.MEAT,
                    storage=Storage.CHILLED,
                )
            },
            PresenceCalendar((), at=tue),
            pantry={
                "kylling": PantryEntry(
                    concept_key="kylling",
                    estimated_units_milli=2000,
                    confirmed_units_milli=2000,
                    last_confirmed_at=tue + timedelta(days=2),
                    confidence=0.9,
                    updated_at=tue + timedelta(days=2),
                )
            },
        )
        assert late_stock.needs[0].at_home is False

        # Regression #6 & #12: mcp_default blocks batch; unknown keys & caller session_id fail.
        milk_id = _add_sku(
            services.db,
            ref="m-reg",
            name="Melk",
            dept=Dept.DAIRY,
            storage=Storage.CHILLED,
            on=tue.date(),
            now=tue,
        )
        runtime = McpRuntime(services)
        denied = await runtime.dispatch_tool(
            scope="mcp_default",
            bucket_key="tok:def",
            token_id="def",
            tool_name="update_pantry",
            arguments={
                "mode": "provisional",
                "items": [{"sku_id": int(milk_id), "status": "have_enough"}],
            },
        )
        assert denied.is_error is True
        assert "mcp.scope_denied" in str(denied.structured_content)

        bad_key = await runtime.dispatch_tool(
            scope="mcp_chat",
            bucket_key="tok:chat",
            token_id="chat",
            tool_name="update_pantry",
            arguments={
                "mode": "provisional",
                "items": [{"sku_id": int(milk_id), "status": "have_enough", "ocr_dump": "secret"}],
            },
        )
        assert bad_key.is_error is True

        bad_sid = await runtime.dispatch_tool(
            scope="mcp_chat",
            bucket_key="tok:chat",
            token_id="chat",
            tool_name="update_pantry",
            arguments={
                "mode": "provisional",
                "session_id": "caller-chosen-id",
                "items": [{"sku_id": int(milk_id), "status": "have_enough"}],
            },
        )
        assert bad_sid.is_error is True

        # Regression #6: double-confirming one session with a new idempotency_key is rejected.
        prov = await runtime.dispatch_tool(
            scope="mcp_chat",
            bucket_key="tok:chat",
            token_id="chat",
            tool_name="update_pantry",
            arguments={
                "mode": "provisional",
                "items": [{"sku_id": int(milk_id), "status": "have_enough"}],
            },
        )
        assert prov.is_error is False
        assert prov.structured_content is not None
        sid_str = str(prov.structured_content["session_id"])
        ok1 = await runtime.dispatch_tool(
            scope="mcp_chat",
            bucket_key="tok:chat",
            token_id="chat",
            tool_name="update_pantry",
            arguments={"mode": "confirm", "session_id": sid_str, "idempotency_key": "conf-1"},
        )
        assert ok1.is_error is False
        replay = await runtime.dispatch_tool(
            scope="mcp_chat",
            bucket_key="tok:chat",
            token_id="chat",
            tool_name="update_pantry",
            arguments={"mode": "confirm", "session_id": sid_str, "idempotency_key": "conf-2"},
        )
        assert replay.is_error is True
        assert "pantry.session_already_confirmed" in str(replay.structured_content)

        # Regression #4: backdated Monday photo confirmed Thursday invalidates Tuesday proposal.
        cheese_id = _add_sku(
            services.db,
            ref="c-reg",
            name="Norvegia",
            dept=Dept.DAIRY,
            storage=Storage.CHILLED,
            on=tue.date(),
            now=tue,
        )
        upsert_recipe(
            services.db,
            recipe_id="own:reg-tue",
            household_id=hh,
            source="own",
            title="Tirsdagspasta",
            ingredients=[
                {"sku_id": int(cheese_id), "name": "Norvegia", "portion_quantity_milli": 250}
            ],
            now=tue,
        )
        upsert_dinner_plan_row(
            services.db,
            household_id=hh,
            plan_date=date(2026, 12, 18),
            cycle_anchor_on=tue.date(),
            recipe_id="own:reg-tue",
            status="accepted",
            chosen_by="household",
            portions=4.0,
            now=tue,
        )
        prop_tue = await services.cart.build_proposal(dry_run=True, actor="mcp", scope="mcp_chat")
        clock.advance(48 * 3600)
        backdated_res = await services.inventory.update_pantry_batch(
            mode="confirm",
            observed_at=tue - timedelta(days=1),  # Monday!
            items=[{"sku_id": int(cheese_id), "status": "have_enough", "units_milli": 2000}],
        )
        assert backdated_res["applied_count"] == 1
        with pytest.raises(ServiceError) as exc_stale:
            await services.cart.sync_proposal(
                proposal_id=int(str(prop_tue["proposal_id"])),
                authority="mcp_agent",
                dry_run=True,
                actor="mcp",
            )
        assert exc_stale.value.code == "cart.stale_inputs"

        # Regression #5: resolve_active_cycle detects amendable paid order & cutoff_at column 7.
        future_cut = format_utc(clock.now() + timedelta(hours=5))
        now_iso = format_utc(clock.now())
        with services.db.transaction() as conn:
            conn.execute(
                SQL_PURCHASE_EVENT_INSERT,
                (
                    str(hh),
                    "fixture",
                    "ord-amend-1",
                    "main_order",
                    "stated",
                    "amendable",
                    now_iso,
                    clock.now().date().isoformat(),
                    now_iso,
                    future_cut,
                    50000,
                    0,
                    "NOK",
                    0,
                    None,
                    None,
                    now_iso,
                    now_iso,
                ),
            )
        ctx_out = services.inventory.get_pantry_context(max_bytes=2048)
        assert ctx_out["untrusted_text"] is True
        assert ctx_out["cycle"]["has_open_paid_order"] is True  # type: ignore[index]
        assert ctx_out["cycle"]["cutoff_at"] == future_cut  # type: ignore[index]
        assert len(json.dumps(ctx_out, ensure_ascii=False, separators=(",", ":")).encode()) <= 2048


@pytest.mark.asyncio
async def test_m3_cal_composer_hydration_respects_confirmed_low_and_hard_allergen_profile(
    tmp_path: Path,
) -> None:
    clock = FixedClock(_T0)
    home = _setup_home(tmp_path, clock, model="m3_cal")
    with open_services(home, "rw", clock=clock) as services:
        hh = services.guards.household_id
        # Household has hard peanut allergy.
        upsert_household_rule(
            services.db,
            household_id=hh,
            rule_id="hard:peanuts",
            kind="exclude",
            pattern="peanuts",
            match_on="eu14",
            eu14_code=Eu14Allergen.PEANUTS,
            severity="hard",
            allow_may_contain=False,
            source="stated",
            now=_T0,
            allow_hard_mutation=True,
        )
        safe_milk = _add_sku(
            services.db,
            ref="safe-milk",
            name="Lettmelk 1L",
            dept=Dept.DAIRY,
            storage=Storage.CHILLED,
            qty=Quantity(Dimension.VOLUME, 1_000_000, "l"),
            on=_T0.date(),
            now=_T0,
        )
        grant_trusted_sku(
            services.db,
            household_id=hh,
            sku_id=safe_milk,
            eu14_code=Eu14Allergen.PEANUTS,
            basis=TrustBasis.HUMAN_CONFIRMED,
            trust_scope=TrustScope.UNKNOWN_ONLY,
            gtin_at_grant=None,
            now=_T0,
            note="verified",
        )
        # Bought 3 packs just 2 days ago (high M3 virtual stock), then user confirms it's low!
        dates = [_T0.date() - timedelta(days=d) for d in (28, 21, 14, 7, 2)]
        _seed_orders(
            services.db,
            household_id=hh,
            sku_id=safe_milk,
            sku_name="Lettmelk 1L",
            dates=dates,
            qty_milli=2000,
        )
        upsert_pantry_entry(
            services.db,
            household_id=hh,
            entry=PantryEntry(
                concept_key="lettmelk 1l",
                estimated_units_milli=250,
                confirmed_units_milli=None,
                last_confirmed_at=_T0,
                confidence=0.85,
                updated_at=_T0,
            ),
        )
        # Also verify upsert_pantry_usage preserves dinner_factor in store round-trip.
        upsert_pantry_usage(
            services.db,
            household_id=hh,
            usage=PantryUsage(
                concept_key="lettmelk 1l",
                dinner_factor=1.5,
                per_week_milli=200,
                observations=2,
                updated_at=_T0,
            ),
        )
        loaded_u = get_pantry_usage(services.db, hh, "lettmelk 1l")
        assert loaded_u is not None
        assert loaded_u.dinner_factor == 1.5

        prop = await services.cart.build_proposal(dry_run=True, actor="mcp", scope="mcp_chat")
        sids = {int(str(ln["sku_id"])) for ln in prop["lines"]}  # type: ignore[union-attr]
        # Trusted SKU passes hard allergen profile AND overrides M3-cal virtual stock when low!
        assert int(safe_milk) in sids
