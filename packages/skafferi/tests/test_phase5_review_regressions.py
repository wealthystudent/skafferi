# SPDX-License-Identifier: Apache-2.0

"""Regression tests for Phase 5 cross-family security and correctness review findings."""

import asyncio
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from skafferi.app import open_services
from skafferi.clock import FixedClock, format_utc
from skafferi.config.home import Home, init_home
from skafferi.config.write import update_limits, write_starter_config
from skafferi.identity.allergens import Eu14Allergen
from skafferi.identity.cart_contract import AppliedCartDelta
from skafferi.identity.ids import SkuId, StoreKey
from skafferi.identity.money import Money
from skafferi.identity.taxonomy import CategoryMapping, Dept, Storage
from skafferi.mcp import McpRuntime, scrub_text
from skafferi.providers.models import (
    AmendableItem,
    AmendResult,
    CartLineTarget,
    ProviderCart,
    ProviderCartLine,
)
from skafferi.services.cart import ProviderCartGateway
from skafferi.services.guards import ServiceError
from skafferi.store.cart_repo import upsert_sku_record
from skafferi.store.domain_repo import (
    close_household_rule,
    list_active_presence_slots,
    upsert_household_rule,
    upsert_presence_slot,
)
from skafferi.store.sql import (
    SQL_OFFER_OBSERVATION_UPSERT,
    SQL_PURCHASE_EVENT_INSERT,
    SQL_STORE_UPSERT,
)


def _setup_home(tmp_path: Path, clock: FixedClock) -> Home:
    home = Home.from_root(tmp_path)
    init_home(home)
    write_starter_config(home, store="fixture")
    update_limits(home.config_toml, max_cart_amount="3000.00")
    with open_services(home, "rw", clock=clock):
        pass
    return home


@pytest.mark.asyncio
async def test_f1_mcp_cannot_replace_hard_rule_with_different_allergen(tmp_path: Path) -> None:
    clock = FixedClock(datetime(2026, 11, 16, 10, 0, tzinfo=UTC))
    home = _setup_home(tmp_path, clock)
    with open_services(home, "rw", clock=clock) as services:
        hh = services.guards.household_id
        upsert_household_rule(
            services.db,
            household_id=hh,
            rule_id="alg-peanuts",
            kind="exclude",
            pattern="peanuts",
            match_on="eu14",
            eu14_code=Eu14Allergen.PEANUTS,
            severity="hard",
            allow_may_contain=False,
            source="stated",
            now=clock.now(),
        )
        runtime = McpRuntime(services)
        # Same rule_id, severity still 'hard', but swaps peanuts -> celery: MUST be rejected!
        res = await runtime.dispatch_tool(
            scope="mcp_default",
            bucket_key="tok:t1",
            token_id="t1",
            tool_name="record_household_rule",
            arguments={
                "statement_type": "rule",
                "rule_id": "alg-peanuts",
                "kind": "exclude",
                "pattern": "celery",
                "match_on": "eu14",
                "eu14_code": "celery",
                "severity": "hard",
                "allow_may_contain": False,
            },
        )
        assert res.is_error is True
        assert "safety.local_cli_required" in str(res.structured_content)

        # Shared repository guard also blocks direct non-CLI close/overwrite.
        with pytest.raises(PermissionError, match="local CLI"):
            close_household_rule(
                services.db, household_id=hh, rule_id="alg-peanuts", now=clock.now()
            )


@pytest.mark.asyncio
async def test_f2_f3_cart_gateway_unknown_fee_stale_price_and_post_write_verification(
    tmp_path: Path,
) -> None:
    clock = FixedClock(datetime(2026, 11, 16, 10, 0, tzinfo=UTC))
    home = _setup_home(tmp_path, clock)
    with open_services(home, "rw", clock=clock) as services:
        hh = services.guards.household_id
        sku = upsert_sku_record(
            services.db,
            store_key=StoreKey("fixture"),
            ref="777",
            name="Test Melk",
            brand="Tine",
            gtin=None,
            gtin_restricted=False,
            mapping=CategoryMapping(
                dept=Dept.DAIRY,
                storage=Storage.CHILLED,
                storage_confidence="explicit",
                primary_leaf_key="dairy",
                primary_leaf_label="Meieri",
            ),
            generic_name="melk",
            is_organic=False,
            quantity=None,
            image_url=None,
            on=date(2026, 11, 16),
            now=clock.now(),
        )
        # Insert a stale historical offer (from 10 days ago) — must NOT be used when live fails!
        with services.db.transaction() as conn:
            conn.execute(
                SQL_OFFER_OBSERVATION_UPSERT,
                (
                    int(sku.sku_id),
                    "",
                    "2026-11-06",
                    "catalogue",
                    2500,
                    "NOK",
                    0,
                    1,
                    "2026-11-06T08:00:00Z",
                    "2026-11-06T08:00:00Z",
                ),
            )

        captured_targets: list[CartLineTarget] = []

        class _StubCart:
            async def read_cart(self) -> ProviderCart:
                return ProviderCart(
                    lines=(
                        ProviderCartLine(
                            ref="777",
                            name="Test Melk",
                            quantity_milli=1000,
                            unit_price=Money(2500, "NOK"),
                        ),
                    ),
                    groups=(),
                    delivery_fee=None,  # Unknown fee MUST remain None!
                    currency="NOK",
                    fetched_at=clock.now(),
                )

            async def set_line(self, target: CartLineTarget) -> ProviderCart:
                return await self.set_lines((target,))

            async def set_lines(self, targets: Sequence[CartLineTarget]) -> ProviderCart:
                captured_targets.extend(targets)
                # Simulate store failing to apply the increase (still 1000 instead of 2000).
                return await self.read_cart()

            async def remove_recipe_group(self, recipe_ref: str) -> ProviderCart:
                del recipe_ref
                return await self.read_cart()

        class _FailingCatalog:
            async def get_product(self, ref: str) -> None:
                del ref

            async def search_products(self, query: str, *, limit: int = 20) -> tuple[object, ...]:
                del query, limit
                return ()

            async def get_alternatives(self, ref: str) -> tuple[object, ...]:
                del ref
                return ()

        assert services.provider is not None
        fake_handle = replace(
            services.provider,
            cart=_StubCart(),  # type: ignore[arg-type]
            catalog=_FailingCatalog(),  # type: ignore[arg-type]
        )
        gw = ProviderCartGateway(
            db=services.db,
            provider=fake_handle,
            cycle_id="2026-11-16",
            on=date(2026, 11, 16),
            now=clock.now(),
        )
        live = await gw.read_live_cart(hh, StoreKey("fixture"))
        assert live.delivery_fee_minor is None

        quotes = await gw.check_availability_and_prices(StoreKey("fixture"), (sku.sku_id,))
        assert quotes[sku.sku_id] == (None, None)

        delta = AppliedCartDelta(
            sku_id=sku.sku_id,
            store_ref="777",
            group_ref="",
            expected_live_milli=1000,
            before_quantity_milli=1000,
            after_quantity_milli=2000,
            delta_milli=1000,
        )
        verified, _post_live, all_ok = await gw.apply_deltas(hh, StoreKey("fixture"), (delta,), ())
        assert len(captured_targets) == 1
        assert captured_targets[0].expected_live_milli == 1000
        assert all_ok is False
        assert verified == ()


@pytest.mark.asyncio
async def test_f4_concurrent_mcp_idempotency_and_html_escaped_scrub(tmp_path: Path) -> None:
    clock = FixedClock(datetime(2026, 11, 16, 10, 0, tzinfo=UTC))
    home = _setup_home(tmp_path, clock)
    with open_services(home, "rw", clock=clock) as services:
        runtime = McpRuntime(services)
        args = {
            "statement_type": "fact",
            "subject": "brød",
            "content": "Vi foretrekker grovbrød",
            "idempotency_key": "concurrent-key-1",
        }
        r1, r2 = await asyncio.gather(
            runtime.dispatch_tool(
                scope="mcp_default",
                bucket_key="tok:c1",
                token_id="c1",
                tool_name="record_household_rule",
                arguments=args,
            ),
            runtime.dispatch_tool(
                scope="mcp_default",
                bucket_key="tok:c1",
                token_id="c1",
                tool_name="record_household_rule",
                arguments=args,
            ),
        )
        assert r1.is_error is False
        assert r2.is_error is False
        assert r1.structured_content == r2.structured_content

    # Escaped member labels in HTML must also be scrubbed.
    escaped_html = "<p>O&#x27;Brien liker fisk</p>"
    scrubbed = scrub_text(escaped_html, member_labels=("O'Brien",))
    assert "O&#x27;Brien" not in scrubbed
    assert "[redacted]" in scrubbed


@pytest.mark.asyncio
async def test_f5_sync_cart_rejects_historical_proposal(tmp_path: Path) -> None:
    clock = FixedClock(datetime(2026, 11, 16, 10, 0, tzinfo=UTC))
    home = _setup_home(tmp_path, clock)
    with open_services(home, "rw", clock=clock) as services:
        old_prop = await services.cart.build_proposal(
            cycle_anchor_on=date(2026, 11, 9),
            dry_run=True,
            actor="cli",
        )
        pid = int(str(old_prop["proposal_id"]))
        with pytest.raises(ServiceError) as exc_info:
            await services.cart.sync_proposal(
                proposal_id=pid,
                authority="mcp_agent",
                dry_run=True,
                actor="mcp",
            )
        assert exc_info.value.code == "cart.stale_proposal"


@pytest.mark.asyncio
async def test_f7_amend_order_reads_cutoff_at_column_not_occurred_at(tmp_path: Path) -> None:
    clock = FixedClock(datetime(2026, 11, 16, 10, 0, tzinfo=UTC))
    home = _setup_home(tmp_path, clock)
    with open_services(home, "rw", clock=clock) as services:
        hh = services.guards.household_id
        sku = upsert_sku_record(
            services.db,
            store_key=StoreKey("fixture"),
            ref="888",
            name="Epler",
            brand=None,
            gtin=None,
            gtin_restricted=False,
            mapping=CategoryMapping(
                dept=Dept.PRODUCE,
                storage=Storage.CHILLED,
                storage_confidence="explicit",
                primary_leaf_key="produce",
                primary_leaf_label="Frukt",
            ),
            generic_name="epler",
            is_organic=False,
            quantity=None,
            image_url=None,
            on=date(2026, 11, 16),
            now=clock.now(),
        )
        now_iso = format_utc(clock.now())
        future_iso = format_utc(clock.now() + timedelta(hours=6))
        past_iso = format_utc(clock.now() - timedelta(hours=6))

        # Order A: occurred_at is in the FUTURE, but cutoff_at is NULL -> MUST fail closed!
        with services.db.transaction() as conn:
            conn.execute(
                SQL_PURCHASE_EVENT_INSERT,
                (
                    str(hh),
                    "fixture",
                    "ORD-NULL-CUTOFF",
                    "main_order",
                    "source_default",
                    "amendable",
                    now_iso,
                    "2026-11-17",
                    future_iso,  # row[9] occurred_at
                    None,  # row[10] cutoff_at
                    5000,
                    0,
                    "NOK",
                    0,
                    None,
                    None,
                    now_iso,
                    now_iso,
                ),
            )
            # Order B: occurred_at is in the PAST, but cutoff_at is in the FUTURE -> MUST succeed!
            conn.execute(
                SQL_PURCHASE_EVENT_INSERT,
                (
                    str(hh),
                    "fixture",
                    "ORD-OPEN-CUTOFF",
                    "main_order",
                    "source_default",
                    "amendable",
                    now_iso,
                    "2026-11-17",
                    past_iso,  # row[9] occurred_at
                    future_iso,  # row[10] cutoff_at
                    5000,
                    0,
                    "NOK",
                    0,
                    None,
                    None,
                    now_iso,
                    now_iso,
                ),
            )

        class _StubAmend:
            async def get_amendable_items(self, external_ref: str) -> tuple[AmendableItem, ...]:
                del external_ref
                return (
                    AmendableItem(
                        ref="888",
                        quantity_ordered=2,
                        eligible_for_removal=True,
                        entire_quantity_removal_only=False,
                    ),
                )

            async def remove_items(
                self, external_ref: str, *, removals: dict[str, int]
            ) -> AmendResult:
                return AmendResult(
                    external_ref=external_ref,
                    removed=dict(removals),
                    manual_in_app=(),
                    errors=(),
                )

        assert services.provider is not None
        services.cart._provider = replace(
            services.provider,
            amend=_StubAmend(),  # type: ignore[arg-type]
        )

        with pytest.raises(ServiceError) as exc_null:
            await services.cart.amend_order(
                external_ref="ORD-NULL-CUTOFF",
                removals_by_sku={SkuId(int(sku.sku_id)): 1},
                authority="local_cli",
            )
        assert exc_null.value.code == "cart_sync.order_already_placed"

        ok_res = await services.cart.amend_order(
            external_ref="ORD-OPEN-CUTOFF",
            removals_by_sku={SkuId(int(sku.sku_id)): 1},
            authority="local_cli",
        )
        assert ok_res["removed"] == {"888": 1}


@pytest.mark.asyncio
async def test_f9_presence_sync_closes_obsolete_calendar_slots_only(tmp_path: Path) -> None:
    clock = FixedClock(datetime(2026, 11, 16, 10, 0, tzinfo=UTC))
    home = _setup_home(tmp_path, clock)
    with open_services(home, "rw", clock=clock) as services:
        hh = services.guards.household_id
        # Seed an obsolete calendar slot and a stated slot on consecutive days.
        upsert_presence_slot(
            services.db,
            household_id=hh,
            slot_date=date(2026, 11, 17),
            dinner_needed=False,
            adults_home=0,
            kids_home=0,
            max_prep_minutes=None,
            occasion="away",
            confidence=0.8,
            evidence=["old-ev"],
            source="calendar",
            now=clock.now(),
        )
        upsert_presence_slot(
            services.db,
            household_id=hh,
            slot_date=date(2026, 11, 18),
            dinner_needed=False,
            adults_home=0,
            kids_home=0,
            max_prep_minutes=None,
            occasion="away",
            confidence=1.0,
            evidence=["user"],
            source="stated",
            now=clock.now(),
        )
        # NullCalendarSource returns empty complete fetch -> closes calendar slot, preserves stated!
        await services.presence.sync_calendar(actor="scheduler")
        slots = list_active_presence_slots(
            services.db,
            household_id=hh,
            start_on=date(2026, 11, 16),
            end_on=date(2026, 11, 20),
        )
        assert len(slots) == 1
        assert slots[0]["slot_date"] == "2026-11-18"
        assert slots[0]["source"] == "stated"


@pytest.mark.asyncio
async def test_cart_write_rejects_sku_from_another_store(tmp_path: Path) -> None:
    """Refs are unique per store only, so another store's SKU must never authorize a write."""
    clock = FixedClock(datetime(2026, 11, 16, 10, 0, tzinfo=UTC))
    home = _setup_home(tmp_path, clock)
    with open_services(home, "rw", clock=clock) as services:
        with services.db.transaction() as conn:
            conn.execute(
                SQL_STORE_UPSERT,
                ("other", "cart_store", "Other", "NOK", format_utc(clock.now())),
            )
        other = upsert_sku_record(
            services.db,
            store_key=StoreKey("other"),
            ref="777",
            name="Test Melk",
            brand=None,
            gtin=None,
            gtin_restricted=False,
            mapping=CategoryMapping(
                dept=Dept.DAIRY,
                storage=Storage.CHILLED,
                storage_confidence="explicit",
                primary_leaf_key="dairy",
                primary_leaf_label="Meieri",
            ),
            generic_name="melk",
            is_organic=False,
            quantity=None,
            image_url=None,
            on=date(2026, 11, 16),
            now=clock.now(),
        )
        with pytest.raises(ServiceError) as err:
            await services.cart.set_item_quantity(
                sku_id=other.sku_id, quantity_milli=1000, authority="local_cli", actor="cli"
            )
        assert err.value.code == "sku.not_found"
