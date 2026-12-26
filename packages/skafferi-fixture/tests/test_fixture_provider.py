# SPDX-License-Identifier: Apache-2.0

"""Tests for skafferi-fixture dataset, archetypes, provider facets, registry, and fault hooks."""

import importlib.resources
import json
import os
import re
import subprocess
import sys
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from skafferi.clock import FixedClock
from skafferi.identity.gtin import Gtin
from skafferi.identity.ids import StoreKey, StoreKind
from skafferi.identity.purchases import PurchaseKind
from skafferi.identity.taxonomy import CategoryMapper, Dept, RawCategoryContext, Storage
from skafferi.providers import (
    PROVIDER_API_VERSION,
    Amend,
    AmendableItem,
    Cart,
    CartLineTarget,
    Catalog,
    DinnerPages,
    History,
    ProviderCapability,
    ProviderContext,
    ProviderHandle,
    ProviderLoadError,
    ProviderTransientError,
    Recipes,
    Slots,
    load,
)
from skafferi.transport.client import TransportClient
from skafferi.transport.errors import AuthFailedError, WafChallengeError
from skafferi.transport.policy import TransportPolicy
from skafferi_fixture import (
    ARCHETYPE_ALIASES,
    DEFAULT_SEED,
    FIXTURE_DESCRIPTOR,
    FIXTURE_PACK_UNITS,
    FaultConfig,
    FixtureAmend,
    FixtureCategoryMapper,
    FixtureProviderFactory,
    generate_a1,
    generate_a2,
    generate_a3,
    generate_a4,
    generate_a5,
    generate_archetype,
    load_synthetic_40,
    provider,
)

_FIXED_NOW = datetime(2024, 9, 15, 9, 0, tzinfo=UTC)
_OSLO = ZoneInfo("Europe/Oslo")


class _EmptySecrets:
    def get(self, name: str, /) -> str | None:
        raise KeyError(name)


def _make_context(clock: FixedClock | None = None) -> ProviderContext:
    clk = clock if clock is not None else FixedClock(_FIXED_NOW)
    policy = TransportPolicy(
        budget_key="provider:fixture",
        allowed_hosts=frozenset(),
    )
    transport = TransportClient(policy=policy, clock=clk)
    return ProviderContext(
        store_key=StoreKey("fixture"),
        transport=transport,
        clock=clk,
        timezone=_OSLO,
        secrets=_EmptySecrets(),
        config={},
        household_currency="NOK",
    )


def _make_handle(faults: FaultConfig | None = None) -> tuple[ProviderHandle, FaultConfig]:
    cfg = faults if faults is not None else FaultConfig()
    factory = FixtureProviderFactory(faults=cfg)
    handle = factory(_make_context())
    return handle, cfg


# ---------------------------------------------------------------------------
# 1. Packaged synthetic_40.json dataset
# ---------------------------------------------------------------------------


def test_load_synthetic_40_counts_ordering_and_hygiene() -> None:
    ds = load_synthetic_40()
    assert ds.schema_version == 1
    assert ds.currency == "NOK"
    assert len(ds.orders) == 40
    assert len(ds.products) == 351
    assert len(ds.recipes) == 72

    total_removals = sum(len(o.removals) for o in ds.orders)
    assert total_removals == 22
    partial = [o for o in ds.orders if {r.ref for r in o.removals} & {ln.ref for ln in o.lines}]
    assert len(partial) == 3
    assert len(partial) < sum(1 for o in ds.orders if o.removals)

    dates = [o.occurred_on for o in ds.orders]
    assert dates == sorted(dates)
    assert dates[0] == date(2024, 1, 5)
    assert dates[-1] == date(2024, 11, 1)
    assert [o.external_ref for o in ds.orders] == [f"SYN{i:04d}" for i in range(1, 41)]

    for order in ds.orders:
        assert order.occurred_at.tzinfo is UTC
        assert order.total.currency == "NOK"
        assert order.total.amount_minor > 0
        for line in order.lines:
            assert line.quantity_milli > 0
            assert line.gross.amount_minor >= 0
        for rem in order.removals:
            assert rem.removed_quantity_milli > 0
            assert rem.removed_gross.amount_minor >= 0

    raw_text = (
        importlib.resources.files("skafferi_fixture.data")
        .joinpath("synthetic_40.json")
        .read_text(encoding="utf-8")
    )
    assert not re.search(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", raw_text)
    assert not re.search(r"(?<![A-Za-z0-9._/-])/home/[A-Za-z0-9._-]+", raw_text)
    assert not re.search(
        r"\b[A-Za-z0-9-]+\.(?:lan|local|internal|home\.arpa)\b", raw_text, re.IGNORECASE
    )
    assert "delivery_address" not in raw_text

    # Synthetic provenance: only generator-issued ids and placeholder recipe creators.
    product_ref = re.compile(r"p\d{4}")
    assert all(product_ref.fullmatch(p.ref) for p in ds.products)
    assert all(product_ref.fullmatch(ln.ref) for o in ds.orders for ln in (*o.lines, *o.removals))
    assert all(re.fullmatch(r"fixture:r\d{3}", r.ref) for r in ds.recipes)
    creators = {r.provider_name for r in ds.recipes} | {
        rc.provider_name for o in ds.orders for rc in o.recipes
    }
    placeholder = re.compile(r"Testkjøkken [A-Z]|Eksempelkokk \d")
    assert all(c is None or placeholder.fullmatch(c) for c in creators)


def test_synthetic_40_matches_seeded_generator() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    proc = subprocess.run(
        [sys.executable, "tools/gen_synthetic_fixture.py", "--check"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


# ---------------------------------------------------------------------------
# 2. Synthetic irregular-cadence archetypes A1-A5 & hash-seed reproducibility
# ---------------------------------------------------------------------------


def test_archetype_a1_biweekly_and_topups() -> None:
    s = generate_a1(seed=DEFAULT_SEED)
    main = [o for o in s.orders if o.kind is PurchaseKind.MAIN_ORDER]
    topups = [o for o in s.orders if o.kind is PurchaseKind.TOP_UP]
    assert len(main) == 52
    assert len(topups) == 18

    gaps = [(main[i].occurred_on - main[i - 1].occurred_on).days for i in range(1, len(main))]
    assert all(12 <= g <= 16 for g in gaps)

    main_dates = [o.occurred_on for o in main]
    for tu in topups:
        prev_main = max(d for d in main_dates if d < tu.occurred_on)
        assert 3 <= (tu.occurred_on - prev_main).days <= 5

    max_topup = max(o.total.amount_minor for o in topups)
    min_main = min(o.total.amount_minor for o in main)
    assert max_topup < min_main


def test_archetype_a2_drifting_vacation_and_guests() -> None:
    s = generate_a2(seed=DEFAULT_SEED)
    assert len(s.orders) == 65
    assert all(o.kind is PurchaseKind.MAIN_ORDER for o in s.orders)

    away_slots = [p for p in s.presence_slots if p.occasion == "away"]
    guest_slots = [p for p in s.presence_slots if p.occasion == "guests"]
    assert len(away_slots) == 14
    assert all(p.home_factor == 0.0 and not p.dinner_needed for p in away_slots)
    assert len(guest_slots) == 7
    assert all(p.home_factor == 1.6 and p.dinner_needed for p in guest_slots)

    away_dates = {p.slot_date for p in away_slots}
    assert all(o.occurred_on not in away_dates for o in s.orders)


def test_archetype_a3_multichannel_receipts_and_valid_gtins() -> None:
    s = generate_a3(seed=DEFAULT_SEED)
    main = [o for o in s.orders if o.kind is PurchaseKind.MAIN_ORDER]
    receipts = [o for o in s.orders if o.kind is PurchaseKind.RECEIPT]
    assert len(main) == 70
    assert len(receipts) == 126

    main_gaps = [(main[i].occurred_on - main[i - 1].occurred_on).days for i in range(1, len(main))]
    rcpt_gaps = [
        (receipts[i].occurred_on - receipts[i - 1].occurred_on).days
        for i in range(1, len(receipts))
    ]
    assert all(9 <= g <= 11 for g in main_gaps)
    assert all(3 <= g <= 5 for g in rcpt_gaps)
    assert all(o.location_ref == "" for o in main)
    assert all(bool(o.location_ref) for o in receipts)

    online_gtins: set[str] = set()
    for o in main:
        for ln in o.lines:
            assert ln.gtin is not None
            validated = Gtin(ln.gtin.raw)
            assert not validated.is_restricted_circulation
            online_gtins.add(validated.gtin14)

    receipt_gtins: set[str] = set()
    for o in receipts:
        for ln in o.lines:
            assert ln.gtin is not None
            validated = Gtin(ln.gtin.raw)
            assert not validated.is_restricted_circulation
            receipt_gtins.add(validated.gtin14)

    assert receipt_gtins.issubset(online_gtins)
    assert len(receipt_gtins) >= 10


def test_archetype_a4_cold_start_switch_abandon_and_bulk() -> None:
    s = generate_a4(seed=DEFAULT_SEED)
    assert len(s.orders) == 60

    old_refs = {"a4_old_brand_1", "a4_old_brand_2", "a4_old_brand_3"}
    new_refs = {"a4_new_brand_1", "a4_new_brand_2", "a4_new_brand_3"}
    abandoned_refs = {"a4_abandoned_1", "a4_abandoned_2", "a4_abandoned_3"}

    for idx, order in enumerate(s.orders, start=1):
        refs = {ln.ref for ln in order.lines}
        qty_by_ref = {ln.ref: ln.quantity_milli for ln in order.lines}
        if idx < 15:
            assert old_refs.issubset(refs)
            assert new_refs.isdisjoint(refs)
        else:
            assert new_refs.issubset(refs)
            assert old_refs.isdisjoint(refs)

        if idx <= 20:
            assert abandoned_refs.issubset(refs)
        else:
            assert abandoned_refs.isdisjoint(refs)

        if idx in (28, 48):
            assert qty_by_ref["a4_bulk_1"] == 6000
            assert qty_by_ref["a4_bulk_2"] == 6000
        elif idx in (29, 30, 49, 50):
            assert "a4_bulk_1" not in qty_by_ref
            assert "a4_bulk_2" not in qty_by_ref
        else:
            assert qty_by_ref["a4_bulk_1"] == 2000
            assert qty_by_ref["a4_bulk_2"] == 2000


def test_archetype_a5_tight_budget_dinners_and_infeasible_case() -> None:
    s = generate_a5(seed=DEFAULT_SEED)
    assert len(s.orders) == 60
    assert s.budget_cap_minor == 220_000
    assert len(s.dinners) == 60 * 4
    assert all(d.locked for d in s.dinners)

    infeasible = [o for o in s.orders if o.is_infeasible_over_ceiling]
    feasible = [o for o in s.orders if not o.is_infeasible_over_ceiling]
    assert len(infeasible) == 1
    assert infeasible[0].human_spend_minor > 220_000
    assert infeasible[0].total.amount_minor > 220_000
    assert all(o.total.amount_minor <= 220_000 for o in feasible)
    assert any(o.human_spend_minor > 0 for o in feasible)
    binding = [o for o in feasible if o.dropped_for_budget_count > 0]
    assert len(binding) >= int(0.30 * len(feasible))


def test_archetype_aliases_and_unknown_error() -> None:
    expected_aliases = {
        "regular_weekly",
        "irregular_4_to_12d",
        "receipt_heavy_hybrid",
        "hard_allergen_novelty",
        "vacation_gaps",
        "a1",
        "a2",
        "a3",
        "a4",
        "a5",
    }
    assert expected_aliases.issubset(ARCHETYPE_ALIASES)

    for name in expected_aliases:
        scenario = generate_archetype(name)
        canonical = generate_archetype(scenario.archetype_id)
        assert scenario.digest() == canonical.digest()

    with pytest.raises(ValueError, match="Unknown archetype"):
        generate_archetype("does_not_exist")


def test_archetype_digests_byte_identical_across_pythonhashseed() -> None:
    code = (
        "import json; "
        "from skafferi_fixture.archetypes import generate_archetype; "
        "out = {k: generate_archetype(k).digest() for k in ('a1', 'a2', 'a3', 'a4', 'a5')}; "
        "print(json.dumps(out, sort_keys=True))"
    )
    results: list[str] = []
    for hash_seed in ("0", "1"):
        env = dict(os.environ)
        env["PYTHONHASHSEED"] = hash_seed
        proc = subprocess.run(  # noqa: S603
            [sys.executable, "-c", code],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        results.append(proc.stdout.strip())
    assert results[0] == results[1]
    parsed = json.loads(results[0])
    assert len(parsed) == 5
    assert all(len(digest) == 64 for digest in parsed.values())


# ---------------------------------------------------------------------------
# 3. Entry-point registry opt-in
# ---------------------------------------------------------------------------


def test_registry_requires_explicit_opt_in_for_fixture() -> None:
    with pytest.raises(ProviderLoadError, match="allow_fixture"):
        load("fixture")

    factory = load("fixture", allow_fixture=True)
    assert factory is provider
    assert factory.api_version == PROVIDER_API_VERSION
    assert factory.descriptor == FIXTURE_DESCRIPTOR
    assert factory.descriptor.kind is StoreKind.FIXTURE
    assert factory.descriptor.capabilities == frozenset(
        {
            ProviderCapability.CATALOG,
            ProviderCapability.HISTORY,
            ProviderCapability.CART,
            ProviderCapability.RECIPE_CART_GROUPS,
            ProviderCapability.RECIPES,
            ProviderCapability.DINNER_PAGES,
            ProviderCapability.SLOTS,
            ProviderCapability.POST_CHECKOUT_AMEND,
        }
    )
    assert factory.descriptor.pack_units == FIXTURE_PACK_UNITS


# ---------------------------------------------------------------------------
# 4. All 7 capability facets + CategoryMapper purely in memory
# ---------------------------------------------------------------------------


def test_category_mapper_determinism_and_explicit_storage_override() -> None:
    mapper = FixtureCategoryMapper()
    assert isinstance(mapper, CategoryMapper)

    frozen_fish = mapper.map_category(
        RawCategoryContext(
            store_key="fixture",
            category_path=("Andre produkter", "Fisk og sjømat"),
            classifiers=frozenset({"frysevare"}),
            name="Frossen laksefilet",
        )
    )
    assert frozen_fish.dept is Dept.FISH
    assert frozen_fish.storage is Storage.FROZEN
    assert frozen_fish.storage_confidence == "explicit"

    fresh_produce = mapper.map_category(
        RawCategoryContext(
            store_key="fixture",
            category_path=("Frukt og grønt",),
            classifiers=frozenset(),
            name="Gulrøtter 750 g",
        )
    )
    assert fresh_produce.dept is Dept.PRODUCE
    assert fresh_produce.storage is Storage.CHILLED
    assert fresh_produce.storage_confidence == "inferred_from_dept"

    fallback = mapper.map_category(
        RawCategoryContext(
            store_key="fixture",
            category_path=("Ukjent avdeling",),
            classifiers=frozenset(),
            name="Mystisk vare",
        )
    )
    assert fallback.dept is Dept.OTHER
    assert fallback.storage is Storage.AMBIENT
    assert fallback.storage_confidence == "inferred_from_dept"


@pytest.mark.asyncio
async def test_all_capability_facets_in_memory() -> None:
    handle, _ = _make_handle()

    assert isinstance(handle.catalog, Catalog)
    assert isinstance(handle.history, History)
    assert isinstance(handle.cart, Cart)
    assert isinstance(handle.recipes, Recipes)
    assert isinstance(handle.dinner_pages, DinnerPages)
    assert isinstance(handle.slots, Slots)
    assert isinstance(handle.amend, Amend)
    assert isinstance(handle.category_mapper, CategoryMapper)
    assert await handle.verify_auth() is True

    # Catalog
    assert handle.catalog is not None
    found = await handle.catalog.search_products("melk", limit=5)
    assert len(found) == 5
    first_ref = found[0].ref
    prod = await handle.catalog.get_product(first_ref)
    assert prod is not None
    assert prod.ref == first_ref
    assert prod.available is True
    assert await handle.catalog.get_product("nonexistent_sku") is None
    alts = await handle.catalog.get_alternatives(first_ref)
    assert all(a.ref != first_ref and a.available is True for a in alts)

    # History
    assert handle.history is not None
    all_orders = await handle.history.list_purchases()
    assert len(all_orders) == 40
    recent_orders = await handle.history.list_purchases(since=date(2024, 10, 15))
    assert len(recent_orders) == 3
    detail = await handle.history.get_purchase("SYN0006")
    assert detail is not None
    assert len(detail.removals) == 4
    assert detail.cutoff_at is not None
    assert detail.cutoff_at.tzinfo is UTC
    assert await handle.history.get_purchase("NO_SUCH_ORDER") is None

    # Cart: absolute quantities, negative rejection, recipe groups
    assert handle.cart is not None
    empty = await handle.cart.read_cart()
    assert empty.lines == ()
    assert empty.groups == ()

    with pytest.raises(ValueError, match="target_quantity_milli"):
        await handle.cart.set_line(first_ref, target_quantity_milli=-1000)

    c1 = await handle.cart.set_line(first_ref, target_quantity_milli=2000)
    assert [(ln.ref, ln.quantity_milli) for ln in c1.lines] == [(first_ref, 2000)]

    # Setting absolute target 3000 sets exact 3000 (not 2000 + 3000)
    c2 = await handle.cart.set_line(first_ref, target_quantity_milli=3000)
    assert [(ln.ref, ln.quantity_milli) for ln in c2.lines] == [(first_ref, 3000)]

    # Setting 0 removes line completely
    c3 = await handle.cart.set_line(first_ref, target_quantity_milli=0)
    assert c3.lines == ()

    # Batch set_lines with recipe group and remove_recipe_group
    second_ref = found[1].ref
    c4 = await handle.cart.set_lines(
        [
            CartLineTarget(
                ref=first_ref,
                target_quantity_milli=2000,
                from_recipe_ref="fixture:r002",
                from_recipe_portions=Decimal("4"),
            ),
            CartLineTarget(ref=second_ref, target_quantity_milli=1000),
        ]
    )
    assert len(c4.groups) == 1
    assert c4.groups[0].group_ref == "fixture:r002"
    assert {ln.ref: ln.quantity_milli for ln in c4.lines} == {
        first_ref: 2000,
        second_ref: 1000,
    }
    c5 = await handle.cart.remove_recipe_group("fixture:r002")
    assert c5.groups == ()
    assert [(ln.ref, ln.quantity_milli) for ln in c5.lines] == [(second_ref, 1000)]

    # Recipes
    assert handle.recipes is not None
    rec_matches = await handle.recipes.search_recipes("ørret", limit=5)
    assert rec_matches
    rec = await handle.recipes.get_recipe("fixture:r002")
    assert rec is not None
    assert rec.title == "Kremet ørret med couscous og grønnsaker"
    assert all(ing.portion_quantity_milli > 0 for ing in rec.ingredients)
    assert await handle.recipes.get_recipe("fixture:r999") is None

    # DinnerPages CRUD + probe_capabilities
    assert handle.dinner_pages is not None
    probes = await handle.dinner_pages.probe_capabilities()
    assert len(probes) == 2
    assert all(p.ok for p in probes)

    page = await handle.dinner_pages.create_page(
        title="Fredagstaco",
        description="Familiens taco",
        products={first_ref: 2},
    )
    assert (await handle.dinner_pages.get_page(page.list_ref)) == page
    assert len(await handle.dinner_pages.list_pages()) == 1

    updated = await handle.dinner_pages.update_page_text(
        page.list_ref, title="Lørdagstaco", description="Oppdatert"
    )
    assert updated.title == "Lørdagstaco"
    reprod = await handle.dinner_pages.set_page_products(page.list_ref, products={second_ref: 3})
    assert dict(reprod.products) == {second_ref: 3}
    assert (
        await handle.dinner_pages.upload_page_image(
            page.list_ref, source_image_url="https://images.example.invalid/taco.jpg"
        )
        is True
    )
    await handle.dinner_pages.delete_page(page.list_ref)
    assert await handle.dinner_pages.get_page(page.list_ref) is None

    # Slots: requires explicit known address_ref
    assert handle.slots is not None
    picker = await handle.slots.list_slots()
    assert len(picker.slots) == 14
    assert len(picker.addresses) == 1
    chosen_slot = picker.slots[0]
    addr_ref = picker.addresses[0].address_ref

    with pytest.raises(ValueError, match="address_ref"):
        await handle.slots.reserve_slot(
            slot_ref=chosen_slot.slot_ref, address_ref="", unattended=True
        )
    with pytest.raises(ValueError, match="address_ref"):
        await handle.slots.reserve_slot(
            slot_ref=chosen_slot.slot_ref, address_ref="wrong_addr", unattended=True
        )

    res = await handle.slots.reserve_slot(
        slot_ref=chosen_slot.slot_ref, address_ref=addr_ref, unattended=True
    )
    assert res.slot_ref == chosen_slot.slot_ref
    assert res.address_ref == addr_ref
    assert res.unattended is True
    picker_after = await handle.slots.list_slots()
    assert picker_after.is_unattended_selected is True
    assert any(s.slot_ref == chosen_slot.slot_ref and s.is_selected for s in picker_after.slots)

    # Amend: respects eligible_for_removal & entire_quantity_removal_only
    assert isinstance(handle.amend, FixtureAmend)
    handle.amend.configure_order_items(
        "SYN0040",
        [
            AmendableItem(
                "sku_flex", 3, eligible_for_removal=True, entire_quantity_removal_only=False
            ),
            AmendableItem(
                "sku_whole", 2, eligible_for_removal=True, entire_quantity_removal_only=True
            ),
            AmendableItem(
                "sku_locked", 1, eligible_for_removal=False, entire_quantity_removal_only=False
            ),
        ],
    )
    items = await handle.amend.get_amendable_items("SYN0040")
    assert len(items) == 3

    # Partial removal of sku_whole and removal of sku_locked -> manual_in_app
    amend_res = await handle.amend.remove_items(
        "SYN0040",
        removals={"sku_flex": 1, "sku_whole": 1, "sku_locked": 1},
    )
    assert dict(amend_res.removed) == {"sku_flex": 1}
    assert amend_res.manual_in_app == ("sku_locked", "sku_whole")
    assert amend_res.errors == ()

    # Full removal of entire_quantity_removal_only succeeds
    amend_full = await handle.amend.remove_items("SYN0040", removals={"sku_whole": 2})
    assert dict(amend_full.removed) == {"sku_whole": 2}
    assert amend_full.manual_in_app == ()

    await handle.aclose()


# ---------------------------------------------------------------------------
# 5. Fault-injection hooks (all 8 hooks verified)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fault_auth_failure_and_waf_challenge() -> None:
    handle, faults = _make_handle()
    assert handle.catalog is not None
    assert handle.cart is not None

    faults.auth_failure = True
    assert await handle.verify_auth() is False
    with pytest.raises(AuthFailedError):
        await handle.cart.read_cart()
    with pytest.raises(AuthFailedError):
        await handle.catalog.get_product("p1001")

    faults.auth_failure = False
    faults.waf_challenge = True
    with pytest.raises(WafChallengeError):
        await handle.verify_auth()
    with pytest.raises(WafChallengeError):
        await handle.cart.read_cart()

    faults.waf_challenge = False
    faults.auth_failure = True
    faults.auth_failure_status = 403
    with pytest.raises(AuthFailedError) as exc_403:
        await handle.cart.read_cart()
    assert exc_403.value.status_code == 403


@pytest.mark.asyncio
async def test_fault_sold_out_and_anonymous_empty_cart() -> None:
    handle, faults = _make_handle()
    assert handle.catalog is not None
    assert handle.cart is not None

    faults.sold_out_refs.add("p1001")
    prod = await handle.catalog.get_product("p1001")
    assert prod is not None
    assert prod.available is False

    await handle.cart.set_line("p1001", target_quantity_milli=2000)
    assert len((await handle.cart.read_cart()).lines) == 1

    faults.anonymous_empty_cart = True
    empty = await handle.cart.read_cart()
    assert empty.lines == ()
    assert empty.groups == ()

    faults.anonymous_empty_cart = False
    restored = await handle.cart.read_cart()
    assert [(ln.ref, ln.quantity_milli) for ln in restored.lines] == [("p1001", 2000)]


@pytest.mark.asyncio
async def test_fault_partial_write_fail_after() -> None:
    handle, faults = _make_handle()
    assert handle.cart is not None

    faults.partial_write_fail_after = 2
    targets = [
        CartLineTarget(ref="p1001", target_quantity_milli=1000),
        CartLineTarget(ref="p1088", target_quantity_milli=2000),
        CartLineTarget(ref="p1072", target_quantity_milli=3000),
    ]
    with pytest.raises(ProviderTransientError, match="after 2"):
        await handle.cart.set_lines(targets)

    # First 2 targets persisted, 3rd did not
    cart = await handle.cart.read_cart()
    assert {ln.ref: ln.quantity_milli for ln in cart.lines} == {
        "p1001": 1000,
        "p1088": 2000,
    }


@pytest.mark.asyncio
async def test_fault_stuck_grouped_recipe_refs() -> None:
    handle, faults = _make_handle()
    assert handle.cart is not None

    faults.stuck_grouped_recipe_refs.add("fixture:r002")
    await handle.cart.set_line(
        "p1165",
        target_quantity_milli=2000,
        from_recipe_ref="fixture:r002",
        from_recipe_portions=Decimal("4"),
    )
    # Loose and grouped slots are independent; zeroing loose leaves the grouped line intact.
    await handle.cart.set_line("p1165", target_quantity_milli=1000)
    both = await handle.cart.read_cart()
    assert [(ln.ref, ln.quantity_milli) for ln in both.lines] == [("p1165", 3000)]
    after_loose_zero = await handle.cart.set_line("p1165", target_quantity_milli=0)
    assert [(ln.ref, ln.quantity_milli) for ln in after_loose_zero.lines] == [("p1165", 2000)]
    # Zeroing the stuck grouped slot leaves it behind until explicit remove_recipe_group.
    after_group_zero = await handle.cart.set_line(
        "p1165", target_quantity_milli=0, from_recipe_ref="fixture:r002"
    )
    assert [(ln.ref, ln.quantity_milli) for ln in after_group_zero.lines] == [("p1165", 2000)]
    assert len(after_group_zero.groups) == 1

    # Explicit remove_recipe_group clears the stuck grouped line
    after_remove = await handle.cart.remove_recipe_group("fixture:r002")
    assert after_remove.lines == ()
    assert after_remove.groups == ()


@pytest.mark.asyncio
async def test_fault_unparseable_cutoff_and_transient_errors() -> None:
    handle, faults = _make_handle()
    assert handle.history is not None
    assert handle.catalog is not None
    assert handle.cart is not None
    assert handle.recipes is not None

    faults.unparseable_cutoff_orders.add("SYN0001")
    order_none = await handle.history.get_purchase("SYN0001")
    order_ok = await handle.history.get_purchase("SYN0002")
    assert order_none is not None
    assert order_none.cutoff_at is None
    assert order_ok is not None
    assert order_ok.cutoff_at is not None

    faults.transient_error_on.update({"get_product", "read_cart", "list_purchases", "get_recipe"})
    with pytest.raises(ProviderTransientError):
        await handle.catalog.get_product("p1001")
    with pytest.raises(ProviderTransientError):
        await handle.cart.read_cart()
    with pytest.raises(ProviderTransientError):
        await handle.history.list_purchases()
    with pytest.raises(ProviderTransientError):
        await handle.recipes.get_recipe("fixture:r002")


@pytest.mark.asyncio
async def test_fixture_review_regressions() -> None:
    # FIXTURE_PACK_UNITS is immutable.
    with pytest.raises(TypeError):
        FIXTURE_PACK_UNITS["new_unit"] = (FIXTURE_PACK_UNITS["boks"][0], 1000)  # type: ignore[index]

    # Named archetypes truthfully match their alias contracts.
    rw = generate_archetype("regular_weekly")
    rw_gaps = [
        (rw.orders[i].occurred_on - rw.orders[i - 1].occurred_on).days
        for i in range(1, len(rw.orders))
    ]
    assert all(g == 7 for g in rw_gaps)

    irr = generate_archetype("irregular_4_to_12d")
    irr_gaps = [
        (irr.orders[i].occurred_on - irr.orders[i - 1].occurred_on).days
        for i in range(1, len(irr.orders))
    ]
    assert all(4 <= g <= 12 for g in irr_gaps)

    han = generate_archetype("hard_allergen_novelty")
    assert any("novel" in p.ref for p in han.products)

    # set_lines and remove_items validate all entries before mutating state.
    handle, _ = _make_handle()
    assert handle.cart is not None
    assert isinstance(handle.amend, FixtureAmend)
    with pytest.raises(ValueError, match="both from_recipe_ref and from_list_ref"):
        await handle.cart.set_lines(
            [
                CartLineTarget(ref="p1001", target_quantity_milli=1000),
                CartLineTarget(
                    ref="p1088",
                    target_quantity_milli=1000,
                    from_recipe_ref="r1",
                    from_list_ref="l1",
                ),
            ]
        )
    assert (await handle.cart.read_cart()).lines == ()

    handle.amend.configure_order_items(
        "ATOMIC",
        [
            AmendableItem("a", 2, eligible_for_removal=True, entire_quantity_removal_only=False),
            AmendableItem("b", 2, eligible_for_removal=True, entire_quantity_removal_only=False),
        ],
    )
    with pytest.raises(ValueError, match="positive int"):
        await handle.amend.remove_items("ATOMIC", removals={"a": 1, "b": 0})
    remaining = {
        i.ref: i.quantity_ordered for i in await handle.amend.get_amendable_items("ATOMIC")
    }
    assert remaining == {"a": 2, "b": 2}
