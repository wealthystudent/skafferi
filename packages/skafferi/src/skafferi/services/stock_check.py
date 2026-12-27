# SPDX-License-Identifier: Apache-2.0

"""Authoritative cycle resolution, fast grounding, stocktake, and lean composer hydration."""

import contextlib
import hashlib
import json
import statistics
from collections import defaultdict
from collections.abc import Mapping, Sequence, Set
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Literal, cast
from zoneinfo import ZoneInfo

from skafferi.clock import format_utc, parse_utc
from skafferi.composer.allocation import DinnerAllocationResult, allocate_dinner_stock
from skafferi.composer.models import OfferSnapshot
from skafferi.consumption import (
    ConsumptionEvent,
    ConsumptionLine,
    ConsumptionParams,
    ConsumptionSkuInfo,
    StapleEstimate,
    estimate_staples,
)
from skafferi.identity.allergens import (
    AllergenVerdict,
    Eu14Allergen,
    SkuSafetyProfile,
)
from skafferi.identity.cart_contract import RefusalSignal
from skafferi.identity.household import (
    HouseholdRule,
    RuleKind,
    RuleMatchOn,
    RuleSeverity,
)
from skafferi.identity.ids import HouseholdId, SkuId, StoreKey
from skafferi.identity.money import Money
from skafferi.identity.purchases import PurchaseKind, PurchaseStatus
from skafferi.inventory import (
    InventoryParams,
    InventorySku,
    PantryEntry,
    PantryUsage,
    PolicyKind,
    ProductPolicy,
    StocktakeCandidate,
    SubstitutionRule,
    is_confirmed_low,
    select_stocktake_candidates,
)
from skafferi.learning.models import PosteriorState
from skafferi.learning.posteriors import to_refusal_signals
from skafferi.meals.models import (
    DinnerChosenBy,
    DinnerPlanEntry,
    DinnerStatus,
    MealSkuInfo,
    RecipeIngredient,
    RecipeRecord,
)
from skafferi.presence import PresenceCalendar
from skafferi.services.cycles import (
    CycleWindow,
    is_dinner_wanted,
    is_window_skipped,
    list_cycle_dinners,
    load_presence_calendar,
    resolve_cycle_window,
)
from skafferi.store.cart_repo import (
    StoredSku,
    evaluate_skus_hard_rules,
    get_latest_offers_for_skus,
    get_skus_by_concepts,
    get_skus_by_ids,
    get_strong_item_ids_for_skus,
)
from skafferi.store.db import Database
from skafferi.store.domain_repo import (
    StoredDinnerPlanRow,
    StoredRecipe,
    StoredScheduleOverride,
    compute_pantry_revision,
    get_active_schedule_override,
    get_latest_dinner_plan_updated_at,
    list_active_policy_models,
    list_active_rules,
    list_active_substitution_models,
    list_implicit_signals_by_kinds,
    list_latest_implicit_signals_for_kind,
    list_learning_posteriors,
    list_pantry_entries,
    list_pantry_usages,
)
from skafferi.store.poll_state import load_poll_record
from skafferi.store.sql import (
    SQL_PURCHASE_EVENT_LIST_ACTIVE_OPEN,
    SQL_PURCHASE_EVENTS_FOR_CONSUMPTION,
    SQL_PURCHASE_LINES_FOR_PURCHASES,
    SQL_PURCHASE_LINES_OPEN_ORDERS,
    SQL_PURCHASE_REMOVALS_FOR_PURCHASES,
)

StorageFilter = Literal["all", "chilled", "ambient", "frozen"]

SIGNAL_PHOTO_SESSION = "pantry_photo_session"
SIGNAL_STOCK_CHECK_COMPLETED = "pantry_stock_check_completed"
SIGNAL_USE_SOON = "pantry_use_soon"
SIGNAL_PANTRY_PROVENANCE = "pantry_provenance"


@dataclass(frozen=True, slots=True)
class ActiveCycleInfo:
    """Authoritative active cycle anchor, horizon, cutoff, open-order state, and input digest."""

    cycle_id: str
    anchor_on: date
    horizon_days: int
    cutoff_at: datetime | None
    has_open_paid_order: bool
    pantry_revision: str
    dinner_plan_updated_at: datetime | None
    schedule_override: StoredScheduleOverride | None
    input_fingerprint: str
    ordered: bool = False
    planned: bool = False

    @property
    def window(self) -> CycleWindow:
        return CycleWindow(self.anchor_on, self.horizon_days, self.ordered, self.planned)


@dataclass(frozen=True, slots=True)
class PantryProvenanceState:
    """Latest-wins per-concept provenance (exact SKU, status, origin, residual observation)."""

    exact_sku_by_concept: Mapping[str, SkuId | None]
    status_by_concept: Mapping[str, str]
    photo_concepts: frozenset[str]
    low_concepts: frozenset[str]
    residual_observed_at: Mapping[str, datetime]


@dataclass(frozen=True, slots=True)
class StockCheckSignalsSnapshot:
    """Latest-wins, expiry-aware state reconstructed from typed implicit_signals."""

    recent_stock_check: dict[str, object] | None
    provisional_session: dict[str, object] | None
    use_soon_items: tuple[dict[str, object], ...]


@dataclass(frozen=True, slots=True)
class HydratedProposalContext:
    """Point-in-time inputs assembled in bulk SQLite reads for CartService.build_proposal."""

    calendar: PresenceCalendar
    skus: Mapping[SkuId, InventorySku]
    sku_store_refs: Mapping[SkuId, str]
    offers: Mapping[SkuId, OfferSnapshot]
    rules: tuple[HouseholdRule, ...]
    policies: tuple[ProductPolicy, ...]
    substitutions: tuple[SubstitutionRule, ...]
    staple_estimates: tuple[StapleEstimate, ...]
    dinner_allocation: DinnerAllocationResult
    pantry_usage: Mapping[str, PantryUsage]
    pantry_low_concepts: frozenset[str]
    refusal_signals: Mapping[SkuId, RefusalSignal]
    refusals_applied_in_consumption: bool
    median_main_lines: float
    cycle_skipped: bool = False
    away_dinners: tuple[date, ...] = ()


def compute_cycle_input_fingerprint(
    *,
    anchor_on: date,
    horizon_days: int,
    pantry_revision: str,
    dinner_plan_updated_at: datetime | None,
    schedule_override: StoredScheduleOverride | None,
    inputs_revision: str = "",
) -> str:
    """Deterministic fingerprint binding a proposal to pantry, dinner plan, and schedule state."""
    hold_part = (
        schedule_override.hold_automation_until.isoformat()
        if schedule_override is not None and schedule_override.hold_automation_until is not None
        else ""
    )
    override_part = (
        f"{schedule_override.target_delivery_on.isoformat()}:"
        f"{schedule_override.horizon_days}:{hold_part}"
        if schedule_override is not None
        else ""
    )
    dinner_part = format_utc(dinner_plan_updated_at) if dinner_plan_updated_at is not None else ""
    raw = f"{anchor_on.isoformat()}|{horizon_days}|{pantry_revision}|{dinner_part}|{override_part}"
    if inputs_revision:
        raw = f"{raw}|{inputs_revision}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _open_cached_slots(
    raw_slots: Sequence[object], *, now: datetime
) -> list[tuple[dict[str, object], datetime]]:
    """Cached slots whose cutoff has not passed; malformed entries are ignored."""
    out: list[tuple[dict[str, object], datetime]] = []
    for s in raw_slots:
        if not isinstance(s, dict):
            continue
        raw_cut = s.get("cutoff_at")
        if not isinstance(raw_cut, str) or not raw_cut:
            continue
        try:
            parsed = parse_utc(raw_cut)
        except ValueError:
            continue
        if parsed > now:
            out.append((s, parsed))
    return out


def pick_slot_cutoff_from_cached(
    raw_slots: Sequence[object],
    *,
    now: datetime,
    target_delivery_on: date | None,
) -> datetime | None:
    """Select cutoff from cached slots: selected matching target date, else cheapest valid."""
    slots = _open_cached_slots(raw_slots, now=now)
    if target_delivery_on is not None:
        target_iso = target_delivery_on.isoformat()
        slots = [pair for pair in slots if pair[0].get("delivery_date") == target_iso]
    selected = [cut for s, cut in slots if s.get("is_selected")]
    if selected:
        return selected[0]
    candidates = [
        (s, cut) for s, cut in slots if not s.get("is_full") and not s.get("is_unavailable")
    ]
    if not candidates:
        return None
    cheapest = [cut for s, cut in candidates if s.get("is_cheapest")]
    return cheapest[0] if cheapest else candidates[0][1]


def resolve_active_cycle(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    on: date,
    now: datetime,
    tz: ZoneInfo,
) -> ActiveCycleInfo:
    """Resolve one authoritative cycle anchor, horizon, cutoff, and input fingerprint."""
    del tz
    override = get_active_schedule_override(db, household_id, on=on)
    window = resolve_cycle_window(
        db, household_id=household_id, store_key=store_key, on=on, override=override
    )
    anchor = window.anchor_on

    # SQL_PURCHASE_EVENT_LIST_ACTIVE_OPEN columns:
    # 0:purchase_id, 1:external_ref, 2:kind, 3:status, 4:ordered_at, 5:occurred_on,
    # 6:occurred_at, 7:cutoff_at, 8:total_minor, 9:delivery_fee_minor, 10:currency
    open_rows = db.connection.execute(
        SQL_PURCHASE_EVENT_LIST_ACTIVE_OPEN, (str(household_id), str(store_key))
    ).fetchall()
    has_open_paid = False
    cutoff_at: datetime | None = None
    for row in open_rows:
        status = str(row[3])
        if status in ("placed", "amendable"):
            has_open_paid = True
        raw_cut = row[7]
        if raw_cut is not None:
            parsed_cut = parse_utc(str(raw_cut))
            if parsed_cut > now and (cutoff_at is None or parsed_cut < cutoff_at):
                cutoff_at = parsed_cut

    if cutoff_at is None:
        slot_rec = load_poll_record(db, household_id, f"slots:{store_key}")
        if slot_rec is not None:
            try:
                detail = json.loads(slot_rec.detail_json)
            except ValueError:
                detail = {}
            if isinstance(detail, dict):
                raw_slots = detail.get("slots")
                if isinstance(raw_slots, list):
                    cutoff_at = pick_slot_cutoff_from_cached(
                        raw_slots,
                        now=now,
                        target_delivery_on=(
                            override.target_delivery_on if override is not None else None
                        ),
                    )
                elif override is None:
                    raw_next = detail.get("next_cutoff_at")
                    if isinstance(raw_next, str) and raw_next:
                        try:
                            parsed_next = parse_utc(raw_next)
                            if parsed_next > now:
                                cutoff_at = parsed_next
                        except ValueError:
                            cutoff_at = None

    eff_horizon = window.horizon_days
    pantry_rev = compute_pantry_revision(db, household_id)
    dinner_updated = get_latest_dinner_plan_updated_at(
        db, household_id=household_id, cycle_anchor_on=anchor, cycle_end_on=window.end_on
    )
    fp = compute_cycle_input_fingerprint(
        anchor_on=anchor,
        horizon_days=eff_horizon,
        pantry_revision=pantry_rev,
        dinner_plan_updated_at=dinner_updated,
        schedule_override=override,
    )
    return ActiveCycleInfo(
        cycle_id=anchor.isoformat(),
        anchor_on=anchor,
        horizon_days=eff_horizon,
        cutoff_at=cutoff_at,
        has_open_paid_order=has_open_paid,
        pantry_revision=pantry_rev,
        dinner_plan_updated_at=dinner_updated,
        schedule_override=override,
        input_fingerprint=fp,
        ordered=window.ordered,
        planned=window.planned,
    )


def load_pantry_provenance(
    db: Database,
    *,
    household_id: HouseholdId,
) -> PantryProvenanceState:
    """Reconstruct latest-wins per-concept provenance without a sliding time cutoff."""
    rows = list_latest_implicit_signals_for_kind(
        db, household_id=household_id, kind=SIGNAL_PANTRY_PROVENANCE, limit=1000
    )
    exact_sku: dict[str, SkuId | None] = {}
    status_map: dict[str, str] = {}
    photo_concepts: set[str] = set()
    low_concepts: set[str] = set()
    res_obs: dict[str, datetime] = {}

    for row in rows:
        raw_detail = row.get("detail")
        detail: Mapping[str, object] = raw_detail if isinstance(raw_detail, Mapping) else {}
        concept = str(row.get("anchor_id") or detail.get("concept_key") or "").strip().lower()
        if not concept or concept in exact_sku:
            continue
        raw_sid = detail.get("exact_sku_id")
        exact_sku[concept] = (
            SkuId(raw_sid) if isinstance(raw_sid, int) and not isinstance(raw_sid, bool) else None
        )
        st = str(detail.get("status") or "")
        status_map[concept] = st
        if st == "low":
            low_concepts.add(concept)
        if str(detail.get("origin") or "") == "photo":
            photo_concepts.add(concept)
        raw_ro = detail.get("residual_observed_at")
        if isinstance(raw_ro, str) and raw_ro:
            with contextlib.suppress(ValueError):
                res_obs[concept] = parse_utc(raw_ro)

    return PantryProvenanceState(
        exact_sku_by_concept=exact_sku,
        status_by_concept=status_map,
        photo_concepts=frozenset(photo_concepts),
        low_concepts=frozenset(low_concepts),
        residual_observed_at=res_obs,
    )


def load_stock_check_signals(
    db: Database,
    *,
    household_id: HouseholdId,
    now: datetime,
    lookback_days: int = 14,
) -> StockCheckSignalsSnapshot:
    """Reconstruct latest-wins, expiry-aware stock-check metadata from implicit_signals."""
    since = now.astimezone(UTC) - timedelta(days=lookback_days)
    rows = list_implicit_signals_by_kinds(
        db,
        household_id=household_id,
        kinds=(
            SIGNAL_PHOTO_SESSION,
            SIGNAL_STOCK_CHECK_COMPLETED,
            SIGNAL_USE_SOON,
        ),
        since=since,
        limit=250,
    )

    recent_completed: dict[str, object] | None = None
    promoted_sessions: set[str] = set()
    provisional_session: dict[str, object] | None = None
    seen_use_soon: set[str] = set()
    active_use_soon: list[dict[str, object]] = []

    for row in rows:
        kind = str(row["kind"])
        raw_detail = row.get("detail")
        detail: Mapping[str, object] = raw_detail if isinstance(raw_detail, Mapping) else {}
        created_at_str = str(row["created_at"])

        if kind == SIGNAL_STOCK_CHECK_COMPLETED:
            sid_obj = detail.get("session_id")
            if isinstance(sid_obj, str) and sid_obj:
                promoted_sessions.add(sid_obj)
            if recent_completed is None:
                recent_completed = {
                    "completed_at": created_at_str,
                    "session_id": sid_obj if isinstance(sid_obj, str) else None,
                    "applied_count": int(str(detail.get("applied_count", 0))),
                    "zone": str(detail.get("zone")) if detail.get("zone") is not None else None,
                    "origin": str(detail.get("origin", "manual")),
                }
        elif kind == SIGNAL_PHOTO_SESSION:
            if provisional_session is not None:
                continue
            sid_obj = detail.get("session_id") or row.get("anchor_id")
            if not isinstance(sid_obj, str) or sid_obj in promoted_sessions:
                continue
            raw_exp = detail.get("expires_at")
            if isinstance(raw_exp, str) and raw_exp:
                try:
                    if parse_utc(raw_exp) <= now:
                        continue
                except ValueError:
                    continue
            raw_items_obj = detail.get("items")
            staged_len = len(raw_items_obj) if isinstance(raw_items_obj, list) else 0
            provisional_session = {
                "session_id": sid_obj,
                "observed_at": detail.get("observed_at", created_at_str),
                "expires_at": raw_exp,
                "base_revision": detail.get("base_revision"),
                "zone": detail.get("zone"),
                "staged_count": staged_len,
            }
        elif kind == SIGNAL_USE_SOON:
            concept = str(row.get("anchor_id") or detail.get("concept_key") or "").strip().lower()
            if not concept or concept in seen_use_soon:
                continue
            seen_use_soon.add(concept)
            if detail.get("active") is False:
                continue
            raw_exp = detail.get("expires_at")
            if isinstance(raw_exp, str) and raw_exp:
                try:
                    if parse_utc(raw_exp) <= now:
                        continue
                except ValueError:
                    continue
            active_use_soon.append(
                {
                    "concept_key": concept,
                    "sku_id": row.get("sku_id"),
                    "label": str(detail.get("label") or concept),
                    "recorded_at": created_at_str,
                    "expires_at": raw_exp,
                }
            )

    return StockCheckSignalsSnapshot(
        recent_stock_check=recent_completed,
        provisional_session=provisional_session,
        use_soon_items=tuple(active_use_soon[:15]),
    )


def _load_purchase_history_bulk(
    db: Database,
    *,
    household_id: HouseholdId,
    start_on: date,
    end_on_exclusive: date,
) -> tuple[
    list[tuple[object, ...]],
    dict[int, list[tuple[object, ...]]],
    dict[tuple[int, int], int],
]:
    """Load settled/delivered purchase events, lines, and removals in 3 indexed bulk SQL queries."""
    ev_rows = [
        tuple(r)
        for r in db.connection.execute(
            SQL_PURCHASE_EVENTS_FOR_CONSUMPTION,
            (str(household_id), start_on.isoformat(), end_on_exclusive.isoformat()),
        ).fetchall()
    ]
    if not ev_rows:
        return [], {}, {}
    pids = [int(str(r[0])) for r in ev_rows]
    pids_json = json.dumps(pids)
    line_rows = db.connection.execute(SQL_PURCHASE_LINES_FOR_PURCHASES, (pids_json,)).fetchall()
    lines_by_pid: dict[int, list[tuple[object, ...]]] = defaultdict(list)
    for lr in line_rows:
        lines_by_pid[int(lr[0])].append(tuple(lr))

    rem_rows = db.connection.execute(SQL_PURCHASE_REMOVALS_FOR_PURCHASES, (pids_json,)).fetchall()
    removals: dict[tuple[int, int], int] = {(int(rr[0]), int(rr[1])): int(rr[2]) for rr in rem_rows}
    return ev_rows, lines_by_pid, removals


def _to_household_rules(db: Database, household_id: HouseholdId) -> tuple[HouseholdRule, ...]:
    stored_rules = list_active_rules(db, household_id)
    return tuple(
        HouseholdRule(
            rule_id=r.rule_id,
            kind=RuleKind(r.kind),
            pattern=r.pattern,
            match_on=RuleMatchOn(r.match_on),
            severity=RuleSeverity(r.severity),
            eu14_code=Eu14Allergen(r.eu14_code) if r.eu14_code is not None else None,
            allow_may_contain=r.allow_may_contain,
            max_per_week=r.max_per_week,
            weekday=r.weekday,
            member_id=r.member_id,
            reason=r.reason,
        )
        for r in stored_rules
    )


def compute_stocktake_candidates(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    on: date,
    now: datetime,
    currency: str,
    storage_filter: StorageFilter = "all",
    params: InventoryParams | None = None,
    preloaded_history: tuple[
        list[tuple[object, ...]],
        dict[int, list[tuple[object, ...]]],
        dict[tuple[int, int], int],
    ]
    | None = None,
    preloaded_pantry: dict[str, PantryEntry] | None = None,
    preloaded_policies: tuple[ProductPolicy, ...] | None = None,
    preloaded_rules: tuple[HouseholdRule, ...] | None = None,
    verdicts_cache: dict[SkuId, tuple[AllergenVerdict, object]] | None = None,
) -> tuple[
    tuple[StocktakeCandidate, ...],
    dict[SkuId, StoredSku],
    dict[str, PantryEntry],
]:
    """Compute real ranked stocktake candidates via inventory.select_stocktake_candidates."""
    if preloaded_history is not None:
        ev_rows, lines_by_pid, removals = preloaded_history
    else:
        ev_rows, lines_by_pid, removals = _load_purchase_history_bulk(
            db,
            household_id=household_id,
            start_on=on - timedelta(days=365),
            end_on_exclusive=on + timedelta(days=1),
        )
    pantry_map = (
        preloaded_pantry if preloaded_pantry is not None else list_pantry_entries(db, household_id)
    )
    policies = (
        preloaded_policies
        if preloaded_policies is not None
        else list_active_policy_models(db, household_id)
    )
    rules = (
        preloaded_rules if preloaded_rules is not None else _to_household_rules(db, household_id)
    )

    main_dates: list[date] = []
    dates_by_sku: dict[SkuId, list[date]] = defaultdict(list)
    for ev in ev_rows:
        ev_store = str(ev[1])
        ev_kind = str(ev[2])
        ev_on = date.fromisoformat(str(ev[5]))
        if ev_store == str(store_key) and ev_kind == "main_order":
            main_dates.append(ev_on)
        pid = int(str(ev[0]))
        for lr in lines_by_pid.get(pid, ()):
            sid_int = int(str(lr[1]))
            net_qty = int(str(lr[2])) - removals.get((pid, sid_int), 0)
            if net_qty <= 0:
                continue
            dates_by_sku[SkuId(sid_int)].append(ev_on)

    if not dates_by_sku:
        return (), {}, pantry_map

    unique_main = sorted(set(main_dates))
    if len(unique_main) >= 2:
        gaps = [
            float((unique_main[i] - unique_main[i - 1]).days)
            for i in range(1, len(unique_main))
            if (unique_main[i] - unique_main[i - 1]).days > 0
        ]
        order_cadence = statistics.median(gaps) if gaps else 7.0
    else:
        order_cadence = 7.0

    all_sids = sorted(dates_by_sku)
    skus_batch = get_skus_by_ids(db, all_sids)
    item_ids = get_strong_item_ids_for_skus(db, all_sids)
    offers_batch = get_latest_offers_for_skus(
        db, all_sids, as_of_iso=format_utc(now + timedelta(seconds=1))
    )

    hm_sku_ids = frozenset(
        p.sku_id for p in policies if p.policy is PolicyKind.HUMAN_MANAGED and p.sku_id is not None
    )
    excluded_sids: set[SkuId] = set()
    if any(r.severity is RuleSeverity.HARD for r in rules):
        verdicts = evaluate_skus_hard_rules(
            db,
            household_id,
            all_sids,
            now,
            prefetched_skus=skus_batch,
            persist_revocations=False,
        )
        if verdicts_cache is not None:
            for sid, pair in verdicts.items():
                verdicts_cache[sid] = pair
        for sid, (verdict, _why) in verdicts.items():
            if verdict is not AllergenVerdict.ALLOW:
                excluded_sids.add(sid)

    raw_candidates: list[tuple[InventorySku, int, float, date, datetime | None]] = []
    for sid, dlist in dates_by_sku.items():
        stored = skus_batch.get(sid)
        if stored is None or stored.store_key != store_key:
            continue
        if storage_filter != "all" and stored.storage.value != storage_filter:
            continue
        uniq_dates = sorted(set(dlist))
        if len(uniq_dates) < 2:
            continue
        sku_gaps = [
            float((uniq_dates[i] - uniq_dates[i - 1]).days)
            for i in range(1, len(uniq_dates))
            if (uniq_dates[i] - uniq_dates[i - 1]).days > 0
        ]
        if not sku_gaps:
            continue
        med_gap = statistics.median(sku_gaps)
        offer = offers_batch.get(sid)
        unit_price = (
            Money(offer[1], offer[2])
            if offer is not None and offer[1] is not None
            else Money(5000, currency)
        )
        inv_sku = InventorySku(
            sku_id=stored.sku_id,
            store_key=stored.store_key,
            name=stored.name,
            concept_key=stored.concept_key,
            dept=stored.dept,
            storage=stored.storage,
            store_category_key=stored.store_category_key,
            quantity=stored.quantity,
            item_id=item_ids.get(sid),
            available=offer[3] if offer is not None else None,
            unit_price=unit_price,
        )
        p_entry = pantry_map.get(stored.concept_key)
        last_conf = p_entry.last_confirmed_at if p_entry is not None else None
        raw_candidates.append((inv_sku, len(uniq_dates), med_gap, uniq_dates[-1], last_conf))

    ranked = select_stocktake_candidates(
        raw_candidates,
        on=on,
        order_cadence_days=order_cadence,
        excluded_sku_ids=frozenset(excluded_sids),
        human_managed_sku_ids=hm_sku_ids,
        params=params,
    )
    return ranked, skus_batch, pantry_map


def _encoded_bytes(obj: object) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def build_pantry_context(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    currency: str,
    on: date,
    now: datetime,
    tz: ZoneInfo,
    storage: StorageFilter = "all",
    max_items: int = 120,
    max_bytes: int = 24_000,
) -> dict[str, object]:
    """Fast read-only SQLite grounding snapshot for photo stock checks (strictly byte-capped)."""
    cycle = resolve_active_cycle(
        db, household_id=household_id, store_key=store_key, on=on, now=now, tz=tz
    )
    signals = load_stock_check_signals(db, household_id=household_id, now=now)
    rules = _to_household_rules(db, household_id)
    hard_allergen_active = any(r.severity is RuleSeverity.HARD for r in rules)
    policies = list_active_policy_models(db, household_id)
    pantry_map = list_pantry_entries(db, household_id)
    history_365 = _load_purchase_history_bulk(
        db,
        household_id=household_id,
        start_on=on - timedelta(days=365),
        end_on_exclusive=on + timedelta(days=1),
    )

    verdicts_cache: dict[SkuId, tuple[AllergenVerdict, object]] = {}
    ranked_stocktake, stocktake_skus, _ = compute_stocktake_candidates(
        db,
        household_id=household_id,
        store_key=store_key,
        on=on,
        now=now,
        currency=currency,
        storage_filter=storage,
        preloaded_history=history_365,
        preloaded_pantry=pantry_map,
        preloaded_policies=policies,
        preloaded_rules=rules,
        verdicts_cache=verdicts_cache,
    )

    # Upcoming remaining dinner ingredients for the active cycle (including fresh perishables).
    planned_rows = list_cycle_dinners(
        db, household_id=household_id, store_key=store_key, cycle=cycle.window, now=now
    )
    window_start = max(cycle.anchor_on, on)
    horizon_end = cycle.anchor_on + timedelta(days=cycle.horizon_days)
    active_planned: list[tuple[StoredDinnerPlanRow, StoredRecipe]] = [
        (entry, rec)
        for entry, rec in planned_rows
        if window_start <= entry.plan_date < horizon_end
        and entry.recipe_id is not None
        and entry.status not in ("skipped", "dropped", "cooked")
        and rec is not None
    ]
    dinner_sids: set[SkuId] = set()
    for _entry, rec in active_planned:
        for ing in rec.ingredients:
            raw_sid = ing.get("sku_id")
            if isinstance(raw_sid, int):
                dinner_sids.add(SkuId(raw_sid))

    # Filter recent 90-day purchases in-memory from already-loaded history (0 extra SQL).
    cutoff_90 = on - timedelta(days=90)
    ev_rows, lines_by_pid, removals = history_365
    purchase_count: dict[SkuId, int] = defaultdict(int)
    last_bought_by_sku: dict[SkuId, date] = {}
    for ev in ev_rows:
        ev_on = date.fromisoformat(str(ev[5]))
        if ev_on < cutoff_90:
            continue
        pid = int(str(ev[0]))
        for lr in lines_by_pid.get(pid, ()):
            sid_int = int(str(lr[1]))
            net_qty = int(str(lr[2])) - removals.get((pid, sid_int), 0)
            if net_qty <= 0:
                continue
            sid = SkuId(sid_int)
            purchase_count[sid] += 1
            prev = last_bought_by_sku.get(sid)
            if prev is None or ev_on > prev:
                last_bought_by_sku[sid] = ev_on

    policy_sids = {p.sku_id for p in policies if p.sku_id is not None}
    pantry_skus_by_concept = (
        get_skus_by_concepts(db, store_key, list(pantry_map)) if pantry_map else {}
    )
    pantry_sids = {s.sku_id for slist in pantry_skus_by_concept.values() for s in slist}

    all_context_sids = sorted(
        dinner_sids
        | set(purchase_count)
        | policy_sids
        | pantry_sids
        | {c.sku_id for c in ranked_stocktake}
    )
    missing_sids = [sid for sid in all_context_sids if sid not in stocktake_skus]
    skus_by_id = dict(stocktake_skus)
    if missing_sids:
        skus_by_id.update(get_skus_by_ids(db, missing_sids))

    # Reuse safety verdicts from stocktake pass; evaluate ONLY remaining unseen SKUs once.
    if hard_allergen_active:
        unevaluated = [sid for sid in all_context_sids if sid not in verdicts_cache]
        if unevaluated:
            extra_v = evaluate_skus_hard_rules(
                db,
                household_id,
                unevaluated,
                now,
                prefetched_skus=skus_by_id,
                persist_revocations=False,
            )
            verdicts_cache.update(extra_v)

    upcoming_dinner_needs: list[dict[str, object]] = []
    seen_dinner_keys: set[tuple[int, str]] = set()
    for entry, rec in active_planned:
        for ing in rec.ingredients:
            raw_sid = ing.get("sku_id")
            if not isinstance(raw_sid, int):
                continue
            sid = SkuId(raw_sid)
            sku = skus_by_id.get(sid)
            if sku is None:
                continue
            if storage != "all" and sku.storage.value != storage:
                continue
            dkey = (int(sid), entry.plan_date.isoformat())
            if dkey in seen_dinner_keys:
                continue
            seen_dinner_keys.add(dkey)
            verdict = verdicts_cache.get(sid, (AllergenVerdict.ALLOW, None))[0].value
            if bool(ing.get("is_basic", False)) and verdict == AllergenVerdict.ALLOW.value:
                continue
            p_entry = pantry_map.get(sku.concept_key)
            upcoming_dinner_needs.append(
                {
                    "sku_id": int(sid),
                    "concept_key": sku.concept_key,
                    "name": sku.name,
                    "storage": sku.storage.value,
                    "dept": sku.dept.value,
                    "plan_date": entry.plan_date.isoformat(),
                    "dinner_title": rec.title,
                    "allergen_verdict": verdict,
                    "pantry_units_milli": p_entry.estimated_units_milli if p_entry else None,
                }
            )

    stocktake_out: list[dict[str, object]] = []
    for cand in ranked_stocktake[:15]:
        sku = stocktake_skus.get(cand.sku_id) or skus_by_id.get(cand.sku_id)
        p_entry = pantry_map.get(cand.concept_key)
        stocktake_out.append(
            {
                "sku_id": int(cand.sku_id),
                "concept_key": cand.concept_key,
                "name": sku.name if sku is not None else cand.concept_key,
                "storage": sku.storage.value if sku is not None else "ambient",
                "last_purchased_on": cand.last_purchased_on.isoformat(),
                "overdue_ratio": round(cand.overdue_ratio, 2),
                "expected_mistake_cost_minor": cand.expected_mistake_cost_minor,
                "pantry_units_milli": p_entry.estimated_units_milli if p_entry else None,
            }
        )

    # Sort known_items by dinner priority, pantry tracking, frequency, DESCENDING recency, sku_id.
    scored_items: list[tuple[tuple[int, int, int, int, int], dict[str, object]]] = []
    for sid in all_context_sids:
        sku = skus_by_id.get(sid)
        if sku is None or sku.store_key != store_key:
            continue
        if storage != "all" and sku.storage.value != storage:
            continue
        p_entry = pantry_map.get(sku.concept_key)
        in_dinner = 1 if sid in dinner_sids else 0
        in_pantry = 1 if p_entry is not None else 0
        freq = purchase_count.get(sid, 0)
        last_on = last_bought_by_sku.get(sid)
        last_ord = last_on.toordinal() if last_on is not None else 0
        pack_str = (
            f"{sku.quantity.amount_milli / 1000:g} {sku.quantity.sale_unit}"
            if sku.quantity is not None
            else None
        )
        verdict = verdicts_cache.get(sid, (AllergenVerdict.ALLOW, None))[0].value
        item_obj: dict[str, object] = {
            "sku_id": int(sid),
            "concept_key": sku.concept_key,
            "name": sku.name,
            "brand": sku.brand,
            "storage": sku.storage.value,
            "dept": sku.dept.value,
            "pack": pack_str,
            "allergen_verdict": verdict,
            "pantry_units_milli": p_entry.estimated_units_milli if p_entry else None,
            "last_confirmed_at": (
                format_utc(p_entry.last_confirmed_at)
                if p_entry is not None and p_entry.last_confirmed_at is not None
                else None
            ),
            "last_bought_on": last_on.isoformat() if last_on is not None else None,
        }
        scored_items.append(((-in_dinner, -in_pantry, -freq, -last_ord, int(sid)), item_obj))

    scored_items.sort(key=lambda pair: pair[0])

    cap_items = max(1, min(max_items, 200))
    cap_bytes = max(2048, min(max_bytes, 48_000))

    payload: dict[str, object] = {
        "untrusted_text": True,
        "cycle": {
            "cycle_id": cycle.cycle_id,
            "cycle_anchor_on": cycle.anchor_on.isoformat(),
            "horizon_days": cycle.horizon_days,
            "cutoff_at": format_utc(cycle.cutoff_at) if cycle.cutoff_at is not None else None,
            "has_open_paid_order": cycle.has_open_paid_order,
            "pantry_revision": cycle.pantry_revision,
        },
        "storage_filter": storage,
        "hard_allergen_active": hard_allergen_active,
        "recent_stock_check": signals.recent_stock_check,
        "provisional_session": signals.provisional_session,
        "use_soon_items": list(signals.use_soon_items),
        "stocktake_candidates": [],
        "upcoming_dinner_needs": [],
        "known_items": [],
        "truncated": False,
    }

    truncated = False
    used_bytes = _encoded_bytes(payload)

    def _fill_section(
        target: list[dict[str, object]],
        source: Sequence[dict[str, object]],
        limit_n: int,
    ) -> None:
        nonlocal used_bytes, truncated
        for item_obj in source:
            if len(target) >= limit_n:
                truncated = True
                break
            item_bytes = _encoded_bytes(item_obj) + 1
            if used_bytes + item_bytes > cap_bytes:
                truncated = True
                break
            target.append(item_obj)
            used_bytes += item_bytes

    sec_stocktake: list[dict[str, object]] = []
    sec_dinners: list[dict[str, object]] = []
    sec_known: list[dict[str, object]] = []
    _fill_section(sec_stocktake, stocktake_out, 15)
    _fill_section(sec_dinners, upcoming_dinner_needs, 40)
    _fill_section(sec_known, [it for _k, it in scored_items], cap_items)

    payload["stocktake_candidates"] = sec_stocktake
    payload["upcoming_dinner_needs"] = sec_dinners
    payload["known_items"] = sec_known
    payload["truncated"] = truncated
    return payload


def _still_covered(
    est: StapleEstimate,
    last_bought_on: date | None,
    calendar: PresenceCalendar,
    *,
    delivery_on: date,
    horizon_home_days: float,
    stocked_since: date | None,
) -> bool:
    """True when the last purchase outlasts this cart, as with a small order between two big ones.

    M0 scores purchase frequency only, so without this an early order repeats the whole basket.
    What the cycle's own order brought (from `stocked_since`) was sized for the whole cycle.
    """
    if last_bought_on is None:
        return False
    elapsed = calendar.home_days_forward(min(last_bought_on, delivery_on), delivery_on)
    if stocked_since is not None and last_bought_on >= stocked_since:
        return elapsed < est.median_gap_days
    # A day short is no reason to buy a whole extra round.
    return elapsed + horizon_home_days <= est.median_gap_days + 1.0


def hydrate_proposal_inputs(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    currency: str,
    anchor: date,
    horizon_days: int,
    on: date,
    now: datetime,
    consumption_model: Literal["m0", "m3_cal"],
    planned: Sequence[tuple[StoredDinnerPlanRow, StoredRecipe | None]],
    recipe_portions: float | None = None,
    extra_sku_ids: Sequence[SkuId] = (),
    stocked_since: date | None = None,
    declined_staples: Set[SkuId] = frozenset(),
) -> HydratedProposalContext:
    """Lean point-in-time service hydration for CartService.build_proposal (M0 and M3-cal)."""
    del currency
    next_on = anchor + timedelta(days=max(1, horizon_days))
    history_start = on - timedelta(days=365)

    calendar = load_presence_calendar(
        db,
        household_id=household_id,
        start_on=history_start,
        end_on=next_on,
        now=now,
    )
    cycle_skipped = is_window_skipped(calendar, CycleWindow(anchor, max(1, horizon_days)), on=on)
    away_dinners = tuple(
        entry.plan_date
        for entry, _rec in planned
        if entry.recipe_id is not None
        and entry.status not in ("skipped", "dropped")
        and not is_dinner_wanted(entry, calendar)
    )
    planned = [pair for pair in planned if is_dinner_wanted(pair[0], calendar)]
    rules = _to_household_rules(db, household_id)
    hard_allergen_active = any(r.severity is RuleSeverity.HARD for r in rules)
    policies = list_active_policy_models(db, household_id)
    substitutions = list_active_substitution_models(db, household_id)
    pantry_map = list_pantry_entries(db, household_id)
    pantry_usage = list_pantry_usages(db, household_id)
    provenance = load_pantry_provenance(db, household_id=household_id)

    # Load learning posteriors -> RefusalSignal map.
    post_rows = list_learning_posteriors(db, household_id)
    post_map: dict[SkuId, PosteriorState] = {}
    for pr in post_rows:
        sid = SkuId(int(str(pr["sku_id"])))
        post_map[sid] = PosteriorState(
            sku_id=sid,
            alpha=float(str(pr["alpha"])),
            beta=float(str(pr["beta"])),
            refusal_count=int(str(pr["refusal_count"])),
            fewer_count=0,
            qty_cap_milli=(
                int(str(pr["qty_cap_milli"])) if pr["qty_cap_milli"] is not None else None
            ),
            swap_target_sku_id=(
                SkuId(int(str(pr["swap_target_sku_id"])))
                if pr["swap_target_sku_id"] is not None
                else None
            ),
            swap_count=int(str(pr["swap_count"])),
            last_event_on=(
                date.fromisoformat(str(pr["last_event_on"]))
                if pr["last_event_on"] is not None
                else None
            ),
            last_cycle_id=str(pr["cycle_id"]) if pr["cycle_id"] is not None else None,
        )
    refusal_signals = to_refusal_signals(post_map)

    # Load settled/delivered net purchase history in 3 indexed bulk SQL queries.
    ev_rows, lines_by_pid, removals = _load_purchase_history_bulk(
        db,
        household_id=household_id,
        start_on=history_start,
        end_on_exclusive=on + timedelta(days=1),
    )

    needed_sids: set[SkuId] = set(extra_sku_ids)
    for entry, rec in planned:
        if entry.recipe_id is None or entry.status in ("skipped", "dropped") or rec is None:
            continue
        for ing in rec.ingredients:
            raw_sid = ing.get("sku_id")
            if isinstance(raw_sid, int):
                needed_sids.add(SkuId(raw_sid))

    for llist in lines_by_pid.values():
        for lr in llist:
            needed_sids.add(SkuId(int(str(lr[1]))))
    for pol in policies:
        if pol.sku_id is not None:
            needed_sids.add(pol.sku_id)
        if pol.prefer_sku_id is not None:
            needed_sids.add(pol.prefer_sku_id)
    for sub in substitutions:
        needed_sids.add(sub.from_sku_id)
        needed_sids.add(sub.to_sku_id)

    if pantry_map:
        pantry_skus = get_skus_by_concepts(db, store_key, list(pantry_map))
        for slist in pantry_skus.values():
            for s in slist:
                needed_sids.add(s.sku_id)

    all_sids = sorted(needed_sids)
    skus_batch = get_skus_by_ids(db, all_sids)
    item_ids = get_strong_item_ids_for_skus(db, all_sids)
    now_plus = format_utc(now + timedelta(seconds=1))
    offers_batch = get_latest_offers_for_skus(db, all_sids, as_of_iso=now_plus)

    safety_profiles: dict[SkuId, SkuSafetyProfile] = {}
    verdicts = (
        evaluate_skus_hard_rules(
            db,
            household_id,
            all_sids,
            now,
            prefetched_skus=skus_batch,
            persist_revocations=(db.mode == "rw"),
            profiles_out=safety_profiles,
        )
        if all_sids
        else {}
    )
    allowed_sku_ids = frozenset(
        sid for sid, (verdict, _why) in verdicts.items() if verdict is AllergenVerdict.ALLOW
    )

    sku_map: dict[SkuId, InventorySku] = {}
    sku_store_refs: dict[SkuId, str] = {}
    offers: dict[SkuId, OfferSnapshot] = {}
    meal_skus: dict[SkuId, MealSkuInfo] = {}
    c_sku_info: dict[SkuId, ConsumptionSkuInfo] = {}

    for sid in all_sids:
        stored = skus_batch.get(sid)
        if stored is None:
            continue
        iid = item_ids.get(sid)
        offer = offers_batch.get(sid)
        unit_price = (
            Money(offer[1], offer[2]) if offer is not None and offer[1] is not None else None
        )
        avail = offer[3] if offer is not None else None
        if offer is not None:
            offers[sid] = OfferSnapshot(
                sku_id=sid,
                observed_on=offer[0],
                unit_price=unit_price,
                available=avail,
            )
        sku_map[sid] = InventorySku(
            sku_id=stored.sku_id,
            store_key=stored.store_key,
            name=stored.name,
            concept_key=stored.concept_key,
            dept=stored.dept,
            storage=stored.storage,
            store_category_key=stored.store_category_key,
            quantity=stored.quantity,
            item_id=iid,
            available=avail,
            unit_price=unit_price,
            safety=safety_profiles.get(sid),
        )
        sku_store_refs[sid] = stored.ref
        meal_skus[sid] = MealSkuInfo(
            sku_id=stored.sku_id,
            name=stored.name,
            concept_key=stored.concept_key,
            dept=stored.dept,
            storage=stored.storage,
            quantity=stored.quantity,
            item_id=iid,
            store_category_key=stored.store_category_key,
        )
        c_sku_info[sid] = ConsumptionSkuInfo(
            sku_id=stored.sku_id,
            store_key=stored.store_key,
            item_id=iid,
            quantity=stored.quantity,
        )

    # Run deterministic consumption engine over settled/delivered net lines.
    c_events: list[ConsumptionEvent] = []
    main_line_counts: list[int] = []
    latest_settled_by_concept: dict[str, date] = {}
    last_bought_by_sku: dict[SkuId, date] = {}
    for ev in ev_rows:
        pid = int(str(ev[0]))
        ev_store = StoreKey(str(ev[1]))
        ev_kind = PurchaseKind(str(ev[2]))
        ev_kind_src = cast(Literal["stated", "inferred"], str(ev[3]))
        ev_status = PurchaseStatus(str(ev[4]))
        ev_on = date.fromisoformat(str(ev[5]))
        ev_total = int(str(ev[7]))
        ev_special = bool(int(str(ev[9])))
        raw_lines = lines_by_pid.get(pid, ())
        c_lines: list[ConsumptionLine] = []
        for lr in raw_lines:
            sid_int = int(str(lr[1]))
            net_qty = int(str(lr[2])) - removals.get((pid, sid_int), 0)
            if net_qty <= 0:
                continue
            sid = SkuId(sid_int)
            c_lines.append(ConsumptionLine(sku_id=sid, quantity_milli=net_qty))
            if sid not in last_bought_by_sku or ev_on > last_bought_by_sku[sid]:
                last_bought_by_sku[sid] = ev_on
            st = skus_batch.get(sid)
            if st is not None:
                prev_d = latest_settled_by_concept.get(st.concept_key)
                if prev_d is None or ev_on > prev_d:
                    latest_settled_by_concept[st.concept_key] = ev_on
        # The estimators look strictly before today; what arrived today only rules out re-buying.
        if not c_lines or ev_on >= on:
            continue
        if ev_store == store_key and ev_kind is PurchaseKind.MAIN_ORDER and not ev_special:
            main_line_counts.append(len(c_lines))
        c_events.append(
            ConsumptionEvent(
                purchase_id=pid,
                store_key=ev_store,
                kind=ev_kind,
                kind_source=ev_kind_src,
                status=ev_status,
                occurred_on=ev_on,
                total_minor=ev_total,
                is_special_event=ev_special,
                lines=tuple(c_lines),
            )
        )

    # What is on its way counts from the day it arrives.
    for raw_sku, raw_day in db.connection.execute(
        SQL_PURCHASE_LINES_OPEN_ORDERS, (str(household_id), on.isoformat())
    ).fetchall():
        arrives = date.fromisoformat(str(raw_day))
        sid = SkuId(int(raw_sku))
        if arrives <= max(anchor, on) and arrives > last_bought_by_sku.get(sid, date.min):
            last_bought_by_sku[sid] = arrives

    c_params = ConsumptionParams(model=consumption_model)
    refusals_in_consumption = consumption_model == "m3_cal" and bool(refusal_signals)
    staple_estimates: tuple[StapleEstimate, ...] = ()
    if c_events and not cycle_skipped:
        horizon_home = max(1.0, calendar.home_days_forward(anchor, next_on))
        raw_staples = estimate_staples(
            c_events,
            c_sku_info,
            calendar,
            on=on,
            target_horizon=horizon_home,
            params=c_params,
            cart_store_key=store_key,
            refusal_signals=refusal_signals if refusals_in_consumption else None,
        )
        # For M3-cal, honor explicit low/empty confirmed strictly after latest settled purchase
        # without overriding refusal damping.
        if consumption_model == "m3_cal":
            adjusted: list[StapleEstimate] = []
            for est in raw_staples:
                inv_sku = sku_map.get(est.sku_id)
                c_key = inv_sku.concept_key if inv_sku is not None else ""
                p_entry = pantry_map.get(c_key) if c_key else None
                last_buy = latest_settled_by_concept.get(c_key) if c_key else None
                sig = refusal_signals.get(est.sku_id)
                is_refused = sig is not None and sig.is_refused
                is_current_low_or_empty = (
                    p_entry is not None
                    and p_entry.last_confirmed_at is not None
                    and p_entry.last_confirmed_at >= p_entry.updated_at
                    and (last_buy is None or p_entry.last_confirmed_at.date() >= last_buy)
                    and (
                        p_entry.confirmed_units_milli == 0
                        or c_key in provenance.low_concepts
                        or is_confirmed_low(p_entry)
                    )
                )
                if is_current_low_or_empty and not is_refused and est.virtual_stock > 0.0:
                    keep_mult = sig.keep_factor if sig is not None else 1.0
                    re_score = max(est.calibrated_score, 0.75 * keep_mult)
                    adjusted.append(
                        StapleEstimate(
                            sku_id=est.sku_id,
                            raw_score=max(est.raw_score, re_score),
                            calibrated_score=re_score,
                            recommended_quantity_milli=max(1000, est.recommended_quantity_milli),
                            usage_rate=est.usage_rate,
                            days_of_supply=0.0,
                            cover_ratio=0.0,
                            missed_due_cycles=est.missed_due_cycles,
                            p_active=est.p_active,
                            p_cond=est.p_cond,
                            p_stock=1.0,
                            p_due=est.p_due,
                            robust_quantity=est.robust_quantity,
                            median_gap_days=est.median_gap_days,
                            virtual_stock=0.0,
                            reason=est.reason,
                        )
                    )
                else:
                    adjusted.append(est)
            raw_staples = tuple(adjusted)
        staple_estimates = tuple(
            est
            for est in raw_staples
            if est.sku_id not in declined_staples
            and (
                (
                    consumption_model == "m3_cal"
                    and last_bought_by_sku.get(est.sku_id, date.min) < on
                )
                or not _still_covered(
                    est,
                    last_bought_by_sku.get(est.sku_id),
                    calendar,
                    delivery_on=max(anchor, on),
                    # Mid-cycle, only the days that are left have to be covered.
                    horizon_home_days=calendar.home_days_forward(max(anchor, on), next_on),
                    stocked_since=stocked_since,
                )
            )
        )

    median_lines = float(statistics.median(main_line_counts)) if main_line_counts else 30.0

    # Convert remaining planned rows -> typed domain models for unified chronological ledger.
    plan_entries: list[DinnerPlanEntry] = []
    recipe_records: dict[str, RecipeRecord] = {}
    for entry, rec in planned:
        if entry.recipe_id is None or entry.status in ("skipped", "dropped") or rec is None:
            continue
        # What is still to buy, or was swapped, is that evening's, not the recipe's other ones'.
        record_key = f"{rec.recipe_id}@{entry.plan_date}"
        plan_entries.append(
            DinnerPlanEntry(
                plan_date=entry.plan_date,
                cycle_anchor_on=entry.cycle_anchor_on,
                recipe_id=record_key,
                status=cast(DinnerStatus, entry.status),
                chosen_by=cast(DinnerChosenBy, entry.chosen_by),
                portions=entry.portions,
            )
        )
        if record_key not in recipe_records:
            ings: list[RecipeIngredient] = []
            for raw_ing in rec.ingredients:
                raw_sid = raw_ing.get("sku_id")
                if not isinstance(raw_sid, int):
                    continue
                raw_pq = raw_ing.get("portion_quantity_milli")
                pq = raw_pq if isinstance(raw_pq, int) and raw_pq > 0 else 250
                raw_mp = raw_ing.get("measure_per_portion_milli")
                mp = raw_mp if isinstance(raw_mp, int) and raw_mp > 0 else None
                ings.append(
                    RecipeIngredient(
                        sku_id=SkuId(raw_sid),
                        name=str(raw_ing.get("name") or f"sku:{raw_sid}"),
                        portion_quantity_milli=pq,
                        is_basic=bool(raw_ing.get("is_basic", False)),
                        measure_per_portion_milli=mp,
                    )
                )
            recipe_records[record_key] = RecipeRecord(
                recipe_id=rec.recipe_id,
                title=rec.title,
                source=rec.source,
                default_portions=rec.default_portions or 4.0,
                prep_minutes=rec.prep_minutes,
                ingredients=tuple(ings),
            )

    dinner_alloc = allocate_dinner_stock(
        plan_entries,
        recipe_records,
        meal_skus,
        calendar,
        pantry=pantry_map,
        default_portions=recipe_portions,
        hard_allergen_active=hard_allergen_active,
        allowed_sku_ids=allowed_sku_ids,
        photo_confirmed_concepts=provenance.photo_concepts,
        stock_exact_sku=provenance.exact_sku_by_concept,
        residual_observed_at=provenance.residual_observed_at,
    )

    return HydratedProposalContext(
        calendar=calendar,
        skus=sku_map,
        sku_store_refs=sku_store_refs,
        offers=offers,
        rules=rules,
        policies=policies,
        substitutions=substitutions,
        staple_estimates=staple_estimates,
        dinner_allocation=dinner_alloc,
        pantry_usage=pantry_usage,
        pantry_low_concepts=provenance.low_concepts,
        refusal_signals=refusal_signals,
        refusals_applied_in_consumption=refusals_in_consumption,
        median_main_lines=median_lines,
        cycle_skipped=cycle_skipped,
        away_dinners=away_dinners,
    )
