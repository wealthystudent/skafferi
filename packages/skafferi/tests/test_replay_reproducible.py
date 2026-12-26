# SPDX-License-Identifier: Apache-2.0

"""Zero-leak replay reproducibility gate and Spec 03 §9.4 CI invariants."""

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from skafferi.clock import FixedClock, format_utc
from skafferi.config.home import Home, init_home
from skafferi.consumption import CalibrationPair, CausalPAVACalibrator, ConsumptionParams
from skafferi.identity.cart_contract import LiveCartLine
from skafferi.identity.ids import HouseholdId, ItemId, SkuId, StoreKey
from skafferi.identity.money import Money
from skafferi.identity.purchases import PurchaseKind, PurchaseStatus
from skafferi.identity.quantity import Dimension, Quantity, parse_quantity
from skafferi.identity.taxonomy import Dept, Storage
from skafferi.meals import DinnerPlanEntry, RecipeIngredient, RecipeRecord
from skafferi.presence import PresenceSlotRecord
from skafferi.replay import (
    InMemoryHistoryView,
    OfferAsOf,
    PurchaseLineSnapshot,
    PurchaseSnapshot,
    ReplayConfig,
    ReplayReport,
    ReplaySkuSnapshot,
    run_replay,
)
from skafferi.store import ReplayHistoryView, open_database
from skafferi_fixture import (
    FIXTURE_PACK_UNITS,
    SyntheticScenario,
    generate_a1,
    generate_a2,
    generate_a3,
    generate_a4,
    generate_a5,
    load_synthetic_40,
)

_HH = HouseholdId("hh_replay")
_ODA = StoreKey("oda")
_FIXTURE_STORE = StoreKey("fixture")
_T0 = datetime(2020, 1, 1, 0, 0, tzinfo=UTC)


def _dept_from_cat(path: tuple[str, ...]) -> Dept:
    text = " ".join(path).casefold()
    if "fisk" in text:
        return Dept.FISH
    if "kjøtt" in text or "kylling" in text:
        return Dept.MEAT
    if "meieri" in text or "ost" in text or "egg" in text:
        return Dept.DAIRY
    if "frukt" in text or "grønt" in text:
        return Dept.PRODUCE
    if "bakeri" in text or "brød" in text:
        return Dept.BAKERY
    if "drikke" in text:
        return Dept.DRINKS
    if "snacks" in text or "godteri" in text:
        return Dept.SNACKS
    if "tørr" in text:
        return Dept.DRY_GOODS
    return Dept.OTHER


def _fixture_40_to_view() -> InMemoryHistoryView:
    ds = load_synthetic_40()
    sku_id_by_ref: dict[str, SkuId] = {}
    skus: dict[SkuId, ReplaySkuSnapshot] = {}
    offers: list[OfferAsOf] = []
    earliest_day = min(o.occurred_on for o in ds.orders)
    obs_at = datetime(
        earliest_day.year, earliest_day.month, earliest_day.day, 0, 0, tzinfo=UTC
    ) - timedelta(days=1)

    for idx, prod in enumerate(sorted(ds.products, key=lambda p: p.ref), start=1):
        sid = SkuId(idx)
        sku_id_by_ref[prod.ref] = sid
        dept = _dept_from_cat(prod.category_path)
        skus[sid] = ReplaySkuSnapshot(
            sku_id=sid,
            store_key=_ODA,
            ref=prod.ref,
            name=prod.name,
            concept_key=prod.ref,
            dept=dept,
            storage=Storage.AMBIENT
            if dept in (Dept.DRY_GOODS, Dept.DRINKS, Dept.SNACKS)
            else Storage.CHILLED,
        )
        offers.append(
            OfferAsOf(
                sku_id=sid,
                observed_on=earliest_day - timedelta(days=1),
                observed_at=obs_at,
                known_at=obs_at,
                source="catalogue",
                unit_price=prod.unit_price,
                available=True,
                location_ref="",
            )
        )

    recipes: dict[str, RecipeRecord] = {}
    for rec in ds.recipes:
        ings = tuple(
            RecipeIngredient(
                sku_id=sku_id_by_ref[ing.ref],
                name=ing.name,
                portion_quantity_milli=ing.portion_quantity_milli,
                is_basic=ing.is_basic,
                unit_label=ing.unit,
            )
            for ing in rec.ingredients
            if ing.ref in sku_id_by_ref
        )
        recipes[rec.ref] = RecipeRecord(
            recipe_id=rec.ref,
            source="oda",
            title=rec.title,
            ingredients=ings,
            kinds=rec.kinds,
        )

    purchases: list[PurchaseSnapshot] = []
    for pid, order in enumerate(
        sorted(ds.orders, key=lambda o: (o.occurred_on, o.external_ref)), start=1
    ):
        lines = tuple(
            PurchaseLineSnapshot(
                sku_id=sku_id_by_ref[ln.ref],
                name_at_purchase=ln.name_at_purchase,
                quantity_milli=ln.quantity_milli,
                gross_minor=ln.gross.amount_minor,
                currency=ln.gross.currency,
            )
            for ln in order.lines
            if ln.ref in sku_id_by_ref
        )
        settled = datetime(
            order.occurred_on.year, order.occurred_on.month, order.occurred_on.day, 0, 0, tzinfo=UTC
        ) + timedelta(days=2)
        purchases.append(
            PurchaseSnapshot(
                purchase_id=pid,
                household_id=_HH,
                store_key=_ODA,
                external_ref=order.external_ref,
                kind=PurchaseKind.MAIN_ORDER,
                kind_source="inferred",
                status=PurchaseStatus.SETTLED,
                occurred_on=order.occurred_on,
                occurred_at=order.occurred_at,
                known_at=order.occurred_at,
                settled_at=settled,
                total_minor=order.total.amount_minor,
                currency=order.total.currency,
                lines=lines,
                oracle_recipe_ids=tuple(
                    r.recipe_ref for r in order.recipes if r.recipe_ref in recipes
                ),
            )
        )

    return InMemoryHistoryView(
        household_id=_HH,
        skus=skus,
        purchases=purchases,
        offers=offers,
        recipes=recipes,
        mode="v2_native",
    )


def _scenario_to_view(scenario: SyntheticScenario) -> InMemoryHistoryView:
    sku_id_by_ref: dict[str, SkuId] = {}
    skus: dict[SkuId, ReplaySkuSnapshot] = {}
    offers: list[OfferAsOf] = []
    earliest_day = min(o.occurred_on for o in scenario.orders)
    obs_day = earliest_day - timedelta(days=1)
    obs_at = datetime(obs_day.year, obs_day.month, obs_day.day, 0, 0, tzinfo=UTC)

    store_by_ref: dict[str, StoreKey] = {}
    for order in scenario.orders:
        for ln in order.lines:
            store_by_ref.setdefault(ln.ref, order.store_key)

    gtins = sorted({p.gtin.gtin14 for p in scenario.products if p.gtin is not None})
    item_by_gtin = {g: ItemId(idx) for idx, g in enumerate(gtins, start=1)}

    for idx, prod in enumerate(sorted(scenario.products, key=lambda p: p.ref), start=1):
        sid = SkuId(idx)
        sku_id_by_ref[prod.ref] = sid
        dept = _dept_from_cat(prod.category_path)
        qty = parse_quantity(prod.name, extra_units=FIXTURE_PACK_UNITS)
        if prod.gtin is not None and qty is None:
            qty = Quantity(Dimension.COUNT, 1000, "stk")
        item_id = item_by_gtin[prod.gtin.gtin14] if prod.gtin is not None else None
        skus[sid] = ReplaySkuSnapshot(
            sku_id=sid,
            store_key=store_by_ref.get(prod.ref, _FIXTURE_STORE),
            ref=prod.ref,
            name=prod.name,
            concept_key=prod.ref,
            dept=dept,
            storage=Storage.AMBIENT
            if dept in (Dept.DRY_GOODS, Dept.DRINKS, Dept.SNACKS)
            else Storage.CHILLED,
            gtin=prod.gtin.gtin14 if prod.gtin is not None else None,
            quantity=qty,
            item_id=item_id,
        )
        offers.append(
            OfferAsOf(
                sku_id=sid,
                observed_on=obs_day,
                observed_at=obs_at,
                known_at=obs_at,
                source="catalogue",
                unit_price=prod.unit_price,
                available=True,
                location_ref="",
            )
        )

    # Recipes & oracle dinners grouped by order_ref
    recipes: dict[str, RecipeRecord] = {}
    dinners_by_order: dict[str, list[DinnerPlanEntry]] = {}
    order_date_by_ref = {o.external_ref: o.occurred_on for o in scenario.orders}
    for d in scenario.dinners:
        if d.recipe_ref not in recipes:
            ings = tuple(
                RecipeIngredient(
                    sku_id=sku_id_by_ref[ref],
                    name=ref,
                    portion_quantity_milli=250,
                )
                for ref in d.ingredient_refs
                if ref in sku_id_by_ref
            )
            recipes[d.recipe_ref] = RecipeRecord(
                recipe_id=d.recipe_ref,
                source="oda",
                title=d.title,
                ingredients=ings,
            )
        anchor = order_date_by_ref.get(d.order_ref, d.plan_date)
        dinners_by_order.setdefault(d.order_ref, []).append(
            DinnerPlanEntry(
                plan_date=d.plan_date,
                cycle_anchor_on=anchor,
                recipe_id=d.recipe_ref,
                status="accepted",
                portions=4.0,
                chosen_by="household",
            )
        )

    presence_records = tuple(
        PresenceSlotRecord(
            slot_date=ps.slot_date,
            dinner_needed=ps.dinner_needed,
            adults_home=0 if ps.occasion == "away" else 2,
            kids_home=0 if ps.occasion == "away" else 2,
            occasion=ps.occasion,
            source="stated",
            effective_from=_T0,
            explicit_home_factor=ps.home_factor,
        )
        for ps in scenario.presence_slots
    )

    purchases: list[PurchaseSnapshot] = []
    for pid, order in enumerate(
        sorted(scenario.orders, key=lambda o: (o.occurred_on, o.external_ref)), start=1
    ):
        lines: list[PurchaseLineSnapshot] = []
        human_lines: list[LiveCartLine] = []
        for ln in order.lines:
            if ln.ref not in sku_id_by_ref:
                continue
            sid = sku_id_by_ref[ln.ref]
            lines.append(
                PurchaseLineSnapshot(
                    sku_id=sid,
                    name_at_purchase=ln.name,
                    quantity_milli=ln.quantity_milli,
                    gross_minor=ln.gross.amount_minor,
                    currency=ln.gross.currency,
                    from_recipe_id=ln.from_recipe_ref,
                    is_human_impulse=ln.is_human_impulse,
                )
            )
            if ln.is_human_impulse:
                unit_p = round(ln.gross.amount_minor / max(1, ln.quantity_milli / 1000.0))
                human_lines.append(
                    LiveCartLine(
                        sku_id=sid,
                        store_ref=ln.ref,
                        group_ref="",
                        quantity_milli=ln.quantity_milli,
                        unit_price_minor=unit_p,
                        currency=ln.gross.currency,
                    )
                )
        settled = datetime(
            order.occurred_on.year, order.occurred_on.month, order.occurred_on.day, 0, 0, tzinfo=UTC
        ) + timedelta(days=1)
        purchases.append(
            PurchaseSnapshot(
                purchase_id=pid,
                household_id=_HH,
                store_key=order.store_key,
                external_ref=order.external_ref,
                kind=order.kind,
                kind_source="inferred",
                status=PurchaseStatus.SETTLED,
                occurred_on=order.occurred_on,
                occurred_at=order.occurred_at,
                known_at=order.occurred_at,
                settled_at=settled,
                total_minor=order.total.amount_minor,
                currency=order.total.currency,
                lines=tuple(lines),
                oracle_dinners=tuple(dinners_by_order.get(order.external_ref, ())),
                human_cart_lines=tuple(human_lines),
            )
        )

    return InMemoryHistoryView(
        household_id=_HH,
        skus=skus,
        purchases=purchases,
        offers=offers,
        presence_slots=presence_records,
        recipes=recipes,
        mode="v2_native",
    )


def _digest_report(report: ReplayReport) -> str:
    return report.digest()


def _subprocess_digests(hash_seed: str) -> str:
    script = """
import hashlib, json
from skafferi.consumption import CalibrationPair, CausalPAVACalibrator, ConsumptionParams
from skafferi.identity.ids import HouseholdId, StoreKey
from skafferi.replay import ReplayConfig, run_replay
from skafferi_fixture import generate_a1, generate_a2, generate_a3, generate_a4, generate_a5
import sys
sys.path.insert(0, "packages/skafferi/tests")
from test_replay_reproducible import _fixture_40_to_view, _scenario_to_view

hh = HouseholdId("hh_replay")
oda = StoreKey("oda")
fixture_store = StoreKey("fixture")
out = {}

fview = _fixture_40_to_view()
for model in ("m0", "m3_cal"):
    for mode in ("staple_only", "oracle_dinner", "chronological_learning"):
        rep = run_replay(
            fview,
            hh,
            config=ReplayConfig(
                mode=mode,
                store_key=oda,
                consumption_params=ConsumptionParams(model=model),
            ),
        )
        out[f"fixture40_{model}_{mode}"] = rep.digest()

for name, gen in (
    ("a1", generate_a1),
    ("a2", generate_a2),
    ("a3", generate_a3),
    ("a4", generate_a4),
    ("a5", generate_a5),
):
    sc = gen()
    view = _scenario_to_view(sc)
    mode = "oracle_dinner" if name == "a5" else "staple_only"
    rep = run_replay(
        view,
        hh,
        config=ReplayConfig(
            mode=mode,
            store_key=fixture_store,
            consumption_params=ConsumptionParams(model="m3_cal"),
            max_cart_amount_minor=sc.budget_cap_minor,
            budget_target_minor=sc.budget_cap_minor,
        ),
    )
    out[f"{name}_m3_cal"] = rep.digest()

print(json.dumps(out, sort_keys=True))
"""
    env = dict(os.environ)
    env["PYTHONHASHSEED"] = hash_seed
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def test_replay_byte_identical_across_pythonhashseed() -> None:
    d0 = _subprocess_digests("0")
    d1 = _subprocess_digests("1")
    assert d0 == d1
    parsed = json.loads(d0)
    assert len(parsed) == 11


def test_zero_leak_append_future_facts_in_memory() -> None:
    base_view = _fixture_40_to_view()
    cfg = ReplayConfig(
        mode="staple_only",
        store_key=_ODA,
        consumption_params=ConsumptionParams(model="m3_cal"),
    )
    rep_base = run_replay(base_view, _HH, config=cfg)

    ds = load_synthetic_40()
    last_d = max(o.occurred_on for o in ds.orders)
    future_d = last_d + timedelta(days=14)
    future_dt = datetime(future_d.year, future_d.month, future_d.day, 0, 0, tzinfo=UTC)
    extra_purchase = PurchaseSnapshot(
        purchase_id=9999,
        household_id=_HH,
        store_key=_ODA,
        external_ref="FUTURE-ORDER",
        kind=PurchaseKind.MAIN_ORDER,
        kind_source="inferred",
        status=PurchaseStatus.SETTLED,
        occurred_on=future_d,
        occurred_at=future_dt,
        known_at=future_dt,
        settled_at=future_dt + timedelta(days=2),
        total_minor=200_000,
        currency="NOK",
        lines=(PurchaseLineSnapshot(SkuId(1), "Future item", 5000, 200_000, "NOK"),),
    )
    extra_offer = OfferAsOf(
        sku_id=SkuId(1),
        observed_on=future_d,
        observed_at=future_dt,
        known_at=future_dt,
        source="catalogue",
        unit_price=Money(999_999, "NOK"),
        available=False,
        location_ref="",
    )
    appended_view = InMemoryHistoryView(
        household_id=_HH,
        skus=base_view.catalog(),
        purchases=(*base_view.target_orders(_HH), extra_purchase),
        offers=(
            *[
                base_view.offers_as_of([sid], last_d, decision_instant=future_dt)[sid]
                for sid in sorted(base_view.catalog())
                if sid in base_view.offers_as_of([sid], last_d, decision_instant=future_dt)
            ],
            extra_offer,
        ),
        mode="v2_native",
    )
    rep_future = run_replay(appended_view, _HH, config=cfg)
    # Every order before the appended future order must remain byte-identical!
    assert rep_base.outcomes == rep_future.outcomes[: len(rep_base.outcomes)]


def test_zero_leak_sqlite_replay_view_v2_native(tmp_path: Path) -> None:
    home = Home.from_root(tmp_path / "skafferi-home")
    init_home(home)
    t_now = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
    clock = FixedClock(t_now)
    with open_database(home, mode="rw", clock=clock) as db:
        conn = db.connection
        conn.execute(
            "INSERT INTO store (store_key, kind, display_name, currency, created_at) "
            "VALUES ('oda', 'cart_store', 'Oda', 'NOK', ?)",
            (format_utc(t_now),),
        )
        conn.execute(
            "INSERT INTO household ("
            "household_id, display_name, timezone, locale, currency, created_at, updated_at"
            ") VALUES ('hh_sql', 'Test', 'Europe/Oslo', 'nb', 'NOK', ?, ?)",
            (format_utc(t_now), format_utc(t_now)),
        )
        conn.execute(
            "INSERT INTO sku ("
            "sku_id, store_key, ref, name, concept_key, dept, storage, "
            "first_seen_on, last_seen_on"
            ") VALUES (1, 'oda', 'p1', 'Melk', 'melk', 'dairy', 'chilled', "
            "'2026-01-01', '2026-01-01')"
        )
        # Historical order known BEFORE cutoff
        conn.execute(
            "INSERT INTO purchase_event ("
            "purchase_id, household_id, store_key, external_ref, kind, kind_source, status, "
            "occurred_on, occurred_at, total_minor, delivery_fee_minor, currency, "
            "fetched_at, known_at, settled_at"
            ") VALUES (1, 'hh_sql', 'oda', 'ORD-1', 'main_order', 'inferred', 'settled', "
            "'2026-01-01', '2026-01-01T08:00:00Z', 10000, 0, 'NOK', "
            "'2026-01-01T09:00:00Z', '2026-01-01T09:00:00Z', '2026-01-04T00:00:00Z')"
        )
        # Late-arriving past order known AFTER cutoff (must be hidden in v2_native!)
        conn.execute(
            "INSERT INTO purchase_event ("
            "purchase_id, household_id, store_key, external_ref, kind, kind_source, status, "
            "occurred_on, occurred_at, total_minor, delivery_fee_minor, currency, "
            "fetched_at, known_at, settled_at"
            ") VALUES (2, 'hh_sql', 'oda', 'ORD-2', 'main_order', 'inferred', 'settled', "
            "'2026-01-02', '2026-01-02T08:00:00Z', 10000, 0, 'NOK', "
            "'2026-02-01T09:00:00Z', '2026-02-01T09:00:00Z', '2026-02-02T00:00:00Z')"
        )
        # Offer visible on 2026-01-05 vs future offer on 2026-01-20
        conn.execute(
            "INSERT INTO offer_observation ("
            "sku_id, location_ref, observed_on, source, amount_minor, currency, "
            "available, observed_at, known_at"
            ") VALUES (1, '', '2026-01-01', 'order', 2500, 'NOK', 1, "
            "'2026-01-01T08:00:00Z', '2026-01-01T08:00:00Z')"
        )
        conn.execute(
            "INSERT INTO offer_observation ("
            "sku_id, location_ref, observed_on, source, amount_minor, currency, "
            "available, observed_at, known_at"
            ") VALUES (1, '', '2026-01-20', 'order', 9900, 'NOK', 0, "
            "'2026-01-20T08:00:00Z', '2026-01-20T08:00:00Z')"
        )
        conn.commit()

        view = ReplayHistoryView(db)
        assert view.history_mode(HouseholdId("hh_sql")) == "v2_native"
        past = view.purchases_before(
            HouseholdId("hh_sql"),
            datetime(2026, 1, 10, tzinfo=UTC).date(),
            decision_instant=datetime(2026, 1, 10, 0, 0, tzinfo=UTC),
        )
        assert [p.external_ref for p in past] == ["ORD-1"]
        offers = view.offers_as_of(
            [SkuId(1)],
            datetime(2026, 1, 10, tzinfo=UTC).date(),
            decision_instant=datetime(2026, 1, 10, 0, 0, tzinfo=UTC),
        )
        assert offers[SkuId(1)].unit_price == Money(2500, "NOK")

        # Switching to legacy_reconstructed allows historical ORD-2 with late known_at
        conn.execute(
            "INSERT INTO household_setting ("
            "household_id, key, value_json, provenance, source, effective_from, created_at"
            ") VALUES ('hh_sql', 'import_history_mode', '\"legacy_reconstructed\"', "
            "'observed', 'v1_import', '2020-01-01T00:00:00Z', '2026-03-01T00:00:00Z')"
        )
        conn.commit()
        assert view.history_mode(HouseholdId("hh_sql")) == "legacy_reconstructed"
        past_leg = view.purchases_before(
            HouseholdId("hh_sql"),
            datetime(2026, 1, 10, tzinfo=UTC).date(),
            decision_instant=datetime(2026, 1, 10, 0, 0, tzinfo=UTC),
        )
        assert [p.external_ref for p in past_leg] == ["ORD-1", "ORD-2"]


def test_archetype_a1_otsu_and_comparison() -> None:
    sc = generate_a1()
    view = _scenario_to_view(sc)
    r_m3 = run_replay(
        view,
        _HH,
        config=ReplayConfig(
            mode="staple_only",
            store_key=_FIXTURE_STORE,
            consumption_params=ConsumptionParams(model="m3_cal"),
        ),
    )
    r_m0 = run_replay(
        view,
        _HH,
        config=ReplayConfig(
            mode="staple_only",
            store_key=_FIXTURE_STORE,
            consumption_params=ConsumptionParams(model="m0"),
        ),
    )
    assert r_m3.otsu_threshold_minor is not None
    assert 20_000 <= r_m3.otsu_threshold_minor <= 120_000
    assert r_m3.evaluated_orders >= 40
    assert r_m0.evaluated_orders >= 40


def test_archetype_a2_vacation_and_precision_invariants() -> None:
    sc = generate_a2()
    view = _scenario_to_view(sc)
    rep = run_replay(
        view,
        _HH,
        config=ReplayConfig(
            mode="staple_only",
            store_key=_FIXTURE_STORE,
            consumption_params=ConsumptionParams(model="m3_cal"),
            warmup_orders=5,
        ),
    )
    assert rep.precision_lines >= 0.84, f"A2 precision_lines={rep.precision_lines:.4f}"
    # Post-vacation order is order index 26 (first order back after 14d away)
    post_vac = next(o for o in rep.outcomes if o.order_index == 26)
    unw_pct = post_vac.unwanted_spend_minor / max(1, post_vac.proposed_spend_minor)
    assert unw_pct <= 0.20, f"A2 post-vacation Unw%={unw_pct:.4f}"


def test_archetype_a3_channel_isolation_invariants() -> None:
    sc = generate_a3()
    view = _scenario_to_view(sc)
    rep_so = run_replay(
        view,
        _HH,
        config=ReplayConfig(
            mode="staple_only",
            store_key=_FIXTURE_STORE,
            consumption_params=ConsumptionParams(model="m3_cal", receipt_mode="stock_only"),
            warmup_orders=5,
        ),
    )
    rep_none = run_replay(
        view,
        _HH,
        config=ReplayConfig(
            mode="staple_only",
            store_key=_FIXTURE_STORE,
            consumption_params=ConsumptionParams(model="m3_cal", receipt_mode="none"),
            warmup_orders=5,
        ),
    )
    rep_mix = run_replay(
        view,
        _HH,
        config=ReplayConfig(
            mode="staple_only",
            store_key=_FIXTURE_STORE,
            consumption_params=ConsumptionParams(model="m3_cal", receipt_mode="mixed"),
            warmup_orders=5,
        ),
    )
    fp_so = rep_so.total_fp / max(1, rep_so.evaluated_orders)
    fp_none = rep_none.total_fp / max(1, rep_none.evaluated_orders)
    assert fp_so < fp_none
    assert rep_so.precision_lines > rep_none.precision_lines
    assert rep_mix.exact_sku_recall < rep_so.exact_sku_recall


def test_archetype_a4_cold_start_bulk_and_brand_switch() -> None:
    sc = generate_a4()
    view = _scenario_to_view(sc)
    rep = run_replay(
        view,
        _HH,
        config=ReplayConfig(
            mode="staple_only",
            store_key=_FIXTURE_STORE,
            consumption_params=ConsumptionParams(model="m3_cal"),
        ),
    )
    first_5 = [o for o in rep.outcomes if o.order_index <= 5]
    fp_first_5 = sum(o.fp for o in first_5) / len(first_5)
    assert fp_first_5 <= 0.10, f"A4 first-5 FP/ord={fp_first_5:.3f}"

    sku_id_by_ref = {s.ref: sid for sid, s in view.catalog().items()}
    bulk_ids = {sku_id_by_ref["a4_bulk_1"], sku_id_by_ref["a4_bulk_2"]}
    post_bulk = [o for o in rep.outcomes if o.order_index in (29, 30, 49, 50)]
    bulk_fps = sum(1 for o in post_bulk for sid in o.fp_skus if sid in bulk_ids)
    assert bulk_fps == 0, f"A4 bulk post-spike FPs={bulk_fps}"

    new_brand_ids = {
        sku_id_by_ref["a4_new_brand_1"],
        sku_id_by_ref["a4_new_brand_2"],
        sku_id_by_ref["a4_new_brand_3"],
    }
    by_idx = {o.order_index: o for o in rep.outcomes}
    adopted = {sid for idx in range(16, 22) for sid in by_idx[idx].tp_skus if sid in new_brand_ids}
    assert len(adopted) >= 2, f"A4 adopted new brands={len(adopted)}"


def test_archetype_a5_budget_and_locked_dinners_invariants() -> None:
    sc = generate_a5()
    view = _scenario_to_view(sc)
    rep = run_replay(
        view,
        _HH,
        config=ReplayConfig(
            mode="oracle_dinner",
            store_key=_FIXTURE_STORE,
            consumption_params=ConsumptionParams(model="m3_cal"),
            max_cart_amount_minor=sc.budget_cap_minor,
            budget_target_minor=sc.budget_cap_minor,
        ),
    )
    assert rep.budget_violations == 0
    assert rep.dinners_kept_pct == pytest.approx(100.0)
    ord_40 = next(o for o in rep.outcomes if o.order_index == 40)
    assert ord_40.budget_status == "infeasible_hard_ceiling_human_only"


def test_offer_ranking_prefers_latest_observed_at_and_merges_fields(tmp_path: Path) -> None:
    d_same = datetime(2026, 1, 5, tzinfo=UTC).date()
    t_early = datetime(2026, 1, 5, 8, 0, tzinfo=UTC)
    t_mid = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
    t_late = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    cutoff = datetime(2026, 1, 6, 0, 0, tzinfo=UTC)

    # InMemoryHistoryView: newer catalogue beats older order; NULL price keeps earlier value
    sku1 = ReplaySkuSnapshot(SkuId(1), _ODA, "p1", "Melk", "melk", Dept.DAIRY, Storage.CHILLED)
    mem_view = InMemoryHistoryView(
        household_id=_HH,
        skus={SkuId(1): sku1},
        purchases=(),
        offers=(
            OfferAsOf(SkuId(1), d_same, t_early, t_early, "order", Money(2500, "NOK"), False),
            OfferAsOf(SkuId(1), d_same, t_mid, t_mid, "catalogue", Money(2700, "NOK"), None),
            OfferAsOf(SkuId(1), d_same, t_late, t_late, "enricher", None, True),
        ),
        mode="v2_native",
    )
    mem_off = mem_view.offers_as_of([SkuId(1)], d_same, decision_instant=cutoff)[SkuId(1)]
    assert mem_off.unit_price == Money(2700, "NOK")
    assert mem_off.available is True

    # ReplayHistoryView (SQLite): identical semantics
    home = Home.from_root(tmp_path / "skafferi-offer")
    init_home(home)
    clock = FixedClock(cutoff)
    with open_database(home, mode="rw", clock=clock) as db:
        conn = db.connection
        conn.execute(
            "INSERT INTO store (store_key, kind, display_name, currency, created_at) "
            "VALUES ('oda', 'cart_store', 'Oda', 'NOK', ?)",
            (format_utc(cutoff),),
        )
        conn.execute(
            "INSERT INTO household ("
            "household_id, display_name, timezone, locale, currency, created_at, updated_at"
            ") VALUES ('hh_off', 'Test', 'Europe/Oslo', 'nb', 'NOK', ?, ?)",
            (format_utc(cutoff), format_utc(cutoff)),
        )
        conn.execute(
            "INSERT INTO sku ("
            "sku_id, store_key, ref, name, concept_key, dept, storage, "
            "first_seen_on, last_seen_on"
            ") VALUES (1, 'oda', 'p1', 'Melk', 'melk', 'dairy', 'chilled', "
            "'2026-01-01', '2026-01-05')"
        )
        conn.executemany(
            "INSERT INTO offer_observation ("
            "sku_id, location_ref, observed_on, source, amount_minor, currency, "
            "available, observed_at, known_at"
            ") VALUES (1, '', '2026-01-05', ?, ?, ?, ?, ?, ?)",
            [
                ("order", 2500, "NOK", 0, format_utc(t_early), format_utc(t_early)),
                ("catalogue", 2700, "NOK", None, format_utc(t_mid), format_utc(t_mid)),
                ("enricher", None, "NOK", 1, format_utc(t_late), format_utc(t_late)),
            ],
        )
        conn.commit()
        sql_off = ReplayHistoryView(db).offers_as_of([SkuId(1)], d_same, decision_instant=cutoff)[
            SkuId(1)
        ]
        assert sql_off.unit_price == Money(2700, "NOK")
        assert sql_off.available is True


def test_v2_native_unsettled_order_held_out_and_pava_rejects_missing_settled_at() -> None:
    d1 = datetime(2026, 1, 1, tzinfo=UTC).date()
    d2 = datetime(2026, 1, 8, tzinfo=UTC).date()
    d3 = datetime(2026, 1, 15, tzinfo=UTC).date()
    sku1 = ReplaySkuSnapshot(SkuId(1), _ODA, "p1", "Melk", "melk", Dept.DAIRY, Storage.CHILLED)
    purchases = (
        PurchaseSnapshot(
            purchase_id=1,
            household_id=_HH,
            store_key=_ODA,
            external_ref="O1",
            kind=PurchaseKind.MAIN_ORDER,
            kind_source="inferred",
            status=PurchaseStatus.SETTLED,
            occurred_on=d1,
            occurred_at=datetime(2026, 1, 1, 8, 0, tzinfo=UTC),
            known_at=datetime(2026, 1, 1, 9, 0, tzinfo=UTC),
            # Late settlement AFTER d2 cutoff (2026-01-08T00:00Z), before d3!
            settled_at=datetime(2026, 1, 10, 0, 0, tzinfo=UTC),
            total_minor=5000,
            currency="NOK",
            lines=(PurchaseLineSnapshot(SkuId(1), "Melk", 1000, 5000, "NOK"),),
        ),
        PurchaseSnapshot(
            purchase_id=2,
            household_id=_HH,
            store_key=_ODA,
            external_ref="O2",
            kind=PurchaseKind.MAIN_ORDER,
            kind_source="inferred",
            status=PurchaseStatus.PLACED,
            occurred_on=d2,
            occurred_at=datetime(2026, 1, 8, 8, 0, tzinfo=UTC),
            known_at=datetime(2026, 1, 8, 9, 0, tzinfo=UTC),
            settled_at=None,
            total_minor=5000,
            currency="NOK",
            lines=(PurchaseLineSnapshot(SkuId(1), "Melk", 1000, 5000, "NOK"),),
        ),
        PurchaseSnapshot(
            purchase_id=3,
            household_id=_HH,
            store_key=_ODA,
            external_ref="O3",
            kind=PurchaseKind.MAIN_ORDER,
            kind_source="inferred",
            status=PurchaseStatus.SETTLED,
            occurred_on=d3,
            occurred_at=datetime(2026, 1, 15, 8, 0, tzinfo=UTC),
            known_at=datetime(2026, 1, 15, 9, 0, tzinfo=UTC),
            settled_at=datetime(2026, 1, 17, 0, 0, tzinfo=UTC),
            total_minor=5000,
            currency="NOK",
            lines=(PurchaseLineSnapshot(SkuId(1), "Melk", 1000, 5000, "NOK"),),
        ),
    )
    offers = (
        OfferAsOf(
            SkuId(1),
            d1 - timedelta(days=1),
            datetime(2025, 12, 31, 0, 0, tzinfo=UTC),
            datetime(2025, 12, 31, 0, 0, tzinfo=UTC),
            "catalogue",
            Money(5000, "NOK"),
            True,
        ),
    )
    view = InMemoryHistoryView(
        household_id=_HH,
        skus={SkuId(1): sku1},
        purchases=purchases,
        offers=offers,
        mode="v2_native",
    )
    rep = run_replay(
        view,
        _HH,
        config=ReplayConfig(
            mode="chronological_learning",
            store_key=_ODA,
            consumption_params=ConsumptionParams(model="m3_cal"),
        ),
    )
    assert rep.evaluated_orders == 3

    cal = CausalPAVACalibrator(ConsumptionParams(model="m3_cal"))
    with pytest.raises(ValueError, match="missing settled_at"):
        cal.fit_curve(
            (CalibrationPair(order_date=d1, raw_score=0.8, bought=True, settled_at=None),),
            on=d2,
            decision_instant=datetime(2026, 1, 8, 0, 0, tzinfo=UTC),
        )


def test_offer_tie_break_and_cross_household_purchase_recipe(tmp_path: Path) -> None:
    from skafferi.replay.ports import InMemoryHistoryView, OfferAsOf

    cutoff = datetime(2026, 1, 20, 0, 0, tzinfo=UTC)
    t_tie = datetime(2026, 1, 10, 8, 0, tzinfo=UTC)
    d_old = datetime(2026, 1, 8, tzinfo=UTC).date()
    d_new = datetime(2026, 1, 10, tzinfo=UTC).date()
    k_old = datetime(2026, 1, 10, 9, 0, tzinfo=UTC)
    k_new = datetime(2026, 1, 10, 10, 0, tzinfo=UTC)

    mem_view = InMemoryHistoryView(
        household_id=HouseholdId("hh_a"),
        skus={},
        purchases=(),
        offers=(
            OfferAsOf(SkuId(1), d_old, t_tie, k_old, "order", Money(100, "NOK"), True),
            OfferAsOf(SkuId(1), d_new, t_tie, k_new, "order", Money(1000, "NOK"), True),
        ),
    )
    mem_off = mem_view.offers_as_of([SkuId(1)], d_new, decision_instant=cutoff)[SkuId(1)]
    assert mem_off.unit_price == Money(1000, "NOK")

    home = Home.from_root(tmp_path / "skafferi-tie")
    init_home(home)
    clock = FixedClock(cutoff)
    with open_database(home, mode="rw", clock=clock) as db:
        conn = db.connection
        now_s = format_utc(cutoff)
        conn.execute(
            "INSERT INTO store (store_key, kind, display_name, currency, created_at) "
            "VALUES ('oda', 'cart_store', 'Oda', 'NOK', ?)",
            (now_s,),
        )
        for hh_name in ("hh_a", "hh_b"):
            conn.execute(
                "INSERT INTO household ("
                "household_id, display_name, timezone, locale, currency, created_at, updated_at"
                ") VALUES (?, 'Test', 'Europe/Oslo', 'nb', 'NOK', ?, ?)",
                (hh_name, now_s, now_s),
            )
        conn.execute(
            "INSERT INTO sku ("
            "sku_id, store_key, ref, name, concept_key, dept, storage, "
            "first_seen_on, last_seen_on"
            ") VALUES (1, 'oda', 'p1', 'Melk', 'melk', 'dairy', 'chilled', "
            "'2026-01-01', '2026-01-10')"
        )
        conn.executemany(
            "INSERT INTO offer_observation ("
            "sku_id, location_ref, observed_on, source, amount_minor, currency, "
            "available, observed_at, known_at"
            ") VALUES (1, '', ?, 'order', ?, 'NOK', 1, ?, ?)",
            [
                (d_old.isoformat(), 100, format_utc(t_tie), format_utc(k_old)),
                (d_new.isoformat(), 1000, format_utc(t_tie), format_utc(k_new)),
            ],
        )
        conn.execute(
            "INSERT INTO recipes ("
            "household_id, recipe_id, source, title, ingredients_json, kinds_json, "
            "created_at, updated_at"
            ") VALUES ('hh_a', 'oda:1', 'oda', 'Suppe A', '[]', '[]', ?, ?)",
            (now_s, now_s),
        )
        conn.execute(
            "INSERT INTO recipes ("
            "household_id, recipe_id, source, title, ingredients_json, kinds_json, "
            "created_at, updated_at"
            ") VALUES ('hh_b', 'oda:2', 'oda', 'Suppe B', '[]', '[]', ?, ?)",
            (now_s, now_s),
        )
        conn.execute(
            "INSERT INTO purchase_event ("
            "purchase_id, household_id, store_key, external_ref, kind, kind_source, status, "
            "occurred_on, occurred_at, total_minor, delivery_fee_minor, currency, "
            "fetched_at, known_at, settled_at"
            ") VALUES (1, 'hh_a', 'oda', 'ORD-A', 'main_order', 'stated', 'settled', "
            "'2026-01-10', ?, 50000, 0, 'NOK', ?, ?, ?)",
            (now_s, now_s, now_s, now_s),
        )
        conn.executemany(
            "INSERT INTO purchase_recipe (purchase_id, household_id, recipe_id) VALUES (1, ?, ?)",
            [("hh_a", "oda:1"), ("hh_b", "oda:2")],
        )
        conn.execute("ANALYZE")
        conn.commit()

        view = ReplayHistoryView(db)
        sql_off = view.offers_as_of([SkuId(1)], d_new, decision_instant=cutoff)[SkuId(1)]
        assert sql_off.unit_price == Money(1000, "NOK")

        targets = view.target_orders(HouseholdId("hh_a"), store_key=_ODA)
        assert len(targets) == 1
        assert targets[0].oracle_recipe_ids == ("oda:1",)
        oracle_recs = view.oracle_recipes_for(1)
        assert [r.recipe_id for r in oracle_recs] == ["oda:1"]
