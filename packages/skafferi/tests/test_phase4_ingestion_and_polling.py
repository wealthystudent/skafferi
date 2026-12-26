# SPDX-License-Identifier: Apache-2.0

"""Phase 4 integration tests: cookies, polling, Kassal revocation, and receipt ingestion."""

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from skafferi.cli.receipt import run_receipt_import_command
from skafferi.clock import FixedClock, format_utc
from skafferi.config.home import Home, resolve_home
from skafferi.consumption import (
    ConsumptionEvent,
    ConsumptionLine,
    ConsumptionParams,
    classify_purchases,
    estimate_horizon_home_days,
)
from skafferi.identity.allergens import AllergenLevel, AllergenSource, Eu14Allergen
from skafferi.identity.gtin import Gtin
from skafferi.identity.ids import HouseholdId, SkuId, StoreKey, StoreKind
from skafferi.identity.money import Money
from skafferi.identity.purchases import PurchaseKind, PurchaseStatus
from skafferi.presence import PresenceCalendar
from skafferi.providers import FileReceiptHistory, History, parse_receipt_bundle
from skafferi.providers.models import EnricherOffer, EnricherProduct, ProviderAllergenClaim
from skafferi.services.ingestion import (
    attach_durable_transport_guards,
    ingest_receipt_bundle_file,
    ingest_receipt_detail,
    make_capability_probe_gate,
    run_enrichment_batch,
)
from skafferi.store import (
    STORE_POLL_TASKS,
    DatabaseError,
    KassalClaimInput,
    KassalOfferInput,
    ReplayHistoryView,
    apply_kassal_enrichment,
    is_capability_probed_ok,
    is_provider_halted,
    load_poll_record,
    open_database,
    save_capability_probe,
    save_poll_state,
    select_enrichment_candidates,
)
from skafferi.store.sql import (
    SQL_HOUSEHOLD_RULES_INSERT,
    SQL_HOUSEHOLD_TRUSTED_SKU_INSERT,
    SQL_HOUSEHOLD_UPSERT,
    SQL_PURCHASE_EVENT_INSERT,
    SQL_PURCHASE_LINE_INSERT,
    SQL_SKU_ALLERGEN_INSERT,
    SQL_SKU_INSERT,
    SQL_STORE_UPSERT,
)
from skafferi.transport import (
    AuthFailedError,
    PollingPhase,
    TransportClient,
    TransportPolicy,
    WafChallengeError,
    advance_auth_or_waf_halt,
    advance_poll_success,
    clear_auth_or_waf_halt,
    is_task_due,
)

_OSLO = ZoneInfo("Europe/Oslo")
_NOW = datetime(2026, 11, 15, 10, 0, tzinfo=UTC)


def _public_dns(_host: str, _port: int) -> tuple[str, ...]:
    return ("93.184.216.34",)


def _seed_household_and_oda_store(tmp_path: Path) -> tuple[Home, FixedClock]:
    home = resolve_home(tmp_path / "skafferi-home")
    clock = FixedClock(_NOW)
    now_iso = format_utc(_NOW)
    with open_database(home, mode="rw", clock=clock) as db, db.transaction() as conn:
        conn.execute(
            SQL_HOUSEHOLD_UPSERT,
            ("home", "Test", "Europe/Oslo", "nb", "NOK", None, None, now_iso, now_iso),
        )
        conn.execute(
            SQL_STORE_UPSERT,
            ("oda", StoreKind.CART_STORE.value, "Oda", "NOK", now_iso),
        )
    return home, clock


# ---------------------------------------------------------------------------
# 1. Origin-scoped cookies in TransportClient
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_origin_scoped_cookies_never_leak_to_sibling_host() -> None:
    seen_cookies: dict[str, str | None] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen_cookies[req.url.host] = req.headers.get("cookie")
        if req.url.host == "oda.com" and req.url.path == "/login":
            return httpx.Response(
                200,
                content=b"ok",
                headers={"Set-Cookie": "sessionid=topsecret; Domain=.oda.com; Path=/"},
            )
        return httpx.Response(200, content=b"ok")

    policy = TransportPolicy(
        budget_key="provider:oda",
        allowed_hosts=frozenset({"oda.com", "images.oda.com"}),
        use_cookies=True,
        cookie_hosts=frozenset({"oda.com"}),
    )
    async with TransportClient(
        policy,
        FixedClock(_NOW),
        httpx_transport=httpx.MockTransport(handler),
        dns_resolver=_public_dns,
    ) as client:
        await client.get("https://oda.com/login")
        await client.get("https://oda.com/cart")
        await client.get("https://images.oda.com/pic.jpg")

    assert seen_cookies["oda.com"] == "sessionid=topsecret"
    assert seen_cookies["images.oda.com"] is None


# ---------------------------------------------------------------------------
# 2. Cycle-gated polling state machine & poll_state persistence
# ---------------------------------------------------------------------------


def test_cycle_gated_polling_state_machine_and_probe_persistence(tmp_path: Path) -> None:
    home, clock = _seed_household_and_oda_store(tmp_path)
    hh = HouseholdId("home")
    oda = StoreKey("oda")

    with open_database(home, mode="rw", clock=clock) as db:
        assert (
            is_capability_probed_ok(db, household_id=hh, store_key=oda, capability="dinner_lists")
            is False
        )
        save_capability_probe(
            db,
            household_id=hh,
            store_key=oda,
            capability="dinner_lists",
            ok=True,
            detail={"steps": 6},
            checked_at=_NOW,
        )
        assert (
            is_capability_probed_ok(db, household_id=hh, store_key=oda, capability="dinner_lists")
            is True
        )

        # Unchanged streak backs off cart polling from 10m to 30m after 3 unchanged polls.
        state = None
        for step in range(3):
            t = _NOW + timedelta(minutes=step * 10)
            state = advance_poll_success(
                state,
                phase=PollingPhase.PLANNING_OPEN,
                task="cart",
                now=t,
                changed=False,
            )
        assert state is not None
        assert state.unchanged_streak == 3
        assert state.next_due_at == (_NOW + timedelta(minutes=20)) + timedelta(minutes=30)

        save_poll_state(
            db,
            household_id=hh,
            task_key="cart:oda",
            ok=True,
            now=_NOW + timedelta(minutes=20),
            state=state,
            duration_ms=42,
        )
        reloaded = load_poll_record(db, hh, "cart:oda")
        assert reloaded is not None
        assert reloaded.ok is True
        reloaded_state = reloaded.task_state()
        assert reloaded_state.unchanged_streak == 3
        assert (
            is_task_due(
                reloaded_state,
                phase=PollingPhase.PLANNING_OPEN,
                task="cart",
                now=_NOW + timedelta(minutes=35),
            )
            is False
        )
        assert (
            is_task_due(
                reloaded_state,
                phase=PollingPhase.PLANNING_OPEN,
                task="cart",
                now=_NOW + timedelta(minutes=50),
            )
            is True
        )

        # AuthOrWafHalted stops store tasks for >= 6h while calendar remains unaffected.
        halted = advance_auth_or_waf_halt(
            reloaded_state, now=_NOW, retry_after_utc=_NOW + timedelta(hours=1)
        )
        assert halted.backoff_until == _NOW + timedelta(hours=6)
        assert (
            is_task_due(
                halted, phase=PollingPhase.PLANNING_OPEN, task="cart", now=_NOW + timedelta(hours=2)
            )
            is False
        )
        assert (
            is_task_due(
                halted,
                phase=PollingPhase.AUTH_OR_WAF_HALTED,
                task="calendar",
                now=_NOW + timedelta(hours=7),
            )
            is True
        )

        recovered = clear_auth_or_waf_halt(
            halted, phase=PollingPhase.PLANNING_OPEN, now=_NOW + timedelta(hours=2)
        )
        assert (
            is_task_due(
                recovered,
                phase=PollingPhase.PLANNING_OPEN,
                task="cart",
                now=_NOW + timedelta(hours=2),
            )
            is True
        )


# ---------------------------------------------------------------------------
# 3. Kassal enrichment priority queue, persistence, and automatic trust revocation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_kassal_enrichment_priority_queue_and_trust_revocation(tmp_path: Path) -> None:
    home, clock = _seed_household_and_oda_store(tmp_path)
    hh = HouseholdId("home")
    now_iso = format_utc(_NOW)
    gtin_novel = Gtin("7038010000126")
    gtin_grand = Gtin("7038010000133")
    gtin_staple = Gtin("7038010000140")
    gtin_restricted = Gtin("2012345678903")

    with open_database(home, mode="rw", clock=clock) as db:
        with db.transaction() as conn:
            # Active hard peanut rule
            conn.execute(
                SQL_HOUSEHOLD_RULES_INSERT,
                (
                    "home",
                    "rule-peanuts",
                    "exclude",
                    "peanuts",
                    "eu14",
                    "peanuts",
                    "hard",
                    0,
                    None,
                    None,
                    None,
                    "Allergi",
                    "stated",
                    now_iso,
                    now_iso,
                ),
            )

            def _add_sku(ref: str, name: str, gtin: Gtin) -> SkuId:
                cur = conn.execute(
                    SQL_SKU_INSERT,
                    (
                        "oda",
                        ref,
                        name,
                        name.lower(),
                        None,
                        gtin.raw,
                        1 if gtin.is_restricted_circulation else 0,
                        "dry_goods",
                        "ambient",
                        "inferred_from_dept",
                        None,
                        None,
                        None,
                        0,
                        None,
                        None,
                        None,
                        1,
                        None,
                        "2026-10-01",
                        "2026-11-01",
                        now_iso,
                        None,
                        None,
                    ),
                )
                return SkuId(int(cur.lastrowid or 0))

            sku_novel = _add_sku("1", "Ny kjeks", gtin_novel)
            sku_grand = _add_sku("2", "Kjent kjeks", gtin_grand)
            sku_staple = _add_sku("3", "Kaffe", gtin_staple)
            _add_sku("4", "Løs vare", gtin_restricted)

            # Grant grandfathered_history on sku_grand (tier 2) and human_confirmed on sku_staple.
            conn.execute(
                SQL_HOUSEHOLD_TRUSTED_SKU_INSERT,
                (
                    "home",
                    int(sku_grand),
                    "peanuts",
                    "grandfathered_history",
                    "unknown_only",
                    gtin_grand.raw,
                    now_iso,
                    None,
                ),
            )
            conn.execute(
                SQL_HOUSEHOLD_TRUSTED_SKU_INSERT,
                (
                    "home",
                    int(sku_staple),
                    "peanuts",
                    "human_confirmed",
                    "includes_may_contain",
                    gtin_staple.raw,
                    now_iso,
                    None,
                ),
            )
            # Purchase history so sku_staple qualifies for tier 3
            pcur = conn.execute(
                SQL_PURCHASE_EVENT_INSERT,
                (
                    "home",
                    "oda",
                    "ORD-100",
                    "main_order",
                    "inferred",
                    "settled",
                    now_iso,
                    "2026-11-01",
                    now_iso,
                    None,
                    10000,
                    0,
                    "NOK",
                    0,
                    now_iso,
                    now_iso,
                    now_iso,
                    now_iso,
                ),
            )
            pid = int(pcur.lastrowid or 0)
            conn.execute(
                SQL_PURCHASE_LINE_INSERT,
                (pid, int(sku_staple), "Kaffe", 1000, 5000, "NOK", 0, None),
            )

        candidates = select_enrichment_candidates(
            db, hh, now=_NOW, candidate_sku_ids=(sku_novel,), limit=10
        )
        assert [(c.sku_id, c.priority_tier) for c in candidates] == [
            (sku_novel, 1),
            (sku_grand, 2),
            (sku_staple, 3),
        ]

        class _StubEnricher:
            async def lookup_by_gtin(self, gtin: Gtin, /) -> EnricherProduct | None:
                if gtin == gtin_grand:
                    # MAY_CONTAIN must revoke unknown_only grandfathering!
                    return EnricherProduct(
                        gtin=gtin,
                        name="Kjent kjeks",
                        brand=None,
                        quantity=None,
                        allergens=(
                            ProviderAllergenClaim(
                                Eu14Allergen.PEANUTS,
                                AllergenLevel.MAY_CONTAIN,
                                AllergenSource.KASSAL,
                            ),
                        ),
                        offers=(
                            EnricherOffer(
                                "kassal:kiwi", Money(2990, "NOK"), False, date(2026, 11, 15)
                            ),
                        ),
                        observed_at=_NOW,
                    )
                if gtin == gtin_staple:
                    # MAY_CONTAIN must NOT revoke includes_may_contain human_confirmed grant!
                    return EnricherProduct(
                        gtin=gtin,
                        name="Kaffe",
                        brand=None,
                        quantity=None,
                        allergens=(
                            ProviderAllergenClaim(
                                Eu14Allergen.PEANUTS,
                                AllergenLevel.MAY_CONTAIN,
                                AllergenSource.KASSAL,
                            ),
                        ),
                        offers=(),
                        observed_at=_NOW,
                    )
                return None

            async def search_by_name(
                self, name: str, /, *, limit: int = 5
            ) -> tuple[EnricherProduct, ...]:
                del name, limit
                return ()

        batch = await run_enrichment_batch(
            db,
            household_id=hh,
            enricher=_StubEnricher(),
            now=_NOW,
            candidate_sku_ids=(sku_novel,),
        )
        assert batch.candidates_considered == 3
        assert batch.enriched == 2
        assert batch.not_found == 1
        assert batch.revoked_count == 1

        # Verify revocation + inbox warning + available IS NULL on enricher offer
        rev_row = db.connection.execute(
            "SELECT revoked_at, revoke_reason FROM household_trusted_sku WHERE sku_id = ?",
            (int(sku_grand),),
        ).fetchone()
        assert rev_row is not None
        assert rev_row[0] is not None
        assert rev_row[1] == "allergen_update"

        kept_row = db.connection.execute(
            "SELECT revoked_at FROM household_trusted_sku WHERE sku_id = ?",
            (int(sku_staple),),
        ).fetchone()
        assert kept_row is not None
        assert kept_row[0] is None

        inbox_row = db.connection.execute(
            "SELECT level, kind, error_code FROM inbox_items WHERE household_id = 'home'"
        ).fetchone()
        assert inbox_row == ("warning", "allergen_trust_revoked", "allergen.trust_revoked")

        offer_row = db.connection.execute(
            "SELECT source, location_ref, available FROM offer_observation WHERE sku_id = ?",
            (int(sku_grand),),
        ).fetchone()
        assert offer_row == ("enricher", "kassal:kiwi", None)

        # Now Kassal reports CONTAINS on sku_staple -> MUST revoke even human_confirmed grant!
        res_contains = apply_kassal_enrichment(
            db,
            sku_id=sku_staple,
            gtin=gtin_staple,
            claims=(KassalClaimInput(Eu14Allergen.PEANUTS, AllergenLevel.CONTAINS),),
            offers=(
                KassalOfferInput("kassal:meny_no", Money(5990, "NOK"), False, date(2026, 11, 15)),
            ),
            now=_NOW + timedelta(minutes=5),
        )
        assert res_contains.revoked_grants == ((hh, Eu14Allergen.PEANUTS),)


# ---------------------------------------------------------------------------
# 4. Physical receipt ingestion & strict stock_only channel isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_receipt_parsing_gtin_linking_pantry_and_stock_only_isolation(
    tmp_path: Path,
) -> None:
    home, clock = _seed_household_and_oda_store(tmp_path)
    hh = HouseholdId("home")
    now_iso = format_utc(_NOW)
    milk_gtin = Gtin("7038010000126")
    mismatch_gtin = Gtin("7038010000133")

    # Seed Oda cart-store SKUs and 4 main orders so we can verify stock_only isolation end-to-end.
    with open_database(home, mode="rw", clock=clock) as db:
        with db.transaction() as conn:
            # Milk SKU on Oda (VOLUME 1L, matching GTIN)
            c1 = conn.execute(
                SQL_SKU_INSERT,
                (
                    "oda",
                    "oda-milk",
                    "Tine Lettmelk 1 l",
                    "tine lettmelk",
                    "Tine",
                    milk_gtin.raw,
                    0,
                    "dairy",
                    "chilled",
                    "inferred_from_dept",
                    None,
                    None,
                    None,
                    0,
                    "volume",
                    1_000_000,
                    "stk",
                    1,
                    None,
                    "2026-10-01",
                    "2026-11-01",
                    now_iso,
                    None,
                    None,
                ),
            )
            oda_milk_id = SkuId(int(c1.lastrowid or 0))

            # Dimension-mismatch SKU on Oda (MASS 500g, same GTIN as receipt VOLUME item)
            conn.execute(
                SQL_SKU_INSERT,
                (
                    "oda",
                    "oda-dim",
                    "Tørrvare 500 g",
                    "torrvare",
                    None,
                    mismatch_gtin.raw,
                    0,
                    "dry_goods",
                    "ambient",
                    "inferred_from_dept",
                    None,
                    None,
                    None,
                    0,
                    "mass",
                    500_000,
                    "stk",
                    1,
                    None,
                    "2026-10-01",
                    "2026-11-01",
                    now_iso,
                    None,
                    None,
                ),
            )

            # Text-only Oda SKU (no GTIN) for weak similarity prior check
            conn.execute(
                SQL_SKU_INSERT,
                (
                    "oda",
                    "oda-bread",
                    "Grovt surdeigsbrød 750 g",
                    "grovt surdeigsbrod",
                    None,
                    None,
                    0,
                    "bakery",
                    "ambient",
                    "inferred_from_dept",
                    None,
                    None,
                    None,
                    0,
                    "mass",
                    750_000,
                    "stk",
                    1,
                    None,
                    "2026-10-01",
                    "2026-11-01",
                    now_iso,
                    None,
                    None,
                ),
            )

            # Seed 4 weekly Oda main orders on Fridays (10d apart? 7d apart: Oct 16, 23, 30, Nov 6)
            for idx, day in enumerate(
                (date(2026, 10, 16), date(2026, 10, 23), date(2026, 10, 30), date(2026, 11, 6)),
                start=1,
            ):
                ts = format_utc(datetime(day.year, day.month, day.day, 9, 0, tzinfo=UTC))
                pcur = conn.execute(
                    SQL_PURCHASE_EVENT_INSERT,
                    (
                        "home",
                        "oda",
                        f"ODA-MAIN-{idx}",
                        PurchaseKind.MAIN_ORDER.value,
                        "inferred",
                        PurchaseStatus.SETTLED.value,
                        ts,
                        day.isoformat(),
                        ts,
                        None,
                        250000,
                        0,
                        "NOK",
                        0,
                        ts,
                        ts,
                        ts,
                        ts,
                    ),
                )
                pid = int(pcur.lastrowid or 0)
                conn.execute(
                    SQL_PURCHASE_LINE_INSERT,
                    (pid, int(oda_milk_id), "Tine Lettmelk 1 l", 2000, 4400, "NOK", 0, None),
                )

        # Trumf JSON bundle with:
        # 1) GTIN-matching milk (2 bought, 1 refunded -> net 1, removal 1)
        # 2) Incompatible-dimension GTIN item (1 l vs Oda 500 g -> MUST NOT link in item_sku!)
        # 3) No-GTIN bakery item -> MUST NOT link in item_sku, writes name_overlap prior only!
        trumf_bundle = {
            "receipts": [
                {
                    "receiptId": "TRUMF-2026-001",
                    "storeId": "MENY-042",
                    "purchaseDate": "2026-11-09T16:30:00+01:00",
                    "items": [
                        {
                            "ean": milk_gtin.raw,
                            "name": "Tine Lettmelk 1 l",
                            "quantity": 2,
                            "totalAmount": "45.80",
                        },
                        {
                            "ean": milk_gtin.raw,
                            "name": "Retur Tine Lettmelk 1 l",
                            "quantity": -1,
                            "totalAmount": "-22.90",
                        },
                        {
                            "ean": mismatch_gtin.raw,
                            "name": "Flytende vare 1 l",
                            "quantity": 1,
                            "totalAmount": "30.00",
                        },
                        {"name": "Grovt surdeigsbrød 750 g", "quantity": 1, "totalAmount": "42.00"},
                    ],
                }
            ]
        }
        bundle_file = tmp_path / "trumf.json"
        bundle_file.write_text(json.dumps(trumf_bundle), encoding="utf-8")

        # Verify FileReceiptHistory implements History protocol
        parsed_details = parse_receipt_bundle(
            bundle_file.read_text(encoding="utf-8"),
            fmt="trumf",
            currency="NOK",
            tz=_OSLO,
            fetched_at=_NOW,
        )
        history_adapter = FileReceiptHistory(parsed_details, clock=clock)
        assert isinstance(history_adapter, History)
        listed = await history_adapter.list_purchases()
        assert len(listed) == 1
        assert listed[0].kind_hint is PurchaseKind.RECEIPT

        # Refuses ingesting receipt into a cart_store!
        with pytest.raises(DatabaseError, match="receipt_source"):
            ingest_receipt_detail(
                db,
                household_id=hh,
                store_key=StoreKey("oda"),
                detail=parsed_details[0],
                now=_NOW,
            )

        # Ingest via service bridge
        results = ingest_receipt_bundle_file(
            db,
            household_id=hh,
            store_key=StoreKey("trumf_receipt"),
            display_name="Trumf Receipts",
            path=bundle_file,
            fmt="trumf",
            currency="NOK",
            tz=_OSLO,
            now=_NOW,
        )
        assert len(results) == 1
        r0 = results[0]
        assert r0.already_existed is False
        assert r0.lines_written == 3
        assert r0.removals_written == 1
        assert r0.gtin_links_created == 1  # ONLY milk linked; dim mismatch & text-only NOT linked!
        assert r0.similarity_priors_written >= 1
        assert r0.pantry_absorbed_concepts == 3

        # Re-ingesting the same file is 100% idempotent (zero duplicate pantry absorption).
        results_again = ingest_receipt_bundle_file(
            db,
            household_id=hh,
            store_key=StoreKey("trumf_receipt"),
            display_name="Trumf Receipts",
            path=bundle_file,
            fmt="trumf",
            currency="NOK",
            tz=_OSLO,
            now=_NOW,
        )
        assert results_again[0].already_existed is True

        # Verify DB invariants:
        pe_row = db.connection.execute(
            "SELECT kind, kind_source, status, pantry_absorbed_at "
            "FROM purchase_event WHERE external_ref = 'TRUMF-2026-001'"
        ).fetchone()
        assert pe_row is not None
        assert pe_row[:3] == ("receipt", "source_default", "settled")
        assert pe_row[3] is not None

        # ZERO allergen trust grants from receipts!
        trust_count = db.connection.execute("SELECT COUNT(*) FROM household_trusted_sku").fetchone()
        assert trust_count == (0,)

        # Receipt offer_observation has available IS NULL and branch location_ref
        rcpt_offers = db.connection.execute(
            "SELECT source, location_ref, available FROM offer_observation WHERE source = 'receipt'"
        ).fetchall()
        assert len(rcpt_offers) == 3
        assert all(row == ("receipt", "meny-042", None) for row in rcpt_offers)

        # Only milk + its Oda partner sit in item_sku(evidence='gtin')
        item_sku_rows = db.connection.execute("SELECT evidence FROM item_sku").fetchall()
        assert len(item_sku_rows) == 2
        assert all(row == ("gtin",) for row in item_sku_rows)

        # Verify stock_only channel isolation through ReplayHistoryView & consumption engine!
        view = ReplayHistoryView(db)
        target_orders = view.target_orders(hh)
        # Receipt MUST NOT appear in target main orders!
        assert [o.external_ref for o in target_orders] == [
            "ODA-MAIN-1",
            "ODA-MAIN-2",
            "ODA-MAIN-3",
            "ODA-MAIN-4",
        ]
        # Consumption in stock_only mode preserves 7.0d main cadence while absorbing receipt stock.
        history = view.purchases_before(
            hh, date(2026, 11, 14), decision_instant=_NOW + timedelta(seconds=1)
        )
        assert any(p.kind is PurchaseKind.RECEIPT for p in history)
        events = tuple(
            ConsumptionEvent(
                purchase_id=p.purchase_id,
                store_key=p.store_key,
                occurred_on=p.occurred_on,
                kind=p.kind,
                kind_source=p.kind_source,
                status=p.status,
                total_minor=p.total_minor,
                is_special_event=p.is_special_event,
                lines=tuple(
                    ConsumptionLine(
                        sku_id=ln.sku_id,
                        quantity_milli=ln.quantity_milli,
                    )
                    for ln in p.lines
                ),
            )
            for p in history
        )
        params = ConsumptionParams(receipt_mode="stock_only")
        classified = classify_purchases(
            events,
            on=date(2026, 11, 14),
            params=params,
            cart_store_key=StoreKey("oda"),
        )
        main_dates = [c.event.occurred_on for c in classified if c.is_cadence_main]
        assert main_dates == [
            date(2026, 10, 16),
            date(2026, 10, 23),
            date(2026, 10, 30),
            date(2026, 11, 6),
        ]
        receipt_classified = [c for c in classified if c.effective_kind is PurchaseKind.RECEIPT]
        assert len(receipt_classified) == 1
        assert receipt_classified[0].is_cadence_main is False
        assert receipt_classified[0].is_stock_inflow is True
        horizon = estimate_horizon_home_days(
            main_dates,
            PresenceCalendar(slots=(), members=(), at=_NOW),
            params=params,
        )
        assert horizon == pytest.approx(7.0)

    # Verify CLI hook (`skafferi receipt import`) with CSV export!
    csv_file = tmp_path / "rema.csv"
    csv_file.write_text(
        "receipt_id,date,branch,ean,name,quantity,amount,discount\n"
        f"REMA-001,2026-11-11,rema_oslo_1,{milk_gtin.raw},Tine Lettmelk 1 l,1,21.50,false\n",
        encoding="utf-8",
    )
    rc = run_receipt_import_command(
        [str(csv_file), "--store", "rema_receipt", "--format", "csv"],
        clock=clock,
        home=home,
    )
    assert rc == 0
    with open_database(home, mode="ro", clock=clock) as db:
        rema_row = db.connection.execute(
            "SELECT kind, kind_source FROM purchase_event WHERE external_ref = 'REMA-001'"
        ).fetchone()
        assert rema_row == ("receipt", "source_default")


# ---------------------------------------------------------------------------
# 5. Adversarial review regression tests (Findings 7, 8, 9, 10, 12, 13)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_durable_waf_and_auth_halts_survive_restart_and_leave_calendar_alone(
    tmp_path: Path,
) -> None:
    """Finding 7: WAF & auth failures persist provider-wide halts + inbox alert across restarts."""
    home, clock = _seed_household_and_oda_store(tmp_path)
    hh = HouseholdId("home")
    oda = StoreKey("oda")
    policy = TransportPolicy(
        budget_key="provider:oda",
        allowed_hosts=frozenset({"oda.com"}),
        allow_unauthorized_retry=False,
    )

    with open_database(home, mode="rw", clock=clock) as db:
        # 1) WAF challenge persists halt across a brand-new TransportClient instance!
        waf_calls = 0

        def waf_handler(_req: httpx.Request) -> httpx.Response:
            nonlocal waf_calls
            waf_calls += 1
            return httpx.Response(403, headers={"cf-mitigated": "challenge"}, content=b"__cf_chl_")

        async with TransportClient(
            policy,
            clock,
            httpx_transport=httpx.MockTransport(waf_handler),
            dns_resolver=_public_dns,
            waf_state={},
        ) as client1:
            attach_durable_transport_guards(db, client1, household_id=hh, store_key=oda)
            with pytest.raises(WafChallengeError):
                await client1.get("https://oda.com/api/v1/cart/")

        assert waf_calls == 1
        halted, until = is_provider_halted(db, household_id=hh, store_key=oda, now=_NOW)
        assert halted is True
        assert until == _NOW + timedelta(hours=6)

        # Every store poll task is halted; calendar remains unaffected.
        for task_name in STORE_POLL_TASKS:
            rec = load_poll_record(db, hh, f"{task_name}:oda")
            assert rec is not None
            assert rec.ok is False
            assert rec.error_code == "transport.waf_blocked"
            assert rec.task_state().phase is PollingPhase.AUTH_OR_WAF_HALTED
        assert load_poll_record(db, hh, "calendar:default") is None

        # Fresh client after simulated restart refuses traffic without touching network!
        async with TransportClient(
            policy,
            clock,
            httpx_transport=httpx.MockTransport(waf_handler),
            dns_resolver=_public_dns,
            waf_state={},
        ) as client2:
            attach_durable_transport_guards(db, client2, household_id=hh, store_key=oda)
            with pytest.raises(WafChallengeError):
                await client2.get("https://oda.com/api/v1/orders/")
        assert waf_calls == 1

        # Deduplicated inbox alert recorded.
        alerts = db.connection.execute(
            "SELECT error_code FROM inbox_items WHERE household_id = 'home'"
        ).fetchall()
        assert alerts == [("transport.waf_blocked",)]

        # 2) Auth failure halts all store tasks via on_auth_failed hook.
        clock.advance(7 * 3600)
        async with TransportClient(
            policy,
            clock,
            httpx_transport=httpx.MockTransport(lambda _r: httpx.Response(401)),
            dns_resolver=_public_dns,
            waf_state={},
        ) as client3:
            attach_durable_transport_guards(db, client3, household_id=hh, store_key=oda)
            with pytest.raises(AuthFailedError):
                await client3.get("https://oda.com/api/v1/orders/")
        rec_orders = load_poll_record(db, hh, "orders:oda")
        assert rec_orders is not None
        assert rec_orders.error_code == "transport.auth_failed"

        # Capability probe gate helper reflects poll_state accurately.
        gate = make_capability_probe_gate(db, household_id=hh, store_key=oda)
        assert gate("dinner_lists") is False
        save_capability_probe(
            db,
            household_id=hh,
            store_key=oda,
            capability="dinner_lists",
            ok=True,
            detail={},
            checked_at=clock.now(),
        )
        assert gate("dinner_lists") is True


def test_receipt_reused_article_ref_splits_and_idless_json_receipts_do_not_collide(
    tmp_path: Path,
) -> None:
    """Findings 8 & 9: reused receipt ref with new GTIN splits; ID-less JSON receipts are unique."""
    home, clock = _seed_household_and_oda_store(tmp_path)
    hh = HouseholdId("home")
    now_iso = format_utc(_NOW)
    gtin_a = Gtin("7038010000126")
    gtin_b = Gtin("7038010000133")
    gtin_receipt_only = Gtin("7038010000140")

    with open_database(home, mode="rw", clock=clock) as db:
        with db.transaction() as conn:
            # Seed Oda cart-store SKU for GTIN B only (NOT GTIN A or receipt-only GTIN)
            conn.execute(
                SQL_SKU_INSERT,
                (
                    "oda",
                    "oda-b",
                    "Oda Produkt B",
                    "oda produkt b",
                    None,
                    gtin_b.raw,
                    0,
                    "dry_goods",
                    "ambient",
                    "inferred_from_dept",
                    None,
                    None,
                    None,
                    0,
                    None,
                    None,
                    None,
                    1,
                    None,
                    "2026-10-01",
                    "2026-11-01",
                    now_iso,
                    None,
                    None,
                ),
            )

        # Two separate ID-less JSON files for the same receipt store:
        # Both reuse articleNumber="42", first with GTIN A, second with GTIN B.
        f1 = tmp_path / "r1.json"
        f1.write_text(
            json.dumps(
                {
                    "storeId": "MENY-1",
                    "purchaseDate": "2026-11-08T12:00:00+01:00",
                    "items": [
                        {
                            "articleNumber": "42",
                            "ean": gtin_a.raw,
                            "name": "Vare A",
                            "quantity": 1,
                            "totalAmount": "20.00",
                        },
                        {
                            "articleNumber": "99",
                            "ean": gtin_receipt_only.raw,
                            "name": "Kun kvittering",
                            "quantity": 1,
                            "totalAmount": "15.00",
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        f2 = tmp_path / "r2.json"
        f2.write_text(
            json.dumps(
                {
                    "storeId": "MENY-1",
                    "purchaseDate": "2026-11-09T12:00:00+01:00",
                    "items": [
                        {
                            "articleNumber": "42",
                            "ean": gtin_b.raw,
                            "name": "Vare B",
                            "quantity": 1,
                            "totalAmount": "25.00",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        # Second receipt store also buys gtin_receipt_only -> MUST NOT link receipt-to-receipt!
        f3 = tmp_path / "r3.json"
        f3.write_text(
            json.dumps(
                {
                    "storeId": "COOP-1",
                    "purchaseDate": "2026-11-10T12:00:00+01:00",
                    "items": [
                        {
                            "articleNumber": "77",
                            "ean": gtin_receipt_only.raw,
                            "name": "Kun kvittering",
                            "quantity": 1,
                            "totalAmount": "16.00",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        res1 = ingest_receipt_bundle_file(
            db,
            household_id=hh,
            store_key=StoreKey("trumf_receipt"),
            display_name="Trumf",
            path=f1,
            currency="NOK",
            tz=_OSLO,
            now=_NOW,
        )
        res2 = ingest_receipt_bundle_file(
            db,
            household_id=hh,
            store_key=StoreKey("trumf_receipt"),
            display_name="Trumf",
            path=f2,
            currency="NOK",
            tz=_OSLO,
            now=_NOW,
        )
        res3 = ingest_receipt_bundle_file(
            db,
            household_id=hh,
            store_key=StoreKey("coop_receipt"),
            display_name="Coop",
            path=f3,
            currency="NOK",
            tz=_OSLO,
            now=_NOW,
        )

        # Finding 9: distinct ID-less receipts get distinct sha256 refs & neither collides.
        assert res1[0].external_ref.startswith("sha256:")
        assert res2[0].external_ref.startswith("sha256:")
        assert res1[0].external_ref != res2[0].external_ref
        assert res1[0].already_existed is False
        assert res2[0].already_existed is False

        # Re-importing f2 is still idempotent.
        res2_dup = ingest_receipt_bundle_file(
            db,
            household_id=hh,
            store_key=StoreKey("trumf_receipt"),
            display_name="Trumf",
            path=f2,
            currency="NOK",
            tz=_OSLO,
            now=_NOW,
        )
        assert res2_dup[0].already_existed is True

        # Finding 8: article "42" with GTIN B split into a distinct SKU linked ONLY to Oda B;
        # GTIN A remained unlinked, and receipt-to-receipt gtin_receipt_only created ZERO links!
        assert res1[0].gtin_links_created == 0
        assert res2[0].gtin_links_created == 1
        assert res3[0].gtin_links_created == 0
        sku_rows = db.connection.execute(
            "SELECT ref, gtin FROM sku WHERE store_key = 'trumf_receipt' ORDER BY sku_id"
        ).fetchall()
        assert sku_rows[0] == ("42", gtin_a.raw)
        assert sku_rows[2][0].startswith("42#gtin:")
        assert sku_rows[2][1] == gtin_b.raw


@pytest.mark.asyncio
async def test_enrichment_queue_backoff_prevents_tier1_starvation(tmp_path: Path) -> None:
    """Finding 10: misses & conflicts cannot starve lower tiers; unrelated SKUs excluded."""
    home, clock = _seed_household_and_oda_store(tmp_path)
    hh = HouseholdId("home")
    now_iso = format_utc(_NOW)
    gtin_miss = Gtin("7038010000126")
    gtin_conflict = Gtin("7038010000133")
    gtin_staple = Gtin("7038010000140")
    gtin_unrelated = Gtin("7038010000157")

    with open_database(home, mode="rw", clock=clock) as db:
        with db.transaction() as conn:
            conn.execute(
                SQL_HOUSEHOLD_RULES_INSERT,
                (
                    "home",
                    "rule-peanuts",
                    "exclude",
                    "peanuts",
                    "eu14",
                    "peanuts",
                    "hard",
                    0,
                    None,
                    None,
                    None,
                    "Allergi",
                    "stated",
                    now_iso,
                    now_iso,
                ),
            )

            def _add(ref: str, name: str, gtin: Gtin) -> SkuId:
                cur = conn.execute(
                    SQL_SKU_INSERT,
                    (
                        "oda",
                        ref,
                        name,
                        name.lower(),
                        None,
                        gtin.raw,
                        0,
                        "dry_goods",
                        "ambient",
                        "inferred_from_dept",
                        None,
                        None,
                        None,
                        0,
                        None,
                        None,
                        None,
                        1,
                        None,
                        "2026-10-01",
                        "2026-11-01",
                        now_iso,
                        None,
                        None,
                    ),
                )
                return SkuId(int(cur.lastrowid or 0))

            sku_miss = _add("1", "Ukjent kjeks", gtin_miss)
            sku_conflict = _add(
                "2", "Peanøttkjeks", gtin_conflict
            )  # lexicon CONTAINS vs FREE -> CONFLICT
            sku_staple = _add("3", "Kaffe", gtin_staple)
            _add("4", "Urelatert vare", gtin_unrelated)

            # Create conflict on sku_conflict (provider says FREE, name has peanøtt -> CONFLICT)
            conn.execute(
                SQL_SKU_ALLERGEN_INSERT,
                (
                    int(sku_conflict),
                    "peanuts",
                    "free",
                    "provider",
                    "active",
                    gtin_conflict.raw,
                    now_iso,
                    now_iso,
                ),
            )
            # Make sku_staple a recent staple (and FREE of peanuts so it lands in Tier 3)
            conn.execute(
                SQL_SKU_ALLERGEN_INSERT,
                (
                    int(sku_staple),
                    "peanuts",
                    "free",
                    "provider",
                    "active",
                    gtin_staple.raw,
                    now_iso,
                    now_iso,
                ),
            )
            pcur = conn.execute(
                SQL_PURCHASE_EVENT_INSERT,
                (
                    "home",
                    "oda",
                    "ORD-STAPLE",
                    "main_order",
                    "inferred",
                    "settled",
                    now_iso,
                    "2026-11-01",
                    now_iso,
                    None,
                    5000,
                    0,
                    "NOK",
                    0,
                    now_iso,
                    now_iso,
                    now_iso,
                    now_iso,
                ),
            )
            pid = int(pcur.lastrowid or 0)
            conn.execute(
                SQL_PURCHASE_LINE_INSERT,
                (pid, int(sku_staple), "Kaffe", 1000, 5000, "NOK", 0, None),
            )

        # Unrelated SKU and conflict SKU are NOT selected in Tier 1.
        cands = select_enrichment_candidates(
            db, hh, now=_NOW, candidate_sku_ids=(sku_miss, sku_conflict), limit=10
        )
        assert [(c.sku_id, c.priority_tier) for c in cands] == [
            (sku_miss, 1),
            (sku_staple, 3),
        ]

        class _MissEnricher:
            async def lookup_by_gtin(self, gtin: Gtin, /) -> EnricherProduct | None:
                del gtin
                return None

            async def search_by_name(
                self, name: str, /, *, limit: int = 5
            ) -> tuple[EnricherProduct, ...]:
                del name, limit
                return ()

        # Batch of limit=1 hits sku_miss (returns None) -> recorded in backoff so next batch
        # immediately advances to sku_staple instead of starving on sku_miss!
        b1 = await run_enrichment_batch(
            db,
            household_id=hh,
            enricher=_MissEnricher(),
            now=_NOW,
            candidate_sku_ids=(sku_miss,),
            limit=1,
        )
        assert b1.not_found == 1

        next_cands = select_enrichment_candidates(
            db, hh, now=_NOW + timedelta(hours=1), candidate_sku_ids=(sku_miss,), limit=1
        )
        assert [(c.sku_id, c.priority_tier) for c in next_cands] == [(sku_staple, 3)]


@pytest.mark.asyncio
async def test_port_scoped_cookies_and_faster_polling_phase_recomputation() -> None:
    """Findings 12 & 13: port-scoped cookies and faster polling phase due-time recomputation."""
    seen: dict[int, str | None] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        port = req.url.port or 443
        seen[port] = req.headers.get("cookie")
        if port == 8443 and req.url.path == "/login":
            return httpx.Response(200, headers={"Set-Cookie": "sid=port8443; Path=/"})
        return httpx.Response(200)

    policy = TransportPolicy(
        budget_key="test:ports",
        allowed_hosts=frozenset({"example.invalid"}),
        allowed_origins=frozenset(
            {("https", "example.invalid", 8443), ("https", "example.invalid", 9443)}
        ),
        use_cookies=True,
        cookie_hosts=frozenset({"example.invalid"}),
    )
    async with TransportClient(
        policy,
        FixedClock(_NOW),
        httpx_transport=httpx.MockTransport(handler),
        dns_resolver=_public_dns,
    ) as client:
        await client.get("https://example.invalid:8443/login")
        await client.get("https://example.invalid:8443/check")
        await client.get("https://example.invalid:9443/check")

    assert seen[8443] == "sid=port8443"
    assert seen[9443] is None

    # Finding 13: slots polled in PLANNING_OPEN (4h cadence) -> 1h later enters DEADLINE_WINDOW
    # (30m cadence) -> must be immediately due instead of waiting 3 more hours!
    st = advance_poll_success(
        None,
        phase=PollingPhase.PLANNING_OPEN,
        task="slots",
        now=_NOW,
        changed=True,
    )
    assert st.next_due_at == _NOW + timedelta(hours=4)
    assert (
        is_task_due(
            st,
            phase=PollingPhase.PLANNING_OPEN,
            task="slots",
            now=_NOW + timedelta(hours=1),
        )
        is False
    )
    assert (
        is_task_due(
            st,
            phase=PollingPhase.DEADLINE_APPROACHING,
            task="slots",
            now=_NOW + timedelta(hours=1),
        )
        is True
    )


def test_kassal_stale_withdrawal_null_gtin_guard_and_old_receipt_pantry_guard(
    tmp_path: Path,
) -> None:
    """Opus H1, H2, H7, M7: stale FREE withdrawal, NULL GTIN rejected, old receipt no restock."""
    home, clock = _seed_household_and_oda_store(tmp_path)
    hh = HouseholdId("home")
    now_iso = format_utc(_NOW)
    gtin = Gtin("7038010000126")

    with open_database(home, mode="rw", clock=clock) as db:
        with db.transaction() as conn:
            c1 = conn.execute(
                SQL_SKU_INSERT,
                (
                    "oda",
                    "no-gtin",
                    "Løs vare uten GTIN",
                    "los vare uten gtin",
                    None,
                    None,
                    0,
                    "produce",
                    "chilled",
                    "inferred_from_dept",
                    None,
                    None,
                    None,
                    0,
                    None,
                    None,
                    None,
                    1,
                    None,
                    "2026-10-01",
                    "2026-11-01",
                    now_iso,
                    None,
                    None,
                ),
            )
            no_gtin_sku = SkuId(int(c1.lastrowid or 0))
            c2 = conn.execute(
                SQL_SKU_INSERT,
                (
                    "oda",
                    "with-gtin",
                    "Kjeks med GTIN",
                    "kjeks med gtin",
                    None,
                    gtin.raw,
                    0,
                    "snacks",
                    "ambient",
                    "inferred_from_dept",
                    None,
                    None,
                    None,
                    0,
                    None,
                    None,
                    None,
                    1,
                    None,
                    "2026-10-01",
                    "2026-11-01",
                    now_iso,
                    None,
                    None,
                ),
            )
            gtin_sku = SkuId(int(c2.lastrowid or 0))

        # Opus H2: SKU with NULL stored GTIN MUST be rejected!
        with pytest.raises(ValueError, match="no stored GTIN"):
            apply_kassal_enrichment(
                db,
                sku_id=no_gtin_sku,
                gtin=gtin,
                claims=(KassalClaimInput(Eu14Allergen.PEANUTS, AllergenLevel.FREE),),
                offers=(),
                now=_NOW,
            )

        # Opus H1: previous Kassal FREE claim is withdrawn when code disappears in later update.
        apply_kassal_enrichment(
            db,
            sku_id=gtin_sku,
            gtin=gtin,
            claims=(KassalClaimInput(Eu14Allergen.PEANUTS, AllergenLevel.FREE),),
            offers=(),
            now=_NOW,
        )
        apply_kassal_enrichment(
            db,
            sku_id=gtin_sku,
            gtin=gtin,
            claims=(),
            offers=(),
            now=_NOW + timedelta(days=1),
        )
        row = db.connection.execute(
            "SELECT claim_status FROM sku_allergen "
            "WHERE sku_id = ? AND eu14_code = 'peanuts' AND source = 'kassal'",
            (int(gtin_sku),),
        ).fetchone()
        assert row == ("withdrawn",)

        # Opus H7: 2-year-old receipt marks pantry_absorbed_at but writes ZERO pantry restock!
        old_file = tmp_path / "old_receipt.json"
        old_file.write_text(
            json.dumps(
                {
                    "receiptId": "OLD-2024-1",
                    "storeId": "MENY-1",
                    "purchaseDate": "2024-05-01T12:00:00+02:00",
                    "items": [{"name": "Gammel melk 1 l", "quantity": 2, "totalAmount": "40.00"}],
                }
            ),
            encoding="utf-8",
        )
        old_res = ingest_receipt_bundle_file(
            db,
            household_id=hh,
            store_key=StoreKey("trumf_receipt"),
            display_name="Trumf",
            path=old_file,
            currency="NOK",
            tz=_OSLO,
            now=_NOW,
        )
        assert old_res[0].pantry_absorbed_concepts == 0
        pantry_rows = db.connection.execute("SELECT COUNT(*) FROM pantry").fetchone()
        assert pantry_rows == (0,)

        # Opus M7: corrupt poll_state JSON with halt error_code stays AUTH_OR_WAF_HALTED.
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO poll_state "
                "(household_id, task_key, ok, last_run_at, error_code, detail_json) "
                "VALUES ('home', 'cart:oda', 0, ?, 'transport.waf_blocked', '{bad json')",
                (now_iso,),
            )
        corrupt_rec = load_poll_record(db, hh, "cart:oda")
        assert corrupt_rec is not None
        assert corrupt_rec.task_state().phase is PollingPhase.AUTH_OR_WAF_HALTED
