# SPDX-License-Identifier: Apache-2.0

"""Named SQL statement constants verified via EXPLAIN in CI (Spec 01 §1.7, §6.5, §7.2, §8.2)."""

from typing import Final

# ---------------------------------------------------------------------------
# Calendar & Inbox queries (verbatim contracts from Spec 01 §6.5, §7.2, §8.2)
# ---------------------------------------------------------------------------

SQL_CALENDAR_UNCLASSIFIED_OVERLAP: Final = (
    "SELECT uid, summary, starts_at, ends_at "
    "FROM calendar_events "
    "WHERE household_id = ? "
    "AND classification IS NULL "
    "AND tombstoned_at IS NULL "
    "AND starts_at < ? "
    "AND ends_at > ? "
    "ORDER BY starts_at, uid "
    "LIMIT 20"
)

SQL_INBOX_CLAIM_THREAD: Final = """\
UPDATE inbox_items
   SET thread_id  = ?,
       claimed_at = ?,
       notified_at = CASE
           WHEN thread_id IS ? THEN notified_at
           ELSE NULL
       END
 WHERE household_id = ?
   AND item_id      = ?
   AND fingerprint  = ?
   AND ignored_at IS NULL
   AND resolved_at IS NULL"""

SQL_INBOX_ERROR_DEDUP: Final = (
    "SELECT 1 "
    "FROM inbox_items "
    "WHERE household_id = ? "
    "AND error_code = ? "
    "AND notified_at >= ? "
    "AND resolved_at IS NULL"
)

# ---------------------------------------------------------------------------
# Infrastructure: schema_migrations, instance_state, transport_budgets
# ---------------------------------------------------------------------------

SQL_SCHEMA_MIGRATIONS_SELECT: Final = (
    "SELECT version, name, checksum, applied_at FROM schema_migrations ORDER BY version"
)

SQL_SCHEMA_MIGRATIONS_INSERT: Final = (
    "INSERT INTO schema_migrations (version, name, checksum, applied_at) VALUES (?, ?, ?, ?)"
)

SQL_INSTANCE_STATE_SELECT: Final = (
    "SELECT instance_id, state, decommissioned_at, moved_to_hint, updated_at "
    "FROM instance_state "
    "WHERE id = 1"
)

SQL_INSTANCE_STATE_INSERT: Final = (
    "INSERT INTO instance_state "
    "(id, instance_id, state, decommissioned_at, moved_to_hint, updated_at) "
    "VALUES (1, ?, 'active', NULL, NULL, ?)"
)

SQL_INSTANCE_STATE_DECOMMISSION: Final = (
    "UPDATE instance_state "
    "SET state = 'decommissioned', "
    "    decommissioned_at = ?, "
    "    moved_to_hint = ?, "
    "    updated_at = ? "
    "WHERE id = 1"
)

SQL_INSTANCE_STATE_REACTIVATE: Final = (
    "UPDATE instance_state "
    "SET instance_id = ?, "
    "    state = 'active', "
    "    decommissioned_at = NULL, "
    "    moved_to_hint = NULL, "
    "    updated_at = ? "
    "WHERE id = 1 AND instance_id = ? AND state = 'decommissioned'"
)

SQL_INSTANCE_STATE_RESET_ACTIVE: Final = (
    "UPDATE instance_state "
    "SET instance_id = ?, "
    "    state = 'active', "
    "    decommissioned_at = NULL, "
    "    moved_to_hint = NULL, "
    "    updated_at = ? "
    "WHERE id = 1"
)

SQL_TRANSPORT_BUDGETS_SELECT: Final = (
    "SELECT budget_key, minute_window, minute_count, hour_window, hour_count, "
    "       day_window, day_count, updated_at "
    "FROM transport_budgets "
    "WHERE budget_key = ?"
)

SQL_TRANSPORT_BUDGETS_UPSERT: Final = """\
INSERT INTO transport_budgets (
    budget_key, minute_window, minute_count, hour_window, hour_count,
    day_window, day_count, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (budget_key) DO UPDATE SET
    minute_window = excluded.minute_window,
    minute_count  = excluded.minute_count,
    hour_window   = excluded.hour_window,
    hour_count    = excluded.hour_count,
    day_window    = excluded.day_window,
    day_count     = excluded.day_count,
    updated_at    = excluded.updated_at"""

# ---------------------------------------------------------------------------
# Store, Household & Poll State
# ---------------------------------------------------------------------------

SQL_STORE_UPSERT: Final = """\
INSERT INTO store (store_key, kind, display_name, currency, created_at)
VALUES (?, ?, ?, ?, ?)
ON CONFLICT (store_key) DO UPDATE SET
    kind         = excluded.kind,
    display_name = excluded.display_name,
    currency     = excluded.currency"""

SQL_STORE_INSERT_OR_IGNORE: Final = """\
INSERT OR IGNORE INTO store (store_key, kind, display_name, currency, created_at)
VALUES (?, ?, ?, ?, ?)"""

SQL_STORE_GET: Final = (
    "SELECT store_key, kind, display_name, currency, created_at FROM store WHERE store_key = ?"
)

SQL_HOUSEHOLD_UPSERT: Final = """\
INSERT INTO household (
    household_id, display_name, timezone, locale, currency,
    delivery_address_ref, bootstrapped_at, created_at, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (household_id) DO UPDATE SET
    display_name         = excluded.display_name,
    timezone             = excluded.timezone,
    locale               = excluded.locale,
    currency             = excluded.currency,
    delivery_address_ref = COALESCE(excluded.delivery_address_ref, household.delivery_address_ref),
    bootstrapped_at      = COALESCE(excluded.bootstrapped_at, household.bootstrapped_at),
    updated_at           = excluded.updated_at"""

SQL_HOUSEHOLD_GET: Final = (
    "SELECT household_id, display_name, timezone, locale, currency, "
    "       delivery_address_ref, bootstrapped_at, created_at, updated_at "
    "FROM household "
    "WHERE household_id = ?"
)

SQL_POLL_STATE_SELECT: Final = (
    "SELECT household_id, task_key, ok, last_run_at, last_ok_at, "
    "       duration_ms, error_code, detail_json "
    "FROM poll_state "
    "WHERE household_id = ? AND task_key = ?"
)

SQL_POLL_STATE_UPSERT: Final = """\
INSERT INTO poll_state (
    household_id, task_key, ok, last_run_at, last_ok_at,
    duration_ms, error_code, detail_json
) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (household_id, task_key) DO UPDATE SET
    ok          = excluded.ok,
    last_run_at = excluded.last_run_at,
    last_ok_at  = COALESCE(excluded.last_ok_at, poll_state.last_ok_at),
    duration_ms = excluded.duration_ms,
    error_code  = excluded.error_code,
    detail_json = excluded.detail_json"""

# ---------------------------------------------------------------------------
# Catalogue: sku, offer_observation, sku_allergen
# ---------------------------------------------------------------------------

SQL_SKU_INSERT: Final = """\
INSERT INTO sku (
    store_key, ref, name, concept_key, brand, gtin, gtin_restricted,
    dept, storage, storage_confidence, store_category_key, store_category_label,
    generic_name, is_organic, qty_dimension, qty_amount_milli, qty_sale_unit,
    qty_pack_count, image_url, first_seen_on, last_seen_on, last_checked_at,
    last_unavailable_at, sold_out_announced_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""

SQL_SKU_GET_BY_REF: Final = (
    "SELECT sku_id, store_key, ref, name, concept_key, brand, gtin, gtin_restricted, "
    "       dept, storage, storage_confidence, store_category_key, store_category_label, "
    "       generic_name, is_organic, qty_dimension, qty_amount_milli, qty_sale_unit, "
    "       qty_pack_count, image_url, first_seen_on, last_seen_on, last_checked_at, "
    "       last_unavailable_at, sold_out_announced_at "
    "FROM sku "
    "WHERE store_key = ? AND ref = ?"
)

SQL_SKU_GET_BY_ID: Final = (
    "SELECT sku_id, store_key, ref, name, concept_key, brand, gtin, gtin_restricted, "
    "       dept, storage, storage_confidence, store_category_key, store_category_label, "
    "       generic_name, is_organic, qty_dimension, qty_amount_milli, qty_sale_unit, "
    "       qty_pack_count, image_url, first_seen_on, last_seen_on, last_checked_at, "
    "       last_unavailable_at, sold_out_announced_at "
    "FROM sku "
    "WHERE sku_id = ?"
)

SQL_SKU_GET_BY_IDS: Final = (
    "SELECT sku_id, store_key, ref, name, concept_key, brand, gtin, gtin_restricted, "
    "       dept, storage, storage_confidence, store_category_key, store_category_label, "
    "       generic_name, is_organic, qty_dimension, qty_amount_milli, qty_sale_unit, "
    "       qty_pack_count, image_url, first_seen_on, last_seen_on, last_checked_at, "
    "       last_unavailable_at, sold_out_announced_at "
    "FROM sku "
    "WHERE sku_id IN (SELECT CAST(value AS INTEGER) FROM json_each(?)) "
    "ORDER BY sku_id ASC"
)

SQL_SKU_FROZEN_NAMES_BY_IDS: Final = (
    "SELECT sku_id, name "
    "FROM sku "
    "WHERE storage = 'frozen' "
    "  AND sku_id IN (SELECT CAST(value AS INTEGER) FROM json_each(?)) "
    "ORDER BY sku_id ASC"
)

SQL_SKU_SAFETY_FIELDS_BY_IDS: Final = (
    "SELECT sku_id, name, concept_key, dept, gtin "
    "FROM sku "
    "WHERE sku_id IN (SELECT CAST(value AS INTEGER) FROM json_each(?)) "
    "ORDER BY sku_id ASC"
)

SQL_SKU_CONCEPT_PREFIX_BY_STORE: Final = (
    "SELECT sku_id, name "
    "FROM sku "
    "WHERE store_key = ? "
    "  AND concept_key >= ? AND concept_key < ? "
    "ORDER BY sku_id ASC "
    "LIMIT ?"
)

SQL_OFFER_OBSERVATION_UPSERT: Final = """\
INSERT INTO offer_observation (
    sku_id, location_ref, observed_on, source, amount_minor, currency,
    is_discounted, available, observed_at, known_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (sku_id, location_ref, observed_on, source) DO UPDATE SET
    amount_minor  = excluded.amount_minor,
    currency      = excluded.currency,
    is_discounted = excluded.is_discounted,
    available     = excluded.available,
    observed_at   = excluded.observed_at,
    known_at      = excluded.known_at"""

SQL_OFFER_OBSERVATION_LATEST_AS_OF: Final = """\
SELECT sku_id, location_ref, observed_on, source, amount_minor, currency,
       is_discounted, available, observed_at, known_at
FROM offer_observation
WHERE sku_id = ?
  AND location_ref = ?
  AND known_at < ?
ORDER BY observed_on DESC,
         CASE source
             WHEN 'order' THEN 1
             WHEN 'receipt' THEN 2
             WHEN 'catalogue' THEN 3
             WHEN 'enricher' THEN 4
             ELSE 5
         END ASC,
         observed_at DESC
LIMIT 1"""

SQL_OFFER_OBSERVATION_LATEST_FOR_SKUS: Final = """\
SELECT sku_id, observed_on, source, amount_minor, currency, available, observed_at
FROM (
    SELECT sku_id, observed_on, source, amount_minor, currency, available, observed_at,
           ROW_NUMBER() OVER (
               PARTITION BY sku_id
               ORDER BY observed_on DESC,
                        CASE source
                            WHEN 'order' THEN 1
                            WHEN 'receipt' THEN 2
                            WHEN 'catalogue' THEN 3
                            WHEN 'enricher' THEN 4
                            ELSE 5
                        END ASC,
                        observed_at DESC
           ) AS rn
    FROM offer_observation
    WHERE sku_id IN (SELECT CAST(value AS INTEGER) FROM json_each(?))
      AND location_ref = ?
      AND known_at < ?
)
WHERE rn = 1"""

SQL_SKU_ALLERGEN_INSERT: Final = """\
INSERT INTO sku_allergen (
    sku_id, eu14_code, level, source, claim_status,
    gtin_at_observation, observed_at, known_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"""

SQL_SKU_ALLERGEN_UPSERT: Final = """\
INSERT INTO sku_allergen (
    sku_id, eu14_code, level, source, claim_status,
    gtin_at_observation, observed_at, known_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (sku_id, eu14_code, source, observed_at) DO UPDATE SET
    level               = excluded.level,
    claim_status        = excluded.claim_status,
    gtin_at_observation = excluded.gtin_at_observation,
    known_at            = excluded.known_at"""

SQL_SKU_ALLERGEN_WITHDRAW_KASSAL_CODE: Final = (
    "UPDATE sku_allergen "
    "SET claim_status = 'withdrawn', known_at = ? "
    "WHERE sku_id = ? AND source = 'kassal' AND eu14_code = ? AND claim_status = 'active'"
)

SQL_SKU_ALLERGEN_WITHDRAW_ALL_KASSAL: Final = (
    "UPDATE sku_allergen "
    "SET claim_status = 'withdrawn', known_at = ? "
    "WHERE sku_id = ? AND source = 'kassal' AND claim_status = 'active'"
)

SQL_SKU_ALLERGEN_LIST_FOR_SKU: Final = (
    "SELECT sku_id, eu14_code, level, source, claim_status, "
    "       gtin_at_observation, observed_at, known_at "
    "FROM sku_allergen "
    "WHERE sku_id = ? "
    "ORDER BY eu14_code, source, observed_at DESC"
)

SQL_SKU_ALLERGEN_LIST_FOR_SKUS: Final = (
    "SELECT sku_id, eu14_code, level, source, claim_status, "
    "       gtin_at_observation, observed_at, known_at "
    "FROM sku_allergen "
    "WHERE sku_id IN (SELECT CAST(value AS INTEGER) FROM json_each(?)) "
    "ORDER BY sku_id, eu14_code, source, observed_at DESC"
)

SQL_SKU_LIST_WITH_NON_RESTRICTED_GTIN: Final = (
    "SELECT sku_id, store_key, ref, name, concept_key, dept, gtin "
    "FROM sku "
    "WHERE gtin IS NOT NULL AND gtin_restricted = 0 "
    "ORDER BY sku_id ASC"
)

SQL_SKU_LIST_BY_GTIN_NON_RESTRICTED: Final = (
    "SELECT sku_id, store_key, ref, name, dept, storage, gtin, qty_dimension "
    "FROM sku "
    "WHERE gtin IS NOT NULL AND gtin_restricted = 0 "
    "ORDER BY sku_id ASC"
)

SQL_SKU_LIST_BY_GTIN_NON_RESTRICTED_CART_STORES: Final = (
    "SELECT s.sku_id, s.store_key, s.ref, s.name, s.dept, s.storage, s.gtin, s.qty_dimension, "
    "       s.concept_key "
    "FROM sku s "
    "JOIN store st ON st.store_key = s.store_key "
    "WHERE s.gtin IS NOT NULL AND s.gtin_restricted = 0 AND st.kind <> 'receipt_source' "
    "ORDER BY s.sku_id ASC"
)

SQL_HOUSEHOLD_TRUSTED_SKU_ACTIVE_FOR_SKU_CODE: Final = (
    "SELECT household_id, sku_id, eu14_code, basis, trust_scope, gtin_at_grant, granted_at "
    "FROM household_trusted_sku "
    "WHERE sku_id = ? AND eu14_code = ? AND revoked_at IS NULL "
    "ORDER BY household_id ASC"
)

SQL_INBOX_ITEM_UPSERT: Final = """\
INSERT INTO inbox_items (
    household_id, item_id, fingerprint, level, kind, notify_tag,
    error_code, first_seen_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (household_id, item_id) DO UPDATE SET
    fingerprint   = excluded.fingerprint,
    level         = excluded.level,
    kind          = excluded.kind,
    notify_tag    = excluded.notify_tag,
    error_code    = excluded.error_code,
    resolved_at   = NULL,
    ignored_at    = NULL"""

SQL_ENRICHMENT_PURCHASE_COUNTS: Final = (
    "SELECT pl.sku_id, COUNT(*) AS purchase_count "
    "FROM purchase_line pl "
    "JOIN purchase_event pe ON pe.purchase_id = pl.purchase_id "
    "WHERE pe.household_id = ? AND pe.status <> 'cancelled' "
    "GROUP BY pl.sku_id "
    "ORDER BY purchase_count DESC, pl.sku_id ASC"
)

SQL_ENRICHMENT_RECENT_PURCHASE_COUNTS: Final = (
    "SELECT pl.sku_id, COUNT(*) AS purchase_count "
    "FROM purchase_line pl "
    "JOIN purchase_event pe ON pe.purchase_id = pl.purchase_id "
    "WHERE pe.household_id = ? "
    "  AND pe.status <> 'cancelled' "
    "  AND (pe.occurred_on IS NULL OR pe.occurred_on >= ?) "
    "GROUP BY pl.sku_id "
    "ORDER BY purchase_count DESC, pl.sku_id ASC"
)

SQL_ENRICHMENT_PROPOSED_SKUS: Final = (
    "SELECT DISTINCT pl.sku_id "
    "FROM proposal_lines pl "
    "JOIN cart_proposals cp ON cp.proposal_id = pl.proposal_id "
    "WHERE cp.household_id = ? "
    "ORDER BY pl.sku_id ASC"
)

SQL_ENRICHMENT_ACTIVE_POLICY_SKUS: Final = (
    "SELECT sku_id, policy "
    "FROM product_policy "
    "WHERE household_id = ? "
    "  AND sku_id IS NOT NULL "
    "  AND effective_until IS NULL "
    "ORDER BY sku_id ASC"
)

SQL_ENRICHMENT_LATEST_KASSAL_BY_SKU: Final = (
    "SELECT sku_id, MAX(observed_at) AS latest_observed_at "
    "FROM sku_allergen "
    "WHERE source = 'kassal' AND claim_status = 'active' "
    "GROUP BY sku_id"
)

SQL_ITEM_INSERT: Final = (
    "INSERT INTO item (canonical_name, dept, storage, created_at) VALUES (?, ?, ?, ?)"
)

SQL_ITEM_SKU_GET_BY_SKU: Final = (
    "SELECT item_id, sku_id, evidence, confidence, verified_by, created_at "
    "FROM item_sku "
    "WHERE sku_id = ?"
)

SQL_ITEM_SKU_INSERT: Final = (
    "INSERT INTO item_sku (item_id, sku_id, evidence, confidence, verified_by, created_at) "
    "VALUES (?, ?, ?, ?, ?, ?)"
)

SQL_SKU_SIMILARITY_PRIOR_UPSERT: Final = """\
INSERT INTO sku_similarity_prior (sku_a_id, sku_b_id, method, score, computed_at)
VALUES (?, ?, ?, ?, ?)
ON CONFLICT (sku_a_id, sku_b_id, method) DO UPDATE SET
    score       = excluded.score,
    computed_at = excluded.computed_at"""

SQL_PANTRY_GET: Final = (
    "SELECT household_id, concept_key, item_id, estimated_units_milli, "
    "       residual_dimension, residual_amount_milli, last_confirmed_at, "
    "       confirmed_units_milli, confidence, updated_at "
    "FROM pantry "
    "WHERE household_id = ? AND concept_key = ?"
)

SQL_PANTRY_UPSERT: Final = """\
INSERT INTO pantry (
    household_id, concept_key, item_id, estimated_units_milli,
    residual_dimension, residual_amount_milli, last_confirmed_at,
    confirmed_units_milli, confidence, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (household_id, concept_key) DO UPDATE SET
    item_id               = COALESCE(excluded.item_id, pantry.item_id),
    estimated_units_milli = excluded.estimated_units_milli,
    residual_dimension    = excluded.residual_dimension,
    residual_amount_milli = excluded.residual_amount_milli,
    confidence            = excluded.confidence,
    updated_at            = excluded.updated_at"""

SQL_PURCHASE_EVENT_MARK_ABSORBED: Final = (
    "UPDATE purchase_event "
    "SET pantry_absorbed_at = ? "
    "WHERE purchase_id = ? AND pantry_absorbed_at IS NULL"
)

# ---------------------------------------------------------------------------
# Household allergen attestations, trust grants, rules & settings
# ---------------------------------------------------------------------------

SQL_HOUSEHOLD_SKU_ALLERGEN_INSERT: Final = """\
INSERT INTO household_sku_allergen (
    household_id, sku_id, eu14_code, level, claim_status,
    gtin_at_observation, evidence_revision, confirmed_via,
    observed_at, known_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""

SQL_HOUSEHOLD_SKU_ALLERGEN_LIST_FOR_SKU: Final = (
    "SELECT attestation_id, household_id, sku_id, eu14_code, level, claim_status, "
    "       gtin_at_observation, evidence_revision, confirmed_via, "
    "       observed_at, known_at "
    "FROM household_sku_allergen "
    "WHERE household_id = ? AND sku_id = ? "
    "ORDER BY eu14_code, known_at DESC"
)

SQL_HOUSEHOLD_SKU_ALLERGEN_LIST_FOR_SKUS: Final = (
    "SELECT attestation_id, household_id, sku_id, eu14_code, level, claim_status, "
    "       gtin_at_observation, evidence_revision, confirmed_via, "
    "       observed_at, known_at "
    "FROM household_sku_allergen "
    "WHERE household_id = ? "
    "  AND sku_id IN (SELECT CAST(value AS INTEGER) FROM json_each(?)) "
    "ORDER BY sku_id, eu14_code, known_at DESC"
)

SQL_HOUSEHOLD_TRUSTED_SKU_INSERT: Final = """\
INSERT INTO household_trusted_sku (
    household_id, sku_id, eu14_code, basis, trust_scope,
    gtin_at_grant, granted_at, revoked_at, revoke_reason, note
) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?)"""

SQL_HOUSEHOLD_TRUSTED_SKU_REVOKE: Final = (
    "UPDATE household_trusted_sku "
    "SET revoked_at = ?, revoke_reason = ? "
    "WHERE household_id = ? AND sku_id = ? AND eu14_code = ? AND revoked_at IS NULL"
)

SQL_HOUSEHOLD_TRUSTED_SKU_LIST_ACTIVE: Final = (
    "SELECT household_id, sku_id, eu14_code, basis, trust_scope, "
    "       gtin_at_grant, granted_at, revoked_at, revoke_reason, note "
    "FROM household_trusted_sku "
    "WHERE household_id = ? AND revoked_at IS NULL "
    "ORDER BY sku_id, eu14_code"
)

SQL_HOUSEHOLD_TRUSTED_SKU_LIST_FOR_SKUS: Final = (
    "SELECT household_id, sku_id, eu14_code, basis, trust_scope, "
    "       gtin_at_grant, granted_at, revoked_at, revoke_reason, note "
    "FROM household_trusted_sku "
    "WHERE household_id = ? AND revoked_at IS NULL "
    "  AND sku_id IN (SELECT CAST(value AS INTEGER) FROM json_each(?)) "
    "ORDER BY sku_id, eu14_code"
)

SQL_HOUSEHOLD_RULES_INSERT: Final = """\
INSERT INTO household_rules (
    household_id, rule_id, kind, pattern, match_on, eu14_code,
    severity, allow_may_contain, max_per_week, weekday, member_id,
    reason, source, effective_from, effective_until, created_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)"""

SQL_HOUSEHOLD_RULES_CLOSE: Final = (
    "UPDATE household_rules "
    "SET effective_until = ? "
    "WHERE household_id = ? AND rule_id = ? AND effective_until IS NULL"
)

SQL_HOUSEHOLD_RULES_LIST_ACTIVE: Final = (
    "SELECT version_id, household_id, rule_id, kind, pattern, match_on, eu14_code, "
    "       severity, allow_may_contain, max_per_week, weekday, member_id, "
    "       reason, source, effective_from, effective_until, created_at "
    "FROM household_rules "
    "WHERE household_id = ? AND effective_until IS NULL "
    "ORDER BY severity, kind, rule_id"
)

SQL_HOUSEHOLD_SETTING_INSERT: Final = """\
INSERT INTO household_setting (
    household_id, key, value_json, provenance, source,
    effective_from, effective_until, created_at
) VALUES (?, ?, ?, ?, ?, ?, NULL, ?)"""

SQL_HOUSEHOLD_SETTING_CLOSE: Final = (
    "UPDATE household_setting "
    "SET effective_until = ? "
    "WHERE household_id = ? AND key = ? AND effective_until IS NULL"
)

SQL_HOUSEHOLD_SETTING_GET_ACTIVE: Final = (
    "SELECT setting_id, household_id, key, value_json, provenance, source, "
    "       effective_from, effective_until, created_at "
    "FROM household_setting "
    "WHERE household_id = ? AND key = ? AND effective_until IS NULL"
)

SQL_HOUSEHOLD_SETTING_AS_OF: Final = (
    "SELECT setting_id, household_id, key, value_json, provenance, source, "
    "       effective_from, effective_until, created_at "
    "FROM household_setting "
    "WHERE household_id = ? AND key = ? AND effective_from <= ? "
    "  AND (effective_until IS NULL OR effective_until > ?) "
    "ORDER BY effective_from DESC, setting_id DESC LIMIT 1"
)

# ---------------------------------------------------------------------------
# Unified Purchases: purchase_event, purchase_line, purchase_line_removal, purchase_recipe
# ---------------------------------------------------------------------------

SQL_PURCHASE_EVENT_INSERT: Final = """\
INSERT INTO purchase_event (
    household_id, store_key, external_ref, kind, kind_source, status,
    ordered_at, occurred_on, occurred_at, cutoff_at, total_minor,
    delivery_fee_minor, currency, is_special_event, pantry_absorbed_at,
    settled_at, fetched_at, known_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""

SQL_PURCHASE_EVENT_GET_BY_REF: Final = (
    "SELECT purchase_id, household_id, store_key, external_ref, kind, kind_source, status, "
    "       ordered_at, occurred_on, occurred_at, cutoff_at, total_minor, "
    "       delivery_fee_minor, currency, is_special_event, pantry_absorbed_at, "
    "       settled_at, fetched_at, known_at "
    "FROM purchase_event "
    "WHERE household_id = ? AND store_key = ? AND external_ref = ?"
)

SQL_PURCHASE_EVENT_GET_BY_ID: Final = (
    "SELECT purchase_id, household_id, store_key, external_ref, kind, kind_source, status, "
    "       ordered_at, occurred_on, occurred_at, cutoff_at, total_minor, "
    "       delivery_fee_minor, currency, is_special_event, pantry_absorbed_at, "
    "       settled_at, fetched_at, known_at "
    "FROM purchase_event "
    "WHERE household_id = ? AND purchase_id = ?"
)

SQL_PURCHASE_EVENT_UPDATE_FULL: Final = (
    "UPDATE purchase_event "
    "SET kind = ?, kind_source = ?, status = ?, "
    "    ordered_at = COALESCE(?, ordered_at), "
    "    occurred_on = COALESCE(?, occurred_on), "
    "    occurred_at = COALESCE(?, occurred_at), "
    "    cutoff_at = COALESCE(?, cutoff_at), "
    "    total_minor = ?, delivery_fee_minor = ?, currency = ?, fetched_at = ? "
    "WHERE purchase_id = ?"
)

SQL_PURCHASE_EVENT_LIST_BY_KIND: Final = (
    "SELECT purchase_id, household_id, store_key, external_ref, kind, kind_source, status, "
    "       ordered_at, occurred_on, occurred_at, cutoff_at, total_minor, "
    "       delivery_fee_minor, currency, is_special_event, pantry_absorbed_at, "
    "       settled_at, fetched_at, known_at "
    "FROM purchase_event "
    "WHERE household_id = ? AND kind = ? AND status <> 'cancelled' "
    "ORDER BY occurred_on DESC, purchase_id DESC"
)

SQL_PURCHASE_LINE_INSERT: Final = """\
INSERT INTO purchase_line (
    purchase_id, sku_id, name_at_purchase, quantity_milli,
    gross_minor, currency, had_discount, from_recipe_id
) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"""

SQL_PURCHASE_LINE_LIST_FOR_PURCHASE: Final = (
    "SELECT purchase_id, sku_id, name_at_purchase, quantity_milli, "
    "       gross_minor, currency, had_discount, from_recipe_id "
    "FROM purchase_line "
    "WHERE purchase_id = ? "
    "ORDER BY sku_id"
)

SQL_PURCHASE_LINE_COUNT_FOR_PURCHASE: Final = (
    "SELECT COUNT(*) FROM purchase_line WHERE purchase_id = ?"
)

SQL_PURCHASE_LINE_DELETE_FOR_PURCHASE: Final = "DELETE FROM purchase_line WHERE purchase_id = ?"

SQL_PURCHASE_LINE_REMOVAL_DELETE_POST_CHECKOUT: Final = (
    "DELETE FROM purchase_line_removal WHERE purchase_id = ? AND origin = 'post_checkout'"
)

SQL_PURCHASE_RECIPE_DELETE_FOR_PURCHASE: Final = "DELETE FROM purchase_recipe WHERE purchase_id = ?"

SQL_PURCHASE_LINE_REMOVAL_INSERT: Final = """\
INSERT INTO purchase_line_removal (
    purchase_id, sku_id, removed_quantity_milli, removed_gross_minor, origin
) VALUES (?, ?, ?, ?, ?)"""

SQL_PURCHASE_LINE_REMOVAL_LIST_FOR_PURCHASE: Final = (
    "SELECT purchase_id, sku_id, removed_quantity_milli, removed_gross_minor, origin "
    "FROM purchase_line_removal "
    "WHERE purchase_id = ? "
    "ORDER BY sku_id, origin"
)

SQL_PURCHASE_RECIPE_INSERT: Final = """\
INSERT INTO purchase_recipe (
    purchase_id, household_id, recipe_id, title_at_purchase, provider_name
) VALUES (?, ?, ?, ?, ?)"""

SQL_PURCHASE_RECIPE_LIST_FOR_PURCHASE: Final = (
    "SELECT purchase_id, household_id, recipe_id, title_at_purchase, provider_name "
    "FROM purchase_recipe "
    "WHERE purchase_id = ? "
    "ORDER BY recipe_id"
)

# ---------------------------------------------------------------------------
# Zero-leak replay queries (Spec 03 §9.1)
# ---------------------------------------------------------------------------

SQL_REPLAY_SKU_LIST_ALL: Final = (
    "SELECT sku_id, store_key, ref, name, concept_key, brand, gtin, "
    "       dept, storage, store_category_key, "
    "       qty_dimension, qty_amount_milli, qty_sale_unit, qty_pack_count "
    "FROM sku "
    "ORDER BY sku_id"
)

SQL_REPLAY_ITEM_SKU_LIST_ALL: Final = "SELECT sku_id, item_id FROM item_sku ORDER BY sku_id"

SQL_REPLAY_TARGET_ORDERS: Final = (
    "SELECT purchase_id, household_id, store_key, external_ref, kind, kind_source, status, "
    "       occurred_on, occurred_at, known_at, settled_at, total_minor, "
    "       delivery_fee_minor, currency, is_special_event "
    "FROM purchase_event "
    "WHERE household_id = :household_id "
    "  AND status <> 'cancelled' "
    "  AND kind = 'main_order' "
    "  AND (:store_key IS NULL OR store_key = :store_key) "
    "ORDER BY occurred_on ASC, purchase_id ASC"
)

SQL_REPLAY_PURCHASES_BEFORE: Final = (
    "SELECT purchase_id, household_id, store_key, external_ref, kind, kind_source, status, "
    "       occurred_on, occurred_at, known_at, settled_at, total_minor, "
    "       delivery_fee_minor, currency, is_special_event "
    "FROM purchase_event "
    "WHERE household_id = :household_id "
    "  AND status <> 'cancelled' "
    "  AND occurred_on < :cutoff_on "
    "  AND known_at < :decision_instant "
    "ORDER BY occurred_on ASC, purchase_id ASC"
)

SQL_REPLAY_PURCHASES_BEFORE_LEGACY: Final = (
    "SELECT purchase_id, household_id, store_key, external_ref, kind, kind_source, status, "
    "       occurred_on, occurred_at, known_at, settled_at, total_minor, "
    "       delivery_fee_minor, currency, is_special_event "
    "FROM purchase_event "
    "WHERE household_id = :household_id "
    "  AND status <> 'cancelled' "
    "  AND occurred_on < :cutoff_on "
    "ORDER BY occurred_on ASC, purchase_id ASC"
)

SQL_REPLAY_OFFER_AS_OF: Final = (
    "SELECT sku_id, location_ref, observed_on, source, amount_minor, currency, "
    "       available, observed_at, known_at "
    "FROM offer_observation "
    "WHERE sku_id = :sku_id "
    "  AND location_ref = :location_ref "
    "  AND observed_on <= :cutoff_on "
    "  AND observed_at < :decision_instant "
    "  AND known_at < :decision_instant "
    "ORDER BY observed_at DESC, "
    "         CASE source "
    "             WHEN 'order' THEN 1 "
    "             WHEN 'receipt' THEN 2 "
    "             WHEN 'catalogue' THEN 3 "
    "             WHEN 'enricher' THEN 4 "
    "             ELSE 5 "
    "         END ASC, "
    "         observed_on DESC, "
    "         known_at DESC"
)

SQL_REPLAY_SETTINGS_AS_OF: Final = (
    "SELECT key, value_json, effective_from "
    "FROM household_setting "
    "WHERE household_id = :household_id "
    "  AND effective_from <= :cutoff_at "
    "  AND (effective_until IS NULL OR effective_until > :cutoff_at) "
    "ORDER BY effective_from ASC, setting_id ASC"
)

SQL_REPLAY_MEMBERS_AS_OF: Final = (
    "SELECT member_id, role, portion_factor, effective_from, effective_until "
    "FROM household_member "
    "WHERE household_id = :household_id "
    "  AND effective_from <= :cutoff_at "
    "  AND (effective_until IS NULL OR effective_until > :cutoff_at) "
    "ORDER BY member_id ASC"
)

SQL_REPLAY_RULES_AS_OF: Final = (
    "SELECT rule_id, kind, pattern, match_on, eu14_code, severity, "
    "       allow_may_contain, max_per_week, weekday, member_id, reason "
    "FROM household_rules "
    "WHERE household_id = :household_id "
    "  AND effective_from <= :cutoff_at "
    "  AND (effective_until IS NULL OR effective_until > :cutoff_at) "
    "ORDER BY rule_id ASC"
)

SQL_REPLAY_POLICIES_AS_OF: Final = (
    "SELECT policy_id, policy, sku_id, concept_pattern, group_key, prefer_sku_id, "
    "       bulk_threshold_milli, weeks_per_unit, max_units_per_week_milli, "
    "       min_units_per_week_milli, member_min_units_milli, keep_units_milli, "
    "       reason, source, effective_from, effective_until "
    "FROM product_policy "
    "WHERE household_id = :household_id "
    "  AND effective_from <= :cutoff_at "
    "  AND (effective_until IS NULL OR effective_until > :cutoff_at) "
    "ORDER BY policy_id ASC"
)

SQL_REPLAY_SUBSTITUTIONS_AS_OF: Final = (
    "SELECT from_sku_id, to_sku_id, reason, confidence, source, effective_from, effective_until "
    "FROM substitutions "
    "WHERE household_id = :household_id "
    "  AND effective_from <= :cutoff_at "
    "  AND (effective_until IS NULL OR effective_until > :cutoff_at) "
    "ORDER BY from_sku_id ASC, to_sku_id ASC"
)

SQL_REPLAY_TRUSTED_SKUS_AS_OF: Final = (
    "SELECT sku_id, eu14_code, basis, trust_scope, gtin_at_grant, granted_at, revoked_at "
    "FROM household_trusted_sku "
    "WHERE household_id = :household_id "
    "  AND granted_at <= :cutoff_at "
    "  AND (revoked_at IS NULL OR revoked_at > :cutoff_at) "
    "ORDER BY sku_id ASC, eu14_code ASC"
)

SQL_REPLAY_PRESENCE_AS_OF: Final = (
    "SELECT slot_date, dinner_needed, adults_home, kids_home, max_prep_minutes, "
    "       occasion, confidence, source, effective_from, effective_until "
    "FROM presence_slots "
    "WHERE household_id = :household_id "
    "  AND slot_date >= :start_on "
    "  AND slot_date <= :end_on "
    "  AND effective_from <= :cutoff_at "
    "  AND (effective_until IS NULL OR effective_until > :cutoff_at) "
    "ORDER BY slot_date ASC, source ASC"
)

SQL_REPLAY_RECURRING_MEALS_AS_OF: Final = (
    "SELECT meal_id, name, per_weekday_json, effective_from, effective_until "
    "FROM recurring_meals "
    "WHERE household_id = :household_id "
    "  AND effective_from <= :cutoff_at "
    "  AND (effective_until IS NULL OR effective_until > :cutoff_at) "
    "ORDER BY meal_id ASC"
)

SQL_REPLAY_RECIPES_ALL: Final = (
    "SELECT recipe_id, source, title, prep_minutes, ingredients_json, kinds_json, "
    "       base_portions, default_portions, times_used, last_used_on, liked "
    "FROM recipes "
    "WHERE household_id = :household_id "
    "ORDER BY recipe_id ASC"
)

SQL_REPLAY_SKU_ALLERGENS_AS_OF: Final = (
    "SELECT sku_id, eu14_code, level, source, claim_status, gtin_at_observation, observed_at "
    "FROM sku_allergen "
    "WHERE sku_id = :sku_id "
    "  AND known_at < :cutoff_at "
    "  AND claim_status = 'active' "
    "ORDER BY observed_at ASC, eu14_code ASC, source ASC"
)

SQL_REPLAY_PURCHASE_LINES_FOR_HOUSEHOLD: Final = (
    "SELECT pl.purchase_id, pl.sku_id, pl.name_at_purchase, pl.quantity_milli, "
    "       pl.gross_minor, pl.currency, pl.had_discount, pl.from_recipe_id "
    "FROM purchase_line pl "
    "JOIN purchase_event pe ON pe.purchase_id = pl.purchase_id "
    "WHERE pe.household_id = :household_id "
    "ORDER BY pl.purchase_id, pl.sku_id"
)

SQL_REPLAY_PURCHASE_REMOVALS_FOR_HOUSEHOLD: Final = (
    "SELECT pr.purchase_id, pr.sku_id, pr.removed_quantity_milli, "
    "       pr.removed_gross_minor, pr.origin "
    "FROM purchase_line_removal pr "
    "JOIN purchase_event pe ON pe.purchase_id = pr.purchase_id "
    "WHERE pe.household_id = :household_id "
    "ORDER BY pr.purchase_id, pr.sku_id, pr.origin"
)

SQL_REPLAY_PURCHASE_RECIPES_FOR_HOUSEHOLD: Final = (
    "SELECT pr.purchase_id, pr.household_id, pr.recipe_id, pr.title_at_purchase, pr.provider_name "
    "FROM purchase_recipe pr "
    "JOIN purchase_event pe ON pe.purchase_id = pr.purchase_id "
    "WHERE pe.household_id = :household_id "
    "  AND pr.household_id = pe.household_id "
    "ORDER BY pr.purchase_id, pr.recipe_id"
)

SQL_REPLAY_ORACLE_RECIPES_FOR_PURCHASE: Final = (
    "SELECT pr.purchase_id, pr.household_id, pr.recipe_id, pr.title_at_purchase, pr.provider_name "
    "FROM purchase_recipe pr "
    "JOIN purchase_event pe ON pe.purchase_id = pr.purchase_id "
    "WHERE pr.purchase_id = :purchase_id "
    "  AND pr.household_id = pe.household_id "
    "ORDER BY pr.recipe_id"
)

SQL_REPLAY_OFFERS_ALL_AS_OF: Final = (
    "SELECT sku_id, location_ref, observed_on, source, amount_minor, currency, "
    "       available, observed_at, known_at "
    "FROM offer_observation "
    "WHERE location_ref = :location_ref "
    "  AND observed_on <= :cutoff_on "
    "  AND observed_at < :decision_instant "
    "  AND known_at < :decision_instant "
    "ORDER BY sku_id ASC, observed_at DESC, "
    "         CASE source "
    "             WHEN 'order' THEN 1 "
    "             WHEN 'receipt' THEN 2 "
    "             WHEN 'catalogue' THEN 3 "
    "             WHEN 'enricher' THEN 4 "
    "             ELSE 5 "
    "         END ASC, "
    "         observed_on DESC, "
    "         known_at DESC"
)

SQL_REPLAY_SKU_ALLERGENS_ALL_AS_OF: Final = (
    "SELECT sku_id, eu14_code, level, source, claim_status, gtin_at_observation, observed_at "
    "FROM sku_allergen "
    "WHERE known_at < :cutoff_at "
    "  AND claim_status = 'active' "
    "ORDER BY sku_id ASC, observed_at ASC, eu14_code ASC, source ASC"
)

SQL_REPLAY_HOUSEHOLD_ALLERGENS_ALL_AS_OF: Final = (
    "SELECT sku_id, eu14_code, level, claim_status, gtin_at_observation, "
    "       evidence_revision, confirmed_via, observed_at "
    "FROM household_sku_allergen "
    "WHERE household_id = :household_id "
    "  AND known_at < :cutoff_at "
    "  AND claim_status = 'active' "
    "ORDER BY sku_id ASC, observed_at ASC, attestation_id ASC"
)

SQL_REPLAY_HOUSEHOLD_ALLERGENS_AS_OF: Final = (
    "SELECT sku_id, eu14_code, level, claim_status, gtin_at_observation, "
    "       evidence_revision, confirmed_via, observed_at "
    "FROM household_sku_allergen "
    "WHERE household_id = :household_id "
    "  AND sku_id = :sku_id "
    "  AND known_at < :cutoff_at "
    "  AND claim_status = 'active' "
    "ORDER BY observed_at ASC, attestation_id ASC"
)

# ---------------------------------------------------------------------------
# Phase 5: Auth Tokens, Action Log & MCP Idempotency
# ---------------------------------------------------------------------------

SQL_API_TOKEN_INSERT: Final = """\
INSERT INTO api_tokens (
    token_id, household_id, label, scope, token_hash,
    created_at, expires_at, revoked_at, last_used_at
) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL)"""  # noqa: S105

SQL_API_TOKEN_GET_BY_HASH: Final = (
    "SELECT token_id, household_id, label, scope, token_hash, "  # noqa: S105
    "       created_at, expires_at, revoked_at, last_used_at "
    "FROM api_tokens "
    "WHERE token_hash = ?"
)

SQL_API_TOKEN_LIST_FOR_HOUSEHOLD: Final = (
    "SELECT token_id, household_id, label, scope, created_at, expires_at, revoked_at, last_used_at "  # noqa: S105
    "FROM api_tokens "
    "WHERE household_id = ? "
    "ORDER BY created_at DESC, token_id ASC"
)

SQL_API_TOKEN_REVOKE: Final = (
    "UPDATE api_tokens "  # noqa: S105
    "SET revoked_at = ? "
    "WHERE household_id = ? AND token_id = ? AND revoked_at IS NULL"
)

SQL_API_TOKEN_TOUCH_LAST_USED: Final = "UPDATE api_tokens SET last_used_at = ? WHERE token_id = ?"  # noqa: S105

SQL_ACTION_LOG_INSERT: Final = """\
INSERT INTO action_log (
    household_id, actor, scope, tool_or_job, mutating, ok, error_code,
    idempotency_key, args_sha256, result_summary_json, duration_ms, created_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""

SQL_ACTION_LOG_LIST_RECENT: Final = (
    "SELECT action_id, household_id, actor, scope, tool_or_job, mutating, ok, "
    "       error_code, idempotency_key, args_sha256, result_summary_json, "
    "       duration_ms, created_at "
    "FROM action_log "
    "WHERE household_id = ? "
    "ORDER BY created_at DESC, action_id DESC "
    "LIMIT ?"
)

SQL_ACTION_LOG_PRUNE_OLD: Final = "DELETE FROM action_log WHERE household_id = ? AND created_at < ?"

SQL_MCP_IDEMPOTENCY_GET: Final = (
    "SELECT args_sha256, result_json, created_at "
    "FROM mcp_idempotency "
    "WHERE household_id = ? AND scope = ? AND tool = ? AND idempotency_key = ?"
)

SQL_MCP_IDEMPOTENCY_INSERT: Final = """\
INSERT INTO mcp_idempotency (
    household_id, scope, tool, idempotency_key, args_sha256, result_json, created_at
) VALUES (?, ?, ?, ?, ?, ?, ?)"""

SQL_MCP_IDEMPOTENCY_PRUNE_OLD: Final = "DELETE FROM mcp_idempotency WHERE created_at < ?"

# ---------------------------------------------------------------------------
# Phase 5: Calendar & Presence Repositories
# ---------------------------------------------------------------------------

SQL_CALENDAR_EVENT_GET: Final = (
    "SELECT household_id, source_key, uid, summary, summary_sha256, starts_at, ends_at, "
    "       all_day, classification, classified_by, classified_at, affects_dinner, "
    "       guests_adults, guests_children, confidence, attribution_json, "
    "       last_seen_at, tombstoned_at "
    "FROM calendar_events "
    "WHERE household_id = ? AND source_key = ? AND uid = ?"
)

SQL_CALENDAR_EVENT_UPSERT_NEW: Final = """\
INSERT INTO calendar_events (
    household_id, source_key, uid, summary, summary_sha256, starts_at, ends_at,
    all_day, classification, classified_by, classified_at, affects_dinner,
    guests_adults, guests_children, confidence, attribution_json,
    last_seen_at, tombstoned_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, 0, 0, 0, NULL, NULL, ?, NULL)"""

SQL_CALENDAR_EVENT_UPDATE_KEEP_CLASS: Final = (
    "UPDATE calendar_events "
    "SET summary = ?, summary_sha256 = ?, starts_at = ?, ends_at = ?, "
    "    all_day = ?, last_seen_at = ?, tombstoned_at = NULL "
    "WHERE household_id = ? AND source_key = ? AND uid = ?"
)

SQL_CALENDAR_EVENT_UPDATE_RESET_CLASS: Final = (
    "UPDATE calendar_events "
    "SET summary = ?, summary_sha256 = ?, starts_at = ?, ends_at = ?, "
    "    all_day = ?, classification = NULL, classified_by = NULL, classified_at = NULL, "
    "    affects_dinner = 0, last_seen_at = ?, tombstoned_at = NULL "
    "WHERE household_id = ? AND source_key = ? AND uid = ?"
)

SQL_CALENDAR_EVENT_CLASSIFY: Final = (
    "UPDATE calendar_events "
    "SET classification = ?, classified_by = ?, classified_at = ?, "
    "    affects_dinner = ?, guests_adults = ?, guests_children = ?, confidence = ?, "
    "    attribution_json = ? "
    "WHERE household_id = ? AND uid = ? AND tombstoned_at IS NULL"
)

SQL_CALENDAR_EVENT_LIST_WINDOW: Final = (
    "SELECT household_id, source_key, uid, summary, summary_sha256, starts_at, ends_at, "
    "       all_day, classification, classified_by, classified_at, affects_dinner, "
    "       guests_adults, guests_children, confidence, attribution_json, "
    "       last_seen_at, tombstoned_at "
    "FROM calendar_events "
    "WHERE household_id = ? AND source_key = ? "
    "  AND tombstoned_at IS NULL "
    "  AND starts_at < ? AND ends_at > ? "
    "ORDER BY starts_at ASC, uid ASC"
)

SQL_CALENDAR_EVENT_TOMBSTONE: Final = (
    "UPDATE calendar_events "
    "SET tombstoned_at = ? "
    "WHERE household_id = ? AND source_key = ? AND uid = ? AND tombstoned_at IS NULL"
)

SQL_PRESENCE_SLOTS_CLOSE_ACTIVE: Final = (
    "UPDATE presence_slots "
    "SET effective_until = ? "
    "WHERE household_id = ? AND slot_date = ? AND source = ? AND effective_until IS NULL"
)

SQL_PRESENCE_SLOTS_INSERT: Final = """\
INSERT INTO presence_slots (
    household_id, slot_date, dinner_needed, adults_home, kids_home,
    max_prep_minutes, occasion, confidence, evidence_json, source,
    effective_from, effective_until, computed_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)"""

SQL_PRESENCE_SLOTS_LIST_ACTIVE_RANGE: Final = (
    "SELECT slot_id, slot_date, dinner_needed, adults_home, kids_home, "
    "       max_prep_minutes, occasion, confidence, evidence_json, source, "
    "       effective_from, effective_until, computed_at "
    "FROM presence_slots "
    "WHERE household_id = ? AND slot_date >= ? AND slot_date <= ? AND effective_until IS NULL "
    "ORDER BY slot_date ASC, source ASC"
)

# ---------------------------------------------------------------------------
# Phase 5: Inbox, Questions, Messages, Feedback, Facts, Members, Settings
# ---------------------------------------------------------------------------

SQL_INBOX_LIST_OPEN: Final = (
    "SELECT household_id, item_id, fingerprint, level, kind, notify_tag, error_code, "
    "       first_seen_at, claimed_at, notified_at, ignored_at, opened_at, "
    "       resolved_at, thread_id "
    "FROM inbox_items "
    "WHERE household_id = ? AND resolved_at IS NULL AND ignored_at IS NULL "
    "ORDER BY first_seen_at ASC, item_id ASC"
)

SQL_INBOX_GET: Final = (
    "SELECT household_id, item_id, fingerprint, level, kind, notify_tag, error_code, "
    "       first_seen_at, claimed_at, notified_at, ignored_at, opened_at, "
    "       resolved_at, thread_id "
    "FROM inbox_items "
    "WHERE household_id = ? AND item_id = ?"
)

SQL_INBOX_MARK_NOTIFIED: Final = (
    "UPDATE inbox_items "
    "SET notified_at = ? "
    "WHERE household_id = ? AND item_id = ? AND fingerprint = ?"
)

SQL_INBOX_RESOLVE: Final = (
    "UPDATE inbox_items "
    "SET resolved_at = ? "
    "WHERE household_id = ? AND item_id = ? AND resolved_at IS NULL"
)

SQL_INBOX_COUNT_NOTIFIED_SINCE: Final = (
    "SELECT COUNT(*) "
    "FROM inbox_items "
    "WHERE household_id = ? AND notified_at IS NOT NULL AND notified_at >= ?"
)

SQL_QUESTIONS_INSERT: Final = """\
INSERT INTO questions (
    household_id, subject, question_reason_code, question_params_json,
    question_text, options_json, form_json, expected_value_minor, currency,
    status, expires_at, created_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)"""

SQL_QUESTIONS_GET: Final = (
    "SELECT question_id, household_id, subject, question_reason_code, question_params_json, "
    "       question_text, options_json, form_json, expected_value_minor, currency, "
    "       status, answer, answered_by, answered_at, asked_via, asked_at, expires_at, created_at "
    "FROM questions "
    "WHERE household_id = ? AND question_id = ?"
)

SQL_QUESTIONS_LIST_OPEN: Final = (
    "SELECT question_id, household_id, subject, question_reason_code, question_params_json, "
    "       question_text, options_json, form_json, expected_value_minor, currency, "
    "       status, answer, answered_by, answered_at, asked_via, asked_at, expires_at, created_at "
    "FROM questions "
    "WHERE household_id = ? AND status = 'open' "
    "ORDER BY expected_value_minor DESC, question_id ASC"
)

SQL_QUESTIONS_ANSWER: Final = (
    "UPDATE questions "
    "SET status = 'answered', answer = ?, answered_by = ?, answered_at = ? "
    "WHERE household_id = ? AND question_id = ? AND status = 'open'"
)

SQL_QUESTIONS_EXPIRE: Final = (
    "UPDATE questions "
    "SET status = 'expired' "
    "WHERE household_id = ? AND status = 'open' AND expires_at IS NOT NULL AND expires_at <= ?"
)

SQL_QUESTIONS_MARK_ASKED: Final = (
    "UPDATE questions SET asked_via = ?, asked_at = ? WHERE household_id = ? AND question_id = ?"
)

SQL_MESSAGES_INSERT: Final = """\
INSERT INTO messages (
    household_id, role, content, channel, author, action_id, created_at
) VALUES (?, ?, ?, ?, ?, ?, ?)"""

SQL_MESSAGES_LIST_RECENT: Final = (
    "SELECT message_id, role, content, channel, author, action_id, created_at "
    "FROM messages "
    "WHERE household_id = ? "
    "ORDER BY created_at DESC, message_id DESC "
    "LIMIT ?"
)

SQL_FEEDBACK_INSERT: Final = """\
INSERT INTO feedback (
    household_id, channel, author, anchor_kind, anchor_id, choice, words,
    status, outcome, became_json, action_id, reading, missing, gap_class,
    fixed_in, note, told_at, created_at, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""

SQL_FEEDBACK_GET: Final = (
    "SELECT feedback_id, household_id, channel, author, anchor_kind, anchor_id, choice, words, "
    "       status, outcome, missing, gap_class, created_at "
    "FROM feedback "
    "WHERE household_id = ? AND feedback_id = ?"
)

SQL_FACTS_SUPERSEDE: Final = (
    "UPDATE facts "
    "SET active = 0, superseded_by = ? "
    "WHERE household_id = ? AND subject = ? AND predicate = ? AND active = 1 AND fact_id <> ?"
)

SQL_FACTS_INSERT: Final = """\
INSERT INTO facts (
    household_id, subject, predicate, value, confidence, source,
    evidence_json, learned_at, superseded_by, active
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, 1)"""

SQL_FACTS_LIST_ACTIVE: Final = (
    "SELECT fact_id, subject, predicate, value, confidence, source, evidence_json, learned_at "
    "FROM facts "
    "WHERE household_id = ? AND active = 1 "
    "ORDER BY learned_at DESC, fact_id DESC"
)

SQL_HOUSEHOLD_MEMBER_LIST_ACTIVE: Final = (
    "SELECT version_id, member_id, label, role, birth_year, portion_factor, "
    "       external_entity_ref, diet_json, source, effective_from "
    "FROM household_member "
    "WHERE household_id = ? AND effective_until IS NULL "
    "ORDER BY member_id ASC"
)

SQL_HOUSEHOLD_MEMBER_CLOSE: Final = (
    "UPDATE household_member "
    "SET effective_until = ? "
    "WHERE household_id = ? AND member_id = ? AND effective_until IS NULL"
)

SQL_HOUSEHOLD_MEMBER_INSERT: Final = """\
INSERT INTO household_member (
    household_id, member_id, label, role, birth_year, portion_factor,
    external_entity_ref, diet_json, source, effective_from, effective_until, created_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)"""

SQL_HOUSEHOLD_RULES_COUNT_FOR_MEMBER: Final = (
    "SELECT COUNT(*) "
    "FROM household_rules "
    "WHERE household_id = ? AND member_id = ? AND effective_until IS NULL"
)

SQL_HOUSEHOLD_RULES_GET_ACTIVE: Final = (
    "SELECT version_id, household_id, rule_id, kind, pattern, match_on, eu14_code, "
    "       severity, allow_may_contain, max_per_week, weekday, member_id, "
    "       reason, source, effective_from, effective_until, created_at "
    "FROM household_rules "
    "WHERE household_id = ? AND rule_id = ? AND effective_until IS NULL"
)

SQL_HOUSEHOLD_SETTING_LIST_ACTIVE: Final = (
    "SELECT key, value_json, provenance, source, effective_from "
    "FROM household_setting "
    "WHERE household_id = ? AND effective_until IS NULL "
    "ORDER BY key ASC"
)

SQL_RECURRING_MEALS_LIST_ACTIVE: Final = (
    "SELECT version_id, meal_id, name, per_weekday_json, member_ids_json, source, effective_from "
    "FROM recurring_meals "
    "WHERE household_id = ? AND effective_until IS NULL "
    "ORDER BY meal_id ASC"
)

SQL_RECURRING_MEALS_CLOSE: Final = (
    "UPDATE recurring_meals "
    "SET effective_until = ? "
    "WHERE household_id = ? AND meal_id = ? AND effective_until IS NULL"
)

SQL_RECURRING_MEALS_INSERT: Final = """\
INSERT INTO recurring_meals (
    household_id, meal_id, name, per_weekday_json, member_ids_json, source,
    effective_from, effective_until, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?)"""

SQL_POLL_STATE_LIST_FOR_HOUSEHOLD: Final = (
    "SELECT task_key, ok, last_run_at, last_ok_at, duration_ms, error_code, detail_json "
    "FROM poll_state "
    "WHERE household_id = ? "
    "ORDER BY task_key ASC"
)

# ---------------------------------------------------------------------------
# Phase 5: Inventory Policies, Substitutions, Pantry & SKU Catalogue
# ---------------------------------------------------------------------------

SQL_PRODUCT_POLICY_LIST_ACTIVE: Final = (
    "SELECT version_id, policy_id, policy, sku_id, concept_pattern, group_key, prefer_sku_id, "
    "       bulk_threshold_milli, weeks_per_unit, max_units_per_week_milli, "
    "       min_units_per_week_milli, member_min_units_milli, keep_units_milli, "
    "       reason, source, effective_from "
    "FROM product_policy "
    "WHERE household_id = ? AND effective_until IS NULL "
    "ORDER BY policy_id ASC"
)

SQL_PRODUCT_POLICY_CLOSE: Final = (
    "UPDATE product_policy "
    "SET effective_until = ? "
    "WHERE household_id = ? AND policy_id = ? AND effective_until IS NULL"
)

SQL_PRODUCT_POLICY_CLOSE_BY_SKU: Final = (
    "UPDATE product_policy "
    "SET effective_until = ? "
    "WHERE household_id = ? AND policy = ? AND sku_id = ? AND effective_until IS NULL"
)

SQL_PRODUCT_POLICY_CLOSE_BY_CONCEPT: Final = (
    "UPDATE product_policy "
    "SET effective_until = ? "
    "WHERE household_id = ? AND policy = ? AND concept_pattern = ? AND effective_until IS NULL"
)

SQL_PRODUCT_POLICY_INSERT: Final = """\
INSERT INTO product_policy (
    household_id, policy_id, policy, sku_id, concept_pattern, group_key, prefer_sku_id,
    bulk_threshold_milli, weeks_per_unit, max_units_per_week_milli,
    min_units_per_week_milli, member_min_units_milli, keep_units_milli,
    reason, source, effective_from, effective_until, created_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)"""

SQL_SUBSTITUTIONS_LIST_ACTIVE: Final = (
    "SELECT substitution_id, from_sku_id, to_sku_id, reason, confidence, source, effective_from "
    "FROM substitutions "
    "WHERE household_id = ? AND effective_until IS NULL "
    "ORDER BY from_sku_id ASC, to_sku_id ASC"
)

SQL_SUBSTITUTIONS_CLOSE_FROM: Final = (
    "UPDATE substitutions "
    "SET effective_until = ? "
    "WHERE household_id = ? AND from_sku_id = ? AND effective_until IS NULL"
)

SQL_SUBSTITUTIONS_INSERT: Final = """\
INSERT INTO substitutions (
    household_id, from_sku_id, to_sku_id, reason, confidence, source,
    effective_from, effective_until, created_at
) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?)"""

SQL_PANTRY_LIST_ALL: Final = (
    "SELECT household_id, concept_key, item_id, estimated_units_milli, "
    "       residual_dimension, residual_amount_milli, last_confirmed_at, "
    "       confirmed_units_milli, confidence, updated_at "
    "FROM pantry "
    "WHERE household_id = ? "
    "ORDER BY concept_key ASC"
)

SQL_PANTRY_CONFIRM_UPSERT: Final = """\
INSERT INTO pantry (
    household_id, concept_key, item_id, estimated_units_milli,
    residual_dimension, residual_amount_milli, last_confirmed_at,
    confirmed_units_milli, confidence, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (household_id, concept_key) DO UPDATE SET
    item_id               = COALESCE(excluded.item_id, pantry.item_id),
    estimated_units_milli = excluded.estimated_units_milli,
    residual_dimension    = excluded.residual_dimension,
    residual_amount_milli = excluded.residual_amount_milli,
    last_confirmed_at     = excluded.last_confirmed_at,
    confirmed_units_milli = excluded.confirmed_units_milli,
    confidence            = excluded.confidence,
    updated_at            = excluded.updated_at"""

SQL_PANTRY_USAGE_GET: Final = (
    "SELECT concept_key, dinner_factor, per_week_milli, observations, updated_at "
    "FROM pantry_usage "
    "WHERE household_id = ? AND concept_key = ?"
)

SQL_PANTRY_USAGE_UPSERT: Final = """\
INSERT INTO pantry_usage (
    household_id, concept_key, dinner_factor, per_week_milli, observations, updated_at
) VALUES (?, ?, ?, ?, ?, ?)
ON CONFLICT (household_id, concept_key) DO UPDATE SET
    dinner_factor  = excluded.dinner_factor,
    per_week_milli = excluded.per_week_milli,
    observations   = excluded.observations,
    updated_at     = excluded.updated_at"""

SQL_SKU_UPDATE_METADATA: Final = (
    "UPDATE sku "
    "SET name = ?, concept_key = ?, brand = COALESCE(?, brand), "
    "    gtin = COALESCE(?, gtin), "
    "    gtin_restricted = CASE WHEN ? IS NOT NULL THEN ? ELSE gtin_restricted END, "
    "    dept = ?, storage = ?, storage_confidence = ?, "
    "    store_category_key = COALESCE(?, store_category_key), "
    "    store_category_label = COALESCE(?, store_category_label), "
    "    generic_name = COALESCE(?, generic_name), "
    "    is_organic = ?, "
    "    qty_dimension = COALESCE(?, qty_dimension), "
    "    qty_amount_milli = COALESCE(?, qty_amount_milli), "
    "    qty_sale_unit = COALESCE(?, qty_sale_unit), "
    "    qty_pack_count = COALESCE(?, qty_pack_count), "
    "    image_url = COALESCE(?, image_url), "
    "    last_seen_on = COALESCE(?, last_seen_on), "
    "    last_checked_at = ? "
    "WHERE sku_id = ?"
)

SQL_SKU_SEARCH_BY_STORE: Final = (
    "SELECT sku_id, store_key, ref, name, concept_key, brand, gtin, dept, storage, "
    "       qty_dimension, qty_amount_milli, qty_sale_unit, qty_pack_count, image_url "
    "FROM sku "
    "WHERE store_key = ? AND (lower(name) LIKE ? OR lower(concept_key) LIKE ?) "
    "ORDER BY sku_id ASC "
    "LIMIT ?"
)

SQL_SKU_COUNT_FOR_STORE: Final = "SELECT COUNT(*) FROM sku WHERE store_key = ?"

SQL_SKU_LIST_FOR_STORE: Final = (
    "SELECT sku_id, ref, name, concept_key, dept, storage, gtin "
    "FROM sku "
    "WHERE store_key = ? "
    "ORDER BY sku_id ASC"
)

SQL_SKU_SIMILARITY_LIST_FOR_SKU: Final = (
    "SELECT CASE WHEN sku_a_id = ? THEN sku_b_id ELSE sku_a_id END AS other_sku_id, "
    "       method, score "
    "FROM sku_similarity_prior "
    "WHERE sku_a_id = ? OR sku_b_id = ? "
    "ORDER BY score DESC, other_sku_id ASC"
)

SQL_SKU_SIMILARITY_WARNINGS_FOR_SKUS: Final = """\
SELECT pairs.target_sku_id, sa.eu14_code
FROM (
    SELECT p.sku_a_id AS target_sku_id, p.sku_b_id AS other_sku_id
    FROM sku_similarity_prior p
    WHERE p.sku_a_id IN (SELECT CAST(value AS INTEGER) FROM json_each(?))
      AND p.score >= 0.7
    UNION ALL
    SELECT p.sku_b_id AS target_sku_id, p.sku_a_id AS other_sku_id
    FROM sku_similarity_prior p
    WHERE p.sku_b_id IN (SELECT CAST(value AS INTEGER) FROM json_each(?))
      AND p.score >= 0.7
) pairs
JOIN sku_allergen sa ON sa.sku_id = pairs.other_sku_id
WHERE sa.claim_status = 'active'
  AND sa.level IN ('contains', 'may_contain')"""

SQL_SKU_SIMILAR_CANDIDATES: Final = """\
SELECT s.sku_id, s.name, MAX(p.score) AS best_score
FROM (
    SELECT sku_b_id AS other_sku_id, score
    FROM sku_similarity_prior
    WHERE sku_a_id = ?
    UNION ALL
    SELECT sku_a_id AS other_sku_id, score
    FROM sku_similarity_prior
    WHERE sku_b_id = ?
) p
JOIN sku s ON s.sku_id = p.other_sku_id
WHERE s.store_key = ?
GROUP BY s.sku_id, s.name
ORDER BY best_score DESC, s.sku_id ASC
LIMIT ?"""

# ---------------------------------------------------------------------------
# Phase 5: Meals, Recipes, Dinner Plan & Dinner Pages
# ---------------------------------------------------------------------------

SQL_RECIPES_UPSERT: Final = """\
INSERT INTO recipes (
    household_id, recipe_id, source, store_ref, title, url, provider_name,
    prep_minutes, ingredients_json, kinds_json, base_portions, default_portions,
    store_list_ref, lead, steps_json, tips_json, amounts_json, difficulty,
    image_url, household_version_json, times_used, last_used_on, liked,
    created_at, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (household_id, recipe_id) DO UPDATE SET
    source           = excluded.source,
    store_ref        = COALESCE(excluded.store_ref, recipes.store_ref),
    title            = excluded.title,
    url              = COALESCE(excluded.url, recipes.url),
    provider_name    = COALESCE(excluded.provider_name, recipes.provider_name),
    prep_minutes     = COALESCE(excluded.prep_minutes, recipes.prep_minutes),
    ingredients_json = excluded.ingredients_json,
    kinds_json       = excluded.kinds_json,
    base_portions    = COALESCE(excluded.base_portions, recipes.base_portions),
    default_portions = COALESCE(excluded.default_portions, recipes.default_portions),
    store_list_ref   = COALESCE(excluded.store_list_ref, recipes.store_list_ref),
    lead             = COALESCE(excluded.lead, recipes.lead),
    steps_json       = COALESCE(excluded.steps_json, recipes.steps_json),
    tips_json        = COALESCE(excluded.tips_json, recipes.tips_json),
    amounts_json     = COALESCE(excluded.amounts_json, recipes.amounts_json),
    difficulty       = COALESCE(excluded.difficulty, recipes.difficulty),
    image_url        = COALESCE(excluded.image_url, recipes.image_url),
    updated_at       = excluded.updated_at"""

SQL_RECIPES_GET: Final = (
    "SELECT recipe_id, source, store_ref, title, url, provider_name, prep_minutes, "
    "       ingredients_json, kinds_json, base_portions, default_portions, store_list_ref, "
    "       lead, steps_json, tips_json, amounts_json, difficulty, image_url, "
    "       times_used, last_used_on, liked "
    "FROM recipes "
    "WHERE household_id = ? AND recipe_id = ?"
)

SQL_RECIPES_GET_BY_IDS: Final = (
    "SELECT recipe_id, source, store_ref, title, url, provider_name, prep_minutes, "
    "       ingredients_json, kinds_json, base_portions, default_portions, store_list_ref, "
    "       lead, steps_json, tips_json, amounts_json, difficulty, image_url, "
    "       times_used, last_used_on, liked "
    "FROM recipes "
    "WHERE household_id = ? "
    "  AND recipe_id IN (SELECT CAST(value AS TEXT) FROM json_each(?))"
)

SQL_RECIPES_SEARCH: Final = (
    "SELECT recipe_id, source, store_ref, title, url, provider_name, prep_minutes, "
    "       ingredients_json, kinds_json, base_portions, default_portions, image_url, "
    "       times_used, last_used_on, liked "
    "FROM recipes "
    "WHERE household_id = ? AND lower(title) LIKE ? "
    "ORDER BY times_used DESC, recipe_id ASC "
    "LIMIT ?"
)

SQL_RECIPES_UPDATE_LIKED: Final = (
    "UPDATE recipes SET liked = ?, updated_at = ? WHERE household_id = ? AND recipe_id = ?"
)

SQL_RECIPES_INCREMENT_USED: Final = (
    "UPDATE recipes "
    "SET times_used = times_used + 1, last_used_on = ?, updated_at = ? "
    "WHERE household_id = ? AND recipe_id = ?"
)

SQL_RECIPES_DECREMENT_USED: Final = (
    "UPDATE recipes "
    "SET times_used = MAX(0, times_used - 1), updated_at = ?, last_used_on = ("
    "    SELECT MAX(dp.plan_date) FROM dinner_plan dp "
    "    WHERE dp.household_id = recipes.household_id AND dp.recipe_id = recipes.recipe_id "
    "      AND dp.status = 'cooked') "
    "WHERE household_id = ? AND recipe_id = ?"
)

SQL_DINNER_PLAN_UPSERT: Final = """\
INSERT INTO dinner_plan (
    household_id, plan_date, cycle_anchor_on, recipe_id, status, rationale_json,
    portions, adjustments_json, chosen_by, rating, created_at, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (household_id, plan_date) DO UPDATE SET
    cycle_anchor_on  = excluded.cycle_anchor_on,
    recipe_id        = excluded.recipe_id,
    status           = excluded.status,
    rationale_json   = excluded.rationale_json,
    portions         = excluded.portions,
    adjustments_json = excluded.adjustments_json,
    chosen_by        = excluded.chosen_by,
    rating           = CASE
        WHEN dinner_plan.recipe_id IS excluded.recipe_id
        THEN COALESCE(excluded.rating, dinner_plan.rating)
        ELSE excluded.rating
    END,
    -- Planning the same dinner again is no change, so an order that bought it still counts.
    updated_at       = CASE
        WHEN dinner_plan.recipe_id IS excluded.recipe_id
         AND dinner_plan.portions IS excluded.portions
         AND dinner_plan.adjustments_json IS excluded.adjustments_json
         AND dinner_plan.status IN ('proposed', 'accepted')
         AND excluded.status IN ('proposed', 'accepted')
        THEN dinner_plan.updated_at
        ELSE excluded.updated_at
    END"""

SQL_DINNER_PLAN_GET: Final = (
    "SELECT plan_date, cycle_anchor_on, recipe_id, status, rationale_json, "
    "       portions, adjustments_json, chosen_by, rating, created_at, updated_at "
    "FROM dinner_plan "
    "WHERE household_id = ? AND plan_date = ?"
)

SQL_DINNER_PLAN_LIST_CYCLE: Final = (
    "SELECT plan_date, cycle_anchor_on, recipe_id, status, rationale_json, "
    "       portions, adjustments_json, chosen_by, rating, created_at, updated_at "
    "FROM dinner_plan "
    "WHERE household_id = ? AND cycle_anchor_on = ? "
    "ORDER BY plan_date ASC"
)

SQL_DINNER_PLAN_LIST_RANGE: Final = (
    "SELECT plan_date, cycle_anchor_on, recipe_id, status, rationale_json, "
    "       portions, adjustments_json, chosen_by, rating, created_at, updated_at "
    "FROM dinner_plan "
    "WHERE household_id = ? AND plan_date >= ? AND plan_date <= ? "
    "ORDER BY plan_date ASC"
)

SQL_DINNER_PLAN_WITH_RECIPE_GET: Final = (
    "SELECT dp.plan_date, dp.cycle_anchor_on, dp.recipe_id, dp.status, dp.rationale_json, "
    "       dp.portions, dp.adjustments_json, dp.chosen_by, dp.rating, dp.created_at, "
    "       dp.updated_at, "
    "       r.recipe_id, r.source, r.store_ref, r.title, r.url, r.provider_name, r.prep_minutes, "
    "       r.ingredients_json, r.kinds_json, r.base_portions, r.default_portions, "
    "       r.store_list_ref, r.lead, r.steps_json, r.tips_json, r.amounts_json, "
    "       r.difficulty, r.image_url, r.times_used, r.last_used_on, r.liked "
    "FROM dinner_plan dp "
    "LEFT JOIN recipes r ON r.household_id = dp.household_id AND r.recipe_id = dp.recipe_id "
    "WHERE dp.household_id = ? AND dp.plan_date = ?"
)

SQL_DINNER_PLAN_WITH_RECIPES_CYCLE: Final = (
    "SELECT dp.plan_date, dp.cycle_anchor_on, dp.recipe_id, dp.status, dp.rationale_json, "
    "       dp.portions, dp.adjustments_json, dp.chosen_by, dp.rating, dp.created_at, "
    "       dp.updated_at, "
    "       r.recipe_id, r.source, r.store_ref, r.title, r.url, r.provider_name, r.prep_minutes, "
    "       r.ingredients_json, r.kinds_json, r.base_portions, r.default_portions, "
    "       r.store_list_ref, r.lead, r.steps_json, r.tips_json, r.amounts_json, "
    "       r.difficulty, r.image_url, r.times_used, r.last_used_on, r.liked "
    "FROM dinner_plan dp "
    "LEFT JOIN recipes r ON r.household_id = dp.household_id AND r.recipe_id = dp.recipe_id "
    "WHERE dp.household_id = ? AND dp.cycle_anchor_on = ? "
    "ORDER BY dp.plan_date ASC"
)

SQL_DINNER_PLAN_WITH_RECIPES_RANGE: Final = (
    "SELECT dp.plan_date, dp.cycle_anchor_on, dp.recipe_id, dp.status, dp.rationale_json, "
    "       dp.portions, dp.adjustments_json, dp.chosen_by, dp.rating, dp.created_at, "
    "       dp.updated_at, "
    "       r.recipe_id, r.source, r.store_ref, r.title, r.url, r.provider_name, r.prep_minutes, "
    "       r.ingredients_json, r.kinds_json, r.base_portions, r.default_portions, "
    "       r.store_list_ref, r.lead, r.steps_json, r.tips_json, r.amounts_json, "
    "       r.difficulty, r.image_url, r.times_used, r.last_used_on, r.liked "
    "FROM dinner_plan dp "
    "LEFT JOIN recipes r ON r.household_id = dp.household_id AND r.recipe_id = dp.recipe_id "
    "WHERE dp.household_id = ? AND dp.plan_date >= ? AND dp.plan_date <= ? "
    "ORDER BY dp.plan_date ASC"
)

SQL_DINNER_PLAN_UPDATE_RATING: Final = (
    "UPDATE dinner_plan SET rating = ? WHERE household_id = ? AND plan_date = ?"
)

SQL_DINNER_PLAN_UPDATE_STATUS: Final = (
    "UPDATE dinner_plan SET status = ?, updated_at = ? WHERE household_id = ? AND plan_date = ?"
)

SQL_DINNER_PAGES_GET: Final = (
    "SELECT plan_date, recipe_id, store_key, cycle_anchor_on, list_ref, title, "
    "       description, products_json, state, image_done, checked_at, written_at "
    "FROM dinner_pages "
    "WHERE household_id = ? AND plan_date = ? AND recipe_id = ?"
)

SQL_DINNER_PAGES_UPSERT: Final = """\
INSERT INTO dinner_pages (
    household_id, plan_date, recipe_id, store_key, cycle_anchor_on, list_ref,
    title, description, products_json, state, image_done, checked_at, written_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (household_id, plan_date, recipe_id) DO UPDATE SET
    list_ref      = excluded.list_ref,
    title         = excluded.title,
    description   = excluded.description,
    products_json = excluded.products_json,
    state         = excluded.state,
    image_done    = excluded.image_done,
    checked_at    = excluded.checked_at,
    written_at    = excluded.written_at"""

SQL_WRITTEN_RECIPES_UPSERT: Final = """\
INSERT INTO written_recipes (
    household_id, fingerprint, recipe_id, portions, body_json, model,
    attempts, last_attempt_at, created_at
) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
ON CONFLICT (household_id, fingerprint) DO UPDATE SET
    body_json       = excluded.body_json,
    model           = excluded.model,
    attempts        = written_recipes.attempts + 1,
    last_attempt_at = excluded.last_attempt_at"""

# Portions never hide polished text: cards are scaled at render time.
SQL_WRITTEN_RECIPES_LATEST_FOR_RECIPE: Final = (
    "SELECT body_json, portions "
    "FROM written_recipes "
    "WHERE household_id = ? AND recipe_id = ? AND retired_at IS NULL "
    "  AND body_json IS NOT NULL "
    "ORDER BY COALESCE(version, 0) DESC, COALESCE(last_attempt_at, created_at) DESC, "
    "         created_at DESC, fingerprint DESC "
    "LIMIT 1"
)

# ---------------------------------------------------------------------------
# Recipe cards: type, aliases, card versions and the polish queue
# ---------------------------------------------------------------------------

SQL_RECIPE_META_GET: Final = (
    "SELECT recipe_type, aliases_json FROM recipes WHERE household_id = ? AND recipe_id = ?"
)

SQL_RECIPE_META_SET: Final = (
    "UPDATE recipes SET recipe_type = ?, aliases_json = ?, updated_at = ? "
    "WHERE household_id = ? AND recipe_id = ?"
)

SQL_RECIPE_CATALOG: Final = (
    "SELECT recipe_id, title, recipe_type, aliases_json, kinds_json, ingredients_json, "
    "       times_used, last_used_on "
    "FROM recipes WHERE household_id = ? "
    "ORDER BY times_used DESC, recipe_id ASC LIMIT ?"
)

SQL_RECIPE_WRITTEN_IDS: Final = (
    "SELECT DISTINCT recipe_id FROM written_recipes WHERE household_id = ? ORDER BY recipe_id"
)

SQL_RECIPE_CARD_LATEST: Final = (
    "SELECT body_json, version, needs_rewrite, model, created_at "
    "FROM written_recipes "
    "WHERE household_id = ? AND recipe_id = ? AND version IS NOT NULL AND retired_at IS NULL "
    "ORDER BY version DESC LIMIT 1"
)

SQL_RECIPE_CARD_MAX_VERSION: Final = (
    "SELECT COALESCE(MAX(version), 0) FROM written_recipes WHERE household_id = ? AND recipe_id = ?"
)

SQL_RECIPE_CARD_INSERT: Final = """\
INSERT INTO written_recipes (
    household_id, fingerprint, recipe_id, portions, body_json, model,
    attempts, last_attempt_at, created_at, version, needs_rewrite
) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)"""

SQL_RECIPE_CARD_RETIRE: Final = (
    "UPDATE written_recipes SET retired_at = ? "
    "WHERE household_id = ? AND recipe_id = ? AND version = ? AND retired_at IS NULL"
)

SQL_RECIPE_JOB_QUEUED_GET: Final = (
    "SELECT job_id, kind, instruction, not_before FROM recipe_jobs "
    "WHERE household_id = ? AND recipe_id = ? AND status = 'queued'"
)

SQL_RECIPE_JOB_INSERT: Final = """\
INSERT INTO recipe_jobs (
    household_id, recipe_id, kind, instruction, status, attempts, not_before,
    created_at, updated_at
) VALUES (?, ?, ?, ?, 'queued', 0, ?, ?, ?)"""

SQL_RECIPE_JOB_REPLACE: Final = (
    "UPDATE recipe_jobs SET kind = ?, instruction = ?, not_before = ?, updated_at = ? "
    "WHERE job_id = ? AND status = 'queued'"
)

SQL_RECIPE_JOB_NEXT: Final = (
    "SELECT j.job_id FROM recipe_jobs j "
    "WHERE j.status = 'queued' AND j.not_before <= ? "
    "  AND NOT EXISTS (SELECT 1 FROM recipe_jobs r WHERE r.household_id = j.household_id "
    "                  AND r.recipe_id = j.recipe_id AND r.status = 'running') "
    "ORDER BY CASE j.kind WHEN 'new' THEN 0 WHEN 'edit' THEN 1 WHEN 'polish' THEN 2 ELSE 3 END, "
    "         j.not_before ASC, j.job_id ASC "
    "LIMIT 1"
)

SQL_RECIPE_JOB_CLAIM: Final = (
    "UPDATE recipe_jobs SET status = 'running', attempts = attempts + 1, updated_at = ? "
    "WHERE job_id = ? AND status = 'queued'"
)

SQL_RECIPE_JOB_GET: Final = (
    "SELECT job_id, household_id, recipe_id, kind, instruction, status, attempts, not_before, "
    "       last_error, created_at, updated_at "
    "FROM recipe_jobs WHERE job_id = ?"
)

SQL_RECIPE_JOB_LATEST_FOR_RECIPE: Final = (
    "SELECT job_id, household_id, recipe_id, kind, instruction, status, attempts, not_before, "
    "       last_error, created_at, updated_at "
    "FROM recipe_jobs WHERE household_id = ? AND recipe_id = ? "
    "ORDER BY job_id DESC LIMIT 1"
)

SQL_RECIPE_JOB_SET_STATUS: Final = (
    "UPDATE recipe_jobs SET status = ?, last_error = ?, not_before = ?, updated_at = ? "
    "WHERE job_id = ? AND status = 'running'"
)

SQL_RECIPE_JOB_RETIRE_STALE: Final = (
    "UPDATE recipe_jobs SET status = 'failed', last_error = 'stale run; retired', "
    "       updated_at = ? "
    "WHERE status = 'running' AND updated_at < ? "
    "  AND (attempts >= ? "
    "       OR EXISTS (SELECT 1 FROM recipe_jobs q "
    "                  WHERE q.household_id = recipe_jobs.household_id "
    "                    AND q.recipe_id = recipe_jobs.recipe_id AND q.status = 'queued'))"
)

SQL_RECIPE_JOB_REQUEUE_STALE: Final = (
    "UPDATE recipe_jobs SET status = 'queued', updated_at = ? "
    "WHERE status = 'running' AND updated_at < ? "
    "  AND NOT EXISTS (SELECT 1 FROM recipe_jobs q WHERE q.household_id = recipe_jobs.household_id "
    "                  AND q.recipe_id = recipe_jobs.recipe_id AND q.status = 'queued')"
)

SQL_RECIPE_JOB_COUNT_OPEN: Final = (
    "SELECT status, COUNT(*) FROM recipe_jobs WHERE household_id = ? "
    "AND status IN ('queued', 'running', 'failed') GROUP BY status"
)

# ---------------------------------------------------------------------------
# Phase 5: Cart Proposals, Baseline, Write Ledger, Human Edits & Amendments
# ---------------------------------------------------------------------------

SQL_CART_PROPOSAL_INSERT: Final = """\
INSERT INTO cart_proposals (
    household_id, store_key, cycle_id, cycle_anchor_on, horizon_days,
    total_minor, delivery_fee_minor, currency, item_count, dry_run, created_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""

SQL_CART_PROPOSAL_GET: Final = (
    "SELECT proposal_id, household_id, store_key, cycle_id, cycle_anchor_on, horizon_days, "
    "       total_minor, delivery_fee_minor, currency, item_count, dry_run, created_at "
    "FROM cart_proposals "
    "WHERE household_id = ? AND proposal_id = ?"
)

SQL_CART_PROPOSAL_LATEST_FOR_CYCLE: Final = (
    "SELECT proposal_id, household_id, store_key, cycle_id, cycle_anchor_on, horizon_days, "
    "       total_minor, delivery_fee_minor, currency, item_count, dry_run, created_at "
    "FROM cart_proposals "
    "WHERE household_id = ? AND store_key = ? AND cycle_id = ? "
    "ORDER BY proposal_id DESC "
    "LIMIT 1"
)

SQL_CART_PROPOSAL_MARK_APPLIED: Final = (
    "UPDATE cart_proposals SET dry_run = 0 WHERE household_id = ? AND proposal_id = ?"
)

SQL_PROPOSAL_LINE_INSERT: Final = """\
INSERT INTO proposal_lines (
    proposal_id, sku_id, name_snapshot, quantity_milli, layer, source,
    reason_code, reason_params_json, unit_price_minor, currency,
    locked, confidence, score
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""

SQL_PROPOSAL_LINE_LIST: Final = (
    "SELECT proposal_id, sku_id, name_snapshot, quantity_milli, layer, source, "
    "       reason_code, reason_params_json, unit_price_minor, currency, "
    "       locked, confidence, score "
    "FROM proposal_lines "
    "WHERE proposal_id = ? "
    "ORDER BY sku_id ASC"
)

SQL_CART_BASELINE_LIST: Final = (
    "SELECT sku_id, group_ref, quantity_milli, proposal_id, from_recipe_id, "
    "       from_list_ref, written_at "
    "FROM cart_baseline "
    "WHERE household_id = ? AND store_key = ? AND cycle_id = ? "
    "ORDER BY sku_id ASC, group_ref ASC"
)

SQL_CART_BASELINE_DELETE_CYCLE: Final = (
    "DELETE FROM cart_baseline WHERE household_id = ? AND store_key = ? AND cycle_id = ?"
)

SQL_CART_BASELINE_UPSERT: Final = """\
INSERT INTO cart_baseline (
    household_id, store_key, cycle_id, sku_id, group_ref, quantity_milli,
    proposal_id, from_recipe_id, from_list_ref, written_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (household_id, store_key, cycle_id, sku_id, group_ref) DO UPDATE SET
    quantity_milli = excluded.quantity_milli,
    proposal_id    = excluded.proposal_id,
    from_recipe_id = excluded.from_recipe_id,
    from_list_ref  = excluded.from_list_ref,
    written_at     = excluded.written_at"""

SQL_CART_BASELINE_DELETE_KEY: Final = (
    "DELETE FROM cart_baseline "
    "WHERE household_id = ? AND store_key = ? AND cycle_id = ? AND sku_id = ? AND group_ref = ?"
)

SQL_CART_WRITE_LEDGER_INSERT: Final = """\
INSERT INTO cart_write_ledger (
    write_id, household_id, store_key, cycle_id, proposal_id, principal_authority,
    source, idempotency_key, snapshot_sha256, before_ownership_json,
    target_ownership_json, verified_deltas_json, status, bound_purchase_id,
    created_at, completed_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'intent', NULL, ?, NULL)"""

SQL_CART_WRITE_LEDGER_FINALIZE: Final = (
    "UPDATE cart_write_ledger "
    "SET status = ?, verified_deltas_json = ?, completed_at = ? "
    "WHERE write_id = ?"
)

SQL_CART_WRITE_LEDGER_GET: Final = (
    "SELECT write_id, household_id, store_key, cycle_id, proposal_id, principal_authority, "
    "       source, idempotency_key, snapshot_sha256, before_ownership_json, "
    "       target_ownership_json, verified_deltas_json, status, bound_purchase_id, "
    "       created_at, completed_at "
    "FROM cart_write_ledger "
    "WHERE write_id = ?"
)

SQL_CART_WRITE_LEDGER_LATEST_APPLIED: Final = (
    "SELECT write_id, household_id, store_key, cycle_id, proposal_id, principal_authority, "
    "       source, idempotency_key, snapshot_sha256, before_ownership_json, "
    "       target_ownership_json, verified_deltas_json, status, bound_purchase_id, "
    "       created_at, completed_at "
    "FROM cart_write_ledger "
    "WHERE household_id = ? AND store_key = ? AND cycle_id = ? "
    "  AND status IN ('applied', 'partial_failure') "
    "ORDER BY created_at DESC "
    "LIMIT 1"
)

SQL_CART_WRITE_LEDGER_LATEST_COMPOSED_STATUS: Final = (
    "SELECT status FROM cart_write_ledger "
    "WHERE household_id = ? AND store_key = ? AND cycle_id = ? AND source = 'compose' "
    "ORDER BY rowid DESC LIMIT 1"
)

SQL_CART_WRITE_LEDGER_HAS_COMPOSED: Final = (
    "SELECT 1 FROM cart_write_ledger "
    "WHERE household_id = ? AND store_key = ? AND cycle_id = ? AND source = 'compose' "
    "  AND status IN ('applied', 'partial_failure') "
    "LIMIT 1"
)

SQL_CART_WRITE_LEDGER_FIND_EXACT_UNBOUND: Final = (
    "SELECT write_id, household_id, store_key, cycle_id, proposal_id, principal_authority, "
    "       source, idempotency_key, snapshot_sha256, before_ownership_json, "
    "       target_ownership_json, verified_deltas_json, status, bound_purchase_id, "
    "       created_at, completed_at "
    "FROM cart_write_ledger "
    "WHERE household_id = ? AND store_key = ? AND cycle_id = ? "
    "  AND source = 'compose' "
    "  AND status IN ('applied', 'partial_failure') "
    "  AND bound_purchase_id IS NULL "
    "  AND created_at <= ? "
    "  AND cycle_id NOT IN (SELECT cycle_id FROM reconciliations WHERE household_id = ?) "
    "ORDER BY created_at DESC "
    "LIMIT 1"
)

SQL_CART_WRITE_LEDGER_FIND_UNBOUND_IN_WINDOW: Final = (
    "SELECT write_id, household_id, store_key, cycle_id, proposal_id, principal_authority, "
    "       source, idempotency_key, snapshot_sha256, before_ownership_json, "
    "       target_ownership_json, verified_deltas_json, status, bound_purchase_id, "
    "       created_at, completed_at "
    "FROM cart_write_ledger "
    "WHERE household_id = ? AND store_key = ? "
    "  AND source = 'compose' "
    "  AND status IN ('applied', 'partial_failure') "
    "  AND bound_purchase_id IS NULL "
    "  AND created_at >= ? AND created_at <= ? "
    "  AND cycle_id NOT IN (SELECT cycle_id FROM reconciliations WHERE household_id = ?) "
    "ORDER BY created_at DESC "
    "LIMIT 1"
)

SQL_CART_WRITE_LEDGER_BIND_PURCHASE: Final = (
    "UPDATE cart_write_ledger "
    "SET bound_purchase_id = ? "
    "WHERE write_id = ? AND bound_purchase_id IS NULL"
)

SQL_HUMAN_CART_EDITS_LIST: Final = (
    "SELECT sku_id, name_snapshot, edit, agent_quantity_milli, human_quantity_milli, "
    "       acknowledged, origin, seen_at "
    "FROM human_cart_edits "
    "WHERE household_id = ? AND store_key = ? AND cycle_id = ? "
    "ORDER BY sku_id ASC"
)

SQL_HUMAN_CART_EDITS_UPSERT: Final = """\
INSERT INTO human_cart_edits (
    household_id, store_key, cycle_id, expected_delivery_on, sku_id, name_snapshot,
    edit, agent_quantity_milli, human_quantity_milli, acknowledged, origin, seen_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
ON CONFLICT (household_id, store_key, cycle_id, sku_id) DO UPDATE SET
    name_snapshot        = COALESCE(excluded.name_snapshot, human_cart_edits.name_snapshot),
    edit                 = excluded.edit,
    agent_quantity_milli = excluded.agent_quantity_milli,
    human_quantity_milli = excluded.human_quantity_milli,
    acknowledged         = 0,
    origin               = CASE
        WHEN human_cart_edits.origin = 'desk'
         AND human_cart_edits.human_quantity_milli IS excluded.human_quantity_milli
        THEN 'desk' ELSE excluded.origin END,
    seen_at              = excluded.seen_at"""

SQL_HUMAN_CART_EDITS_ACK_CYCLE: Final = (
    "UPDATE human_cart_edits "
    "SET acknowledged = 1 "
    "WHERE household_id = ? AND store_key = ? AND cycle_id = ?"
)

SQL_ORDER_AMENDMENTS_GET: Final = (
    "SELECT external_ref, cycle_id, cycle_anchor_on, baseline_json, extra_json, "
    "       agent_removed_json, updated_at "
    "FROM order_amendments "
    "WHERE household_id = ? AND store_key = ? AND external_ref = ?"
)

SQL_ORDER_AMENDMENTS_UPSERT: Final = """\
INSERT INTO order_amendments (
    household_id, store_key, external_ref, cycle_id, cycle_anchor_on,
    baseline_json, extra_json, agent_removed_json, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (household_id, store_key, external_ref) DO UPDATE SET
    baseline_json      = excluded.baseline_json,
    extra_json         = excluded.extra_json,
    agent_removed_json = excluded.agent_removed_json,
    updated_at         = excluded.updated_at"""

SQL_PURCHASE_EVENT_ORDERS_AFTER: Final = (
    "SELECT purchase_id, status, occurred_on, COALESCE(ordered_at, known_at) "
    "FROM purchase_event "
    "WHERE household_id = ? AND store_key = ? AND COALESCE(ordered_at, known_at) >= ?"
)

SQL_PURCHASE_LINES_OPEN_ORDERS: Final = (
    "SELECT pl.sku_id, MIN(pe.occurred_on) "
    "FROM purchase_event pe JOIN purchase_line pl ON pl.purchase_id = pe.purchase_id "
    "WHERE pe.household_id = ? AND pe.status IN ('placed', 'amendable', 'in_flight') "
    "  AND pe.occurred_on >= ? "
    "GROUP BY pl.sku_id"
)

SQL_CART_WRITE_LEDGER_INTERRUPTED: Final = (
    "SELECT write_id, before_ownership_json, target_ownership_json, created_at "
    "FROM cart_write_ledger l "
    "WHERE household_id = ? AND store_key = ? AND cycle_id = ? "
    "  AND status IN ('intent', 'in_flight', 'aborted') "
    "  AND rowid = (SELECT MAX(rowid) FROM cart_write_ledger "
    "               WHERE household_id = l.household_id AND store_key = l.store_key)"
)

SQL_PRESENCE_SLOTS_AS_OF: Final = (
    "SELECT slot_date, dinner_needed, adults_home, kids_home, max_prep_minutes, "
    "       occasion, confidence, source "
    "FROM presence_slots "
    "WHERE household_id = ? AND slot_date BETWEEN ? AND ? "
    "  AND effective_from <= ? AND (effective_until IS NULL OR effective_until > ?) "
    "ORDER BY slot_date ASC, source ASC"
)

SQL_HUMAN_CART_EDITS_DELETE_CYCLE: Final = (
    "DELETE FROM human_cart_edits WHERE household_id = ? AND store_key = ? AND cycle_id = ?"
)

SQL_PURCHASE_EVENT_LIST_OPEN: Final = (
    "SELECT purchase_id, external_ref, kind, status, ordered_at, occurred_on, "
    "       occurred_at, cutoff_at, total_minor, delivery_fee_minor, currency "
    "FROM purchase_event "
    "WHERE household_id = ? AND store_key = ? "
    "  AND status IN ('placed', 'amendable', 'delivered') "
    "ORDER BY COALESCE(occurred_on, ordered_at) DESC, purchase_id DESC"
)

SQL_PURCHASE_EVENT_LIST_ACTIVE_OPEN: Final = (
    "SELECT purchase_id, external_ref, kind, status, ordered_at, occurred_on, "
    "       occurred_at, cutoff_at, total_minor, delivery_fee_minor, currency "
    "FROM purchase_event "
    "WHERE household_id = ? AND store_key = ? "
    "  AND status IN ('placed', 'amendable') "
    "ORDER BY COALESCE(occurred_on, ordered_at) DESC, purchase_id DESC"
)

SQL_PURCHASE_EVENT_NEXT_OPEN_CUTOFF: Final = (
    "SELECT cutoff_at "
    "FROM purchase_event "
    "WHERE household_id = ? AND store_key = ? "
    "  AND status IN ('placed', 'amendable') "
    "  AND cutoff_at IS NOT NULL "
    "  AND cutoff_at > ? "
    "ORDER BY cutoff_at ASC "
    "LIMIT 1"
)

SQL_PURCHASE_EVENT_UPDATE_STATUS: Final = (
    "UPDATE purchase_event "
    "SET status = ?, cutoff_at = COALESCE(?, cutoff_at), "
    "    settled_at = COALESCE(?, settled_at), fetched_at = ? "
    "WHERE purchase_id = ?"
)

# ---------------------------------------------------------------------------
# Phase 5: Retro, Reconciliations, Scorecards, Signals, Lessons & Posteriors
# ---------------------------------------------------------------------------

SQL_RECONCILIATIONS_GET_CYCLE: Final = (
    "SELECT reconciliation_id, cycle_id, cycle_anchor_on, proposal_id, write_id, purchase_id, "
    "       exact_sku_recall, equivalent_fulfillment, precision_lines, unwanted_spend_minor, "
    "       household_added_minor, unresolved_ingredients, currency, diff_json, created_at "
    "FROM reconciliations "
    "WHERE household_id = ? AND cycle_id = ?"
)

SQL_RECONCILIATIONS_GET_BY_PURCHASE: Final = (
    "SELECT reconciliation_id, cycle_id, cycle_anchor_on, proposal_id, write_id, purchase_id "
    "FROM reconciliations "
    "WHERE household_id = ? AND purchase_id = ?"
)

SQL_RECONCILIATIONS_INSERT: Final = """\
INSERT INTO reconciliations (
    household_id, cycle_id, cycle_anchor_on, proposal_id, write_id, purchase_id,
    exact_sku_recall, equivalent_fulfillment, precision_lines, unwanted_spend_minor,
    household_added_minor, unresolved_ingredients, currency, diff_json, created_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""

SQL_RETRO_SCORECARDS_UPSERT: Final = """\
INSERT INTO retro_scorecards (
    household_id, cycle_id, cycle_anchor_on, precision_lines, precision_spend,
    fp_lines, fp_spend_minor, currency, exact_sku_recall, equivalent_fulfillment,
    unresolved_ingredients, questions_period, gap_share, computed_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (household_id, cycle_id) DO UPDATE SET
    precision_lines        = excluded.precision_lines,
    precision_spend        = excluded.precision_spend,
    fp_lines               = excluded.fp_lines,
    fp_spend_minor         = excluded.fp_spend_minor,
    exact_sku_recall       = excluded.exact_sku_recall,
    equivalent_fulfillment = excluded.equivalent_fulfillment,
    unresolved_ingredients = excluded.unresolved_ingredients,
    questions_period       = excluded.questions_period,
    gap_share              = excluded.gap_share,
    computed_at            = excluded.computed_at"""

SQL_RETRO_SCORECARDS_LIST_RECENT: Final = (
    "SELECT cycle_id, cycle_anchor_on, precision_lines, precision_spend, fp_lines, "
    "       fp_spend_minor, currency, exact_sku_recall, equivalent_fulfillment, "
    "       unresolved_ingredients, questions_period, gap_share, computed_at "
    "FROM retro_scorecards "
    "WHERE household_id = ? "
    "ORDER BY cycle_anchor_on DESC, cycle_id DESC "
    "LIMIT ?"
)

SQL_IMPLICIT_SIGNALS_INSERT: Final = """\
INSERT INTO implicit_signals (
    household_id, kind, source, anchor_kind, anchor_id, sku_id, recipe_id,
    cycle_anchor_on, detail_json, created_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""

SQL_IMPLICIT_SIGNALS_LIST_RECENT: Final = (
    "SELECT signal_id, kind, source, anchor_kind, anchor_id, sku_id, recipe_id, "
    "       cycle_anchor_on, detail_json, created_at "
    "FROM implicit_signals "
    "WHERE household_id = ? "
    "ORDER BY created_at DESC, signal_id DESC "
    "LIMIT ?"
)

SQL_LEARNED_LESSONS_INSERT: Final = """\
INSERT INTO learned_lessons (
    household_id, lesson_id, kind, target_table, target_key, summary_reason_code,
    summary_params_json, summary_text, evidence_json, prior_state_json,
    created_at, shown_in_summary_at, undone_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)"""

SQL_LEARNED_LESSONS_GET: Final = (
    "SELECT lesson_id, kind, target_table, target_key, summary_reason_code, "
    "       summary_params_json, summary_text, evidence_json, prior_state_json, "
    "       created_at, shown_in_summary_at, undone_at "
    "FROM learned_lessons "
    "WHERE household_id = ? AND lesson_id = ?"
)

SQL_LEARNED_LESSONS_LIST_UNSHOWN: Final = (
    "SELECT lesson_id, kind, target_table, target_key, summary_reason_code, "
    "       summary_params_json, summary_text, created_at "
    "FROM learned_lessons "
    "WHERE household_id = ? AND shown_in_summary_at IS NULL AND undone_at IS NULL "
    "ORDER BY created_at DESC, lesson_id ASC"
)

SQL_LEARNED_LESSONS_MARK_SHOWN: Final = (
    "UPDATE learned_lessons "
    "SET shown_in_summary_at = ? "
    "WHERE household_id = ? AND lesson_id = ? AND shown_in_summary_at IS NULL"
)

SQL_LEARNED_LESSONS_MARK_UNDONE: Final = (
    "UPDATE learned_lessons "
    "SET undone_at = ? "
    "WHERE household_id = ? AND lesson_id = ? AND undone_at IS NULL"
)

SQL_LEARNING_POSTERIORS_LIST: Final = (
    "SELECT sku_id, cycle_id, alpha, beta, refusal_count, qty_cap_milli, "
    "       swap_target_sku_id, swap_count, last_event_on, as_of_utc, updated_at "
    "FROM learning_posteriors "
    "WHERE household_id = ? "
    "ORDER BY sku_id ASC"
)

SQL_LEARNING_POSTERIORS_UPSERT: Final = """\
INSERT INTO learning_posteriors (
    household_id, sku_id, cycle_id, alpha, beta, refusal_count, qty_cap_milli,
    swap_target_sku_id, swap_count, last_event_on, as_of_utc, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (household_id, sku_id) DO UPDATE SET
    cycle_id           = excluded.cycle_id,
    alpha              = excluded.alpha,
    beta               = excluded.beta,
    refusal_count      = excluded.refusal_count,
    qty_cap_milli      = excluded.qty_cap_milli,
    swap_target_sku_id = excluded.swap_target_sku_id,
    swap_count         = excluded.swap_count,
    last_event_on      = excluded.last_event_on,
    as_of_utc          = excluded.as_of_utc,
    updated_at         = excluded.updated_at"""

SQL_PANTRY_USAGE_LIST_ALL: Final = (
    "SELECT concept_key, dinner_factor, per_week_milli, observations, updated_at "
    "FROM pantry_usage "
    "WHERE household_id = ? "
    "ORDER BY concept_key ASC"
)

SQL_SKU_ITEM_LINKS_BY_SKUS: Final = (
    "SELECT sku_id, item_id, evidence "
    "FROM item_sku "
    "WHERE sku_id IN (SELECT CAST(value AS INTEGER) FROM json_each(?)) "
    "  AND evidence IN ('gtin', 'lineage', 'human') "
    "ORDER BY sku_id ASC, "
    "         CASE evidence WHEN 'human' THEN 1 WHEN 'gtin' THEN 2 "
    "                       WHEN 'lineage' THEN 3 ELSE 4 END ASC, "
    "         item_id ASC"
)

SQL_SKU_LIST_BY_CONCEPTS: Final = (
    "SELECT sku_id, store_key, ref, name, concept_key, brand, gtin, gtin_restricted, "
    "       dept, storage, storage_confidence, store_category_key, store_category_label, "
    "       generic_name, is_organic, qty_dimension, qty_amount_milli, qty_sale_unit, "
    "       qty_pack_count, image_url, first_seen_on, last_seen_on, last_checked_at, "
    "       last_unavailable_at, sold_out_announced_at "
    "FROM sku "
    "WHERE store_key = ? "
    "  AND concept_key IN (SELECT value FROM json_each(?)) "
    "ORDER BY sku_id ASC"
)

SQL_PURCHASE_EVENTS_FOR_CONSUMPTION: Final = (
    "SELECT purchase_id, store_key, kind, kind_source, status, occurred_on, occurred_at, "
    "       total_minor, currency, is_special_event, pantry_absorbed_at "
    "FROM purchase_event "
    "WHERE household_id = ? "
    "  AND status IN ('delivered', 'settled') "
    "  AND occurred_on >= ? "
    "  AND occurred_on < ? "
    "ORDER BY occurred_on ASC, purchase_id ASC"
)

SQL_PURCHASE_LINES_FOR_PURCHASES: Final = (
    "SELECT purchase_id, sku_id, quantity_milli, gross_minor, currency, from_recipe_id "
    "FROM purchase_line "
    "WHERE purchase_id IN (SELECT CAST(value AS INTEGER) FROM json_each(?)) "
    "ORDER BY purchase_id ASC, sku_id ASC"
)

SQL_PURCHASE_REMOVALS_FOR_PURCHASES: Final = (
    "SELECT purchase_id, sku_id, SUM(removed_quantity_milli) "
    "FROM purchase_line_removal "
    "WHERE purchase_id IN (SELECT CAST(value AS INTEGER) FROM json_each(?)) "
    "GROUP BY purchase_id, sku_id"
)

SQL_IMPLICIT_SIGNALS_LIST_BY_KINDS: Final = (
    "SELECT signal_id, kind, source, anchor_kind, anchor_id, sku_id, recipe_id, "
    "       cycle_anchor_on, detail_json, created_at "
    "FROM implicit_signals "
    "WHERE household_id = ? "
    "  AND kind IN (SELECT value FROM json_each(?)) "
    "  AND created_at >= ? "
    "ORDER BY created_at DESC, signal_id DESC "
    "LIMIT ?"
)

SQL_IMPLICIT_SIGNALS_LIST_LATEST_BY_KIND: Final = (
    "SELECT signal_id, kind, source, anchor_kind, anchor_id, sku_id, recipe_id, "
    "       cycle_anchor_on, detail_json, created_at "
    "FROM implicit_signals "
    "WHERE household_id = ? AND kind = ? "
    "ORDER BY signal_id DESC "
    "LIMIT ?"
)

SQL_IMPLICIT_SIGNALS_LATEST_PANTRY_REV: Final = (
    "SELECT COALESCE(MAX(signal_id), 0) "
    "FROM implicit_signals "
    "WHERE household_id = ? AND anchor_kind = 'pantry'"
)

SQL_IMPLICIT_SIGNALS_GET_BY_ANCHOR: Final = (
    "SELECT signal_id, kind, source, anchor_kind, anchor_id, sku_id, recipe_id, "
    "       cycle_anchor_on, detail_json, created_at "
    "FROM implicit_signals "
    "WHERE household_id = ? AND kind = ? AND anchor_id = ? "
    "ORDER BY signal_id DESC "
    "LIMIT 1"
)

SQL_DINNER_PLAN_CYCLES_IN_WINDOW: Final = (
    "SELECT cycle_anchor_on, MAX(plan_date), MIN(updated_at), "
    "       SUM(plan_date >= ? AND recipe_id IS NOT NULL "
    "           AND status IN ('proposed', 'accepted')), "
    "       SUM(plan_date >= ? AND recipe_id IS NOT NULL "
    "           AND status IN ('proposed', 'accepted') AND chosen_by = 'household') "
    "FROM dinner_plan "
    "WHERE household_id = ? "
    "  AND cycle_anchor_on >= ? AND cycle_anchor_on <= ? "
    "  AND status <> 'dropped' "
    "GROUP BY cycle_anchor_on "
    "ORDER BY cycle_anchor_on ASC"
)

SQL_CART_WRITTEN_CYCLES_IN_WINDOW: Final = (
    "SELECT cp.cycle_anchor_on, MIN(cwl.created_at) "
    "FROM cart_proposals cp "
    "JOIN cart_write_ledger cwl "
    "  ON cwl.household_id = cp.household_id AND cwl.store_key = cp.store_key "
    " AND cwl.cycle_id = cp.cycle_id "
    "WHERE cp.household_id = ? AND cp.store_key = ? "
    "  AND cp.cycle_anchor_on >= ? AND cp.cycle_anchor_on <= ? "
    "  AND cwl.source = 'compose' AND cwl.status IN ('applied', 'partial_failure') "
    "GROUP BY cp.cycle_anchor_on "
    "ORDER BY cp.cycle_anchor_on ASC"
)

# The cart as it was when the order was placed, and how much of it the order holds.
SQL_CART_PROPOSAL_SHARE_IN_ORDER: Final = (
    "SELECT cp.cycle_id, cp.horizon_days, COUNT(*), COUNT(pl.sku_id), "
    "       EXISTS (SELECT 1 FROM cart_write_ledger wl "
    "               WHERE wl.proposal_id = cp.proposal_id "
    "                 AND wl.status IN ('applied', 'partial_failure')), "
    "       cp.proposal_id "
    "FROM proposal_lines l "
    "JOIN cart_proposals cp ON cp.proposal_id = l.proposal_id "
    "LEFT JOIN (SELECT DISTINCT sku_id FROM purchase_line WHERE purchase_id = ?) pl "
    "  ON pl.sku_id = l.sku_id "
    "WHERE l.proposal_id = ("
    "    SELECT p.proposal_id FROM cart_proposals p "
    "    WHERE p.household_id = ? AND p.store_key = ? AND p.dry_run = 0 "
    "      AND p.item_count > 0 AND p.created_at <= ? "
    # What was put in the cart counts before what was only drawn up.
    "    ORDER BY EXISTS ("
    "        SELECT 1 FROM cart_write_ledger wl "
    "        WHERE wl.proposal_id = p.proposal_id "
    "          AND wl.status IN ('applied', 'partial_failure')) DESC, p.proposal_id DESC "
    "    LIMIT 1) "
    "GROUP BY cp.proposal_id"
)

SQL_CART_PROPOSAL_STAPLES_OF_CYCLE: Final = (
    "SELECT DISTINCT l.sku_id "
    "FROM cart_write_ledger wl JOIN proposal_lines l ON l.proposal_id = wl.proposal_id "
    "WHERE wl.household_id = ? AND wl.store_key = ? AND wl.cycle_id = ? "
    "  AND wl.source = 'compose' AND wl.status = 'applied' AND l.layer = 'staple' "
    "  AND wl.created_at <= ?"
)

SQL_CART_PROPOSAL_LATEST_APPLIED: Final = (
    "SELECT cp.proposal_id, cp.horizon_days "
    "FROM cart_write_ledger wl JOIN cart_proposals cp ON cp.proposal_id = wl.proposal_id "
    "WHERE wl.household_id = ? AND wl.store_key = ? AND wl.cycle_id = ? "
    "  AND wl.source = 'compose' AND wl.status IN ('applied', 'partial_failure') "
    "ORDER BY wl.created_at DESC, cp.proposal_id DESC LIMIT 1"
)

SQL_CART_BASELINE_TOUCH_CYCLE: Final = (
    "UPDATE cart_baseline SET written_at = ? "
    "WHERE household_id = ? AND store_key = ? AND cycle_id = ?"
)

SQL_DINNER_PAGES_LIST_OURS: Final = (
    "SELECT plan_date, recipe_id, list_ref FROM dinner_pages "
    "WHERE household_id = ? AND plan_date >= ? AND state = 'ours' AND list_ref IS NOT NULL"
)

SQL_DINNER_PAGES_FORGET_REF: Final = (
    "UPDATE dinner_pages SET list_ref = NULL "
    "WHERE household_id = ? AND plan_date = ? AND recipe_id = ?"
)

SQL_CART_PROPOSAL_CYCLE_HORIZON: Final = (
    "SELECT cp.horizon_days "
    "FROM cart_proposals cp "
    "WHERE cp.household_id = ? AND cp.store_key = ? AND cp.cycle_id = ? "
    "  AND (cp.dry_run = 0 OR EXISTS ("
    "    SELECT 1 FROM cart_baseline cb WHERE cb.proposal_id = cp.proposal_id)) "
    "ORDER BY cp.proposal_id DESC "
    "LIMIT 1"
)

SQL_CART_PROPOSAL_LATEST_ID: Final = (
    "SELECT MAX(proposal_id) FROM cart_proposals WHERE household_id = ? AND store_key = ?"
)

SQL_PURCHASE_EVENT_MAIN_ORDERS_FROM: Final = (
    "SELECT occurred_on, COALESCE(ordered_at, known_at), purchase_id, "
    "       (SELECT COUNT(*) FROM purchase_line pl "
    "        WHERE pl.purchase_id = purchase_event.purchase_id), "
    "       is_special_event "
    "FROM purchase_event "
    "WHERE household_id = ? AND store_key = ? AND kind = 'main_order' "
    "  AND status <> 'cancelled' "
    "  AND (occurred_on IS NULL OR occurred_on >= ?) "
    "ORDER BY occurred_on ASC, purchase_id ASC"
)

SQL_PURCHASE_EVENT_SET_SPECIAL: Final = (
    "UPDATE purchase_event SET is_special_event = ? "
    "WHERE household_id = ? AND purchase_id = ? AND is_special_event <> ?"
)

SQL_PURCHASE_EVENT_STORE_ORDERS_IN_RANGE: Final = (
    "SELECT purchase_id, occurred_on "
    "FROM purchase_event "
    "WHERE household_id = ? AND kind IN ('main_order', 'top_up') "
    "  AND occurred_on >= ? AND occurred_on <= ? "
    "ORDER BY purchase_id ASC"
)

SQL_CART_BASELINE_LATEST_OTHER_CYCLE: Final = (
    "SELECT cycle_id "
    "FROM cart_baseline b "
    "WHERE household_id = ? AND store_key = ? AND cycle_id <> ? "
    # What a later cart has replaced is no longer standing.
    "  AND written_at >= COALESCE(("
    "      SELECT MAX(created_at) FROM cart_write_ledger l "
    "      WHERE l.household_id = b.household_id AND l.store_key = b.store_key "
    "        AND l.source = 'compose' AND l.status = 'applied'), '') "
    "ORDER BY written_at DESC, cycle_id DESC "
    "LIMIT 1"
)

SQL_CART_WRITE_LEDGER_COUNT_CYCLE: Final = (
    "SELECT COUNT(*) FROM cart_write_ledger "
    "WHERE household_id = ? AND store_key = ? AND cycle_id = ? "
    "  AND status IN ('applied', 'partial_failure', 'rolled_back')"
)

SQL_HUMAN_CART_EDITS_COPY_CYCLE: Final = """\
INSERT INTO human_cart_edits (
    household_id, store_key, cycle_id, expected_delivery_on, sku_id, name_snapshot,
    edit, agent_quantity_milli, human_quantity_milli, acknowledged, origin, seen_at
)
SELECT household_id, store_key, ?, expected_delivery_on, sku_id, name_snapshot,
       edit, agent_quantity_milli, human_quantity_milli, acknowledged, origin, seen_at
FROM human_cart_edits
WHERE household_id = ? AND store_key = ? AND cycle_id = ? AND seen_at >= ?
ON CONFLICT (household_id, store_key, cycle_id, sku_id) DO NOTHING"""

SQL_CART_WRITE_LEDGER_LATEST_OTHER_CYCLE: Final = (
    "SELECT cycle_id FROM cart_write_ledger "
    "WHERE household_id = ? AND store_key = ? AND cycle_id <> ? "
    "  AND status IN ('applied', 'partial_failure') "
    "ORDER BY created_at DESC LIMIT 1"
)

SQL_HUMAN_CART_EDITS_DELETE_SKU: Final = (
    "DELETE FROM human_cart_edits "
    "WHERE household_id = ? AND store_key = ? AND cycle_id = ? AND sku_id = ?"
)

SQL_DINNER_PLAN_LATEST_UPDATED_FOR_CYCLE: Final = (
    "SELECT MAX(updated_at) FROM dinner_plan "
    "WHERE household_id = ? "
    "  AND (cycle_anchor_on = ? "
    "       OR (cycle_anchor_on < ? AND plan_date >= ? AND plan_date < ?))"
)

SQL_PANTRY_LATEST_UPDATED: Final = (
    "SELECT COUNT(*), COALESCE(MAX(updated_at), ''), COALESCE(MAX(last_confirmed_at), '') "
    "FROM pantry "
    "WHERE household_id = ?"
)

ALL_SQL_STATEMENTS: Final[dict[str, str]] = {
    name: val
    for name, val in list(globals().items())
    if name.startswith("SQL_") and isinstance(val, str)
}
