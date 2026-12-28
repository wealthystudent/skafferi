# SPDX-License-Identifier: Apache-2.0

"""CartService & ProviderCartGateway: composer, apply_cart seam, slots, amend, and card views."""

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime, timedelta
from typing import Literal, cast

from skafferi.cart_sync.apply import apply_cart, plan_amend_order, take_back
from skafferi.cart_sync.budget_watch import (
    BudgetWatchResult,
    BudgetWatchState,
    evaluate_budget_watch,
)
from skafferi.cart_sync.diff import CYCLE_ENDED_SHARE
from skafferi.cart_sync.ports import AmendOrderRequest, ApplyCartContext
from skafferi.clock import format_utc, parse_utc
from skafferi.composer.budget import line_total_minor
from skafferi.composer.models import (
    CartProposal,
    HumanEditSnapshot,
)
from skafferi.composer.pipeline import ComposeInputs, compose_basket
from skafferi.identity.allergens import AllergenVerdict
from skafferi.identity.cart_contract import (
    AppliedCartDelta,
    ApplyCartResult,
    CartBlocker,
    CartGatewayError,
    CartWritePlan,
    DesiredCartLine,
    LimitsSnapshot,
    LiveCartLine,
    LiveCartState,
    PrincipalAuthority,
)
from skafferi.identity.household import Provenance
from skafferi.identity.ids import HouseholdId, SkuId, StoreKey
from skafferi.identity.money import Money
from skafferi.identity.reason import Reason
from skafferi.identity.taxonomy import CategoryMapping, Dept, RawCategoryContext, Storage
from skafferi.inventory import InventoryParams, project_pantry
from skafferi.learning.ramp import compute_confidence_ramp
from skafferi.locale import get_locale
from skafferi.meals.recipe_card import (
    CARD_FORMAT,
    CardFormatError,
    allergy_issues,
    parse_card,
    show_card,
)
from skafferi.providers.context import ProviderHandle
from skafferi.providers.errors import ProviderAuthError, ProviderError
from skafferi.providers.models import CartLineTarget, ProviderCart, ProviderProduct
from skafferi.services.cycles import (
    DEFAULT_HORIZON_DAYS,
    EARLY_DELIVERY_DAYS,
    MAX_HORIZON_DAYS,
    SIGNAL_PROPOSAL_INPUTS,
    CycleWindow,
    cycle_inputs_revision,
    default_horizon_days,
    is_dinner_wanted,
    list_cycle_dinners,
    list_declined_staples,
    list_live_cycles,
    list_week_dinners,
    list_weekly_orders,
    load_presence_calendar,
    planned_portions,
    usual_portions,
)
from skafferi.services.guards import ServiceError, ServiceGuards
from skafferi.services.stock_check import (
    ActiveCycleInfo,
    compute_cycle_input_fingerprint,
    compute_stocktake_candidates,
    hydrate_proposal_inputs,
    resolve_active_cycle,
)
from skafferi.services.views import (
    AutoLessonView,
    CartChangeView,
    CartSummaryView,
    RecipeIngredientView,
    RecipeView,
    StockCheckItemView,
    StockCheckView,
    SwapOptionView,
    SwapPickerView,
    WeekDayView,
    WeekView,
    map_dinner_plan_status,
)
from skafferi.store.cart_repo import (
    SqliteCartSyncStore,
    StoredProposal,
    StoredSku,
    evaluate_skus_hard_rules,
    get_cart_proposal,
    get_latest_applied_write_ledger,
    get_latest_cart_proposal,
    get_latest_cart_proposal_id,
    get_latest_offers_for_skus,
    get_order_amendment,
    get_sku_by_id,
    get_sku_by_ref,
    get_skus_by_ids,
    get_write_ledger_entry,
    mark_proposal_applied,
    save_cart_proposal,
    upsert_order_amendment,
    upsert_sku_record,
)
from skafferi.store.db import Database
from skafferi.store.domain_repo import (
    StoredDinnerPlanRow,
    StoredRecipe,
    get_active_schedule_override,
    get_dinner_plan_with_recipe,
    get_latest_dinner_plan_updated_at,
    get_latest_implicit_signal_by_anchor,
    get_latest_written_recipe,
    get_recipe,
    insert_implicit_signal,
    list_active_rules,
    list_active_settings,
    list_dinner_plan_with_recipes_cycle,
    list_pantry_rows,
    list_recent_scorecards,
    list_unshown_lessons,
    upsert_household_setting,
    upsert_inbox_item,
)
from skafferi.store.poll_state import load_poll_record, save_poll_state
from skafferi.store.recipe_cards import hard_rule_specs
from skafferi.store.sql import (
    SQL_CART_BASELINE_LIST,
    SQL_CART_PROPOSAL_LATEST_APPLIED,
    SQL_HUMAN_CART_EDITS_LIST,
    SQL_OFFER_OBSERVATION_LATEST_AS_OF,
    SQL_OFFER_OBSERVATION_UPSERT,
    SQL_PANTRY_LATEST_UPDATED,
    SQL_PURCHASE_EVENT_GET_BY_REF,
    SQL_PURCHASE_EVENT_LIST_ACTIVE_OPEN,
    SQL_PURCHASE_EVENT_NEXT_OPEN_CUTOFF,
    SQL_PURCHASE_LINE_LIST_FOR_PURCHASE,
    SQL_SKU_CONCEPT_PREFIX_BY_STORE,
    SQL_SKU_FROZEN_NAMES_BY_IDS,
    SQL_SKU_SEARCH_BY_STORE,
    SQL_SKU_SIMILAR_CANDIDATES,
)
from skafferi.transport.errors import (
    AuthFailedError,
    BudgetExhaustedError,
    TransportError,
    WafChallengeError,
)
from skafferi.transport.polling import PollingPhase, PollTaskState

_WEEKDAYS_NB = ("Mandag", "Tirsdag", "Onsdag", "Torsdag", "Fredag", "Lørdag", "Søndag")
_WEEKDAYS_EN = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def _default_mapping() -> CategoryMapping:
    return CategoryMapping(
        dept=Dept.OTHER,
        storage=Storage.AMBIENT,
        storage_confidence="inferred_from_dept",
        primary_leaf_key=None,
        primary_leaf_label=None,
    )


def _ensure_sku_from_provider(
    db: Database,
    *,
    store_key: StoreKey,
    provider: ProviderHandle | None,
    product: ProviderProduct,
    on: date,
    now: datetime,
) -> StoredSku:
    if provider is not None:
        mapping = provider.category_mapper.map_category(
            RawCategoryContext(
                store_key=str(store_key),
                category_path=product.category_path,
                classifiers=product.classifiers,
                name=product.name,
            )
        )
    else:
        mapping = _default_mapping()
    stored = upsert_sku_record(
        db,
        store_key=store_key,
        ref=product.ref,
        name=product.name,
        brand=product.brand,
        gtin=product.gtin.raw if product.gtin is not None else None,
        gtin_restricted=product.gtin.is_restricted_circulation if product.gtin else False,
        mapping=mapping,
        generic_name=product.generic_name,
        is_organic=product.is_organic,
        quantity=product.quantity,
        image_url=product.image_url,
        on=on,
        now=now,
    )
    if db.mode == "rw" and (product.unit_price is not None or product.available is not None):
        now_iso = format_utc(now)
        with db.transaction() as conn:
            conn.execute(
                SQL_OFFER_OBSERVATION_UPSERT,
                (
                    int(stored.sku_id),
                    "",
                    on.isoformat(),
                    "catalogue",
                    product.unit_price.amount_minor if product.unit_price is not None else None,
                    product.unit_price.currency if product.unit_price is not None else "NOK",
                    1 if product.is_discounted else 0,
                    None if product.available is None else (1 if product.available else 0),
                    now_iso,
                    now_iso,
                ),
            )
    return stored


def _provider_cart_to_live_state(
    db: Database,
    *,
    household_id: HouseholdId,
    store_key: StoreKey,
    provider: ProviderHandle | None,
    cart: ProviderCart,
    cycle_id: str,
    on: date,
    now: datetime,
) -> LiveCartState:
    live_lines: list[LiveCartLine] = []
    # Map grouped refs first so recipe/list attributions are preserved.
    grouped_qty_by_ref: dict[str, int] = {}
    for grp in cart.groups:
        prefix = "recipe:" if grp.group_kind == "recipe" else "list:"
        group_ref = f"{prefix}{grp.group_ref}"
        for gln in grp.lines:
            sku = get_sku_by_ref(db, store_key, gln.ref)
            if sku is None:
                sku = upsert_sku_record(
                    db,
                    store_key=store_key,
                    ref=gln.ref,
                    name=gln.name,
                    brand=None,
                    gtin=None,
                    gtin_restricted=False,
                    mapping=_default_mapping(),
                    generic_name=None,
                    is_organic=False,
                    quantity=None,
                    image_url=None,
                    on=on,
                    now=now,
                )
            grouped_qty_by_ref[gln.ref] = grouped_qty_by_ref.get(gln.ref, 0) + gln.quantity_milli
            live_lines.append(
                LiveCartLine(
                    sku_id=sku.sku_id,
                    store_ref=gln.ref,
                    group_ref=group_ref,
                    quantity_milli=gln.quantity_milli,
                    unit_price_minor=gln.unit_price.amount_minor if gln.unit_price else None,
                    currency=gln.unit_price.currency if gln.unit_price else cart.currency,
                    from_recipe_id=gln.from_recipe_ref,
                    from_list_ref=gln.from_list_ref,
                    available=True,
                )
            )

    for ln in cart.lines:
        loose_qty = ln.quantity_milli - grouped_qty_by_ref.get(ln.ref, 0)
        if loose_qty <= 0:
            continue
        sku = get_sku_by_ref(db, store_key, ln.ref)
        if sku is None:
            sku = upsert_sku_record(
                db,
                store_key=store_key,
                ref=ln.ref,
                name=ln.name,
                brand=None,
                gtin=None,
                gtin_restricted=False,
                mapping=_default_mapping(),
                generic_name=None,
                is_organic=False,
                quantity=None,
                image_url=None,
                on=on,
                now=now,
            )
        live_lines.append(
            LiveCartLine(
                sku_id=sku.sku_id,
                store_ref=ln.ref,
                group_ref="",
                quantity_milli=loose_qty,
                unit_price_minor=ln.unit_price.amount_minor if ln.unit_price else None,
                currency=ln.unit_price.currency if ln.unit_price else cart.currency,
                from_recipe_id=None,
                from_list_ref=None,
                available=True,
            )
        )

    del provider
    live_lines.sort(key=lambda item: (int(item.sku_id), item.group_ref))
    snap_payload = [
        (int(ln.sku_id), ln.group_ref, ln.quantity_milli, ln.unit_price_minor) for ln in live_lines
    ]
    sha = hashlib.sha256(json.dumps(snap_payload).encode()).hexdigest()

    placed_after = SqliteCartSyncStore(db).is_ordered(household_id, store_key, cycle_id)

    return LiveCartState(
        snapshot_sha256=sha,
        lines=tuple(live_lines),
        delivery_fee_minor=(
            cart.delivery_fee.amount_minor if cart.delivery_fee is not None else None
        ),
        currency=cart.currency,
        placed_order_after_baseline=placed_after,
    )


class ProviderCartGateway:
    """CartGatewayPort adapter wrapping ProviderHandle and translating transport errors."""

    def __init__(
        self,
        *,
        db: Database,
        provider: ProviderHandle,
        cycle_id: str,
        on: date,
        now: datetime,
        fallback_delivery_fee_minor: int | None = None,
    ) -> None:
        self._db = db
        self._provider = provider
        self._cycle_id = cycle_id
        self._on = on
        self._now = now
        self._fallback_delivery_fee_minor = fallback_delivery_fee_minor

    def for_cycle(self, cycle_id: str) -> "ProviderCartGateway":
        return ProviderCartGateway(
            db=self._db,
            provider=self._provider,
            cycle_id=cycle_id,
            on=self._on,
            now=self._now,
            fallback_delivery_fee_minor=self._fallback_delivery_fee_minor,
        )

    async def read_live_cart(self, household_id: HouseholdId, store_key: StoreKey) -> LiveCartState:
        if self._provider.cart is None:
            raise CartGatewayError("unavailable", f"Provider {store_key} has no Cart facet")
        try:
            cart = await self._provider.cart.read_cart()
        except (AuthFailedError, ProviderAuthError) as exc:
            raise CartGatewayError("auth_failed", str(exc)) from exc
        except (WafChallengeError, TransportError, ProviderError) as exc:
            raise CartGatewayError("unavailable", str(exc)) from exc
        live = _provider_cart_to_live_state(
            self._db,
            household_id=household_id,
            store_key=store_key,
            provider=self._provider,
            cart=cart,
            cycle_id=self._cycle_id,
            on=self._on,
            now=self._now,
        )
        if live.delivery_fee_minor is None and self._fallback_delivery_fee_minor is not None:
            live = LiveCartState(
                snapshot_sha256=live.snapshot_sha256,
                lines=live.lines,
                delivery_fee_minor=self._fallback_delivery_fee_minor,
                currency=live.currency,
                placed_order_after_baseline=live.placed_order_after_baseline,
            )
        # Probe provider History facet when standing baseline exists so a newly placed order
        # cannot be missed between scheduled polls (Spec 04 §4.1).
        if not live.placed_order_after_baseline and self._provider.history is not None:
            baseline_rows = self._db.connection.execute(
                SQL_CART_BASELINE_LIST, (str(household_id), str(store_key), self._cycle_id)
            ).fetchall()
            if baseline_rows:
                latest_written = parse_utc(max(str(r[6]) for r in baseline_rows))
                try:
                    recent = await self._provider.history.list_purchases(
                        since=self._on - timedelta(days=7)
                    )
                except (AuthFailedError, ProviderAuthError) as exc:
                    raise CartGatewayError("auth_failed", str(exc)) from exc
                except (WafChallengeError, TransportError, ProviderError):
                    recent = ()
                for p in recent:
                    if self._is_known_order(household_id, store_key, p.external_ref):
                        # Already judged above by when it was placed, not when it arrives.
                        continue
                    if p.status.value in ("placed", "amendable", "in_flight", "delivered") and (
                        (p.occurred_at is not None and p.occurred_at > latest_written)
                        or (p.occurred_on is not None and p.occurred_on >= latest_written.date())
                    ):
                        return LiveCartState(
                            snapshot_sha256=live.snapshot_sha256,
                            lines=live.lines,
                            delivery_fee_minor=live.delivery_fee_minor,
                            currency=live.currency,
                            placed_order_after_baseline=True,
                        )
        return live

    def _is_known_order(
        self, household_id: HouseholdId, store_key: StoreKey, external_ref: str
    ) -> bool:
        return (
            self._db.connection.execute(
                SQL_PURCHASE_EVENT_GET_BY_REF, (str(household_id), str(store_key), external_ref)
            ).fetchone()
            is not None
        )

    async def check_availability_and_prices(
        self, store_key: StoreKey, sku_ids: Sequence[SkuId]
    ) -> Mapping[SkuId, tuple[bool | None, Money | None]]:
        """Require fresh live price/availability evidence so ceiling checks fail closed."""
        out: dict[SkuId, tuple[bool | None, Money | None]] = {}
        now_iso = format_utc(self._now + timedelta(seconds=1))
        for sid in sku_ids:
            sku = get_sku_by_id(self._db, sid)
            if sku is None:
                out[sid] = (None, None)
                continue
            if self._provider.catalog is not None:
                try:
                    prod = await self._provider.catalog.get_product(sku.ref)
                except (AuthFailedError, ProviderAuthError) as exc:
                    raise CartGatewayError("auth_failed", str(exc)) from exc
                except (WafChallengeError, TransportError, ProviderError):
                    # Fail closed on live catalog outage instead of using stale historical rows.
                    out[sid] = (None, None)
                    continue
                if prod is not None:
                    _ensure_sku_from_provider(
                        self._db,
                        store_key=store_key,
                        provider=self._provider,
                        product=prod,
                        on=self._on,
                        now=self._now,
                    )
                    out[sid] = (prod.available, prod.unit_price)
                else:
                    out[sid] = (None, None)
                continue
            # Only when provider lacks a Catalog facet: accept same-day observations only.
            row = self._db.connection.execute(
                SQL_OFFER_OBSERVATION_LATEST_AS_OF,
                (int(sid), "", now_iso),
            ).fetchone()
            if row is not None and str(row[2]) == self._on.isoformat():
                avail = None if row[7] is None else bool(int(row[7]))
                price = Money(int(row[4]), str(row[5])) if row[4] is not None else None
                out[sid] = (avail, price)
            else:
                out[sid] = (None, None)
        return out

    async def apply_deltas(
        self,
        household_id: HouseholdId,
        store_key: StoreKey,
        deltas: Sequence[AppliedCartDelta],
        remove_recipe_refs: Sequence[str],
    ) -> tuple[tuple[AppliedCartDelta, ...], LiveCartState, bool]:
        if self._provider.cart is None:
            raise CartGatewayError("unavailable", f"Provider {store_key} has no Cart facet")
        try:
            current_cart = await self._provider.cart.read_cart()
            current_live = _provider_cart_to_live_state(
                self._db,
                household_id=household_id,
                store_key=store_key,
                provider=self._provider,
                cart=current_cart,
                cycle_id=self._cycle_id,
                on=self._on,
                now=self._now,
            )
            live_by_key = {
                (ln.sku_id, ln.group_ref): ln.quantity_milli for ln in current_live.lines
            }
            for delta in deltas:
                row = get_sku_by_id(self._db, delta.sku_id)
                if row is None or row.store_key != store_key or row.ref != delta.store_ref:
                    raise CartGatewayError(
                        "unavailable", f"SKU {int(delta.sku_id)} does not belong to {store_key}"
                    )
                observed = live_by_key.get((delta.sku_id, delta.group_ref), 0)
                if observed != delta.expected_live_milli:
                    raise CartGatewayError("drift", f"Live cart drifted for {delta.store_ref}")

            # Remove whole recipes first, then reductions before increases.
            for r_ref in remove_recipe_refs:
                current_cart = await self._provider.cart.remove_recipe_group(r_ref)

            targets = [
                CartLineTarget(
                    ref=d.store_ref,
                    target_quantity_milli=d.after_quantity_milli,
                    expected_live_milli=d.expected_live_milli,
                    from_recipe_ref=(
                        d.group_ref.split(":", 1)[1] if d.group_ref.startswith("recipe:") else None
                    ),
                    from_list_ref=(
                        d.group_ref.split(":", 1)[1] if d.group_ref.startswith("list:") else None
                    ),
                )
                for d in deltas
            ]
            if targets:
                current_cart = await self._provider.cart.set_lines(targets)
        except CartGatewayError:
            raise
        except (AuthFailedError, ProviderAuthError) as exc:
            raise CartGatewayError("auth_failed", str(exc)) from exc
        except (WafChallengeError, TransportError, ProviderError) as exc:
            raise CartGatewayError("unavailable", str(exc)) from exc

        post_live = _provider_cart_to_live_state(
            self._db,
            household_id=household_id,
            store_key=store_key,
            provider=self._provider,
            cart=current_cart,
            cycle_id=self._cycle_id,
            on=self._on,
            now=self._now,
        )
        post_by_key = {(ln.sku_id, ln.group_ref): ln.quantity_milli for ln in post_live.lines}
        verified: list[AppliedCartDelta] = []
        all_verified = True
        for d in deltas:
            observed_after = post_by_key.get((d.sku_id, d.group_ref), 0)
            if observed_after == d.after_quantity_milli:
                verified.append(d)
            else:
                all_verified = False
                actual_delta = observed_after - d.before_quantity_milli
                if actual_delta != 0:
                    verified.append(
                        AppliedCartDelta(
                            sku_id=d.sku_id,
                            store_ref=d.store_ref,
                            group_ref=d.group_ref,
                            expected_live_milli=d.expected_live_milli,
                            before_quantity_milli=d.before_quantity_milli,
                            after_quantity_milli=observed_after,
                            delta_milli=actual_delta,
                        )
                    )
        return tuple(verified), post_live, all_verified


def _format_portions(portions: float | None) -> str | None:
    return f"{round(portions * 2) / 2:g}" if portions is not None else None


def _stated_delivery(detail: Mapping[str, object]) -> date | None:
    raw = detail.get("delivery_on")
    return date.fromisoformat(raw) if isinstance(raw, str) else None


class CartService:
    """Unified cart, composer, apply_cart, slot, amend, product search, and card-view service."""

    def __init__(
        self,
        *,
        db: Database,
        guards: ServiceGuards,
        store_key: StoreKey,
        currency: str,
        locale_code: Literal["nb", "en"],
        consumption_model: Literal["m0", "m3_cal"] = "m0",
        provider: ProviderHandle | None = None,
    ) -> None:
        self._db = db
        self._guards = guards
        self._store_key = store_key
        self._currency = currency
        self._locale_code: Literal["nb", "en"] = locale_code
        self._consumption_model: Literal["m0", "m3_cal"] = consumption_model
        self._provider = provider
        self._cart_store = SqliteCartSyncStore(db)

    @property
    def household_id(self) -> HouseholdId:
        return self._guards.household_id

    def _cycle_info(self, on: date) -> ActiveCycleInfo:
        return resolve_active_cycle(
            self._db,
            household_id=self.household_id,
            store_key=self._store_key,
            on=on,
            now=self._guards.clock.now(),
            tz=self._guards.timezone,
        )

    def _active_cycle(self, on: date) -> tuple[str, date]:
        info = self._cycle_info(on)
        return info.cycle_id, info.anchor_on

    def _default_horizon(self, on: date) -> int:
        return default_horizon_days(
            self._db, household_id=self.household_id, store_key=self._store_key, on=on
        )

    def _cycle_of_order(self, delivery_on: date | None, *, on: date) -> tuple[str, date]:
        """The cycle an existing order belongs to, which may no longer be the active one."""
        if delivery_on is not None:
            live = list_live_cycles(
                self._db,
                household_id=self.household_id,
                store_key=self._store_key,
                on=on,
                default_horizon=self._default_horizon(on),
            )
            for cycle in reversed(live):
                if cycle.covers(delivery_on):
                    return cycle.cycle_id, cycle.anchor_on
        return self._active_cycle(on)

    def _inputs_revision(
        self,
        cycle: CycleWindow,
        *,
        now: datetime,
        delivery_on: date | None = None,
        is_whole_window: bool = False,
    ) -> str:
        today = now.astimezone(self._guards.timezone).date()
        return cycle_inputs_revision(
            list_cycle_dinners(
                self._db,
                household_id=self.household_id,
                store_key=self._store_key,
                cycle=cycle,
                now=now,
                is_whole_window=is_whole_window,
            ),
            load_presence_calendar(
                self._db,
                household_id=self.household_id,
                start_on=cycle.anchor_on,
                end_on=cycle.end_on - timedelta(days=1),
                now=now,
            ),
            # Yesterday's cart still holds yesterday's dinner.
            shop_from=max(cycle.anchor_on, today, delivery_on or today),
            usual=usual_portions(self._db, self.household_id),
            hard_rules=tuple(
                sorted(
                    r.version_id
                    for r in list_active_rules(self._db, self.household_id)
                    if r.severity == "hard"
                )
            ),
        )

    def dinners_missed_by_delivery(self, cycle_id: str, delivery_on: date) -> list[str]:
        """Evenings the cart was made for that come before this delivery, or that it now reaches."""
        row, detail = self._applied_proposal(cycle_id)
        if row is None or detail is None:
            return []
        now = self._guards.clock.now()
        today = now.astimezone(self._guards.timezone).date()
        window = CycleWindow(date.fromisoformat(cycle_id), row[1])
        made_for = max(window.anchor_on, today, _stated_delivery(detail) or today)
        arrives = max(window.anchor_on, today, delivery_on)
        first, end = sorted((made_for, arrives))
        calendar = load_presence_calendar(
            self._db,
            household_id=self.household_id,
            start_on=window.anchor_on,
            end_on=window.end_on - timedelta(days=1),
            now=now,
        )
        return [
            dinner.plan_date.isoformat()
            for dinner, _rec in list_cycle_dinners(
                self._db,
                household_id=self.household_id,
                store_key=self._store_key,
                cycle=window,
                now=now,
                is_whole_window=detail.get("is_whole_window") is True,
            )
            if first <= dinner.plan_date < end and is_dinner_wanted(dinner, calendar)
        ]

    def _applied_proposal(
        self, cycle_id: str
    ) -> tuple[tuple[int, int] | None, Mapping[str, object] | None]:
        """The proposal the cart was last filled from (id, horizon) and what it was based on."""
        row = self._db.connection.execute(
            SQL_CART_PROPOSAL_LATEST_APPLIED,
            (str(self.household_id), str(self._store_key), cycle_id),
        ).fetchone()
        if row is None:
            return None, None
        signal = get_latest_implicit_signal_by_anchor(
            self._db,
            household_id=self.household_id,
            kind=SIGNAL_PROPOSAL_INPUTS,
            anchor_id=str(row[0]),
        )
        detail = signal.get("detail") if signal is not None else None
        return (int(row[0]), int(row[1])), detail if isinstance(detail, Mapping) else None

    def is_cart_outdated(self, cycle_id: str) -> bool:
        """Have the plan, the pantry, who is home or the day changed since the cart was made?"""
        row, detail = self._applied_proposal(cycle_id)
        if row is None or detail is None:
            return False
        now = self._guards.clock.now()
        window = CycleWindow(date.fromisoformat(cycle_id), int(row[1]))
        active = self._cycle_info(now.astimezone(self._guards.timezone).date())
        return detail.get("input_fingerprint") != compute_cycle_input_fingerprint(
            anchor_on=window.anchor_on,
            horizon_days=window.horizon_days,
            pantry_revision=active.pantry_revision,
            dinner_plan_updated_at=get_latest_dinner_plan_updated_at(
                self._db,
                household_id=self.household_id,
                cycle_anchor_on=window.anchor_on,
                cycle_end_on=window.end_on,
            ),
            schedule_override=active.schedule_override,
            inputs_revision=self._inputs_revision(
                window,
                now=now,
                delivery_on=_stated_delivery(detail),
                is_whole_window=detail.get("is_whole_window") is True,
            ),
        )

    async def _prepare_cart_cycle(self, cycle_id: str, gateway: ProviderCartGateway) -> None:
        """Start from what is really standing: drop a delivered cart, take over an unordered one.

        Without this, last cycle's lines look household-added and are never adjusted again.
        """
        now = self._guards.clock.now()
        if self._cart_store.has_side_order(self.household_id, self._store_key, cycle_id):
            await self._keep_standing_cart(cycle_id, gateway, now=now)
        today = now.astimezone(self._guards.timezone).date()
        self._cart_store.retire_ordered_cart(
            self.household_id,
            self._store_key,
            cycle_id,
            on=today,
            weekly_ids={
                o.purchase_id
                for o in list_weekly_orders(
                    self._db,
                    household_id=self.household_id,
                    store_key=self._store_key,
                    since=today,
                )
            },
        )
        if self._cart_store.has_cancelled_order(self.household_id, self._store_key, cycle_id):
            await self._forget_cancelled_cart(cycle_id, gateway)
        previous = self._cart_store.previous_unordered_cycle(
            self.household_id, self._store_key, cycle_id
        )
        if previous is None:
            self._carry_edits_over(cycle_id)
            await self._adopt_interrupted_write(cycle_id, gateway)
            return
        old_gateway = gateway.for_cycle(previous)
        await self._adopt_interrupted_write(previous, old_gateway)
        standing = self._cart_store.read_standing_baseline(
            self.household_id, self._store_key, previous
        )
        try:
            live = await old_gateway.read_live_cart(self.household_id, self._store_key)
        except (CartGatewayError, TransportError, ProviderError):
            return
        present = {(ln.sku_id, ln.group_ref) for ln in live.lines if ln.quantity_milli > 0}
        gone = sum(1 for key in standing if key not in present)
        # Moving the delivery does not undo that the household emptied or just paid for the cart.
        # A new week does start afresh.
        is_same_shop = (
            date.fromisoformat(cycle_id) - date.fromisoformat(previous)
        ).days < DEFAULT_HORIZON_DAYS
        if not is_same_shop and (
            live.placed_order_after_baseline or gone / len(standing) >= CYCLE_ENDED_SHARE
        ):
            return
        self._cart_store.move_baseline(self.household_id, self._store_key, previous, cycle_id)

    def _carry_edits_over(self, cycle_id: str) -> None:
        """An empty cart has nothing to take over, but what the household removed stays out."""
        last = self._cart_store.last_written_cycle(self.household_id, self._store_key, cycle_id)
        if last is None:
            return
        anchor, last_anchor = date.fromisoformat(cycle_id), date.fromisoformat(last)
        if abs((anchor - last_anchor).days) >= DEFAULT_HORIZON_DAYS:
            return
        orders = list_weekly_orders(
            self._db,
            household_id=self.household_id,
            store_key=self._store_key,
            since=last_anchor - timedelta(days=MAX_HORIZON_DAYS),
        )
        self._cart_store.carry_edits(
            self.household_id,
            self._store_key,
            last,
            cycle_id,
            since=max((o.ordered_at for o in orders), default=None),
        )

    def _blocked_products(self, sku_ids: Iterable[SkuId], *, now: datetime) -> set[SkuId]:
        verdicts = evaluate_skus_hard_rules(self._db, self.household_id, tuple(sku_ids), now)
        return {s for s, (verdict, _why) in verdicts.items() if verdict is AllergenVerdict.BLOCK}

    def blocked_in_open_orders(self) -> list[dict[str, object]]:
        """Products in orders not yet delivered that a hard rule now forbids."""
        now = self._guards.clock.now()
        today = now.astimezone(self._guards.timezone).date().isoformat()
        out: list[dict[str, object]] = []
        for order in self.show_open_order():
            if order["occurred_on"] is not None and str(order["occurred_on"]) < today:
                continue
            lines = cast(list[dict[str, object]], order["lines"])
            blocked = self._blocked_products(
                (SkuId(int(str(ln["sku_id"]))) for ln in lines), now=now
            )
            out.extend(
                {
                    "purchase_id": order["purchase_id"],
                    "external_ref": order["external_ref"],
                    "sku_id": ln["sku_id"],
                    "name": ln["name"],
                }
                for ln in lines
                if int(str(ln["sku_id"])) in blocked
            )
        return out

    async def drop_blocked_products(self, *, authority: PrincipalAuthority) -> dict[str, object]:
        """After a new hard rule: take what it forbids out of the cart now, not at the cutoff."""
        out: dict[str, object] = {
            "cart_removed": [],
            "cart_still_blocked": [],
            "open_order_blocked": self.blocked_in_open_orders(),
        }
        if self._provider is None or self._provider.cart is None:
            return out
        provider = self._provider

        async def _blocked_now() -> dict[SkuId, str]:
            now = self._guards.clock.now()
            on = now.astimezone(self._guards.timezone).date()
            gateway = ProviderCartGateway(
                db=self._db,
                provider=provider,
                cycle_id=self._active_cycle(on)[0],
                on=on,
                now=now,
                fallback_delivery_fee_minor=0,
            )
            live = await gateway.read_live_cart(self.household_id, self._store_key)
            in_cart = {ln.sku_id for ln in live.lines if ln.quantity_milli > 0}
            blocked = self._blocked_products(sorted(in_cart), now=now)
            skus = get_skus_by_ids(self._db, sorted(blocked))
            return {s: skus[s].name for s in blocked if s in skus}

        try:
            before = await _blocked_now()
            for sku_id in sorted(before):
                try:
                    await self.set_item_quantity(
                        sku_id=sku_id, quantity_milli=0, authority=authority, actor="system"
                    )
                except (ServiceError, CartGatewayError, ProviderError, TransportError):
                    continue  # reported below as still in the cart
            after = await _blocked_now() if before else {}
        except (ServiceError, CartGatewayError, ProviderError, TransportError):
            out["cart_check_failed"] = True
            return out
        out["cart_removed"] = [name for s, name in sorted(before.items()) if s not in after]
        out["cart_still_blocked"] = [name for _s, name in sorted(after.items())]
        return out

    async def _apply(
        self, ctx: ApplyCartContext, plan: CartWritePlan, gateway: ProviderCartGateway
    ) -> ApplyCartResult:
        try:
            return await apply_cart(ctx, plan)
        except (CartGatewayError, TransportError, ProviderError):
            # See right away what did land, before the household touches the cart.
            await self._adopt_interrupted_write(ctx.cycle_id, gateway)
            raise

    async def _adopt_interrupted_write(self, cycle_id: str, gateway: ProviderCartGateway) -> None:
        scope = (self.household_id, self._store_key, cycle_id)
        if not self._cart_store.has_interrupted_write(*scope):
            return
        try:
            live = await gateway.read_live_cart(self.household_id, self._store_key)
        except (CartGatewayError, TransportError, ProviderError):
            return
        self._cart_store.adopt_interrupted_write(*scope, live)

    async def _keep_standing_cart(
        self, cycle_id: str, gateway: ProviderCartGateway, *, now: datetime
    ) -> None:
        """A small order of things that are also in the cart leaves the cart standing."""
        scope = (self.household_id, self._store_key, cycle_id)
        try:
            live = await gateway.read_live_cart(self.household_id, self._store_key)
        except (CartGatewayError, TransportError, ProviderError):
            return
        present = {(ln.sku_id, ln.group_ref) for ln in live.lines if ln.quantity_milli > 0}
        self._cart_store.confirm_standing_cart(*scope, present, now)

    async def _forget_cancelled_cart(self, cycle_id: str, gateway: ProviderCartGateway) -> None:
        """A cancelled order took the cart with it, unless the store put the lines back."""
        standing = self._cart_store.read_standing_baseline(
            self.household_id, self._store_key, cycle_id
        )
        try:
            live = await gateway.read_live_cart(self.household_id, self._store_key)
        except (CartGatewayError, TransportError, ProviderError):
            return
        present = {(ln.sku_id, ln.group_ref) for ln in live.lines if ln.quantity_milli > 0}
        if not present.intersection(standing):
            self._cart_store.drop_baseline(self.household_id, self._store_key, cycle_id)

    def _apply_result_dict(self, res: ApplyCartResult) -> dict[str, object]:
        return {
            "status": res.status,
            "write_id": res.write_id,
            "baseline_updated": res.baseline_updated,
            "projected_total_minor": (
                res.projected_total.amount_minor if res.projected_total is not None else None
            ),
            "currency": res.projected_total.currency if res.projected_total else self._currency,
            "applied_deltas": [
                {
                    "sku_id": int(d.sku_id),
                    "store_ref": d.store_ref,
                    "group_ref": d.group_ref,
                    "before_quantity_milli": d.before_quantity_milli,
                    "after_quantity_milli": d.after_quantity_milli,
                    "delta_milli": d.delta_milli,
                }
                for d in res.applied_deltas
            ],
            "human_lines_preserved": [
                {
                    "sku_id": int(h.sku_id),
                    "human_quantity_milli": h.human_quantity_milli,
                    "reason_code": h.reason.code,
                }
                for h in res.human_lines_preserved
            ],
            "blockers": [
                {
                    "code": b.code,
                    "reason_code": b.reason.code,
                    "sku_id": int(b.sku_id) if b.sku_id is not None else None,
                }
                for b in res.blockers
            ],
        }

    def _raise_blocker_inbox_if_needed(self, res: ApplyCartResult, *, now: datetime) -> None:
        if self._db.mode != "rw":
            return
        if res.status not in (
            "blocked_auth",
            "blocked_allergen",
            "blocked_ceiling",
            "partial_failure",
        ):
            return
        primary_code = res.blockers[0].code if res.blockers else f"cart_sync.{res.status}"
        fp = hashlib.sha256(f"{res.status}:{[b.code for b in res.blockers]}".encode()).hexdigest()[
            :24
        ]
        upsert_inbox_item(
            self._db,
            household_id=self.household_id,
            item_id=f"cart:{res.status}",
            fingerprint=fp,
            level="error" if res.status in ("blocked_auth", "partial_failure") else "warning",
            kind=res.status,
            notify_tag=f"skafferi-cart-{res.status.replace('_', '-')}",
            error_code=primary_code,
            now=now,
        )

    async def _resolve_conservative_slot_fee_minor(
        self,
        *,
        on: date,
        now: datetime,
        require_live: bool = False,
    ) -> int | None:
        """Resolve explicit delivery fee from live (or fresh cached) slots; never defaults to 0."""
        override = get_active_schedule_override(self._db, self.household_id, on=on)
        target_iso = override.target_delivery_on.isoformat() if override is not None else None
        raw_slots: list[dict[str, object]] = []

        if not require_live:
            rec = load_poll_record(self._db, self.household_id, f"slots:{self._store_key}")
            if (
                rec is not None
                and rec.ok
                and rec.last_ok_at is not None
                and (now - rec.last_ok_at) <= timedelta(hours=4)
            ):
                try:
                    detail = json.loads(rec.detail_json)
                except ValueError:
                    detail = {}
                if isinstance(detail, dict) and isinstance(detail.get("slots"), list):
                    raw_slots = [s for s in detail["slots"] if isinstance(s, dict)]

        if not raw_slots and self._provider is not None and self._provider.slots is not None:
            try:
                picker = await self._provider.slots.list_slots()
                raw_slots = [
                    {
                        "slot_ref": s.slot_ref,
                        "delivery_date": s.starts_at.astimezone(self._guards.timezone)
                        .date()
                        .isoformat(),
                        "cutoff_at": format_utc(s.cutoff_at),
                        "price_minor": s.price.amount_minor,
                        "currency": s.price.currency,
                        "is_selected": s.is_selected,
                        "is_full": s.is_full,
                        "is_unavailable": s.is_unavailable,
                    }
                    for s in picker.slots
                ]
            except (TransportError, ProviderError):
                return None

        selected_price: int | None = None
        target_prices: list[int] = []
        any_prices: list[int] = []
        for s in raw_slots:
            if str(s.get("currency") or "").upper() != self._currency:
                continue
            raw_price = s.get("price_minor")
            if not isinstance(raw_price, int) or isinstance(raw_price, bool) or raw_price < 0:
                continue
            raw_cut = s.get("cutoff_at")
            if isinstance(raw_cut, str) and raw_cut:
                try:
                    if parse_utc(raw_cut) <= now:
                        continue
                except ValueError:
                    continue
            matches_target = target_iso is None or s.get("delivery_date") == target_iso
            if s.get("is_selected") and matches_target:
                selected_price = raw_price
                break
            if s.get("is_full") or s.get("is_unavailable"):
                continue
            any_prices.append(raw_price)
            if matches_target:
                target_prices.append(raw_price)

        if selected_price is not None:
            return selected_price
        if target_prices:
            return max(target_prices)
        if any_prices:
            return max(any_prices)
        return None

    async def _find_safe_live_stand_in(
        self,
        *,
        sku: StoredSku,
        orig_price_minor: int | None,
        excluded_ids: set[SkuId],
        on: date,
        now: datetime,
    ) -> tuple[StoredSku, Money] | None:
        """Find an available, allergen-allowed, price-bounded stand-in from alternatives."""
        if self._provider is None or self._provider.catalog is None:
            return None
        try:
            alts = await self._provider.catalog.get_alternatives(sku.ref)
        except (TransportError, ProviderError):
            return None
        if not alts:
            return None

        max_ratio = InventoryParams().stand_in_max_price_ratio
        candidates: list[tuple[StoredSku, Money]] = []
        for alt in alts:
            if alt.available is False or alt.unit_price is None:
                continue
            if alt.unit_price.currency != self._currency:
                continue
            if (
                orig_price_minor is not None
                and orig_price_minor > 0
                and alt.unit_price.amount_minor > int(orig_price_minor * max_ratio)
            ):
                continue
            stored_alt = _ensure_sku_from_provider(
                self._db,
                store_key=self._store_key,
                provider=self._provider,
                product=alt,
                on=on,
                now=now,
            )
            if stored_alt.sku_id == sku.sku_id or stored_alt.sku_id in excluded_ids:
                continue
            candidates.append((stored_alt, alt.unit_price))

        if not candidates:
            return None
        verdicts = evaluate_skus_hard_rules(
            self._db, self.household_id, [c[0].sku_id for c in candidates], now
        )
        for stored_alt, price in candidates:
            verdict, _why = verdicts.get(stored_alt.sku_id, (AllergenVerdict.ASK, None))
            if verdict is AllergenVerdict.ALLOW:
                return stored_alt, price
        return None

    async def refresh_catalogue(self, *, max_skus: int = 20) -> dict[str, object]:
        """Refresh prices and availability for active dinner, cart, and staple SKUs."""
        if self._provider is None or self._provider.catalog is None:
            return {
                "refreshed": 0,
                "changed": False,
                "sold_out_active": [],
                "budget_exhausted": False,
            }

        now = self._guards.clock.now()
        on = now.astimezone(self._guards.timezone).date()
        cycle_id, anchor = self._active_cycle(on)
        cap = max(1, min(max_skus, 25))

        # Priority 1: upcoming planned dinner ingredients, latest proposal, and cart baseline.
        active_sids: set[SkuId] = set()
        seen: set[SkuId] = set()
        active_ordered: list[SkuId] = []

        def _enqueue_active(sid: SkuId) -> None:
            active_sids.add(sid)
            if sid not in seen:
                seen.add(sid)
                active_ordered.append(sid)

        planned = list_dinner_plan_with_recipes_cycle(self._db, self.household_id, anchor)
        for entry, rec in planned:
            if entry.status in ("skipped", "dropped", "cooked") or rec is None:
                continue
            for ing in rec.ingredients:
                raw_sid = ing.get("sku_id")
                if isinstance(raw_sid, int):
                    _enqueue_active(SkuId(raw_sid))

        latest_prop = get_latest_cart_proposal(
            self._db, self.household_id, self._store_key, cycle_id
        )
        if latest_prop is not None:
            for pln in latest_prop.lines:
                _enqueue_active(pln.sku_id)
        for (sid, _grp), qty in self._cart_store.read_standing_baseline(
            self.household_id, self._store_key, cycle_id
        ).items():
            if qty > 0:
                _enqueue_active(sid)

        # Sort active SKUs by stalest offer_observation first so capped runs rotate cleanly.
        if active_ordered:
            placeholders = ",".join("?" for _ in active_ordered)
            obs_rows = self._db.connection.execute(
                f"SELECT sku_id, MAX(observed_at) FROM offer_observation "  # noqa: S608
                f"WHERE location_ref = '' AND sku_id IN ({placeholders}) GROUP BY sku_id",
                tuple(int(s) for s in active_ordered),
            ).fetchall()
            observed_by_sid = {SkuId(int(r[0])): str(r[1]) for r in obs_rows if r[1] is not None}
            active_ordered.sort(
                key=lambda s: (s in observed_by_sid, observed_by_sid.get(s, ""), int(s))
            )

        ordered_sids: list[SkuId] = list(active_ordered)

        # Priority 2: frequently bought recent staples whose latest offer observation is stalest.
        if len(ordered_sids) < cap:
            since_iso = (on - timedelta(days=180)).isoformat()
            rows = self._db.connection.execute(
                "SELECT pl.sku_id, COUNT(*) AS freq, MAX(oo.observed_at) AS last_obs "
                "FROM purchase_line pl "
                "JOIN purchase_event pe ON pe.purchase_id = pl.purchase_id "
                "JOIN sku s ON s.sku_id = pl.sku_id "
                "LEFT JOIN offer_observation oo ON oo.sku_id = pl.sku_id AND oo.location_ref = '' "
                "WHERE pe.household_id = ? AND pe.store_key = ? AND s.store_key = ? "
                "  AND pe.status <> 'cancelled' AND pe.occurred_on >= ? "
                "GROUP BY pl.sku_id "
                "ORDER BY (last_obs IS NOT NULL) ASC, last_obs ASC, freq DESC, pl.sku_id ASC "
                "LIMIT ?",
                (
                    str(self.household_id),
                    str(self._store_key),
                    str(self._store_key),
                    since_iso,
                    cap * 2,
                ),
            ).fetchall()
            for r in rows:
                sid = SkuId(int(r[0]))
                if sid not in seen:
                    seen.add(sid)
                    ordered_sids.append(sid)

        target_sids = ordered_sids[:cap]
        if not target_sids:
            return {
                "refreshed": 0,
                "changed": False,
                "sold_out_active": [],
                "budget_exhausted": False,
            }

        skus_batch = get_skus_by_ids(self._db, target_sids)
        prior_offers = get_latest_offers_for_skus(
            self._db, target_sids, as_of_iso=format_utc(now + timedelta(seconds=1))
        )

        refreshed = 0
        changed = False
        budget_exhausted = False
        sold_out_active: list[dict[str, object]] = []

        for sid in target_sids:
            sku = skus_batch.get(sid)
            if sku is None or sku.store_key != self._store_key:
                continue
            try:
                prod = await self._provider.catalog.get_product(sku.ref)
            except (AuthFailedError, ProviderAuthError, WafChallengeError):
                raise
            except BudgetExhaustedError:
                budget_exhausted = True
                break
            except (TransportError, ProviderError):
                continue
            if prod is None:
                continue
            _ensure_sku_from_provider(
                self._db,
                store_key=self._store_key,
                provider=self._provider,
                product=prod,
                on=on,
                now=now,
            )
            refreshed += 1
            prev = prior_offers.get(sid)
            prev_price = prev[1] if prev is not None else None
            prev_avail = prev[3] if prev is not None else None
            new_price = prod.unit_price.amount_minor if prod.unit_price is not None else None
            if prev_price != new_price or prev_avail != prod.available:
                changed = True
            if prod.available is False and sid in active_sids:
                sold_out_active.append(
                    {
                        "sku_id": int(sid),
                        "store_ref": sku.ref,
                        "name": prod.name or sku.name,
                    }
                )

        return {
            "refreshed": refreshed,
            "changed": changed,
            "sold_out_active": sold_out_active,
            "budget_exhausted": budget_exhausted,
        }

    def evaluate_live_budget_watch(
        self,
        *,
        live_lines: Sequence[Mapping[str, object]],
        delivery_fee_minor: int | None,
        now: datetime,
    ) -> BudgetWatchResult:
        """Evaluate state-transition debounced budget watch over live cart lines."""
        on = now.astimezone(self._guards.timezone).date()
        cycle_id, _anchor = self._active_cycle(on)
        settings = list_active_settings(self._db, self.household_id)
        raw_target = settings.get("budget_target_minor")
        if not isinstance(raw_target, (int, float)) or int(raw_target) <= 0:
            return BudgetWatchResult(state="ok", should_notify=False, reason=None)
        target_minor = int(raw_target)
        raw_headroom = settings.get("budget_headroom_minor")
        headroom_minor = int(raw_headroom) if isinstance(raw_headroom, (int, float)) else 0
        plan_ceiling_minor = max(0, target_minor - max(0, headroom_minor))

        latest = get_latest_cart_proposal(self._db, self.household_id, self._store_key, cycle_id)
        if latest is None or latest.dry_run:
            return BudgetWatchResult(state="ok", should_notify=False, reason=None)

        open_orders = self.show_open_order()
        live_total_minor = max(0, delivery_fee_minor or 0)
        for ln in live_lines:
            raw_price = ln.get("unit_price_minor")
            raw_qty = ln.get("quantity_milli")
            if isinstance(raw_price, int) and isinstance(raw_qty, int) and raw_qty > 0:
                live_total_minor += round(raw_price * raw_qty / 1000)

        edits = self.review_cart_edits(cycle_id=cycle_id)
        edited_ids = frozenset(int(str(e["sku_id"])) for e in edits if e.get("sku_id") is not None)
        their_cuts = 0
        prop_price_by_sku = {
            int(pl.sku_id): pl.unit_price_minor
            for pl in latest.lines
            if pl.unit_price_minor is not None
        }
        for e in edits:
            if e.get("edit") in ("removed", "fewer") and e.get("sku_id") is not None:
                sid_int = int(str(e["sku_id"]))
                a_qty = int(str(e.get("agent_quantity_milli") or 0))
                h_qty = int(str(e.get("human_quantity_milli") or 0))
                up = prop_price_by_sku.get(sid_int)
                if up is not None and a_qty > h_qty:
                    their_cuts += round(up * (a_qty - h_qty) / 1000)

        bw_key = f"budget_watch:{self._store_key}"
        prev_rec = load_poll_record(self._db, self.household_id, bw_key)
        prev_state: BudgetWatchState = "ok"
        if prev_rec is not None:
            try:
                prev_detail = json.loads(prev_rec.detail_json)
                if isinstance(prev_detail, dict) and prev_detail.get("cycle_id") == cycle_id:
                    raw_st = str(prev_detail.get("state") or "ok")
                    if raw_st in ("ok", "trim", "add"):
                        prev_state = cast(BudgetWatchState, raw_st)
            except ValueError:
                pass

        res = evaluate_budget_watch(
            live_total_minor=live_total_minor,
            target_minor=target_minor,
            plan_ceiling_minor=plan_ceiling_minor,
            currency=self._currency,
            their_cuts_minor=their_cuts,
            proposal_lines=latest.lines,
            human_edited_sku_ids=edited_ids,
            previous_state=prev_state,
            proposal_dry_run=latest.dry_run,
            order_placed=bool(open_orders),
        )
        if self._db.mode == "rw":
            save_poll_state(
                self._db,
                household_id=self.household_id,
                task_key=bw_key,
                ok=True,
                now=now,
                state=PollTaskState(
                    phase=PollingPhase.PLANNING_OPEN,
                    last_run_at=now,
                    extra={
                        "cycle_id": cycle_id,
                        "state": res.state,
                        "live_total_minor": live_total_minor,
                    },
                ),
            )
        return res

    async def check_cart(self, *, use_live: bool = True) -> dict[str, object]:
        """Read live or cached cart lines, human vs agent attribution, and open orders."""
        now = self._guards.clock.now()
        on = now.astimezone(self._guards.timezone).date()
        cycle_id, _anchor = self._active_cycle(on)
        lines: list[dict[str, object]] = []
        delivery_fee_minor: int | None = None
        source = "cache"

        if use_live and self._provider is not None and self._provider.cart is not None:
            try:
                live = await self._provider.cart.read_cart()
                source = "live"
                delivery_fee_minor = (
                    live.delivery_fee.amount_minor if live.delivery_fee is not None else None
                )
                standing = self._cart_store.read_standing_baseline(
                    self.household_id, self._store_key, cycle_id
                )
                standing_by_ref: dict[str, int] = {}
                for (sid, _grp), qty in standing.items():
                    sku = get_sku_by_id(self._db, sid)
                    if sku is not None:
                        standing_by_ref[sku.ref] = standing_by_ref.get(sku.ref, 0) + qty
                for ln in live.lines:
                    sku = get_sku_by_ref(self._db, self._store_key, ln.ref)
                    agent_qty = standing_by_ref.get(ln.ref, 0)
                    unit_minor = ln.unit_price.amount_minor if ln.unit_price else None
                    if self._db.mode == "rw" and sku is not None and unit_minor is not None:
                        now_iso = format_utc(now)
                        with self._db.transaction() as conn:
                            conn.execute(
                                SQL_OFFER_OBSERVATION_UPSERT,
                                (
                                    int(sku.sku_id),
                                    "",
                                    on.isoformat(),
                                    "catalogue",
                                    unit_minor,
                                    ln.unit_price.currency if ln.unit_price else self._currency,
                                    0,
                                    1,
                                    now_iso,
                                    now_iso,
                                ),
                            )
                    lines.append(
                        {
                            "sku_id": int(sku.sku_id) if sku is not None else None,
                            "store_ref": ln.ref,
                            "name": ln.name,
                            "quantity_milli": ln.quantity_milli,
                            "unit_price_minor": unit_minor,
                            "owner": "agent"
                            if agent_qty >= ln.quantity_milli and agent_qty > 0
                            else "household",
                        }
                    )
            except (TransportError, ProviderError):
                source = "cache"

        if source == "cache":
            rec = load_poll_record(self._db, self.household_id, f"cart:{self._store_key}")
            if rec is not None:
                detail = json.loads(rec.detail_json)
                if isinstance(detail, dict):
                    delivery_fee_minor = detail.get("delivery_fee_minor")
                    for raw_ln in detail.get("lines", []):
                        if isinstance(raw_ln, dict):
                            sku = (
                                get_sku_by_id(self._db, SkuId(int(raw_ln["sku_id"])))
                                if isinstance(raw_ln.get("sku_id"), int)
                                else None
                            )
                            lines.append(
                                {
                                    "sku_id": raw_ln.get("sku_id"),
                                    "store_ref": raw_ln.get("store_ref"),
                                    "name": sku.name
                                    if sku is not None
                                    else str(raw_ln.get("name") or raw_ln.get("store_ref")),
                                    "quantity_milli": raw_ln.get("quantity_milli"),
                                    "unit_price_minor": raw_ln.get("unit_price_minor"),
                                    "owner": str(raw_ln.get("owner") or "unknown"),
                                }
                            )

        cart_sig = [
            (
                str(ln.get("store_ref") or ""),
                int(str(ln.get("quantity_milli") or 0)),
                ln.get("unit_price_minor"),
            )
            for ln in lines
        ]
        cart_sha = hashlib.sha256(
            json.dumps(cart_sig, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

        return {
            "source": source,
            "cycle_id": cycle_id,
            "currency": self._currency,
            "delivery_fee_minor": delivery_fee_minor,
            "line_count": len(lines),
            "cart_sha256": cart_sha,
            "lines": lines,
            "open_orders": self.show_open_order(),
        }

    def explain_cart(self, *, cycle_id: str | None = None) -> dict[str, object]:
        now = self._guards.clock.now()
        on = now.astimezone(self._guards.timezone).date()
        cid = cycle_id or self._active_cycle(on)[0]
        latest = get_latest_cart_proposal(self._db, self.household_id, self._store_key, cid)
        settings = list_active_settings(self._db, self.household_id)
        edits = self.review_cart_edits(cycle_id=cid)
        return {
            "cycle_id": cid,
            "currency": self._currency,
            "budget_target_minor": settings.get("budget_target_minor"),
            "budget_headroom_minor": settings.get("budget_headroom_minor"),
            "proposal": (
                {
                    "proposal_id": latest.proposal_id,
                    "total_minor": latest.total_minor,
                    "delivery_fee_minor": latest.delivery_fee_minor,
                    "dry_run": latest.dry_run,
                    "lines": [
                        {
                            "sku_id": int(ln.sku_id),
                            "name": ln.name_snapshot,
                            "quantity_milli": ln.quantity_milli,
                            "layer": ln.layer,
                            "locked": ln.locked,
                            "reason_code": ln.reason.code,
                            "unit_price_minor": ln.unit_price_minor,
                        }
                        for ln in latest.lines
                    ],
                }
                if latest is not None
                else None
            ),
            "human_edits": edits,
        }

    def review_cart_edits(self, *, cycle_id: str | None = None) -> list[dict[str, object]]:
        now = self._guards.clock.now()
        on = now.astimezone(self._guards.timezone).date()
        cid = cycle_id or self._active_cycle(on)[0]
        rows = self._db.connection.execute(
            SQL_HUMAN_CART_EDITS_LIST, (str(self.household_id), str(self._store_key), cid)
        ).fetchall()
        return [
            {
                "sku_id": int(r[0]),
                "name": str(r[1]) if r[1] is not None else None,
                "edit": str(r[2]),
                "agent_quantity_milli": int(r[3]) if r[3] is not None else None,
                "human_quantity_milli": int(r[4]) if r[4] is not None else None,
                "acknowledged": bool(int(r[5])),
                "origin": str(r[6]),
                "seen_at": str(r[7]),
            }
            for r in rows
        ]

    def show_open_order(self) -> list[dict[str, object]]:
        rows = self._db.connection.execute(
            SQL_PURCHASE_EVENT_LIST_ACTIVE_OPEN, (str(self.household_id), str(self._store_key))
        ).fetchall()
        orders: list[dict[str, object]] = []
        for r in rows:
            purchase_id = int(r[0])
            line_rows = self._db.connection.execute(
                SQL_PURCHASE_LINE_LIST_FOR_PURCHASE, (purchase_id,)
            ).fetchall()
            orders.append(
                {
                    "purchase_id": purchase_id,
                    "external_ref": str(r[1]),
                    "kind": str(r[2]),
                    "status": str(r[3]),
                    "ordered_at": str(r[4]) if r[4] is not None else None,
                    "occurred_on": str(r[5]) if r[5] is not None else None,
                    "cutoff_at": str(r[7]) if r[7] is not None else None,
                    "total_minor": int(r[8]),
                    "delivery_fee_minor": int(r[9]),
                    "currency": str(r[10]),
                    "lines": [
                        {
                            "sku_id": int(lr[1]),
                            "name": str(lr[2]),
                            "quantity_milli": int(lr[3]),
                            "gross_minor": int(lr[4]),
                            "currency": str(lr[5]),
                            "had_discount": bool(int(lr[6])),
                            "from_recipe_id": str(lr[7]) if lr[7] is not None else None,
                        }
                        for lr in line_rows
                    ],
                }
            )
        return orders

    async def search_products(
        self,
        *,
        query: str,
        limit: int = 20,
        use_live: bool = True,
    ) -> list[dict[str, object]]:
        """Search store catalogue and annotate every hit with effective EU-14 allergen verdict."""
        now = self._guards.clock.now()
        on = now.astimezone(self._guards.timezone).date()
        hits: list[StoredSku] = []
        price_by_sku: dict[SkuId, int | None] = {}
        avail_by_sku: dict[SkuId, bool | None] = {}

        if use_live and self._provider is not None and self._provider.catalog is not None:
            try:
                provider_hits = await self._provider.catalog.search_products(query, limit=limit)
            except (TransportError, ProviderError):
                provider_hits = ()
            for prod in provider_hits:
                if self._db.mode == "rw":
                    stored = _ensure_sku_from_provider(
                        self._db,
                        store_key=self._store_key,
                        provider=self._provider,
                        product=prod,
                        on=on,
                        now=now,
                    )
                else:
                    found = get_sku_by_ref(self._db, self._store_key, prod.ref)
                    if found is None:
                        continue
                    stored = found
                hits.append(stored)
                price_by_sku[stored.sku_id] = (
                    prod.unit_price.amount_minor if prod.unit_price is not None else None
                )
                avail_by_sku[stored.sku_id] = prod.available

        if not hits:
            like = f"%{query.strip().lower()}%"
            rows = self._db.connection.execute(
                SQL_SKU_SEARCH_BY_STORE,
                (str(self._store_key), like, like, max(1, min(limit, 50))),
            ).fetchall()
            matched_sids = [SkuId(int(r[0])) for r in rows]
            skus_batch = get_skus_by_ids(self._db, matched_sids)
            offers_batch = get_latest_offers_for_skus(
                self._db,
                matched_sids,
                as_of_iso=format_utc(now + timedelta(seconds=1)),
            )
            for sid in matched_sids:
                sku = skus_batch.get(sid)
                if sku is not None:
                    hits.append(sku)
                    offer = offers_batch.get(sid)
                    price_by_sku[sid] = offer[1] if offer is not None else None
                    avail_by_sku[sid] = offer[3] if offer is not None else None

        verdicts = evaluate_skus_hard_rules(
            self._db, self.household_id, [h.sku_id for h in hits], now
        )
        out_hits: list[dict[str, object]] = []
        for h in hits[:limit]:
            verdict, reason = verdicts.get(h.sku_id, (AllergenVerdict.ALLOW, None))
            out_hits.append(
                {
                    "sku_id": int(h.sku_id),
                    "store_ref": h.ref,
                    "name": h.name,
                    "brand": h.brand,
                    "dept": h.dept.value,
                    "storage": h.storage.value,
                    "unit_price_minor": price_by_sku.get(h.sku_id),
                    "currency": self._currency,
                    "available": avail_by_sku.get(h.sku_id),
                    "allergen_verdict": verdict.value,
                    "allergen_reason": reason.code if reason is not None else None,
                }
            )
        return out_hits

    async def build_proposal(
        self,
        *,
        cycle_anchor_on: date | None = None,
        horizon_days: int | None = None,
        delivery_on: date | None = None,
        dry_run: bool = True,
        actor: Literal["mcp", "scheduler", "cli", "system"] = "mcp",
        scope: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        """Run deterministic composer over planned dinners & staples and persist cart_proposals.

        With `delivery_on`, dinners before that day are left out: the food comes too late.
        """

        async def _run(now: datetime, on: date, limits: LimitsSnapshot) -> dict[str, object]:
            cycle_info = resolve_active_cycle(
                self._db,
                household_id=self.household_id,
                store_key=self._store_key,
                on=on,
                now=now,
                tz=self._guards.timezone,
            )
            anchor = cycle_anchor_on or cycle_info.anchor_on
            raw_horizon = horizon_days if horizon_days is not None else cycle_info.horizon_days
            eff_horizon = max(1, min(raw_horizon, 21))
            cycle_id = anchor.isoformat()
            settings = list_active_settings(self._db, self.household_id)
            raw_target = settings.get("budget_target_minor")
            target_money = (
                Money(int(str(raw_target)), self._currency)
                if isinstance(raw_target, (int, float))
                else Money(250_000, self._currency)
            )
            # The target covers one usual order, so a longer one-off cart gets a larger share.
            usual_horizon = self._default_horizon(on)
            if eff_horizon > usual_horizon:
                target_money = Money(
                    target_money.amount_minor * eff_horizon // usual_horizon, self._currency
                )

            cycle = CycleWindow(anchor, eff_horizon)
            if cycle.end_on < on:
                raise ServiceError(
                    "cart.cycle_in_past",
                    f"The cycle from {anchor.isoformat()} ended on {cycle.end_on.isoformat()}",
                )
            # Asked to last longer, this delivery also buys what was planned for the next one.
            is_whole_window = horizon_days is not None and actor != "scheduler"
            planned_all = list_cycle_dinners(
                self._db,
                household_id=self.household_id,
                store_key=self._store_key,
                cycle=cycle,
                now=now,
                is_whole_window=is_whole_window,
            )
            remaining_start = max(anchor, on, delivery_on or on)
            horizon_end = cycle.end_on
            planned = [
                (entry, rec)
                for entry, rec in planned_all
                if remaining_start <= entry.plan_date < horizon_end
            ]
            if not dry_run and self._provider is not None and self._provider.cart is not None:
                await self._prepare_cart_cycle(
                    cycle_id,
                    ProviderCartGateway(
                        db=self._db, provider=self._provider, cycle_id=cycle_id, on=on, now=now
                    ),
                )
            # A preview shows the cart it would take over, without taking it over.
            cart_cycle = (
                self._cart_store.previous_unordered_cycle(
                    self.household_id, self._store_key, cycle_id
                )
                if dry_run
                else None
            ) or cycle_id
            human_edits_raw = self._cart_store.read_human_edits(
                self.household_id, self._store_key, cart_cycle
            )
            standing = self._cart_store.read_standing_baseline(
                self.household_id, self._store_key, cart_cycle
            )
            hydrated = hydrate_proposal_inputs(
                self._db,
                household_id=self.household_id,
                store_key=self._store_key,
                currency=self._currency,
                anchor=anchor,
                horizon_days=eff_horizon,
                on=on,
                now=now,
                consumption_model=self._consumption_model,
                planned=planned,
                # What already stands in the cart can keep replacing something sold out.
                extra_sku_ids=(
                    *human_edits_raw,
                    *sorted({sku_id for sku_id, _group in standing}),
                ),
                stocked_since=(
                    anchor - timedelta(days=EARLY_DELIVERY_DAYS)
                    if cycle_info.ordered and anchor == cycle_info.anchor_on
                    else None
                ),
                declined_staples=(
                    list_declined_staples(
                        self._db,
                        household_id=self.household_id,
                        store_key=self._store_key,
                        cycle=cycle,
                    )
                    if cycle_info.ordered and anchor == cycle_info.anchor_on
                    else frozenset()
                ),
                recipe_portions=(
                    float(raw_portions)
                    if isinstance(raw_portions := settings.get("recipe_portions"), (int, float))
                    and raw_portions > 0
                    else None
                ),
            )

            human_edits = tuple(
                HumanEditSnapshot(
                    sku_id=sid,
                    edit=cast(Literal["removed", "added", "fewer", "more"], kind),
                    agent_quantity_milli=a_qty,
                    human_quantity_milli=h_qty,
                )
                for sid, (kind, a_qty, h_qty) in human_edits_raw.items()
            )

            raw_headroom = settings.get("budget_headroom_minor")
            stated_headroom = int(raw_headroom) if isinstance(raw_headroom, (int, float)) else None
            scorecards = list_recent_scorecards(self._db, self.household_id, limit=24)
            ramp_history = [
                float(str(sc["precision_spend"])) if sc.get("precision_spend") is not None else None
                for sc in reversed(scorecards)
            ]
            ramp_state = compute_confidence_ramp(ramp_history)
            est_fee = await self._resolve_conservative_slot_fee_minor(on=on, now=now)

            proposal: CartProposal = compose_basket(
                ComposeInputs(
                    household_id=self.household_id,
                    store_key=self._store_key,
                    cycle_id=cycle_id,
                    delivery_on=anchor,
                    next_on=anchor + timedelta(days=eff_horizon),
                    now=now,
                    currency=self._currency,
                    calendar=hydrated.calendar,
                    skus=hydrated.skus,
                    sku_store_refs=hydrated.sku_store_refs,
                    staple_estimates=hydrated.staple_estimates,
                    dinner_needs=hydrated.dinner_allocation.needs,
                    offers=hydrated.offers,
                    rules=hydrated.rules,
                    # Nobody is home to eat it: no minimums, floors or restocks either.
                    policies=() if hydrated.cycle_skipped else hydrated.policies,
                    substitutions=hydrated.substitutions,
                    pantry=(
                        {}
                        if hydrated.cycle_skipped
                        else hydrated.dinner_allocation.remaining_pantry
                    ),
                    pantry_usage=hydrated.pantry_usage,
                    refusal_signals=hydrated.refusal_signals,
                    refusals_applied_in_consumption=hydrated.refusals_applied_in_consumption,
                    human_edits=human_edits,
                    confidence_floor=ramp_state.theta,
                    median_main_lines=hydrated.median_main_lines,
                    budget_target_minor=target_money.amount_minor,
                    stated_headroom_minor=stated_headroom,
                    max_cart_amount_minor=(
                        limits.max_cart_amount.amount_minor
                        if limits.max_cart_amount is not None
                        else None
                    ),
                    max_line_quantity=limits.max_line_quantity,
                    delivery_fee_minor=est_fee or 0,
                    dry_run=dry_run,
                    stock_preallocated_for_dinners=True,
                    pantry_low_concepts=(
                        frozenset() if hydrated.cycle_skipped else hydrated.pantry_low_concepts
                    ),
                )
            )
            dinner_upd_for_anchor = get_latest_dinner_plan_updated_at(
                self._db,
                household_id=self.household_id,
                cycle_anchor_on=anchor,
                cycle_end_on=cycle.end_on,
            )
            proposal_fp = compute_cycle_input_fingerprint(
                anchor_on=anchor,
                horizon_days=eff_horizon,
                pantry_revision=cycle_info.pantry_revision,
                dinner_plan_updated_at=dinner_upd_for_anchor,
                schedule_override=cycle_info.schedule_override,
                inputs_revision=self._inputs_revision(
                    cycle, now=now, delivery_on=delivery_on, is_whole_window=is_whole_window
                ),
            )
            stored: StoredProposal = save_cart_proposal(
                self._db,
                household_id=self.household_id,
                store_key=self._store_key,
                cycle_id=cycle_id,
                cycle_anchor_on=anchor,
                horizon_days=eff_horizon,
                proposal=proposal,
                dry_run=dry_run,
                now=now,
            )
            insert_implicit_signal(
                self._db,
                household_id=self.household_id,
                kind=SIGNAL_PROPOSAL_INPUTS,
                source="body",
                anchor_kind="proposal",
                anchor_id=str(stored.proposal_id),
                sku_id=None,
                recipe_id=None,
                cycle_anchor_on=anchor,
                detail={
                    "input_fingerprint": proposal_fp,
                    "pantry_revision": cycle_info.pantry_revision,
                    "horizon_days": eff_horizon,
                    "is_explicit_date": cycle_anchor_on is not None,
                    "is_whole_window": is_whole_window,
                    "delivery_on": delivery_on.isoformat() if delivery_on is not None else None,
                    "is_stated_delivery": delivery_on is not None and actor != "scheduler",
                    "is_held": proposal.budget.hold_cart_write,
                },
                now=now,
            )
            return {
                "proposal_id": stored.proposal_id,
                "cycle_id": stored.cycle_id,
                "horizon_days": stored.horizon_days,
                "dry_run": stored.dry_run,
                "total_minor": stored.total_minor,
                "delivery_fee_minor": stored.delivery_fee_minor,
                "currency": stored.currency,
                "budget_status": proposal.budget.status,
                "warnings": [w.code for w in proposal.warnings],
                "cycle_skipped": hydrated.cycle_skipped,
                "dinners_not_needed": [d.isoformat() for d in hydrated.away_dinners],
                # Nothing was bought for these: the recipe has no products to buy.
                "dinners_without_ingredients": [
                    entry.plan_date.isoformat()
                    for entry, rec in planned
                    if rec is not None
                    and not rec.ingredients
                    and entry.plan_date not in hydrated.away_dinners
                ],
                "lines": [
                    {
                        "sku_id": int(ln.sku_id),
                        "name": ln.name_snapshot,
                        "quantity_milli": ln.quantity_milli,
                        "layer": ln.layer,
                        "locked": ln.locked,
                        "reason_code": ln.reason.code,
                        "unit_price_minor": ln.unit_price_minor,
                    }
                    for ln in stored.lines
                ],
            }

        return await self._guards.run_mutating(
            actor=actor,
            scope=scope,
            tool_or_job="build_cart",
            handler=_run,
            args_for_hash={
                "cycle_anchor_on": cycle_anchor_on.isoformat() if cycle_anchor_on else None,
                "horizon_days": horizon_days,
                "delivery_on": delivery_on.isoformat() if delivery_on else None,
                "dry_run": dry_run,
            },
            idempotency_key=idempotency_key,
            allow_when_kill_switched=dry_run,
        )

    async def sync_proposal(
        self,
        *,
        proposal_id: int,
        authority: PrincipalAuthority,
        dry_run: bool = False,
        actor: Literal["mcp", "scheduler", "cli", "system"] = "mcp",
        scope: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        """Apply a fresh proposal_id (== MAX(proposal_id) for cycle) via apply_cart seam."""
        if self._provider is None or self._provider.cart is None:
            raise ServiceError("cart.provider_unavailable", "No Cart provider configured")
        provider = self._provider

        async def _run(now: datetime, on: date, limits: LimitsSnapshot) -> dict[str, object]:
            stored = get_cart_proposal(self._db, self.household_id, proposal_id)
            if stored is None:
                raise ServiceError("cart.proposal_not_found", f"Proposal {proposal_id} not found")
            current_cycle = self._cycle_info(on)
            active_cycle_id = current_cycle.cycle_id
            stored_window = CycleWindow(stored.cycle_anchor_on, stored.horizon_days)
            # A cart just built for another delivery date is a deliberate choice, not a stale one.
            prop_sig = get_latest_implicit_signal_by_anchor(
                self._db,
                household_id=self.household_id,
                kind=SIGNAL_PROPOSAL_INPUTS,
                anchor_id=str(stored.proposal_id),
            )
            raw_prop_detail = prop_sig.get("detail") if prop_sig is not None else None
            prop_detail = raw_prop_detail if isinstance(raw_prop_detail, Mapping) else {}
            is_explicit_cycle = (
                current_cycle.schedule_override is None
                and stored_window.end_on > on
                and prop_detail.get("is_explicit_date", True) is True
                and stored.proposal_id
                == get_latest_cart_proposal_id(self._db, self.household_id, self._store_key)
            )
            if stored.cycle_id != active_cycle_id and not is_explicit_cycle:
                raise ServiceError(
                    "cart.stale_proposal",
                    f"Proposal {proposal_id} belongs to cycle {stored.cycle_id} "
                    f"(active cycle is {active_cycle_id})",
                )
            latest = get_latest_cart_proposal(
                self._db, self.household_id, self._store_key, stored.cycle_id
            )
            if latest is None or latest.proposal_id != stored.proposal_id:
                raise ServiceError(
                    "cart.stale_proposal",
                    f"Proposal {proposal_id} is stale; latest for cycle {stored.cycle_id} is "
                    f"{latest.proposal_id if latest else None}",
                )

            # Verify pantry, dinner_plan, and schedule inputs have not changed since proposal build
            # (catches backdated photo confirmations, same-second mutations, and override changes).
            current_dinner_upd = get_latest_dinner_plan_updated_at(
                self._db,
                household_id=self.household_id,
                cycle_anchor_on=stored.cycle_anchor_on,
                cycle_end_on=stored_window.end_on,
            )
            current_fp = compute_cycle_input_fingerprint(
                anchor_on=stored.cycle_anchor_on,
                horizon_days=stored.horizon_days,
                pantry_revision=current_cycle.pantry_revision,
                dinner_plan_updated_at=current_dinner_upd,
                schedule_override=current_cycle.schedule_override,
                inputs_revision=self._inputs_revision(
                    stored_window,
                    now=now,
                    delivery_on=_stated_delivery(prop_detail),
                    is_whole_window=prop_detail.get("is_whole_window") is True,
                ),
            )
            if isinstance(raw_prop_detail, Mapping):
                recorded_fp = raw_prop_detail.get("input_fingerprint")
                if isinstance(recorded_fp, str) and recorded_fp != current_fp:
                    raise ServiceError(
                        "cart.stale_inputs",
                        "Pantry, dinner plan, or schedule changed after proposal was built; "
                        "rebuild cart before syncing",
                    )
            else:
                p_row = self._db.connection.execute(
                    SQL_PANTRY_LATEST_UPDATED, (str(self.household_id),)
                ).fetchone()
                if p_row is not None:
                    raw_p_upd = str(p_row[1] or "")
                    raw_p_conf = str(p_row[2] or "")
                    if (raw_p_upd and parse_utc(raw_p_upd) > stored.created_at) or (
                        raw_p_conf and parse_utc(raw_p_conf) > stored.created_at
                    ):
                        raise ServiceError(
                            "cart.stale_inputs",
                            "Pantry changed after proposal was built; rebuild cart before syncing",
                        )
                if current_dinner_upd is not None and current_dinner_upd > stored.created_at:
                    raise ServiceError(
                        "cart.stale_inputs",
                        "Dinner plan changed after proposal was built; rebuild cart before syncing",
                    )

            if prop_detail.get("is_held") is True:
                # Too expensive even without the optional lines: leave the cart as it stands.
                reason = Reason("cart_sync.ceiling_exceeded_held")
                held = ApplyCartResult(
                    status="blocked_ceiling",
                    applied_deltas=(),
                    projected_total=Money(
                        stored.total_minor + stored.delivery_fee_minor, stored.currency
                    ),
                    human_lines_preserved=(),
                    blockers=(CartBlocker(code=reason.code, reason=reason),),
                    baseline_updated=False,
                )
                self._raise_blocker_inbox_if_needed(held, now=now)
                return {
                    **self._apply_result_dict(held),
                    "proposal_id": stored.proposal_id,
                    "cycle_id": stored.cycle_id,
                }

            desired: list[DesiredCartLine] = []
            for ln in stored.lines:
                sku = get_sku_by_id(self._db, ln.sku_id)
                if sku is None or sku.store_key != self._store_key:
                    continue
                if sku.store_key != self._store_key:
                    raise ServiceError(
                        "cart.invalid_store_sku",
                        f"Proposal line sku_id={int(ln.sku_id)} belongs to store "
                        f"{str(sku.store_key)!r}, not active cart store {str(self._store_key)!r}",
                    )
                desired.append(
                    DesiredCartLine(
                        sku_id=ln.sku_id,
                        store_ref=sku.ref,
                        quantity_milli=ln.quantity_milli,
                        locked=ln.locked,
                        reason=ln.reason,
                        unit_price_minor=ln.unit_price_minor,
                        score=ln.score,
                    )
                )

            fallback_fee = await self._resolve_conservative_slot_fee_minor(
                on=on, now=now, require_live=True
            )
            gateway = ProviderCartGateway(
                db=self._db,
                provider=provider,
                cycle_id=stored.cycle_id,
                on=on,
                now=now,
                fallback_delivery_fee_minor=fallback_fee,
            )
            ctx = ApplyCartContext(
                now=now,
                on=on,
                cycle_id=stored.cycle_id,
                proposal_id=stored.proposal_id,
                limits=limits,
                gateway=gateway,
                store=self._cart_store,
            )
            scoped_idem = (
                f"{scope or actor}:sync_cart:{idempotency_key}"
                if idempotency_key is not None
                else None
            )
            plan_sha = hashlib.sha256(
                json.dumps(
                    {"tool": "sync_cart", "proposal_id": proposal_id, "dry_run": dry_run},
                    sort_keys=True,
                ).encode("utf-8")
            ).hexdigest()
            plan = CartWritePlan(
                household_id=self.household_id,
                store_key=self._store_key,
                cycle_id=stored.cycle_id,
                source="compose",
                authority=authority,
                desired_lines=tuple(desired),
                recipe_groups=(),
                idempotency_key=scoped_idem,
                args_sha256=plan_sha,
                dry_run=dry_run,
                proposal_id=stored.proposal_id,
            )
            if not dry_run:
                await self._prepare_cart_cycle(stored.cycle_id, gateway)
            res = await self._apply(ctx, plan, gateway)
            stand_ins_applied: list[dict[str, object]] = []
            skipped_sold_out: list[dict[str, object]] = []
            if res.status == "blocked_sold_out" and not dry_run:
                sold_out_ids = {
                    b.sku_id
                    for b in res.blockers
                    if b.code == "cart_sync.sku_sold_out" and b.sku_id is not None
                }
                if sold_out_ids:
                    present_ids = {dl.sku_id for dl in desired}
                    repaired: list[DesiredCartLine] = []
                    for dl in desired:
                        if dl.sku_id not in sold_out_ids:
                            repaired.append(dl)
                            continue
                        orig_sku = get_sku_by_id(self._db, dl.sku_id)
                        stand_in = (
                            await self._find_safe_live_stand_in(
                                sku=orig_sku,
                                orig_price_minor=dl.unit_price_minor,
                                excluded_ids=present_ids,
                                on=on,
                                now=now,
                            )
                            if orig_sku is not None
                            else None
                        )
                        if stand_in is not None:
                            rep_sku, rep_price = stand_in
                            present_ids.add(rep_sku.sku_id)
                            repaired.append(
                                DesiredCartLine(
                                    sku_id=rep_sku.sku_id,
                                    store_ref=rep_sku.ref,
                                    quantity_milli=dl.quantity_milli,
                                    locked=dl.locked,
                                    reason=Reason(
                                        "inventory.stand_in_applied",
                                        {"replacement": rep_sku.name},
                                    ),
                                    unit_price_minor=rep_price.amount_minor,
                                )
                            )
                            stand_ins_applied.append(
                                {
                                    "from_sku_id": int(dl.sku_id),
                                    "from_name": orig_sku.name if orig_sku else dl.store_ref,
                                    "to_sku_id": int(rep_sku.sku_id),
                                    "to_name": rep_sku.name,
                                }
                            )
                        else:
                            item_name = orig_sku.name if orig_sku is not None else dl.store_ref
                            skipped_sold_out.append(
                                {
                                    "sku_id": int(dl.sku_id),
                                    "store_ref": dl.store_ref,
                                    "name": item_name,
                                }
                            )
                            if self._db.mode == "rw":
                                fp = hashlib.sha256(
                                    f"sold_out:{stored.cycle_id}:{int(dl.sku_id)}".encode()
                                ).hexdigest()[:24]
                                upsert_inbox_item(
                                    self._db,
                                    household_id=self.household_id,
                                    item_id=f"sold_out:{stored.cycle_id}:{int(dl.sku_id)}",
                                    fingerprint=fp,
                                    level="warning",
                                    kind="sold_out",
                                    notify_tag=f"skafferi-sold-out-{int(dl.sku_id)}",
                                    error_code=f"cart_sync.sku_sold_out:{item_name}",
                                    now=now,
                                )
                    if repaired:
                        repaired_plan = CartWritePlan(
                            household_id=plan.household_id,
                            store_key=plan.store_key,
                            cycle_id=plan.cycle_id,
                            source=plan.source,
                            authority=plan.authority,
                            desired_lines=tuple(repaired),
                            recipe_groups=plan.recipe_groups,
                            idempotency_key=plan.idempotency_key,
                            args_sha256=plan.args_sha256,
                            dry_run=plan.dry_run,
                            proposal_id=plan.proposal_id,
                        )
                        res = await self._apply(ctx, repaired_plan, gateway)
            if res.status == "applied":
                mark_proposal_applied(self._db, self.household_id, stored.proposal_id)
            self._raise_blocker_inbox_if_needed(res, now=now)
            out = self._apply_result_dict(res)
            out["proposal_id"] = stored.proposal_id
            out["cycle_id"] = stored.cycle_id
            if stand_ins_applied:
                out["stand_ins_applied"] = stand_ins_applied
            if skipped_sold_out:
                out["skipped_sold_out"] = skipped_sold_out
            return out

        return await self._guards.run_mutating(
            actor=actor,
            scope=scope,
            tool_or_job="sync_cart",
            handler=_run,
            args_for_hash={"proposal_id": proposal_id, "dry_run": dry_run},
            idempotency_key=idempotency_key,
        )

    async def set_item_quantity(
        self,
        *,
        sku_id: SkuId,
        quantity_milli: int,
        authority: PrincipalAuthority,
        dry_run: bool = False,
        cycle_id: str | None = None,
        actor: Literal["mcp", "scheduler", "cli", "system"] = "mcp",
        scope: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        """Set absolute quantity_milli (0 = remove) for one SKU strictly via apply_cart."""
        if quantity_milli < 0:
            raise ServiceError("cart.invalid_quantity", "quantity_milli must be >= 0")
        if self._provider is None or self._provider.cart is None:
            raise ServiceError("cart.provider_unavailable", "No Cart provider configured")
        provider = self._provider

        async def _run(now: datetime, on: date, limits: LimitsSnapshot) -> dict[str, object]:
            sku = get_sku_by_id(self._db, sku_id)
            if sku is None:
                raise ServiceError("sku.not_found", f"Unknown sku_id {int(sku_id)}")
            if sku.store_key != self._store_key:
                raise ServiceError(
                    "sku.not_found",
                    f"sku_id {int(sku_id)} belongs to {sku.store_key}, not {self._store_key}",
                )
            cid = cycle_id or self._active_cycle(on)[0]
            fallback_fee = await self._resolve_conservative_slot_fee_minor(
                on=on, now=now, require_live=True
            )
            gateway = ProviderCartGateway(
                db=self._db,
                provider=provider,
                cycle_id=cid,
                on=on,
                now=now,
                fallback_delivery_fee_minor=fallback_fee,
            )
            ctx = ApplyCartContext(
                now=now,
                on=on,
                cycle_id=cid,
                proposal_id=None,
                limits=limits,
                gateway=gateway,
                store=self._cart_store,
            )
            src: Literal["mcp", "cli"] = "cli" if authority == "local_cli" else "mcp"
            scoped_idem = (
                f"{scope or actor}:set_cart_item:{idempotency_key}"
                if idempotency_key is not None
                else None
            )
            plan_sha = hashlib.sha256(
                json.dumps(
                    {
                        "tool": "set_cart_item",
                        "sku_id": int(sku_id),
                        "quantity_milli": quantity_milli,
                        "cycle_id": cid,
                        "dry_run": dry_run,
                    },
                    sort_keys=True,
                ).encode("utf-8")
            ).hexdigest()
            plan = CartWritePlan(
                household_id=self.household_id,
                store_key=self._store_key,
                cycle_id=cid,
                source=src,
                authority=authority,
                desired_lines=(
                    DesiredCartLine(
                        sku_id=sku_id,
                        store_ref=sku.ref,
                        quantity_milli=quantity_milli,
                        locked=True,
                        reason=Reason(
                            code="cart_sync.human_edit_preserved",
                            params={"quantity": quantity_milli},
                        ),
                    ),
                ),
                recipe_groups=(),
                idempotency_key=scoped_idem,
                args_sha256=plan_sha,
                dry_run=dry_run,
            )
            if not dry_run:
                await self._prepare_cart_cycle(cid, gateway)
            previous_ask = self._cart_store.read_desk_edits(
                self.household_id, self._store_key, cid
            ).get(sku_id)
            if previous_ask is not None:
                # A new request replaces the last one instead of being blocked by it.
                self._cart_store.clear_human_edit(self.household_id, self._store_key, cid, sku_id)
            res = await self._apply(ctx, plan, gateway)
            applied = res.status == "applied" and not any(
                h.sku_id == sku_id for h in res.human_lines_preserved
            )
            if applied and not dry_run:
                self._cart_store.record_desk_edit(
                    self.household_id, self._store_key, cid, sku_id, quantity_milli, now
                )
            elif previous_ask is not None:
                self._cart_store.record_desk_edit(
                    self.household_id, self._store_key, cid, sku_id, previous_ask, now
                )
            self._raise_blocker_inbox_if_needed(res, now=now)
            return self._apply_result_dict(res)

        return await self._guards.run_mutating(
            actor=actor,
            scope=scope,
            tool_or_job="set_cart_item",
            handler=_run,
            args_for_hash={
                "sku_id": int(sku_id),
                "quantity_milli": quantity_milli,
                "dry_run": dry_run,
            },
            idempotency_key=idempotency_key,
        )

    async def take_back_last_write(
        self,
        *,
        authority: PrincipalAuthority,
        write_id: str | None = None,
        cycle_id: str | None = None,
        actor: Literal["mcp", "scheduler", "cli", "system"] = "cli",
        scope: str | None = None,
    ) -> dict[str, object]:
        """Safely roll back a verified cart_write_ledger entry without touching human edits."""
        del authority
        if self._provider is None or self._provider.cart is None:
            raise ServiceError("cart.provider_unavailable", "No Cart provider configured")
        provider = self._provider

        async def _run(now: datetime, on: date, limits: LimitsSnapshot) -> dict[str, object]:
            cid = cycle_id or self._active_cycle(on)[0]
            entry = (
                get_write_ledger_entry(self._db, write_id)
                if write_id is not None
                else get_latest_applied_write_ledger(
                    self._db, self.household_id, self._store_key, cid
                )
            )
            if entry is None:
                raise ServiceError(
                    "cart.no_write_to_rollback", "No applied write found to roll back"
                )
            gateway = ProviderCartGateway(
                db=self._db,
                provider=provider,
                cycle_id=entry.cycle_id,
                on=on,
                now=now,
            )
            ctx = ApplyCartContext(
                now=now,
                on=on,
                cycle_id=entry.cycle_id,
                proposal_id=None,
                limits=limits,
                gateway=gateway,
                store=self._cart_store,
            )
            res = await take_back(ctx, entry)
            return self._apply_result_dict(res)

        return await self._guards.run_mutating(
            actor=actor,
            scope=scope,
            tool_or_job="take_back",
            handler=_run,
        )

    async def list_slots(
        self,
        *,
        on_date: date | None = None,
        from_date: date | None = None,
        to_date: date | None = None,
        use_live: bool = True,
    ) -> dict[str, object]:
        """List available delivery slots (live with poll_state cache fallback)."""
        now = self._guards.clock.now()
        tz = self._guards.timezone
        on = now.astimezone(tz).date()
        override = get_active_schedule_override(self._db, self.household_id, on=on)
        source = "cache"
        currency = self._currency
        selected_slot_ref: str | None = None
        slots_out: list[dict[str, object]] = []

        if use_live and self._provider is not None and self._provider.slots is not None:
            try:
                picker = await self._provider.slots.list_slots()
                source = "live"
                currency = picker.currency
                for s in picker.slots:
                    delivery_day = s.starts_at.astimezone(tz).date()
                    if s.is_selected:
                        selected_slot_ref = s.slot_ref
                    slots_out.append(
                        {
                            "slot_ref": s.slot_ref,
                            "delivery_date": delivery_day.isoformat(),
                            "starts_at": format_utc(s.starts_at),
                            "ends_at": format_utc(s.ends_at),
                            "cutoff_at": format_utc(s.cutoff_at),
                            "price_minor": s.price.amount_minor,
                            "currency": s.price.currency,
                            "is_cheapest": s.is_cheapest,
                            "is_selected": s.is_selected,
                            "is_full": s.is_full,
                            "is_unavailable": s.is_unavailable,
                        }
                    )
            except (TransportError, ProviderError):
                source = "cache"

        if source == "cache":
            rec = load_poll_record(self._db, self.household_id, f"slots:{self._store_key}")
            if rec is not None:
                try:
                    detail = json.loads(rec.detail_json)
                except ValueError:
                    detail = {}
                if isinstance(detail, dict):
                    raw_slots = detail.get("slots")
                    if isinstance(raw_slots, list):
                        for item in raw_slots:
                            if not isinstance(item, dict):
                                continue
                            if item.get("is_selected") and isinstance(item.get("slot_ref"), str):
                                selected_slot_ref = str(item["slot_ref"])
                            slots_out.append(dict(item))

        filtered: list[dict[str, object]] = []
        for entry in slots_out:
            raw_d = entry.get("delivery_date")
            if isinstance(raw_d, str) and raw_d:
                try:
                    entry_day = date.fromisoformat(raw_d)
                except ValueError:
                    continue
                if on_date is not None and entry_day != on_date:
                    continue
                if from_date is not None and entry_day < from_date:
                    continue
                if to_date is not None and entry_day > to_date:
                    continue
            filtered.append(entry)

        return {
            "source": source,
            "currency": currency,
            "selected_slot_ref": selected_slot_ref,
            "schedule_override": override.to_dict(on=on) if override is not None else None,
            "slots": filtered,
        }

    async def reserve_slot(
        self,
        *,
        slot_ref: str | None = None,
        target_delivery_on: date | None = None,
        unattended: bool | None = None,
        force: bool = False,
        authority: PrincipalAuthority = "automated",
        actor: Literal["mcp", "scheduler", "cli", "system"] = "scheduler",
        scope: str | None = None,
    ) -> dict[str, object]:
        """Reserve a delivery slot preserving human choice and respecting schedule overrides."""
        if self._provider is None or self._provider.slots is None:
            raise ServiceError("slots.unavailable", "Provider does not support delivery slots")
        slots_api = self._provider.slots

        async def _run(now: datetime, on: date, limits: LimitsSnapshot) -> dict[str, object]:
            picker = await slots_api.list_slots()
            if picker.is_unattended_selected is not None:
                upsert_household_setting(
                    self._db,
                    household_id=self.household_id,
                    key="unattended_delivery",
                    value=picker.is_unattended_selected,
                    provenance=Provenance.STATED,
                    source="provider",
                    now=now,
                )

            override = get_active_schedule_override(self._db, self.household_id, on=on)
            eff_target_on = target_delivery_on or (
                override.target_delivery_on if override is not None else None
            )

            existing_selected = next((s for s in picker.slots if s.is_selected), None)
            if (
                existing_selected is not None
                and (
                    eff_target_on is None
                    or existing_selected.starts_at.astimezone(self._guards.timezone).date()
                    == eff_target_on
                )
                and not (force and authority == "local_cli")
            ):
                return {
                    "reserved": False,
                    "preserved_human_slot": True,
                    "slot_ref": existing_selected.slot_ref,
                    "delivery_on": existing_selected.starts_at.astimezone(self._guards.timezone)
                    .date()
                    .isoformat(),
                    "cutoff_at": format_utc(existing_selected.cutoff_at),
                }

            valid_addrs = [a for a in picker.addresses if a.is_delivery_available]
            if not valid_addrs:
                raise ServiceError("slots.no_address", "No deliverable address returned by store")
            primary_addr = next((a for a in valid_addrs if a.is_primary), valid_addrs[0])

            chosen = None
            if slot_ref is not None:
                chosen = next((s for s in picker.slots if s.slot_ref == slot_ref), None)
                if chosen is None:
                    raise ServiceError("slots.not_found", f"Unknown delivery slot {slot_ref!r}")
                if chosen.is_full or chosen.is_unavailable or chosen.cutoff_at <= now:
                    raise ServiceError(
                        "slots.unavailable_slot",
                        f"Delivery slot {slot_ref!r} is no longer available",
                    )
                chosen_day = chosen.starts_at.astimezone(self._guards.timezone).date()
                if eff_target_on is not None and chosen_day != eff_target_on:
                    raise ServiceError(
                        "slots.date_mismatch",
                        f"Slot {slot_ref!r} delivers on {chosen_day.isoformat()}, "
                        f"expected {eff_target_on.isoformat()}",
                    )
            else:
                available = [
                    s
                    for s in picker.slots
                    if not s.is_full and not s.is_unavailable and s.cutoff_at > now
                ]
                if eff_target_on is not None:
                    matching = [
                        s
                        for s in available
                        if s.starts_at.astimezone(self._guards.timezone).date() == eff_target_on
                    ]
                    if not matching:
                        raise ServiceError(
                            "slots.none_available_for_date",
                            f"No available delivery slots on {eff_target_on.isoformat()}",
                        )
                    available = matching
                if not available:
                    raise ServiceError("slots.none_available", "No available delivery slots")
                cheapest = [s for s in available if s.is_cheapest]
                chosen = cheapest[0] if cheapest else available[0]

            ceiling = limits.max_cart_amount
            if ceiling is None:
                raise ServiceError(
                    "limits.max_cart_amount_unconfigured",
                    "Spending ceiling max_cart_amount must be configured before reserving a slot",
                )
            if chosen.price.currency != ceiling.currency:
                raise ServiceError(
                    "limits.currency_mismatch",
                    f"Slot currency {chosen.price.currency} does not match ceiling currency "
                    f"{ceiling.currency}",
                )
            cart_subtotal_minor = 0
            if self._provider is not None and self._provider.cart is not None:
                live_cart = await self._provider.cart.read_cart()
                for line in live_cart.lines:
                    if line.quantity_milli <= 0:
                        continue
                    if line.unit_price is None or line.unit_price.currency != ceiling.currency:
                        raise ServiceError(
                            "limits.unpriced_cart_line",
                            "Cannot verify spending ceiling for slot reservation with unpriced "
                            "or mismatched-currency cart lines",
                        )
                    cart_subtotal_minor += (
                        line.unit_price.amount_minor * line.quantity_milli + 999
                    ) // 1000
            projected_total_minor = cart_subtotal_minor + chosen.price.amount_minor
            if projected_total_minor > ceiling.amount_minor:
                raise ServiceError(
                    "limits.max_cart_amount_exceeded",
                    f"Reserving slot {chosen.slot_ref!r} would bring projected cart total "
                    f"({projected_total_minor} {ceiling.currency} minor) above ceiling "
                    f"({ceiling.amount_minor} {ceiling.currency} minor)",
                )

            eff_unattended = (
                unattended
                if unattended is not None
                else bool(picker.is_unattended_selected and picker.unattended_available)
            )
            res = await slots_api.reserve_slot(
                slot_ref=chosen.slot_ref,
                address_ref=primary_addr.address_ref,
                unattended=eff_unattended,
            )
            return {
                "reserved": True,
                "preserved_human_slot": False,
                "slot_ref": res.slot_ref,
                "delivery_on": chosen.starts_at.astimezone(self._guards.timezone)
                .date()
                .isoformat(),
                "unattended": res.unattended,
                "cutoff_at": format_utc(chosen.cutoff_at),
            }

        return await self._guards.run_mutating(
            actor=actor,
            scope=scope,
            tool_or_job="reserve_slot",
            handler=_run,
        )

    async def amend_order(
        self,
        *,
        external_ref: str,
        removals_by_sku: Mapping[SkuId, int],
        authority: PrincipalAuthority,
    ) -> dict[str, object]:
        """Local-CLI-only order item removal gated off MCP and automation (Spec 03 §7.3)."""
        if authority != "local_cli":
            raise ServiceError(
                "safety.local_cli_required",
                "Order amendment is strictly local-CLI-only (`skafferi amend`)",
            )
        if self._provider is None or self._provider.amend is None:
            raise ServiceError("amend.unavailable", "Provider does not support Amend")
        amend_api = self._provider.amend

        async def _run(now: datetime, on: date, limits: LimitsSnapshot) -> dict[str, object]:
            order_row = self._db.connection.execute(
                SQL_PURCHASE_EVENT_GET_BY_REF,
                (str(self.household_id), str(self._store_key), external_ref),
            ).fetchone()
            cutoff_at = (
                parse_utc(str(order_row[10]))
                if order_row is not None and order_row[10] is not None
                else None
            )

            delivery_on = (
                date.fromisoformat(str(order_row[8]))
                if order_row is not None and order_row[8] is not None
                else None
            )
            cycle_id, cycle_anchor_on = self._cycle_of_order(delivery_on, on=on)

            amendable = await amend_api.get_amendable_items(external_ref)
            ordered_by_ref = {item.ref: item.quantity_ordered for item in amendable}

            baseline_milli: dict[SkuId, int] = {}
            wanted_milli: dict[SkuId, int] = {}
            ref_by_sku: dict[SkuId, str] = {}
            for sid, drop_units in removals_by_sku.items():
                sku = get_sku_by_id(self._db, sid)
                if sku is None:
                    raise ServiceError("sku.not_found", f"Unknown sku_id {int(sid)}")
                ref_by_sku[sid] = sku.ref
                ordered = ordered_by_ref.get(sku.ref, 0)
                baseline_milli[sid] = ordered * 1000
                wanted_milli[sid] = max(0, (ordered - max(0, drop_units)) * 1000)

            plan = plan_amend_order(
                AmendOrderRequest(
                    authority=authority,
                    now=now,
                    cutoff_at=cutoff_at,
                    baseline_milli=baseline_milli,
                    wanted_milli=wanted_milli,
                    live_cart_milli={},
                )
            )
            if not plan.allowed:
                code = plan.blocker.code if plan.blocker is not None else "amend.blocked"
                raise ServiceError(code, f"Order amendment blocked: {code}")

            api_removals: dict[str, int] = {}
            for sid, milli in plan.post_checkout_removals_milli.items():
                units = milli // 1000
                if units > 0:
                    api_removals[ref_by_sku[sid]] = units

            existing_amend = get_order_amendment(
                self._db, self.household_id, self._store_key, external_ref
            )
            agent_removed: dict[str, int] = (
                dict(existing_amend.agent_removed) if existing_amend is not None else {}
            )
            manual_in_app: tuple[str, ...] = ()
            errors: tuple[str, ...] = ()
            try:
                if api_removals:
                    res = await amend_api.remove_items(external_ref, removals=api_removals)
                    for ref, qty in res.removed.items():
                        agent_removed[ref] = agent_removed.get(ref, 0) + qty
                    manual_in_app = res.manual_in_app
                    errors = res.errors
            finally:
                # Spec 03 §7.3: persist order_amendments in a finally block.
                upsert_order_amendment(
                    self._db,
                    household_id=self.household_id,
                    store_key=self._store_key,
                    external_ref=external_ref,
                    cycle_id=cycle_id,
                    cycle_anchor_on=cycle_anchor_on,
                    baseline=ordered_by_ref,
                    extra=dict(existing_amend.extra) if existing_amend is not None else {},
                    agent_removed=agent_removed,
                    now=now,
                )

            return {
                "external_ref": external_ref,
                "removed": agent_removed,
                "manual_in_app": list(manual_in_app),
                "errors": list(errors),
            }

        return await self._guards.run_mutating(
            actor="cli",
            scope="local_cli",
            tool_or_job="amend",
            handler=_run,
        )

    # -----------------------------------------------------------------------
    # Strictly read-only CardView builders (Spec 01 §5.3, Spec 04 §5.1)
    # -----------------------------------------------------------------------

    def build_week_view(
        self,
        *,
        cycle_anchor_on: date | None = None,
        preloaded: Sequence[tuple[StoredDinnerPlanRow, StoredRecipe | None]] | None = None,
    ) -> WeekView:
        now = self._guards.clock.now()
        on = now.astimezone(self._guards.timezone).date()
        anchor = cycle_anchor_on or self._cycle_info(on).anchor_on
        last_day = anchor + timedelta(days=DEFAULT_HORIZON_DAYS - 1)
        joined = (
            tuple(preloaded)
            if preloaded is not None
            else list_week_dinners(self._db, household_id=self.household_id, anchor=anchor)
        )
        calendar = load_presence_calendar(
            self._db,
            household_id=self.household_id,
            start_on=anchor,
            end_on=max([last_day, *(row.plan_date for row, _rec in joined)]),
            now=now,
        )
        away_dates = {
            row.plan_date
            for row, _rec in joined
            if row.recipe_id is not None
            and row.status not in ("skipped", "dropped", "cooked")
            and not is_dinner_wanted(row, calendar)
        }

        # Lightweight frozen-only lookup across the week in ONE indexed query.
        week_sids = sorted(
            {
                raw_sid
                for _row, rec in joined
                if rec is not None
                for item in rec.ingredients
                if isinstance((raw_sid := item.get("sku_id")), int)
            }
        )
        frozen_by_id: dict[int, str] = {}
        if week_sids:
            for fr in self._db.connection.execute(
                SQL_SKU_FROZEN_NAMES_BY_IDS, (json.dumps(week_sids),)
            ).fetchall():
                frozen_by_id[int(fr[0])] = str(fr[1])

        deadline_local: str | None = None
        cutoff_row = self._db.connection.execute(
            SQL_PURCHASE_EVENT_NEXT_OPEN_CUTOFF,
            (
                str(self.household_id),
                str(self._store_key),
                format_utc(self._guards.clock.now()),
            ),
        ).fetchone()
        if cutoff_row is not None and cutoff_row[0] is not None:
            cutoff_dt = parse_utc(str(cutoff_row[0]))
            loc = get_locale(self._locale_code, tz=self._guards.timezone)
            cutoff_local_date = cutoff_dt.astimezone(self._guards.timezone).date()
            time_str = loc.format_local_time(cutoff_dt, self._guards.timezone)
            if cutoff_local_date == on:
                deadline_local = time_str
            else:
                weekdays_lbl = _WEEKDAYS_NB if self._locale_code == "nb" else _WEEKDAYS_EN
                deadline_local = f"{weekdays_lbl[cutoff_local_date.weekday()]} {time_str}"

        weekdays = _WEEKDAYS_NB if self._locale_code == "nb" else _WEEKDAYS_EN
        usual = (
            usual_portions(self._db, self.household_id)
            if any(row.portions is None for row, _rec in joined)
            else None
        )
        days: list[WeekDayView] = []
        for row, rec in joined:
            portions = planned_portions(row, rec, calendar, usual=usual)
            status = map_dinner_plan_status(
                row.status,
                is_away=row.plan_date in away_dates,
            )
            thaw_names: list[str] = []
            if rec is not None and frozen_by_id:
                seen_thaw: set[str] = set()
                for item in rec.ingredients:
                    raw_sid = item.get("sku_id")
                    if isinstance(raw_sid, int):
                        f_name = frozen_by_id.get(raw_sid)
                        if f_name is not None and f_name not in seen_thaw:
                            seen_thaw.add(f_name)
                            thaw_names.append(f_name)
            days.append(
                WeekDayView(
                    plan_date=row.plan_date,
                    weekday=weekdays[row.plan_date.weekday()],
                    title=rec.title if rec is not None else "-",
                    recipe_id=row.recipe_id,
                    minutes=rec.prep_minutes if rec is not None else None,
                    portions=_format_portions(portions),
                    status=status,
                    image_url=rec.image_url if rec is not None else None,
                    chosen_by=row.chosen_by,
                    thaw=tuple(thaw_names),
                )
            )
        return WeekView(
            cycle_id=anchor.isoformat(),
            anchor_on=anchor,
            deadline_local=deadline_local,
            days=tuple(days),
        )

    def build_recipe_view(
        self,
        *,
        recipe_id: str | None = None,
        plan_date: date | None = None,
        preloaded: tuple[StoredDinnerPlanRow | None, StoredRecipe] | None = None,
    ) -> RecipeView:
        effective_portions: float | None = None
        plan_row: StoredDinnerPlanRow | None = None
        rec: StoredRecipe | None = None
        if preloaded is not None:
            plan_row, rec = preloaded
        else:
            rid = recipe_id
            if rid is None and plan_date is not None:
                joined = get_dinner_plan_with_recipe(self._db, self.household_id, plan_date)
                if joined is not None:
                    plan_row, rec = joined
                    rid = plan_row.recipe_id
            elif rid is not None:
                rec = get_recipe(self._db, self.household_id, rid)
            if rid is None:
                raise ServiceError("cards.recipe_required", "Specify recipe_id or plan_date")
            if rec is None:
                raise ServiceError("meals.recipe_not_found", f"Recipe {rid!r} not found")

        if plan_row is not None:
            effective_portions = plan_row.portions
            if effective_portions is None:
                evening = load_presence_calendar(
                    self._db,
                    household_id=self.household_id,
                    start_on=plan_row.plan_date,
                    end_on=plan_row.plan_date,
                    now=self._guards.clock.now(),
                )
                effective_portions = planned_portions(
                    plan_row, rec, evening, usual=usual_portions(self._db, self.household_id)
                )
        if effective_portions is None and rec.default_portions is not None:
            effective_portions = rec.default_portions
        portions_str = _format_portions(effective_portions)

        # Bulk-fetch all ingredient SKUs in ONE query instead of N+1.
        ing_sids = [
            SkuId(raw_sid)
            for item in rec.ingredients
            if isinstance((raw_sid := item.get("sku_id")), int)
        ]
        skus_batch = get_skus_by_ids(self._db, ing_sids)

        thaw: list[str] = []
        seen_thaw: set[str] = set()
        ingredients: list[RecipeIngredientView] = []
        for item in rec.ingredients:
            label = str(item.get("name") or item.get("sku_id") or "")
            is_basic = bool(item.get("is_basic", False))
            raw_sid = item.get("sku_id")
            if isinstance(raw_sid, int):
                sku = skus_batch.get(SkuId(raw_sid))
                if sku is not None and sku.storage is Storage.FROZEN and sku.name not in seen_thaw:
                    seen_thaw.add(sku.name)
                    thaw.append(sku.name)
            ingredients.append(
                RecipeIngredientView(
                    label=label,
                    amount=str(item.get("display_amount") or ""),
                    group=str(item.get("group_label") or ""),
                    status="at_home" if is_basic else "bought",
                )
            )

        # Merge cached chef-written text from written_recipes when available (1 indexed lookup).
        intro = rec.lead
        steps = rec.steps
        tips = rec.tips
        written = get_latest_written_recipe(
            self._db, self.household_id, rec.recipe_id, portions=effective_portions
        )
        if written is not None and written.get("format") == CARD_FORMAT:
            # A structured card: same allergy gate as show_recipe, then plain step text.
            try:
                card = parse_card(written)
            except CardFormatError:
                card = None
            if card is not None and not allergy_issues(
                card, hard_rule_specs(self._db, self.household_id)
            ):
                shown = show_card(card, effective_portions or card.portions)
                intro = shown.lead
                steps = tuple(st.text.replace("**", "") for st in shown.steps)
                tips = tuple(st.tip for st in shown.steps if st.tip)
            else:
                intro, steps, tips = None, (), ()
            written = None
        if written is not None:
            raw_intro = written.get("intro") or written.get("lead")
            if isinstance(raw_intro, str) and raw_intro.strip():
                intro = raw_intro.strip()
            raw_steps = written.get("steps")
            if isinstance(raw_steps, list) and raw_steps:
                steps = tuple(str(s) for s in raw_steps if str(s).strip())
            raw_tips = written.get("tips")
            if isinstance(raw_tips, list) and raw_tips:
                tips = tuple(str(t) for t in raw_tips if str(t).strip())
            raw_thaw = written.get("thaw")
            if isinstance(raw_thaw, list):
                for t_item in raw_thaw:
                    t_str = str(t_item).strip()
                    if t_str and t_str not in seen_thaw:
                        seen_thaw.add(t_str)
                        thaw.append(t_str)

        # Surface any allergen/safety notices via bulk hard-rule check.
        allergy_notes: list[str] = []
        if ing_sids:
            now = self._guards.clock.now()
            verdicts = evaluate_skus_hard_rules(
                self._db,
                self.household_id,
                ing_sids,
                now,
                prefetched_skus=skus_batch,
                persist_revocations=False,
            )
            loc = get_locale(self._locale_code, tz=self._guards.timezone)
            seen_notes: set[str] = set()
            for sid in ing_sids:
                verdict, reason = verdicts.get(sid, (AllergenVerdict.ALLOW, None))
                if verdict is not AllergenVerdict.ALLOW:
                    sku = skus_batch.get(sid)
                    name = sku.name if sku is not None else f"SKU {int(sid)}"
                    note = (
                        f"{name}: {loc.render_reason(reason)}"
                        if reason is not None
                        else f"{name} ({verdict.value})"
                    )
                    if note not in seen_notes:
                        seen_notes.add(note)
                        allergy_notes.append(note)

        return RecipeView(
            recipe_id=rec.recipe_id,
            title=rec.title,
            portions=portions_str,
            minutes=rec.prep_minutes,
            difficulty=rec.difficulty,
            intro=intro,
            thaw=tuple(thaw),
            ingredients=tuple(ingredients),
            steps=steps,
            tips=tips,
            image_url=rec.image_url,
            allergy_notes=tuple(allergy_notes),
        )

    def build_stock_check_view(self) -> StockCheckView:
        now = self._guards.clock.now()
        on = now.astimezone(self._guards.timezone).date()
        ranked, skus_by_id, pantry_map = compute_stocktake_candidates(
            self._db,
            household_id=self.household_id,
            store_key=self._store_key,
            on=on,
            now=now,
            currency=self._currency,
        )
        if ranked:
            cal = load_presence_calendar(
                self._db,
                household_id=self.household_id,
                start_on=on - timedelta(days=120),
                end_on=on,
                now=now,
            )
            cand_items: list[StockCheckItemView] = []
            for cand in ranked[:10]:
                sku = skus_by_id.get(cand.sku_id)
                label = sku.name if sku is not None else cand.concept_key
                p_entry = pantry_map.get(cand.concept_key)
                if p_entry is not None:
                    proj = project_pantry(
                        p_entry,
                        cal,
                        on=on,
                        storage=sku.storage if sku is not None else None,
                    )
                    expected_str = f"{proj.projected_units_milli / 1000:g}"
                else:
                    expected_str = "?"
                cand_items.append(
                    StockCheckItemView(
                        item_id=cand.concept_key,
                        label=label,
                        last_bought_on=cand.last_purchased_on,
                        expected_left=expected_str,
                        mistake_cost=Money(cand.expected_mistake_cost_minor, self._currency),
                    )
                )
            return StockCheckView(items=tuple(cand_items))

        rows = list_pantry_rows(self._db, self.household_id)[:10]
        items = tuple(
            StockCheckItemView(
                item_id=str(r["concept_key"]),
                label=str(r["concept_key"]),
                last_bought_on=None,
                expected_left=f"{int(str(r['estimated_units_milli'])) / 1000:g}",
                mistake_cost=Money(5000, self._currency),
            )
            for r in rows
        )
        return StockCheckView(items=items)

    def build_swap_picker_view(
        self, *, replacing: str, sku_id: SkuId | None = None
    ) -> SwapPickerView:
        options: list[SwapOptionView] = []
        if sku_id is not None:
            sku = get_sku_by_id(self._db, sku_id)
            if sku is not None:
                candidates: list[tuple[SkuId, str]] = []
                seen_sids: set[int] = {int(sku_id)}

                # Fast indexed lookup via sku_similarity_prior first (zero full table scan).
                sim_rows = self._db.connection.execute(
                    SQL_SKU_SIMILAR_CANDIDATES,
                    (int(sku_id), int(sku_id), str(self._store_key), 15),
                ).fetchall()
                for sr in sim_rows:
                    cand_id = int(sr[0])
                    if cand_id not in seen_sids:
                        seen_sids.add(cand_id)
                        candidates.append((SkuId(cand_id), str(sr[1])))

                if len(candidates) < 15 and sku.concept_key:
                    prefix = sku.concept_key.split()[0]
                    if prefix:
                        prefix_rows = self._db.connection.execute(
                            SQL_SKU_CONCEPT_PREFIX_BY_STORE,
                            (str(self._store_key), prefix, prefix + "\uffff", 16),
                        ).fetchall()
                        for pr in prefix_rows:
                            cand_id = int(pr[0])
                            if cand_id not in seen_sids:
                                seen_sids.add(cand_id)
                                candidates.append((SkuId(cand_id), str(pr[1])))
                            if len(candidates) >= 15:
                                break

                if len(candidates) < 15:
                    fallback_rows = self._db.connection.execute(
                        SQL_SKU_SEARCH_BY_STORE,
                        (
                            str(self._store_key),
                            f"%{sku.concept_key.split()[0]}%",
                            f"%{sku.concept_key}%",
                            16,
                        ),
                    ).fetchall()
                    for fr in fallback_rows:
                        cand_id = int(fr[0])
                        if cand_id not in seen_sids:
                            seen_sids.add(cand_id)
                            candidates.append((SkuId(cand_id), str(fr[3])))
                        if len(candidates) >= 15:
                            break

                now = self._guards.clock.now()
                if candidates:
                    cand_verdicts = evaluate_skus_hard_rules(
                        self._db,
                        self.household_id,
                        [cid for cid, _ in candidates],
                        now,
                        persist_revocations=False,
                    )
                    candidates = [
                        (cid, cname)
                        for cid, cname in candidates
                        if cand_verdicts.get(cid, (AllergenVerdict.ASK, None))[0]
                        is AllergenVerdict.ALLOW
                    ]

                now_plus = format_utc(now + timedelta(seconds=1))
                offers = get_latest_offers_for_skus(
                    self._db,
                    [sku_id, *(cid for cid, _ in candidates[:5])],
                    as_of_iso=now_plus,
                )
                base_offer = offers.get(sku_id)
                base_minor = base_offer[1] if base_offer is not None else None

                for cand_sid, cand_name in candidates[:5]:
                    cand_offer = offers.get(cand_sid)
                    diff_money: Money | None = None
                    if (
                        base_minor is not None
                        and cand_offer is not None
                        and cand_offer[1] is not None
                    ):
                        diff_money = Money(cand_offer[1] - base_minor, cand_offer[2])
                    options.append(
                        SwapOptionView(
                            title=cand_name,
                            price_diff=diff_money,
                            why=Reason(
                                code="inventory.stand_in_applied",
                                params={"replacement": cand_name},
                            ),
                            is_dinner=False,
                        )
                    )
        return SwapPickerView(replacing=replacing, options=tuple(options[:5]))

    def build_cart_summary_view(self, *, cycle_id: str | None = None) -> CartSummaryView:
        now = self._guards.clock.now()
        on = now.astimezone(self._guards.timezone).date()
        cid = cycle_id or self._active_cycle(on)[0]
        latest = get_latest_cart_proposal(self._db, self.household_id, self._store_key, cid)
        settings = list_active_settings(self._db, self.household_id)
        raw_budget = settings.get("budget_target_minor")
        budget = (
            Money(int(str(raw_budget)), self._currency)
            if isinstance(raw_budget, (int, float))
            else None
        )
        raw_headroom = settings.get("budget_headroom_minor")
        headroom = (
            Money(int(str(raw_headroom)), self._currency)
            if isinstance(raw_headroom, (int, float))
            else None
        )
        total_minor = latest.total_minor if latest else 0
        lines_count = latest.item_count if latest else 0
        changes: tuple[CartChangeView, ...] = tuple(
            CartChangeView(
                label=ln.name_snapshot,
                change=f"{ln.quantity_milli / 1000:g}",
                why=ln.reason,
            )
            for ln in (latest.lines[:12] if latest else ())
        )
        updated_at = latest.created_at if latest else now

        # When no proposal exists yet for this cycle, fall back to the cached live cart
        # so the card reflects household-added items instead of showing 0 items / 0 kr.
        if latest is None:
            rec = load_poll_record(self._db, self.household_id, f"cart:{self._store_key}")
            if rec is not None and rec.detail_json:
                try:
                    detail = json.loads(rec.detail_json)
                except ValueError:
                    detail = None
                if isinstance(detail, dict):
                    raw_lines = detail.get("lines")
                    if isinstance(raw_lines, list) and raw_lines:
                        cached_changes: list[CartChangeView] = []
                        cached_total = 0
                        cached_count = 0
                        for raw_ln in raw_lines:
                            if not isinstance(raw_ln, dict):
                                continue
                            qty_raw = raw_ln.get("quantity_milli")
                            if not isinstance(qty_raw, int) or qty_raw <= 0:
                                continue
                            cached_count += 1
                            price_raw = raw_ln.get("unit_price_minor")
                            if isinstance(price_raw, int) and price_raw >= 0:
                                cached_total += line_total_minor(price_raw, qty_raw)
                            if len(cached_changes) < 12:
                                raw_sid = raw_ln.get("sku_id")
                                sku = (
                                    get_sku_by_id(self._db, SkuId(raw_sid))
                                    if isinstance(raw_sid, int)
                                    else None
                                )
                                label = (
                                    sku.name
                                    if sku is not None
                                    else str(raw_ln.get("name") or raw_ln.get("store_ref") or "")
                                )
                                cached_changes.append(
                                    CartChangeView(
                                        label=label,
                                        change=f"{qty_raw / 1000:g}",
                                        why=Reason(
                                            "cart_sync.human_edit_preserved",
                                            {"quantity": f"{qty_raw / 1000:g}"},
                                        ),
                                    )
                                )
                        total_minor = cached_total
                        lines_count = cached_count
                        changes = tuple(cached_changes)
                        if rec.last_ok_at is not None:
                            updated_at = rec.last_ok_at

        total = Money(total_minor, self._currency)
        # Strictly read-only: NEVER mutates shown_in_summary_at here (Spec 04 §5.1).
        unshown = list_unshown_lessons(self._db, self.household_id)
        lessons = tuple(
            AutoLessonView(lesson_id=str(les["lesson_id"]), summary=str(les["summary_text"]))
            for les in unshown[:5]
        )
        return CartSummaryView(
            total=total,
            budget=budget,
            headroom=headroom,
            lines_count=lines_count,
            changes=changes,
            auto_lessons=lessons,
            cycle_anchor_on=latest.cycle_anchor_on if latest else on,
            updated_at=updated_at,
        )
