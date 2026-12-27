# SPDX-License-Identifier: Apache-2.0

"""SQLite CartSyncStorePort, cart proposals, write ledger, amendments, and SKU catalogue repo."""

import json
from collections.abc import Mapping, Sequence, Set
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Literal, cast

from skafferi.cart_sync.ports import WriteLedgerEntry
from skafferi.clock import format_utc, order_time, parse_utc
from skafferi.composer.models import CartProposal, ProposalLayer, ProposalLine
from skafferi.identity.allergens import (
    AllergenLevel,
    AllergenRuleSpec,
    AllergenSource,
    AllergenVerdict,
    ClaimStatus,
    Eu14Allergen,
    HouseholdSkuAllergen,
    SkuAllergen,
    SkuSafetyProfile,
    TrustBasis,
    TrustedSkuGrant,
    TrustScope,
    evaluate_hard_rules,
    scan_lexicon_allergens,
)
from skafferi.identity.cart_contract import (
    AppliedCartDelta,
    ApplyCartResult,
    ApplyCartStatus,
    CartBlocker,
    CartWritePlan,
    LiveCartState,
    PreservedHumanLine,
)
from skafferi.identity.ids import HouseholdId, ItemId, SkuId, StoreKey
from skafferi.identity.money import Money
from skafferi.identity.quantity import Dimension, Quantity
from skafferi.identity.reason import Reason
from skafferi.identity.taxonomy import CategoryMapping, Dept, Storage
from skafferi.store.db import Database
from skafferi.store.ops import lookup_mcp_idempotency, store_mcp_idempotency
from skafferi.store.sql import (
    SQL_CART_BASELINE_DELETE_CYCLE,
    SQL_CART_BASELINE_DELETE_KEY,
    SQL_CART_BASELINE_LATEST_OTHER_CYCLE,
    SQL_CART_BASELINE_LIST,
    SQL_CART_BASELINE_TOUCH_CYCLE,
    SQL_CART_BASELINE_UPSERT,
    SQL_CART_PROPOSAL_GET,
    SQL_CART_PROPOSAL_INSERT,
    SQL_CART_PROPOSAL_LATEST_FOR_CYCLE,
    SQL_CART_PROPOSAL_LATEST_ID,
    SQL_CART_PROPOSAL_MARK_APPLIED,
    SQL_CART_WRITE_LEDGER_BIND_PURCHASE,
    SQL_CART_WRITE_LEDGER_COUNT_CYCLE,
    SQL_CART_WRITE_LEDGER_FINALIZE,
    SQL_CART_WRITE_LEDGER_FIND_EXACT_UNBOUND,
    SQL_CART_WRITE_LEDGER_FIND_UNBOUND_IN_WINDOW,
    SQL_CART_WRITE_LEDGER_GET,
    SQL_CART_WRITE_LEDGER_HAS_COMPOSED,
    SQL_CART_WRITE_LEDGER_INSERT,
    SQL_CART_WRITE_LEDGER_INTERRUPTED,
    SQL_CART_WRITE_LEDGER_LATEST_APPLIED,
    SQL_CART_WRITE_LEDGER_LATEST_COMPOSED_STATUS,
    SQL_CART_WRITE_LEDGER_LATEST_OTHER_CYCLE,
    SQL_HOUSEHOLD_RULES_LIST_ACTIVE,
    SQL_HOUSEHOLD_SKU_ALLERGEN_LIST_FOR_SKUS,
    SQL_HOUSEHOLD_TRUSTED_SKU_LIST_FOR_SKUS,
    SQL_HOUSEHOLD_TRUSTED_SKU_REVOKE,
    SQL_HUMAN_CART_EDITS_ACK_CYCLE,
    SQL_HUMAN_CART_EDITS_COPY_CYCLE,
    SQL_HUMAN_CART_EDITS_DELETE_CYCLE,
    SQL_HUMAN_CART_EDITS_DELETE_SKU,
    SQL_HUMAN_CART_EDITS_LIST,
    SQL_HUMAN_CART_EDITS_UPSERT,
    SQL_OFFER_OBSERVATION_LATEST_FOR_SKUS,
    SQL_OFFER_OBSERVATION_UPSERT,
    SQL_ORDER_AMENDMENTS_GET,
    SQL_ORDER_AMENDMENTS_UPSERT,
    SQL_POLL_STATE_UPSERT,
    SQL_PROPOSAL_LINE_INSERT,
    SQL_PROPOSAL_LINE_LIST,
    SQL_PURCHASE_EVENT_ORDERS_AFTER,
    SQL_PURCHASE_LINES_FOR_PURCHASES,
    SQL_SKU_ALLERGEN_LIST_FOR_SKUS,
    SQL_SKU_GET_BY_ID,
    SQL_SKU_GET_BY_IDS,
    SQL_SKU_GET_BY_REF,
    SQL_SKU_INSERT,
    SQL_SKU_ITEM_LINKS_BY_SKUS,
    SQL_SKU_LIST_BY_CONCEPTS,
    SQL_SKU_SAFETY_FIELDS_BY_IDS,
    SQL_SKU_SIMILARITY_WARNINGS_FOR_SKUS,
    SQL_SKU_UPDATE_METADATA,
)

_EU14_BY_VALUE: dict[str, Eu14Allergen] = {e.value: e for e in Eu14Allergen}
_ALLERGEN_LEVEL_BY_VALUE: dict[str, AllergenLevel] = {e.value: e for e in AllergenLevel}
_ALLERGEN_SOURCE_BY_VALUE: dict[str, AllergenSource] = {e.value: e for e in AllergenSource}
_CLAIM_STATUS_BY_VALUE: dict[str, ClaimStatus] = {e.value: e for e in ClaimStatus}
_TRUST_BASIS_BY_VALUE: dict[str, TrustBasis] = {e.value: e for e in TrustBasis}
_TRUST_SCOPE_BY_VALUE: dict[str, TrustScope] = {e.value: e for e in TrustScope}
_DEPT_BY_VALUE: dict[str, Dept] = {e.value: e for e in Dept}


@dataclass(frozen=True, slots=True)
class StoredSku:
    sku_id: SkuId
    store_key: StoreKey
    ref: str
    name: str
    concept_key: str
    brand: str | None
    gtin: str | None
    gtin_restricted: bool
    dept: Dept
    storage: Storage
    quantity: Quantity | None
    image_url: str | None
    store_category_key: str | None = None
    item_id: ItemId | None = None


@dataclass(frozen=True, slots=True)
class StoredProposal:
    proposal_id: int
    household_id: HouseholdId
    store_key: StoreKey
    cycle_id: str
    cycle_anchor_on: date
    horizon_days: int
    total_minor: int
    delivery_fee_minor: int
    currency: str
    item_count: int
    dry_run: bool
    created_at: datetime
    lines: tuple[ProposalLine, ...]


@dataclass(frozen=True, slots=True)
class StoredOrderAmendment:
    external_ref: str
    cycle_id: str
    cycle_anchor_on: date
    baseline: Mapping[str, int]
    extra: Mapping[str, int]
    agent_removed: Mapping[str, int]
    updated_at: datetime


def _row_to_stored_sku(row: tuple[object, ...]) -> StoredSku:
    qty: Quantity | None = None
    if row[15] is not None and row[16] is not None:
        qty = Quantity(
            dimension=Dimension(str(row[15])),
            amount_milli=int(str(row[16])),
            sale_unit=str(row[17] or "stk"),
            pack_count=int(str(row[18])) if row[18] is not None else 1,
        )
    return StoredSku(
        sku_id=SkuId(int(str(row[0]))),
        store_key=StoreKey(str(row[1])),
        ref=str(row[2]),
        name=str(row[3]),
        concept_key=str(row[4]),
        brand=str(row[5]) if row[5] is not None else None,
        gtin=str(row[6]) if row[6] is not None else None,
        gtin_restricted=bool(int(str(row[7]))),
        dept=Dept(str(row[8])),
        storage=Storage(str(row[9])),
        quantity=qty,
        image_url=str(row[19]) if row[19] is not None else None,
        store_category_key=str(row[11]) if row[11] is not None else None,
    )


def get_strong_item_ids_for_skus(db: Database, sku_ids: Sequence[SkuId]) -> dict[SkuId, ItemId]:
    """Bulk-fetch strong item_id links (human/gtin/lineage) for sku_ids in one query."""
    unique_ids = sorted({int(sid) for sid in sku_ids})
    if not unique_ids:
        return {}
    rows = db.connection.execute(SQL_SKU_ITEM_LINKS_BY_SKUS, (json.dumps(unique_ids),)).fetchall()
    out: dict[SkuId, ItemId] = {}
    for row in rows:
        sid = SkuId(int(row[0]))
        if sid not in out:
            out[sid] = ItemId(int(row[1]))
    return out


def get_skus_by_concepts(
    db: Database, store_key: StoreKey, concept_keys: Sequence[str]
) -> dict[str, list[StoredSku]]:
    """Bulk-fetch StoredSku rows matching exact concept_keys for one store."""
    unique_keys = sorted({k.strip().lower() for k in concept_keys if k and k.strip()})
    if not unique_keys:
        return {}
    rows = db.connection.execute(
        SQL_SKU_LIST_BY_CONCEPTS, (str(store_key), json.dumps(unique_keys))
    ).fetchall()
    out: dict[str, list[StoredSku]] = {}
    for row in rows:
        sku = _row_to_stored_sku(tuple(row))
        out.setdefault(sku.concept_key, []).append(sku)
    return out


def get_sku_by_id(db: Database, sku_id: SkuId) -> StoredSku | None:
    row = db.connection.execute(SQL_SKU_GET_BY_ID, (int(sku_id),)).fetchone()
    return _row_to_stored_sku(tuple(row)) if row is not None else None


def get_skus_by_ids(db: Database, sku_ids: Sequence[SkuId]) -> dict[SkuId, StoredSku]:
    """Bulk-fetch StoredSku rows for a sequence of sku_ids in a single indexed SQL query."""
    unique_ids = sorted({int(sid) for sid in sku_ids})
    if not unique_ids:
        return {}
    rows = db.connection.execute(SQL_SKU_GET_BY_IDS, (json.dumps(unique_ids),)).fetchall()
    out: dict[SkuId, StoredSku] = {}
    for row in rows:
        sku = _row_to_stored_sku(tuple(row))
        out[sku.sku_id] = sku
    return out


def get_latest_offers_for_skus(
    db: Database,
    sku_ids: Sequence[SkuId],
    *,
    as_of_iso: str,
    location_ref: str = "",
) -> dict[SkuId, tuple[date, int | None, str, bool | None]]:
    """Bulk-fetch latest offer_observation (observed_on, amount_minor, currency, available)."""
    unique_ids = sorted({int(sid) for sid in sku_ids})
    if not unique_ids:
        return {}
    rows = db.connection.execute(
        SQL_OFFER_OBSERVATION_LATEST_FOR_SKUS,
        (json.dumps(unique_ids), location_ref, as_of_iso),
    ).fetchall()
    return {
        SkuId(int(r[0])): (
            date.fromisoformat(str(r[1])),
            int(r[3]) if r[3] is not None else None,
            str(r[4]),
            bool(int(r[5])) if r[5] is not None else None,
        )
        for r in rows
    }


def get_sku_by_ref(db: Database, store_key: StoreKey, ref: str) -> StoredSku | None:
    row = db.connection.execute(SQL_SKU_GET_BY_REF, (str(store_key), ref)).fetchone()
    return _row_to_stored_sku(tuple(row)) if row is not None else None


def _make_concept_key(name: str, *, brand: str | None = None) -> str:
    tokens = [tok for tok in name.strip().casefold().split() if tok]
    if brand:
        brand_fold = brand.strip().casefold()
        tokens = [tok for tok in tokens if tok != brand_fold]
    return " ".join(tokens)


def upsert_sku_record(
    db: Database,
    *,
    store_key: StoreKey,
    ref: str,
    name: str,
    brand: str | None,
    gtin: str | None,
    gtin_restricted: bool,
    mapping: CategoryMapping,
    generic_name: str | None,
    is_organic: bool,
    quantity: Quantity | None,
    image_url: str | None,
    on: date,
    now: datetime,
) -> StoredSku:
    """Insert or update a SKU row and return its StoredSku."""
    concept = _make_concept_key(name, brand=brand) or ref.lower()
    on_iso = on.isoformat()
    now_iso = format_utc(now)
    existing = get_sku_by_ref(db, store_key, ref)
    with db.transaction() as conn:
        if existing is None:
            conn.execute(
                SQL_SKU_INSERT,
                (
                    str(store_key),
                    ref,
                    name,
                    concept,
                    brand,
                    gtin,
                    1 if (gtin is not None and gtin_restricted) else 0,
                    mapping.dept.value,
                    mapping.storage.value,
                    mapping.storage_confidence,
                    mapping.primary_leaf_key,
                    mapping.primary_leaf_label,
                    generic_name,
                    1 if is_organic else 0,
                    quantity.dimension.value if quantity is not None else None,
                    quantity.amount_milli if quantity is not None else None,
                    quantity.sale_unit if quantity is not None else None,
                    quantity.pack_count if quantity is not None else 1,
                    image_url,
                    on_iso,
                    on_iso,
                    now_iso,
                    None,
                    None,
                ),
            )
        else:
            conn.execute(
                SQL_SKU_UPDATE_METADATA,
                (
                    name,
                    concept,
                    brand,
                    gtin,
                    gtin,
                    1 if (gtin is not None and gtin_restricted) else 0,
                    mapping.dept.value,
                    mapping.storage.value,
                    mapping.storage_confidence,
                    mapping.primary_leaf_key,
                    mapping.primary_leaf_label,
                    generic_name,
                    1 if is_organic else 0,
                    quantity.dimension.value if quantity is not None else None,
                    quantity.amount_milli if quantity is not None else None,
                    quantity.sale_unit if quantity is not None else None,
                    quantity.pack_count if quantity is not None else None,
                    image_url,
                    on_iso,
                    now_iso,
                    int(existing.sku_id),
                ),
            )
    loaded = get_sku_by_ref(db, store_key, ref)
    if loaded is None:
        raise RuntimeError(f"Failed to reload SKU ({store_key}, {ref})")
    return loaded


def _serialize_apply_result(result: ApplyCartResult) -> str:
    payload: dict[str, object] = {
        "status": result.status,
        "applied_deltas": [
            {
                "sku_id": int(d.sku_id),
                "store_ref": d.store_ref,
                "group_ref": d.group_ref,
                "expected_live_milli": d.expected_live_milli,
                "before_quantity_milli": d.before_quantity_milli,
                "after_quantity_milli": d.after_quantity_milli,
                "delta_milli": d.delta_milli,
            }
            for d in result.applied_deltas
        ],
        "projected_total": (
            {
                "amount_minor": result.projected_total.amount_minor,
                "currency": result.projected_total.currency,
            }
            if result.projected_total is not None
            else None
        ),
        "human_lines_preserved": [
            {
                "sku_id": int(h.sku_id),
                "reason_code": h.reason.code,
                "human_quantity_milli": h.human_quantity_milli,
            }
            for h in result.human_lines_preserved
        ],
        "blockers": [
            {
                "code": b.code,
                "reason_code": b.reason.code,
                "sku_id": int(b.sku_id) if b.sku_id is not None else None,
            }
            for b in result.blockers
        ],
        "baseline_updated": result.baseline_updated,
        "write_id": result.write_id,
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _deserialize_apply_result(raw_json: str) -> ApplyCartResult:
    raw = json.loads(raw_json)
    deltas = tuple(
        AppliedCartDelta(
            sku_id=SkuId(int(d["sku_id"])),
            store_ref=str(d["store_ref"]),
            group_ref=str(d["group_ref"]),
            expected_live_milli=int(d["expected_live_milli"]),
            before_quantity_milli=int(d["before_quantity_milli"]),
            after_quantity_milli=int(d["after_quantity_milli"]),
            delta_milli=int(d["delta_milli"]),
        )
        for d in raw.get("applied_deltas", [])
    )
    pt = raw.get("projected_total")
    projected_total = (
        Money(int(pt["amount_minor"]), str(pt["currency"])) if isinstance(pt, dict) else None
    )
    preserved = tuple(
        PreservedHumanLine(
            sku_id=SkuId(int(h["sku_id"])),
            reason=Reason(
                code=str(h["reason_code"]),
                params={"quantity": int(h["human_quantity_milli"])},
            ),
            human_quantity_milli=int(h["human_quantity_milli"]),
        )
        for h in raw.get("human_lines_preserved", [])
    )
    blockers = tuple(
        CartBlocker(
            code=str(b["code"]),
            reason=Reason(code=str(b["reason_code"]), params={}),
            sku_id=SkuId(int(b["sku_id"])) if b.get("sku_id") is not None else None,
        )
        for b in raw.get("blockers", [])
    )
    return ApplyCartResult(
        status=cast(ApplyCartStatus, str(raw["status"])),
        applied_deltas=deltas,
        projected_total=projected_total,
        human_lines_preserved=preserved,
        blockers=blockers,
        baseline_updated=bool(raw.get("baseline_updated", False)),
        write_id=str(raw["write_id"]) if raw.get("write_id") is not None else None,
    )


@dataclass(frozen=True, slots=True)
class _CartOrder:
    purchase_id: int
    status: str
    delivery_on: date | None
    # Holds only a few of the cart's lines: the cart was thinned out first, or is still there.
    is_small: bool = False


def _holds_most_of(cart: set[int], bought: set[int]) -> bool:
    if not bought:
        return True
    shared = len(cart & bought)
    return 2 * shared >= len(cart) or (len(bought) >= 3 and 2 * shared >= len(bought))


def _ownership_to_json(ownership: Mapping[tuple[SkuId, str], int]) -> str:
    return json.dumps(
        {f"{int(sku_id)}:{group_ref}": int(qty) for (sku_id, group_ref), qty in ownership.items()},
        ensure_ascii=False,
        sort_keys=True,
    )


def _deltas_to_json(deltas: Sequence[AppliedCartDelta]) -> str:
    return json.dumps(
        [
            {
                "sku_id": int(d.sku_id),
                "store_ref": d.store_ref,
                "group_ref": d.group_ref,
                "expected_live_milli": d.expected_live_milli,
                "before_quantity_milli": d.before_quantity_milli,
                "after_quantity_milli": d.after_quantity_milli,
                "delta_milli": d.delta_milli,
            }
            for d in deltas
        ],
        ensure_ascii=False,
        sort_keys=True,
    )


def _deltas_from_json(raw_json: str | None) -> tuple[AppliedCartDelta, ...]:
    if not raw_json:
        return ()
    rows = json.loads(raw_json)
    if not isinstance(rows, list):
        return ()
    return tuple(
        AppliedCartDelta(
            sku_id=SkuId(int(d["sku_id"])),
            store_ref=str(d["store_ref"]),
            group_ref=str(d["group_ref"]),
            expected_live_milli=int(d["expected_live_milli"]),
            before_quantity_milli=int(d["before_quantity_milli"]),
            after_quantity_milli=int(d["after_quantity_milli"]),
            delta_milli=int(d["delta_milli"]),
        )
        for d in rows
    )


def evaluate_skus_hard_rules(
    db: Database,
    household_id: HouseholdId,
    sku_ids: Sequence[SkuId],
    at: datetime,
    *,
    prefetched_skus: Mapping[SkuId, StoredSku] | None = None,
    persist_revocations: bool = True,
    profiles_out: dict[SkuId, SkuSafetyProfile] | None = None,
) -> dict[SkuId, tuple[AllergenVerdict, Reason | None]]:
    """Evaluate active hard rules (EU-14 + non-EU-14) for SKUs in bulk."""
    unique_sids = tuple(dict.fromkeys(sku_ids))
    if not unique_sids:
        return {}

    rule_rows = db.connection.execute(
        SQL_HOUSEHOLD_RULES_LIST_ACTIVE, (str(household_id),)
    ).fetchall()
    hard_rules: list[AllergenRuleSpec] = []
    for r in rule_rows:
        kind = str(r[3])
        severity = str(r[7])
        match_on = str(r[5])
        if kind != "exclude" or severity != "hard":
            continue
        if match_on not in ("eu14", "name", "concept", "dept"):
            continue
        hard_rules.append(
            AllergenRuleSpec(
                rule_id=str(r[2]),
                pattern=str(r[4]),
                match_on=cast(Literal["eu14", "name", "concept", "dept"], match_on),
                eu14_code=_EU14_BY_VALUE[str(r[6])] if r[6] is not None else None,
                allow_may_contain=bool(int(r[8])),
            )
        )

    if not hard_rules:
        return dict.fromkeys(unique_sids, (AllergenVerdict.ALLOW, None))

    ids_json = json.dumps(sorted(int(sid) for sid in unique_sids))
    hard_eu14_codes = frozenset(
        rule.eu14_code
        for rule in hard_rules
        if rule.match_on == "eu14" and rule.eu14_code is not None
    )

    trust_rows = db.connection.execute(
        SQL_HOUSEHOLD_TRUSTED_SKU_LIST_FOR_SKUS, (str(household_id), ids_json)
    ).fetchall()
    grants_by_sku: dict[SkuId, list[TrustedSkuGrant]] = {}
    for tr in trust_rows:
        sid = SkuId(int(tr[1]))
        grants_by_sku.setdefault(sid, []).append(
            TrustedSkuGrant(
                sku_id=sid,
                eu14_code=_EU14_BY_VALUE[str(tr[2])],
                basis=_TRUST_BASIS_BY_VALUE[str(tr[3])],
                trust_scope=_TRUST_SCOPE_BY_VALUE[str(tr[4])],
                gtin_at_grant=str(tr[5]) if tr[5] is not None else None,
                granted_at=parse_utc(str(tr[6])),
                revoked_at=parse_utc(str(tr[7])) if tr[7] is not None else None,
            )
        )

    # Fetch only the 5 safety columns (or reuse prefetched_skus to avoid a duplicate DB hit).
    sku_fields: dict[SkuId, tuple[str, str, Dept, str | None]] = {}
    if prefetched_skus is not None:
        missing_sids: list[int] = []
        for sid in unique_sids:
            pre = prefetched_skus.get(sid)
            if pre is not None:
                sku_fields[sid] = (pre.name, pre.concept_key, pre.dept, pre.gtin)
            else:
                missing_sids.append(int(sid))
        if missing_sids:
            for sr_sku in db.connection.execute(
                SQL_SKU_SAFETY_FIELDS_BY_IDS, (json.dumps(sorted(missing_sids)),)
            ).fetchall():
                sku_fields[SkuId(int(sr_sku[0]))] = (
                    str(sr_sku[1]),
                    str(sr_sku[2]),
                    _DEPT_BY_VALUE[str(sr_sku[3])],
                    str(sr_sku[4]) if sr_sku[4] is not None else None,
                )
    else:
        for sr_sku in db.connection.execute(SQL_SKU_SAFETY_FIELDS_BY_IDS, (ids_json,)).fetchall():
            sku_fields[SkuId(int(sr_sku[0]))] = (
                str(sr_sku[1]),
                str(sr_sku[2]),
                _DEPT_BY_VALUE[str(sr_sku[3])],
                str(sr_sku[4]) if sr_sku[4] is not None else None,
            )

    shared_by_sku: dict[SkuId, list[SkuAllergen]] = {}
    if hard_eu14_codes:
        for sr in db.connection.execute(SQL_SKU_ALLERGEN_LIST_FOR_SKUS, (ids_json,)).fetchall():
            code = _EU14_BY_VALUE[str(sr[1])]
            if code not in hard_eu14_codes:
                continue
            sid = SkuId(int(sr[0]))
            shared_by_sku.setdefault(sid, []).append(
                SkuAllergen(
                    sku_id=sid,
                    eu14_code=code,
                    level=_ALLERGEN_LEVEL_BY_VALUE[str(sr[2])],
                    source=_ALLERGEN_SOURCE_BY_VALUE[str(sr[3])],
                    claim_status=_CLAIM_STATUS_BY_VALUE[str(sr[4])],
                    gtin_at_observation=str(sr[5]) if sr[5] is not None else None,
                    observed_at=parse_utc(str(sr[6])),
                )
            )

    hh_by_sku: dict[SkuId, list[HouseholdSkuAllergen]] = {}
    if hard_eu14_codes:
        for hr in db.connection.execute(
            SQL_HOUSEHOLD_SKU_ALLERGEN_LIST_FOR_SKUS, (str(household_id), ids_json)
        ).fetchall():
            code = _EU14_BY_VALUE[str(hr[3])]
            if code not in hard_eu14_codes:
                continue
            sid = SkuId(int(hr[2]))
            hh_by_sku.setdefault(sid, []).append(
                HouseholdSkuAllergen(
                    sku_id=sid,
                    eu14_code=code,
                    level=_ALLERGEN_LEVEL_BY_VALUE[str(hr[4])],
                    claim_status=_CLAIM_STATUS_BY_VALUE[str(hr[5])],
                    gtin_at_observation=str(hr[6]) if hr[6] is not None else None,
                    evidence_revision=str(hr[7]) if hr[7] is not None else None,
                    confirmed_via=cast(Literal["local_cli", "confirmed_code"], str(hr[8])),
                    observed_at=parse_utc(str(hr[9])),
                )
            )

    # Tighten via similarity_prior warnings (never clears allergens) in one indexed query.
    sim_warnings_by_sku: dict[SkuId, set[Eu14Allergen]] = {}
    if hard_eu14_codes:
        for sw in db.connection.execute(
            SQL_SKU_SIMILARITY_WARNINGS_FOR_SKUS, (ids_json, ids_json)
        ).fetchall():
            code = _EU14_BY_VALUE[str(sw[1])]
            if code in hard_eu14_codes:
                sim_warnings_by_sku.setdefault(SkuId(int(sw[0])), set()).add(code)

    verdicts: dict[SkuId, tuple[AllergenVerdict, Reason | None]] = {}
    pending_revocations: list[tuple[SkuId, Eu14Allergen, str]] = []

    for sku_id in unique_sids:
        fields = sku_fields.get(sku_id)
        if fields is None:
            verdicts[sku_id] = (
                AllergenVerdict.ASK,
                Reason(code="cart_sync.allergen_blocked", params={}),
            )
            continue

        sku_name, sku_concept, sku_dept, sku_gtin = fields
        shared_claims = list(shared_by_sku.get(sku_id, ()))
        # Always include fresh deterministic lexicon scan (never certifies FREE).
        if hard_eu14_codes:
            shared_claims.extend(
                scan_lexicon_allergens(sku_id, sku_name, at, codes=hard_eu14_codes)
            )

        profile = SkuSafetyProfile(
            sku_id=sku_id,
            name=sku_name,
            concept_key=sku_concept,
            dept=sku_dept,
            gtin=sku_gtin,
            shared_claims=tuple(shared_claims),
            household_claims=tuple(hh_by_sku.get(sku_id, ())),
            trust_grants=tuple(grants_by_sku.get(sku_id, ())),
            similarity_warnings=frozenset(sim_warnings_by_sku.get(sku_id, ())),
        )
        if profiles_out is not None:
            profiles_out[sku_id] = profile
        ev = evaluate_hard_rules(profile, hard_rules)
        verdicts[sku_id] = (ev.verdict, ev.reason)
        pending_revocations.extend(
            (rev.sku_id, rev.eu14_code, rev.reason) for rev in ev.revocations
        )

    if persist_revocations and pending_revocations and db.mode == "rw":
        now_iso = format_utc(at)
        with db.transaction() as conn:
            for r_sku, r_code, r_reason in pending_revocations:
                conn.execute(
                    SQL_HOUSEHOLD_TRUSTED_SKU_REVOKE,
                    (now_iso, r_reason, str(household_id), int(r_sku), r_code.value),
                )

    return verdicts


class SqliteCartSyncStore:
    """SQLite implementation of CartSyncStorePort (Spec 03 §7.1-§7.2, Spec 04 §0.2)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def lookup_idempotency(
        self, household_id: HouseholdId, key: str, args_sha256: str | None
    ) -> ApplyCartResult | None:
        raw = lookup_mcp_idempotency(
            self._db,
            household_id=household_id,
            scope="cart_sync",
            tool="apply_cart",
            idempotency_key=key,
            args_sha256=args_sha256 or "",
        )
        return _deserialize_apply_result(raw) if raw is not None else None

    def record_idempotency(
        self,
        household_id: HouseholdId,
        key: str,
        args_sha256: str | None,
        result: ApplyCartResult,
        *,
        now: datetime | None = None,
    ) -> None:
        # Note: CartSyncStorePort.record_idempotency has 4 positional args; we fetch latest
        # timestamp from write ledger or epoch-safe ISO string if now not supplied.
        stamp = format_utc(now) if now is not None else "1970-01-01T00:00:00Z"
        if now is None and result.write_id:
            row = self._db.connection.execute(
                SQL_CART_WRITE_LEDGER_GET, (result.write_id,)
            ).fetchone()
            if row is not None and row[14] is not None:
                stamp = str(row[14])
        store_mcp_idempotency(
            self._db,
            household_id=household_id,
            scope="cart_sync",
            tool="apply_cart",
            idempotency_key=key,
            args_sha256=args_sha256 or "",
            result_json=_serialize_apply_result(result),
            created_at=parse_utc(stamp),
        )

    def read_standing_baseline(
        self, household_id: HouseholdId, store_key: StoreKey, cycle_id: str
    ) -> Mapping[tuple[SkuId, str], int]:
        rows = self._db.connection.execute(
            SQL_CART_BASELINE_LIST, (str(household_id), str(store_key), cycle_id)
        ).fetchall()
        if not rows:
            return {}
        if any(
            o.status != "cancelled" for o in self._list_cart_orders(household_id, store_key, rows)
        ):
            return {}
        return {(SkuId(int(r[0])), str(r[1])): int(r[2]) for r in rows if int(r[2]) > 0}

    def read_human_edits(
        self, household_id: HouseholdId, store_key: StoreKey, cycle_id: str
    ) -> Mapping[SkuId, tuple[str, int | None, int | None]]:
        rows = self._db.connection.execute(
            SQL_HUMAN_CART_EDITS_LIST, (str(household_id), str(store_key), cycle_id)
        ).fetchall()
        return {
            SkuId(int(r[0])): (
                str(r[2]),
                int(r[3]) if r[3] is not None else None,
                int(r[4]) if r[4] is not None else None,
            )
            for r in rows
        }

    def read_desk_edits(
        self, household_id: HouseholdId, store_key: StoreKey, cycle_id: str
    ) -> dict[SkuId, int]:
        """Absolute amounts the household asked for in conversation this cycle."""
        rows = self._db.connection.execute(
            SQL_HUMAN_CART_EDITS_LIST, (str(household_id), str(store_key), cycle_id)
        ).fetchall()
        return {
            SkuId(int(r[0])): int(r[4]) for r in rows if str(r[6]) == "desk" and r[4] is not None
        }

    def clear_human_edit(
        self, household_id: HouseholdId, store_key: StoreKey, cycle_id: str, sku_id: SkuId
    ) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                SQL_HUMAN_CART_EDITS_DELETE_SKU,
                (str(household_id), str(store_key), cycle_id, int(sku_id)),
            )

    def record_desk_edit(
        self,
        household_id: HouseholdId,
        store_key: StoreKey,
        cycle_id: str,
        sku_id: SkuId,
        quantity_milli: int,
        at: datetime,
    ) -> None:
        sku = get_sku_by_id(self._db, sku_id)
        self.clear_human_edit(household_id, store_key, cycle_id, sku_id)
        with self._db.transaction() as conn:
            conn.execute(
                SQL_HUMAN_CART_EDITS_UPSERT,
                (
                    str(household_id),
                    str(store_key),
                    cycle_id,
                    None,
                    int(sku_id),
                    sku.name if sku is not None else None,
                    "removed" if quantity_milli == 0 else "added",
                    None,
                    quantity_milli,
                    "desk",
                    format_utc(at),
                ),
            )

    def retire_ordered_cart(
        self,
        household_id: HouseholdId,
        store_key: StoreKey,
        cycle_id: str,
        *,
        on: date,
        weekly_ids: Set[int],
    ) -> bool:
        """Forget a cart that was ordered and delivered, so the same cycle can shop again.

        A few things that were ordered on their own (not in `weekly_ids`) need not arrive first.
        """
        scope = (str(household_id), str(store_key), cycle_id)
        rows = self._db.connection.execute(SQL_CART_BASELINE_LIST, scope).fetchall()
        if not rows:
            return False
        orders = [
            o
            for o in self._list_cart_orders(household_id, store_key, rows)
            if o.status != "cancelled"
        ]
        if not orders or any(
            o.status in ("placed", "amendable")
            and (o.delivery_on is None or o.delivery_on > on)
            and o.purchase_id in weekly_ids
            for o in orders
        ):
            return False
        with self._db.transaction() as conn:
            conn.execute(SQL_CART_BASELINE_DELETE_CYCLE, scope)
            conn.execute(SQL_HUMAN_CART_EDITS_DELETE_CYCLE, scope)
        return True

    def is_composed(self, household_id: HouseholdId, store_key: StoreKey, cycle_id: str) -> bool:
        """Has a whole cart been written for this cycle, rather than single items?"""
        row = self._db.connection.execute(
            SQL_CART_WRITE_LEDGER_HAS_COMPOSED, (str(household_id), str(store_key), cycle_id)
        ).fetchone()
        return row is not None

    def is_incomplete(self, household_id: HouseholdId, store_key: StoreKey, cycle_id: str) -> bool:
        """Did the last attempt to fill this cycle's cart stop halfway?"""
        row = self._db.connection.execute(
            SQL_CART_WRITE_LEDGER_LATEST_COMPOSED_STATUS,
            (str(household_id), str(store_key), cycle_id),
        ).fetchone()
        return row is not None and str(row[0]) in (
            "partial_failure",
            "aborted",
            "intent",
            "in_flight",
        )

    def has_cancelled_order(
        self, household_id: HouseholdId, store_key: StoreKey, cycle_id: str
    ) -> bool:
        """Was this cycle's cart ordered and the order then cancelled, with no other order since?"""
        scope = (str(household_id), str(store_key))
        rows = self._db.connection.execute(SQL_CART_BASELINE_LIST, (*scope, cycle_id)).fetchall()
        if not rows:
            return False
        orders = self._list_cart_orders(household_id, store_key, rows)
        return bool(orders) and all(o.status == "cancelled" for o in orders)

    def is_ordered(self, household_id: HouseholdId, store_key: StoreKey, cycle_id: str) -> bool:
        """Has the household paid for the cart written for this cycle?"""
        rows = self._db.connection.execute(
            SQL_CART_BASELINE_LIST, (str(household_id), str(store_key), cycle_id)
        ).fetchall()
        return bool(rows) and any(
            o.status != "cancelled" for o in self._list_cart_orders(household_id, store_key, rows)
        )

    def _list_cart_orders(
        self, household_id: HouseholdId, store_key: StoreKey, baseline_rows: Sequence[Sequence[Any]]
    ) -> list[_CartOrder]:
        """Orders placed after a cart was written that took that cart with them.

        Something small ordered on the side leaves the cart alone. An order whose lines have not
        been read yet gets the benefit of the doubt.
        """
        written_at = format_utc(
            min(parse_utc(str(r[6])) for r in baseline_rows).replace(second=0, microsecond=0)
        )
        orders = self._db.connection.execute(
            SQL_PURCHASE_EVENT_ORDERS_AFTER, (str(household_id), str(store_key), written_at)
        ).fetchall()
        if not orders:
            return []
        bought: dict[int, set[int]] = {int(o[0]): set() for o in orders}
        for line in self._db.connection.execute(
            SQL_PURCHASE_LINES_FOR_PURCHASES, (json.dumps(sorted(bought)),)
        ).fetchall():
            bought[int(line[0])].add(int(line[1]))
        cart_orders: list[_CartOrder] = []
        for purchase_id, status, day, ordered_at in orders:
            lines = bought[int(purchase_id)]
            # What was asked for after paying belongs to the next cart.
            cart = {
                int(r[0])
                for r in baseline_rows
                if int(r[2]) > 0 and parse_utc(str(r[6])) <= order_time(str(ordered_at))
            }
            if _holds_most_of(cart, lines):
                cart_orders.append(
                    _CartOrder(
                        int(purchase_id),
                        str(status),
                        date.fromisoformat(str(day)) if day is not None else None,
                        is_small=bool(lines) and 2 * len(cart & lines) < len(cart),
                    )
                )
        return cart_orders

    def has_side_order(self, household_id: HouseholdId, store_key: StoreKey, cycle_id: str) -> bool:
        """Do only orders that hold a few of the cart's lines say that the cart was ordered?"""
        rows = self._db.connection.execute(
            SQL_CART_BASELINE_LIST, (str(household_id), str(store_key), cycle_id)
        ).fetchall()
        orders = self._list_cart_orders(household_id, store_key, rows) if rows else []
        return bool(orders) and all(o.is_small for o in orders)

    def confirm_standing_cart(
        self,
        household_id: HouseholdId,
        store_key: StoreKey,
        cycle_id: str,
        present: Set[tuple[SkuId, str]],
        at: datetime,
    ) -> bool:
        """Orders until now did not take this cart, if most of it is still in the store."""
        scope = (str(household_id), str(store_key), cycle_id)
        rows = self._db.connection.execute(SQL_CART_BASELINE_LIST, scope).fetchall()
        owned = {(SkuId(int(r[0])), str(r[1])) for r in rows if int(r[2]) > 0}
        if 2 * len(owned & present) < len(owned):
            return False
        with self._db.transaction() as conn:
            conn.execute(SQL_CART_BASELINE_TOUCH_CYCLE, (format_utc(at), *scope))
        return True

    def adopt_interrupted_write(
        self, household_id: HouseholdId, store_key: StoreKey, cycle_id: str, live: LiveCartState
    ) -> bool:
        """Own what an interrupted write did put in the cart, or it passes for a household edit."""
        scope = (str(household_id), str(store_key), cycle_id)
        row = self._db.connection.execute(SQL_CART_WRITE_LEDGER_INTERRUPTED, scope).fetchone()
        if row is None:
            return False
        before = _ownership_from_json(str(row[1]))
        target = _ownership_from_json(str(row[2]))
        in_cart = {(ln.sku_id, ln.group_ref): ln.quantity_milli for ln in live.lines}
        landed = {
            key: target.get(key, 0)
            for key in before.keys() | target.keys()
            if before.get(key, 0) != target.get(key, 0)
            and in_cart.get(key, 0) == target.get(key, 0)
        }
        written_at = parse_utc(str(row[3]))
        if landed:
            self.set_baseline(
                household_id, store_key, cycle_id, landed, None, written_at, amend_only=True
            )
        status = "partial_failure" if landed else "rolled_back"
        self.finalize_write_ledger(str(row[0]), status, (), written_at)
        return bool(landed)

    def has_interrupted_write(
        self, household_id: HouseholdId, store_key: StoreKey, cycle_id: str
    ) -> bool:
        row = self._db.connection.execute(
            SQL_CART_WRITE_LEDGER_INTERRUPTED, (str(household_id), str(store_key), cycle_id)
        ).fetchone()
        return row is not None

    def drop_baseline(self, household_id: HouseholdId, store_key: StoreKey, cycle_id: str) -> None:
        """Forget what the agent wrote for a cycle, keeping what the household changed."""
        with self._db.transaction() as conn:
            conn.execute(
                SQL_CART_BASELINE_DELETE_CYCLE, (str(household_id), str(store_key), cycle_id)
            )

    def previous_unordered_cycle(
        self, household_id: HouseholdId, store_key: StoreKey, cycle_id: str
    ) -> str | None:
        """The cycle that wrote the standing, unordered cart, when that is not `cycle_id`."""
        scope = (str(household_id), str(store_key), cycle_id)
        if self._db.connection.execute(SQL_CART_BASELINE_LIST, scope).fetchone() is not None:
            return None
        row = self._db.connection.execute(SQL_CART_BASELINE_LATEST_OTHER_CYCLE, scope).fetchone()
        if row is None:
            return None
        previous = str(row[0])
        return previous if self.read_standing_baseline(household_id, store_key, previous) else None

    def move_baseline(
        self, household_id: HouseholdId, store_key: StoreKey, from_cycle: str, to_cycle: str
    ) -> None:
        """Hand an unordered cart, with its human edits, over to a new cycle."""
        scope = (str(household_id), str(store_key))
        rows = self._db.connection.execute(SQL_CART_BASELINE_LIST, (*scope, from_cycle)).fetchall()
        with self._db.transaction() as conn:
            for r in rows:
                conn.execute(SQL_CART_BASELINE_UPSERT, (*scope, to_cycle, *tuple(r)))
            conn.execute(SQL_CART_BASELINE_DELETE_CYCLE, (*scope, from_cycle))
            conn.execute(SQL_HUMAN_CART_EDITS_COPY_CYCLE, (to_cycle, *scope, from_cycle, ""))

    def last_written_cycle(
        self, household_id: HouseholdId, store_key: StoreKey, cycle_id: str
    ) -> str | None:
        """The cycle written before this one, if nothing was written for this one yet."""
        scope = (str(household_id), str(store_key), cycle_id)
        used = self._db.connection.execute(SQL_CART_WRITE_LEDGER_COUNT_CYCLE, scope).fetchone()
        if used is not None and int(used[0]) > 0:
            return None
        row = self._db.connection.execute(
            SQL_CART_WRITE_LEDGER_LATEST_OTHER_CYCLE, scope
        ).fetchone()
        return str(row[0]) if row is not None else None

    def carry_edits(
        self,
        household_id: HouseholdId,
        store_key: StoreKey,
        from_cycle: str,
        to_cycle: str,
        *,
        since: datetime | None,
    ) -> None:
        """Remember what the household changed in the cart since it last paid."""
        since_iso = format_utc(since) if since is not None else ""
        with self._db.transaction() as conn:
            conn.execute(
                SQL_HUMAN_CART_EDITS_COPY_CYCLE,
                (to_cycle, str(household_id), str(store_key), from_cycle, since_iso),
            )

    def record_human_edits(
        self,
        household_id: HouseholdId,
        store_key: StoreKey,
        cycle_id: str,
        edits: Sequence[PreservedHumanLine],
        at: datetime,
    ) -> None:
        if not edits:
            return
        now_iso = format_utc(at)
        standing = self.read_standing_baseline(household_id, store_key, cycle_id)
        standing_by_sku: dict[SkuId, int] = {}
        for (sid, _grp), qty in standing.items():
            standing_by_sku[sid] = standing_by_sku.get(sid, 0) + qty

        with self._db.transaction() as conn:
            for item in edits:
                agent_qty = standing_by_sku.get(item.sku_id)
                human_qty = item.human_quantity_milli
                if human_qty == 0:
                    kind = "removed"
                elif agent_qty is None or agent_qty == 0:
                    kind = "added"
                elif human_qty < agent_qty:
                    kind = "fewer"
                else:
                    kind = "more"
                sku = get_sku_by_id(self._db, item.sku_id)
                conn.execute(
                    SQL_HUMAN_CART_EDITS_UPSERT,
                    (
                        str(household_id),
                        str(store_key),
                        cycle_id,
                        None,
                        int(item.sku_id),
                        sku.name if sku is not None else None,
                        kind,
                        agent_qty,
                        human_qty,
                        "cart",
                        now_iso,
                    ),
                )

    def evaluate_hard_rules(
        self, household_id: HouseholdId, sku_ids: Sequence[SkuId], at: datetime
    ) -> Mapping[SkuId, tuple[AllergenVerdict, Reason | None]]:
        return evaluate_skus_hard_rules(self._db, household_id, sku_ids, at)

    def record_write_intent(
        self,
        write_id: str,
        plan: CartWritePlan,
        snapshot_sha256: str,
        before_ownership: Mapping[tuple[SkuId, str], int],
        target_ownership: Mapping[tuple[SkuId, str], int],
        at: datetime,
    ) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                SQL_CART_WRITE_LEDGER_INSERT,
                (
                    write_id,
                    str(plan.household_id),
                    str(plan.store_key),
                    plan.cycle_id,
                    plan.proposal_id,
                    plan.authority,
                    plan.source,
                    plan.idempotency_key,
                    snapshot_sha256,
                    _ownership_to_json(before_ownership),
                    _ownership_to_json(target_ownership),
                    format_utc(at),
                ),
            )

    def finalize_write_ledger(
        self,
        write_id: str,
        status: str,
        verified_deltas: Sequence[AppliedCartDelta],
        at: datetime,
    ) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                SQL_CART_WRITE_LEDGER_FINALIZE,
                (status, _deltas_to_json(verified_deltas), format_utc(at), write_id),
            )

    def set_baseline(
        self,
        household_id: HouseholdId,
        store_key: StoreKey,
        cycle_id: str,
        absolute_agent_lines: Mapping[tuple[SkuId, str], int],
        proposal_id: int | None,
        written_at: datetime,
        *,
        amend_only: bool,
    ) -> None:
        now_iso = format_utc(written_at)
        with self._db.transaction() as conn:
            if not amend_only:
                conn.execute(
                    SQL_CART_BASELINE_DELETE_CYCLE,
                    (str(household_id), str(store_key), cycle_id),
                )
            for (sku_id, group_ref), qty in sorted(
                absolute_agent_lines.items(), key=lambda kv: (int(kv[0][0]), kv[0][1])
            ):
                if qty <= 0:
                    conn.execute(
                        SQL_CART_BASELINE_DELETE_KEY,
                        (str(household_id), str(store_key), cycle_id, int(sku_id), group_ref),
                    )
                    continue
                conn.execute(
                    SQL_CART_BASELINE_UPSERT,
                    (
                        str(household_id),
                        str(store_key),
                        cycle_id,
                        int(sku_id),
                        group_ref,
                        int(qty),
                        proposal_id,
                        group_ref.split(":", 1)[1] if group_ref.startswith("recipe:") else None,
                        group_ref.split(":", 1)[1] if group_ref.startswith("list:") else None,
                        now_iso,
                    ),
                )

    def store_cart(
        self,
        household_id: HouseholdId,
        store_key: StoreKey,
        cart: LiveCartState,
        at: datetime,
    ) -> None:
        now_iso = format_utc(at)
        on_iso = at.date().isoformat()
        task_key = f"cart:{store_key}"
        existing_row = self._db.connection.execute(
            "SELECT detail_json FROM poll_state WHERE household_id = ? AND task_key = ?",
            (str(household_id), task_key),
        ).fetchone()
        merged: dict[str, object] = {}
        if existing_row is not None:
            try:
                parsed = json.loads(str(existing_row[0]))
                if isinstance(parsed, dict):
                    merged.update(parsed)
            except ValueError:
                pass
        merged.update(
            {
                "fetched_at": now_iso,
                "cart_sha256": cart.snapshot_sha256,
                "currency": cart.currency,
                "delivery_fee_minor": cart.delivery_fee_minor,
                "line_count": len(cart.lines),
                "lines": [
                    {
                        "sku_id": int(ln.sku_id),
                        "store_ref": ln.store_ref,
                        "group_ref": ln.group_ref,
                        "quantity_milli": ln.quantity_milli,
                        "unit_price_minor": ln.unit_price_minor,
                        "available": ln.available,
                    }
                    for ln in cart.lines
                ],
            }
        )
        with self._db.transaction() as conn:
            conn.execute(
                SQL_POLL_STATE_UPSERT,
                (
                    str(household_id),
                    task_key,
                    1,
                    now_iso,
                    now_iso,
                    None,
                    None,
                    json.dumps(merged, ensure_ascii=False, sort_keys=True),
                ),
            )
            for ln in cart.lines:
                if ln.unit_price_minor is None and ln.available is None:
                    continue
                conn.execute(
                    SQL_OFFER_OBSERVATION_UPSERT,
                    (
                        int(ln.sku_id),
                        "",
                        on_iso,
                        "catalogue",
                        ln.unit_price_minor,
                        ln.currency,
                        0,
                        None if ln.available is None else (1 if ln.available else 0),
                        now_iso,
                        now_iso,
                    ),
                )

    def acknowledge(
        self, household_id: HouseholdId, store_key: StoreKey, cycle_id: str, at: datetime
    ) -> None:
        del at
        with self._db.transaction() as conn:
            conn.execute(
                SQL_HUMAN_CART_EDITS_ACK_CYCLE,
                (str(household_id), str(store_key), cycle_id),
            )


def save_cart_proposal(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    cycle_id: str,
    cycle_anchor_on: date,
    horizon_days: int,
    proposal: CartProposal,
    dry_run: bool,
    now: datetime,
) -> StoredProposal:
    """Persist a composed CartProposal and its normalized proposal_lines."""
    now_iso = format_utc(now)
    with db.transaction() as conn:
        cur = conn.execute(
            SQL_CART_PROPOSAL_INSERT,
            (
                str(household_id),
                str(store_key),
                cycle_id,
                cycle_anchor_on.isoformat(),
                max(1, horizon_days),
                proposal.total_minor,
                proposal.delivery_fee_minor,
                proposal.currency,
                len(proposal.lines),
                1 if dry_run else 0,
                now_iso,
            ),
        )
        proposal_id = int(cur.lastrowid or 0)
        for line in proposal.lines:
            conn.execute(
                SQL_PROPOSAL_LINE_INSERT,
                (
                    proposal_id,
                    int(line.sku_id),
                    line.name_snapshot,
                    line.quantity_milli,
                    line.layer,
                    line.source,
                    line.reason.code,
                    json.dumps(
                        dict(line.reason.params), ensure_ascii=False, sort_keys=True, default=str
                    ),
                    line.unit_price_minor,
                    line.currency,
                    1 if line.locked else 0,
                    line.confidence,
                    line.score,
                ),
            )
    loaded = get_cart_proposal(db, household_id, proposal_id)
    if loaded is None:
        raise RuntimeError(f"Failed to reload proposal {proposal_id}")
    return loaded


def _load_proposal_lines(db: Database, proposal_id: int) -> tuple[ProposalLine, ...]:
    rows = db.connection.execute(SQL_PROPOSAL_LINE_LIST, (proposal_id,)).fetchall()
    out: list[ProposalLine] = []
    for r in rows:
        sid = SkuId(int(r[1]))
        sku = get_sku_by_id(db, sid)
        code = str(r[6]) if r[6] is not None else "consumption.staple_due"
        raw_params = json.loads(str(r[7])) if r[7] else {}
        out.append(
            ProposalLine(
                sku_id=sid,
                store_ref=sku.ref if sku is not None else "",
                name_snapshot=str(r[2]),
                quantity_milli=int(r[3]),
                layer=cast(ProposalLayer, str(r[4])),
                source=str(r[5]),
                reason=Reason(code=code, params=raw_params if isinstance(raw_params, dict) else {}),
                unit_price_minor=int(r[8]) if r[8] is not None else None,
                currency=str(r[9]),
                locked=bool(int(r[10])),
                confidence=float(r[11]) if r[11] is not None else 0.5,
                score=float(r[12]) if r[12] is not None else 0.0,
            )
        )
    return tuple(out)


def _row_to_stored_proposal(db: Database, row: tuple[object, ...]) -> StoredProposal:
    proposal_id = int(str(row[0]))
    return StoredProposal(
        proposal_id=proposal_id,
        household_id=HouseholdId(str(row[1])),
        store_key=StoreKey(str(row[2])),
        cycle_id=str(row[3]),
        cycle_anchor_on=date.fromisoformat(str(row[4])),
        horizon_days=int(str(row[5])),
        total_minor=int(str(row[6])),
        delivery_fee_minor=int(str(row[7])),
        currency=str(row[8]),
        item_count=int(str(row[9])),
        dry_run=bool(int(str(row[10]))),
        created_at=parse_utc(str(row[11])),
        lines=_load_proposal_lines(db, proposal_id),
    )


def get_cart_proposal(
    db: Database, household_id: HouseholdId, proposal_id: int
) -> StoredProposal | None:
    row = db.connection.execute(SQL_CART_PROPOSAL_GET, (str(household_id), proposal_id)).fetchone()
    return _row_to_stored_proposal(db, tuple(row)) if row is not None else None


def get_latest_cart_proposal_id(
    db: Database, household_id: HouseholdId, store_key: StoreKey
) -> int | None:
    row = db.connection.execute(
        SQL_CART_PROPOSAL_LATEST_ID, (str(household_id), str(store_key))
    ).fetchone()
    return int(row[0]) if row is not None and row[0] is not None else None


def get_latest_cart_proposal(
    db: Database, household_id: HouseholdId, store_key: StoreKey, cycle_id: str
) -> StoredProposal | None:
    row = db.connection.execute(
        SQL_CART_PROPOSAL_LATEST_FOR_CYCLE,
        (str(household_id), str(store_key), cycle_id),
    ).fetchone()
    return _row_to_stored_proposal(db, tuple(row)) if row is not None else None


def mark_proposal_applied(db: Database, household_id: HouseholdId, proposal_id: int) -> None:
    with db.transaction() as conn:
        conn.execute(SQL_CART_PROPOSAL_MARK_APPLIED, (str(household_id), proposal_id))


def get_latest_applied_write_ledger(
    db: Database, household_id: HouseholdId, store_key: StoreKey, cycle_id: str
) -> WriteLedgerEntry | None:
    row = db.connection.execute(
        SQL_CART_WRITE_LEDGER_LATEST_APPLIED,
        (str(household_id), str(store_key), cycle_id),
    ).fetchone()
    if row is None:
        return None
    return WriteLedgerEntry(
        write_id=str(row[0]),
        household_id=HouseholdId(str(row[1])),
        store_key=StoreKey(str(row[2])),
        cycle_id=str(row[3]),
        status=cast(Literal["applied", "partial_failure"], str(row[12])),
        verified_deltas=_deltas_from_json(str(row[11]) if row[11] is not None else None),
    )


def _ownership_from_json(raw: str | None) -> dict[tuple[SkuId, str], int]:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[tuple[SkuId, str], int] = {}
    for k, v in data.items():
        if not isinstance(k, str) or ":" not in k or not isinstance(v, int):
            continue
        sid_str, grp = k.split(":", 1)
        if sid_str.isdigit() and v > 0:
            out[(SkuId(int(sid_str)), grp)] = v
    return out


def find_matching_applied_write_ledger(
    db: Database,
    household_id: HouseholdId,
    store_key: StoreKey,
    *,
    cycle_id: str,
    window_start: datetime,
    window_end: datetime,
) -> tuple[WriteLedgerEntry, int | None, dict[SkuId, int]] | None:
    """Find unbound pre-checkout compose write ledger + proposal_id + verified agent SKU totals."""
    row = db.connection.execute(
        SQL_CART_WRITE_LEDGER_FIND_EXACT_UNBOUND,
        (
            str(household_id),
            str(store_key),
            cycle_id,
            format_utc(window_end),
            str(household_id),
        ),
    ).fetchone()
    if row is None:
        row = db.connection.execute(
            SQL_CART_WRITE_LEDGER_FIND_UNBOUND_IN_WINDOW,
            (
                str(household_id),
                str(store_key),
                format_utc(window_start),
                format_utc(window_end),
                str(household_id),
            ),
        ).fetchone()
    if row is None:
        return None
    verified_deltas = _deltas_from_json(str(row[11]) if row[11] is not None else None)
    entry = WriteLedgerEntry(
        write_id=str(row[0]),
        household_id=HouseholdId(str(row[1])),
        store_key=StoreKey(str(row[2])),
        cycle_id=str(row[3]),
        status=cast(Literal["applied", "partial_failure"], str(row[12])),
        verified_deltas=verified_deltas,
    )
    prop_id = int(row[4]) if row[4] is not None else None

    # Compute verified post-write agent quantities per SKU from before_ownership + verified_deltas.
    post_by_key = _ownership_from_json(str(row[9]) if row[9] is not None else None)
    for d in verified_deltas:
        key = (d.sku_id, d.group_ref)
        if d.after_quantity_milli > 0:
            post_by_key[key] = d.after_quantity_milli
        else:
            post_by_key.pop(key, None)
    verified_agent_milli: dict[SkuId, int] = {}
    for (sid, _grp), qty in post_by_key.items():
        if qty > 0:
            verified_agent_milli[sid] = verified_agent_milli.get(sid, 0) + qty

    return entry, prop_id, verified_agent_milli


def bind_write_ledger_purchase(db: Database, write_id: str, purchase_id: int) -> None:
    """Bind a verified cart write ledger entry to the settled purchase_id."""
    with db.transaction() as conn:
        conn.execute(SQL_CART_WRITE_LEDGER_BIND_PURCHASE, (purchase_id, write_id))


def get_write_ledger_entry(db: Database, write_id: str) -> WriteLedgerEntry | None:
    row = db.connection.execute(SQL_CART_WRITE_LEDGER_GET, (write_id,)).fetchone()
    if row is None or str(row[12]) not in ("applied", "partial_failure"):
        return None
    return WriteLedgerEntry(
        write_id=str(row[0]),
        household_id=HouseholdId(str(row[1])),
        store_key=StoreKey(str(row[2])),
        cycle_id=str(row[3]),
        status=cast(Literal["applied", "partial_failure"], str(row[12])),
        verified_deltas=_deltas_from_json(str(row[11]) if row[11] is not None else None),
    )


def get_order_amendment(
    db: Database, household_id: HouseholdId, store_key: StoreKey, external_ref: str
) -> StoredOrderAmendment | None:
    row = db.connection.execute(
        SQL_ORDER_AMENDMENTS_GET, (str(household_id), str(store_key), external_ref)
    ).fetchone()
    if row is None:
        return None
    return StoredOrderAmendment(
        external_ref=str(row[0]),
        cycle_id=str(row[1]),
        cycle_anchor_on=date.fromisoformat(str(row[2])),
        baseline={str(k): int(v) for k, v in json.loads(str(row[3])).items()},
        extra={str(k): int(v) for k, v in json.loads(str(row[4])).items()},
        agent_removed={str(k): int(v) for k, v in json.loads(str(row[5])).items()},
        updated_at=parse_utc(str(row[6])),
    )


def upsert_order_amendment(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    external_ref: str,
    cycle_id: str,
    cycle_anchor_on: date,
    baseline: Mapping[str, int],
    extra: Mapping[str, int],
    agent_removed: Mapping[str, int],
    now: datetime,
) -> None:
    with db.transaction() as conn:
        conn.execute(
            SQL_ORDER_AMENDMENTS_UPSERT,
            (
                str(household_id),
                str(store_key),
                external_ref,
                cycle_id,
                cycle_anchor_on.isoformat(),
                json.dumps(dict(baseline), ensure_ascii=False, sort_keys=True),
                json.dumps(dict(extra), ensure_ascii=False, sort_keys=True),
                json.dumps(dict(agent_removed), ensure_ascii=False, sort_keys=True),
                format_utc(now),
            ),
        )
