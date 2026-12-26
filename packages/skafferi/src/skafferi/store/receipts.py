# SPDX-License-Identifier: Apache-2.0

"""Physical receipt ingestion with stock_only channel isolation (Spec 02 §2.3, 04 §3.2)."""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import ROUND_HALF_UP, Decimal

from skafferi.clock import format_utc, parse_utc
from skafferi.identity.allergens import fold_text
from skafferi.identity.equivalence import EquivalenceEvidence, SimilarityMethod, can_link_by_gtin
from skafferi.identity.gtin import Gtin
from skafferi.identity.ids import (
    HouseholdId,
    ItemId,
    SkuId,
    StoreKey,
    StoreKind,
    validate_store_key,
)
from skafferi.identity.money import Money
from skafferi.identity.purchases import PurchaseKind, PurchaseStatus, RemovalOrigin
from skafferi.identity.quantity import Dimension, Quantity
from skafferi.identity.taxonomy import Dept, Storage
from skafferi.store.db import Database, DatabaseError
from skafferi.store.sql import (
    SQL_ITEM_INSERT,
    SQL_ITEM_SKU_GET_BY_SKU,
    SQL_ITEM_SKU_INSERT,
    SQL_OFFER_OBSERVATION_UPSERT,
    SQL_PANTRY_GET,
    SQL_PANTRY_UPSERT,
    SQL_PURCHASE_EVENT_GET_BY_REF,
    SQL_PURCHASE_EVENT_INSERT,
    SQL_PURCHASE_EVENT_MARK_ABSORBED,
    SQL_PURCHASE_LINE_INSERT,
    SQL_PURCHASE_LINE_REMOVAL_INSERT,
    SQL_SKU_GET_BY_REF,
    SQL_SKU_INSERT,
    SQL_SKU_LIST_BY_GTIN_NON_RESTRICTED_CART_STORES,
    SQL_SKU_SIMILARITY_PRIOR_UPSERT,
    SQL_STORE_GET,
    SQL_STORE_INSERT_OR_IGNORE,
)

_TOKEN_RE = re.compile(r"[a-z0-9]{3,}")
_PACK_SIZE_RE = re.compile(
    r"\b(?:\d+\s*[x\u00d7]\s*)?\d+(?:[.,]\d+)?\s*(?:kg|g|gr|mg|l|dl|cl|ml|stk|pk|pakke|poser?|brett)\b",
    re.IGNORECASE,
)
_STOPWORDS = frozenset({"med", "uten", "fra", "til", "for", "den", "det", "stk", "pakke", "pose"})
_MIN_NAME_OVERLAP_SCORE = 0.50
DEFAULT_PANTRY_RECENCY_DAYS = 30


@dataclass(frozen=True, slots=True)
class ReceiptLineInput:
    ref: str
    name_at_purchase: str
    quantity_milli: int
    gross: Money
    had_discount: bool = False
    gtin: Gtin | None = None
    quantity: Quantity | None = None
    is_organic: bool = False
    dept: Dept = Dept.OTHER
    storage: Storage = Storage.AMBIENT


@dataclass(frozen=True, slots=True)
class ReceiptRemovalInput:
    ref: str
    removed_quantity_milli: int
    removed_gross: Money


@dataclass(frozen=True, slots=True)
class ReceiptRecordInput:
    external_ref: str
    occurred_on: date | None
    occurred_at: datetime | None
    location_ref: str
    total: Money
    lines: tuple[ReceiptLineInput, ...]
    removals: tuple[ReceiptRemovalInput, ...] = ()
    fetched_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ReceiptIngestResult:
    purchase_id: int
    external_ref: str
    store_key: StoreKey
    already_existed: bool
    lines_written: int
    removals_written: int
    gtin_links_created: int
    similarity_priors_written: int
    pantry_absorbed_concepts: int


def ensure_receipt_store(
    db: Database,
    *,
    store_key: StoreKey,
    display_name: str,
    currency: str,
    now: datetime,
) -> StoreKey:
    """Register or verify a StoreKind.RECEIPT_SOURCE store row atomically (Spec 02 §2.3)."""
    validated = validate_store_key(store_key)
    with db.transaction() as conn:
        conn.execute(
            SQL_STORE_INSERT_OR_IGNORE,
            (
                str(validated),
                StoreKind.RECEIPT_SOURCE.value,
                display_name,
                currency.upper(),
                format_utc(now),
            ),
        )
        existing = conn.execute(SQL_STORE_GET, (str(validated),)).fetchone()
        if existing is None:
            raise DatabaseError(f"Failed to ensure receipt store {validated!r}")
        existing_kind = str(existing[1])
        if existing_kind != StoreKind.RECEIPT_SOURCE.value:
            raise DatabaseError(
                f"Store {validated!r} has kind={existing_kind!r}, expected 'receipt_source'"
            )
    return validated


def _normalize_receipt_concept(name: str) -> str:
    """Normalize a physical receipt product name into a pack-free concept key (<= 256 chars)."""
    folded = fold_text(name)
    stripped = _PACK_SIZE_RE.sub(" ", folded)
    collapsed = " ".join(stripped.split())
    result = collapsed if collapsed else folded.strip()
    return result[:256] or "ukjent"


def _name_tokens(text: str) -> frozenset[str]:
    return frozenset(tok for tok in _TOKEN_RE.findall(fold_text(text)) if tok not in _STOPWORDS)


def _unit_price_minor(gross_minor: int, quantity_milli: int) -> int:
    if gross_minor <= 0 or quantity_milli <= 0:
        return 0
    return int(
        (Decimal(gross_minor) * Decimal(1000) / Decimal(quantity_milli)).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
    )


def _sku_row_matches_line(
    sku_row: Sequence[object],
    *,
    line_gtin: Gtin | None,
    line_dim: str | None,
) -> bool:
    """Return True iff an existing receipt SKU matches the incoming line's GTIN and dimension."""
    stored_gtin_raw = str(sku_row[6]) if sku_row[6] is not None else None
    stored_gtin: Gtin | None = None
    if stored_gtin_raw is not None:
        try:
            stored_gtin = Gtin(stored_gtin_raw)
        except ValueError:
            stored_gtin = None

    if (stored_gtin is None) != (line_gtin is None):
        return False
    if stored_gtin is not None and line_gtin is not None and stored_gtin.gtin14 != line_gtin.gtin14:
        return False

    stored_dim = str(sku_row[15]) if sku_row[15] is not None else None
    return not (stored_dim is not None and line_dim is not None and stored_dim != line_dim)


def _split_receipt_ref(base_ref: str, *, line_gtin: Gtin | None, line_dim: str | None) -> str:
    """Build a deterministic split ref <= 128 chars when a receipt store reuses an article ref."""
    suffix = f"#gtin:{line_gtin.gtin14}" if line_gtin is not None else "#nogtin"
    if line_dim is not None:
        suffix = f"{suffix}#dim:{line_dim}"
    max_base = max(1, 128 - len(suffix))
    return f"{base_ref[:max_base]}{suffix}"


def ingest_receipt_record(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    record: ReceiptRecordInput,
    now: datetime,
    pantry_recency_days: int = DEFAULT_PANTRY_RECENCY_DAYS,
) -> ReceiptIngestResult:
    """Persist one physical-store receipt under strict stock_only channel isolation.

    Invariants enforced (Spec 02 §1.4, §1.8, §2.3; Spec 04 §3.2):
    * Store MUST have `kind = 'receipt_source'`.
    * `purchase_event` is ALWAYS written with `kind = 'receipt'`, `kind_source = 'source_default'`,
      `status = 'settled'`.
    * Strong `item_sku(evidence='gtin')` linking runs ONLY for valid non-restricted GTIN-14
      matches with compatible `Quantity` dimensions (`can_link_by_gtin`).
    * Lines without a valid non-restricted GTIN NEVER create `item_sku` links; they may only
      record isolated `sku_similarity_prior(method='name_overlap')`.
    * `offer_observation(source='receipt', available=NULL)` never spoofs online availability.
    * Single-absorption pantry restock is strictly guarded by `pantry_absorbed_at`.
    * NEVER grants or touches `household_trusted_sku` or `household_sku_allergen`.
    """
    validated_store = validate_store_key(store_key)
    store_row = db.connection.execute(SQL_STORE_GET, (str(validated_store),)).fetchone()
    if store_row is None:
        raise DatabaseError(
            f"Receipt store {validated_store!r} is not registered; call ensure_receipt_store first"
        )
    if str(store_row[1]) != StoreKind.RECEIPT_SOURCE.value:
        raise DatabaseError(
            f"Refusing receipt ingest into store {validated_store!r} with kind={store_row[1]!r}; "
            "only kind='receipt_source' is permitted"
        )

    existing = db.connection.execute(
        SQL_PURCHASE_EVENT_GET_BY_REF,
        (str(household_id), str(validated_store), record.external_ref),
    ).fetchone()
    if existing is not None:
        return ReceiptIngestResult(
            purchase_id=int(existing[0]),
            external_ref=record.external_ref,
            store_key=validated_store,
            already_existed=True,
            lines_written=0,
            removals_written=0,
            gtin_links_created=0,
            similarity_priors_written=0,
            pantry_absorbed_concepts=0,
        )

    now_iso = format_utc(now)
    fetched_iso = format_utc(record.fetched_at) if record.fetched_at is not None else now_iso
    occurred_on_iso = record.occurred_on.isoformat() if record.occurred_on is not None else None
    occurred_at_iso = format_utc(record.occurred_at) if record.occurred_at is not None else None
    location_ref = record.location_ref.strip() or "unknown"

    gtin_links_created = 0
    similarity_priors_written = 0
    absorbed_concepts: set[str] = set()
    now_date = now.astimezone(UTC).date()
    should_restock_pantry = (
        record.occurred_on is not None
        and 0 <= (now_date - record.occurred_on).days <= pantry_recency_days
    )

    with db.transaction() as conn:
        # Index existing non-restricted GTIN SKUs from cart stores ONLY (never receipt_source).
        gtin_candidates = conn.execute(SQL_SKU_LIST_BY_GTIN_NON_RESTRICTED_CART_STORES).fetchall()
        by_gtin14: dict[
            str, list[tuple[SkuId, StoreKey, str, Dept, Storage, Gtin, Dimension | None, str]]
        ] = {}
        for r in gtin_candidates:
            try:
                cand_gtin = Gtin(str(r[6]))
            except ValueError:
                continue
            if cand_gtin.is_restricted_circulation:
                continue
            cand_dim = Dimension(str(r[7])) if r[7] is not None else None
            by_gtin14.setdefault(cand_gtin.gtin14, []).append(
                (
                    SkuId(int(r[0])),
                    StoreKey(str(r[1])),
                    str(r[3]),
                    Dept(str(r[4])),
                    Storage(str(r[5])),
                    cand_gtin,
                    cand_dim,
                    str(r[8]),
                )
            )

        # Index non-receipt SKUs for isolated weak name_overlap similarity priors.
        other_store_skus = conn.execute(
            "SELECT s.sku_id, s.name "
            "FROM sku s JOIN store st ON st.store_key = s.store_key "
            "WHERE st.kind <> 'receipt_source' "
            "ORDER BY s.sku_id ASC"
        ).fetchall()
        other_tokens = [(SkuId(int(r[0])), _name_tokens(str(r[1]))) for r in other_store_skus]

        cur = conn.execute(
            SQL_PURCHASE_EVENT_INSERT,
            (
                str(household_id),
                str(validated_store),
                record.external_ref,
                PurchaseKind.RECEIPT.value,
                "source_default",
                PurchaseStatus.SETTLED.value,
                occurred_at_iso,
                occurred_on_iso,
                occurred_at_iso,
                None,
                record.total.amount_minor,
                0,
                record.total.currency,
                0,
                None,
                now_iso,
                fetched_iso,
                now_iso,
            ),
        )
        purchase_id = int(cur.lastrowid or 0)

        sku_by_ref: dict[str, tuple[SkuId, str, ItemId | None]] = {}

        for line in record.lines:
            if line.quantity_milli <= 0:
                raise ValueError(
                    f"Receipt line {line.ref!r} must have quantity_milli > 0, "
                    f"got {line.quantity_milli}"
                )
            safe_name = line.name_at_purchase.strip()[:256] or "ukjent"
            concept_key = _normalize_receipt_concept(safe_name)
            gtin_raw = line.gtin.raw if line.gtin is not None else None
            gtin_restricted = (
                1 if (line.gtin is not None and line.gtin.is_restricted_circulation) else 0
            )
            qty_dim = line.quantity.dimension.value if line.quantity is not None else None
            qty_amt = line.quantity.amount_milli if line.quantity is not None else None
            qty_unit = line.quantity.sale_unit if line.quantity is not None else None
            qty_pack = line.quantity.pack_count if line.quantity is not None else 1

            effective_ref = line.ref.strip()[:128]
            sku_row = conn.execute(
                SQL_SKU_GET_BY_REF, (str(validated_store), effective_ref)
            ).fetchone()
            if sku_row is not None and not _sku_row_matches_line(
                sku_row, line_gtin=line.gtin, line_dim=qty_dim
            ):
                # Reused receipt article ref with conflicting GTIN or dimension: split cleanly.
                effective_ref = _split_receipt_ref(
                    effective_ref, line_gtin=line.gtin, line_dim=qty_dim
                )
                sku_row = conn.execute(
                    SQL_SKU_GET_BY_REF, (str(validated_store), effective_ref)
                ).fetchone()

            if sku_row is None:
                scur = conn.execute(
                    SQL_SKU_INSERT,
                    (
                        str(validated_store),
                        effective_ref,
                        safe_name,
                        concept_key,
                        None,
                        gtin_raw,
                        gtin_restricted,
                        line.dept.value,
                        line.storage.value,
                        "inferred_from_dept",
                        None,
                        None,
                        None,
                        1 if line.is_organic else 0,
                        qty_dim,
                        qty_amt,
                        qty_unit,
                        qty_pack,
                        None,
                        occurred_on_iso,
                        occurred_on_iso,
                        now_iso,
                        None,
                        None,
                    ),
                )
                sku_id = SkuId(int(scur.lastrowid or 0))
            else:
                sku_id = SkuId(int(sku_row[0]))
                concept_key = str(sku_row[4])

            linked_item_id: ItemId | None = None
            pantry_concept_key = concept_key
            existing_link = conn.execute(SQL_ITEM_SKU_GET_BY_SKU, (int(sku_id),)).fetchone()
            if existing_link is not None:
                linked_item_id = ItemId(int(existing_link[0]))
            elif line.gtin is not None and not line.gtin.is_restricted_circulation:
                line_dim = line.quantity.dimension if line.quantity is not None else None
                matches = [
                    cand
                    for cand in by_gtin14.get(line.gtin.gtin14, ())
                    if cand[0] != sku_id and can_link_by_gtin(line.gtin, cand[5], line_dim, cand[6])
                ]
                if matches:
                    (
                        partner_sku_id,
                        _pstore,
                        partner_name,
                        partner_dept,
                        partner_storage,
                        _,
                        _,
                        partner_concept,
                    ) = matches[0]
                    pantry_concept_key = partner_concept
                    partner_link = conn.execute(
                        SQL_ITEM_SKU_GET_BY_SKU, (int(partner_sku_id),)
                    ).fetchone()
                    if partner_link is not None:
                        linked_item_id = ItemId(int(partner_link[0]))
                    else:
                        icur = conn.execute(
                            SQL_ITEM_INSERT,
                            (
                                partner_name,
                                partner_dept.value,
                                partner_storage.value,
                                now_iso,
                            ),
                        )
                        linked_item_id = ItemId(int(icur.lastrowid or 0))
                        conn.execute(
                            SQL_ITEM_SKU_INSERT,
                            (
                                int(linked_item_id),
                                int(partner_sku_id),
                                EquivalenceEvidence.GTIN.value,
                                1.0,
                                "gtin14",
                                now_iso,
                            ),
                        )
                    conn.execute(
                        SQL_ITEM_SKU_INSERT,
                        (
                            int(linked_item_id),
                            int(sku_id),
                            EquivalenceEvidence.GTIN.value,
                            1.0,
                            "gtin14",
                            now_iso,
                        ),
                    )
                    gtin_links_created += 1
            else:
                # No valid non-restricted GTIN: isolated weak similarity prior ONLY, never item_sku.
                line_tokens = _name_tokens(safe_name)
                if len(line_tokens) >= 2:
                    for other_sku_id, toks in other_tokens:
                        if other_sku_id == sku_id or not toks:
                            continue
                        inter = len(line_tokens & toks)
                        if inter < 2:
                            continue
                        score = inter / len(line_tokens | toks)
                        if score >= _MIN_NAME_OVERLAP_SCORE:
                            a_id = min(int(sku_id), int(other_sku_id))
                            b_id = max(int(sku_id), int(other_sku_id))
                            conn.execute(
                                SQL_SKU_SIMILARITY_PRIOR_UPSERT,
                                (
                                    a_id,
                                    b_id,
                                    SimilarityMethod.NAME_OVERLAP.value,
                                    round(score, 4),
                                    now_iso,
                                ),
                            )
                            similarity_priors_written += 1

            sku_by_ref[line.ref] = (sku_id, pantry_concept_key, linked_item_id)

            conn.execute(
                SQL_PURCHASE_LINE_INSERT,
                (
                    purchase_id,
                    int(sku_id),
                    safe_name,
                    line.quantity_milli,
                    line.gross.amount_minor,
                    line.gross.currency,
                    1 if line.had_discount else 0,
                    None,
                ),
            )

            if occurred_on_iso is not None and line.gross.amount_minor > 0:
                unit_minor = _unit_price_minor(line.gross.amount_minor, line.quantity_milli)
                conn.execute(
                    SQL_OFFER_OBSERVATION_UPSERT,
                    (
                        int(sku_id),
                        location_ref,
                        occurred_on_iso,
                        "receipt",
                        unit_minor,
                        line.gross.currency,
                        1 if line.had_discount else 0,
                        None,  # strictly NULL: receipt never certifies online cart availability
                        now_iso,
                        now_iso,
                    ),
                )
            # Single-absorption pantry restock ONLY for recent receipts (never years-old history)
            # and NEVER double-crediting packs already counted by a newer/same-day confirmation.
            if should_restock_pantry:
                pantry_row = conn.execute(
                    SQL_PANTRY_GET, (str(household_id), pantry_concept_key)
                ).fetchone()
                skip_already_counted = False
                if pantry_row is not None and pantry_row[6] is not None:
                    confirmed_at = parse_utc(str(pantry_row[6]))
                    if record.occurred_at is not None:
                        if record.occurred_at <= confirmed_at:
                            skip_already_counted = True
                    elif (
                        record.occurred_on is not None and record.occurred_on <= confirmed_at.date()
                    ):
                        # Date-only same-day receipt has unresolved ordering against confirmation.
                        skip_already_counted = True
                if skip_already_counted:
                    continue

                if record.occurred_at is not None:
                    occ_ts = min(record.occurred_at.astimezone(UTC), now.astimezone(UTC))
                elif record.occurred_on is not None:
                    occ_ts = min(
                        datetime.combine(record.occurred_on, time(12, 0), tzinfo=UTC),
                        now.astimezone(UTC),
                    )
                else:
                    occ_ts = now.astimezone(UTC)
                occ_iso = format_utc(occ_ts)

                prev_units = int(pantry_row[3]) if pantry_row is not None else 0
                new_units = prev_units + line.quantity_milli

                res_dim: str | None = (
                    str(pantry_row[4])
                    if (pantry_row is not None and pantry_row[4] is not None)
                    else None
                )
                res_amt: int | None = (
                    int(pantry_row[5])
                    if (pantry_row is not None and pantry_row[5] is not None)
                    else None
                )
                # Expire aging prior residuals instead of silently refreshing shelf life.
                if pantry_row is not None and res_dim is not None and res_amt is not None:
                    prev_upd = parse_utc(str(pantry_row[9]))
                    age_days = max(0, (occ_ts.date() - prev_upd.date()).days)
                    max_days = 21 if line.storage is Storage.CHILLED else 180
                    if age_days > max_days:
                        res_dim = None
                        res_amt = None
                if line.quantity is not None:
                    added_measure = line.quantity.for_units(line.quantity_milli)
                    if res_dim is None or res_dim == added_measure.dimension.value:
                        res_dim = added_measure.dimension.value
                        res_amt = (res_amt or 0) + added_measure.amount_milli

                conn.execute(
                    SQL_PANTRY_UPSERT,
                    (
                        str(household_id),
                        pantry_concept_key,
                        int(linked_item_id) if linked_item_id is not None else None,
                        new_units,
                        res_dim,
                        res_amt,
                        pantry_row[6] if pantry_row is not None else None,
                        pantry_row[7] if pantry_row is not None else None,
                        0.75,
                        occ_iso,
                    ),
                )
                absorbed_concepts.add(pantry_concept_key)

        for rem in record.removals:
            if rem.removed_quantity_milli <= 0:
                continue
            rem_sku_entry = sku_by_ref.get(rem.ref)
            if rem_sku_entry is not None:
                rem_sku_id = rem_sku_entry[0]
            else:
                existing_sku = conn.execute(
                    SQL_SKU_GET_BY_REF, (str(validated_store), rem.ref)
                ).fetchone()
                if existing_sku is not None:
                    rem_sku_id = SkuId(int(existing_sku[0]))
                else:
                    scur = conn.execute(
                        SQL_SKU_INSERT,
                        (
                            str(validated_store),
                            rem.ref,
                            rem.ref,
                            fold_text(rem.ref),
                            None,
                            None,
                            0,
                            Dept.OTHER.value,
                            Storage.AMBIENT.value,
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
                            occurred_on_iso,
                            occurred_on_iso,
                            now_iso,
                            None,
                            None,
                        ),
                    )
                    rem_sku_id = SkuId(int(scur.lastrowid or 0))
            conn.execute(
                SQL_PURCHASE_LINE_REMOVAL_INSERT,
                (
                    purchase_id,
                    int(rem_sku_id),
                    rem.removed_quantity_milli,
                    rem.removed_gross.amount_minor,
                    RemovalOrigin.POST_CHECKOUT.value,
                ),
            )

        conn.execute(SQL_PURCHASE_EVENT_MARK_ABSORBED, (now_iso, purchase_id))

    return ReceiptIngestResult(
        purchase_id=purchase_id,
        external_ref=record.external_ref,
        store_key=validated_store,
        already_existed=False,
        lines_written=len(record.lines),
        removals_written=len(record.removals),
        gtin_links_created=gtin_links_created,
        similarity_priors_written=similarity_priors_written,
        pantry_absorbed_concepts=len(absorbed_concepts),
    )


def ingest_receipt_records(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    records: Sequence[ReceiptRecordInput],
    now: datetime,
) -> tuple[ReceiptIngestResult, ...]:
    """Ingest a sequence of physical receipts deterministically."""
    return tuple(
        ingest_receipt_record(
            db,
            household_id=household_id,
            store_key=store_key,
            record=rec,
            now=now,
        )
        for rec in records
    )
