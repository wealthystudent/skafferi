# SPDX-License-Identifier: Apache-2.0

"""SQLite implementation of HistoryView enforcing every Spec 03 §9.1 zero-leak predicate."""

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from typing import Literal, cast

from skafferi.clock import format_utc, parse_utc
from skafferi.identity.allergens import (
    AllergenLevel,
    AllergenSource,
    ClaimStatus,
    Eu14Allergen,
    HouseholdSkuAllergen,
    SkuAllergen,
    SkuSafetyProfile,
    TrustBasis,
    TrustedSkuGrant,
    TrustScope,
)
from skafferi.identity.household import HouseholdRule, RuleKind, RuleMatchOn, RuleSeverity
from skafferi.identity.ids import HouseholdId, ItemId, SkuId, StoreKey
from skafferi.identity.money import Money
from skafferi.identity.purchases import PurchaseKind, PurchaseStatus, RemovalOrigin
from skafferi.identity.quantity import Dimension, Quantity
from skafferi.identity.taxonomy import Dept, Storage
from skafferi.inventory import PolicyKind, ProductPolicy, SubstitutionRule
from skafferi.meals import RecipeIngredient, RecipeRecord, RecurringMealRecord
from skafferi.presence import MemberPresence, MemberRole, Occasion, PresenceSlotRecord, SlotSource
from skafferi.replay import (
    HistoryMode,
    OfferAsOf,
    PurchaseLineSnapshot,
    PurchaseSnapshot,
    ReplaySkuSnapshot,
)
from skafferi.store.db import Database
from skafferi.store.sql import (
    SQL_HOUSEHOLD_SETTING_GET_ACTIVE,
    SQL_REPLAY_HOUSEHOLD_ALLERGENS_ALL_AS_OF,
    SQL_REPLAY_ITEM_SKU_LIST_ALL,
    SQL_REPLAY_MEMBERS_AS_OF,
    SQL_REPLAY_OFFERS_ALL_AS_OF,
    SQL_REPLAY_ORACLE_RECIPES_FOR_PURCHASE,
    SQL_REPLAY_POLICIES_AS_OF,
    SQL_REPLAY_PRESENCE_AS_OF,
    SQL_REPLAY_PURCHASE_LINES_FOR_HOUSEHOLD,
    SQL_REPLAY_PURCHASE_RECIPES_FOR_HOUSEHOLD,
    SQL_REPLAY_PURCHASE_REMOVALS_FOR_HOUSEHOLD,
    SQL_REPLAY_PURCHASES_BEFORE,
    SQL_REPLAY_PURCHASES_BEFORE_LEGACY,
    SQL_REPLAY_RECIPES_ALL,
    SQL_REPLAY_RECURRING_MEALS_AS_OF,
    SQL_REPLAY_RULES_AS_OF,
    SQL_REPLAY_SETTINGS_AS_OF,
    SQL_REPLAY_SKU_ALLERGENS_ALL_AS_OF,
    SQL_REPLAY_SKU_LIST_ALL,
    SQL_REPLAY_SUBSTITUTIONS_AS_OF,
    SQL_REPLAY_TARGET_ORDERS,
    SQL_REPLAY_TRUSTED_SKUS_AS_OF,
)


def _decision_iso(cutoff_on: date, decision_instant: datetime | None) -> str:
    if decision_instant is not None:
        return format_utc(decision_instant)
    return format_utc(datetime(cutoff_on.year, cutoff_on.month, cutoff_on.day, 0, 0, tzinfo=UTC))


def _parse_recipe_ingredients(raw_json: str) -> tuple[RecipeIngredient, ...]:
    try:
        parsed = json.loads(raw_json)
    except ValueError:
        return ()
    if not isinstance(parsed, list):
        return ()
    out: list[RecipeIngredient] = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        raw_sid = item.get("sku_id")
        if not isinstance(raw_sid, int) or isinstance(raw_sid, bool) or raw_sid <= 0:
            continue
        raw_pq = item.get("portion_quantity_milli")
        if isinstance(raw_pq, int) and not isinstance(raw_pq, bool):
            pq_milli = max(0, raw_pq)
        elif isinstance(item.get("portion_quantity"), (int, float)):
            pq_milli = max(0, round(float(item["portion_quantity"]) * 1000.0))
        else:
            pq_milli = 0
        out.append(
            RecipeIngredient(
                sku_id=SkuId(raw_sid),
                name=str(item.get("name") or ""),
                portion_quantity_milli=pq_milli,
                is_basic=bool(item.get("is_basic", False)),
                unit_label=str(item.get("unit") or item.get("unit_label") or "stk"),
            )
        )
    return tuple(out)


class ReplayHistoryView:
    """Zero-leak SQLite HistoryView adapter over Database (Spec 03 §9.1)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def history_mode(self, household_id: HouseholdId) -> HistoryMode:
        row = self._db.connection.execute(
            SQL_HOUSEHOLD_SETTING_GET_ACTIVE,
            (str(household_id), "import_history_mode"),
        ).fetchone()
        if row is None:
            return "v2_native"
        try:
            value = json.loads(str(row[3]))
        except ValueError:
            return "v2_native"
        if value == "legacy_reconstructed":
            return "legacy_reconstructed"
        return "v2_native"

    def catalog(self) -> Mapping[SkuId, ReplaySkuSnapshot]:
        conn = self._db.connection
        item_map = {
            SkuId(int(r[0])): ItemId(int(r[1]))
            for r in conn.execute(SQL_REPLAY_ITEM_SKU_LIST_ALL).fetchall()
        }
        out: dict[SkuId, ReplaySkuSnapshot] = {}
        for row in conn.execute(SQL_REPLAY_SKU_LIST_ALL).fetchall():
            sid = SkuId(int(row[0]))
            qty: Quantity | None = None
            if row[10] is not None and row[11] is not None:
                qty = Quantity(
                    dimension=Dimension(str(row[10])),
                    amount_milli=int(row[11]),
                    sale_unit=str(row[12] or "stk"),
                    pack_count=int(row[13] or 1),
                )
            out[sid] = ReplaySkuSnapshot(
                sku_id=sid,
                store_key=StoreKey(str(row[1])),
                ref=str(row[2]),
                name=str(row[3]),
                concept_key=str(row[4]),
                brand=None if row[5] is None else str(row[5]),
                gtin=None if row[6] is None else str(row[6]),
                dept=Dept(str(row[7])),
                storage=Storage(str(row[8])),
                store_category_key=None if row[9] is None else str(row[9]),
                quantity=qty,
                item_id=item_map.get(sid),
            )
        return out

    def recipes(self, household_id: HouseholdId) -> Mapping[str, RecipeRecord]:
        rows = self._db.connection.execute(
            SQL_REPLAY_RECIPES_ALL,
            {"household_id": str(household_id)},
        ).fetchall()
        out: dict[str, RecipeRecord] = {}
        for row in rows:
            try:
                raw_kinds = json.loads(str(row[5]))
                kinds = tuple(str(k) for k in raw_kinds) if isinstance(raw_kinds, list) else ()
            except ValueError:
                kinds = ()
            rid = str(row[0])
            out[rid] = RecipeRecord(
                recipe_id=rid,
                source=str(row[1]),
                title=str(row[2]),
                prep_minutes=None if row[3] is None else int(row[3]),
                ingredients=_parse_recipe_ingredients(str(row[4])),
                kinds=kinds,
                base_portions=float(row[6]) if row[6] is not None else 4.0,
                default_portions=float(row[7]) if row[7] is not None else 4.0,
                times_used=int(row[8] or 0),
                last_used_on=date.fromisoformat(str(row[9])) if row[9] is not None else None,
                liked=None if row[10] is None else int(row[10]),
            )
        return out

    def _hydrate_purchases(
        self, household_id: HouseholdId, rows: Sequence[tuple[object, ...]]
    ) -> tuple[PurchaseSnapshot, ...]:
        valid_rows = [r for r in rows if r[7] is not None]
        if not valid_rows:
            return ()
        conn = self._db.connection
        target_pids = {int(str(r[0])) for r in valid_rows}
        params = {"household_id": str(household_id)}

        lines_by_pid: dict[int, list[PurchaseLineSnapshot]] = {}
        for lr in conn.execute(SQL_REPLAY_PURCHASE_LINES_FOR_HOUSEHOLD, params).fetchall():
            pid = int(str(lr[0]))
            if pid not in target_pids:
                continue
            lines_by_pid.setdefault(pid, []).append(
                PurchaseLineSnapshot(
                    sku_id=SkuId(int(lr[1])),
                    name_at_purchase=str(lr[2]),
                    quantity_milli=int(lr[3]),
                    gross_minor=int(lr[4]),
                    currency=str(lr[5]),
                    from_recipe_id=None if lr[7] is None else str(lr[7]),
                )
            )

        rems_by_pid: dict[int, list[tuple[SkuId, RemovalOrigin, int]]] = {}
        for rr in conn.execute(SQL_REPLAY_PURCHASE_REMOVALS_FOR_HOUSEHOLD, params).fetchall():
            pid = int(str(rr[0]))
            if pid not in target_pids:
                continue
            rems_by_pid.setdefault(pid, []).append(
                (SkuId(int(rr[1])), RemovalOrigin(str(rr[4])), int(rr[2]))
            )

        recs_by_pid: dict[int, list[str]] = {}
        for rc in conn.execute(SQL_REPLAY_PURCHASE_RECIPES_FOR_HOUSEHOLD, params).fetchall():
            pid = int(str(rc[0]))
            if pid not in target_pids:
                continue
            recs_by_pid.setdefault(pid, []).append(str(rc[2]))

        snapshots: list[PurchaseSnapshot] = []
        for row in valid_rows:
            pid = int(str(row[0]))
            occ_on = date.fromisoformat(str(row[7]))
            occ_at = (
                parse_utc(str(row[8]))
                if row[8] is not None
                else datetime(occ_on.year, occ_on.month, occ_on.day, 0, 0, tzinfo=UTC)
            )
            snapshots.append(
                PurchaseSnapshot(
                    purchase_id=pid,
                    household_id=HouseholdId(str(row[1])),
                    store_key=StoreKey(str(row[2])),
                    external_ref=str(row[3]),
                    kind=PurchaseKind(str(row[4])),
                    kind_source=cast(Literal["inferred", "stated", "source_default"], str(row[5])),
                    status=PurchaseStatus(str(row[6])),
                    occurred_on=occ_on,
                    occurred_at=occ_at,
                    known_at=parse_utc(str(row[9])),
                    settled_at=None if row[10] is None else parse_utc(str(row[10])),
                    total_minor=int(str(row[11])),
                    delivery_fee_minor=int(str(row[12])),
                    currency=str(row[13]),
                    is_special_event=bool(row[14]),
                    lines=tuple(lines_by_pid.get(pid, ())),
                    removals=tuple(rems_by_pid.get(pid, ())),
                    oracle_recipe_ids=tuple(recs_by_pid.get(pid, ())),
                )
            )
        return tuple(snapshots)

    def target_orders(
        self, household_id: HouseholdId, *, store_key: StoreKey | None = None
    ) -> tuple[PurchaseSnapshot, ...]:
        rows = self._db.connection.execute(
            SQL_REPLAY_TARGET_ORDERS,
            {
                "household_id": str(household_id),
                "store_key": None if store_key is None else str(store_key),
            },
        ).fetchall()
        return self._hydrate_purchases(household_id, [tuple(r) for r in rows])

    def purchases_before(
        self,
        household_id: HouseholdId,
        cutoff_on: date,
        *,
        decision_instant: datetime | None = None,
    ) -> tuple[PurchaseSnapshot, ...]:
        if self.history_mode(household_id) == "legacy_reconstructed":
            rows = self._db.connection.execute(
                SQL_REPLAY_PURCHASES_BEFORE_LEGACY,
                {
                    "household_id": str(household_id),
                    "cutoff_on": cutoff_on.isoformat(),
                },
            ).fetchall()
        else:
            rows = self._db.connection.execute(
                SQL_REPLAY_PURCHASES_BEFORE,
                {
                    "household_id": str(household_id),
                    "cutoff_on": cutoff_on.isoformat(),
                    "decision_instant": _decision_iso(cutoff_on, decision_instant),
                },
            ).fetchall()
        return self._hydrate_purchases(household_id, [tuple(r) for r in rows])

    def offers_as_of(
        self,
        sku_ids: Sequence[SkuId],
        cutoff_on: date,
        *,
        decision_instant: datetime | None = None,
        location_ref: str = "",
    ) -> Mapping[SkuId, OfferAsOf]:
        if not sku_ids:
            return {}
        conn = self._db.connection
        dec_iso = _decision_iso(cutoff_on, decision_instant)
        cutoff_str = cutoff_on.isoformat()
        wanted = set(sku_ids)
        rows_by_sku: dict[SkuId, list[tuple[object, ...]]] = {}
        for row in conn.execute(
            SQL_REPLAY_OFFERS_ALL_AS_OF,
            {
                "location_ref": location_ref,
                "cutoff_on": cutoff_str,
                "decision_instant": dec_iso,
            },
        ).fetchall():
            sid = SkuId(int(row[0]))
            if sid in wanted:
                rows_by_sku.setdefault(sid, []).append(tuple(row))

        out: dict[SkuId, OfferAsOf] = {}
        for sid in sorted(rows_by_sku):
            rows = rows_by_sku[sid]
            head = rows[0]
            price = next(
                (Money(int(str(r[4])), str(r[5])) for r in rows if r[4] is not None),
                None,
            )
            avail = next(
                (bool(r[6]) for r in rows if r[6] is not None),
                None,
            )
            out[sid] = OfferAsOf(
                sku_id=sid,
                location_ref=str(head[1]),
                observed_on=date.fromisoformat(str(head[2])),
                source=str(head[3]),
                unit_price=price,
                available=avail,
                observed_at=parse_utc(str(head[7])),
                known_at=parse_utc(str(head[8])),
            )
        return out

    def settings_as_of(
        self, household_id: HouseholdId, cutoff_at: datetime
    ) -> Mapping[str, object]:
        rows = self._db.connection.execute(
            SQL_REPLAY_SETTINGS_AS_OF,
            {"household_id": str(household_id), "cutoff_at": format_utc(cutoff_at)},
        ).fetchall()
        out: dict[str, object] = {}
        for key, value_json, _eff_from in rows:
            try:
                out[str(key)] = json.loads(str(value_json))
            except ValueError:
                out[str(key)] = str(value_json)
        return out

    def members_as_of(
        self, household_id: HouseholdId, cutoff_at: datetime
    ) -> tuple[MemberPresence, ...]:
        rows = self._db.connection.execute(
            SQL_REPLAY_MEMBERS_AS_OF,
            {"household_id": str(household_id), "cutoff_at": format_utc(cutoff_at)},
        ).fetchall()
        return tuple(
            MemberPresence(
                member_id=str(r[0]),
                role=cast(MemberRole, str(r[1])),
                portion_factor=float(r[2]),
                effective_from=parse_utc(str(r[3])),
                effective_until=None if r[4] is None else parse_utc(str(r[4])),
            )
            for r in rows
        )

    def rules_as_of(
        self, household_id: HouseholdId, cutoff_at: datetime
    ) -> tuple[HouseholdRule, ...]:
        rows = self._db.connection.execute(
            SQL_REPLAY_RULES_AS_OF,
            {"household_id": str(household_id), "cutoff_at": format_utc(cutoff_at)},
        ).fetchall()
        return tuple(
            HouseholdRule(
                rule_id=str(r[0]),
                kind=RuleKind(str(r[1])),
                pattern=str(r[2]),
                match_on=RuleMatchOn(str(r[3])),
                eu14_code=None if r[4] is None else Eu14Allergen(str(r[4])),
                severity=RuleSeverity(str(r[5])),
                allow_may_contain=bool(r[6]),
                max_per_week=None if r[7] is None else int(r[7]),
                weekday=None if r[8] is None else int(r[8]),
                member_id=None if r[9] is None else str(r[9]),
                reason=None if r[10] is None else str(r[10]),
            )
            for r in rows
        )

    def policies_as_of(
        self, household_id: HouseholdId, cutoff_at: datetime
    ) -> tuple[ProductPolicy, ...]:
        rows = self._db.connection.execute(
            SQL_REPLAY_POLICIES_AS_OF,
            {"household_id": str(household_id), "cutoff_at": format_utc(cutoff_at)},
        ).fetchall()
        return tuple(
            ProductPolicy(
                policy_id=str(r[0]),
                policy=PolicyKind(str(r[1])),
                sku_id=None if r[2] is None else SkuId(int(r[2])),
                concept_pattern=None if r[3] is None else str(r[3]),
                group_key=None if r[4] is None else str(r[4]),
                prefer_sku_id=None if r[5] is None else SkuId(int(r[5])),
                bulk_threshold_milli=None if r[6] is None else int(r[6]),
                weeks_per_unit=None if r[7] is None else float(r[7]),
                max_units_per_week_milli=None if r[8] is None else int(r[8]),
                min_units_per_week_milli=None if r[9] is None else int(r[9]),
                member_min_units_milli=None if r[10] is None else int(r[10]),
                keep_units_milli=None if r[11] is None else int(r[11]),
                reason=None if r[12] is None else str(r[12]),
                source=cast(
                    Literal["stated", "learned", "household_toml", "v1_import"], str(r[13])
                ),
                effective_from=parse_utc(str(r[14])),
                effective_until=None if r[15] is None else parse_utc(str(r[15])),
            )
            for r in rows
        )

    def substitutions_as_of(
        self, household_id: HouseholdId, cutoff_at: datetime
    ) -> tuple[SubstitutionRule, ...]:
        rows = self._db.connection.execute(
            SQL_REPLAY_SUBSTITUTIONS_AS_OF,
            {"household_id": str(household_id), "cutoff_at": format_utc(cutoff_at)},
        ).fetchall()
        return tuple(
            SubstitutionRule(
                from_sku_id=SkuId(int(r[0])),
                to_sku_id=SkuId(int(r[1])),
                reason=cast(
                    Literal["discontinued", "seasonal", "size_change", "user", "learned"],
                    str(r[2]),
                ),
                confidence=float(r[3]),
                source=cast(Literal["stated", "learned", "catalogue", "v1_import"], str(r[4])),
                effective_from=parse_utc(str(r[5])),
                effective_until=None if r[6] is None else parse_utc(str(r[6])),
            )
            for r in rows
        )

    def trusted_skus_as_of(
        self, household_id: HouseholdId, cutoff_at: datetime
    ) -> tuple[TrustedSkuGrant, ...]:
        rows = self._db.connection.execute(
            SQL_REPLAY_TRUSTED_SKUS_AS_OF,
            {"household_id": str(household_id), "cutoff_at": format_utc(cutoff_at)},
        ).fetchall()
        return tuple(
            TrustedSkuGrant(
                sku_id=SkuId(int(r[0])),
                eu14_code=Eu14Allergen(str(r[1])),
                basis=TrustBasis(str(r[2])),
                trust_scope=TrustScope(str(r[3])),
                gtin_at_grant=None if r[4] is None else str(r[4]),
                granted_at=parse_utc(str(r[5])),
                revoked_at=None if r[6] is None else parse_utc(str(r[6])),
            )
            for r in rows
        )

    def presence_as_of(
        self,
        household_id: HouseholdId,
        start_on: date,
        end_on: date,
        cutoff_at: datetime,
    ) -> tuple[PresenceSlotRecord, ...]:
        rows = self._db.connection.execute(
            SQL_REPLAY_PRESENCE_AS_OF,
            {
                "household_id": str(household_id),
                "start_on": start_on.isoformat(),
                "end_on": end_on.isoformat(),
                "cutoff_at": format_utc(cutoff_at),
            },
        ).fetchall()
        return tuple(
            PresenceSlotRecord(
                slot_date=date.fromisoformat(str(r[0])),
                dinner_needed=bool(r[1]),
                adults_home=int(r[2]),
                kids_home=int(r[3]),
                max_prep_minutes=None if r[4] is None else int(r[4]),
                occasion=cast(Occasion, str(r[5])),
                confidence=float(r[6]),
                source=cast(SlotSource, str(r[7])),
                effective_from=parse_utc(str(r[8])),
                effective_until=None if r[9] is None else parse_utc(str(r[9])),
            )
            for r in rows
        )

    def recurring_meals_as_of(
        self, household_id: HouseholdId, cutoff_at: datetime
    ) -> tuple[RecurringMealRecord, ...]:
        rows = self._db.connection.execute(
            SQL_REPLAY_RECURRING_MEALS_AS_OF,
            {"household_id": str(household_id), "cutoff_at": format_utc(cutoff_at)},
        ).fetchall()
        out: list[RecurringMealRecord] = []
        for r in rows:
            try:
                parsed = json.loads(str(r[2]))
                per_wd = (
                    {int(k): str(v) for k, v in parsed.items()} if isinstance(parsed, dict) else {}
                )
            except ValueError:
                per_wd = {}
            out.append(
                RecurringMealRecord(
                    meal_id=str(r[0]),
                    name=str(r[1]),
                    per_weekday=per_wd,
                    effective_from=parse_utc(str(r[3])),
                    effective_until=None if r[4] is None else parse_utc(str(r[4])),
                )
            )
        return tuple(out)

    def oracle_recipes_for(self, purchase_id: int) -> tuple[RecipeRecord, ...]:
        rows = self._db.connection.execute(
            SQL_REPLAY_ORACLE_RECIPES_FOR_PURCHASE,
            {"purchase_id": purchase_id},
        ).fetchall()
        if not rows:
            return ()
        hh_id = HouseholdId(str(rows[0][1]))
        all_recs = self.recipes(hh_id)
        return tuple(all_recs[str(r[2])] for r in rows if str(r[2]) in all_recs)

    def safety_profiles_as_of(
        self,
        household_id: HouseholdId,
        sku_ids: Sequence[SkuId],
        cutoff_at: datetime,
    ) -> Mapping[SkuId, SkuSafetyProfile]:
        if not sku_ids:
            return {}
        conn = self._db.connection
        cat = self.catalog()
        cutoff_str = format_utc(cutoff_at)
        wanted = set(sku_ids)

        grants_by_sku: dict[SkuId, list[TrustedSkuGrant]] = {}
        for g in self.trusted_skus_as_of(household_id, cutoff_at):
            grants_by_sku.setdefault(g.sku_id, []).append(g)

        shared_by_sku: dict[SkuId, list[SkuAllergen]] = {}
        for r in conn.execute(
            SQL_REPLAY_SKU_ALLERGENS_ALL_AS_OF,
            {"cutoff_at": cutoff_str},
        ).fetchall():
            sid = SkuId(int(r[0]))
            if sid not in wanted:
                continue
            shared_by_sku.setdefault(sid, []).append(
                SkuAllergen(
                    sku_id=sid,
                    eu14_code=Eu14Allergen(str(r[1])),
                    level=AllergenLevel(str(r[2])),
                    source=AllergenSource(str(r[3])),
                    claim_status=ClaimStatus(str(r[4])),
                    gtin_at_observation=None if r[5] is None else str(r[5]),
                    observed_at=parse_utc(str(r[6])),
                )
            )

        hh_by_sku: dict[SkuId, list[HouseholdSkuAllergen]] = {}
        for r in conn.execute(
            SQL_REPLAY_HOUSEHOLD_ALLERGENS_ALL_AS_OF,
            {"household_id": str(household_id), "cutoff_at": cutoff_str},
        ).fetchall():
            sid = SkuId(int(r[0]))
            if sid not in wanted:
                continue
            hh_by_sku.setdefault(sid, []).append(
                HouseholdSkuAllergen(
                    sku_id=sid,
                    eu14_code=Eu14Allergen(str(r[1])),
                    level=AllergenLevel(str(r[2])),
                    claim_status=ClaimStatus(str(r[3])),
                    gtin_at_observation=None if r[4] is None else str(r[4]),
                    evidence_revision=None if r[5] is None else str(r[5]),
                    confirmed_via=cast(Literal["local_cli", "confirmed_code"], str(r[6])),
                    observed_at=parse_utc(str(r[7])),
                )
            )

        profiles: dict[SkuId, SkuSafetyProfile] = {}
        for sid in sorted(wanted):
            sku = cat.get(sid)
            if sku is None:
                continue
            profiles[sid] = SkuSafetyProfile(
                sku_id=sid,
                name=sku.name,
                concept_key=sku.concept_key,
                dept=sku.dept,
                gtin=sku.gtin,
                shared_claims=tuple(shared_by_sku.get(sid, ())),
                household_claims=tuple(hh_by_sku.get(sid, ())),
                trust_grants=tuple(grants_by_sku.get(sid, ())),
            )
        return profiles
