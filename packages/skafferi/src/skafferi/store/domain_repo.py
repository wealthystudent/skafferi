# SPDX-License-Identifier: Apache-2.0

"""SQLite repositories for household, presence, inventory, meals, inbox, and learning."""

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from typing import Final, Literal, cast

from skafferi.clock import format_utc, parse_utc
from skafferi.identity.allergens import AllergenLevel, Eu14Allergen, TrustBasis, TrustScope
from skafferi.identity.household import Provenance
from skafferi.identity.ids import HouseholdId, ItemId, SkuId, StoreKey
from skafferi.identity.quantity import Dimension
from skafferi.inventory.models import (
    PantryEntry,
    PantryUsage,
    PolicyKind,
    ProductPolicy,
    SubstitutionRule,
)
from skafferi.presence.calendar import CalendarEvent, ClassifiedBy, EventClassification, TimeWindow
from skafferi.presence.models import MemberRole, Occasion, SlotSource
from skafferi.store.db import Database, DatabaseError
from skafferi.store.sql import (
    SQL_CALENDAR_EVENT_CLASSIFY,
    SQL_CALENDAR_EVENT_GET,
    SQL_CALENDAR_EVENT_LIST_WINDOW,
    SQL_CALENDAR_EVENT_TOMBSTONE,
    SQL_CALENDAR_EVENT_UPDATE_KEEP_CLASS,
    SQL_CALENDAR_EVENT_UPDATE_RESET_CLASS,
    SQL_CALENDAR_EVENT_UPSERT_NEW,
    SQL_CALENDAR_UNCLASSIFIED_OVERLAP,
    SQL_DINNER_PAGES_GET,
    SQL_DINNER_PAGES_UPSERT,
    SQL_DINNER_PLAN_GET,
    SQL_DINNER_PLAN_LATEST_UPDATED_FOR_CYCLE,
    SQL_DINNER_PLAN_LIST_CYCLE,
    SQL_DINNER_PLAN_LIST_RANGE,
    SQL_DINNER_PLAN_UPDATE_RATING,
    SQL_DINNER_PLAN_UPDATE_STATUS,
    SQL_DINNER_PLAN_UPSERT,
    SQL_DINNER_PLAN_WITH_RECIPE_GET,
    SQL_DINNER_PLAN_WITH_RECIPES_CYCLE,
    SQL_DINNER_PLAN_WITH_RECIPES_RANGE,
    SQL_FACTS_INSERT,
    SQL_FACTS_LIST_ACTIVE,
    SQL_FACTS_SUPERSEDE,
    SQL_FEEDBACK_GET,
    SQL_FEEDBACK_INSERT,
    SQL_HOUSEHOLD_GET,
    SQL_HOUSEHOLD_MEMBER_CLOSE,
    SQL_HOUSEHOLD_MEMBER_INSERT,
    SQL_HOUSEHOLD_MEMBER_LIST_ACTIVE,
    SQL_HOUSEHOLD_RULES_CLOSE,
    SQL_HOUSEHOLD_RULES_COUNT_FOR_MEMBER,
    SQL_HOUSEHOLD_RULES_GET_ACTIVE,
    SQL_HOUSEHOLD_RULES_INSERT,
    SQL_HOUSEHOLD_RULES_LIST_ACTIVE,
    SQL_HOUSEHOLD_SETTING_CLOSE,
    SQL_HOUSEHOLD_SETTING_GET_ACTIVE,
    SQL_HOUSEHOLD_SETTING_INSERT,
    SQL_HOUSEHOLD_SETTING_LIST_ACTIVE,
    SQL_HOUSEHOLD_SKU_ALLERGEN_INSERT,
    SQL_HOUSEHOLD_TRUSTED_SKU_INSERT,
    SQL_HOUSEHOLD_TRUSTED_SKU_LIST_ACTIVE,
    SQL_HOUSEHOLD_TRUSTED_SKU_REVOKE,
    SQL_HOUSEHOLD_UPSERT,
    SQL_IMPLICIT_SIGNALS_GET_BY_ANCHOR,
    SQL_IMPLICIT_SIGNALS_INSERT,
    SQL_IMPLICIT_SIGNALS_LATEST_PANTRY_REV,
    SQL_IMPLICIT_SIGNALS_LIST_BY_KINDS,
    SQL_IMPLICIT_SIGNALS_LIST_LATEST_BY_KIND,
    SQL_IMPLICIT_SIGNALS_LIST_RECENT,
    SQL_INBOX_CLAIM_THREAD,
    SQL_INBOX_COUNT_NOTIFIED_SINCE,
    SQL_INBOX_ERROR_DEDUP,
    SQL_INBOX_GET,
    SQL_INBOX_ITEM_UPSERT,
    SQL_INBOX_LIST_OPEN,
    SQL_INBOX_MARK_NOTIFIED,
    SQL_INBOX_RESOLVE,
    SQL_LEARNED_LESSONS_GET,
    SQL_LEARNED_LESSONS_INSERT,
    SQL_LEARNED_LESSONS_LIST_UNSHOWN,
    SQL_LEARNED_LESSONS_MARK_SHOWN,
    SQL_LEARNED_LESSONS_MARK_UNDONE,
    SQL_LEARNING_POSTERIORS_LIST,
    SQL_LEARNING_POSTERIORS_UPSERT,
    SQL_MESSAGES_INSERT,
    SQL_MESSAGES_LIST_RECENT,
    SQL_PANTRY_CONFIRM_UPSERT,
    SQL_PANTRY_GET,
    SQL_PANTRY_LATEST_UPDATED,
    SQL_PANTRY_LIST_ALL,
    SQL_PANTRY_USAGE_GET,
    SQL_PANTRY_USAGE_LIST_ALL,
    SQL_PANTRY_USAGE_UPSERT,
    SQL_POLL_STATE_LIST_FOR_HOUSEHOLD,
    SQL_PRESENCE_SLOTS_AS_OF,
    SQL_PRESENCE_SLOTS_CLOSE_ACTIVE,
    SQL_PRESENCE_SLOTS_INSERT,
    SQL_PRESENCE_SLOTS_LIST_ACTIVE_RANGE,
    SQL_PRODUCT_POLICY_CLOSE,
    SQL_PRODUCT_POLICY_CLOSE_BY_CONCEPT,
    SQL_PRODUCT_POLICY_CLOSE_BY_SKU,
    SQL_PRODUCT_POLICY_INSERT,
    SQL_PRODUCT_POLICY_LIST_ACTIVE,
    SQL_QUESTIONS_ANSWER,
    SQL_QUESTIONS_EXPIRE,
    SQL_QUESTIONS_GET,
    SQL_QUESTIONS_INSERT,
    SQL_QUESTIONS_LIST_OPEN,
    SQL_QUESTIONS_MARK_ASKED,
    SQL_RECIPES_DECREMENT_USED,
    SQL_RECIPES_GET,
    SQL_RECIPES_GET_BY_IDS,
    SQL_RECIPES_INCREMENT_USED,
    SQL_RECIPES_SEARCH,
    SQL_RECIPES_UPDATE_LIKED,
    SQL_RECIPES_UPSERT,
    SQL_RECONCILIATIONS_GET_CYCLE,
    SQL_RECONCILIATIONS_INSERT,
    SQL_RECURRING_MEALS_CLOSE,
    SQL_RECURRING_MEALS_INSERT,
    SQL_RECURRING_MEALS_LIST_ACTIVE,
    SQL_RETRO_SCORECARDS_LIST_RECENT,
    SQL_RETRO_SCORECARDS_UPSERT,
    SQL_SUBSTITUTIONS_CLOSE_FROM,
    SQL_SUBSTITUTIONS_INSERT,
    SQL_SUBSTITUTIONS_LIST_ACTIVE,
    SQL_WRITTEN_RECIPES_LATEST_FOR_RECIPE,
    SQL_WRITTEN_RECIPES_UPSERT,
)

THREAD_ID_RE: Final = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_PROVENANCE_RANK: Final[dict[str, Provenance]] = {
    "default": Provenance.DEFAULT,
    "inferred": Provenance.INFERRED,
    "observed": Provenance.OBSERVED,
    "stated": Provenance.STATED,
}
_PROVENANCE_NAME: Final[dict[Provenance, str]] = {
    Provenance.DEFAULT: "default",
    Provenance.INFERRED: "inferred",
    Provenance.OBSERVED: "observed",
    Provenance.STATED: "stated",
}


@dataclass(frozen=True, slots=True)
class StoredCalendarEvent:
    source_key: str
    uid: str
    summary: str
    summary_sha256: str
    starts_at: datetime
    ends_at: datetime
    all_day: bool
    classification: EventClassification | None
    classified_by: ClassifiedBy | None
    classified_at: datetime | None
    affects_dinner: bool
    guests_adults: int
    guests_children: int
    confidence: float | None
    last_seen_at: datetime
    tombstoned_at: datetime | None
    max_prep_minutes: int | None = None
    dinner_needed: bool | None = None
    missing_adults: int = 0
    missing_children: int = 0


@dataclass(frozen=True, slots=True)
class StoredInboxItem:
    household_id: HouseholdId
    item_id: str
    fingerprint: str
    level: Literal["info", "warning", "error"]
    kind: str
    notify_tag: str
    error_code: str | None
    first_seen_at: datetime
    claimed_at: datetime | None
    notified_at: datetime | None
    ignored_at: datetime | None
    opened_at: datetime | None
    resolved_at: datetime | None
    thread_id: str | None


@dataclass(frozen=True, slots=True)
class StoredQuestion:
    question_id: int
    subject: str | None
    reason_code: str | None
    params: Mapping[str, object]
    question_text: str
    options: tuple[str, ...]
    expected_value_minor: int
    currency: str
    status: str
    answer: str | None
    answered_by: str | None
    answered_at: datetime | None
    asked_via: str | None
    asked_at: datetime | None
    expires_at: datetime | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class StoredHouseholdRule:
    version_id: int
    rule_id: str
    kind: str
    pattern: str
    match_on: str
    eu14_code: Eu14Allergen | None
    severity: Literal["hard", "soft"]
    allow_may_contain: bool
    max_per_week: int | None
    weekday: int | None
    member_id: str | None
    reason: str | None
    source: str
    effective_from: datetime


@dataclass(frozen=True, slots=True)
class StoredRecipe:
    recipe_id: str
    source: str
    store_ref: str | None
    title: str
    url: str | None
    provider_name: str | None
    prep_minutes: int | None
    ingredients: tuple[dict[str, object], ...]
    kinds: tuple[str, ...]
    base_portions: float | None
    default_portions: float | None
    store_list_ref: str | None
    lead: str | None
    steps: tuple[str, ...]
    tips: tuple[str, ...]
    difficulty: str | None
    image_url: str | None
    times_used: int
    last_used_on: date | None
    liked: int | None


@dataclass(frozen=True, slots=True)
class StoredDinnerPlanRow:
    plan_date: date
    cycle_anchor_on: date
    recipe_id: str | None
    status: str
    rationale_json: str | None
    portions: float | None
    adjustments_json: str | None
    chosen_by: str | None
    rating: str | None
    created_at: datetime
    updated_at: datetime


def ensure_household_row(
    db: Database,
    *,
    household_id: HouseholdId,
    timezone: str,
    locale: str,
    currency: str,
    now: datetime,
    display_name: str | None = None,
) -> None:
    """Ensure the household row exists and matches authoritative config.toml timezone/locale."""
    existing = db.connection.execute(SQL_HOUSEHOLD_GET, (str(household_id),)).fetchone()
    if existing is not None:
        existing_currency = str(existing[4])
        if existing_currency != currency:
            raise DatabaseError(
                f"Household {household_id!r} currency mismatch: DB has {existing_currency!r}, "
                f"config.toml has {currency!r}"
            )
    now_iso = format_utc(now)
    created_iso = str(existing[7]) if existing is not None else now_iso
    with db.transaction() as conn:
        conn.execute(
            SQL_HOUSEHOLD_UPSERT,
            (
                str(household_id),
                display_name,
                timezone,
                locale,
                currency,
                None,
                None,
                created_iso,
                now_iso,
            ),
        )


def upsert_household_setting(
    db: Database,
    *,
    household_id: HouseholdId,
    key: str,
    value: object,
    provenance: Provenance,
    source: Literal["bootstrap", "mcp", "cli", "household_toml", "provider", "v1_import"],
    now: datetime,
) -> bool:
    """Write an effective-dated household_setting enforcing F21 provenance monotonicity."""
    now_iso = format_utc(now)
    val_json = json.dumps(value, ensure_ascii=False, sort_keys=True)
    existing = db.connection.execute(
        SQL_HOUSEHOLD_SETTING_GET_ACTIVE, (str(household_id), key)
    ).fetchone()
    if existing is not None:
        existing_prov = _PROVENANCE_RANK.get(str(existing[4]), Provenance.DEFAULT)
        if provenance < existing_prov:
            return False
        if str(existing[3]) == val_json and provenance == existing_prov:
            return False

    with db.transaction() as conn:
        conn.execute(SQL_HOUSEHOLD_SETTING_CLOSE, (now_iso, str(household_id), key))
        conn.execute(
            SQL_HOUSEHOLD_SETTING_INSERT,
            (
                str(household_id),
                key,
                val_json,
                _PROVENANCE_NAME[provenance],
                source,
                now_iso,
                now_iso,
            ),
        )
    return True


ORDER_SCHEDULE_OVERRIDE_KEY: Final[str] = "order_schedule_override"


@dataclass(frozen=True, slots=True)
class StoredScheduleOverride:
    """One-off household order/delivery schedule offset stored in household_settings."""

    target_delivery_on: date
    horizon_days: int | None
    hold_automation_until: date | None
    reason: str | None
    set_on: date | None

    def is_automation_deferred(self, on: date) -> bool:
        return self.hold_automation_until is not None and on < self.hold_automation_until

    def to_dict(self, *, on: date) -> dict[str, object]:
        return {
            "target_delivery_on": self.target_delivery_on.isoformat(),
            "horizon_days": self.horizon_days,
            "hold_automation_until": (
                self.hold_automation_until.isoformat()
                if self.hold_automation_until is not None
                else None
            ),
            "reason": self.reason,
            "set_on": self.set_on.isoformat() if self.set_on is not None else None,
            "automation_deferred": self.is_automation_deferred(on),
        }


def close_household_setting(
    db: Database,
    *,
    household_id: HouseholdId,
    key: str,
    now: datetime,
) -> bool:
    """Close an active household_setting row if present."""
    existing = db.connection.execute(
        SQL_HOUSEHOLD_SETTING_GET_ACTIVE, (str(household_id), key)
    ).fetchone()
    if existing is None:
        return False
    now_iso = format_utc(now)
    with db.transaction() as conn:
        conn.execute(SQL_HOUSEHOLD_SETTING_CLOSE, (now_iso, str(household_id), key))
    return True


def parse_schedule_override_value(
    raw: object,
    *,
    on: date,
) -> StoredScheduleOverride | None:
    """Parse an active schedule override value from household_settings without extra SQL."""
    if not isinstance(raw, Mapping):
        return None
    raw_target = raw.get("target_delivery_on")
    if not isinstance(raw_target, str) or not raw_target:
        return None
    try:
        target_on = date.fromisoformat(raw_target)
    except ValueError:
        return None
    if on > target_on:
        return None

    raw_horizon = raw.get("horizon_days")
    horizon_days: int | None = None
    if (
        isinstance(raw_horizon, int)
        and not isinstance(raw_horizon, bool)
        and 1 <= raw_horizon <= 21
    ):
        horizon_days = raw_horizon

    hold_until: date | None = None
    raw_hold = raw.get("hold_automation_until")
    if isinstance(raw_hold, str) and raw_hold:
        try:
            hold_until = date.fromisoformat(raw_hold)
        except ValueError:
            hold_until = None

    set_on: date | None = None
    raw_set = raw.get("set_on")
    if isinstance(raw_set, str) and raw_set:
        try:
            set_on = date.fromisoformat(raw_set)
        except ValueError:
            set_on = None

    raw_reason = raw.get("reason")
    reason = str(raw_reason).strip() if isinstance(raw_reason, str) and raw_reason.strip() else None

    return StoredScheduleOverride(
        target_delivery_on=target_on,
        horizon_days=horizon_days,
        hold_automation_until=hold_until,
        reason=reason,
        set_on=set_on,
    )


def get_active_schedule_override(
    db: Database,
    household_id: HouseholdId,
    *,
    on: date,
) -> StoredScheduleOverride | None:
    """Return active non-expired schedule override for `on`, or None."""
    row = db.connection.execute(
        SQL_HOUSEHOLD_SETTING_GET_ACTIVE, (str(household_id), ORDER_SCHEDULE_OVERRIDE_KEY)
    ).fetchone()
    if row is None:
        return None
    try:
        raw = json.loads(str(row[3]))
    except ValueError:
        return None
    return parse_schedule_override_value(raw, on=on)


def list_active_settings(db: Database, household_id: HouseholdId) -> dict[str, object]:
    rows = db.connection.execute(SQL_HOUSEHOLD_SETTING_LIST_ACTIVE, (str(household_id),)).fetchall()
    return {str(r[0]): json.loads(str(r[1])) for r in rows}


def list_active_members(db: Database, household_id: HouseholdId) -> tuple[dict[str, object], ...]:
    rows = db.connection.execute(SQL_HOUSEHOLD_MEMBER_LIST_ACTIVE, (str(household_id),)).fetchall()
    return tuple(
        {
            "version_id": int(r[0]),
            "member_id": str(r[1]),
            "label": str(r[2]),
            "role": str(r[3]),
            "birth_year": int(r[4]) if r[4] is not None else None,
            "portion_factor": float(r[5]),
            "diet": json.loads(str(r[7])),
            "source": str(r[8]),
        }
        for r in rows
    )


def upsert_household_member(
    db: Database,
    *,
    household_id: HouseholdId,
    member_id: str,
    label: str,
    role: MemberRole,
    birth_year: int | None,
    portion_factor: float,
    diet: Sequence[str],
    source: Literal["stated", "household_toml", "v1_import"],
    now: datetime,
) -> None:
    now_iso = format_utc(now)
    with db.transaction() as conn:
        conn.execute(SQL_HOUSEHOLD_MEMBER_CLOSE, (now_iso, str(household_id), member_id))
        conn.execute(
            SQL_HOUSEHOLD_MEMBER_INSERT,
            (
                str(household_id),
                member_id,
                label,
                role,
                birth_year,
                portion_factor,
                None,
                json.dumps(list(diet), ensure_ascii=False),
                source,
                now_iso,
                now_iso,
            ),
        )


def close_household_member(
    db: Database,
    *,
    household_id: HouseholdId,
    member_id: str,
    now: datetime,
) -> None:
    """Retire a household member, enforcing RESTRICT if active rules reference member_id."""
    cnt_row = db.connection.execute(
        SQL_HOUSEHOLD_RULES_COUNT_FOR_MEMBER, (str(household_id), member_id)
    ).fetchone()
    if cnt_row is not None and int(cnt_row[0]) > 0:
        raise DatabaseError(
            f"Cannot retire member {member_id!r}: {int(cnt_row[0])} active rule(s) reference it"
        )
    with db.transaction() as conn:
        conn.execute(SQL_HOUSEHOLD_MEMBER_CLOSE, (format_utc(now), str(household_id), member_id))


def _row_to_rule(r: tuple[object, ...]) -> StoredHouseholdRule:
    return StoredHouseholdRule(
        version_id=int(str(r[0])),
        rule_id=str(r[2]),
        kind=str(r[3]),
        pattern=str(r[4]),
        match_on=str(r[5]),
        eu14_code=Eu14Allergen(str(r[6])) if r[6] is not None else None,
        severity=cast(Literal["hard", "soft"], str(r[7])),
        allow_may_contain=bool(int(str(r[8]))),
        max_per_week=int(str(r[9])) if r[9] is not None else None,
        weekday=int(str(r[10])) if r[10] is not None else None,
        member_id=str(r[11]) if r[11] is not None else None,
        reason=str(r[12]) if r[12] is not None else None,
        source=str(r[13]),
        effective_from=parse_utc(str(r[14])),
    )


def list_active_rules(db: Database, household_id: HouseholdId) -> tuple[StoredHouseholdRule, ...]:
    rows = db.connection.execute(SQL_HOUSEHOLD_RULES_LIST_ACTIVE, (str(household_id),)).fetchall()
    return tuple(_row_to_rule(tuple(r)) for r in rows)


def get_active_rule(
    db: Database, household_id: HouseholdId, rule_id: str
) -> StoredHouseholdRule | None:
    row = db.connection.execute(
        SQL_HOUSEHOLD_RULES_GET_ACTIVE, (str(household_id), rule_id)
    ).fetchone()
    return _row_to_rule(tuple(row)) if row is not None else None


def upsert_household_rule(
    db: Database,
    *,
    household_id: HouseholdId,
    rule_id: str,
    kind: Literal["exclude", "prefer", "require", "limit"],
    pattern: str,
    match_on: Literal["eu14", "name", "concept", "dept", "dinner_kind", "recipe"],
    eu14_code: Eu14Allergen | None,
    severity: Literal["hard", "soft"],
    allow_may_contain: bool = False,
    max_per_week: int | None = None,
    weekday: int | None = None,
    member_id: str | None = None,
    reason: str | None = None,
    source: Literal["stated", "learned", "household_toml", "v1_import"] = "stated",
    now: datetime,
    allow_hard_mutation: bool = False,
) -> StoredHouseholdRule:
    existing = get_active_rule(db, household_id, rule_id)
    if existing is not None and existing.severity == "hard" and not allow_hard_mutation:
        is_strict_tighten = (
            severity == "hard"
            and existing.kind == kind
            and existing.pattern == pattern
            and existing.match_on == match_on
            and existing.eu14_code == (eu14_code.value if eu14_code is not None else None)
            and existing.member_id == member_id
            and existing.allow_may_contain
            and not allow_may_contain
        )
        if not is_strict_tighten:
            raise PermissionError(
                f"Modifying active hard rule {rule_id!r} requires local CLI authority"
            )
    now_iso = format_utc(now)
    with db.transaction() as conn:
        conn.execute(SQL_HOUSEHOLD_RULES_CLOSE, (now_iso, str(household_id), rule_id))
        conn.execute(
            SQL_HOUSEHOLD_RULES_INSERT,
            (
                str(household_id),
                rule_id,
                kind,
                pattern,
                match_on,
                eu14_code.value if eu14_code is not None else None,
                severity,
                1 if allow_may_contain else 0,
                max_per_week,
                weekday,
                member_id,
                reason,
                source,
                now_iso,
                now_iso,
            ),
        )
    loaded = get_active_rule(db, household_id, rule_id)
    if loaded is None:
        raise DatabaseError(f"Failed to reload household_rules row {rule_id!r}")
    return loaded


def close_household_rule(
    db: Database,
    *,
    household_id: HouseholdId,
    rule_id: str,
    now: datetime,
    allow_hard_mutation: bool = False,
) -> bool:
    existing = get_active_rule(db, household_id, rule_id)
    if existing is not None and existing.severity == "hard" and not allow_hard_mutation:
        raise PermissionError(f"Closing active hard rule {rule_id!r} requires local CLI authority")
    with db.transaction() as conn:
        cur = conn.execute(SQL_HOUSEHOLD_RULES_CLOSE, (format_utc(now), str(household_id), rule_id))
        return cur.rowcount > 0


def record_human_allergen_attestation(
    db: Database,
    *,
    household_id: HouseholdId,
    sku_id: SkuId,
    eu14_code: Eu14Allergen,
    level: AllergenLevel,
    gtin_at_observation: str | None,
    confirmed_via: Literal["local_cli", "confirmed_code"],
    now: datetime,
    evidence_revision: str | None = None,
) -> None:
    now_iso = format_utc(now)
    with db.transaction() as conn:
        conn.execute(
            SQL_HOUSEHOLD_SKU_ALLERGEN_INSERT,
            (
                str(household_id),
                int(sku_id),
                eu14_code.value,
                level.value,
                "active",
                gtin_at_observation,
                evidence_revision,
                confirmed_via,
                now_iso,
                now_iso,
            ),
        )


def grant_trusted_sku(
    db: Database,
    *,
    household_id: HouseholdId,
    sku_id: SkuId,
    eu14_code: Eu14Allergen,
    basis: TrustBasis,
    trust_scope: TrustScope,
    gtin_at_grant: str | None,
    now: datetime,
    note: str | None = None,
) -> None:
    now_iso = format_utc(now)
    with db.transaction() as conn:
        conn.execute(
            SQL_HOUSEHOLD_TRUSTED_SKU_REVOKE,
            (now_iso, "superseded", str(household_id), int(sku_id), eu14_code.value),
        )
        conn.execute(
            SQL_HOUSEHOLD_TRUSTED_SKU_INSERT,
            (
                str(household_id),
                int(sku_id),
                eu14_code.value,
                basis.value,
                trust_scope.value,
                gtin_at_grant,
                now_iso,
                note,
            ),
        )


def list_active_trusted_skus(
    db: Database, household_id: HouseholdId
) -> tuple[dict[str, object], ...]:
    rows = db.connection.execute(
        SQL_HOUSEHOLD_TRUSTED_SKU_LIST_ACTIVE, (str(household_id),)
    ).fetchall()
    return tuple(
        {
            "sku_id": int(r[1]),
            "eu14_code": str(r[2]),
            "basis": str(r[3]),
            "trust_scope": str(r[4]),
            "gtin_at_grant": str(r[5]) if r[5] is not None else None,
            "granted_at": str(r[6]),
            "note": str(r[9]) if r[9] is not None else None,
        }
        for r in rows
    )


def upsert_calendar_events(
    db: Database,
    *,
    household_id: HouseholdId,
    source_key: str,
    events: Sequence[CalendarEvent],
    window: TimeWindow,
    complete: bool,
    now: datetime,
) -> tuple[int, int, int]:
    """Apply Spec 01 §6.4 state machine: upsert, preserve human class, tombstone iff complete.

    Returns (upserted_count, reset_count, tombstoned_count).
    """
    now_iso = format_utc(now)
    seen_uids: set[str] = set()
    upserted = 0
    reset_count = 0
    tombstoned = 0

    with db.transaction() as conn:
        for ev in events:
            seen_uids.add(ev.uid)
            sha = hashlib.sha256(ev.summary.encode()).hexdigest()
            existing = conn.execute(
                SQL_CALENDAR_EVENT_GET, (str(household_id), source_key, ev.uid)
            ).fetchone()
            if existing is None:
                conn.execute(
                    SQL_CALENDAR_EVENT_UPSERT_NEW,
                    (
                        str(household_id),
                        source_key,
                        ev.uid,
                        ev.summary,
                        sha,
                        format_utc(ev.starts_at),
                        format_utc(ev.ends_at),
                        1 if ev.all_day else 0,
                        now_iso,
                    ),
                )
            else:
                prev_sha = str(existing[4])
                classified_by = str(existing[9]) if existing[9] is not None else None
                summary_changed = prev_sha != sha
                if summary_changed and classified_by != "human":
                    conn.execute(
                        SQL_CALENDAR_EVENT_UPDATE_RESET_CLASS,
                        (
                            ev.summary,
                            sha,
                            format_utc(ev.starts_at),
                            format_utc(ev.ends_at),
                            1 if ev.all_day else 0,
                            now_iso,
                            str(household_id),
                            source_key,
                            ev.uid,
                        ),
                    )
                    reset_count += 1
                else:
                    conn.execute(
                        SQL_CALENDAR_EVENT_UPDATE_KEEP_CLASS,
                        (
                            ev.summary,
                            sha,
                            format_utc(ev.starts_at),
                            format_utc(ev.ends_at),
                            1 if ev.all_day else 0,
                            now_iso,
                            str(household_id),
                            source_key,
                            ev.uid,
                        ),
                    )
            upserted += 1

        if complete:
            window_rows = conn.execute(
                SQL_CALENDAR_EVENT_LIST_WINDOW,
                (
                    str(household_id),
                    source_key,
                    format_utc(window.end),
                    format_utc(window.start),
                ),
            ).fetchall()
            for row in window_rows:
                row_uid = str(row[2])
                if row_uid not in seen_uids:
                    conn.execute(
                        SQL_CALENDAR_EVENT_TOMBSTONE,
                        (now_iso, str(household_id), source_key, row_uid),
                    )
                    tombstoned += 1

    return upserted, reset_count, tombstoned


def list_unclassified_calendar_events(
    db: Database,
    *,
    household_id: HouseholdId,
    window: TimeWindow,
) -> tuple[dict[str, str], ...]:
    """Run Spec 01 §6.5 interval-overlap query using SQL_CALENDAR_UNCLASSIFIED_OVERLAP."""
    rows = db.connection.execute(
        SQL_CALENDAR_UNCLASSIFIED_OVERLAP,
        (str(household_id), format_utc(window.end), format_utc(window.start)),
    ).fetchall()
    return tuple(
        {
            "uid": str(r[0]),
            "summary": str(r[1]),
            "starts_at": str(r[2]),
            "ends_at": str(r[3]),
        }
        for r in rows
    )


def list_active_calendar_events(
    db: Database,
    *,
    household_id: HouseholdId,
    source_key: str,
    window: TimeWindow,
) -> tuple[StoredCalendarEvent, ...]:
    rows = db.connection.execute(
        SQL_CALENDAR_EVENT_LIST_WINDOW,
        (str(household_id), source_key, format_utc(window.end), format_utc(window.start)),
    ).fetchall()
    return tuple(
        StoredCalendarEvent(
            source_key=str(r[1]),
            uid=str(r[2]),
            summary=str(r[3]),
            summary_sha256=str(r[4]),
            starts_at=parse_utc(str(r[5])),
            ends_at=parse_utc(str(r[6])),
            all_day=bool(int(r[7])),
            classification=EventClassification(str(r[8])) if r[8] is not None else None,
            classified_by=ClassifiedBy(str(r[9])) if r[9] is not None else None,
            classified_at=parse_utc(str(r[10])) if r[10] is not None else None,
            affects_dinner=bool(int(r[11])),
            guests_adults=int(r[12]),
            guests_children=int(r[13]),
            confidence=float(r[14]) if r[14] is not None else None,
            last_seen_at=parse_utc(str(r[16])),
            tombstoned_at=parse_utc(str(r[17])) if r[17] is not None else None,
            max_prep_minutes=stated.get("max_prep_minutes"),
            dinner_needed=stated.get("dinner_needed"),
            missing_adults=int(stated.get("missing_adults", 0)),
            missing_children=int(stated.get("missing_children", 0)),
        )
        for r in rows
        for stated in (json.loads(str(r[15])) if r[15] is not None else {},)
    )


def classify_calendar_event(
    db: Database,
    *,
    household_id: HouseholdId,
    uid: str,
    classification: EventClassification,
    classified_by: ClassifiedBy,
    affects_dinner: bool,
    guests_adults: int,
    guests_children: int,
    confidence: float,
    now: datetime,
    max_prep_minutes: int | None = None,
    dinner_needed: bool | None = None,
    missing_adults: int = 0,
    missing_children: int = 0,
) -> bool:
    stated = {
        "max_prep_minutes": max_prep_minutes,
        "dinner_needed": dinner_needed,
        "missing_adults": missing_adults or None,
        "missing_children": missing_children or None,
    }
    stated = {key: value for key, value in stated.items() if value is not None}
    with db.transaction() as conn:
        cur = conn.execute(
            SQL_CALENDAR_EVENT_CLASSIFY,
            (
                classification.value,
                classified_by.value,
                format_utc(now),
                1 if affects_dinner else 0,
                max(0, guests_adults),
                max(0, guests_children),
                max(0.0, min(1.0, confidence)),
                json.dumps(stated) if stated else None,
                str(household_id),
                uid,
            ),
        )
        return cur.rowcount > 0


def list_presence_slots_as_of(
    db: Database, *, household_id: HouseholdId, start_on: date, end_on: date, at: datetime
) -> tuple[dict[str, object], ...]:
    """Presence as it was known at an earlier moment."""
    at_iso = format_utc(at)
    cur = db.connection.execute(
        SQL_PRESENCE_SLOTS_AS_OF,
        (str(household_id), start_on.isoformat(), end_on.isoformat(), at_iso, at_iso),
    )
    names = [str(c[0]) for c in cur.description]
    return tuple(dict(zip(names, row, strict=True)) for row in cur.fetchall())


def upsert_presence_slot(
    db: Database,
    *,
    household_id: HouseholdId,
    slot_date: date,
    dinner_needed: bool,
    adults_home: int,
    kids_home: int,
    max_prep_minutes: int | None,
    occasion: Occasion,
    confidence: float,
    evidence: Sequence[str],
    source: SlotSource,
    now: datetime,
) -> None:
    now_iso = format_utc(now)
    day_iso = slot_date.isoformat()
    with db.transaction() as conn:
        conn.execute(
            SQL_PRESENCE_SLOTS_CLOSE_ACTIVE,
            (now_iso, str(household_id), day_iso, source),
        )
        conn.execute(
            SQL_PRESENCE_SLOTS_INSERT,
            (
                str(household_id),
                day_iso,
                1 if dinner_needed else 0,
                max(0, adults_home),
                max(0, kids_home),
                max_prep_minutes,
                occasion,
                max(0.0, min(1.0, confidence)),
                json.dumps(list(evidence), ensure_ascii=False),
                source,
                now_iso,
                now_iso,
            ),
        )


def close_presence_slot(
    db: Database,
    *,
    household_id: HouseholdId,
    slot_date: date,
    source: SlotSource,
    now: datetime,
) -> bool:
    with db.transaction() as conn:
        cur = conn.execute(
            SQL_PRESENCE_SLOTS_CLOSE_ACTIVE,
            (format_utc(now), str(household_id), slot_date.isoformat(), source),
        )
        return cur.rowcount > 0


def list_active_presence_slots(
    db: Database,
    *,
    household_id: HouseholdId,
    start_on: date,
    end_on: date,
) -> tuple[dict[str, object], ...]:
    rows = db.connection.execute(
        SQL_PRESENCE_SLOTS_LIST_ACTIVE_RANGE,
        (str(household_id), start_on.isoformat(), end_on.isoformat()),
    ).fetchall()
    return tuple(
        {
            "slot_date": str(r[1]),
            "dinner_needed": bool(int(r[2])),
            "adults_home": int(r[3]),
            "kids_home": int(r[4]),
            "max_prep_minutes": int(r[5]) if r[5] is not None else None,
            "occasion": str(r[6]),
            "confidence": float(r[7]),
            "source": str(r[9]),
        }
        for r in rows
    )


def _row_to_inbox(r: tuple[object, ...]) -> StoredInboxItem:
    return StoredInboxItem(
        household_id=HouseholdId(str(r[0])),
        item_id=str(r[1]),
        fingerprint=str(r[2]),
        level=cast(Literal["info", "warning", "error"], str(r[3])),
        kind=str(r[4]),
        notify_tag=str(r[5]),
        error_code=str(r[6]) if r[6] is not None else None,
        first_seen_at=parse_utc(str(r[7])),
        claimed_at=parse_utc(str(r[8])) if r[8] is not None else None,
        notified_at=parse_utc(str(r[9])) if r[9] is not None else None,
        ignored_at=parse_utc(str(r[10])) if r[10] is not None else None,
        opened_at=parse_utc(str(r[11])) if r[11] is not None else None,
        resolved_at=parse_utc(str(r[12])) if r[12] is not None else None,
        thread_id=str(r[13]) if r[13] is not None else None,
    )


def upsert_inbox_item(
    db: Database,
    *,
    household_id: HouseholdId,
    item_id: str,
    fingerprint: str,
    level: Literal["info", "warning", "error"],
    kind: str,
    notify_tag: str,
    error_code: str | None,
    now: datetime,
) -> StoredInboxItem:
    with db.transaction() as conn:
        conn.execute(
            SQL_INBOX_ITEM_UPSERT,
            (
                str(household_id),
                item_id,
                fingerprint,
                level,
                kind,
                notify_tag,
                error_code,
                format_utc(now),
            ),
        )
    loaded = get_inbox_item(db, household_id, item_id)
    if loaded is None:
        raise DatabaseError(f"Failed to reload inbox item {item_id!r}")
    return loaded


def get_inbox_item(db: Database, household_id: HouseholdId, item_id: str) -> StoredInboxItem | None:
    row = db.connection.execute(SQL_INBOX_GET, (str(household_id), item_id)).fetchone()
    return _row_to_inbox(tuple(row)) if row is not None else None


def list_open_inbox_items(db: Database, household_id: HouseholdId) -> tuple[StoredInboxItem, ...]:
    rows = db.connection.execute(SQL_INBOX_LIST_OPEN, (str(household_id),)).fetchall()
    return tuple(_row_to_inbox(tuple(r)) for r in rows)


def claim_inbox_thread(
    db: Database,
    *,
    household_id: HouseholdId,
    item_id: str,
    fingerprint: str,
    thread_id: str,
    now: datetime,
) -> bool:
    """Validate thread_id and claim an inbox item without suppressing NotifyGate (Spec 01 §8.2)."""
    if not THREAD_ID_RE.fullmatch(thread_id) or ".." in thread_id:
        raise ValueError(f"Invalid thread_id: {thread_id!r}")
    with db.transaction() as conn:
        cur = conn.execute(
            SQL_INBOX_CLAIM_THREAD,
            (
                thread_id,
                format_utc(now),
                thread_id,
                str(household_id),
                item_id,
                fingerprint,
            ),
        )
        return cur.rowcount == 1


def mark_inbox_notified(
    db: Database,
    *,
    household_id: HouseholdId,
    item_id: str,
    fingerprint: str,
    now: datetime,
) -> None:
    with db.transaction() as conn:
        conn.execute(
            SQL_INBOX_MARK_NOTIFIED,
            (format_utc(now), str(household_id), item_id, fingerprint),
        )


def resolve_inbox_item(
    db: Database, *, household_id: HouseholdId, item_id: str, now: datetime
) -> bool:
    with db.transaction() as conn:
        cur = conn.execute(SQL_INBOX_RESOLVE, (format_utc(now), str(household_id), item_id))
        return cur.rowcount > 0


def has_recent_error_notification(
    db: Database,
    *,
    household_id: HouseholdId,
    error_code: str,
    now: datetime,
    days: int = 7,
) -> bool:
    since_iso = format_utc(now.astimezone(UTC) - timedelta(days=days))
    row = db.connection.execute(
        SQL_INBOX_ERROR_DEDUP, (str(household_id), error_code, since_iso)
    ).fetchone()
    return row is not None


def count_notifications_since(db: Database, *, household_id: HouseholdId, since: datetime) -> int:
    row = db.connection.execute(
        SQL_INBOX_COUNT_NOTIFIED_SINCE, (str(household_id), format_utc(since))
    ).fetchone()
    return int(row[0]) if row is not None else 0


def _row_to_question(r: tuple[object, ...]) -> StoredQuestion:
    return StoredQuestion(
        question_id=int(str(r[0])),
        subject=str(r[2]) if r[2] is not None else None,
        reason_code=str(r[3]) if r[3] is not None else None,
        params=json.loads(str(r[4])) if r[4] is not None else {},
        question_text=str(r[5]),
        options=tuple(json.loads(str(r[6]))) if r[6] is not None else (),
        expected_value_minor=int(str(r[8])),
        currency=str(r[9]),
        status=str(r[10]),
        answer=str(r[11]) if r[11] is not None else None,
        answered_by=str(r[12]) if r[12] is not None else None,
        answered_at=parse_utc(str(r[13])) if r[13] is not None else None,
        asked_via=str(r[14]) if r[14] is not None else None,
        asked_at=parse_utc(str(r[15])) if r[15] is not None else None,
        expires_at=parse_utc(str(r[16])) if r[16] is not None else None,
        created_at=parse_utc(str(r[17])),
    )


def create_question(
    db: Database,
    *,
    household_id: HouseholdId,
    subject: str | None,
    question_text: str,
    currency: str,
    now: datetime,
    reason_code: str | None = None,
    params: Mapping[str, object] | None = None,
    options: Sequence[str] = (),
    expected_value_minor: int = 0,
    expires_at: datetime | None = None,
) -> StoredQuestion:
    with db.transaction() as conn:
        cur = conn.execute(
            SQL_QUESTIONS_INSERT,
            (
                str(household_id),
                subject,
                reason_code,
                json.dumps(dict(params), ensure_ascii=False, sort_keys=True)
                if params is not None
                else None,
                question_text,
                json.dumps(list(options), ensure_ascii=False) if options else None,
                None,
                max(0, expected_value_minor),
                currency,
                format_utc(expires_at) if expires_at is not None else None,
                format_utc(now),
            ),
        )
        qid = int(cur.lastrowid or 0)
    loaded = get_question(db, household_id, qid)
    if loaded is None:
        raise DatabaseError(f"Failed to reload question {qid}")
    return loaded


def get_question(
    db: Database, household_id: HouseholdId, question_id: int
) -> StoredQuestion | None:
    row = db.connection.execute(SQL_QUESTIONS_GET, (str(household_id), question_id)).fetchone()
    return _row_to_question(tuple(row)) if row is not None else None


def list_open_questions(db: Database, household_id: HouseholdId) -> tuple[StoredQuestion, ...]:
    rows = db.connection.execute(SQL_QUESTIONS_LIST_OPEN, (str(household_id),)).fetchall()
    return tuple(_row_to_question(tuple(r)) for r in rows)


def answer_question_row(
    db: Database,
    *,
    household_id: HouseholdId,
    question_id: int,
    answer: str,
    answered_by: str,
    now: datetime,
) -> bool:
    with db.transaction() as conn:
        cur = conn.execute(
            SQL_QUESTIONS_ANSWER,
            (answer, answered_by, format_utc(now), str(household_id), question_id),
        )
        return cur.rowcount == 1


def expire_stale_questions(db: Database, *, household_id: HouseholdId, now: datetime) -> int:
    with db.transaction() as conn:
        cur = conn.execute(SQL_QUESTIONS_EXPIRE, (str(household_id), format_utc(now)))
        return int(cur.rowcount)


def mark_question_asked(
    db: Database, *, household_id: HouseholdId, question_id: int, asked_via: str, now: datetime
) -> None:
    with db.transaction() as conn:
        conn.execute(
            SQL_QUESTIONS_MARK_ASKED,
            (asked_via, format_utc(now), str(household_id), question_id),
        )


def insert_message(
    db: Database,
    *,
    household_id: HouseholdId,
    role: Literal["user", "agent"],
    content: str,
    channel: Literal["mcp", "cli", "notification", "t3", "assist", "ui"],
    author: str | None,
    now: datetime,
    action_id: int | None = None,
) -> int:
    with db.transaction() as conn:
        cur = conn.execute(
            SQL_MESSAGES_INSERT,
            (str(household_id), role, content, channel, author, action_id, format_utc(now)),
        )
        return int(cur.lastrowid or 0)


def list_recent_messages(
    db: Database, household_id: HouseholdId, *, limit: int = 30
) -> tuple[dict[str, object], ...]:
    rows = db.connection.execute(
        SQL_MESSAGES_LIST_RECENT, (str(household_id), max(1, min(limit, 200)))
    ).fetchall()
    return tuple(
        {
            "message_id": int(r[0]),
            "role": str(r[1]),
            "content": str(r[2]),
            "channel": str(r[3]),
            "author": str(r[4]) if r[4] is not None else None,
            "created_at": str(r[6]),
        }
        for r in rows
    )


def insert_feedback_row(
    db: Database,
    *,
    household_id: HouseholdId,
    channel: str,
    author: str | None,
    anchor_kind: str,
    anchor_id: str | None,
    words: str | None,
    status: str,
    now: datetime,
    missing: str | None = None,
    gap_class: str | None = None,
    note: str | None = None,
) -> int:
    now_iso = format_utc(now)
    with db.transaction() as conn:
        cur = conn.execute(
            SQL_FEEDBACK_INSERT,
            (
                str(household_id),
                channel,
                author,
                anchor_kind,
                anchor_id,
                None,
                words,
                status,
                None,
                None,
                None,
                None,
                missing,
                gap_class,
                None,
                note,
                None,
                now_iso,
                now_iso,
            ),
        )
        return int(cur.lastrowid or 0)


def get_feedback_row(
    db: Database, household_id: HouseholdId, feedback_id: int
) -> dict[str, object] | None:
    row = db.connection.execute(SQL_FEEDBACK_GET, (str(household_id), feedback_id)).fetchone()
    if row is None:
        return None
    return {
        "feedback_id": int(row[0]),
        "channel": str(row[2]),
        "author": str(row[3]) if row[3] is not None else None,
        "anchor_kind": str(row[4]),
        "anchor_id": str(row[5]) if row[5] is not None else None,
        "words": str(row[7]) if row[7] is not None else None,
        "status": str(row[8]),
        "created_at": str(row[12]),
    }


def insert_fact(
    db: Database,
    *,
    household_id: HouseholdId,
    subject: str,
    predicate: str,
    value: str,
    source: Literal["observed", "asked", "inferred", "stated"],
    confidence: float,
    now: datetime,
    evidence: Mapping[str, object] | None = None,
) -> int:
    with db.transaction() as conn:
        cur = conn.execute(
            SQL_FACTS_INSERT,
            (
                str(household_id),
                subject.strip(),
                predicate.strip(),
                value.strip(),
                max(0.0, min(1.0, confidence)),
                source,
                json.dumps(dict(evidence), ensure_ascii=False, sort_keys=True)
                if evidence is not None
                else None,
                format_utc(now),
            ),
        )
        fact_id = int(cur.lastrowid or 0)
        conn.execute(
            SQL_FACTS_SUPERSEDE,
            (fact_id, str(household_id), subject.strip(), predicate.strip(), fact_id),
        )
        return fact_id


def list_active_facts(db: Database, household_id: HouseholdId) -> tuple[dict[str, object], ...]:
    rows = db.connection.execute(SQL_FACTS_LIST_ACTIVE, (str(household_id),)).fetchall()
    return tuple(
        {
            "fact_id": int(r[0]),
            "subject": str(r[1]),
            "predicate": str(r[2]),
            "value": str(r[3]),
            "confidence": float(r[4]),
            "source": str(r[5]),
            "learned_at": str(r[7]),
        }
        for r in rows
    )


def list_poll_states(db: Database, household_id: HouseholdId) -> tuple[dict[str, object], ...]:
    rows = db.connection.execute(SQL_POLL_STATE_LIST_FOR_HOUSEHOLD, (str(household_id),)).fetchall()
    return tuple(
        {
            "task_key": str(r[0]),
            "ok": bool(int(r[1])),
            "last_run_at": str(r[2]),
            "last_ok_at": str(r[3]) if r[3] is not None else None,
            "duration_ms": int(r[4]) if r[4] is not None else None,
            "error_code": str(r[5]) if r[5] is not None else None,
            "detail": json.loads(str(r[6])) if r[6] else {},
        }
        for r in rows
    )


def upsert_product_policy(
    db: Database,
    *,
    household_id: HouseholdId,
    policy_id: str,
    policy: Literal["human_managed", "slow_staple", "weekly_cap", "keep_on_hand"],
    sku_id: SkuId | None,
    concept_pattern: str | None,
    now: datetime,
    group_key: str | None = None,
    prefer_sku_id: SkuId | None = None,
    bulk_threshold_milli: int | None = None,
    weeks_per_unit: float | None = None,
    max_units_per_week_milli: int | None = None,
    min_units_per_week_milli: int | None = None,
    member_min_units_milli: int | None = None,
    keep_units_milli: int | None = None,
    reason: str | None = None,
    source: Literal["stated", "learned", "household_toml", "v1_import"] = "stated",
) -> None:
    now_iso = format_utc(now)
    with db.transaction() as conn:
        conn.execute(SQL_PRODUCT_POLICY_CLOSE, (now_iso, str(household_id), policy_id))
        if sku_id is not None:
            conn.execute(
                SQL_PRODUCT_POLICY_CLOSE_BY_SKU,
                (now_iso, str(household_id), policy, int(sku_id)),
            )
        if concept_pattern is not None:
            conn.execute(
                SQL_PRODUCT_POLICY_CLOSE_BY_CONCEPT,
                (now_iso, str(household_id), policy, concept_pattern),
            )
        conn.execute(
            SQL_PRODUCT_POLICY_INSERT,
            (
                str(household_id),
                policy_id,
                policy,
                int(sku_id) if sku_id is not None else None,
                concept_pattern,
                group_key,
                int(prefer_sku_id) if prefer_sku_id is not None else None,
                bulk_threshold_milli,
                weeks_per_unit,
                max_units_per_week_milli,
                min_units_per_week_milli,
                member_min_units_milli,
                keep_units_milli,
                reason,
                source,
                now_iso,
                now_iso,
            ),
        )


def close_product_policy(
    db: Database, *, household_id: HouseholdId, policy_id: str, now: datetime
) -> bool:
    with db.transaction() as conn:
        cur = conn.execute(
            SQL_PRODUCT_POLICY_CLOSE, (format_utc(now), str(household_id), policy_id)
        )
        return cur.rowcount > 0


def list_active_policies(db: Database, household_id: HouseholdId) -> tuple[dict[str, object], ...]:
    rows = db.connection.execute(SQL_PRODUCT_POLICY_LIST_ACTIVE, (str(household_id),)).fetchall()
    return tuple(
        {
            "policy_id": str(r[1]),
            "policy": str(r[2]),
            "sku_id": int(r[3]) if r[3] is not None else None,
            "concept_pattern": str(r[4]) if r[4] is not None else None,
            "group_key": str(r[5]) if r[5] is not None else None,
            "max_units_per_week_milli": int(r[9]) if r[9] is not None else None,
            "min_units_per_week_milli": int(r[10]) if r[10] is not None else None,
            "keep_units_milli": int(r[12]) if r[12] is not None else None,
            "weeks_per_unit": float(r[8]) if r[8] is not None else None,
            "reason": str(r[13]) if r[13] is not None else None,
            "source": str(r[14]),
        }
        for r in rows
    )


def upsert_substitution(
    db: Database,
    *,
    household_id: HouseholdId,
    from_sku_id: SkuId,
    to_sku_id: SkuId,
    reason: Literal["discontinued", "seasonal", "size_change", "user", "learned"],
    confidence: float,
    source: Literal["stated", "learned", "catalogue", "v1_import"],
    now: datetime,
) -> None:
    now_iso = format_utc(now)
    with db.transaction() as conn:
        conn.execute(
            SQL_SUBSTITUTIONS_CLOSE_FROM,
            (now_iso, str(household_id), int(from_sku_id)),
        )
        conn.execute(
            SQL_SUBSTITUTIONS_INSERT,
            (
                str(household_id),
                int(from_sku_id),
                int(to_sku_id),
                reason,
                max(0.01, min(1.0, confidence)),
                source,
                now_iso,
                now_iso,
            ),
        )


def close_substitution(
    db: Database, *, household_id: HouseholdId, from_sku_id: SkuId, now: datetime
) -> bool:
    with db.transaction() as conn:
        cur = conn.execute(
            SQL_SUBSTITUTIONS_CLOSE_FROM,
            (format_utc(now), str(household_id), int(from_sku_id)),
        )
        return cur.rowcount > 0


def list_active_substitutions(
    db: Database, household_id: HouseholdId
) -> tuple[dict[str, object], ...]:
    rows = db.connection.execute(SQL_SUBSTITUTIONS_LIST_ACTIVE, (str(household_id),)).fetchall()
    return tuple(
        {
            "from_sku_id": int(r[1]),
            "to_sku_id": int(r[2]),
            "reason": str(r[3]),
            "confidence": float(r[4]),
            "source": str(r[5]),
        }
        for r in rows
    )


def list_active_policy_models(db: Database, household_id: HouseholdId) -> tuple[ProductPolicy, ...]:
    """Return active product_policy rows as typed ProductPolicy domain objects."""
    rows = db.connection.execute(SQL_PRODUCT_POLICY_LIST_ACTIVE, (str(household_id),)).fetchall()
    out: list[ProductPolicy] = []
    for r in rows:
        raw_sid = int(r[3]) if r[3] is not None else None
        raw_pat = str(r[4]) if r[4] is not None else None
        if (raw_sid is None) == (raw_pat is None):
            continue
        out.append(
            ProductPolicy(
                policy_id=str(r[1]),
                policy=PolicyKind(str(r[2])),
                effective_from=parse_utc(str(r[15])),
                effective_until=None,
                sku_id=SkuId(raw_sid) if raw_sid is not None else None,
                concept_pattern=raw_pat,
                group_key=str(r[5]) if r[5] is not None else None,
                prefer_sku_id=SkuId(int(r[6])) if r[6] is not None else None,
                bulk_threshold_milli=int(r[7]) if r[7] is not None else None,
                weeks_per_unit=float(r[8]) if r[8] is not None else None,
                max_units_per_week_milli=int(r[9]) if r[9] is not None else None,
                min_units_per_week_milli=int(r[10]) if r[10] is not None else None,
                member_min_units_milli=int(r[11]) if r[11] is not None else None,
                keep_units_milli=int(r[12]) if r[12] is not None else None,
                reason=str(r[13]) if r[13] is not None else None,
                source=cast(
                    Literal["stated", "learned", "household_toml", "v1_import"],
                    str(r[14]),
                ),
            )
        )
    return tuple(out)


def list_active_substitution_models(
    db: Database, household_id: HouseholdId
) -> tuple[SubstitutionRule, ...]:
    """Return active substitutions as typed SubstitutionRule domain objects."""
    rows = db.connection.execute(SQL_SUBSTITUTIONS_LIST_ACTIVE, (str(household_id),)).fetchall()
    return tuple(
        SubstitutionRule(
            from_sku_id=SkuId(int(r[1])),
            to_sku_id=SkuId(int(r[2])),
            reason=cast(
                Literal["discontinued", "seasonal", "size_change", "user", "learned"],
                str(r[3]),
            ),
            confidence=float(r[4]),
            source=cast(
                Literal["stated", "learned", "catalogue", "v1_import"],
                str(r[5]),
            ),
            effective_from=parse_utc(str(r[6])),
            effective_until=None,
        )
        for r in rows
    )


def _row_to_pantry_entry(r: tuple[object, ...]) -> PantryEntry:
    res_dim = Dimension(str(r[4])) if r[4] is not None else None
    res_amt = int(str(r[5])) if r[5] is not None else None
    if (res_dim is None) != (res_amt is None):
        res_dim = None
        res_amt = None
    return PantryEntry(
        concept_key=str(r[1]),
        item_id=ItemId(int(str(r[2]))) if r[2] is not None else None,
        estimated_units_milli=int(str(r[3])),
        residual_dimension=res_dim,
        residual_amount_milli=res_amt,
        last_confirmed_at=parse_utc(str(r[6])) if r[6] is not None else None,
        confirmed_units_milli=int(str(r[7])) if r[7] is not None else None,
        confidence=float(str(r[8])),
        updated_at=parse_utc(str(r[9])),
    )


def get_pantry_entry(
    db: Database, household_id: HouseholdId, concept_key: str
) -> PantryEntry | None:
    row = db.connection.execute(SQL_PANTRY_GET, (str(household_id), concept_key)).fetchone()
    return _row_to_pantry_entry(tuple(row)) if row is not None else None


def list_pantry_entries(db: Database, household_id: HouseholdId) -> dict[str, PantryEntry]:
    rows = db.connection.execute(SQL_PANTRY_LIST_ALL, (str(household_id),)).fetchall()
    out: dict[str, PantryEntry] = {}
    for r in rows:
        entry = _row_to_pantry_entry(tuple(r))
        out[entry.concept_key] = entry
    return out


def upsert_pantry_entry(
    db: Database,
    *,
    household_id: HouseholdId,
    entry: PantryEntry,
) -> None:
    """Persist a domain-validated PantryEntry preserving exact residuals and timestamps."""
    res_dim = entry.residual_dimension.value if entry.residual_dimension is not None else None
    res_amt = entry.residual_amount_milli if res_dim is not None else None
    with db.transaction() as conn:
        conn.execute(
            SQL_PANTRY_CONFIRM_UPSERT,
            (
                str(household_id),
                entry.concept_key,
                int(entry.item_id) if entry.item_id is not None else None,
                max(0, entry.estimated_units_milli),
                res_dim,
                res_amt,
                format_utc(entry.last_confirmed_at)
                if entry.last_confirmed_at is not None
                else None,
                max(0, entry.confirmed_units_milli)
                if entry.confirmed_units_milli is not None
                else None,
                max(0.0, min(1.0, entry.confidence)),
                format_utc(entry.updated_at),
            ),
        )


def upsert_confirmed_pantry(
    db: Database,
    *,
    household_id: HouseholdId,
    concept_key: str,
    units_milli: int,
    confidence: float,
    now: datetime,
    item_id: int | None = None,
) -> None:
    now_iso = format_utc(now)
    with db.transaction() as conn:
        conn.execute(
            SQL_PANTRY_CONFIRM_UPSERT,
            (
                str(household_id),
                concept_key,
                item_id,
                max(0, units_milli),
                None,
                None,
                now_iso,
                max(0, units_milli),
                max(0.0, min(1.0, confidence)),
                now_iso,
            ),
        )


def list_pantry_rows(db: Database, household_id: HouseholdId) -> tuple[dict[str, object], ...]:
    rows = db.connection.execute(SQL_PANTRY_LIST_ALL, (str(household_id),)).fetchall()
    return tuple(
        {
            "concept_key": str(r[1]),
            "item_id": int(r[2]) if r[2] is not None else None,
            "estimated_units_milli": int(r[3]),
            "residual_dimension": str(r[4]) if r[4] is not None else None,
            "residual_amount_milli": int(r[5]) if r[5] is not None else None,
            "last_confirmed_at": str(r[6]) if r[6] is not None else None,
            "confirmed_units_milli": int(r[7]) if r[7] is not None else None,
            "confidence": float(r[8]),
            "updated_at": str(r[9]),
        }
        for r in rows
    )


def get_pantry_usage(
    db: Database, household_id: HouseholdId, concept_key: str
) -> PantryUsage | None:
    row = db.connection.execute(SQL_PANTRY_USAGE_GET, (str(household_id), concept_key)).fetchone()
    if row is None:
        return None
    return PantryUsage(
        concept_key=str(row[0]),
        dinner_factor=float(row[1]) if row[1] is not None else 1.0,
        per_week_milli=int(row[2]),
        observations=int(row[3]),
        updated_at=parse_utc(str(row[4])),
    )


def list_pantry_usages(db: Database, household_id: HouseholdId) -> dict[str, PantryUsage]:
    rows = db.connection.execute(SQL_PANTRY_USAGE_LIST_ALL, (str(household_id),)).fetchall()
    return {
        str(r[0]): PantryUsage(
            concept_key=str(r[0]),
            dinner_factor=float(r[1]) if r[1] is not None else 1.0,
            per_week_milli=int(r[2]),
            observations=int(r[3]),
            updated_at=parse_utc(str(r[4])),
        )
        for r in rows
    }


def upsert_pantry_usage(db: Database, *, household_id: HouseholdId, usage: PantryUsage) -> None:
    """Persist exact PantryUsage returned by note_level() without nulling dinner_factor."""
    with db.transaction() as conn:
        conn.execute(
            SQL_PANTRY_USAGE_UPSERT,
            (
                str(household_id),
                usage.concept_key,
                usage.dinner_factor,
                usage.per_week_milli,
                max(0, usage.observations),
                format_utc(usage.updated_at),
            ),
        )


def update_pantry_usage_observation(
    db: Database,
    *,
    household_id: HouseholdId,
    concept_key: str,
    per_week_milli: int,
    now: datetime,
    dinner_factor: float | None = None,
) -> None:
    existing = db.connection.execute(
        SQL_PANTRY_USAGE_GET, (str(household_id), concept_key)
    ).fetchone()
    obs = (int(existing[3]) + 1) if existing is not None else 1
    eff_factor = (
        dinner_factor
        if dinner_factor is not None
        else (float(existing[1]) if existing is not None and existing[1] is not None else None)
    )
    with db.transaction() as conn:
        conn.execute(
            SQL_PANTRY_USAGE_UPSERT,
            (
                str(household_id),
                concept_key,
                eff_factor,
                per_week_milli,
                obs,
                format_utc(now),
            ),
        )


def compute_pantry_revision(db: Database, household_id: HouseholdId) -> str:
    """Transactional revision digest over pantry state and monotonic pantry signal sequence."""
    row = db.connection.execute(SQL_PANTRY_LATEST_UPDATED, (str(household_id),)).fetchone()
    sig_row = db.connection.execute(
        SQL_IMPLICIT_SIGNALS_LATEST_PANTRY_REV, (str(household_id),)
    ).fetchone()
    max_sig = int(sig_row[0]) if sig_row is not None else 0
    raw = f"0|||{max_sig}" if row is None else f"{int(row[0])}|{row[1]}|{row[2]}|{max_sig}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def list_latest_implicit_signals_for_kind(
    db: Database,
    *,
    household_id: HouseholdId,
    kind: str,
    limit: int = 500,
) -> tuple[dict[str, object], ...]:
    """Read newest implicit_signals for one kind without a sliding time cutoff."""
    rows = db.connection.execute(
        SQL_IMPLICIT_SIGNALS_LIST_LATEST_BY_KIND,
        (str(household_id), kind, max(1, min(limit, 2000))),
    ).fetchall()
    return tuple(
        {
            "signal_id": int(r[0]),
            "kind": str(r[1]),
            "source": str(r[2]),
            "anchor_kind": str(r[3]),
            "anchor_id": str(r[4]) if r[4] is not None else None,
            "sku_id": int(r[5]) if r[5] is not None else None,
            "recipe_id": str(r[6]) if r[6] is not None else None,
            "cycle_anchor_on": str(r[7]) if r[7] is not None else None,
            "detail": json.loads(str(r[8])) if r[8] is not None else {},
            "created_at": str(r[9]),
        }
        for r in rows
    )


def list_implicit_signals_by_kinds(
    db: Database,
    *,
    household_id: HouseholdId,
    kinds: Sequence[str],
    since: datetime,
    limit: int = 200,
) -> tuple[dict[str, object], ...]:
    if not kinds:
        return ()
    rows = db.connection.execute(
        SQL_IMPLICIT_SIGNALS_LIST_BY_KINDS,
        (
            str(household_id),
            json.dumps(list(kinds)),
            format_utc(since),
            max(1, min(limit, 500)),
        ),
    ).fetchall()
    return tuple(
        {
            "signal_id": int(r[0]),
            "kind": str(r[1]),
            "source": str(r[2]),
            "anchor_kind": str(r[3]),
            "anchor_id": str(r[4]) if r[4] is not None else None,
            "sku_id": int(r[5]) if r[5] is not None else None,
            "recipe_id": str(r[6]) if r[6] is not None else None,
            "cycle_anchor_on": str(r[7]) if r[7] is not None else None,
            "detail": json.loads(str(r[8])) if r[8] is not None else {},
            "created_at": str(r[9]),
        }
        for r in rows
    )


def get_latest_implicit_signal_by_anchor(
    db: Database,
    *,
    household_id: HouseholdId,
    kind: str,
    anchor_id: str,
) -> dict[str, object] | None:
    row = db.connection.execute(
        SQL_IMPLICIT_SIGNALS_GET_BY_ANCHOR,
        (str(household_id), kind, anchor_id),
    ).fetchone()
    if row is None:
        return None
    return {
        "signal_id": int(row[0]),
        "kind": str(row[1]),
        "source": str(row[2]),
        "anchor_kind": str(row[3]),
        "anchor_id": str(row[4]) if row[4] is not None else None,
        "sku_id": int(row[5]) if row[5] is not None else None,
        "recipe_id": str(row[6]) if row[6] is not None else None,
        "cycle_anchor_on": str(row[7]) if row[7] is not None else None,
        "detail": json.loads(str(row[8])) if row[8] is not None else {},
        "created_at": str(row[9]),
    }


def get_latest_dinner_plan_updated_at(
    db: Database,
    *,
    household_id: HouseholdId,
    cycle_anchor_on: date,
    cycle_end_on: date | None = None,
) -> datetime | None:
    anchor_iso = cycle_anchor_on.isoformat()
    end_iso = (cycle_end_on or cycle_anchor_on).isoformat()
    row = db.connection.execute(
        SQL_DINNER_PLAN_LATEST_UPDATED_FOR_CYCLE,
        (str(household_id), anchor_iso, anchor_iso, anchor_iso, end_iso),
    ).fetchone()
    if row is None or row[0] is None:
        return None
    return parse_utc(str(row[0]))


def upsert_recurring_meal(
    db: Database,
    *,
    household_id: HouseholdId,
    meal_id: str,
    name: str,
    per_weekday: Mapping[str, object],
    source: Literal["stated", "household_toml", "v1_import"],
    now: datetime,
) -> None:
    now_iso = format_utc(now)
    with db.transaction() as conn:
        conn.execute(SQL_RECURRING_MEALS_CLOSE, (now_iso, str(household_id), meal_id))
        conn.execute(
            SQL_RECURRING_MEALS_INSERT,
            (
                str(household_id),
                meal_id,
                name,
                json.dumps(dict(per_weekday), ensure_ascii=False, sort_keys=True),
                None,
                source,
                now_iso,
                now_iso,
            ),
        )


def close_recurring_meal(
    db: Database, *, household_id: HouseholdId, meal_id: str, now: datetime
) -> None:
    with db.transaction() as conn:
        conn.execute(SQL_RECURRING_MEALS_CLOSE, (format_utc(now), str(household_id), meal_id))


def list_active_recurring_meals(
    db: Database, household_id: HouseholdId
) -> tuple[dict[str, object], ...]:
    rows = db.connection.execute(SQL_RECURRING_MEALS_LIST_ACTIVE, (str(household_id),)).fetchall()
    return tuple(
        {
            "meal_id": str(r[1]),
            "name": str(r[2]),
            "per_weekday": json.loads(str(r[3])),
            "source": str(r[5]),
        }
        for r in rows
    )


def _row_to_recipe(r: tuple[object, ...]) -> StoredRecipe:
    return StoredRecipe(
        recipe_id=str(r[0]),
        source=str(r[1]),
        store_ref=str(r[2]) if r[2] is not None else None,
        title=str(r[3]),
        url=str(r[4]) if r[4] is not None else None,
        provider_name=str(r[5]) if r[5] is not None else None,
        prep_minutes=int(str(r[6])) if r[6] is not None else None,
        ingredients=tuple(json.loads(str(r[7]))),
        kinds=tuple(json.loads(str(r[8]))),
        base_portions=float(str(r[9])) if r[9] is not None else None,
        default_portions=float(str(r[10])) if r[10] is not None else None,
        store_list_ref=str(r[11]) if r[11] is not None else None,
        lead=str(r[12]) if r[12] is not None else None,
        steps=tuple(json.loads(str(r[13]))) if r[13] is not None else (),
        tips=tuple(json.loads(str(r[14]))) if r[14] is not None else (),
        difficulty=str(r[16]) if r[16] is not None else None,
        image_url=str(r[17]) if r[17] is not None else None,
        times_used=int(str(r[18])),
        last_used_on=date.fromisoformat(str(r[19])) if r[19] is not None else None,
        liked=int(str(r[20])) if r[20] is not None else None,
    )


def upsert_recipe(
    db: Database,
    *,
    household_id: HouseholdId,
    recipe_id: str,
    source: str,
    title: str,
    ingredients: Sequence[Mapping[str, object]],
    now: datetime,
    store_ref: str | None = None,
    url: str | None = None,
    provider_name: str | None = None,
    prep_minutes: int | None = None,
    kinds: Sequence[str] = (),
    base_portions: float | None = 4.0,
    default_portions: float | None = 4.0,
    store_list_ref: str | None = None,
    lead: str | None = None,
    steps: Sequence[str] = (),
    tips: Sequence[str] = (),
    difficulty: str | None = None,
    image_url: str | None = None,
) -> StoredRecipe:
    now_iso = format_utc(now)
    with db.transaction() as conn:
        conn.execute(
            SQL_RECIPES_UPSERT,
            (
                str(household_id),
                recipe_id,
                source,
                store_ref,
                title,
                url,
                provider_name,
                prep_minutes,
                json.dumps([dict(i) for i in ingredients], ensure_ascii=False, sort_keys=True),
                json.dumps(list(kinds), ensure_ascii=False),
                base_portions,
                default_portions,
                store_list_ref,
                lead,
                json.dumps(list(steps), ensure_ascii=False) if steps else None,
                json.dumps(list(tips), ensure_ascii=False) if tips else None,
                None,
                difficulty,
                image_url,
                None,
                0,
                None,
                None,
                now_iso,
                now_iso,
            ),
        )
    loaded = get_recipe(db, household_id, recipe_id)
    if loaded is None:
        raise DatabaseError(f"Failed to reload recipe {recipe_id!r}")
    return loaded


def get_recipe(db: Database, household_id: HouseholdId, recipe_id: str) -> StoredRecipe | None:
    row = db.connection.execute(SQL_RECIPES_GET, (str(household_id), recipe_id)).fetchone()
    return _row_to_recipe(tuple(row)) if row is not None else None


def get_recipes_by_ids(
    db: Database, household_id: HouseholdId, recipe_ids: Sequence[str]
) -> dict[str, StoredRecipe]:
    """Batch-fetch stored recipes by IDs in a single indexed SQL query."""
    unique = tuple(dict.fromkeys(recipe_ids))
    if not unique:
        return {}
    rows = db.connection.execute(
        SQL_RECIPES_GET_BY_IDS, (str(household_id), json.dumps(list(unique)))
    ).fetchall()
    out: dict[str, StoredRecipe] = {}
    for r in rows:
        rec = _row_to_recipe(tuple(r))
        out[rec.recipe_id] = rec
    return out


def search_stored_recipes(
    db: Database, household_id: HouseholdId, query: str, *, limit: int = 20
) -> tuple[dict[str, object], ...]:
    like = f"%{query.strip().lower()}%"
    rows = db.connection.execute(
        SQL_RECIPES_SEARCH, (str(household_id), like, max(1, min(limit, 100)))
    ).fetchall()
    return tuple(
        {
            "recipe_id": str(r[0]),
            "source": str(r[1]),
            "store_ref": str(r[2]) if r[2] is not None else None,
            "title": str(r[3]),
            "prep_minutes": int(r[6]) if r[6] is not None else None,
            "ingredients": json.loads(str(r[7])),
            "kinds": json.loads(str(r[8])),
            "times_used": int(r[12]),
            "last_used_on": str(r[13]) if r[13] is not None else None,
            "liked": int(r[14]) if r[14] is not None else None,
        }
        for r in rows
    )


def _row_to_dinner_plan(r: tuple[object, ...]) -> StoredDinnerPlanRow:
    return StoredDinnerPlanRow(
        plan_date=date.fromisoformat(str(r[0])),
        cycle_anchor_on=date.fromisoformat(str(r[1])),
        recipe_id=str(r[2]) if r[2] is not None else None,
        status=str(r[3]),
        rationale_json=str(r[4]) if r[4] is not None else None,
        portions=float(str(r[5])) if r[5] is not None else None,
        adjustments_json=str(r[6]) if r[6] is not None else None,
        chosen_by=str(r[7]) if r[7] is not None else None,
        rating=str(r[8]) if r[8] is not None else None,
        created_at=parse_utc(str(r[9])),
        updated_at=parse_utc(str(r[10])),
    )


def upsert_dinner_plan_row(
    db: Database,
    *,
    household_id: HouseholdId,
    plan_date: date,
    cycle_anchor_on: date,
    recipe_id: str | None,
    status: Literal["proposed", "accepted", "skipped", "dropped", "cooked"],
    portions: float | None,
    chosen_by: Literal["household", "planner", "fallback"] | None,
    now: datetime,
    rationale: Mapping[str, object] | None = None,
    adjustments: Mapping[str, object] | None = None,
    rating: Literal["again", "fine", "never"] | None = None,
) -> StoredDinnerPlanRow:
    now_iso = format_utc(now)
    with db.transaction() as conn:
        conn.execute(
            SQL_DINNER_PLAN_UPSERT,
            (
                str(household_id),
                plan_date.isoformat(),
                cycle_anchor_on.isoformat(),
                recipe_id,
                status,
                json.dumps(dict(rationale), ensure_ascii=False, sort_keys=True)
                if rationale is not None
                else None,
                portions,
                json.dumps(dict(adjustments), ensure_ascii=False, sort_keys=True)
                if adjustments is not None
                else None,
                chosen_by,
                rating,
                now_iso,
                now_iso,
            ),
        )
    loaded = get_dinner_plan_row(db, household_id, plan_date)
    if loaded is None:
        raise DatabaseError(f"Failed to reload dinner_plan row for {plan_date.isoformat()}")
    return loaded


def get_dinner_plan_row(
    db: Database, household_id: HouseholdId, plan_date: date
) -> StoredDinnerPlanRow | None:
    row = db.connection.execute(
        SQL_DINNER_PLAN_GET, (str(household_id), plan_date.isoformat())
    ).fetchone()
    return _row_to_dinner_plan(tuple(row)) if row is not None else None


def list_dinner_plan_cycle(
    db: Database, household_id: HouseholdId, cycle_anchor_on: date
) -> tuple[StoredDinnerPlanRow, ...]:
    rows = db.connection.execute(
        SQL_DINNER_PLAN_LIST_CYCLE, (str(household_id), cycle_anchor_on.isoformat())
    ).fetchall()
    return tuple(_row_to_dinner_plan(tuple(r)) for r in rows)


def list_dinner_plan_range(
    db: Database, household_id: HouseholdId, start_on: date, end_on: date
) -> tuple[StoredDinnerPlanRow, ...]:
    rows = db.connection.execute(
        SQL_DINNER_PLAN_LIST_RANGE,
        (str(household_id), start_on.isoformat(), end_on.isoformat()),
    ).fetchall()
    return tuple(_row_to_dinner_plan(tuple(r)) for r in rows)


def _row_to_dinner_with_recipe(
    r: tuple[object, ...],
) -> tuple[StoredDinnerPlanRow, StoredRecipe | None]:
    plan = _row_to_dinner_plan(r[:11])
    rec = _row_to_recipe(r[11:]) if r[11] is not None else None
    return plan, with_swaps(rec, plan.adjustments_json) if rec is not None else None


def with_swaps(recipe: StoredRecipe, adjustments_json: str | None) -> StoredRecipe:
    """The recipe as it is cooked that evening, with the household's own product choices."""
    adjustments = json.loads(adjustments_json) if adjustments_json else None
    swaps = adjustments.get("ingredient_swaps") if isinstance(adjustments, dict) else None
    if not isinstance(swaps, dict) or not swaps:
        return recipe
    out: list[dict[str, object]] = []
    used: set[str] = set()
    for item in recipe.ingredients:
        key = str(item.get("sku_id"))
        swap = swaps.get(key)
        used.add(key)
        out.append({**item, **swap} if isinstance(swap, dict) else dict(item))
    out.extend(dict(s) for k, s in swaps.items() if k not in used and isinstance(s, dict))
    return replace(recipe, ingredients=tuple(out))


def get_dinner_plan_with_recipe(
    db: Database, household_id: HouseholdId, plan_date: date
) -> tuple[StoredDinnerPlanRow, StoredRecipe | None] | None:
    row = db.connection.execute(
        SQL_DINNER_PLAN_WITH_RECIPE_GET, (str(household_id), plan_date.isoformat())
    ).fetchone()
    return _row_to_dinner_with_recipe(tuple(row)) if row is not None else None


def list_dinner_plan_with_recipes_cycle(
    db: Database, household_id: HouseholdId, cycle_anchor_on: date
) -> tuple[tuple[StoredDinnerPlanRow, StoredRecipe | None], ...]:
    rows = db.connection.execute(
        SQL_DINNER_PLAN_WITH_RECIPES_CYCLE, (str(household_id), cycle_anchor_on.isoformat())
    ).fetchall()
    return tuple(_row_to_dinner_with_recipe(tuple(r)) for r in rows)


def list_dinner_plan_with_recipes_range(
    db: Database, household_id: HouseholdId, start_on: date, end_on: date
) -> tuple[tuple[StoredDinnerPlanRow, StoredRecipe | None], ...]:
    rows = db.connection.execute(
        SQL_DINNER_PLAN_WITH_RECIPES_RANGE,
        (str(household_id), start_on.isoformat(), end_on.isoformat()),
    ).fetchall()
    return tuple(_row_to_dinner_with_recipe(tuple(r)) for r in rows)


def rate_dinner_plan_row(
    db: Database,
    *,
    household_id: HouseholdId,
    plan_date: date,
    rating: Literal["again", "fine", "never"],
    now: datetime,
) -> bool:
    now_iso = format_utc(now)
    row = get_dinner_plan_row(db, household_id, plan_date)
    if row is None:
        return False
    liked_val = 1 if rating == "again" else (0 if rating == "fine" else -1)
    with db.transaction() as conn:
        conn.execute(
            SQL_DINNER_PLAN_UPDATE_RATING,
            (rating, str(household_id), plan_date.isoformat()),
        )
        if row.recipe_id is not None:
            conn.execute(
                SQL_RECIPES_UPDATE_LIKED,
                (liked_val, now_iso, str(household_id), row.recipe_id),
            )
    return True


def mark_dinner_cooked(
    db: Database, *, household_id: HouseholdId, plan_date: date, now: datetime
) -> bool:
    now_iso = format_utc(now)
    row = get_dinner_plan_row(db, household_id, plan_date)
    if row is None or row.status not in ("proposed", "accepted"):
        return False
    with db.transaction() as conn:
        conn.execute(
            SQL_DINNER_PLAN_UPDATE_STATUS,
            ("cooked", now_iso, str(household_id), plan_date.isoformat()),
        )
        if row.recipe_id is not None:
            conn.execute(
                SQL_RECIPES_INCREMENT_USED,
                (plan_date.isoformat(), now_iso, str(household_id), row.recipe_id),
            )
    return True


def unmark_recipe_used(
    db: Database, *, household_id: HouseholdId, recipe_id: str, now: datetime
) -> None:
    """Take back one use of a recipe that was marked cooked by mistake."""
    with db.transaction() as conn:
        conn.execute(SQL_RECIPES_DECREMENT_USED, (format_utc(now), str(household_id), recipe_id))


def upsert_dinner_page_row(
    db: Database,
    *,
    household_id: HouseholdId,
    plan_date: date,
    recipe_id: str,
    store_key: StoreKey,
    cycle_anchor_on: date,
    list_ref: str | None,
    title: str | None,
    description: str | None,
    products: Mapping[str, int],
    state: Literal["ours", "theirs", "gone"],
    image_done: bool,
    now: datetime,
) -> None:
    now_iso = format_utc(now)
    with db.transaction() as conn:
        conn.execute(
            SQL_DINNER_PAGES_UPSERT,
            (
                str(household_id),
                plan_date.isoformat(),
                recipe_id,
                str(store_key),
                cycle_anchor_on.isoformat(),
                list_ref,
                title,
                description,
                json.dumps(dict(products), ensure_ascii=False, sort_keys=True),
                state,
                1 if image_done else 0,
                now_iso,
                now_iso,
            ),
        )


def get_dinner_page_row(
    db: Database, household_id: HouseholdId, plan_date: date, recipe_id: str
) -> dict[str, object] | None:
    row = db.connection.execute(
        SQL_DINNER_PAGES_GET, (str(household_id), plan_date.isoformat(), recipe_id)
    ).fetchone()
    if row is None:
        return None
    return {
        "plan_date": str(row[0]),
        "recipe_id": str(row[1]),
        "store_key": str(row[2]),
        "list_ref": str(row[4]) if row[4] is not None else None,
        "title": str(row[5]) if row[5] is not None else None,
        "description": str(row[6]) if row[6] is not None else None,
        "products": json.loads(str(row[7])) if row[7] else {},
        "state": str(row[8]),
        "image_done": bool(int(row[9])),
    }


def upsert_written_recipe(
    db: Database,
    *,
    household_id: HouseholdId,
    fingerprint: str,
    recipe_id: str,
    portions: float | None,
    body: Mapping[str, object],
    model: str | None,
    now: datetime,
) -> None:
    now_iso = format_utc(now)
    with db.transaction() as conn:
        conn.execute(
            SQL_WRITTEN_RECIPES_UPSERT,
            (
                str(household_id),
                fingerprint,
                recipe_id,
                portions,
                json.dumps(dict(body), ensure_ascii=False, sort_keys=True),
                model,
                now_iso,
                now_iso,
            ),
        )


def get_latest_written_recipe(
    db: Database,
    household_id: HouseholdId,
    recipe_id: str,
    *,
    portions: float | None = None,
) -> dict[str, object] | None:
    """Return the latest written body for a recipe. Portions never hide it (scaled on read)."""
    del portions
    row = db.connection.execute(
        SQL_WRITTEN_RECIPES_LATEST_FOR_RECIPE,
        (str(household_id), recipe_id),
    ).fetchone()
    if row is None or row[0] is None:
        return None
    parsed = json.loads(str(row[0]))
    return parsed if isinstance(parsed, dict) else None


def insert_implicit_signal(
    db: Database,
    *,
    household_id: HouseholdId,
    kind: str,
    source: Literal["body", "mcp"],
    anchor_kind: str,
    anchor_id: str | None,
    sku_id: SkuId | None,
    recipe_id: str | None,
    cycle_anchor_on: date | None,
    detail: Mapping[str, object] | None,
    now: datetime,
) -> int:
    with db.transaction() as conn:
        cur = conn.execute(
            SQL_IMPLICIT_SIGNALS_INSERT,
            (
                str(household_id),
                kind,
                source,
                anchor_kind,
                anchor_id,
                int(sku_id) if sku_id is not None else None,
                recipe_id,
                cycle_anchor_on.isoformat() if cycle_anchor_on is not None else None,
                json.dumps(dict(detail), ensure_ascii=False, sort_keys=True)
                if detail is not None
                else None,
                format_utc(now),
            ),
        )
        return int(cur.lastrowid or 0)


def list_recent_implicit_signals(
    db: Database, household_id: HouseholdId, *, limit: int = 100
) -> tuple[dict[str, object], ...]:
    rows = db.connection.execute(
        SQL_IMPLICIT_SIGNALS_LIST_RECENT, (str(household_id), max(1, min(limit, 500)))
    ).fetchall()
    return tuple(
        {
            "signal_id": int(r[0]),
            "kind": str(r[1]),
            "source": str(r[2]),
            "anchor_kind": str(r[3]),
            "anchor_id": str(r[4]) if r[4] is not None else None,
            "sku_id": int(r[5]) if r[5] is not None else None,
            "recipe_id": str(r[6]) if r[6] is not None else None,
            "cycle_anchor_on": str(r[7]) if r[7] is not None else None,
            "detail": json.loads(str(r[8])) if r[8] else {},
            "created_at": str(r[9]),
        }
        for r in rows
    )


def get_reconciliation_for_cycle(
    db: Database, household_id: HouseholdId, cycle_id: str
) -> dict[str, object] | None:
    row = db.connection.execute(
        SQL_RECONCILIATIONS_GET_CYCLE, (str(household_id), cycle_id)
    ).fetchone()
    if row is None:
        return None
    return {
        "reconciliation_id": int(row[0]),
        "cycle_id": str(row[1]),
        "cycle_anchor_on": str(row[2]),
        "proposal_id": int(row[3]) if row[3] is not None else None,
        "write_id": str(row[4]) if row[4] is not None else None,
        "purchase_id": int(row[5]) if row[5] is not None else None,
        "exact_sku_recall": float(row[6]) if row[6] is not None else None,
        "equivalent_fulfillment": float(row[7]) if row[7] is not None else None,
        "precision_lines": float(row[8]) if row[8] is not None else None,
        "unwanted_spend_minor": int(row[9]) if row[9] is not None else None,
        "household_added_minor": int(row[10]),
        "unresolved_ingredients": int(row[11]),
        "currency": str(row[12]),
        "diff": json.loads(str(row[13])),
        "created_at": str(row[14]),
    }


def save_reconciliation_and_scorecard(
    db: Database,
    *,
    household_id: HouseholdId,
    cycle_id: str,
    cycle_anchor_on: date,
    proposal_id: int | None,
    write_id: str | None,
    purchase_id: int | None,
    exact_sku_recall: float | None,
    equivalent_fulfillment: float | None,
    precision_lines: float | None,
    precision_spend: float | None,
    fp_lines: int,
    unwanted_spend_minor: int | None,
    household_added_minor: int,
    unresolved_ingredients: int,
    currency: str,
    diff: Mapping[str, object],
    now: datetime,
) -> None:
    now_iso = format_utc(now)
    with db.transaction() as conn:
        conn.execute(
            SQL_RECONCILIATIONS_INSERT,
            (
                str(household_id),
                cycle_id,
                cycle_anchor_on.isoformat(),
                proposal_id,
                write_id,
                purchase_id,
                exact_sku_recall,
                equivalent_fulfillment,
                precision_lines,
                unwanted_spend_minor,
                max(0, household_added_minor),
                max(0, unresolved_ingredients),
                currency,
                json.dumps(dict(diff), ensure_ascii=False, sort_keys=True),
                now_iso,
            ),
        )
        if (
            precision_lines is not None
            and precision_spend is not None
            and exact_sku_recall is not None
        ):
            conn.execute(
                SQL_RETRO_SCORECARDS_UPSERT,
                (
                    str(household_id),
                    cycle_id,
                    cycle_anchor_on.isoformat(),
                    precision_lines,
                    precision_spend,
                    max(0, fp_lines),
                    max(0, unwanted_spend_minor or 0),
                    currency,
                    exact_sku_recall,
                    equivalent_fulfillment,
                    max(0, unresolved_ingredients),
                    0,
                    0.0,
                    now_iso,
                ),
            )


def list_recent_scorecards(
    db: Database, household_id: HouseholdId, *, limit: int = 12
) -> tuple[dict[str, object], ...]:
    rows = db.connection.execute(
        SQL_RETRO_SCORECARDS_LIST_RECENT, (str(household_id), max(1, min(limit, 52)))
    ).fetchall()
    return tuple(
        {
            "cycle_id": str(r[0]),
            "cycle_anchor_on": str(r[1]),
            "precision_lines": float(r[2]),
            "precision_spend": float(r[3]),
            "fp_lines": int(r[4]),
            "fp_spend_minor": int(r[5]),
            "currency": str(r[6]),
            "exact_sku_recall": float(r[7]),
            "equivalent_fulfillment": float(r[8]) if r[8] is not None else None,
            "unresolved_ingredients": int(r[9]),
            "computed_at": str(r[12]),
        }
        for r in rows
    )


def insert_learned_lesson(
    db: Database,
    *,
    household_id: HouseholdId,
    lesson_id: str,
    kind: Literal["human_managed", "weekly_cap", "slow_staple", "substitution", "soft_exclude"],
    target_table: str,
    target_key: str,
    summary_reason_code: str | None,
    summary_params: Mapping[str, object] | None,
    summary_text: str,
    evidence: Mapping[str, object],
    prior_state: Mapping[str, object],
    now: datetime,
) -> None:
    with db.transaction() as conn:
        conn.execute(
            SQL_LEARNED_LESSONS_INSERT,
            (
                str(household_id),
                lesson_id,
                kind,
                target_table,
                target_key,
                summary_reason_code,
                json.dumps(dict(summary_params), ensure_ascii=False, sort_keys=True)
                if summary_params is not None
                else None,
                summary_text,
                json.dumps(dict(evidence), ensure_ascii=False, sort_keys=True),
                json.dumps(dict(prior_state), ensure_ascii=False, sort_keys=True),
                format_utc(now),
            ),
        )


def get_learned_lesson(
    db: Database, household_id: HouseholdId, lesson_id: str
) -> dict[str, object] | None:
    row = db.connection.execute(SQL_LEARNED_LESSONS_GET, (str(household_id), lesson_id)).fetchone()
    if row is None:
        return None
    return {
        "lesson_id": str(row[0]),
        "kind": str(row[1]),
        "target_table": str(row[2]),
        "target_key": str(row[3]),
        "summary_reason_code": str(row[4]) if row[4] is not None else None,
        "summary_text": str(row[6]),
        "evidence": json.loads(str(row[7])),
        "prior_state": json.loads(str(row[8])),
        "created_at": str(row[9]),
        "shown_in_summary_at": str(row[10]) if row[10] is not None else None,
        "undone_at": str(row[11]) if row[11] is not None else None,
    }


def list_unshown_lessons(db: Database, household_id: HouseholdId) -> tuple[dict[str, object], ...]:
    rows = db.connection.execute(SQL_LEARNED_LESSONS_LIST_UNSHOWN, (str(household_id),)).fetchall()
    return tuple(
        {
            "lesson_id": str(r[0]),
            "kind": str(r[1]),
            "target_table": str(r[2]),
            "target_key": str(r[3]),
            "summary_text": str(r[6]),
            "created_at": str(r[7]),
        }
        for r in rows
    )


def mark_lessons_shown(
    db: Database, *, household_id: HouseholdId, lesson_ids: Sequence[str], now: datetime
) -> int:
    now_iso = format_utc(now)
    updated = 0
    with db.transaction() as conn:
        for lid in lesson_ids:
            cur = conn.execute(SQL_LEARNED_LESSONS_MARK_SHOWN, (now_iso, str(household_id), lid))
            updated += int(cur.rowcount)
    return updated


def mark_lesson_undone(
    db: Database, *, household_id: HouseholdId, lesson_id: str, now: datetime
) -> bool:
    with db.transaction() as conn:
        cur = conn.execute(
            SQL_LEARNED_LESSONS_MARK_UNDONE, (format_utc(now), str(household_id), lesson_id)
        )
        return cur.rowcount == 1


def list_learning_posteriors(
    db: Database, household_id: HouseholdId
) -> tuple[dict[str, object], ...]:
    rows = db.connection.execute(SQL_LEARNING_POSTERIORS_LIST, (str(household_id),)).fetchall()
    return tuple(
        {
            "sku_id": int(r[0]),
            "cycle_id": str(r[1]) if r[1] is not None else None,
            "alpha": float(r[2]),
            "beta": float(r[3]),
            "refusal_count": int(r[4]),
            "qty_cap_milli": int(r[5]) if r[5] is not None else None,
            "swap_target_sku_id": int(r[6]) if r[6] is not None else None,
            "swap_count": int(r[7]),
            "last_event_on": str(r[8]) if r[8] is not None else None,
            "as_of_utc": str(r[9]),
        }
        for r in rows
    )


def upsert_learning_posterior(
    db: Database,
    *,
    household_id: HouseholdId,
    sku_id: SkuId,
    cycle_id: str | None,
    alpha: float,
    beta: float,
    refusal_count: int,
    qty_cap_milli: int | None,
    swap_target_sku_id: SkuId | None,
    swap_count: int,
    last_event_on: date | None,
    as_of_utc: datetime,
    now: datetime,
) -> None:
    with db.transaction() as conn:
        conn.execute(
            SQL_LEARNING_POSTERIORS_UPSERT,
            (
                str(household_id),
                int(sku_id),
                cycle_id,
                alpha,
                beta,
                max(0, refusal_count),
                qty_cap_milli,
                int(swap_target_sku_id) if swap_target_sku_id is not None else None,
                max(0, swap_count),
                last_event_on.isoformat() if last_event_on is not None else None,
                format_utc(as_of_utc),
                format_utc(now),
            ),
        )
