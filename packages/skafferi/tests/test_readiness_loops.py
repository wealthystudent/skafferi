# SPDX-License-Identifier: Apache-2.0

"""End-to-end tests for closed-loop order sync, settlement, cart blockers, scheduler, and demo."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from skafferi.app import build_cli_runners, open_services
from skafferi.cli import EXIT_CONFIG, EXIT_OK, run_cli
from skafferi.clock import FixedClock
from skafferi.config.home import Home
from skafferi.config.write import update_limits, write_starter_config
from skafferi.identity.household import Provenance
from skafferi.identity.ids import StoreKey
from skafferi.identity.money import Money
from skafferi.identity.purchases import PurchaseKind, PurchaseStatus
from skafferi.identity.taxonomy import CategoryMapping, Dept, Storage
from skafferi.notify.models import Notification, NotifyResult
from skafferi.providers.models import (
    CartLineTarget,
    ProviderCart,
    ProviderCartLine,
    ProviderProduct,
    ProviderPurchaseDetail,
    ProviderPurchaseLine,
    ProviderPurchaseSummary,
    ProviderSlot,
    ProviderSlotPicker,
)
from skafferi.runtime.scheduler import run_job_once
from skafferi.services.ingestion import seed_fixture_demo
from skafferi.store.cart_repo import upsert_sku_record
from skafferi.store.domain_repo import (
    list_learning_posteriors,
    list_open_inbox_items,
    list_open_questions,
    list_recent_scorecards,
    upsert_household_setting,
    upsert_recipe,
)
from skafferi.store.poll_state import load_poll_record
from skafferi.store.sql import (
    SQL_OFFER_OBSERVATION_UPSERT,
    SQL_PURCHASE_EVENT_GET_BY_REF,
    SQL_PURCHASE_EVENT_INSERT,
    SQL_PURCHASE_LINE_LIST_FOR_PURCHASE,
)


class _RecordingNotifier:
    def __init__(self) -> None:
        self.sent: list[Notification] = []

    @property
    def name(self) -> str:
        return "recording"

    @property
    def supports_replace(self) -> bool:
        return True

    async def send(self, notification: Notification, /) -> NotifyResult:
        self.sent.append(notification)
        return NotifyResult(delivered=True, error_code=None)

    async def aclose(self) -> None:
        return None


def _init_fixture_home(
    tmp_path: Path, clock: FixedClock, *, ceiling: str | None = "4000.00"
) -> Home:
    del clock
    home = Home.from_root(tmp_path / "skafferi-home")
    write_starter_config(
        home,
        household_id="home",
        timezone="Europe/Oslo",
        locale="en",
        currency="NOK",
        store="fixture",
    )
    if ceiling is not None:
        update_limits(home.config_toml, enabled=True, max_cart_amount=ceiling)
    return home


@pytest.mark.asyncio
async def test_e2e_plan_sync_order_ingest_and_cross_date_settlement(tmp_path: Path) -> None:
    """Covers A1, A2, A3, A5 (slot fee fallback), A7 (cart cache), A8 (order update)."""
    # Plan on Monday 2026-12-21 for Friday 2026-12-25 delivery (different dates -> A3!).
    clock = FixedClock(datetime(2026, 12, 21, 10, 0, tzinfo=UTC))
    home = _init_fixture_home(tmp_path, clock, ceiling="5000.00")

    with open_services(home, "rw", clock=clock) as services:
        assert services.provider is not None
        await seed_fixture_demo(
            services.db,
            household_id=services.guards.household_id,
            store_key=services.config.provider.store,
            provider=services.provider,
            on=date(2026, 12, 21),
            now=clock.now(),
        )
        # Poll slots + cart so slot fees are cached (fixture cart starts empty with fee=None!).
        poll_res = await run_job_once(services, "poll_tick")
        assert "cart" in poll_res["ran"]  # type: ignore[operator]
        assert "orders" in poll_res["ran"]  # type: ignore[operator]
        assert "slots" in poll_res["ran"]  # type: ignore[operator]
        assert "catalogue" in poll_res["ran"]  # type: ignore[operator]

        # Plan 2 dinners anchored on Monday 2026-12-21 and build + sync proposal.
        recipes = await services.meals.search_recipes(query="", limit=2, include_store=False)
        assert len(recipes) >= 2
        await services.meals.plan_dinners(
            cycle_anchor_on=date(2026, 12, 21),
            selections=[
                {"plan_date": "2026-12-21", "recipe_id": str(recipes[0]["recipe_id"])},
                {"plan_date": "2026-12-22", "recipe_id": str(recipes[1]["recipe_id"])},
            ],
            person_chose=True,
            actor="cli",
        )
        prop = await services.cart.build_proposal(
            cycle_anchor_on=date(2026, 12, 21), horizon_days=7, dry_run=False, actor="cli"
        )
        pid = int(str(prop["proposal_id"]))
        sync = await services.cart.sync_proposal(
            proposal_id=pid, authority="local_cli", dry_run=False, actor="cli"
        )
        assert sync["status"] == "applied"
        assert sync["write_id"] is not None

        # A7: poll_tick must keep cached cart lines in poll_state instead of wiping them.
        clock.advance(15 * 60)
        await run_job_once(services, "poll_tick")
        cached = await services.cart.check_cart(use_live=False)
        assert cached["source"] == "cache"
        assert int(str(cached["line_count"])) > 0
        cart_rec = load_poll_record(services.db, services.guards.household_id, "cart:fixture")
        assert cart_rec is not None
        cart_detail = json.loads(cart_rec.detail_json)
        assert int(cart_detail["line_count"]) > 0
        assert len(cart_detail["lines"]) > 0

        # A2: header-only order with 0 lines MUST NOT poison posteriors on settlement.
        with services.db.transaction() as conn:
            conn.execute(
                SQL_PURCHASE_EVENT_INSERT,
                (
                    "home",
                    "fixture",
                    "hdr-only-1",
                    "main_order",
                    "source_default",
                    "delivered",
                    "2026-12-24T12:00:00Z",
                    "2026-12-25",
                    "2026-12-25T08:00:00Z",
                    None,
                    150_000,
                    4900,
                    "NOK",
                    0,
                    None,
                    None,
                    "2026-12-25T09:00:00Z",
                    "2026-12-25T09:00:00Z",
                ),
            )
        hdr_row = services.db.connection.execute(
            SQL_PURCHASE_EVENT_GET_BY_REF, ("home", "fixture", "hdr-only-1")
        ).fetchone()
        assert hdr_row is not None
        hdr_pid = int(hdr_row[0])

        # Advance past delivery + 3 days (daytime Oslo) -> 0-line order MUST NOT reconcile!
        target_dt = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
        clock.advance(int((target_dt - clock.now()).total_seconds()))
        post_before = list_learning_posteriors(services.db, services.guards.household_id)
        zero_res = await services.retro.settle_delivery(
            purchase_id=hdr_pid,
            cycle_id="2026-12-25",
            cycle_anchor_on=date(2026, 12, 25),
        )
        assert zero_res["settled"] is False
        assert zero_res["reason"] == "missing_purchase_lines"
        assert list_learning_posteriors(services.db, services.guards.household_id) == post_before

        # A1 + A8: now provider returns the real order detail with lines (delivered on 2026-12-25).
        prop_lines = prop["lines"]
        assert isinstance(prop_lines, list)
        assert len(prop_lines) > 0
        detail_lines: list[ProviderPurchaseLine] = []
        for raw_ln in prop_lines:
            assert isinstance(raw_ln, dict)
            sid_int = int(str(raw_ln["sku_id"]))
            sku_row = services.db.connection.execute(
                "SELECT ref, name FROM sku WHERE sku_id = ?", (sid_int,)
            ).fetchone()
            assert sku_row is not None
            qty_m = int(str(raw_ln["quantity_milli"]))
            up = int(str(raw_ln["unit_price_minor"] or 3000))
            detail_lines.append(
                ProviderPurchaseLine(
                    ref=str(sku_row[0]),
                    name_at_purchase=str(sku_row[1]),
                    quantity_milli=qty_m,
                    gross=Money(max(100, round(up * qty_m / 1000)), "NOK"),
                    had_discount=False,
                )
            )
        order_total = sum(ln.gross.amount_minor for ln in detail_lines)

        class _StubHistory:
            def __init__(self, status: PurchaseStatus, total_m: int) -> None:
                self._status = status
                self._total_m = total_m

            async def list_purchases(
                self, *, since: date | None = None, max_pages: int = 50
            ) -> tuple[ProviderPurchaseSummary, ...]:
                del since, max_pages
                return (
                    ProviderPurchaseSummary(
                        external_ref="hdr-only-1",
                        kind_hint=PurchaseKind.MAIN_ORDER,
                        status=self._status,
                        occurred_on=date(2026, 12, 25),
                        occurred_at=datetime(2026, 12, 25, 8, 0, tzinfo=UTC),
                        total=Money(self._total_m, "NOK"),
                    ),
                )

            async def get_purchase(self, external_ref: str, /) -> ProviderPurchaseDetail | None:
                if external_ref != "hdr-only-1":
                    return None
                return ProviderPurchaseDetail(
                    external_ref="hdr-only-1",
                    kind_hint=PurchaseKind.MAIN_ORDER,
                    status=self._status,
                    ordered_at=datetime(2026, 12, 24, 12, 0, tzinfo=UTC),
                    occurred_on=date(2026, 12, 25),
                    occurred_at=datetime(2026, 12, 25, 8, 0, tzinfo=UTC),
                    cutoff_at=datetime(2026, 12, 24, 19, 0, tzinfo=UTC),
                    total=Money(self._total_m, "NOK"),
                    delivery_fee=Money(4900, "NOK"),
                    lines=tuple(detail_lines),
                    removals=(),
                    recipes=(),
                    fetched_at=clock.now(),
                )

        # Swap history facet on services.provider returning SETTLED (as Oda does on day +3)
        # and run poll_tick -> must backfill lines AND store as 'delivered' for local settlement!
        patched_provider = replace(
            services.provider,
            history=_StubHistory(PurchaseStatus.SETTLED, order_total),  # type: ignore[arg-type]
        )
        patched_services = replace(services, provider=patched_provider)
        clock.advance(70 * 60)
        await run_job_once(patched_services, "poll_tick")

        saved_lines = services.db.connection.execute(
            SQL_PURCHASE_LINE_LIST_FOR_PURCHASE, (hdr_pid,)
        ).fetchall()
        assert len(saved_lines) == len(detail_lines)
        status_before_settle = services.db.connection.execute(
            "SELECT status FROM purchase_event WHERE purchase_id = ?", (hdr_pid,)
        ).fetchone()
        assert status_before_settle is not None
        assert str(status_before_settle[0]) == "delivered"

        # A3: settle_due_deliveries matches Monday's applied write ledger to Friday's order
        # and binds cart_write_ledger.bound_purchase_id atomically!
        settled = await services.retro.settle_due_deliveries()
        assert len(settled) == 1
        assert settled[0]["settled"] is True
        assert settled[0]["reconciled"] is True
        assert settled[0]["cycle_id"] == "2026-12-21"
        assert float(str(settled[0]["precision_lines"])) == pytest.approx(1.0)
        bound_row = services.db.connection.execute(
            "SELECT bound_purchase_id FROM cart_write_ledger WHERE write_id = ?",
            (str(sync["write_id"]),),
        ).fetchone()
        assert bound_row is not None
        assert int(bound_row[0]) == hdr_pid
        scorecards = list_recent_scorecards(services.db, services.guards.household_id, limit=5)
        assert len(scorecards) == 1
        assert scorecards[0]["cycle_id"] == "2026-12-21"

        # Re-running settle_delivery for the same purchase_id (even under a different cycle_id)
        # MUST be idempotent and never double-reconcile.
        again = await services.retro.settle_delivery(
            purchase_id=hdr_pid,
            cycle_id="2026-12-25",
            cycle_anchor_on=date(2026, 12, 25),
        )
        assert again["already_settled"] is True
        assert again["cycle_id"] == "2026-12-21"


@pytest.mark.asyncio
async def test_sold_out_locked_dinner_ingredient_repairs_or_skips_instead_of_blocking_all(
    tmp_path: Path,
) -> None:
    """Covers A5: sold-out dinner item uses safe stand-in or skips + alerts cleanly."""
    clock = FixedClock(datetime(2026, 12, 22, 10, 0, tzinfo=UTC))
    home = _init_fixture_home(tmp_path, clock, ceiling="5000.00")

    with open_services(home, "rw", clock=clock) as services:
        assert services.provider is not None
        on = date(2026, 12, 22)
        mapping = CategoryMapping(Dept.PRODUCE, Storage.CHILLED, "explicit", "veg", "Veg")
        sku_ok = upsert_sku_record(
            services.db,
            store_key=StoreKey("fixture"),
            ref="1001",
            name="Carrots 1kg",
            brand=None,
            gtin=None,
            gtin_restricted=False,
            mapping=mapping,
            generic_name=None,
            is_organic=False,
            quantity=None,
            image_url=None,
            on=on,
            now=clock.now(),
        )
        sku_sold = upsert_sku_record(
            services.db,
            store_key=StoreKey("fixture"),
            ref="1002",
            name="Fresh Basil",
            brand=None,
            gtin=None,
            gtin_restricted=False,
            mapping=mapping,
            generic_name=None,
            is_organic=False,
            quantity=None,
            image_url=None,
            on=on,
            now=clock.now(),
        )
        with services.db.transaction() as conn:
            for sid in (sku_ok.sku_id, sku_sold.sku_id):
                conn.execute(
                    SQL_OFFER_OBSERVATION_UPSERT,
                    (
                        int(sid),
                        "",
                        on.isoformat(),
                        "catalogue",
                        3000,
                        "NOK",
                        0,
                        1,
                        "2026-12-22T09:00:00Z",
                        "2026-12-22T09:00:00Z",
                    ),
                )
        upsert_recipe(
            services.db,
            household_id=services.guards.household_id,
            recipe_id="fixture:r-test",
            source="fixture",
            title="Test Soup",
            ingredients=[
                {
                    "sku_id": int(sku_ok.sku_id),
                    "name": "Carrots 1kg",
                    "portion_quantity_milli": 500,
                },
                {
                    "sku_id": int(sku_sold.sku_id),
                    "name": "Fresh Basil",
                    "portion_quantity_milli": 250,
                },
            ],
            now=clock.now(),
        )
        await services.meals.plan_dinners(
            cycle_anchor_on=on,
            selections=[{"plan_date": on.isoformat(), "recipe_id": "fixture:r-test"}],
            person_chose=True,
            actor="cli",
        )
        prop = await services.cart.build_proposal(
            cycle_anchor_on=on, horizon_days=7, dry_run=False, actor="cli"
        )
        pid = int(str(prop["proposal_id"]))

        # Live provider reports sku_sold (1002) is sold out with no alternatives, cart fee=None,
        # and slots has a valid slot at 49 NOK.
        cart_state: dict[str, int] = {}

        class _Cart:
            async def read_cart(self) -> ProviderCart:
                return ProviderCart(
                    lines=tuple(
                        ProviderCartLine(
                            ref=ref,
                            name=ref,
                            quantity_milli=qty,
                            unit_price=Money(3000, "NOK"),
                        )
                        for ref, qty in sorted(cart_state.items())
                        if qty > 0
                    ),
                    groups=(),
                    delivery_fee=None,
                    currency="NOK",
                    fetched_at=clock.now(),
                )

            async def set_line(self, target: CartLineTarget) -> ProviderCart:
                return await self.set_lines((target,))

            async def set_lines(self, targets: Sequence[CartLineTarget]) -> ProviderCart:
                for t in targets:
                    if t.target_quantity_milli <= 0:
                        cart_state.pop(t.ref, None)
                    else:
                        cart_state[t.ref] = t.target_quantity_milli
                return await self.read_cart()

            async def remove_recipe_group(self, recipe_ref: str) -> ProviderCart:
                del recipe_ref
                return await self.read_cart()

        class _Catalog:
            async def get_product(self, ref: str, /) -> ProviderProduct | None:
                return ProviderProduct(
                    ref=ref,
                    name="Carrots 1kg" if ref == "1001" else "Fresh Basil",
                    brand=None,
                    gtin=None,
                    category_path=("Frukt og grønt",),
                    classifiers=frozenset(),
                    is_organic=False,
                    quantity=None,
                    unit_price=Money(3000, "NOK"),
                    is_discounted=False,
                    available=(ref != "1002"),
                    generic_name=None,
                    image_url=None,
                    alternative_refs=(),
                    allergens=(),
                    observed_at=clock.now(),
                )

            async def search_products(
                self, query: str, /, *, limit: int = 20
            ) -> tuple[ProviderProduct, ...]:
                del query, limit
                return ()

            async def get_alternatives(self, ref: str, /) -> tuple[ProviderProduct, ...]:
                del ref
                return ()

        class _Slots:
            async def list_slots(self) -> ProviderSlotPicker:
                return ProviderSlotPicker(
                    slots=(
                        ProviderSlot(
                            slot_ref="s1",
                            starts_at=datetime(2026, 12, 24, 7, 0, tzinfo=UTC),
                            ends_at=datetime(2026, 12, 24, 9, 0, tzinfo=UTC),
                            cutoff_at=datetime(2026, 12, 23, 19, 0, tzinfo=UTC),
                            price=Money(4900, "NOK"),
                            is_full=False,
                            is_unavailable=False,
                            is_cheapest=True,
                            is_selected=False,
                        ),
                    ),
                    addresses=(),
                    unattended_available=True,
                    is_unattended_selected=False,
                    currency="NOK",
                    fetched_at=clock.now(),
                )

            async def reserve_slot(
                self, slot_ref: str, *, address_ref: str | None = None, unattended: bool = True
            ) -> object:
                del slot_ref, address_ref, unattended
                raise NotImplementedError

        services.cart._provider = replace(
            services.provider,
            cart=_Cart(),  # type: ignore[arg-type]
            catalog=_Catalog(),  # type: ignore[arg-type]
            slots=_Slots(),  # type: ignore[arg-type]
        )
        res = await services.cart.sync_proposal(
            proposal_id=pid, authority="local_cli", dry_run=False, actor="cli"
        )
        assert res["status"] == "applied"
        assert "1001" in cart_state
        assert "1002" not in cart_state
        skipped = res.get("skipped_sold_out")
        assert isinstance(skipped, list)
        assert len(skipped) == 1
        assert skipped[0]["store_ref"] == "1002"
        inbox = list_open_inbox_items(services.db, services.guards.household_id)
        assert any(it.kind == "sold_out" for it in inbox)


@pytest.mark.asyncio
async def test_scheduler_notifications_thaw_deadline_fallback_and_daily_backup(
    tmp_path: Path,
) -> None:
    """Covers A4, A9, A10 (thaw, localized pushes, deadline fallback, daily reestimate + backup)."""
    clock = FixedClock(datetime(2026, 12, 22, 16, 0, tzinfo=UTC))
    home = _init_fixture_home(tmp_path, clock, ceiling="4000.00")
    notifier = _RecordingNotifier()

    with open_services(home, "rw", clock=clock) as services:
        services.notify_gate._notifier = notifier
        assert services.provider is not None
        on = date(2026, 12, 22)
        tomorrow = on + timedelta(days=1)
        frozen_map = CategoryMapping(Dept.FISH, Storage.FROZEN, "explicit", "fish", "Fish")
        frozen_sku = upsert_sku_record(
            services.db,
            store_key=StoreKey("fixture"),
            ref="f-cod-1",
            name="Frozen Cod Fillets",
            brand=None,
            gtin=None,
            gtin_restricted=False,
            mapping=frozen_map,
            generic_name=None,
            is_organic=False,
            quantity=None,
            image_url=None,
            on=on,
            now=clock.now(),
        )
        upsert_recipe(
            services.db,
            household_id=services.guards.household_id,
            recipe_id="fixture:r-cod",
            source="fixture",
            title="Baked Cod",
            ingredients=[
                {
                    "sku_id": int(frozen_sku.sku_id),
                    "name": "Frozen Cod Fillets",
                    "portion_quantity_milli": 250,
                }
            ],
            now=clock.now(),
        )
        await services.meals.plan_dinners(
            cycle_anchor_on=on,
            selections=[
                {"plan_date": on.isoformat(), "recipe_id": "fixture:r-cod"},
                {"plan_date": tomorrow.isoformat(), "recipe_id": "fixture:r-cod"},
            ],
            person_chose=True,
            actor="cli",
        )

        # A9 + A10: dinner_and_thaw pushes human-readable dinner AND thaw reminder!
        dt_res = await run_job_once(services, "dinner_and_thaw")
        assert dt_res["notified"] is True
        assert dt_res["thaw_notified"] is True
        assert dt_res["thaw_ingredient"] == "Frozen Cod Fillets"
        titles = [n.title for n in notifier.sent]
        bodies = [n.body for n in notifier.sent]
        assert "Tonight's dinner" in titles
        assert "Remember to thaw" in titles
        assert any("Frozen Cod Fillets" in b for b in bodies)

        # Daily job: runs re-estimation AND creates a WAL-safe daily SQLite backup!
        daily_res = await run_job_once(services, "daily")
        bpath = daily_res.get("backup_path")
        assert isinstance(bpath, str)
        assert Path(bpath).exists()
        assert Path(bpath).name == "daily-2026-12-22.db"

        # A4 + A9: auto-trigger deadline_guard within 2h of cutoff with clean localized alert!
        notifier.sent.clear()
        upsert_household_setting(
            services.db,
            household_id=services.guards.household_id,
            key="budget_target_minor",
            value=250_000,
            provenance=Provenance.OBSERVED,
            source="bootstrap",
            now=clock.now(),
        )
        # Seed cached slot with cutoff in 30 minutes.
        cutoff_dt = clock.now() + timedelta(minutes=30)
        with services.db.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO poll_state "
                "(household_id, task_key, ok, last_run_at, last_ok_at, "
                "duration_ms, error_code, detail_json) "
                "VALUES (?, 'slots:fixture', 1, ?, ?, NULL, NULL, ?)",
                (
                    "home",
                    clock.now().isoformat().replace("+00:00", "Z"),
                    clock.now().isoformat().replace("+00:00", "Z"),
                    json.dumps(
                        {
                            "phase": "deadline_approaching",
                            "slots": [
                                {
                                    "slot_ref": "slot-1",
                                    "delivery_date": (on + timedelta(days=1)).isoformat(),
                                    "cutoff_at": cutoff_dt.isoformat().replace("+00:00", "Z"),
                                    "price_minor": 4900,
                                    "currency": "NOK",
                                    "is_cheapest": True,
                                    "is_selected": False,
                                    "is_full": False,
                                    "is_unavailable": False,
                                }
                            ],
                        }
                    ),
                ),
            )
        dg_res = await run_job_once(services, "deadline_guard")
        assert dg_res["acted"] is True
        assert any(n.title == "Order deadline in 1 hour" for n in notifier.sent)
        assert all("deadline_1h" not in n.title and "cutoff:" not in n.body for n in notifier.sent)


def test_cli_init_demo_and_preflight_ready_out_of_the_box(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Turnkey quickstart: init --store fixture --demo + preflight + cards work immediately."""
    clock = FixedClock(datetime(2026, 12, 26, 10, 0, tzinfo=UTC))
    runners = build_cli_runners(clock=clock)
    home_dir = tmp_path / "demo-home"

    rc_init = run_cli(
        [
            "--home",
            str(home_dir),
            "--json",
            "init",
            "--store",
            "fixture",
            "--locale",
            "en",
            "--demo",
        ],
        runners=runners,
        clock=clock,
    )
    assert rc_init == EXIT_OK
    init_out = json.loads(capsys.readouterr().out)
    assert init_out["demo"]["orders_seeded"] == 40
    assert init_out["demo"]["dinners_planned"] == 4
    assert init_out["demo"]["sync_status"] == "applied"

    rc_pre = run_cli(
        ["--home", str(home_dir), "--json", "preflight"],
        runners=runners,
        clock=clock,
    )
    assert rc_pre == EXIT_OK
    pre_out = json.loads(capsys.readouterr().out)
    assert pre_out["ok"] is True
    assert pre_out["checks"]["database"]["orders"] == 40
    assert pre_out["checks"]["provider"]["authenticated"] is True

    rc_week = run_cli(
        ["--home", str(home_dir), "card", "week"],
        runners=runners,
        clock=clock,
    )
    assert rc_week == EXIT_OK
    week_text = capsys.readouterr().out
    assert "Week plan" in week_text
    assert "No dinners planned yet." not in week_text

    rc_stock = run_cli(
        ["--home", str(home_dir), "card", "stock_check"],
        runners=runners,
        clock=clock,
    )
    assert rc_stock == EXIT_OK
    _ = capsys.readouterr().out

    rc_cart = run_cli(
        ["--home", str(home_dir), "card", "cart_summary"],
        runners=runners,
        clock=clock,
    )
    assert rc_cart == EXIT_OK
    cart_text = capsys.readouterr().out
    assert "Cart summary" in cart_text


@pytest.mark.asyncio
async def test_budget_watch_and_missed_order_daily_reestimation(tmp_path: Path) -> None:
    """Covers A10 budget watch alert and daily re-estimation + missed-order question."""
    clock = FixedClock(datetime(2026, 12, 21, 10, 0, tzinfo=UTC))
    home = _init_fixture_home(tmp_path, clock, ceiling="5000.00")
    notifier = _RecordingNotifier()

    with open_services(home, "rw", clock=clock) as services:
        services.notify_gate._notifier = notifier
        assert services.provider is not None
        await seed_fixture_demo(
            services.db,
            household_id=services.guards.household_id,
            store_key=services.config.provider.store,
            provider=services.provider,
            on=date(2026, 12, 21),
            now=clock.now(),
        )
        # Set a low budget target so the synced cart triggers budget_watch_trim on poll_tick.
        upsert_household_setting(
            services.db,
            household_id=services.guards.household_id,
            key="budget_target_minor",
            value=20_000,
            provenance=Provenance.STATED,
            source="cli",
            now=clock.now(),
        )
        await run_job_once(services, "poll_tick")
        recipes = await services.meals.search_recipes(query="", limit=2, include_store=False)
        await services.meals.plan_dinners(
            cycle_anchor_on=date(2026, 12, 21),
            selections=[
                {"plan_date": "2026-12-21", "recipe_id": str(recipes[0]["recipe_id"])},
                {"plan_date": "2026-12-22", "recipe_id": str(recipes[1]["recipe_id"])},
            ],
            person_chose=True,
            actor="cli",
        )
        prop = await services.cart.build_proposal(
            cycle_anchor_on=date(2026, 12, 21), horizon_days=7, dry_run=False, actor="cli"
        )
        sync = await services.cart.sync_proposal(
            proposal_id=int(str(prop["proposal_id"])),
            authority="local_cli",
            dry_run=False,
            actor="cli",
        )
        assert sync["status"] == "applied"

        # Next cart poll sees live total > 1.10 * budget_target_minor -> emits budget alert!
        clock.advance(15 * 60)
        await run_job_once(services, "poll_tick")
        assert any(n.title == "Budget check" for n in notifier.sent)

        # Advance 4 days without any store order -> daily job files missed-order question!
        clock.advance(4 * 86400)
        daily = await run_job_once(services, "daily")
        reest = daily.get("reestimation")
        assert isinstance(reest, dict)
        assert "2026-12-21" in reest["missed_order_questions"]  # type: ignore[operator]
        open_q = list_open_questions(services.db, services.guards.household_id)
        assert any(q.subject == "missed_order:2026-12-21" for q in open_q)
        # STATED budget_target_minor must NOT be overwritten by daily re-estimation!
        row = services.db.connection.execute(
            "SELECT value_json, provenance FROM household_setting "
            "WHERE household_id = 'home' AND key = 'budget_target_minor' "
            "  AND effective_until IS NULL"
        ).fetchone()
        assert row is not None
        assert int(json.loads(str(row[0]))) == 20_000
        assert str(row[1]) == "stated"


def test_init_demo_refuses_existing_home(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Review P0 #1: init --demo must NEVER touch an existing household config or DB."""
    clock = FixedClock(datetime(2026, 12, 26, 10, 0, tzinfo=UTC))
    runners = build_cli_runners(clock=clock)
    home_dir = tmp_path / "existing-oda-home"

    rc_init = run_cli(
        ["--home", str(home_dir), "--json", "init", "--store", "oda", "--locale", "nb"],
        runners=runners,
        clock=clock,
    )
    assert rc_init == EXIT_OK
    _ = capsys.readouterr()
    before_cfg = (home_dir / "config.toml").read_text(encoding="utf-8")

    rc_demo = run_cli(
        [
            "--home",
            str(home_dir),
            "--json",
            "init",
            "--store",
            "fixture",
            "--locale",
            "en",
            "--demo",
        ],
        runners=runners,
        clock=clock,
    )
    assert rc_demo == EXIT_CONFIG
    err_out = json.loads(capsys.readouterr().out)
    assert "fresh empty" in str(err_out.get("error", ""))
    assert (home_dir / "config.toml").read_text(encoding="utf-8") == before_cfg


@pytest.mark.asyncio
async def test_review_safety_invariants_live_fee_open_order_and_failed_cart_poll(
    tmp_path: Path,
) -> None:
    """Covers review #5 (no stale slot fee), #6 (no fallback after open order), #9 (failed poll)."""
    clock = FixedClock(datetime(2026, 12, 22, 10, 0, tzinfo=UTC))
    home = _init_fixture_home(tmp_path, clock, ceiling="4000.00")

    with open_services(home, "rw", clock=clock) as services:
        assert services.provider is not None
        on = date(2026, 12, 22)

        # #5: Seed stale cached cheap slot, but live slots returns empty -> must fail closed!
        with services.db.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO poll_state "
                "(household_id, task_key, ok, last_run_at, last_ok_at, "
                "duration_ms, error_code, detail_json) "
                "VALUES (?, 'slots:fixture', 1, ?, ?, NULL, NULL, ?)",
                (
                    "home",
                    "2026-12-20T10:00:00Z",
                    "2026-12-20T10:00:00Z",
                    json.dumps(
                        {
                            "phase": "planning_open",
                            "slots": [
                                {
                                    "slot_ref": "stale-cheap",
                                    "delivery_date": "2026-12-24",
                                    "cutoff_at": "2026-12-23T19:00:00Z",
                                    "price_minor": 0,
                                    "currency": "NOK",
                                    "is_selected": True,
                                    "is_full": False,
                                    "is_unavailable": False,
                                }
                            ],
                        }
                    ),
                ),
            )

        class _EmptySlots:
            async def list_slots(self) -> ProviderSlotPicker:
                return ProviderSlotPicker(
                    slots=(),
                    addresses=(),
                    unattended_available=True,
                    is_unattended_selected=False,
                    currency="NOK",
                    fetched_at=clock.now(),
                )

            async def reserve_slot(
                self, slot_ref: str, *, address_ref: str | None = None, unattended: bool = True
            ) -> object:
                del slot_ref, address_ref, unattended
                raise NotImplementedError

        orig_provider = services.provider
        services.cart._provider = replace(  # type: ignore[assignment]
            orig_provider,
            slots=_EmptySlots(),  # type: ignore[arg-type]
        )
        fee = await services.cart._resolve_conservative_slot_fee_minor(
            on=on, now=clock.now(), require_live=True
        )
        assert fee is None
        services.cart._provider = orig_provider

        # #9: Failed live cart poll MUST record ok=False backoff and NOT overwrite fetched_at.
        with services.db.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO poll_state "
                "(household_id, task_key, ok, last_run_at, last_ok_at, "
                "duration_ms, error_code, detail_json) "
                "VALUES (?, 'cart:fixture', 1, ?, ?, NULL, NULL, ?)",
                (
                    "home",
                    "2026-12-22T09:00:00Z",
                    "2026-12-22T09:00:00Z",
                    json.dumps(
                        {
                            "phase": "planning_open",
                            "fetched_at": "2026-12-22T09:00:00Z",
                            "line_count": 2,
                            "lines": [],
                        }
                    ),
                ),
            )

        class _FailingCart:
            async def read_cart(self) -> ProviderCart:
                from skafferi.providers.errors import ProviderTransientError

                raise ProviderTransientError("fixture", "simulated outage")

            async def set_line(self, target: CartLineTarget) -> ProviderCart:
                del target
                raise NotImplementedError

            async def set_lines(self, targets: Sequence[CartLineTarget]) -> ProviderCart:
                del targets
                raise NotImplementedError

            async def remove_recipe_group(self, recipe_ref: str) -> ProviderCart:
                del recipe_ref
                raise NotImplementedError

        failing_provider = replace(orig_provider, cart=_FailingCart())  # type: ignore[arg-type]
        services.cart._provider = failing_provider
        patched_services = replace(services, provider=failing_provider)
        poll_out = await run_job_once(patched_services, "poll_tick")
        assert "cart" in poll_out["errors"]  # type: ignore[operator]
        cart_rec = load_poll_record(services.db, services.guards.household_id, "cart:fixture")
        assert cart_rec is not None
        assert cart_rec.ok is False
        assert json.loads(cart_rec.detail_json)["fetched_at"] == "2026-12-22T09:00:00Z"
        services.cart._provider = orig_provider

        # #6: Placed open order with cutoff_at=None MUST block deadline_guard fallback.
        with services.db.transaction() as conn:
            conn.execute(
                SQL_PURCHASE_EVENT_INSERT,
                (
                    "home",
                    "fixture",
                    "placed-no-cutoff-1",
                    "main_order",
                    "source_default",
                    "placed",
                    "2026-12-22T09:30:00Z",
                    "2026-12-24",
                    "2026-12-24T08:00:00Z",
                    None,
                    200_000,
                    4900,
                    "NOK",
                    0,
                    None,
                    None,
                    "2026-12-22T09:30:00Z",
                    "2026-12-22T09:30:00Z",
                ),
            )
            cutoff_soon = clock.now() + timedelta(hours=2)
            conn.execute(
                "INSERT OR REPLACE INTO poll_state "
                "(household_id, task_key, ok, last_run_at, last_ok_at, "
                "duration_ms, error_code, detail_json) "
                "VALUES (?, 'slots:fixture', 1, ?, ?, NULL, NULL, ?)",
                (
                    "home",
                    clock.now().isoformat().replace("+00:00", "Z"),
                    clock.now().isoformat().replace("+00:00", "Z"),
                    json.dumps(
                        {
                            "phase": "deadline_approaching",
                            "slots": [
                                {
                                    "slot_ref": "slot-soon",
                                    "delivery_date": "2026-12-24",
                                    "cutoff_at": cutoff_soon.isoformat().replace("+00:00", "Z"),
                                    "price_minor": 4900,
                                    "currency": "NOK",
                                    "is_cheapest": True,
                                    "is_selected": False,
                                    "is_full": False,
                                    "is_unavailable": False,
                                }
                            ],
                        }
                    ),
                ),
            )
        dg = await run_job_once(services, "deadline_guard")
        assert dg["acted"] is False
        assert dg["reason"] == "nothing_owed"
