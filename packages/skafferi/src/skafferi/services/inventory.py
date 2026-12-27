# SPDX-License-Identifier: Apache-2.0

"""InventoryService: situation, rules, policies, safety boundaries, inbox, receipts, enrichment."""

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Final, Literal, cast

from skafferi.clock import format_utc, parse_utc
from skafferi.config.model import CalendarConfig, load_household_toml
from skafferi.identity.allergens import (
    AllergenLevel,
    AllergenVerdict,
    Eu14Allergen,
    TrustBasis,
    TrustScope,
    fold_text,
)
from skafferi.identity.cart_contract import PrincipalAuthority
from skafferi.identity.household import Provenance
from skafferi.identity.ids import HouseholdId, SkuId, StoreKey
from skafferi.identity.money import Money
from skafferi.inventory import (
    InventorySku,
    ResidualAction,
    StockStatus,
    apply_stock_report,
)
from skafferi.presence import PresenceCalendar
from skafferi.presence.calendar import TimeWindow
from skafferi.providers.context import ProviderHandle
from skafferi.providers.models import ProviderPurchaseDetail
from skafferi.services.cycles import (
    is_window_skipped,
    load_presence_calendar,
    resolve_cycle_window,
)
from skafferi.services.guards import ServiceError, ServiceGuards
from skafferi.services.ingestion import (
    EnrichmentBatchSummary,
    ingest_receipt_detail,
    run_enrichment_batch,
)
from skafferi.services.stock_check import (
    SIGNAL_PANTRY_PROVENANCE,
    SIGNAL_PHOTO_SESSION,
    SIGNAL_STOCK_CHECK_COMPLETED,
    SIGNAL_USE_SOON,
    StorageFilter,
    build_pantry_context,
    load_pantry_provenance,
    load_stock_check_signals,
)
from skafferi.store.cart_repo import (
    StoredSku,
    evaluate_skus_hard_rules,
    get_sku_by_id,
    get_skus_by_concepts,
    get_skus_by_ids,
    get_strong_item_ids_for_skus,
)
from skafferi.store.db import Database
from skafferi.store.domain_repo import (
    ORDER_SCHEDULE_OVERRIDE_KEY,
    StoredHouseholdRule,
    StoredScheduleOverride,
    answer_question_row,
    claim_inbox_thread,
    close_household_member,
    close_household_rule,
    close_household_setting,
    close_product_policy,
    close_recurring_meal,
    compute_pantry_revision,
    create_question,
    get_active_rule,
    get_latest_implicit_signal_by_anchor,
    get_pantry_entry,
    get_pantry_usage,
    get_question,
    grant_trusted_sku,
    insert_fact,
    insert_feedback_row,
    insert_implicit_signal,
    list_active_facts,
    list_active_members,
    list_active_policies,
    list_active_recurring_meals,
    list_active_rules,
    list_active_settings,
    list_active_substitutions,
    list_open_inbox_items,
    list_open_questions,
    list_pantry_rows,
    list_poll_states,
    list_unclassified_calendar_events,
    list_unshown_lessons,
    parse_schedule_override_value,
    record_human_allergen_attestation,
    upsert_household_member,
    upsert_household_rule,
    upsert_household_setting,
    upsert_inbox_item,
    upsert_pantry_entry,
    upsert_pantry_usage,
    upsert_product_policy,
    upsert_recurring_meal,
    upsert_substitution,
)
from skafferi.store.receipts import ReceiptIngestResult, ensure_receipt_store
from skafferi.store.sql import SQL_SKU_COUNT_FOR_STORE, SQL_SKU_LIST_FOR_STORE

MIN_CONSTRAINT_LEN: Final[int] = 3
MAX_CONSTRAINT_CATALOGUE_SHARE: Final[float] = 0.25
MAX_PANTRY_BATCH_ITEMS: Final[int] = 50
_FORBIDDEN_IMAGE_TEXT_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)(https?://|data:image/|file://|base64,)"
)
_REVISION_HEX_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{16}$")
_ALLOWED_BATCH_ITEM_KEYS: Final[frozenset[str]] = frozenset(
    {
        "sku_id",
        "concept_key",
        "status",
        "units_milli",
        "residual_fraction",
        "residual_action",
        "use_soon",
        "confidence",
    }
)


def _rule_view(rule: StoredHouseholdRule) -> dict[str, object]:
    return {
        "rule_id": rule.rule_id,
        "kind": rule.kind,
        "pattern": rule.pattern,
        "match_on": rule.match_on,
        "severity": rule.severity,
        "eu14_code": rule.eu14_code.value if rule.eu14_code else None,
    }


class InventoryService:
    """Unified service for situation, rules, policies, pantry, safety, inbox, and enrichment."""

    def __init__(
        self,
        *,
        db: Database,
        guards: ServiceGuards,
        store_key: StoreKey,
        currency: str,
        calendar_config: CalendarConfig,
        enricher: ProviderHandle | None = None,
        enricher_enabled: bool = False,
    ) -> None:
        self._db = db
        self._guards = guards
        self._store_key = store_key
        self._currency = currency
        self._calendar_config = calendar_config
        self._enricher = enricher
        self._enricher_enabled = enricher_enabled

    @property
    def household_id(self) -> HouseholdId:
        return self._guards.household_id

    def _presence_history(self, *, on: date, now: datetime) -> PresenceCalendar:
        """Presence for the past year, so time away never counts as using things up."""
        return load_presence_calendar(
            self._db,
            household_id=self.household_id,
            start_on=on - timedelta(days=365),
            end_on=on,
            now=now,
        )

    def get_situation(self) -> dict[str, object]:
        """Authoritative read-only household snapshot (Spec 04 §4.1, §5.1)."""
        now = self._guards.clock.now()
        on = now.astimezone(self._guards.timezone).date()
        local_start = datetime.combine(on, time(0, 0), tzinfo=self._guards.timezone)
        window = TimeWindow(
            start=local_start.astimezone(UTC),
            end=(local_start + timedelta(days=self._calendar_config.window_days)).astimezone(UTC),
        )

        settings = list_active_settings(self._db, self.household_id)
        schedule_override = parse_schedule_override_value(
            settings.get(ORDER_SCHEDULE_OVERRIDE_KEY), on=on
        )
        stock_signals = load_stock_check_signals(self._db, household_id=self.household_id, now=now)
        limits = self._guards.snapshot_limits(now=now)
        decomm = limits.decommissioned
        moved_to = limits.halted_reason if decomm else ""
        open_questions = list_open_questions(self._db, self.household_id)
        pending_inbox = list_open_inbox_items(self._db, self.household_id)
        unclassified_cal = list_unclassified_calendar_events(
            self._db, household_id=self.household_id, window=window
        )
        unshown_lessons = list_unshown_lessons(self._db, self.household_id)
        poll_rows = list_poll_states(self._db, self.household_id)

        poll_health: dict[str, object] = {}
        for row in poll_rows:
            poll_health[str(row["task_key"])] = {
                "ok": row["ok"],
                "last_run_at": row["last_run_at"],
                "last_ok_at": row["last_ok_at"],
                "error_code": row["error_code"],
            }

        cycle = resolve_cycle_window(
            self._db,
            household_id=self.household_id,
            store_key=self._store_key,
            on=on,
            override=schedule_override,
        )
        calendar = load_presence_calendar(
            self._db,
            household_id=self.household_id,
            start_on=cycle.anchor_on,
            end_on=cycle.end_on,
            now=now,
        )

        return {
            "household_id": str(self.household_id),
            "store_key": str(self._store_key),
            "today": on.isoformat(),
            "cycle_anchor_on": cycle.anchor_on.isoformat(),
            "cycle_horizon_days": cycle.horizon_days,
            "cycle_ordered": cycle.ordered,
            "cycle_skipped": is_window_skipped(calendar, cycle, on=on),
            "schedule_override": (
                schedule_override.to_dict(on=on) if schedule_override is not None else None
            ),
            "recent_stock_check": stock_signals.recent_stock_check,
            "use_soon_items": list(stock_signals.use_soon_items[:10]),
            "currency": self._currency,
            "limits": {
                "enabled": limits.enabled,
                "halted_reason": limits.halted_reason,
                "max_cart_amount_minor": (
                    limits.max_cart_amount.amount_minor
                    if limits.max_cart_amount is not None
                    else None
                ),
                "max_line_quantity": limits.max_line_quantity,
                "decommissioned": decomm,
                "moved_to": moved_to or None,
            },
            "budget_target_minor": settings.get("budget_target_minor"),
            "budget_headroom_minor": settings.get("budget_headroom_minor"),
            "dinners_per_week": settings.get("dinners_per_week", 5),
            "open_questions": [
                {
                    "question_id": q.question_id,
                    "subject": q.subject,
                    "question_text": q.question_text,
                    "options": list(q.options),
                    "expected_value_minor": q.expected_value_minor,
                    "currency": q.currency,
                }
                for q in open_questions
            ],
            "pending_inbox": [
                {
                    "item_id": item.item_id,
                    "fingerprint": item.fingerprint,
                    "level": item.level,
                    "kind": item.kind,
                    "error_code": item.error_code,
                    "thread_id": item.thread_id,
                    "first_seen_at": item.first_seen_at.isoformat(),
                }
                for item in pending_inbox
            ],
            "untrusted_calendar_events": list(unclassified_cal),
            "pending_auto_lessons": list(unshown_lessons),
            "poll_health": poll_health,
            "enricher_configured": self._enricher_enabled and self._enricher is not None,
        }

    def recall(self) -> dict[str, object]:
        """Return durable household memory: settings, rules, policies, substitutions, facts."""
        return {
            "settings": list_active_settings(self._db, self.household_id),
            "members": list(list_active_members(self._db, self.household_id)),
            "rules": [
                {
                    "rule_id": r.rule_id,
                    "kind": r.kind,
                    "pattern": r.pattern,
                    "match_on": r.match_on,
                    "eu14_code": r.eu14_code.value if r.eu14_code is not None else None,
                    "severity": r.severity,
                    "allow_may_contain": r.allow_may_contain,
                    "max_per_week": r.max_per_week,
                    "weekday": r.weekday,
                    "member_id": r.member_id,
                    "reason": r.reason,
                }
                for r in list_active_rules(self._db, self.household_id)
            ],
            "policies": list(list_active_policies(self._db, self.household_id)),
            "substitutions": list(list_active_substitutions(self._db, self.household_id)),
            "facts": list(list_active_facts(self._db, self.household_id)),
            "pantry": list(list_pantry_rows(self._db, self.household_id)),
        }

    def get_pending_inbox(self) -> list[dict[str, object]]:
        items = list_open_inbox_items(self._db, self.household_id)
        return [
            {
                "item_id": item.item_id,
                "fingerprint": item.fingerprint,
                "level": item.level,
                "kind": item.kind,
                "notify_tag": item.notify_tag,
                "error_code": item.error_code,
                "thread_id": item.thread_id,
                "claimed_at": item.claimed_at.isoformat() if item.claimed_at else None,
                "notified_at": item.notified_at.isoformat() if item.notified_at else None,
                "first_seen_at": item.first_seen_at.isoformat(),
            }
            for item in items
        ]

    async def register_inbox_thread(
        self,
        *,
        item_id: str,
        fingerprint: str,
        thread_id: str,
        actor: Literal["mcp", "scheduler", "cli", "system"] = "mcp",
        scope: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        async def _run(now: datetime, _on: date, _limits: object) -> dict[str, object]:
            try:
                claimed = claim_inbox_thread(
                    self._db,
                    household_id=self.household_id,
                    item_id=item_id,
                    fingerprint=fingerprint,
                    thread_id=thread_id,
                    now=now,
                )
            except ValueError as exc:
                raise ServiceError("inbox.invalid_thread_id", str(exc)) from exc
            return {
                "claimed": claimed,
                "item_id": item_id,
                "fingerprint": fingerprint,
                "thread_id": thread_id,
            }

        return await self._guards.run_mutating(
            actor=actor,
            scope=scope,
            tool_or_job="register_inbox_thread",
            handler=_run,
            args_for_hash={
                "item_id": item_id,
                "fingerprint": fingerprint,
                "thread_id": thread_id,
            },
            idempotency_key=idempotency_key,
            allow_when_kill_switched=True,
        )

    def get_pantry_context(
        self,
        *,
        storage: StorageFilter = "all",
        max_items: int = 120,
        max_bytes: int = 24_000,
    ) -> dict[str, object]:
        """Fast read-only SQLite grounding snapshot for photo stock checks."""
        now = self._guards.clock.now()
        on = now.astimezone(self._guards.timezone).date()
        return build_pantry_context(
            self._db,
            household_id=self.household_id,
            store_key=self._store_key,
            currency=self._currency,
            on=on,
            now=now,
            tz=self._guards.timezone,
            storage=storage,
            max_items=max_items,
            max_bytes=max_bytes,
        )

    def _validate_clean_text(self, value: str, *, field: str, max_len: int = 128) -> str:
        cleaned = value.strip()
        if not cleaned or len(cleaned) > max_len:
            raise ServiceError(
                "pantry.invalid_argument",
                f"{field} must be between 1 and {max_len} characters",
            )
        if _FORBIDDEN_IMAGE_TEXT_RE.search(cleaned):
            raise ServiceError(
                "pantry.forbidden_payload",
                f"{field} must not contain image URLs or raw binary/data URIs",
            )
        return cleaned

    async def note_depletion(
        self,
        *,
        concept_key: str,
        level: StockStatus | None = None,
        units_milli: int | None = None,
        sku_id: SkuId | None = None,
        residual_fraction: float | None = None,
        residual_action: ResidualAction | None = None,
        use_soon: bool | None = None,
        origin: Literal["manual", "photo", "question"] = "manual",
        actor: Literal["mcp", "scheduler", "cli", "system"] = "mcp",
        scope: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        cleaned_concept = self._validate_clean_text(
            concept_key, field="concept_key", max_len=128
        ).lower()
        if level is None:
            if units_milli is None:
                raise ServiceError(
                    "pantry.invalid_level",
                    "Specify either level (have_enough|low|empty|discarded) or units_milli",
                )
            resolved_status: StockStatus = (
                "empty" if units_milli == 0 else ("low" if units_milli < 350 else "have_enough")
            )
        elif level in ("have_enough", "low", "empty", "discarded"):
            resolved_status = level
        else:
            raise ServiceError(
                "pantry.invalid_level",
                f"Invalid pantry status: {level!r}",
            )

        async def _run(now: datetime, on: date, _limits: object) -> dict[str, object]:
            stored_sku: StoredSku | None = (
                get_sku_by_id(self._db, sku_id) if sku_id is not None else None
            )
            if sku_id is not None and stored_sku is None:
                raise ServiceError("pantry.unknown_sku", f"Unknown sku_id: {int(sku_id)}")
            eff_concept = stored_sku.concept_key if stored_sku is not None else cleaned_concept
            item_ids = (
                get_strong_item_ids_for_skus(self._db, (stored_sku.sku_id,))
                if stored_sku is not None
                else {}
            )
            inv_sku = (
                InventorySku(
                    sku_id=stored_sku.sku_id,
                    store_key=stored_sku.store_key,
                    name=stored_sku.name,
                    concept_key=stored_sku.concept_key,
                    dept=stored_sku.dept,
                    storage=stored_sku.storage,
                    store_category_key=stored_sku.store_category_key,
                    quantity=stored_sku.quantity,
                    item_id=item_ids.get(stored_sku.sku_id),
                )
                if stored_sku is not None
                else None
            )
            existing = get_pantry_entry(self._db, self.household_id, eff_concept)
            existing_usage = get_pantry_usage(self._db, self.household_id, eff_concept)
            provenance = load_pantry_provenance(self._db, household_id=self.household_id)
            prev_res_obs = provenance.residual_observed_at.get(eff_concept)
            cal = self._presence_history(on=on, now=now)
            allow_learn = origin == "manual" and resolved_status in ("have_enough", "empty")
            try:
                updated_entry, next_usage = apply_stock_report(
                    existing,
                    existing_usage,
                    concept_key=eff_concept,
                    status=resolved_status,
                    on=on,
                    observed_at=now,
                    calendar=cal,
                    sku=inv_sku,
                    units_milli=units_milli,
                    residual_fraction=residual_fraction,
                    residual_action=residual_action,
                    residual_observed_at=prev_res_obs,
                    allow_learning=allow_learn,
                )
            except ValueError as exc:
                raise ServiceError("pantry.conflicting_status", str(exc)) from exc

            next_res_obs: datetime | None = None
            if updated_entry.residual_dimension is not None:
                replaced_res = residual_action == "replace" or (
                    inv_sku is not None
                    and inv_sku.quantity is not None
                    and (residual_fraction is not None or units_milli is not None)
                )
                next_res_obs = (
                    now
                    if replaced_res
                    else (prev_res_obs or (existing.updated_at if existing is not None else now))
                )

            with self._db.transaction():
                upsert_pantry_entry(self._db, household_id=self.household_id, entry=updated_entry)
                if next_usage is not None:
                    upsert_pantry_usage(self._db, household_id=self.household_id, usage=next_usage)
                insert_implicit_signal(
                    self._db,
                    household_id=self.household_id,
                    kind=f"pantry_{resolved_status}",
                    source="mcp",
                    anchor_kind="pantry",
                    anchor_id=eff_concept,
                    sku_id=stored_sku.sku_id if stored_sku is not None else None,
                    recipe_id=None,
                    cycle_anchor_on=on,
                    detail={
                        "estimated_units_milli": updated_entry.estimated_units_milli,
                        "confirmed_units_milli": updated_entry.confirmed_units_milli,
                        "level": resolved_status,
                        "origin": origin,
                    },
                    now=now,
                )
                insert_implicit_signal(
                    self._db,
                    household_id=self.household_id,
                    kind=SIGNAL_PANTRY_PROVENANCE,
                    source="mcp",
                    anchor_kind="pantry",
                    anchor_id=eff_concept,
                    sku_id=stored_sku.sku_id if stored_sku is not None else None,
                    recipe_id=None,
                    cycle_anchor_on=on,
                    detail={
                        "concept_key": eff_concept,
                        "exact_sku_id": int(stored_sku.sku_id) if stored_sku is not None else None,
                        "origin": origin,
                        "status": resolved_status,
                        "observed_at": format_utc(now),
                        "residual_observed_at": (
                            format_utc(next_res_obs) if next_res_obs is not None else None
                        ),
                    },
                    now=now,
                )
                if use_soon is not None or resolved_status in ("empty", "discarded"):
                    active_flag = bool(use_soon) and resolved_status not in ("empty", "discarded")
                    insert_implicit_signal(
                        self._db,
                        household_id=self.household_id,
                        kind=SIGNAL_USE_SOON,
                        source="mcp",
                        anchor_kind="pantry",
                        anchor_id=eff_concept,
                        sku_id=stored_sku.sku_id if stored_sku is not None else None,
                        recipe_id=None,
                        cycle_anchor_on=on,
                        detail={
                            "concept_key": eff_concept,
                            "label": stored_sku.name if stored_sku is not None else eff_concept,
                            "active": active_flag,
                            "expires_at": format_utc(now + timedelta(days=4)),
                        },
                        now=now,
                    )

            rev = compute_pantry_revision(self._db, self.household_id)
            return {
                "concept_key": eff_concept,
                "sku_id": int(stored_sku.sku_id) if stored_sku is not None else None,
                "estimated_units_milli": updated_entry.estimated_units_milli,
                "confirmed_units_milli": updated_entry.confirmed_units_milli,
                "residual_dimension": (
                    updated_entry.residual_dimension.value
                    if updated_entry.residual_dimension is not None
                    else None
                ),
                "residual_amount_milli": updated_entry.residual_amount_milli,
                "level": resolved_status,
                "revision": rev,
            }

        return await self._guards.run_mutating(
            actor=actor,
            scope=scope,
            tool_or_job="update_pantry",
            handler=_run,
            args_for_hash={
                "concept_key": cleaned_concept,
                "sku_id": int(sku_id) if sku_id is not None else None,
                "level": resolved_status,
                "units_milli": units_milli,
                "residual_fraction": residual_fraction,
                "residual_action": residual_action,
                "use_soon": use_soon,
                "origin": origin,
            },
            idempotency_key=idempotency_key,
        )

    def _parse_batch_item(
        self,
        raw: Mapping[str, object],
        *,
        idx: int,
        provisional: bool,
    ) -> dict[str, object]:
        unknown_keys = sorted(set(raw.keys()) - _ALLOWED_BATCH_ITEM_KEYS)
        if unknown_keys:
            raise ServiceError(
                "pantry.invalid_item",
                f"Item #{idx} contains unsupported fields: {', '.join(unknown_keys)}",
            )
        raw_status = raw.get("status")
        if not isinstance(raw_status, str) or raw_status not in (
            "have_enough",
            "low",
            "empty",
            "discarded",
        ):
            raise ServiceError(
                "pantry.invalid_item",
                f"Item #{idx} has invalid status: {raw_status!r}",
            )
        raw_sid = raw.get("sku_id")
        sku_id: int | None = None
        if raw_sid is not None:
            if isinstance(raw_sid, bool) or not isinstance(raw_sid, int) or raw_sid <= 0:
                raise ServiceError("pantry.invalid_item", f"Item #{idx} has invalid sku_id")
            sku_id = raw_sid

        raw_concept = raw.get("concept_key")
        concept_key: str | None = None
        if raw_concept is not None:
            if not isinstance(raw_concept, str):
                raise ServiceError("pantry.invalid_item", f"Item #{idx} concept_key must be string")
            concept_key = self._validate_clean_text(
                raw_concept, field=f"items[{idx}].concept_key", max_len=128
            ).lower()
        if sku_id is None and concept_key is None:
            raise ServiceError(
                "pantry.invalid_item",
                f"Item #{idx} requires sku_id or concept_key",
            )

        raw_units = raw.get("units_milli")
        units_milli: int | None = None
        if raw_units is not None:
            if isinstance(raw_units, bool) or not isinstance(raw_units, int) or raw_units < 0:
                raise ServiceError("pantry.invalid_item", f"Item #{idx} units_milli must be >= 0")
            units_milli = raw_units

        raw_frac = raw.get("residual_fraction")
        residual_fraction: float | None = None
        if raw_frac is not None:
            if isinstance(raw_frac, bool) or not isinstance(raw_frac, (int, float)):
                raise ServiceError("pantry.invalid_item", f"Item #{idx} invalid residual_fraction")
            residual_fraction = float(raw_frac)
            if not (0.0 < residual_fraction <= 10.0):
                raise ServiceError(
                    "pantry.invalid_item", f"Item #{idx} residual_fraction must be in (0, 10]"
                )

        raw_ra = raw.get("residual_action")
        residual_action: ResidualAction | None = None
        if raw_ra is not None:
            if not isinstance(raw_ra, str) or raw_ra not in ("preserve", "replace", "clear"):
                raise ServiceError("pantry.invalid_item", f"Item #{idx} invalid residual_action")
            residual_action = cast(ResidualAction, raw_ra)

        raw_us = raw.get("use_soon")
        use_soon: bool | None = None
        if raw_us is not None:
            if not isinstance(raw_us, bool):
                raise ServiceError("pantry.invalid_item", f"Item #{idx} use_soon must be boolean")
            use_soon = raw_us

        raw_conf = raw.get("confidence")
        confidence: float | None = None
        if raw_conf is not None:
            if isinstance(raw_conf, bool) or not isinstance(raw_conf, (int, float)):
                raise ServiceError("pantry.invalid_item", f"Item #{idx} confidence must be number")
            confidence = float(raw_conf)
            if not (0.0 <= confidence <= 1.0):
                raise ServiceError("pantry.invalid_item", f"Item #{idx} confidence must be 0..1")

        # CRITICAL SAFETY BOUNDARY: provisional photo scans NEVER record empty, discarded, or 0.
        if provisional:
            if raw_status in ("empty", "discarded"):
                raise ServiceError(
                    "pantry.provisional_empty_forbidden",
                    f"Item #{idx}: status={raw_status!r} is forbidden on provisional photo path",
                )
            if units_milli is not None and units_milli == 0:
                raise ServiceError(
                    "pantry.provisional_empty_forbidden",
                    f"Item #{idx}: units_milli=0 is forbidden on provisional photo path",
                )

        # Validate status vs units_milli/residual conflicts upfront (whole-batch rejection).
        if raw_status in ("empty", "discarded"):
            if (units_milli is not None and units_milli > 0) or residual_fraction is not None:
                raise ServiceError(
                    "pantry.conflicting_status",
                    f"Item #{idx}: status={raw_status!r} conflicts with positive units/residual",
                )
            if residual_action is not None and residual_action != "clear":
                raise ServiceError(
                    "pantry.conflicting_status",
                    f"Item #{idx}: status={raw_status!r} requires residual_action='clear'",
                )
        if residual_action == "replace" and units_milli is None and residual_fraction is None:
            raise ServiceError(
                "pantry.conflicting_status",
                f"Item #{idx}: residual_action='replace' requires units_milli or residual_fraction",
            )
        if raw_status == "have_enough" and units_milli == 0:
            raise ServiceError(
                "pantry.conflicting_status",
                f"Item #{idx}: status='have_enough' conflicts with units_milli=0",
            )
        if (
            raw_status == "low"
            and units_milli is not None
            and (units_milli == 0 or units_milli >= 1000)
        ):
            raise ServiceError(
                "pantry.conflicting_status",
                f"Item #{idx}: status='low' requires 0 < units_milli < 1000",
            )

        return {
            "sku_id": sku_id,
            "concept_key": concept_key,
            "status": raw_status,
            "units_milli": units_milli,
            "residual_fraction": residual_fraction,
            "residual_action": residual_action,
            "use_soon": use_soon,
            "confidence": confidence,
        }

    async def update_pantry_batch(
        self,
        *,
        mode: Literal["provisional", "confirm"],
        items: Sequence[Mapping[str, object]] = (),
        session_id: str | None = None,
        base_revision: str | None = None,
        strict_revision: bool = False,
        observed_at: datetime | None = None,
        zone: Literal["fridge", "freezer", "pantry", "mixed"] | None = None,
        ttl_hours: int = 24,
        origin: Literal["photo", "question", "manual"] = "photo",
        exclude_concepts: Sequence[str] = (),
        actor: Literal["mcp", "scheduler", "cli", "system"] = "mcp",
        scope: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        """Atomic provisional/confirm batch pantry update with grounding and chronology."""
        if len(items) > MAX_PANTRY_BATCH_ITEMS:
            raise ServiceError(
                "pantry.batch_too_large",
                f"Batch size {len(items)} exceeds maximum of {MAX_PANTRY_BATCH_ITEMS} items",
            )
        if mode == "provisional" and not items:
            raise ServiceError(
                "pantry.empty_batch", "Provisional photo session requires at least one item"
            )
        if mode == "confirm" and not items and not session_id:
            raise ServiceError(
                "pantry.empty_batch", "Confirm mode requires session_id and/or items"
            )
        if mode == "provisional" and session_id is not None:
            raise ServiceError(
                "pantry.invalid_argument",
                "session_id is server-generated on provisional scans and must not be supplied",
            )
        if base_revision is not None and not _REVISION_HEX_RE.fullmatch(base_revision):
            raise ServiceError(
                "pantry.invalid_revision",
                "base_revision must be a 16-character lowercase hex digest",
            )
        clean_sid: str | None = None
        if session_id is not None:
            clean_sid = self._validate_clean_text(session_id, field="session_id", max_len=64)

        parsed_items = [
            self._parse_batch_item(raw, idx=i, provisional=(mode == "provisional"))
            for i, raw in enumerate(items)
        ]
        excluded_set = {
            self._validate_clean_text(c, field="exclude_concepts", max_len=128).lower()
            for c in exclude_concepts
            if c.strip()
        }

        async def _run(now: datetime, on: date, _limits: object) -> dict[str, object]:
            caller_obs = observed_at.astimezone(UTC) if observed_at is not None else now
            if caller_obs > now + timedelta(minutes=5):
                raise ServiceError(
                    "pantry.invalid_observed_at", "observed_at cannot be in the future"
                )
            current_rev = compute_pantry_revision(self._db, self.household_id)

            # Merge staged provisional session items when confirming by session_id.
            staged_items: list[dict[str, object]] = []
            session_obs: datetime = caller_obs
            session_base_rev: str | None = None
            session_zone = zone
            if mode == "confirm" and clean_sid is not None:
                already_done = get_latest_implicit_signal_by_anchor(
                    self._db,
                    household_id=self.household_id,
                    kind=SIGNAL_STOCK_CHECK_COMPLETED,
                    anchor_id=clean_sid,
                )
                if already_done is not None:
                    raise ServiceError(
                        "pantry.session_already_confirmed",
                        f"Provisional session {clean_sid!r} has already been confirmed",
                    )
                sig = get_latest_implicit_signal_by_anchor(
                    self._db,
                    household_id=self.household_id,
                    kind=SIGNAL_PHOTO_SESSION,
                    anchor_id=clean_sid,
                )
                if sig is None:
                    raise ServiceError(
                        "pantry.session_not_found",
                        f"Provisional session {clean_sid!r} not found",
                    )
                s_detail = sig.get("detail")
                if not isinstance(s_detail, Mapping):
                    raise ServiceError("pantry.session_invalid", "Corrupt provisional session")
                raw_exp = s_detail.get("expires_at")
                if isinstance(raw_exp, str) and parse_utc(raw_exp) <= now:
                    raise ServiceError(
                        "pantry.session_expired",
                        f"Provisional session {clean_sid!r} has expired; rescan photos",
                    )
                # Always preserve the session's original capture timestamp for staged items.
                if isinstance(s_detail.get("observed_at"), str):
                    session_obs = parse_utc(str(s_detail["observed_at"]))
                if isinstance(s_detail.get("base_revision"), str):
                    session_base_rev = str(s_detail["base_revision"])
                if session_zone is None and isinstance(s_detail.get("zone"), str):
                    raw_z = str(s_detail["zone"])
                    if raw_z in ("fridge", "freezer", "pantry", "mixed"):
                        session_zone = cast(Literal["fridge", "freezer", "pantry", "mixed"], raw_z)
                raw_staged = s_detail.get("items")
                if isinstance(raw_staged, list):
                    staged_items.extend(
                        dict(entry) for entry in raw_staged if isinstance(entry, Mapping)
                    )

            # Bulk-resolve SKUs and concepts upfront (zero N+1 queries).
            combined_raw = [*staged_items, *parsed_items]
            req_sids = [
                SkuId(int(str(it["sku_id"])))
                for it in combined_raw
                if isinstance(it.get("sku_id"), int)
            ]
            req_concepts = [
                str(it["concept_key"])
                for it in combined_raw
                if it.get("sku_id") is None and isinstance(it.get("concept_key"), str)
            ]
            skus_by_id = get_skus_by_ids(self._db, req_sids)
            skus_by_concept = get_skus_by_concepts(self._db, self._store_key, req_concepts)
            resolved_sids = set(skus_by_id) | {
                s.sku_id for slist in skus_by_concept.values() for s in slist
            }
            item_ids = get_strong_item_ids_for_skus(self._db, sorted(resolved_sids))
            verdicts = (
                evaluate_skus_hard_rules(
                    self._db,
                    self.household_id,
                    sorted(resolved_sids),
                    now,
                    prefetched_skus=skus_by_id,
                    persist_revocations=(mode == "confirm" and self._db.mode == "rw"),
                )
                if resolved_sids
                else {}
            )

            # Deduplicate conservatively by canonical concept_key (explicit overrides win;
            # NEVER infer exact_sku_id from a catalog concept match when caller omitted sku_id).
            resolved_by_concept: dict[str, dict[str, object]] = {}
            unmatched: list[dict[str, object]] = []
            for idx_item, it in enumerate(combined_raw):
                is_override = idx_item >= len(staged_items)
                raw_sid = it.get("sku_id")
                raw_explicit = it.get("explicit_sku_id", raw_sid)
                raw_c = it.get("concept_key")
                matched_sku: StoredSku | None = None
                explicit_sku_id: int | None = None

                if isinstance(raw_sid, int):
                    matched_sku = skus_by_id.get(SkuId(raw_sid))
                    if matched_sku is None:
                        unmatched.append(
                            {
                                "sku_id": raw_sid,
                                "concept_key": raw_c,
                                "reason": "unknown_sku_id",
                            }
                        )
                        continue
                    concept = matched_sku.concept_key
                    if isinstance(raw_explicit, int) and raw_explicit == raw_sid:
                        explicit_sku_id = raw_sid
                else:
                    if not isinstance(raw_c, str):
                        continue
                    concept = raw_c.strip().lower()
                    c_matches = skus_by_concept.get(concept, ())
                    # Never promote a concept-only lookup to an exact SKU sighting.
                    explicit_sku_id = None
                    if len(c_matches) == 1:
                        matched_sku = c_matches[0]
                    elif len(c_matches) > 1:
                        matched_sku = None
                    else:
                        existing_row = get_pantry_entry(self._db, self.household_id, concept)
                        if existing_row is None and mode == "provisional":
                            unmatched.append(
                                {
                                    "sku_id": None,
                                    "concept_key": concept,
                                    "reason": "ungrounded_concept",
                                }
                            )
                            continue

                if concept in excluded_set:
                    resolved_by_concept.pop(concept, None)
                    continue

                verdict_str = (
                    verdicts.get(SkuId(explicit_sku_id), (AllergenVerdict.ALLOW, None))[0].value
                    if explicit_sku_id is not None
                    else "unknown"
                )
                # Staged session items keep session_obs; direct/follow-up items keep caller_obs.
                item_obs = (
                    caller_obs
                    if (is_override and clean_sid is None)
                    else (now if (is_override and clean_sid is not None) else session_obs)
                )
                item_orig: Literal["photo", "question"] = (
                    "photo" if (mode == "provisional" or not is_override) else "question"
                )
                entry_payload: dict[str, object] = {
                    "concept_key": concept,
                    "sku_id": int(matched_sku.sku_id) if matched_sku is not None else None,
                    "explicit_sku_id": explicit_sku_id,
                    "name": matched_sku.name if matched_sku is not None else concept,
                    "storage": matched_sku.storage.value if matched_sku is not None else None,
                    "allergen_verdict": verdict_str,
                    "status": it["status"],
                    "units_milli": it.get("units_milli"),
                    "residual_fraction": it.get("residual_fraction"),
                    "residual_action": it.get("residual_action"),
                    "use_soon": it.get("use_soon"),
                    "confidence": it.get("confidence"),
                    "item_origin": item_orig,
                    "item_observed_at": format_utc(item_obs),
                }
                prev_entry = resolved_by_concept.get(concept)
                if prev_entry is None or is_override:
                    resolved_by_concept[concept] = entry_payload
                else:
                    # Two overlapping provisional sightings: keep conservative lower bound and
                    # clear exact_sku_id if two different SKU variants disagreed.
                    if prev_entry.get("explicit_sku_id") != explicit_sku_id:
                        entry_payload["explicit_sku_id"] = None
                    prev_u = prev_entry.get("units_milli")
                    cur_u = entry_payload.get("units_milli")
                    if isinstance(prev_u, int) and isinstance(cur_u, int):
                        entry_payload["units_milli"] = min(prev_u, cur_u)
                    if prev_entry.get("status") == "low" or entry_payload["status"] == "low":
                        entry_payload["status"] = "low"
                    if prev_entry.get("use_soon") is True:
                        entry_payload["use_soon"] = True
                    resolved_by_concept[concept] = entry_payload

            # PROVISIONAL MODE: stage only in implicit_signals; ZERO writes to pantry/pantry_usage.
            if mode == "provisional":
                eff_ttl = max(1, min(ttl_hours, 72))
                expires_at = now + timedelta(hours=eff_ttl)
                eff_sid = (
                    "scan-"
                    + hashlib.sha256(
                        f"{self.household_id}:{format_utc(now)}:{current_rev}:"
                        f"{len(resolved_by_concept)}:{json.dumps(sorted(resolved_by_concept))}".encode()
                    ).hexdigest()[:12]
                )
                staged_list = list(resolved_by_concept.values())
                with self._db.transaction():
                    insert_implicit_signal(
                        self._db,
                        household_id=self.household_id,
                        kind=SIGNAL_PHOTO_SESSION,
                        source="mcp",
                        anchor_kind="pantry_session",
                        anchor_id=eff_sid,
                        sku_id=None,
                        recipe_id=None,
                        cycle_anchor_on=on,
                        detail={
                            "session_id": eff_sid,
                            "base_revision": current_rev,
                            "observed_at": format_utc(caller_obs),
                            "expires_at": format_utc(expires_at),
                            "zone": session_zone or "mixed",
                            "items": staged_list,
                            "unmatched_count": len(unmatched),
                        },
                        now=now,
                    )
                return {
                    "mode": "provisional",
                    "session_id": eff_sid,
                    "base_revision": current_rev,
                    "observed_at": format_utc(caller_obs),
                    "expires_at": format_utc(expires_at),
                    "staged_count": len(staged_list),
                    "items": staged_list,
                    "unmatched": unmatched,
                }

            # CONFIRM MODE: require revision when strict_revision=True (falling back to session).
            expected_rev = base_revision or session_base_rev
            if strict_revision:
                if expected_rev is None:
                    raise ServiceError(
                        "pantry.revision_required",
                        "strict_revision=True requires base_revision or a provisional session_id",
                    )
                if expected_rev != current_rev:
                    raise ServiceError(
                        "pantry.revision_conflict",
                        f"Pantry changed since {expected_rev!r} (current {current_rev!r}); "
                        "re-read context before confirming",
                        details={"base_revision": expected_rev, "current_revision": current_rev},
                    )

            cal = self._presence_history(on=on, now=now)
            provenance = load_pantry_provenance(self._db, household_id=self.household_id)
            applied: list[dict[str, object]] = []
            skipped_stale: list[dict[str, object]] = []
            use_soon_count = 0

            with self._db.transaction():
                for concept in sorted(resolved_by_concept):
                    item_obj = resolved_by_concept[concept]
                    item_obs_dt = parse_utc(str(item_obj["item_observed_at"]))
                    existing = get_pantry_entry(self._db, self.household_id, concept)
                    # Chronology guard: never let an older photo overwrite a newer delivery or
                    # newer confirmation.
                    if existing is not None and (
                        existing.updated_at > item_obs_dt
                        or (
                            existing.last_confirmed_at is not None
                            and existing.last_confirmed_at > item_obs_dt
                        )
                    ):
                        skipped_stale.append(
                            {
                                "concept_key": concept,
                                "sku_id": item_obj.get("explicit_sku_id"),
                                "reason": "newer_pantry_state",
                                "existing_updated_at": format_utc(existing.updated_at),
                            }
                        )
                        continue

                    raw_sid = item_obj.get("sku_id")
                    raw_explicit_sid = item_obj.get("explicit_sku_id")
                    stored_sku = (
                        skus_by_id.get(SkuId(raw_sid)) if isinstance(raw_sid, int) else None
                    )
                    if stored_sku is None and isinstance(raw_sid, int):
                        stored_sku = get_sku_by_id(self._db, SkuId(raw_sid))
                    inv_sku = (
                        InventorySku(
                            sku_id=stored_sku.sku_id,
                            store_key=stored_sku.store_key,
                            name=stored_sku.name,
                            concept_key=stored_sku.concept_key,
                            dept=stored_sku.dept,
                            storage=stored_sku.storage,
                            store_category_key=stored_sku.store_category_key,
                            quantity=stored_sku.quantity,
                            item_id=item_ids.get(stored_sku.sku_id),
                        )
                        if stored_sku is not None
                        else None
                    )
                    status_val = cast(StockStatus, str(item_obj["status"]))
                    item_origin = str(item_obj.get("item_origin") or "question")
                    prev_res_obs = provenance.residual_observed_at.get(concept)
                    raw_u = item_obj.get("units_milli")
                    raw_f = item_obj.get("residual_fraction")
                    raw_ra = item_obj.get("residual_action")
                    raw_c_val = item_obj.get("confidence")
                    try:
                        # Batch confirmations NEVER train pantry_usage online learning.
                        updated_entry, _unused_usage = apply_stock_report(
                            existing,
                            None,
                            concept_key=concept,
                            status=status_val,
                            on=on,
                            observed_at=item_obs_dt,
                            calendar=cal,
                            sku=inv_sku,
                            units_milli=raw_u if isinstance(raw_u, int) else None,
                            residual_fraction=raw_f if isinstance(raw_f, float) else None,
                            residual_action=(
                                cast(ResidualAction, raw_ra) if isinstance(raw_ra, str) else None
                            ),
                            residual_observed_at=prev_res_obs,
                            confidence=raw_c_val if isinstance(raw_c_val, float) else None,
                            allow_learning=False,
                        )
                    except ValueError as exc:
                        raise ServiceError("pantry.conflicting_status", str(exc)) from exc

                    next_res_obs: datetime | None = None
                    if updated_entry.residual_dimension is not None:
                        replaced_res = raw_ra == "replace" or (
                            inv_sku is not None
                            and inv_sku.quantity is not None
                            and (raw_f is not None or raw_u is not None)
                        )
                        next_res_obs = (
                            item_obs_dt
                            if replaced_res
                            else (
                                prev_res_obs
                                or (existing.updated_at if existing is not None else item_obs_dt)
                            )
                        )

                    upsert_pantry_entry(
                        self._db, household_id=self.household_id, entry=updated_entry
                    )
                    insert_implicit_signal(
                        self._db,
                        household_id=self.household_id,
                        kind=f"pantry_{status_val}",
                        source="mcp",
                        anchor_kind="pantry",
                        anchor_id=concept,
                        sku_id=SkuId(raw_explicit_sid)
                        if isinstance(raw_explicit_sid, int)
                        else None,
                        recipe_id=None,
                        cycle_anchor_on=on,
                        detail={
                            "session_id": clean_sid,
                            "estimated_units_milli": updated_entry.estimated_units_milli,
                            "confirmed_units_milli": updated_entry.confirmed_units_milli,
                            "level": status_val,
                            "origin": item_origin,
                        },
                        now=now,
                    )
                    insert_implicit_signal(
                        self._db,
                        household_id=self.household_id,
                        kind=SIGNAL_PANTRY_PROVENANCE,
                        source="mcp",
                        anchor_kind="pantry",
                        anchor_id=concept,
                        sku_id=SkuId(raw_explicit_sid)
                        if isinstance(raw_explicit_sid, int)
                        else None,
                        recipe_id=None,
                        cycle_anchor_on=on,
                        detail={
                            "concept_key": concept,
                            "exact_sku_id": (
                                raw_explicit_sid if isinstance(raw_explicit_sid, int) else None
                            ),
                            "origin": item_origin,
                            "status": status_val,
                            "session_id": clean_sid,
                            "observed_at": format_utc(item_obs_dt),
                            "residual_observed_at": (
                                format_utc(next_res_obs) if next_res_obs is not None else None
                            ),
                        },
                        now=now,
                    )
                    use_soon_flag = item_obj.get("use_soon")
                    if isinstance(use_soon_flag, bool) or status_val in ("empty", "discarded"):
                        is_active = bool(use_soon_flag) and status_val not in ("empty", "discarded")
                        if is_active:
                            use_soon_count += 1
                        insert_implicit_signal(
                            self._db,
                            household_id=self.household_id,
                            kind=SIGNAL_USE_SOON,
                            source="mcp",
                            anchor_kind="pantry",
                            anchor_id=concept,
                            sku_id=SkuId(raw_explicit_sid)
                            if isinstance(raw_explicit_sid, int)
                            else None,
                            recipe_id=None,
                            cycle_anchor_on=on,
                            detail={
                                "concept_key": concept,
                                "label": stored_sku.name if stored_sku is not None else concept,
                                "active": is_active,
                                "expires_at": format_utc(now + timedelta(days=4)),
                            },
                            now=now,
                        )
                    applied.append(
                        {
                            "concept_key": concept,
                            "sku_id": (
                                raw_explicit_sid if isinstance(raw_explicit_sid, int) else None
                            ),
                            "name": stored_sku.name if stored_sku is not None else concept,
                            "status": status_val,
                            "estimated_units_milli": updated_entry.estimated_units_milli,
                            "confirmed_units_milli": updated_entry.confirmed_units_milli,
                            "residual_dimension": (
                                updated_entry.residual_dimension.value
                                if updated_entry.residual_dimension is not None
                                else None
                            ),
                            "residual_amount_milli": updated_entry.residual_amount_milli,
                        }
                    )

                insert_implicit_signal(
                    self._db,
                    household_id=self.household_id,
                    kind=SIGNAL_STOCK_CHECK_COMPLETED,
                    source="mcp",
                    anchor_kind="pantry_session",
                    anchor_id=clean_sid or f"batch:{format_utc(now)}",
                    sku_id=None,
                    recipe_id=None,
                    cycle_anchor_on=on,
                    detail={
                        "session_id": clean_sid,
                        "applied_count": len(applied),
                        "skipped_stale_count": len(skipped_stale),
                        "unmatched_count": len(unmatched),
                        "zone": session_zone or "mixed",
                        "origin": "photo" if clean_sid is not None else "question",
                    },
                    now=now,
                )

            new_rev = compute_pantry_revision(self._db, self.household_id)
            return {
                "mode": "confirm",
                "session_id": clean_sid,
                "revision": new_rev,
                "applied_count": len(applied),
                "applied": applied,
                "skipped_stale": skipped_stale,
                "unmatched": unmatched,
                "use_soon_count": use_soon_count,
            }

        return await self._guards.run_mutating(
            actor=actor,
            scope=scope,
            tool_or_job="update_pantry",
            handler=_run,
            args_for_hash={
                "mode": mode,
                "session_id": clean_sid,
                "base_revision": base_revision,
                "strict_revision": strict_revision,
                "observed_at": format_utc(observed_at) if observed_at is not None else None,
                "zone": zone,
                "origin": origin,
                "exclude_concepts": sorted(excluded_set),
                "items": parsed_items,
            },
            idempotency_key=idempotency_key,
        )

    async def manage_policy(
        self,
        *,
        policy: Literal["human_managed", "slow_staple", "weekly_cap", "keep_on_hand"],
        sku_id: SkuId | None = None,
        concept_pattern: str | None = None,
        policy_id: str | None = None,
        group_key: str | None = None,
        weeks_per_unit: float | None = None,
        max_units_per_week_milli: int | None = None,
        min_units_per_week_milli: int | None = None,
        member_min_units_milli: int | None = None,
        keep_units_milli: int | None = None,
        reason: str | None = None,
        remove: bool = False,
        actor: Literal["mcp", "scheduler", "cli", "system"] = "mcp",
        scope: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        if not remove and (sku_id is None) == (concept_pattern is None):
            raise ServiceError(
                "policy.invalid_target",
                "Specify exactly one of sku_id or concept_pattern",
            )
        pid = policy_id or (
            f"{policy}:sku:{int(sku_id)}"
            if sku_id is not None
            else f"{policy}:concept:{(concept_pattern or '').strip().lower()[:40]}"
        )

        async def _run(now: datetime, _on: date, _limits: object) -> dict[str, object]:
            if remove:
                removed = close_product_policy(
                    self._db, household_id=self.household_id, policy_id=pid, now=now
                )
                return {"policy_id": pid, "removed": removed}
            upsert_product_policy(
                self._db,
                household_id=self.household_id,
                policy_id=pid,
                policy=policy,
                sku_id=sku_id,
                concept_pattern=concept_pattern.strip().lower() if concept_pattern else None,
                group_key=group_key,
                weeks_per_unit=weeks_per_unit,
                max_units_per_week_milli=max_units_per_week_milli,
                min_units_per_week_milli=min_units_per_week_milli,
                member_min_units_milli=member_min_units_milli,
                keep_units_milli=keep_units_milli,
                reason=reason,
                source="stated",
                now=now,
            )
            return {"policy_id": pid, "policy": policy, "active": True}

        return await self._guards.run_mutating(
            actor=actor,
            scope=scope,
            tool_or_job="manage_policy",
            handler=_run,
            args_for_hash={
                "policy_id": pid,
                "policy": policy,
                "sku_id": int(sku_id) if sku_id is not None else None,
                "concept_pattern": concept_pattern,
                "remove": remove,
            },
            idempotency_key=idempotency_key,
        )

    def _check_catalogue_share_cap(self, pattern: str) -> None:
        total_row = self._db.connection.execute(
            SQL_SKU_COUNT_FOR_STORE, (str(self._store_key),)
        ).fetchone()
        total = int(total_row[0]) if total_row is not None else 0
        if total < 4:
            return
        folded = fold_text(pattern)
        rows = self._db.connection.execute(
            SQL_SKU_LIST_FOR_STORE, (str(self._store_key),)
        ).fetchall()
        matched = sum(1 for r in rows if folded in fold_text(str(r[2])))
        if matched / total > MAX_CONSTRAINT_CATALOGUE_SHARE:
            raise ServiceError(
                "rule.too_broad",
                f"Constraint pattern {pattern!r} matches {matched}/{total} SKUs (> 25% cap)",
                details={"matched": matched, "total": total},
            )

    async def manage_rule(
        self,
        *,
        authority: PrincipalAuthority,
        kind: Literal["exclude", "prefer", "require", "limit"],
        pattern: str,
        match_on: Literal["eu14", "name", "concept", "dept", "dinner_kind", "recipe"] = "name",
        severity: Literal["hard", "soft"] = "soft",
        rule_id: str | None = None,
        eu14_code: Eu14Allergen | None = None,
        allow_may_contain: bool = False,
        max_per_week: int | None = None,
        weekday: int | None = None,
        member_id: str | None = None,
        reason: str | None = None,
        close: bool = False,
        actor: Literal["mcp", "scheduler", "cli", "system"] = "mcp",
        scope: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        """Create or tighten household_rules; hard-rule relaxation requires local_cli."""
        cleaned_pattern = pattern.strip()
        if (
            not close
            and match_on in ("name", "concept", "recipe")
            and len(cleaned_pattern) < MIN_CONSTRAINT_LEN
        ):
            raise ServiceError(
                "rule.pattern_too_short",
                f"Constraint pattern must be at least {MIN_CONSTRAINT_LEN} characters",
            )
        if not close and match_on == "eu14":
            if eu14_code is None:
                try:
                    eu14_code = Eu14Allergen(cleaned_pattern.lower())
                except ValueError as exc:
                    raise ServiceError(
                        "rule.invalid_eu14", f"Invalid EU-14 allergen code: {cleaned_pattern!r}"
                    ) from exc
        else:
            eu14_code = None

        if not close and match_on == "name" and kind == "exclude":
            self._check_catalogue_share_cap(cleaned_pattern)

        rid = rule_id or f"{kind}:{match_on}:{fold_text(cleaned_pattern)[:36]}"
        allow_hard = authority == "local_cli"

        async def _run(now: datetime, _on: date, _limits: object) -> dict[str, object]:
            # CRITICAL SAFETY BOUNDARY (Spec 02 §1.8, Spec 04 §5.1, §5.5):
            # Re-checked strictly under the turn lock. Non-CLI principals may ONLY add new rules
            # or strictly tighten allow_may_contain (True -> False) on an active hard rule.
            existing = get_active_rule(self._db, self.household_id, rid)
            if (
                existing is not None
                and not close
                and existing.severity == severity == "hard"
                and (existing.kind, existing.match_on, existing.member_id)
                == (kind, match_on, member_id)
                and existing.pattern.casefold() == cleaned_pattern.casefold()
                and existing.eu14_code == eu14_code
                and existing.allow_may_contain == allow_may_contain
                and (existing.max_per_week, existing.weekday) == (max_per_week, weekday)
            ):
                # Said once more: nothing to change, and certainly nothing weakened.
                return _rule_view(existing)
            if not allow_hard:
                if allow_may_contain:
                    raise ServiceError(
                        "safety.local_cli_required",
                        "Setting allow_may_contain=True requires local CLI "
                        "(`skafferi safety rule-relax`)",
                    )
                if existing is not None and existing.severity == "hard":
                    if close:
                        raise ServiceError(
                            "safety.local_cli_required",
                            "Closing a hard rule requires local CLI (`skafferi safety rule-relax`)",
                        )
                    is_strict_tighten = (
                        severity == "hard"
                        and existing.kind == kind
                        and existing.pattern == cleaned_pattern
                        and existing.match_on == match_on
                        and existing.eu14_code
                        == (eu14_code.value if eu14_code is not None else None)
                        and existing.member_id == member_id
                        and existing.allow_may_contain
                        and not allow_may_contain
                    )
                    if not is_strict_tighten:
                        raise ServiceError(
                            "safety.local_cli_required",
                            "Replacing or weakening an active hard rule requires local CLI "
                            "(`skafferi safety rule-relax`)",
                        )

            if close:
                closed = close_household_rule(
                    self._db,
                    household_id=self.household_id,
                    rule_id=rid,
                    now=now,
                    allow_hard_mutation=allow_hard,
                )
                return {"rule_id": rid, "closed": closed}
            stored = upsert_household_rule(
                self._db,
                household_id=self.household_id,
                rule_id=rid,
                kind=kind,
                pattern=cleaned_pattern,
                match_on=match_on,
                eu14_code=eu14_code,
                severity=severity,
                allow_may_contain=allow_may_contain,
                max_per_week=max_per_week,
                weekday=weekday,
                member_id=member_id,
                reason=reason,
                source="stated",
                now=now,
                allow_hard_mutation=allow_hard,
            )
            return _rule_view(stored)

        return await self._guards.run_mutating(
            actor=actor,
            scope=scope,
            tool_or_job="record_household_rule",
            handler=_run,
            args_for_hash={
                "rule_id": rid,
                "kind": kind,
                "pattern": cleaned_pattern,
                "match_on": match_on,
                "severity": severity,
                "close": close,
            },
            idempotency_key=idempotency_key,
        )

    async def manage_substitution(
        self,
        *,
        from_sku_id: SkuId,
        to_sku_id: SkuId,
        reason: Literal["discontinued", "seasonal", "size_change", "user", "learned"] = "user",
        actor: Literal["mcp", "scheduler", "cli", "system"] = "mcp",
        scope: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        if from_sku_id == to_sku_id:
            raise ServiceError("substitution.same_sku", "from_sku_id and to_sku_id must differ")

        async def _run(now: datetime, _on: date, _limits: object) -> dict[str, object]:
            verdicts = evaluate_skus_hard_rules(self._db, self.household_id, (to_sku_id,), now)
            verdict, why = verdicts.get(to_sku_id, (AllergenVerdict.ASK, None))
            if verdict is not AllergenVerdict.ALLOW:
                raise ServiceError(
                    "substitution.allergen_blocked",
                    f"Target SKU {int(to_sku_id)} failed hard-rule safety check ({verdict.value})",
                    details={"verdict": verdict.value, "reason_code": why.code if why else None},
                )
            upsert_substitution(
                self._db,
                household_id=self.household_id,
                from_sku_id=from_sku_id,
                to_sku_id=to_sku_id,
                reason=reason,
                confidence=1.0 if reason == "user" else 0.7,
                source="stated" if reason == "user" else "learned",
                now=now,
            )
            return {"from_sku_id": int(from_sku_id), "to_sku_id": int(to_sku_id), "reason": reason}

        return await self._guards.run_mutating(
            actor=actor,
            scope=scope,
            tool_or_job="manage_substitution",
            handler=_run,
            args_for_hash={"from_sku_id": int(from_sku_id), "to_sku_id": int(to_sku_id)},
            idempotency_key=idempotency_key,
        )

    async def confirm_trusted_sku(
        self,
        *,
        authority: PrincipalAuthority,
        sku_id: SkuId,
        eu14_code: Eu14Allergen,
        level: AllergenLevel = AllergenLevel.FREE,
        includes_may_contain: bool = False,
        note: str | None = None,
    ) -> dict[str, object]:
        """Local-CLI-only allergen label attestation and trust grant (Spec 02 §1.8)."""
        if authority != "local_cli":
            raise ServiceError(
                "safety.local_cli_required",
                "Allergen attestation and trust grants require local CLI (`skafferi safety trust`)",
            )

        async def _run(now: datetime, _on: date, _limits: object) -> dict[str, object]:
            sku = get_sku_by_id(self._db, sku_id)
            if sku is None:
                raise ServiceError("sku.not_found", f"Unknown sku_id: {int(sku_id)}")
            record_human_allergen_attestation(
                self._db,
                household_id=self.household_id,
                sku_id=sku_id,
                eu14_code=eu14_code,
                level=level,
                gtin_at_observation=sku.gtin,
                confirmed_via="local_cli",
                now=now,
            )
            if level is not AllergenLevel.CONTAINS:
                trust_scope = (
                    TrustScope.INCLUDES_MAY_CONTAIN
                    if includes_may_contain or level is AllergenLevel.MAY_CONTAIN
                    else TrustScope.UNKNOWN_ONLY
                )
                grant_trusted_sku(
                    self._db,
                    household_id=self.household_id,
                    sku_id=sku_id,
                    eu14_code=eu14_code,
                    basis=TrustBasis.HUMAN_CONFIRMED,
                    trust_scope=trust_scope,
                    gtin_at_grant=sku.gtin,
                    now=now,
                    note=note,
                )
            return {
                "sku_id": int(sku_id),
                "eu14_code": eu14_code.value,
                "level": level.value,
                "gtin": sku.gtin,
                "trusted": level is not AllergenLevel.CONTAINS,
            }

        return await self._guards.run_mutating(
            actor="cli",
            scope="local_cli",
            tool_or_job="safety.trust",
            handler=_run,
            args_for_hash={
                "sku_id": int(sku_id),
                "eu14_code": eu14_code.value,
                "level": level.value,
            },
            allow_when_kill_switched=True,
        )

    async def confirm_trusted_from_import(
        self,
        *,
        authority: PrincipalAuthority,
        candidates_path: Path,
        note: str = "Confirmed via skafferi safety trust --from-import",
        candidates_text: str | None = None,
    ) -> dict[str, object]:
        """Bulk-approve trusted_candidates.json from `skafferi import-v1` (Locked Decision 3)."""
        if authority != "local_cli":
            raise ServiceError(
                "safety.local_cli_required",
                "`skafferi safety trust --from-import` requires local CLI authority",
            )
        try:
            if candidates_text is None:
                candidates_text = candidates_path.read_text(encoding="utf-8")
            raw: object = json.loads(candidates_text)
        except (OSError, json.JSONDecodeError) as exc:
            raise ServiceError("safety.invalid_import_file", str(exc)) from exc

        entries: list[dict[str, object]] = []
        if isinstance(raw, list):
            entries = [e for e in raw if isinstance(e, dict)]
        elif isinstance(raw, dict):
            raw_list = raw.get("candidates", raw.get("trust", raw.get("items")))
            if isinstance(raw_list, list):
                entries = [e for e in raw_list if isinstance(e, dict)]
            else:
                raise ServiceError(
                    "safety.invalid_import_file",
                    "Expected a JSON list or {'candidates'|'trust'|'items': [...]} object",
                )
        else:
            raise ServiceError(
                "safety.invalid_import_file",
                "Expected a JSON list or {'candidates'|'trust'|'items': [...]} object",
            )

        async def _run(now: datetime, _on: date, _limits: object) -> dict[str, object]:
            # Validate ALL entries and bind to live import + exact SKU identity BEFORE writing.
            settings_map = list_active_settings(self._db, self.household_id)
            live_digest_obj = settings_map.get("v1_import_digest")
            live_digest: str | None = None
            if isinstance(live_digest_obj, dict):
                raw_sha = live_digest_obj.get("source_sha256")
                live_digest = raw_sha if isinstance(raw_sha, str) else None
            elif isinstance(live_digest_obj, str):
                live_digest = live_digest_obj
            validated: list[
                tuple[SkuId, str | None, Eu14Allergen, AllergenLevel | None, TrustScope, str]
            ] = []

            for idx, entry in enumerate(entries):
                if entry.get("dry_run") is True:
                    raise ServiceError(
                        "safety.invalid_import_file",
                        f"Entry #{idx} is from a --dry-run import; "
                        "run live `skafferi import-v1` first",
                    )
                if "household_id" in entry and entry["household_id"] != str(self.household_id):
                    raise ServiceError(
                        "safety.import_mismatch",
                        f"Entry #{idx} targets household {entry['household_id']!r}, "
                        f"not active household {str(self.household_id)!r}",
                    )
                if "source_digest_sha256" in entry:
                    cand_digest = entry["source_digest_sha256"]
                    if (
                        not isinstance(cand_digest, str)
                        or live_digest is None
                        or cand_digest != live_digest
                    ):
                        raise ServiceError(
                            "safety.import_mismatch",
                            f"Entry #{idx} source_digest_sha256 does not match this imported DB",
                        )

                raw_sku_id = entry.get("sku_id")
                if isinstance(raw_sku_id, bool) or not isinstance(raw_sku_id, int):
                    raise ServiceError(
                        "safety.invalid_import_file", f"Entry #{idx} has invalid sku_id"
                    )
                sku_id = SkuId(raw_sku_id)
                sku = get_sku_by_id(self._db, sku_id)
                if sku is None:
                    raise ServiceError(
                        "safety.sku_mismatch",
                        f"Entry #{idx} references unknown sku_id={raw_sku_id}",
                    )

                if "store_key" in entry and entry["store_key"] != str(sku.store_key):
                    raise ServiceError(
                        "safety.sku_mismatch",
                        f"Entry #{idx} store_key mismatch for sku_id={raw_sku_id}",
                    )
                if "ref" in entry and entry["ref"] is not None and entry["ref"] != sku.ref:
                    raise ServiceError(
                        "safety.sku_mismatch",
                        f"Entry #{idx} store ref mismatch for sku_id={raw_sku_id}",
                    )
                if "name" in entry and entry["name"] != sku.name:
                    raise ServiceError(
                        "safety.sku_mismatch",
                        f"Entry #{idx} product name mismatch for sku_id={raw_sku_id}",
                    )
                if "gtin" in entry and entry["gtin"] != sku.gtin:
                    raise ServiceError(
                        "safety.sku_mismatch",
                        f"Entry #{idx} GTIN mismatch for sku_id={raw_sku_id}; "
                        "re-verify product label",
                    )

                raw_inc = entry.get("includes_may_contain", False)
                if not isinstance(raw_inc, bool):
                    raise ServiceError(
                        "safety.invalid_import_file",
                        f"Entry #{idx} includes_may_contain must be a boolean",
                    )

                explicit_level: AllergenLevel | None = None
                if "level" in entry and entry["level"] is not None:
                    if not isinstance(entry["level"], str):
                        raise ServiceError(
                            "safety.invalid_import_file",
                            f"Entry #{idx} level must be a string",
                        )
                    try:
                        explicit_level = AllergenLevel(entry["level"])
                    except ValueError as exc:
                        raise ServiceError(
                            "safety.invalid_import_file",
                            f"Entry #{idx} has invalid allergen level: {entry['level']!r}",
                        ) from exc
                    if explicit_level is AllergenLevel.CONTAINS:
                        raise ServiceError(
                            "safety.contains_cannot_be_trusted",
                            f"Entry #{idx} declares level='contains' and cannot be trusted",
                        )

                raw_codes_obj = entry.get("eu14_codes")
                raw_single = entry.get("eu14_code", entry.get("eu14"))
                raw_codes: list[str] = []
                if isinstance(raw_codes_obj, list):
                    if not all(isinstance(c, str) for c in raw_codes_obj):
                        raise ServiceError(
                            "safety.invalid_import_file",
                            f"Entry #{idx} eu14_codes must be a list of strings",
                        )
                    raw_codes = list(raw_codes_obj)
                elif isinstance(raw_single, str):
                    raw_codes = [raw_single]

                if not raw_codes:
                    raise ServiceError(
                        "safety.invalid_import_file",
                        f"Entry #{idx} must specify eu14_codes or eu14_code",
                    )

                entry_note = str(entry["note"]) if isinstance(entry.get("note"), str) else note
                scope_val = (
                    TrustScope.INCLUDES_MAY_CONTAIN
                    if raw_inc or explicit_level is AllergenLevel.MAY_CONTAIN
                    else TrustScope.UNKNOWN_ONLY
                )
                for raw_code in raw_codes:
                    try:
                        code = Eu14Allergen(raw_code)
                    except ValueError as exc:
                        raise ServiceError(
                            "safety.invalid_import_file",
                            f"Entry #{idx} has invalid EU-14 allergen code: {raw_code!r}",
                        ) from exc
                    validated.append(
                        (sku_id, sku.gtin, code, explicit_level, scope_val, entry_note)
                    )

            trusted_records: list[dict[str, object]] = []
            with self._db.transaction():
                for sku_id, sku_gtin, code, explicit_level, scope_val, entry_note in validated:
                    if explicit_level is not None:
                        record_human_allergen_attestation(
                            self._db,
                            household_id=self.household_id,
                            sku_id=sku_id,
                            eu14_code=code,
                            level=explicit_level,
                            gtin_at_observation=sku_gtin,
                            confirmed_via="local_cli",
                            now=now,
                        )
                    grant_trusted_sku(
                        self._db,
                        household_id=self.household_id,
                        sku_id=sku_id,
                        eu14_code=code,
                        basis=TrustBasis.HUMAN_CONFIRMED,
                        trust_scope=scope_val,
                        gtin_at_grant=sku_gtin,
                        now=now,
                        note=entry_note,
                    )
                    trusted_records.append(
                        {
                            "sku_id": int(sku_id),
                            "eu14_code": code.value,
                            "trust_scope": scope_val.value,
                            "gtin": sku_gtin,
                            "trusted": True,
                        }
                    )
            granted = len(trusted_records)
            return {
                "granted": granted,
                "count": granted,
                "skipped": 0,
                "trusted": trusted_records,
                "path": str(candidates_path),
            }

        return await self._guards.run_mutating(
            actor="cli",
            scope="local_cli",
            tool_or_job="safety.trust_from_import",
            handler=_run,
            allow_when_kill_switched=True,
        )

    async def relax_hard_rule(
        self,
        *,
        authority: PrincipalAuthority,
        rule_id: str,
        action: Literal["close", "downgrade_soft", "allow_may_contain"],
        reason: str | None = None,
    ) -> dict[str, object]:
        """Local-CLI-only relaxation or closure of a hard household rule (Spec 02 §1.8)."""
        if authority != "local_cli":
            raise ServiceError(
                "safety.local_cli_required",
                "Relaxing or closing a hard rule requires local CLI (`skafferi safety rule-relax`)",
            )

        async def _run(now: datetime, _on: date, _limits: object) -> dict[str, object]:
            existing = get_active_rule(self._db, self.household_id, rule_id)
            if existing is None:
                raise ServiceError("rule.not_found", f"Active rule {rule_id!r} not found")
            if action == "close":
                close_household_rule(
                    self._db, household_id=self.household_id, rule_id=rule_id, now=now
                )
                return {"rule_id": rule_id, "action": "closed"}
            new_severity: Literal["hard", "soft"] = (
                "soft" if action == "downgrade_soft" else existing.severity
            )
            new_allow_may = True if action == "allow_may_contain" else existing.allow_may_contain
            upsert_household_rule(
                self._db,
                household_id=self.household_id,
                rule_id=existing.rule_id,
                kind=cast(Literal["exclude", "prefer", "require", "limit"], existing.kind),
                pattern=existing.pattern,
                match_on=cast(
                    Literal["eu14", "name", "concept", "dept", "dinner_kind", "recipe"],
                    existing.match_on,
                ),
                eu14_code=existing.eu14_code,
                severity=new_severity,
                allow_may_contain=new_allow_may,
                max_per_week=existing.max_per_week,
                weekday=existing.weekday,
                member_id=existing.member_id,
                reason=reason or existing.reason,
                source="stated",
                now=now,
            )
            return {
                "rule_id": rule_id,
                "action": action,
                "severity": new_severity,
                "allow_may_contain": new_allow_may,
            }

        return await self._guards.run_mutating(
            actor="cli",
            scope="local_cli",
            tool_or_job="safety.rule_relax",
            handler=_run,
            args_for_hash={"rule_id": rule_id, "action": action},
            allow_when_kill_switched=True,
        )

    async def remember_fact(
        self,
        *,
        subject: str,
        predicate: str,
        value: str,
        confidence: float = 0.8,
        actor: Literal["mcp", "scheduler", "cli", "system"] = "mcp",
        scope: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        if not subject.strip() or not predicate.strip() or not value.strip():
            raise ServiceError("fact.invalid", "subject, predicate, and value must be non-empty")

        async def _run(now: datetime, _on: date, _limits: object) -> dict[str, object]:
            fact_id = insert_fact(
                self._db,
                household_id=self.household_id,
                subject=subject,
                predicate=predicate,
                value=value,
                source="stated",
                confidence=confidence,
                now=now,
            )
            return {"fact_id": fact_id, "subject": subject, "predicate": predicate, "value": value}

        return await self._guards.run_mutating(
            actor=actor,
            scope=scope,
            tool_or_job="remember_fact",
            handler=_run,
            args_for_hash={"subject": subject, "predicate": predicate, "value": value},
            idempotency_key=idempotency_key,
        )

    async def manage_schedule_override(
        self,
        *,
        target_delivery_on: date | None = None,
        horizon_days: int | None = None,
        hold_automation_until: date | None = None,
        reason: str | None = None,
        close: bool = False,
        actor: Literal["mcp", "scheduler", "cli", "system"] = "mcp",
        scope: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        """Set or clear a one-off order/delivery schedule offset in household_settings."""
        if not close and target_delivery_on is None:
            raise ServiceError(
                "schedule.target_required",
                "target_delivery_on is required unless close=True",
            )
        if horizon_days is not None and not (1 <= horizon_days <= 21):
            raise ServiceError(
                "schedule.invalid_horizon",
                "horizon_days must be between 1 and 21",
            )

        async def _run(now: datetime, on: date, _limits: object) -> dict[str, object]:
            if close:
                closed = close_household_setting(
                    self._db,
                    household_id=self.household_id,
                    key=ORDER_SCHEDULE_OVERRIDE_KEY,
                    now=now,
                )
                return {"active": False, "closed": closed}

            if target_delivery_on is None:
                raise ServiceError(
                    "schedule.target_required",
                    "target_delivery_on is required unless close=True",
                )
            if target_delivery_on < on:
                raise ServiceError(
                    "schedule.past_date",
                    f"target_delivery_on ({target_delivery_on.isoformat()}) "
                    f"cannot be before today ({on.isoformat()})",
                )
            if (target_delivery_on - on).days > 60:
                raise ServiceError(
                    "schedule.too_far",
                    "target_delivery_on cannot be more than 60 days ahead",
                )

            eff_hold: date | None
            if hold_automation_until is not None:
                if hold_automation_until > target_delivery_on:
                    raise ServiceError(
                        "schedule.invalid_hold_until",
                        "hold_automation_until cannot be after target_delivery_on",
                    )
                eff_hold = hold_automation_until
            elif (target_delivery_on - on).days > 2:
                eff_hold = target_delivery_on - timedelta(days=2)
            else:
                eff_hold = None

            cleaned_reason = reason.strip() if isinstance(reason, str) and reason.strip() else None
            payload: dict[str, object] = {
                "target_delivery_on": target_delivery_on.isoformat(),
                "horizon_days": horizon_days,
                "hold_automation_until": eff_hold.isoformat() if eff_hold is not None else None,
                "reason": cleaned_reason,
                "set_on": on.isoformat(),
            }
            upsert_household_setting(
                self._db,
                household_id=self.household_id,
                key=ORDER_SCHEDULE_OVERRIDE_KEY,
                value=payload,
                provenance=Provenance.STATED,
                source="cli" if actor == "cli" else "mcp",
                now=now,
            )
            stored = StoredScheduleOverride(
                target_delivery_on=target_delivery_on,
                horizon_days=horizon_days,
                hold_automation_until=eff_hold,
                reason=cleaned_reason,
                set_on=on,
            )
            return {"active": True, **stored.to_dict(on=on)}

        return await self._guards.run_mutating(
            actor=actor,
            scope=scope,
            tool_or_job="manage_schedule_override",
            handler=_run,
            args_for_hash={
                "target_delivery_on": (
                    target_delivery_on.isoformat() if target_delivery_on is not None else None
                ),
                "horizon_days": horizon_days,
                "hold_automation_until": (
                    hold_automation_until.isoformat() if hold_automation_until is not None else None
                ),
                "reason": reason,
                "close": close,
            },
            idempotency_key=idempotency_key,
        )

    async def ask_human(
        self,
        *,
        question_text: str,
        subject: str | None = None,
        options: Sequence[str] = (),
        expected_value_minor: int = 0,
        expires_in_days: int = 14,
        actor: Literal["mcp", "scheduler", "cli", "system"] = "mcp",
        scope: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        if not question_text.strip():
            raise ServiceError("question.empty", "question_text must be non-empty")

        async def _run(now: datetime, _on: date, _limits: object) -> dict[str, object]:
            q = create_question(
                self._db,
                household_id=self.household_id,
                subject=subject,
                question_text=question_text.strip(),
                currency=self._currency,
                options=options,
                expected_value_minor=expected_value_minor,
                expires_at=now + timedelta(days=max(1, expires_in_days)),
                now=now,
            )
            fp = hashlib.sha256(f"q:{q.question_id}:{q.question_text}".encode()).hexdigest()[:24]
            upsert_inbox_item(
                self._db,
                household_id=self.household_id,
                item_id=f"question:{q.question_id}",
                fingerprint=fp,
                level="info",
                kind="question",
                notify_tag=f"skafferi-q-{q.question_id}",
                error_code=None,
                now=now,
            )
            return {"question_id": q.question_id, "status": q.status}

        return await self._guards.run_mutating(
            actor=actor,
            scope=scope,
            tool_or_job="ask_human",
            handler=_run,
            args_for_hash={"subject": subject, "question_text": question_text},
            idempotency_key=idempotency_key,
        )

    async def answer_question(
        self,
        *,
        authority: PrincipalAuthority,
        question_id: int,
        answer: str,
        answered_by: str = "household",
        actor: Literal["mcp", "scheduler", "cli", "system"] = "mcp",
        scope: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        """Answer a preference/stocktake/dinner question; refuses MCP allergen trust grants."""
        q = get_question(self._db, self.household_id, question_id)
        if q is None:
            raise ServiceError("question.not_found", f"Question {question_id} not found")
        if q.status != "open":
            raise ServiceError("question.not_open", f"Question {question_id} is {q.status}")

        is_allergen_ask = bool(
            (q.subject and q.subject.startswith("allergen:"))
            or (q.reason_code and q.reason_code.startswith("allergen."))
        )
        if is_allergen_ask and authority != "local_cli":
            sku_hint = q.params.get("sku_id", "<sku_id>")
            code_hint = q.params.get("eu14_code", "<code>")
            raise ServiceError(
                "safety.local_cli_required",
                f"Allergen confirmation cannot be attested over MCP; run locally: "
                f"`skafferi safety trust {sku_hint} --eu14 {code_hint}`",
                details={
                    "question_id": question_id,
                    "cli_command": f"skafferi safety trust {sku_hint} --eu14 {code_hint}",
                },
            )

        async def _run(now: datetime, _on: date, _limits: object) -> dict[str, object]:
            updated = answer_question_row(
                self._db,
                household_id=self.household_id,
                question_id=question_id,
                answer=answer.strip(),
                answered_by=answered_by,
                now=now,
            )
            return {
                "question_id": question_id,
                "answered": updated,
                "answer": answer.strip(),
            }

        return await self._guards.run_mutating(
            actor=actor,
            scope=scope,
            tool_or_job="answer_question",
            handler=_run,
            args_for_hash={"question_id": question_id, "answer": answer.strip()},
            idempotency_key=idempotency_key,
        )

    async def cannot_do_yet(
        self,
        *,
        words: str,
        missing: str,
        gap_class: str = "unsupported_instruction",
        actor: Literal["mcp", "scheduler", "cli", "system"] = "mcp",
        scope: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        async def _run(now: datetime, _on: date, _limits: object) -> dict[str, object]:
            fid = insert_feedback_row(
                self._db,
                household_id=self.household_id,
                channel="mcp" if actor == "mcp" else actor,
                author=scope,
                anchor_kind="gap",
                anchor_id=gap_class,
                words=words.strip(),
                status="open",
                missing=missing.strip(),
                gap_class=gap_class,
                now=now,
            )
            return {"feedback_id": fid, "gap_class": gap_class, "recorded": True}

        return await self._guards.run_mutating(
            actor=actor,
            scope=scope,
            tool_or_job="cannot_do_yet",
            handler=_run,
            args_for_hash={"words": words, "missing": missing, "gap_class": gap_class},
            idempotency_key=idempotency_key,
        )

    async def ingest_receipt(
        self,
        *,
        store_key: StoreKey,
        detail: ProviderPurchaseDetail,
        actor: Literal["mcp", "scheduler", "cli", "system"] = "cli",
    ) -> ReceiptIngestResult:
        """Ingest one physical receipt under strict stock_only isolation."""

        async def _run(now: datetime, _on: date, _limits: object) -> ReceiptIngestResult:
            ensure_receipt_store(
                self._db,
                store_key=store_key,
                display_name=str(store_key).replace("_", " ").title(),
                currency=self._currency,
                now=now,
            )
            return ingest_receipt_detail(
                self._db,
                household_id=self.household_id,
                store_key=store_key,
                detail=detail,
                now=now,
            )

        return await self._guards.run_mutating(
            actor=actor,
            scope="local_cli" if actor == "cli" else None,
            tool_or_job="ingest_receipt",
            handler=_run,
            allow_when_kill_switched=True,
        )

    async def run_enrichment(
        self,
        *,
        limit: int = 50,
        actor: Literal["mcp", "scheduler", "cli", "system"] = "scheduler",
    ) -> dict[str, object]:
        """Run optional Kassal.app enrichment; skips cleanly with zero errors if unconfigured."""
        if not self._enricher_enabled or self._enricher is None or self._enricher.enricher is None:
            return {
                "skipped": True,
                "reason": "enricher_not_configured",
                "candidates_considered": 0,
                "enriched": 0,
                "not_found": 0,
                "revoked_count": 0,
            }
        enricher_facet = self._enricher.enricher

        async def _run(now: datetime, _on: date, _limits: object) -> EnrichmentBatchSummary:
            return await run_enrichment_batch(
                self._db,
                household_id=self.household_id,
                enricher=enricher_facet,
                now=now,
                limit=limit,
            )

        summary = await self._guards.run_mutating(
            actor=actor,
            scope=None,
            tool_or_job="enrich",
            handler=_run,
            allow_when_kill_switched=True,
        )
        return {
            "skipped": False,
            "candidates_considered": summary.candidates_considered,
            "enriched": summary.enriched,
            "not_found": summary.not_found,
            "revoked_count": summary.revoked_count,
        }

    async def apply_household_toml(
        self,
        *,
        authority: PrincipalAuthority,
        path: Path,
        dry_run: bool = False,
    ) -> dict[str, object]:
        """Diff and apply household.toml without touching MCP/CLI rows (Spec 01 §3.4)."""
        if authority != "local_cli":
            raise ServiceError(
                "safety.local_cli_required",
                "`skafferi household apply` requires local CLI authority",
            )
        parsed = load_household_toml(path)
        file_sha = hashlib.sha256(path.read_bytes()).hexdigest()

        existing_members = {
            str(m["member_id"]): m
            for m in list_active_members(self._db, self.household_id)
            if m["source"] == "household_toml"
        }
        existing_rules = {
            r.rule_id: r
            for r in list_active_rules(self._db, self.household_id)
            if r.source == "household_toml"
        }
        existing_meals = {
            str(m["meal_id"]): m
            for m in list_active_recurring_meals(self._db, self.household_id)
            if m["source"] == "household_toml"
        }

        wanted_member_ids = {m.member_id for m in parsed.members}
        wanted_rule_ids = {a.id for a in parsed.allergies}
        wanted_meal_ids = {rm.id for rm in parsed.recurring_meals}

        summary: dict[str, object] = {
            "dry_run": dry_run,
            "sha256": file_sha,
            "members_upserted": len(parsed.members),
            "members_closed": len(set(existing_members) - wanted_member_ids),
            "rules_upserted": len(parsed.allergies),
            "rules_closed": len(set(existing_rules) - wanted_rule_ids),
            "recurring_meals_upserted": len(parsed.recurring_meals),
            "recurring_meals_closed": len(set(existing_meals) - wanted_meal_ids),
        }
        if dry_run:
            return summary

        async def _run(now: datetime, _on: date, _limits: object) -> dict[str, object]:
            if parsed.settings.dinners_per_week is not None:
                upsert_household_setting(
                    self._db,
                    household_id=self.household_id,
                    key="dinners_per_week",
                    value=parsed.settings.dinners_per_week,
                    provenance=Provenance.STATED,
                    source="household_toml",
                    now=now,
                )
            if parsed.settings.budget_target is not None:
                target_money = Money.from_decimal(parsed.settings.budget_target, self._currency)
                upsert_household_setting(
                    self._db,
                    household_id=self.household_id,
                    key="budget_target_minor",
                    value=target_money.amount_minor,
                    provenance=Provenance.STATED,
                    source="household_toml",
                    now=now,
                )

            # Close removed rules BEFORE closing removed members (member RESTRICT check).
            for rid in sorted(set(existing_rules) - wanted_rule_ids):
                close_household_rule(
                    self._db,
                    household_id=self.household_id,
                    rule_id=rid,
                    now=now,
                    allow_hard_mutation=True,
                )

            for m in parsed.members:
                upsert_household_member(
                    self._db,
                    household_id=self.household_id,
                    member_id=m.member_id,
                    label=m.label or m.member_id,
                    role=m.role,
                    birth_year=m.birth_year,
                    portion_factor=m.portion_factor,
                    diet=m.diet,
                    source="household_toml",
                    now=now,
                )
            for mid in sorted(set(existing_members) - wanted_member_ids):
                close_household_member(
                    self._db, household_id=self.household_id, member_id=mid, now=now
                )

            for a in parsed.allergies:
                eu_code = Eu14Allergen(a.pattern) if a.match_on == "eu14" else None
                upsert_household_rule(
                    self._db,
                    household_id=self.household_id,
                    rule_id=a.id,
                    kind=a.kind,
                    pattern=a.pattern,
                    match_on=a.match_on,
                    eu14_code=eu_code,
                    severity=a.severity,
                    allow_may_contain=a.allow_may_contain,
                    max_per_week=a.max_per_week,
                    member_id=a.member_id,
                    reason=a.reason,
                    source="household_toml",
                    now=now,
                    allow_hard_mutation=True,
                )

            for rm in parsed.recurring_meals:
                upsert_recurring_meal(
                    self._db,
                    household_id=self.household_id,
                    meal_id=rm.id,
                    name=rm.title,
                    per_weekday={str(rm.weekday): rm.title},
                    source="household_toml",
                    now=now,
                )
            for meal_id in sorted(set(existing_meals) - wanted_meal_ids):
                close_recurring_meal(
                    self._db, household_id=self.household_id, meal_id=meal_id, now=now
                )

            upsert_household_setting(
                self._db,
                household_id=self.household_id,
                key="household_toml_sha256",
                value=file_sha,
                provenance=Provenance.STATED,
                source="household_toml",
                now=now,
            )
            return summary

        return await self._guards.run_mutating(
            actor="cli",
            scope="local_cli",
            tool_or_job="household.apply",
            handler=_run,
            allow_when_kill_switched=True,
        )
