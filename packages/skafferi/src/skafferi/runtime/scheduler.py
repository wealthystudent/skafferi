# SPDX-License-Identifier: Apache-2.0

"""Cycle-gated APScheduler jobs wired to ServiceContainer and poll_state (Spec 04 §5.6)."""

import asyncio
import json
import logging
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, timedelta
from typing import Literal

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from skafferi.clock import format_utc, parse_utc
from skafferi.config.home import is_file_decommissioned
from skafferi.identity.ids import SkuId
from skafferi.identity.reason import Reason
from skafferi.identity.taxonomy import Storage
from skafferi.meals.freshness import evenings_it_keeps
from skafferi.meals.models import MealSkuInfo, RecipeIngredient, RecipeRecord
from skafferi.notify.models import NotificationCategory
from skafferi.providers.errors import ProviderError
from skafferi.services.container import ServiceContainer
from skafferi.services.guards import ServiceError
from skafferi.services.ingestion import upsert_provider_purchase
from skafferi.services.stock_check import pick_slot_cutoff_from_cached
from skafferi.store.cart_repo import get_latest_applied_write_ledger, get_skus_by_ids
from skafferi.store.domain_repo import (
    StoredInboxItem,
    get_active_schedule_override,
    get_dinner_plan_with_recipe,
    list_active_settings,
    list_open_inbox_items,
)
from skafferi.store.ops import prune_expired_idempotency
from skafferi.store.poll_state import (
    is_provider_halted,
    load_poll_record,
    save_poll_state,
)
from skafferi.store.sql import (
    SQL_PURCHASE_EVENT_GET_BY_REF,
    SQL_PURCHASE_EVENT_LIST_OPEN,
    SQL_PURCHASE_LINE_COUNT_FOR_PURCHASE,
)
from skafferi.transport.errors import (
    AuthFailedError,
    BudgetExhaustedError,
    TransportError,
    WafChallengeError,
)
from skafferi.transport.polling import (
    PollingPhase,
    PollTaskState,
    advance_poll_backoff,
    advance_poll_success,
    compute_phase,
    is_task_due,
    parse_poll_detail_json,
)

_LOGGER = logging.getLogger(__name__)

JOB_NAMES: tuple[str, ...] = (
    "poll_tick",
    "deadline_guard",
    "reconcile",
    "daily",
    "enrich",
    "cookbook",
    "inbox_dispatch",
    "dinner_and_thaw",
    "ask_daily",
)


def is_installation_decommissioned(services: ServiceContainer) -> bool:
    """Check BOTH $SKAFFERI_HOME/DECOMMISSIONED and SQLite instance_state.state."""
    if is_file_decommissioned(services.home):
        return True
    try:
        return services.db.read_instance_state().state == "decommissioned"
    except Exception:
        return True


def _resolve_open_order_cutoff(services: ServiceContainer) -> datetime | None:
    now = services.clock.now()
    open_orders = services.cart.show_open_order()
    earliest: datetime | None = None
    for order in open_orders:
        raw_cut = order.get("cutoff_at")
        if isinstance(raw_cut, str) and raw_cut:
            try:
                parsed = parse_utc(raw_cut)
            except ValueError:
                continue
            if parsed > now and (earliest is None or parsed < earliest):
                earliest = parsed
    return earliest


def _resolve_next_cutoff(services: ServiceContainer) -> datetime | None:
    """Resolve the active order or cached selected/override-aligned slot cutoff timestamp."""
    open_cut = _resolve_open_order_cutoff(services)
    if open_cut is not None:
        return open_cut
    now = services.clock.now()
    on = now.astimezone(services.timezone).date()
    override = get_active_schedule_override(services.db, services.guards.household_id, on=on)
    slot_rec = load_poll_record(
        services.db, services.guards.household_id, f"slots:{services.config.provider.store}"
    )
    if slot_rec is not None:
        try:
            detail = json.loads(slot_rec.detail_json)
        except ValueError:
            detail = {}
        if isinstance(detail, dict):
            raw_slots = detail.get("slots")
            if isinstance(raw_slots, list):
                return pick_slot_cutoff_from_cached(
                    raw_slots,
                    now=now,
                    target_delivery_on=(
                        override.target_delivery_on if override is not None else None
                    ),
                )
            if override is None:
                raw_next = detail.get("next_cutoff_at")
                if isinstance(raw_next, str) and raw_next:
                    parsed = parse_utc(raw_next)
                    if parsed > now:
                        return parsed
    return None


def _category_for_inbox_item(level: str, kind: str) -> NotificationCategory:
    if level == "error":
        return NotificationCategory.ERROR
    mapping: dict[str, NotificationCategory] = {
        "question": NotificationCategory.QUESTION,
        "deadline": NotificationCategory.DEADLINE,
        "budget": NotificationCategory.BUDGET,
        "sold_out": NotificationCategory.SOLD_OUT,
        "dinner": NotificationCategory.DINNER,
        "thaw": NotificationCategory.THAW,
        "learned": NotificationCategory.LEARNED,
    }
    return mapping.get(kind.casefold(), NotificationCategory.CART)


def _format_inbox_notification(
    services: ServiceContainer, item: StoredInboxItem
) -> tuple[str, str]:
    """Render a human-readable localized (title, body) pair for a stored inbox item."""
    loc = services.locale
    kind_low = item.kind.casefold()
    code = (item.error_code or "").strip()

    if kind_low == "sold_out":
        title = loc.card_label("notify_sold_out_title")
    elif kind_low == "budget":
        title = loc.card_label("notify_budget_title")
    elif kind_low == "deadline":
        title = loc.card_label("notify_deadline_1h_title")
    elif kind_low == "dinner":
        title = loc.card_label("notify_dinner_title")
    elif kind_low == "thaw":
        title = loc.card_label("notify_thaw_title")
    elif kind_low == "question":
        title = loc.card_label("notify_question_title")
    elif kind_low in ("blocked_auth", "transport_halt", "transport_halt_urgent"):
        title = loc.card_label("notify_auth_title")
    elif item.level == "error":
        title = loc.card_label("notify_inbox_error_title")
    else:
        title = loc.card_label("notify_inbox_info_title")

    if code.startswith("cart_sync.sku_sold_out:"):
        item_name = code.split(":", 1)[1].strip() or item.item_id
        return title, loc.render_reason(Reason("cart_sync.sku_sold_out", {"item": item_name}))

    if code:
        # Map known reason codes (e.g. cart_sync.auth_required) to localized copy.
        code_aliases = {
            "transport.auth_failed": "cart_sync.auth_required",
            "provider.auth_failed": "cart_sync.auth_required",
            "cart_sync.blocked_auth": "cart_sync.auth_required",
            "cart_sync.blocked_allergen": "cart_sync.allergen_blocked",
            "cart_sync.partial_failure": "cart_sync.partial_write_failure",
        }
        mapped = code_aliases.get(code, code)
        try:
            return title, loc.render_reason(Reason(mapped))
        except (KeyError, ValueError):
            pass

    return title, code.replace("_", " ").replace(".", ": ") or title


def _run_daily_backup(services: ServiceContainer, *, on: date, keep_days: int = 14) -> str | None:
    """Write one WAL-safe daily SQLite backup and retain the latest `keep_days` copies."""
    if services.db.mode != "rw":
        return None
    backups_dir = services.home.backups_dir
    backups_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    dest = backups_dir / f"daily-{on.isoformat()}.db"
    if not dest.exists():
        services.db.backup_to(dest)
    existing = sorted(backups_dir.glob("daily-*.db"))
    if len(existing) > keep_days:
        for old in existing[:-keep_days]:
            old.unlink(missing_ok=True)
    return str(dest)


def _find_tomorrow_thaw_item(services: ServiceContainer, *, tomorrow: date) -> str | None:
    """Return the frozen main ingredient name for tomorrow's planned dinner, if any."""
    joined = get_dinner_plan_with_recipe(services.db, services.guards.household_id, tomorrow)
    if joined is None:
        return None
    entry, rec = joined
    if entry.recipe_id is None or entry.status in ("skipped", "dropped", "cooked") or rec is None:
        return None
    ings: list[RecipeIngredient] = []
    sids: list[SkuId] = []
    for raw_ing in rec.ingredients:
        raw_sid = raw_ing.get("sku_id")
        if not isinstance(raw_sid, int):
            continue
        sid = SkuId(raw_sid)
        sids.append(sid)
        raw_pq = raw_ing.get("portion_quantity_milli")
        pq = raw_pq if isinstance(raw_pq, int) and raw_pq > 0 else 250
        ings.append(
            RecipeIngredient(
                sku_id=sid,
                name=str(raw_ing.get("name") or f"sku:{raw_sid}"),
                portion_quantity_milli=pq,
                is_basic=bool(raw_ing.get("is_basic", False)),
            )
        )
    if not sids:
        return None
    skus_batch = get_skus_by_ids(services.db, sids)
    meal_skus = {
        sid: MealSkuInfo(
            sku_id=st.sku_id,
            name=st.name,
            concept_key=st.concept_key,
            dept=st.dept,
            storage=st.storage,
            quantity=st.quantity,
            store_category_key=st.store_category_key,
        )
        for sid, st in skus_batch.items()
    }
    recipe_model = RecipeRecord(
        recipe_id=rec.recipe_id,
        title=rec.title,
        source=rec.source,
        default_portions=rec.default_portions or 4.0,
        prep_minutes=rec.prep_minutes,
        ingredients=tuple(ings),
    )
    _keeps, main_sku = evenings_it_keeps(recipe_model, meal_skus)
    if main_sku is not None and main_sku.storage is Storage.FROZEN:
        return main_sku.name
    return None


async def _run_poll_tick(services: ServiceContainer, *, dry_run: bool) -> dict[str, object]:
    now = services.clock.now()
    on = now.astimezone(services.timezone).date()
    store_key = services.config.provider.store
    hh_id = services.guards.household_id
    halted, _backoff_until = is_provider_halted(
        services.db, household_id=hh_id, store_key=store_key, now=now
    )
    open_orders = services.cart.show_open_order()
    has_placed = bool(open_orders)
    order_cutoff = _resolve_open_order_cutoff(services)
    next_cutoff = _resolve_next_cutoff(services)
    dinners_info = services.meals.show_dinners(cycle_anchor_on=on, days=7)
    dinners_list = dinners_info.get("dinners")
    has_dinners = isinstance(dinners_list, list) and len(dinners_list) > 0
    cart_rec = load_poll_record(services.db, hh_id, f"cart:{store_key}")
    cart_non_empty = False
    if cart_rec is not None:
        try:
            cdetail = json.loads(cart_rec.detail_json)
            cart_non_empty = (
                isinstance(cdetail, dict) and int(str(cdetail.get("line_count", 0))) > 0
            )
        except ValueError:
            cart_non_empty = False

    override_now = get_active_schedule_override(services.db, hh_id, on=on)
    override_active_planning = override_now is not None and not override_now.is_automation_deferred(
        on
    )
    phase: PollingPhase = compute_phase(
        now=now,
        tz=services.timezone,
        auth_or_waf_halted=halted,
        has_placed_order=has_placed,
        order_cutoff_at=order_cutoff,
        next_cutoff_at=next_cutoff,
        cycle_open=(
            has_dinners
            or cart_non_empty
            or has_placed
            or next_cutoff is not None
            or override_active_planning
        ),
        cart_non_empty=cart_non_empty,
        active_hours=services.config.polling.active_hours,
    )
    ran: list[str] = []
    skipped: list[str] = []
    errors: dict[str, str] = {}

    # 1. Calendar task (separate from provider halt).
    cal_key = f"calendar:{hh_id}"
    cal_rec = load_poll_record(services.db, hh_id, cal_key)
    cal_state = (
        parse_poll_detail_json(cal_rec.detail_json, error_code=cal_rec.error_code)
        if cal_rec is not None
        else None
    )
    if is_task_due(
        cal_state,
        phase=phase if not halted else PollingPhase.PLANNING_OPEN,
        task="calendar",
        now=now,
        calendar_minutes=services.config.polling.calendar_minutes,
    ):
        if dry_run:
            skipped.append("calendar:dry_run")
        else:
            try:
                summary = await services.presence.sync_calendar(actor="scheduler")
                if summary.error_code is not None:
                    next_state = advance_poll_backoff(
                        cal_state,
                        phase=phase if not halted else PollingPhase.PLANNING_OPEN,
                        now=now,
                    )
                    save_poll_state(
                        services.db,
                        household_id=hh_id,
                        task_key=cal_key,
                        ok=False,
                        now=now,
                        state=next_state,
                        error_code=summary.error_code,
                    )
                    errors["calendar"] = summary.error_code
                else:
                    next_state = advance_poll_success(
                        cal_state,
                        phase=phase if not halted else PollingPhase.PLANNING_OPEN,
                        task="calendar",
                        now=now,
                        changed=summary.upserted_count > 0 or summary.tombstoned_count > 0,
                        calendar_minutes=services.config.polling.calendar_minutes,
                    )
                    save_poll_state(
                        services.db,
                        household_id=hh_id,
                        task_key=cal_key,
                        ok=True,
                        now=now,
                        state=next_state,
                    )
                    ran.append("calendar")
            except Exception as exc:
                errors["calendar"] = str(exc)
    else:
        skipped.append("calendar:not_due")

    if halted:
        return {
            "job": "poll_tick",
            "phase": phase.value,
            "halted": True,
            "ran": ran,
            "skipped": skipped,
            "errors": errors,
        }

    # 2. Store cart/orders/slots/catalogue tasks when provider is configured.
    provider = services.provider
    if provider is not None:
        store_tasks: tuple[Literal["cart", "orders", "slots", "catalogue"], ...] = (
            "cart",
            "orders",
            "slots",
            "catalogue",
        )
        for task in store_tasks:
            t_key = f"{task}:{store_key}"
            rec = load_poll_record(services.db, hh_id, t_key)
            prev_state = (
                parse_poll_detail_json(rec.detail_json, error_code=rec.error_code)
                if rec is not None
                else None
            )
            if not is_task_due(
                prev_state,
                phase=phase,
                task=task,
                now=now,
                cart_minutes=services.config.polling.cart_minutes,
                orders_minutes=services.config.polling.orders_minutes,
                catalogue_hours=services.config.polling.catalogue_hours,
            ):
                skipped.append(f"{task}:not_due")
                continue
            if dry_run:
                skipped.append(f"{task}:dry_run")
                continue
            try:
                changed = False
                extra_meta: dict[str, object] | None = None
                if task == "cart" and provider.cart is not None:
                    cart_res = await services.cart.check_cart(use_live=True)
                    if cart_res.get("source") != "live":
                        errors[task] = "cart_read_failed"
                        backoff_state = advance_poll_backoff(prev_state, phase=phase, now=now)
                        save_poll_state(
                            services.db,
                            household_id=hh_id,
                            task_key=t_key,
                            ok=False,
                            now=now,
                            state=backoff_state,
                            error_code="transport.transient",
                        )
                        continue
                    raw_lines = cart_res.get("lines")
                    lines_list: Sequence[Mapping[str, object]] = (
                        [ln for ln in raw_lines if isinstance(ln, Mapping)]
                        if isinstance(raw_lines, list)
                        else ()
                    )
                    new_sha = str(cart_res.get("cart_sha256") or "")
                    prev_sha = (
                        str(prev_state.extra.get("cart_sha256") or "")
                        if prev_state is not None
                        else ""
                    )
                    changed = new_sha != prev_sha
                    extra_meta = {
                        "fetched_at": format_utc(now),
                        "cart_sha256": new_sha,
                        "currency": str(
                            cart_res.get("currency") or services.config.household.currency
                        ),
                        "delivery_fee_minor": cart_res.get("delivery_fee_minor"),
                        "line_count": len(lines_list),
                        "lines": [dict(ln) for ln in lines_list],
                    }
                    # Evaluate debounced live budget watch when a live cart was read.
                    if services.db.mode == "rw":
                        raw_fee = cart_res.get("delivery_fee_minor")
                        fee_int = raw_fee if isinstance(raw_fee, int) else None
                        bw = services.cart.evaluate_live_budget_watch(
                            live_lines=lines_list,
                            delivery_fee_minor=fee_int,
                            now=now,
                        )
                        if bw.should_notify and bw.reason is not None:
                            await services.notify_gate.emit_and_dispatch(
                                item_id=f"budget:{on.isoformat()}:{bw.state}",
                                fingerprint=f"budget:{on.isoformat()}:{bw.state}:{new_sha[:12]}",
                                level="warning" if bw.state == "trim" else "info",
                                kind="budget",
                                category=NotificationCategory.BUDGET,
                                title=services.locale.card_label("notify_budget_title"),
                                body=services.locale.render_reason(bw.reason),
                                now=now,
                                urgency="normal",
                                next_cutoff_at=next_cutoff,
                            )
                elif task == "orders" and provider.history is not None:
                    orders = await provider.history.list_purchases(since=on - timedelta(days=14))
                    settings = list_active_settings(services.db, hh_id)
                    raw_thresh = settings.get("main_shop_threshold_minor")
                    threshold_minor = (
                        int(raw_thresh) if isinstance(raw_thresh, (int, float)) else None
                    )
                    seen_refs: set[str] = set()
                    any_changed = False
                    for order in orders:
                        seen_refs.add(order.external_ref)
                        if services.db.mode != "rw":
                            continue
                        existing = services.db.connection.execute(
                            SQL_PURCHASE_EVENT_GET_BY_REF,
                            (str(hh_id), str(store_key), order.external_ref),
                        ).fetchone()
                        needs_detail = existing is None
                        if existing is not None:
                            pid = int(existing[0])
                            cnt_row = services.db.connection.execute(
                                SQL_PURCHASE_LINE_COUNT_FOR_PURCHASE, (pid,)
                            ).fetchone()
                            line_count = int(cnt_row[0]) if cnt_row is not None else 0
                            existing_status = str(existing[6])
                            if line_count == 0 or existing_status not in ("settled", "cancelled"):
                                needs_detail = True
                        detail = None
                        if needs_detail:
                            detail = await provider.history.get_purchase(order.external_ref)
                        _pid, row_changed = upsert_provider_purchase(
                            services.db,
                            household_id=hh_id,
                            store_key=store_key,
                            summary=order,
                            detail=detail,
                            provider=provider,
                            on=on,
                            now=now,
                            main_shop_threshold_minor=threshold_minor,
                        )
                        if row_changed:
                            any_changed = True
                    # Refresh any open DB orders that fell outside the 14-day summary window.
                    if services.db.mode == "rw":
                        open_db_rows = services.db.connection.execute(
                            SQL_PURCHASE_EVENT_LIST_OPEN, (str(hh_id), str(store_key))
                        ).fetchall()
                        for r in open_db_rows:
                            ext_ref = str(r[1])
                            if ext_ref in seen_refs:
                                continue
                            detail = await provider.history.get_purchase(ext_ref)
                            if detail is not None:
                                _pid, row_changed = upsert_provider_purchase(
                                    services.db,
                                    household_id=hh_id,
                                    store_key=store_key,
                                    summary=None,
                                    detail=detail,
                                    provider=provider,
                                    on=on,
                                    now=now,
                                    main_shop_threshold_minor=threshold_minor,
                                )
                                if row_changed:
                                    any_changed = True
                    changed = any_changed
                elif task == "catalogue" and provider.catalog is not None:
                    cat_res = await services.cart.refresh_catalogue(max_skus=20)
                    changed = bool(cat_res.get("changed"))
                    extra_meta = {
                        "refreshed": cat_res.get("refreshed", 0),
                    }
                    sold_out_active = cat_res.get("sold_out_active")
                    if isinstance(sold_out_active, list) and services.db.mode == "rw":
                        for entry in sold_out_active:
                            if not isinstance(entry, dict):
                                continue
                            sid_val = entry.get("sku_id")
                            name_val = str(entry.get("name") or entry.get("store_ref") or "item")
                            await services.notify_gate.emit_and_dispatch(
                                item_id=f"sold_out:{on.isoformat()}:{sid_val}",
                                fingerprint=f"sold_out:{on.isoformat()}:{sid_val}",
                                level="warning",
                                kind="sold_out",
                                category=NotificationCategory.SOLD_OUT,
                                title=services.locale.card_label("notify_sold_out_title"),
                                body=services.locale.render_reason(
                                    Reason("cart_sync.sku_sold_out", {"item": name_val})
                                ),
                                now=now,
                                error_code=f"cart_sync.sku_sold_out:{name_val}",
                                urgency="normal",
                                next_cutoff_at=next_cutoff,
                            )
                    if cat_res.get("budget_exhausted"):
                        errors[task] = "transport.budget_exhausted"
                        backoff_state = advance_poll_backoff(prev_state, phase=phase, now=now)
                        save_poll_state(
                            services.db,
                            household_id=hh_id,
                            task_key=t_key,
                            ok=False,
                            now=now,
                            state=backoff_state,
                            error_code="transport.budget_exhausted",
                        )
                        break
                elif task == "slots" and provider.slots is not None:
                    picker = await provider.slots.list_slots()
                    changed = len(picker.slots) > 0
                    override = get_active_schedule_override(services.db, hh_id, on=on)
                    selected = next((s for s in picker.slots if s.is_selected), None)
                    cached_slots = [
                        {
                            "slot_ref": s.slot_ref,
                            "delivery_date": s.starts_at.astimezone(services.timezone)
                            .date()
                            .isoformat(),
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
                        for s in picker.slots
                    ]
                    chosen_slot = (
                        selected
                        if (
                            selected is not None
                            and selected.cutoff_at > now
                            and (
                                override is None
                                or selected.starts_at.astimezone(services.timezone).date()
                                == override.target_delivery_on
                            )
                        )
                        else None
                    )
                    if chosen_slot is None:
                        available = [
                            s
                            for s in picker.slots
                            if not s.is_full and not s.is_unavailable and s.cutoff_at > now
                        ]
                        if override is not None:
                            available = [
                                s
                                for s in available
                                if s.starts_at.astimezone(services.timezone).date()
                                == override.target_delivery_on
                            ]
                        if available:
                            cheapest = [s for s in available if s.is_cheapest]
                            chosen_slot = cheapest[0] if cheapest else available[0]
                    extra_meta = {
                        "slots": cached_slots,
                        "next_cutoff_at": (
                            format_utc(chosen_slot.cutoff_at) if chosen_slot is not None else None
                        ),
                    }
                else:
                    skipped.append(f"{task}:unsupported")
                    continue
                next_state = advance_poll_success(
                    prev_state,
                    phase=phase,
                    task=task,
                    now=now,
                    changed=changed,
                    cart_minutes=services.config.polling.cart_minutes,
                    orders_minutes=services.config.polling.orders_minutes,
                    catalogue_hours=services.config.polling.catalogue_hours,
                    extra=extra_meta,
                )
                save_poll_state(
                    services.db,
                    household_id=hh_id,
                    task_key=t_key,
                    ok=True,
                    now=now,
                    state=next_state,
                )
                ran.append(task)
            except (AuthFailedError, WafChallengeError, BudgetExhaustedError) as exc:
                errors[task] = str(exc)
                break
            except TransportError as exc:
                errors[task] = str(exc)
                backoff_state = advance_poll_backoff(prev_state, phase=phase, now=now)
                save_poll_state(
                    services.db,
                    household_id=hh_id,
                    task_key=t_key,
                    ok=False,
                    now=now,
                    state=backoff_state,
                    error_code="transport.transient",
                )

    return {
        "job": "poll_tick",
        "phase": phase.value,
        "halted": False,
        "ran": ran,
        "skipped": skipped,
        "errors": errors,
    }


async def run_job_once(
    services: ServiceContainer,
    job_name: str,
    *,
    dry_run: bool = False,
) -> dict[str, object]:
    """Execute one named scheduler job synchronously under guards."""
    if job_name not in JOB_NAMES:
        raise ValueError(f"Unknown job: {job_name}. Expected one of: {', '.join(JOB_NAMES)}")

    if is_installation_decommissioned(services):
        return {"job": job_name, "skipped": True, "reason": "decommissioned"}

    now = services.clock.now()
    on = now.astimezone(services.timezone).date()
    hh_id = services.guards.household_id

    if job_name == "poll_tick":
        return await _run_poll_tick(services, dry_run=dry_run)

    if job_name == "deadline_guard":
        plan_rec = load_poll_record(services.db, hh_id, "plan_owed")
        sync_rec = load_poll_record(services.db, hh_id, "sync_owed")
        plan_owed = plan_rec is not None and not plan_rec.ok
        sync_owed = sync_rec is not None and not sync_rec.ok
        override = get_active_schedule_override(services.db, hh_id, on=on)
        is_deferred = override is not None and override.is_automation_deferred(on)
        has_open_order = bool(services.cart.show_open_order())
        open_order_cutoff = _resolve_open_order_cutoff(services)
        next_cutoff = _resolve_next_cutoff(services)
        within_one_hour = next_cutoff is not None and timedelta(0) < (
            next_cutoff - now
        ) <= timedelta(hours=1)
        within_fallback_window = next_cutoff is not None and timedelta(0) < (
            next_cutoff - now
        ) <= timedelta(hours=4)
        open_order_within_1h = open_order_cutoff is not None and timedelta(0) < (
            open_order_cutoff - now
        ) <= timedelta(hours=1)

        cycle_anchor = override.target_delivery_on if override is not None else on
        cycle_id = cycle_anchor.isoformat()
        limits = services.guards.snapshot_limits(now=now)

        # Auto-derive owed plan/sync within 4h of cutoff only when NO open order exists.
        if (
            within_fallback_window
            and not is_deferred
            and not has_open_order
            and limits.enabled
            and limits.max_cart_amount is not None
        ):
            dinners_info = services.meals.show_dinners(cycle_anchor_on=cycle_anchor, days=7)
            dinners_list = dinners_info.get("dinners")
            has_dinners = isinstance(dinners_list, list) and len(dinners_list) > 0
            if not has_dinners:
                plan_owed = True
            has_write = (
                get_latest_applied_write_ledger(
                    services.db, hh_id, services.config.provider.store, cycle_id
                )
                is not None
            )
            cart_rec = load_poll_record(
                services.db, hh_id, f"cart:{services.config.provider.store}"
            )
            cart_non_empty = False
            if cart_rec is not None:
                try:
                    cdetail = json.loads(cart_rec.detail_json)
                    cart_non_empty = (
                        isinstance(cdetail, dict) and int(str(cdetail.get("line_count", 0))) > 0
                    )
                except ValueError:
                    cart_non_empty = False
            if not has_write and not cart_non_empty:
                sync_owed = True

        if not plan_owed and not sync_owed and not within_one_hour:
            return {"job": "deadline_guard", "acted": False, "reason": "nothing_owed"}
        if is_deferred and override is not None:
            if open_order_within_1h and not dry_run:
                cutoff_str = (
                    services.locale.format_local_time(open_order_cutoff, services.timezone)
                    if open_order_cutoff is not None
                    else ""
                )
                await services.notify_gate.emit_and_dispatch(
                    item_id=f"deadline_1h:{on.isoformat()}",
                    fingerprint=(
                        f"deadline_1h:{open_order_cutoff.isoformat() if open_order_cutoff else on}"
                    ),
                    level="warning",
                    kind="deadline",
                    category=NotificationCategory.DEADLINE,
                    title=services.locale.card_label("notify_deadline_1h_title"),
                    body=services.locale.card_label("notify_deadline_1h_body", time=cutoff_str),
                    now=now,
                    urgency="time_sensitive",
                    next_cutoff_at=open_order_cutoff,
                )
                return {
                    "job": "deadline_guard",
                    "acted": True,
                    "reason": "open_order_reminder_only_deferred",
                    "fallback": None,
                    "proposal_id": None,
                    "sync": None,
                    "slot": None,
                }
            return {
                "job": "deadline_guard",
                "acted": False,
                "reason": "deferred_by_schedule_override",
                "target_delivery_on": override.target_delivery_on.isoformat(),
                "hold_automation_until": (
                    override.hold_automation_until.isoformat()
                    if override.hold_automation_until is not None
                    else None
                ),
            }
        if dry_run:
            return {
                "job": "deadline_guard",
                "acted": False,
                "reason": "dry_run",
                "plan_owed": plan_owed,
                "sync_owed": sync_owed,
                "within_one_hour": within_one_hour,
            }

        fallback_res: dict[str, object] | None = None
        prop_id: int | None = None
        sync_res: dict[str, object] | None = None
        slot_res: dict[str, object] | None = None
        eff_horizon = (
            override.horizon_days
            if override is not None and override.horizon_days is not None
            else 7
        )

        if plan_owed and not has_open_order:
            try:
                fallback_res = await services.meals.run_deterministic_fallback_plan(
                    cycle_anchor_on=cycle_anchor, horizon_days=eff_horizon, actor="scheduler"
                )
                save_poll_state(
                    services.db,
                    household_id=hh_id,
                    task_key="plan_owed",
                    ok=True,
                    now=now,
                    state=PollTaskState(phase=PollingPhase.DEADLINE_APPROACHING),
                )
            except (ServiceError, ProviderError, TransportError) as exc:
                _LOGGER.warning("Fallback dinner plan failed: %s", exc)
        if (plan_owed or sync_owed) and not has_open_order:
            try:
                prop_res = await services.cart.build_proposal(
                    cycle_anchor_on=cycle_anchor,
                    horizon_days=eff_horizon,
                    dry_run=False,
                    actor="scheduler",
                )
                raw_pid = prop_res.get("proposal_id")
                sync_applied = False
                if isinstance(raw_pid, int):
                    prop_id = raw_pid
                    if services.provider is not None and services.provider.cart is not None:
                        sync_res = await services.cart.sync_proposal(
                            proposal_id=prop_id,
                            authority="automated",
                            dry_run=False,
                            actor="scheduler",
                        )
                        sync_applied = sync_res.get("status") == "applied"
                    else:
                        sync_applied = True
                if sync_applied:
                    if sync_owed:
                        save_poll_state(
                            services.db,
                            household_id=hh_id,
                            task_key="sync_owed",
                            ok=True,
                            now=now,
                            state=PollTaskState(phase=PollingPhase.DEADLINE_APPROACHING),
                        )
                    await services.notify_gate.emit_and_dispatch(
                        item_id=f"deadline_fallback:{on.isoformat()}",
                        fingerprint=f"deadline_fallback:{on.isoformat()}:{prop_id}",
                        level="warning",
                        kind="deadline",
                        category=NotificationCategory.DEADLINE,
                        title=services.locale.card_label("notify_fallback_title"),
                        body=services.locale.card_label("notify_fallback_body"),
                        now=now,
                        urgency="time_sensitive",
                        next_cutoff_at=next_cutoff,
                    )
            except (ServiceError, ProviderError, TransportError) as exc:
                _LOGGER.warning("Fallback cart build/sync failed: %s", exc)

        if within_one_hour:
            if services.provider is not None and services.provider.slots is not None:
                slot_res = await services.cart.reserve_slot(
                    authority="automated", actor="scheduler"
                )
            cutoff_str = (
                services.locale.format_local_time(next_cutoff, services.timezone)
                if next_cutoff is not None
                else ""
            )
            await services.notify_gate.emit_and_dispatch(
                item_id=f"deadline_1h:{on.isoformat()}",
                fingerprint=f"deadline_1h:{next_cutoff.isoformat() if next_cutoff else on}",
                level="warning",
                kind="deadline",
                category=NotificationCategory.DEADLINE,
                title=services.locale.card_label("notify_deadline_1h_title"),
                body=services.locale.card_label("notify_deadline_1h_body", time=cutoff_str),
                now=now,
                urgency="time_sensitive",
                next_cutoff_at=next_cutoff,
            )

        return {
            "job": "deadline_guard",
            "acted": True,
            "fallback": fallback_res,
            "proposal_id": prop_id,
            "sync": sync_res,
            "slot": slot_res,
        }

    if job_name == "reconcile":
        if dry_run:
            return {"job": "reconcile", "dry_run": True, "settled": []}
        settled = await services.retro.settle_due_deliveries()
        return {"job": "reconcile", "settled": settled}

    if job_name == "daily":
        pruned = 0
        reestimate_res: dict[str, object] | None = None
        backup_path: str | None = None
        if not dry_run:
            pruned = prune_expired_idempotency(services.db, now=now, retention_days=7)
            await services.presence.sync_calendar(actor="scheduler")
            reestimate_res = await services.retro.run_daily_reestimation()
            backup_path = _run_daily_backup(services, on=on)
        return {
            "job": "daily",
            "dry_run": dry_run,
            "pruned_idempotency": pruned,
            "reestimation": reestimate_res,
            "backup_path": backup_path,
        }

    if job_name == "enrich":
        if not services.config.enrichers.kassal.enabled or services.enricher is None:
            return {"job": "enrich", "skipped": True, "reason": "kassal_not_configured"}
        if dry_run:
            return {"job": "enrich", "dry_run": True, "skipped": False}
        res = await services.inventory.run_enrichment(actor="scheduler")
        return {"job": "enrich", "result": res}

    if job_name == "cookbook":
        if dry_run:
            return {"job": "cookbook", "dry_run": True}
        res = await services.meals.sync_dinner_pages(cycle_anchor_on=on, actor="scheduler")
        return {"job": "cookbook", "result": res}

    if job_name == "inbox_dispatch":
        pending_items = list_open_inbox_items(services.db, hh_id)
        if dry_run:
            return {
                "job": "inbox_dispatch",
                "dry_run": True,
                "pending": len(pending_items),
            }
        next_cutoff = _resolve_next_cutoff(services)
        dispatched = 0
        for item in pending_items:
            cat = _category_for_inbox_item(item.level, item.kind)
            title, body = _format_inbox_notification(services, item)
            outcome = await services.notify_gate.dispatch_inbox_item(
                item,
                category=cat,
                title=title,
                body=body,
                now=now,
                urgency="time_sensitive" if item.level == "error" else "normal",
                next_cutoff_at=next_cutoff,
            )
            if outcome.pushed:
                dispatched += 1
        return {"job": "inbox_dispatch", "dispatched": dispatched, "pending": len(pending_items)}

    if job_name == "dinner_and_thaw":
        yesterday = on - timedelta(days=1)
        if not dry_run:
            await services.meals.record_cooking_event(plan_date=yesterday, actor="scheduler")
        tonight = services.meals.show_dinners(cycle_anchor_on=on, days=1)
        dinners = tonight.get("dinners")
        notified = False
        if isinstance(dinners, list) and dinners and not dry_run:
            first = dinners[0]
            if isinstance(first, dict) and first.get("title"):
                title = str(first["title"])
                outcome = await services.notify_gate.emit_and_dispatch(
                    item_id=f"dinner:{on.isoformat()}",
                    fingerprint=f"dinner:{on.isoformat()}:{title}",
                    level="info",
                    kind="dinner",
                    category=NotificationCategory.DINNER,
                    title=services.locale.card_label("notify_dinner_title"),
                    body=title,
                    now=now,
                    urgency="normal",
                )
                notified = outcome.pushed
        thaw_notified = False
        tomorrow = on + timedelta(days=1)
        thaw_ingredient = _find_tomorrow_thaw_item(services, tomorrow=tomorrow)
        if thaw_ingredient is not None and not dry_run:
            thaw_outcome = await services.notify_gate.emit_and_dispatch(
                item_id=f"thaw:{tomorrow.isoformat()}",
                fingerprint=f"thaw:{tomorrow.isoformat()}:{thaw_ingredient}",
                level="info",
                kind="thaw",
                category=NotificationCategory.THAW,
                title=services.locale.card_label("notify_thaw_title"),
                body=services.locale.render_reason(
                    Reason("meals.thaw_main_ingredient", {"ingredient": thaw_ingredient})
                ),
                now=now,
                urgency="normal",
            )
            thaw_notified = thaw_outcome.pushed
        return {
            "job": "dinner_and_thaw",
            "notified": notified,
            "thaw_notified": thaw_notified,
            "thaw_ingredient": thaw_ingredient,
        }

    # ask_daily
    sit = services.inventory.get_situation()
    questions = sit.get("open_questions")
    high_ev = [
        q
        for q in (questions if isinstance(questions, list) else [])
        if isinstance(q, dict) and int(str(q.get("expected_value_minor", 0))) >= 2500
    ]
    pushed_qid: int | None = None
    if high_ev and not dry_run:
        top = high_ev[0]
        qid = int(str(top.get("question_id", 0)))
        qtext = str(top.get("question_text", ""))
        outcome = await services.notify_gate.emit_and_dispatch(
            item_id=f"question:{qid}",
            fingerprint=f"question:{qid}:{on.isoformat()}",
            level="info",
            kind="question",
            category=NotificationCategory.QUESTION,
            title=str(top.get("subject") or "question"),
            body=qtext,
            now=now,
            urgency="normal",
            next_cutoff_at=_resolve_next_cutoff(services),
        )
        if outcome.pushed:
            pushed_qid = qid
    return {
        "job": "ask_daily",
        "eligible_questions": len(high_ev),
        "pushed_question_id": pushed_qid,
    }


def build_scheduler(
    services: ServiceContainer,
    *,
    on_decommissioned: Callable[[], None] | None = None,
    in_flight_jobs: set[asyncio.Task[object]] | None = None,
) -> AsyncIOScheduler:
    """Create APScheduler AsyncIOScheduler in household timezone with all Spec 04 §5.6 jobs."""
    scheduler = AsyncIOScheduler(timezone=services.timezone)

    def _wrap(name: str) -> Callable[[], object]:
        async def _runner() -> None:
            if is_installation_decommissioned(services):
                _LOGGER.warning("Installation decommissioned; stopping scheduler")
                if on_decommissioned is not None:
                    on_decommissioned()
                if scheduler.running:
                    scheduler.shutdown(wait=False)
                return
            job_task: asyncio.Task[object] = asyncio.create_task(run_job_once(services, name))
            if in_flight_jobs is not None:
                in_flight_jobs.add(job_task)
                job_task.add_done_callback(in_flight_jobs.discard)
            try:
                await asyncio.shield(job_task)
            except Exception:
                _LOGGER.exception("Scheduled job %s failed", name)

        return _runner

    defaults = {"coalesce": True, "max_instances": 1}
    scheduler.add_job(_wrap("poll_tick"), IntervalTrigger(minutes=10), id="poll_tick", **defaults)
    scheduler.add_job(
        _wrap("deadline_guard"), IntervalTrigger(minutes=15), id="deadline_guard", **defaults
    )
    scheduler.add_job(
        _wrap("reconcile"),
        CronTrigger(hour=20, minute=0, timezone=services.timezone),
        id="reconcile",
        **defaults,
    )
    scheduler.add_job(
        _wrap("daily"),
        CronTrigger(hour=6, minute=0, timezone=services.timezone),
        id="daily",
        **defaults,
    )
    if services.config.enrichers.kassal.enabled and services.enricher is not None:
        scheduler.add_job(
            _wrap("enrich"),
            CronTrigger(hour=3, minute=30, timezone=services.timezone),
            id="enrich",
            **defaults,
        )
    scheduler.add_job(_wrap("cookbook"), IntervalTrigger(minutes=15), id="cookbook", **defaults)
    scheduler.add_job(
        _wrap("inbox_dispatch"), IntervalTrigger(minutes=10), id="inbox_dispatch", **defaults
    )
    scheduler.add_job(
        _wrap("dinner_and_thaw"),
        CronTrigger(hour="16,20", minute=0, timezone=services.timezone),
        id="dinner_and_thaw",
        **defaults,
    )
    scheduler.add_job(
        _wrap("ask_daily"),
        CronTrigger(hour=16, minute=30, timezone=services.timezone),
        id="ask_daily",
        **defaults,
    )
    return scheduler
