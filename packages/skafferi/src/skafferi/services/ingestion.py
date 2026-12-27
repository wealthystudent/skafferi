# SPDX-License-Identifier: Apache-2.0

"""Phase 4 service bridges connecting providers (Enricher / Receipts) to skafferi.store."""

from collections.abc import Callable, Collection
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from skafferi.clock import format_utc
from skafferi.identity.allergens import AllergenSource
from skafferi.identity.household import Provenance
from skafferi.identity.ids import HouseholdId, SkuId, StoreKey
from skafferi.identity.purchases import PurchaseKind, PurchaseStatus, RemovalOrigin
from skafferi.identity.taxonomy import CategoryMapping, Dept, RawCategoryContext, Storage
from skafferi.providers.context import ProviderHandle
from skafferi.providers.models import ProviderPurchaseDetail, ProviderPurchaseSummary
from skafferi.providers.protocols import Enricher
from skafferi.providers.receipts import ReceiptFormat, parse_receipt_bundle
from skafferi.services.cycles import stamp_special_event_orders
from skafferi.store.cart_repo import get_sku_by_ref, upsert_sku_record
from skafferi.store.db import Database
from skafferi.store.domain_repo import get_recipe, upsert_household_setting, upsert_recipe
from skafferi.store.enrichment import (
    EnrichmentApplyResult,
    KassalClaimInput,
    KassalOfferInput,
    apply_kassal_enrichment,
    record_enrichment_attempt,
    select_enrichment_candidates,
    withdraw_kassal_enrichment,
)
from skafferi.store.poll_state import (
    SqliteWafBreaker,
    is_capability_probed_ok,
    record_provider_halt,
)
from skafferi.store.receipts import (
    ReceiptIngestResult,
    ReceiptLineInput,
    ReceiptRecordInput,
    ReceiptRemovalInput,
    ensure_receipt_store,
    ingest_receipt_record,
)
from skafferi.store.sql import (
    SQL_OFFER_OBSERVATION_UPSERT,
    SQL_PURCHASE_EVENT_GET_BY_REF,
    SQL_PURCHASE_EVENT_INSERT,
    SQL_PURCHASE_EVENT_UPDATE_FULL,
    SQL_PURCHASE_LINE_COUNT_FOR_PURCHASE,
    SQL_PURCHASE_LINE_DELETE_FOR_PURCHASE,
    SQL_PURCHASE_LINE_INSERT,
    SQL_PURCHASE_LINE_REMOVAL_DELETE_POST_CHECKOUT,
    SQL_PURCHASE_LINE_REMOVAL_INSERT,
    SQL_PURCHASE_RECIPE_DELETE_FOR_PURCHASE,
    SQL_PURCHASE_RECIPE_INSERT,
)
from skafferi.transport.client import TransportClient


def attach_durable_transport_guards(
    db: Database,
    transport: TransportClient,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
) -> SqliteWafBreaker:
    """Wire durable SQLite WAF breaker + auth-failure provider halt onto a TransportClient."""
    breaker = SqliteWafBreaker(db, household_id=household_id, store_key=store_key)
    transport.set_waf_store(breaker)

    def _on_auth_failed(_budget_key: str, status_code: int, at: datetime) -> None:
        del status_code
        record_provider_halt(
            db,
            household_id=household_id,
            store_key=store_key,
            now=at,
            error_code="transport.auth_failed",
        )

    transport.set_on_auth_failed(_on_auth_failed)
    return breaker


def make_capability_probe_gate(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
) -> Callable[[str], bool]:
    """Return a ProviderContext capability_probe_gate backed by SQLite poll_state."""

    def _gate(capability: str) -> bool:
        return is_capability_probed_ok(
            db,
            household_id=household_id,
            store_key=store_key,
            capability=capability,
        )

    return _gate


@dataclass(frozen=True, slots=True)
class EnrichmentBatchSummary:
    candidates_considered: int
    enriched: int
    not_found: int
    revoked_count: int
    results: tuple[EnrichmentApplyResult, ...]


async def run_enrichment_batch(
    db: Database,
    *,
    household_id: HouseholdId,
    enricher: Enricher,
    now: datetime,
    stale_days: int = 30,
    attempt_backoff_days: int = 7,
    candidate_sku_ids: Collection[SkuId] | None = None,
    limit: int = 50,
) -> EnrichmentBatchSummary:
    """Run one prioritized Kassal.app enrichment batch (Spec 04 §3.2)."""
    candidates = select_enrichment_candidates(
        db,
        household_id,
        now=now,
        stale_days=stale_days,
        attempt_backoff_days=attempt_backoff_days,
        candidate_sku_ids=candidate_sku_ids,
        limit=limit,
    )
    applied: list[EnrichmentApplyResult] = []
    not_found = 0

    for cand in candidates:
        product = await enricher.lookup_by_gtin(cand.gtin)
        record_enrichment_attempt(
            db,
            household_id=household_id,
            gtin=cand.gtin,
            now=now,
            found=product is not None,
        )
        if product is None:
            withdraw_kassal_enrichment(db, sku_id=cand.sku_id, now=now)
            not_found += 1
            continue

        claims = tuple(
            KassalClaimInput(eu14_code=c.eu14_code, level=c.level)
            for c in product.allergens
            if c.source is AllergenSource.KASSAL
        )
        offers = tuple(
            KassalOfferInput(
                location_ref=o.location_ref,
                price=o.price,
                is_discounted=o.is_discounted,
                observed_on=o.observed_on,
            )
            for o in product.offers
        )
        res = apply_kassal_enrichment(
            db,
            sku_id=cand.sku_id,
            gtin=product.gtin,
            claims=claims,
            offers=offers,
            now=now,
        )
        applied.append(res)

    return EnrichmentBatchSummary(
        candidates_considered=len(candidates),
        enriched=len(applied),
        not_found=not_found,
        revoked_count=sum(len(r.revoked_grants) for r in applied),
        results=tuple(applied),
    )


def _default_order_mapping() -> CategoryMapping:
    return CategoryMapping(
        dept=Dept.OTHER,
        storage=Storage.AMBIENT,
        storage_confidence="inferred_from_dept",
        primary_leaf_key=None,
        primary_leaf_label=None,
    )


def _unit_price_from_gross(gross_minor: int, quantity_milli: int) -> int | None:
    if gross_minor <= 0 or quantity_milli <= 0:
        return None
    return int(
        (Decimal(gross_minor) * Decimal(1000) / Decimal(quantity_milli)).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
    )


def upsert_provider_purchase(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    summary: ProviderPurchaseSummary | None,
    detail: ProviderPurchaseDetail | None,
    provider: ProviderHandle | None,
    on: date,
    now: datetime,
    main_shop_threshold_minor: int | None = None,
    mark_settled: bool = False,
) -> tuple[int, bool]:
    """Insert or update a store purchase event plus its full lines, removals, and recipes.

    Returns ``(purchase_id, changed)``. Preserves local ``settled`` status and ``stated`` kind.
    Provider-reported ``settled`` status is normalized to ``delivered`` unless ``mark_settled``
    is explicitly True or the order was already settled locally, so local reconciliation runs.
    """
    if summary is None and detail is None:
        raise ValueError("Either summary or detail must be provided")

    external_ref = detail.external_ref if detail is not None else summary.external_ref  # type: ignore[union-attr]
    incoming_status = detail.status.value if detail is not None else summary.status.value  # type: ignore[union-attr]
    kind_hint = (
        detail.kind_hint
        if detail is not None and detail.kind_hint is not None
        else (summary.kind_hint if summary is not None else None)
    )
    total_minor = detail.total.amount_minor if detail is not None else summary.total.amount_minor  # type: ignore[union-attr]
    currency = detail.total.currency if detail is not None else summary.total.currency  # type: ignore[union-attr]
    delivery_fee_minor = detail.delivery_fee.amount_minor if detail is not None else 0
    occurred_on = (
        detail.occurred_on
        if detail is not None and detail.occurred_on is not None
        else (summary.occurred_on if summary is not None else None)
    )
    occurred_at = (
        detail.occurred_at
        if detail is not None and detail.occurred_at is not None
        else (summary.occurred_at if summary is not None else None)
    )
    ordered_at = detail.ordered_at if detail is not None else None
    cutoff_at = detail.cutoff_at if detail is not None else None

    now_iso = format_utc(now)
    ordered_at_iso = format_utc(ordered_at) if ordered_at is not None else None
    occurred_on_iso = occurred_on.isoformat() if occurred_on is not None else None
    occurred_at_iso = format_utc(occurred_at) if occurred_at is not None else None
    cutoff_at_iso = format_utc(cutoff_at) if cutoff_at is not None else None

    existing = db.connection.execute(
        SQL_PURCHASE_EVENT_GET_BY_REF,
        (str(household_id), str(store_key), external_ref),
    ).fetchone()

    if existing is not None and str(existing[5]) == "stated":
        eff_kind = str(existing[4])
        eff_kind_source = "stated"
    elif kind_hint is not None:
        eff_kind = kind_hint.value
        eff_kind_source = "source_default"
    elif main_shop_threshold_minor is not None and main_shop_threshold_minor > 0:
        eff_kind = "main_order" if total_minor >= main_shop_threshold_minor else "top_up"
        eff_kind_source = "inferred"
    else:
        eff_kind = "main_order"
        eff_kind_source = "source_default"

    already_locally_settled = existing is not None and str(existing[6]) == "settled"
    if already_locally_settled or mark_settled:
        eff_status = "settled"
    elif incoming_status == "settled":
        # Keep local reconciliation eligible until RetroService marks settled.
        eff_status = "delivered"
    else:
        eff_status = incoming_status

    # Pre-resolve SKUs and stub recipes before the single atomic purchase write transaction.
    agg_lines: dict[SkuId, tuple[str, int, int, str, bool, str | None]] = {}
    agg_removals: dict[tuple[SkuId, str], tuple[int, int]] = {}
    recipe_rows_to_write: list[tuple[str, str | None, str | None]] = []

    if detail is not None:
        for ln in detail.lines:
            if ln.quantity_milli <= 0:
                continue
            if ln.product_hint is not None:
                ph = ln.product_hint
                mapping = (
                    provider.category_mapper.map_category(
                        RawCategoryContext(
                            store_key=str(store_key),
                            category_path=ph.category_path,
                            classifiers=ph.classifiers,
                            name=ph.name,
                        )
                    )
                    if provider is not None
                    else _default_order_mapping()
                )
                stored_sku = upsert_sku_record(
                    db,
                    store_key=store_key,
                    ref=ln.ref,
                    name=ph.name or ln.name_at_purchase,
                    brand=ph.brand,
                    gtin=ph.gtin.raw if ph.gtin is not None else None,
                    gtin_restricted=ph.gtin.is_restricted_circulation if ph.gtin else False,
                    mapping=mapping,
                    generic_name=ph.generic_name,
                    is_organic=ph.is_organic,
                    quantity=ph.quantity,
                    image_url=ph.image_url,
                    on=occurred_on or on,
                    now=now,
                )
            else:
                existing_sku = get_sku_by_ref(db, store_key, ln.ref)
                if existing_sku is not None:
                    stored_sku = existing_sku
                else:
                    stored_sku = upsert_sku_record(
                        db,
                        store_key=store_key,
                        ref=ln.ref,
                        name=ln.name_at_purchase.strip() or ln.ref,
                        brand=None,
                        gtin=None,
                        gtin_restricted=False,
                        mapping=_default_order_mapping(),
                        generic_name=None,
                        is_organic=False,
                        quantity=None,
                        image_url=None,
                        on=occurred_on or on,
                        now=now,
                    )
            recipe_id = f"{store_key}:{ln.from_recipe_ref}" if ln.from_recipe_ref else None
            prev_ln = agg_lines.get(stored_sku.sku_id)
            if prev_ln is None:
                agg_lines[stored_sku.sku_id] = (
                    ln.name_at_purchase.strip() or stored_sku.name,
                    ln.quantity_milli,
                    max(0, ln.gross.amount_minor),
                    ln.gross.currency,
                    ln.had_discount,
                    recipe_id,
                )
            else:
                agg_lines[stored_sku.sku_id] = (
                    prev_ln[0],
                    prev_ln[1] + ln.quantity_milli,
                    prev_ln[2] + max(0, ln.gross.amount_minor),
                    prev_ln[3],
                    prev_ln[4] or ln.had_discount,
                    prev_ln[5] or recipe_id,
                )

        for rm in detail.removals:
            if rm.removed_quantity_milli <= 0:
                continue
            rm_sku = get_sku_by_ref(db, store_key, rm.ref)
            if rm_sku is None:
                rm_sku = upsert_sku_record(
                    db,
                    store_key=store_key,
                    ref=rm.ref,
                    name=rm.ref,
                    brand=None,
                    gtin=None,
                    gtin_restricted=False,
                    mapping=_default_order_mapping(),
                    generic_name=None,
                    is_organic=False,
                    quantity=None,
                    image_url=None,
                    on=occurred_on or on,
                    now=now,
                )
            rkey = (rm_sku.sku_id, RemovalOrigin.POST_CHECKOUT.value)
            prev_rm = agg_removals.get(rkey)
            if prev_rm is None:
                agg_removals[rkey] = (
                    rm.removed_quantity_milli,
                    max(0, rm.removed_gross.amount_minor),
                )
            else:
                agg_removals[rkey] = (
                    prev_rm[0] + rm.removed_quantity_milli,
                    prev_rm[1] + max(0, rm.removed_gross.amount_minor),
                )

        seen_rids: set[str] = set()
        for rec in detail.recipes:
            rid = f"{store_key}:{rec.recipe_ref}"
            if rid in seen_rids:
                continue
            seen_rids.add(rid)
            if get_recipe(db, household_id, rid) is None:
                upsert_recipe(
                    db,
                    household_id=household_id,
                    recipe_id=rid,
                    source=str(store_key),
                    title=(rec.title_at_purchase or rec.recipe_ref).strip() or rec.recipe_ref,
                    ingredients=(),
                    now=now,
                    store_ref=rec.recipe_ref,
                    provider_name=rec.provider_name,
                )
            recipe_rows_to_write.append((rid, rec.title_at_purchase, rec.provider_name))

    changed = False
    obs_on_iso = (occurred_on or on).isoformat()
    settled_at_iso = now_iso if mark_settled else None

    with db.transaction() as conn:
        if existing is None:
            cur = conn.execute(
                SQL_PURCHASE_EVENT_INSERT,
                (
                    str(household_id),
                    str(store_key),
                    external_ref,
                    eff_kind,
                    eff_kind_source,
                    eff_status,
                    ordered_at_iso or now_iso,
                    occurred_on_iso,
                    occurred_at_iso,
                    cutoff_at_iso,
                    total_minor,
                    delivery_fee_minor,
                    currency,
                    0,
                    None,
                    settled_at_iso,
                    now_iso,
                    now_iso,
                ),
            )
            purchase_id = int(cur.lastrowid or 0)
            changed = True
            prev_line_count = 0
        else:
            purchase_id = int(existing[0])
            prev_fee = int(existing[12])
            eff_fee = delivery_fee_minor if detail is not None else prev_fee
            if (
                str(existing[4]) != eff_kind
                or str(existing[6]) != eff_status
                or int(existing[11]) != total_minor
                or prev_fee != eff_fee
                or (occurred_on_iso is not None and existing[8] != occurred_on_iso)
                or (cutoff_at_iso is not None and existing[10] != cutoff_at_iso)
            ):
                changed = True
            conn.execute(
                SQL_PURCHASE_EVENT_UPDATE_FULL,
                (
                    eff_kind,
                    eff_kind_source,
                    eff_status,
                    ordered_at_iso,
                    occurred_on_iso,
                    occurred_at_iso,
                    cutoff_at_iso,
                    total_minor,
                    eff_fee,
                    currency,
                    now_iso,
                    purchase_id,
                ),
            )
            prev_cnt_row = conn.execute(
                SQL_PURCHASE_LINE_COUNT_FOR_PURCHASE, (purchase_id,)
            ).fetchone()
            prev_line_count = int(prev_cnt_row[0]) if prev_cnt_row is not None else 0

        if detail is not None:
            if len(agg_lines) != prev_line_count:
                changed = True
            # Replace lines whenever detail includes lines, or the order is cancelled.
            if agg_lines or eff_status == "cancelled":
                conn.execute(SQL_PURCHASE_LINE_DELETE_FOR_PURCHASE, (purchase_id,))
                for sid, (name_at, qty_m, gross_m, ln_ccy, disc, line_rid) in sorted(
                    agg_lines.items(), key=lambda kv: int(kv[0])
                ):
                    conn.execute(
                        SQL_PURCHASE_LINE_INSERT,
                        (
                            purchase_id,
                            int(sid),
                            name_at,
                            qty_m,
                            gross_m,
                            ln_ccy,
                            1 if disc else 0,
                            line_rid,
                        ),
                    )
                    unit_minor = _unit_price_from_gross(gross_m, qty_m)
                    if unit_minor is not None:
                        conn.execute(
                            SQL_OFFER_OBSERVATION_UPSERT,
                            (
                                int(sid),
                                "",
                                obs_on_iso,
                                "order",
                                unit_minor,
                                ln_ccy,
                                1 if disc else 0,
                                None,
                                now_iso,
                                now_iso,
                            ),
                        )
            # Replace only provider post_checkout removals, preserving agent_amendment evidence.
            conn.execute(SQL_PURCHASE_LINE_REMOVAL_DELETE_POST_CHECKOUT, (purchase_id,))
            for (sid, origin_val), (rm_qty, rm_gross) in sorted(
                agg_removals.items(), key=lambda kv: (int(kv[0][0]), kv[0][1])
            ):
                conn.execute(
                    SQL_PURCHASE_LINE_REMOVAL_INSERT,
                    (purchase_id, int(sid), rm_qty, rm_gross, origin_val),
                )
            # Always sync recipe snapshot so removed recipes do not linger.
            conn.execute(SQL_PURCHASE_RECIPE_DELETE_FOR_PURCHASE, (purchase_id,))
            for rid, rtitle, rprov in recipe_rows_to_write:
                conn.execute(
                    SQL_PURCHASE_RECIPE_INSERT,
                    (purchase_id, str(household_id), rid, rtitle, rprov),
                )

    if occurred_on is not None:
        stamp_special_event_orders(
            db, household_id=household_id, start_on=occurred_on, end_on=occurred_on, now=now
        )
    return purchase_id, changed


def ingest_receipt_detail(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    detail: ProviderPurchaseDetail,
    now: datetime,
) -> ReceiptIngestResult:
    """Ingest a ProviderPurchaseDetail strictly as a stock_only physical receipt."""
    if detail.kind_hint is not PurchaseKind.RECEIPT:
        raise ValueError(f"Expected kind_hint=PurchaseKind.RECEIPT, got {detail.kind_hint!r}")

    lines = tuple(
        ReceiptLineInput(
            ref=ln.ref,
            name_at_purchase=ln.name_at_purchase,
            quantity_milli=ln.quantity_milli,
            gross=ln.gross,
            had_discount=ln.had_discount,
            gtin=ln.product_hint.gtin if ln.product_hint is not None else None,
            quantity=ln.product_hint.quantity if ln.product_hint is not None else None,
            is_organic=ln.product_hint.is_organic if ln.product_hint is not None else False,
        )
        for ln in detail.lines
    )
    removals = tuple(
        ReceiptRemovalInput(
            ref=rm.ref,
            removed_quantity_milli=rm.removed_quantity_milli,
            removed_gross=rm.removed_gross,
        )
        for rm in detail.removals
    )
    record = ReceiptRecordInput(
        external_ref=detail.external_ref,
        occurred_on=detail.occurred_on,
        occurred_at=detail.occurred_at,
        location_ref=detail.location_ref or "unknown",
        total=detail.total,
        lines=lines,
        removals=removals,
        fetched_at=detail.fetched_at,
    )
    return ingest_receipt_record(
        db,
        household_id=household_id,
        store_key=store_key,
        record=record,
        now=now,
    )


def ingest_receipt_bundle_file(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    display_name: str,
    path: Path,
    fmt: ReceiptFormat = "auto",
    currency: str = "NOK",
    tz: ZoneInfo,
    now: datetime,
) -> tuple[ReceiptIngestResult, ...]:
    """Parse an exported receipt bundle file and ingest every receipt under stock_only isolation."""
    ensure_receipt_store(
        db,
        store_key=store_key,
        display_name=display_name,
        currency=currency,
        now=now,
    )
    raw_text = path.read_text(encoding="utf-8")
    details = parse_receipt_bundle(
        raw_text,
        fmt=fmt,
        currency=currency,
        tz=tz,
        fetched_at=now,
    )
    return tuple(
        ingest_receipt_detail(
            db,
            household_id=household_id,
            store_key=store_key,
            detail=detail,
            now=now,
        )
        for detail in details
    )


async def seed_fixture_demo(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    provider: ProviderHandle,
    on: date,
    now: datetime,
) -> dict[str, int]:
    """Populate a fixture household with date-shifted synthetic history, recipes, and offers."""
    orders_seeded = 0
    recipes_seeded = 0
    products_seeded = 0

    # 1. Seed catalog products so offers and SKUs are available for recipes and planning.
    if provider.catalog is not None:
        products = await provider.catalog.search_products("", limit=500)
        now_iso = format_utc(now)
        for prod in products:
            mapping = provider.category_mapper.map_category(
                RawCategoryContext(
                    store_key=str(store_key),
                    category_path=prod.category_path,
                    classifiers=prod.classifiers,
                    name=prod.name,
                )
            )
            stored = upsert_sku_record(
                db,
                store_key=store_key,
                ref=prod.ref,
                name=prod.name,
                brand=prod.brand,
                gtin=prod.gtin.raw if prod.gtin is not None else None,
                gtin_restricted=prod.gtin.is_restricted_circulation if prod.gtin else False,
                mapping=mapping,
                generic_name=prod.generic_name,
                is_organic=prod.is_organic,
                quantity=prod.quantity,
                image_url=prod.image_url,
                on=on,
                now=now,
            )
            if prod.unit_price is not None or prod.available is not None:
                with db.transaction() as conn:
                    conn.execute(
                        SQL_OFFER_OBSERVATION_UPSERT,
                        (
                            int(stored.sku_id),
                            "",
                            on.isoformat(),
                            "catalogue",
                            prod.unit_price.amount_minor if prod.unit_price is not None else None,
                            prod.unit_price.currency if prod.unit_price is not None else "NOK",
                            1 if prod.is_discounted else 0,
                            None if prod.available is None else (1 if prod.available else 0),
                            now_iso,
                            now_iso,
                        ),
                    )
            products_seeded += 1

    # 2. Seed synthetic order history shifted so the latest order occurred 7 days ago.
    if provider.history is not None:
        summaries = await provider.history.list_purchases(since=None)
        dated = [s.occurred_on for s in summaries if s.occurred_on is not None]
        day_shift = (on - timedelta(days=7) - max(dated)).days if dated else 0
        for summary in summaries:
            detail = await provider.history.get_purchase(summary.external_ref)
            if detail is None:
                continue
            shifted_on = (
                detail.occurred_on + timedelta(days=day_shift)
                if detail.occurred_on is not None
                else None
            )
            shifted_at = (
                detail.occurred_at + timedelta(days=day_shift)
                if detail.occurred_at is not None
                else None
            )
            shifted_ordered = (
                detail.ordered_at + timedelta(days=day_shift)
                if detail.ordered_at is not None
                else shifted_at
            )
            shifted_detail = replace(
                detail,
                status=PurchaseStatus.SETTLED,
                occurred_on=shifted_on,
                occurred_at=shifted_at,
                ordered_at=shifted_ordered,
            )
            upsert_provider_purchase(
                db,
                household_id=household_id,
                store_key=store_key,
                summary=None,
                detail=shifted_detail,
                provider=provider,
                on=shifted_on or on,
                now=now,
                mark_settled=True,
            )
            orders_seeded += 1

    # 3. Seed recipes with resolved SKU IDs.
    if provider.recipes is not None:
        rec_summaries = await provider.recipes.search_recipes("", limit=16)
        for rsum in rec_summaries:
            rec = await provider.recipes.get_recipe(rsum.ref)
            if rec is None:
                continue
            ing_dicts: list[dict[str, object]] = []
            for ing in rec.ingredients:
                sku = get_sku_by_ref(db, store_key, ing.ref)
                if sku is None:
                    continue
                ing_dicts.append(
                    {
                        "sku_id": int(sku.sku_id),
                        "name": ing.name,
                        "portion_quantity_milli": ing.portion_quantity_milli,
                        "is_basic": ing.is_basic,
                        "display_amount": ing.display_amount,
                        "group_label": ing.group_label,
                    }
                )
            if not ing_dicts:
                continue
            upsert_recipe(
                db,
                household_id=household_id,
                recipe_id=f"{store_key}:{rec.ref}",
                source=str(store_key),
                title=rec.title,
                ingredients=ing_dicts,
                now=now,
                store_ref=rec.ref,
                url=rec.url,
                provider_name=rec.provider_name,
                prep_minutes=rec.prep_minutes,
                default_portions=(
                    float(rec.default_portions) if rec.default_portions is not None else 4.0
                ),
                lead=rec.lead,
                steps=rec.steps,
                tips=rec.tips,
                difficulty=rec.difficulty,
            )
            recipes_seeded += 1

    # 4. Seed starter household settings so budget & planning work out of the box.
    upsert_household_setting(
        db,
        household_id=household_id,
        key="budget_target_minor",
        value=300_000,
        provenance=Provenance.OBSERVED,
        source="bootstrap",
        now=now,
    )
    upsert_household_setting(
        db,
        household_id=household_id,
        key="dinners_per_week",
        value=5,
        provenance=Provenance.OBSERVED,
        source="bootstrap",
        now=now,
    )
    upsert_household_setting(
        db,
        household_id=household_id,
        key="order_cadence_days",
        value=7.0,
        provenance=Provenance.OBSERVED,
        source="bootstrap",
        now=now,
    )
    return {
        "products_seeded": products_seeded,
        "orders_seeded": orders_seeded,
        "recipes_seeded": recipes_seeded,
    }
