-- skafferi v2 atomic initial schema (SQLite >= 3.38, STRICT, WAL, foreign_keys=ON)
-- PRAGMA journal_mode = WAL and PRAGMA foreign_keys = ON are enforced by open_database().
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;
PRAGMA application_id = 1397440818; -- 0x534B4132 ('SKA2')
PRAGMA user_version = 1;

BEGIN IMMEDIATE;

-- ============================================================================
-- Infrastructure & Instance Lifecycle (3 tables)
-- ============================================================================

CREATE TABLE schema_migrations (
    version    INTEGER PRIMARY KEY,
    name       TEXT NOT NULL,
    checksum   TEXT NOT NULL,
    applied_at TEXT NOT NULL
) STRICT;

CREATE TABLE instance_state (
    id                INTEGER PRIMARY KEY CHECK (id = 1),
    instance_id       TEXT NOT NULL CHECK (length(instance_id) BETWEEN 8 AND 64),
    state             TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'decommissioned')),
    decommissioned_at TEXT,
    moved_to_hint     TEXT,
    updated_at        TEXT NOT NULL,
    CHECK ((state = 'decommissioned') = (decommissioned_at IS NOT NULL))
) STRICT;

CREATE TABLE transport_budgets (
    budget_key    TEXT NOT NULL PRIMARY KEY,
    minute_window TEXT NOT NULL,
    minute_count  INTEGER NOT NULL DEFAULT 0 CHECK (minute_count >= 0),
    hour_window   TEXT NOT NULL,
    hour_count    INTEGER NOT NULL DEFAULT 0 CHECK (hour_count >= 0),
    day_window    TEXT NOT NULL,
    day_count     INTEGER NOT NULL DEFAULT 0 CHECK (day_count >= 0),
    updated_at    TEXT NOT NULL
) STRICT;

-- ============================================================================
-- Module 1: identity (Shared Store & SKU Catalogue, 7 tables)
-- ============================================================================

CREATE TABLE store (
    store_key    TEXT NOT NULL PRIMARY KEY
                 CHECK (
                     length(store_key) BETWEEN 2 AND 32
                     AND substr(store_key, 1, 1) GLOB '[a-z]'
                     AND store_key NOT GLOB '*[^a-z0-9_]*'
                     AND store_key <> 'own'
                 ),
    kind         TEXT NOT NULL CHECK (kind IN ('cart_store', 'receipt_source', 'enricher', 'fixture')),
    display_name TEXT NOT NULL,
    currency     TEXT NOT NULL CHECK (length(currency) = 3 AND currency NOT GLOB '*[^A-Z]*'),
    created_at   TEXT NOT NULL
) STRICT;

CREATE TABLE sku (
    sku_id                INTEGER PRIMARY KEY AUTOINCREMENT,
    store_key             TEXT NOT NULL REFERENCES store(store_key),
    ref                   TEXT NOT NULL CHECK (length(ref) BETWEEN 1 AND 128),
    name                  TEXT NOT NULL,
    concept_key           TEXT NOT NULL,
    brand                 TEXT,
    gtin                  TEXT CHECK (
                              gtin IS NULL
                              OR (length(gtin) IN (8, 12, 13, 14) AND gtin NOT GLOB '*[^0-9]*')
                          ),
    gtin_restricted       INTEGER NOT NULL DEFAULT 0 CHECK (gtin_restricted IN (0, 1)),
    dept                  TEXT NOT NULL CHECK (dept IN (
                              'fish', 'meat', 'plant_protein', 'produce', 'dairy', 'bakery',
                              'frozen', 'dry_goods', 'drinks', 'snacks', 'household', 'other'
                          )),
    storage               TEXT NOT NULL CHECK (storage IN ('ambient', 'chilled', 'frozen')),
    storage_confidence    TEXT NOT NULL DEFAULT 'inferred_from_dept'
                          CHECK (storage_confidence IN ('explicit', 'inferred_from_dept')),
    store_category_key    TEXT,
    store_category_label  TEXT,
    generic_name          TEXT,
    is_organic            INTEGER NOT NULL DEFAULT 0 CHECK (is_organic IN (0, 1)),
    qty_dimension         TEXT CHECK (qty_dimension IS NULL OR qty_dimension IN ('mass', 'volume', 'count')),
    qty_amount_milli      INTEGER CHECK (qty_amount_milli IS NULL OR qty_amount_milli > 0),
    qty_sale_unit         TEXT CHECK (qty_sale_unit IS NULL OR length(qty_sale_unit) BETWEEN 1 AND 32),
    qty_pack_count        INTEGER NOT NULL DEFAULT 1 CHECK (qty_pack_count >= 1),
    image_url             TEXT,
    first_seen_on         TEXT,
    last_seen_on          TEXT,
    last_checked_at       TEXT,
    last_unavailable_at   TEXT,
    sold_out_announced_at TEXT,
    CHECK ((qty_dimension IS NULL) = (qty_amount_milli IS NULL)),
    CHECK (NOT (gtin IS NULL AND gtin_restricted = 1)),
    UNIQUE (store_key, ref)
) STRICT;

CREATE INDEX ix_sku_concept ON sku (concept_key);
CREATE INDEX ix_sku_gtin ON sku (gtin) WHERE gtin IS NOT NULL;
CREATE INDEX ix_sku_store_category ON sku (store_key, store_category_key) WHERE store_category_key IS NOT NULL;
CREATE INDEX ix_sku_dept_storage ON sku (dept, storage);

CREATE TABLE offer_observation (
    sku_id        INTEGER NOT NULL REFERENCES sku(sku_id) ON DELETE CASCADE,
    location_ref  TEXT NOT NULL DEFAULT '',
    observed_on   TEXT NOT NULL,
    source        TEXT NOT NULL CHECK (source IN ('order', 'receipt', 'catalogue', 'enricher', 'other')),
    amount_minor  INTEGER CHECK (amount_minor IS NULL OR amount_minor >= 0),
    currency      TEXT NOT NULL CHECK (length(currency) = 3 AND currency NOT GLOB '*[^A-Z]*'),
    is_discounted INTEGER NOT NULL DEFAULT 0 CHECK (is_discounted IN (0, 1)),
    available     INTEGER CHECK (available IS NULL OR available IN (0, 1)),
    observed_at   TEXT NOT NULL,
    known_at      TEXT NOT NULL,
    CHECK (amount_minor IS NOT NULL OR available IS NOT NULL),
    PRIMARY KEY (sku_id, location_ref, observed_on, source)
) STRICT;

CREATE INDEX ix_offer_observation_sku_date ON offer_observation (sku_id, observed_on DESC, observed_at DESC);
CREATE INDEX ix_offer_observation_known ON offer_observation (sku_id, known_at DESC);

CREATE TABLE item (
    item_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    canonical_name TEXT NOT NULL,
    dept           TEXT NOT NULL CHECK (dept IN (
                       'fish', 'meat', 'plant_protein', 'produce', 'dairy', 'bakery',
                       'frozen', 'dry_goods', 'drinks', 'snacks', 'household', 'other'
                   )),
    storage        TEXT NOT NULL CHECK (storage IN ('ambient', 'chilled', 'frozen')),
    created_at     TEXT NOT NULL
) STRICT;

CREATE TABLE item_sku (
    item_id     INTEGER NOT NULL REFERENCES item(item_id) ON DELETE CASCADE,
    sku_id      INTEGER NOT NULL UNIQUE REFERENCES sku(sku_id) ON DELETE CASCADE,
    evidence    TEXT NOT NULL CHECK (evidence IN ('gtin', 'lineage', 'human')),
    confidence  REAL NOT NULL DEFAULT 1.0 CHECK (confidence > 0.0 AND confidence <= 1.0),
    verified_by TEXT,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (item_id, sku_id)
) STRICT;

CREATE TABLE sku_similarity_prior (
    sku_a_id    INTEGER NOT NULL REFERENCES sku(sku_id) ON DELETE CASCADE,
    sku_b_id    INTEGER NOT NULL REFERENCES sku(sku_id) ON DELETE CASCADE,
    method      TEXT NOT NULL CHECK (method IN ('concept', 'kind_tokens', 'provider_alt', 'name_overlap')),
    score       REAL NOT NULL CHECK (score >= 0.0 AND score <= 1.0),
    computed_at TEXT NOT NULL,
    CHECK (sku_a_id < sku_b_id),
    PRIMARY KEY (sku_a_id, sku_b_id, method)
) STRICT;

CREATE INDEX ix_sku_similarity_b ON sku_similarity_prior (sku_b_id, method);

CREATE TABLE sku_allergen (
    sku_id              INTEGER NOT NULL REFERENCES sku(sku_id) ON DELETE CASCADE,
    eu14_code           TEXT NOT NULL CHECK (eu14_code IN (
                            'gluten', 'crustaceans', 'eggs', 'fish', 'peanuts', 'soybeans', 'milk',
                            'tree_nuts', 'celery', 'mustard', 'sesame', 'sulphites', 'lupin', 'molluscs'
                        )),
    level               TEXT NOT NULL CHECK (level IN ('contains', 'may_contain', 'free')),
    source              TEXT NOT NULL CHECK (source IN ('provider', 'kassal', 'lexicon')),
    claim_status        TEXT NOT NULL DEFAULT 'active' CHECK (claim_status IN ('active', 'withdrawn')),
    gtin_at_observation TEXT,
    observed_at         TEXT NOT NULL,
    known_at            TEXT NOT NULL,
    CHECK (NOT (source = 'lexicon' AND level = 'free')),
    PRIMARY KEY (sku_id, eu14_code, source, observed_at)
) STRICT;

CREATE INDEX ix_sku_allergen_code ON sku_allergen (eu14_code, level, claim_status);
CREATE INDEX ix_sku_allergen_known ON sku_allergen (sku_id, eu14_code, known_at DESC);

-- ============================================================================
-- Module 1: identity (Household Profile, Rules, Allergen Attestations, Trust & Context, 7 tables)
-- ============================================================================

CREATE TABLE household (
    household_id         TEXT NOT NULL PRIMARY KEY
                         CHECK (
                             length(household_id) BETWEEN 1 AND 32
                             AND substr(household_id, 1, 1) GLOB '[a-z0-9]'
                             AND household_id NOT GLOB '*[^a-z0-9_-]*'
                         ),
    display_name         TEXT,
    timezone             TEXT NOT NULL DEFAULT 'Europe/Oslo',
    locale               TEXT NOT NULL DEFAULT 'nb' CHECK (locale IN ('nb', 'en')),
    currency             TEXT NOT NULL DEFAULT 'NOK' CHECK (length(currency) = 3 AND currency NOT GLOB '*[^A-Z]*'),
    delivery_address_ref TEXT,
    bootstrapped_at      TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
) STRICT;

CREATE TABLE household_setting (
    setting_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id    TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    key             TEXT NOT NULL CHECK (length(key) BETWEEN 1 AND 64),
    value_json      TEXT NOT NULL,
    provenance      TEXT NOT NULL CHECK (provenance IN ('default', 'inferred', 'observed', 'stated')),
    source          TEXT NOT NULL DEFAULT 'bootstrap'
                    CHECK (source IN ('bootstrap', 'mcp', 'cli', 'household_toml', 'provider', 'v1_import')),
    effective_from  TEXT NOT NULL,
    effective_until TEXT,
    created_at      TEXT NOT NULL
) STRICT;

CREATE UNIQUE INDEX ux_household_setting_active
    ON household_setting (household_id, key) WHERE effective_until IS NULL;
CREATE INDEX ix_household_setting_temporal
    ON household_setting (household_id, key, effective_from, effective_until);

CREATE TABLE household_member (
    version_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id        TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    member_id           TEXT NOT NULL CHECK (length(member_id) BETWEEN 1 AND 64),
    label               TEXT NOT NULL,
    role                TEXT NOT NULL DEFAULT 'adult' CHECK (role IN ('adult', 'child', 'guest')),
    birth_year          INTEGER CHECK (birth_year IS NULL OR (birth_year BETWEEN 1900 AND 2200)),
    portion_factor      REAL NOT NULL DEFAULT 1.0 CHECK (portion_factor > 0.0),
    external_entity_ref TEXT,
    diet_json           TEXT NOT NULL DEFAULT '[]',
    source              TEXT NOT NULL DEFAULT 'stated'
                        CHECK (source IN ('stated', 'household_toml', 'v1_import')),
    effective_from      TEXT NOT NULL,
    effective_until     TEXT,
    created_at          TEXT NOT NULL
) STRICT;

CREATE UNIQUE INDEX ux_household_member_active
    ON household_member (household_id, member_id) WHERE effective_until IS NULL;
CREATE INDEX ix_household_member_temporal
    ON household_member (household_id, member_id, effective_from, effective_until);

CREATE TABLE household_rules (
    version_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id      TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    rule_id           TEXT NOT NULL CHECK (length(rule_id) BETWEEN 1 AND 64),
    kind              TEXT NOT NULL CHECK (kind IN ('exclude', 'prefer', 'require', 'limit')),
    pattern           TEXT NOT NULL,
    match_on          TEXT NOT NULL DEFAULT 'name'
                      CHECK (match_on IN ('eu14', 'name', 'concept', 'dept', 'dinner_kind', 'recipe')),
    eu14_code         TEXT CHECK (eu14_code IS NULL OR eu14_code IN (
                          'gluten', 'crustaceans', 'eggs', 'fish', 'peanuts', 'soybeans', 'milk',
                          'tree_nuts', 'celery', 'mustard', 'sesame', 'sulphites', 'lupin', 'molluscs'
                      )),
    severity          TEXT NOT NULL DEFAULT 'soft' CHECK (severity IN ('hard', 'soft')),
    allow_may_contain INTEGER NOT NULL DEFAULT 0 CHECK (allow_may_contain IN (0, 1)),
    max_per_week      INTEGER CHECK (max_per_week IS NULL OR max_per_week >= 0),
    weekday           INTEGER CHECK (weekday IS NULL OR (weekday BETWEEN 0 AND 6)),
    member_id         TEXT,   -- RESTRICT enforced by skafferi.store: members with active rules cannot retire without resolving rules
    reason            TEXT,
    source            TEXT NOT NULL DEFAULT 'stated'
                      CHECK (source IN ('stated', 'learned', 'household_toml', 'v1_import')),
    effective_from    TEXT NOT NULL,
    effective_until   TEXT,
    created_at        TEXT NOT NULL,
    CHECK ((match_on = 'eu14') = (eu14_code IS NOT NULL))
) STRICT;

CREATE UNIQUE INDEX ux_household_rules_active
    ON household_rules (household_id, rule_id) WHERE effective_until IS NULL;
CREATE INDEX ix_household_rules_temporal
    ON household_rules (household_id, rule_id, effective_from, effective_until);
CREATE INDEX ix_household_rules_active
    ON household_rules (household_id, severity, kind) WHERE effective_until IS NULL;

-- Per-household human label checks (never shared across households in sku_allergen)
CREATE TABLE household_sku_allergen (
    attestation_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id        TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    sku_id              INTEGER NOT NULL REFERENCES sku(sku_id) ON DELETE CASCADE,
    eu14_code           TEXT NOT NULL CHECK (eu14_code IN (
                            'gluten', 'crustaceans', 'eggs', 'fish', 'peanuts', 'soybeans', 'milk',
                            'tree_nuts', 'celery', 'mustard', 'sesame', 'sulphites', 'lupin', 'molluscs'
                        )),
    level               TEXT NOT NULL CHECK (level IN ('contains', 'may_contain', 'free')),
    claim_status        TEXT NOT NULL DEFAULT 'active' CHECK (claim_status IN ('active', 'withdrawn')),
    gtin_at_observation TEXT,
    evidence_revision   TEXT,
    confirmed_via       TEXT NOT NULL CHECK (confirmed_via IN ('local_cli', 'confirmed_code')),
    observed_at         TEXT NOT NULL,
    known_at            TEXT NOT NULL
) STRICT;

CREATE INDEX ix_household_sku_allergen_lookup
    ON household_sku_allergen (household_id, sku_id, eu14_code, known_at DESC);

CREATE TABLE household_trusted_sku (
    household_id  TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    sku_id        INTEGER NOT NULL REFERENCES sku(sku_id) ON DELETE CASCADE,
    eu14_code     TEXT NOT NULL CHECK (eu14_code IN (
                      'gluten', 'crustaceans', 'eggs', 'fish', 'peanuts', 'soybeans', 'milk',
                      'tree_nuts', 'celery', 'mustard', 'sesame', 'sulphites', 'lupin', 'molluscs'
                  )),
    basis         TEXT NOT NULL CHECK (basis IN ('human_confirmed', 'grandfathered_history')),
    trust_scope   TEXT NOT NULL DEFAULT 'unknown_only'
                  CHECK (trust_scope IN ('unknown_only', 'includes_may_contain')),
    gtin_at_grant TEXT,
    granted_at    TEXT NOT NULL,
    revoked_at    TEXT,
    revoke_reason TEXT,
    note          TEXT,
    PRIMARY KEY (household_id, sku_id, eu14_code, granted_at)
) STRICT;

CREATE UNIQUE INDEX ux_household_trusted_sku_active
    ON household_trusted_sku (household_id, sku_id, eu14_code) WHERE revoked_at IS NULL;

CREATE TABLE facts (
    fact_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id  TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    subject       TEXT NOT NULL,
    predicate     TEXT NOT NULL,
    value         TEXT NOT NULL,
    confidence    REAL NOT NULL DEFAULT 0.5 CHECK (confidence >= 0.0 AND confidence <= 1.0),
    source        TEXT NOT NULL CHECK (source IN ('observed', 'asked', 'inferred', 'stated')),
    evidence_json TEXT,
    learned_at    TEXT NOT NULL,
    superseded_by INTEGER REFERENCES facts(fact_id),
    active        INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1))
) STRICT;

CREATE INDEX ix_facts_lookup ON facts (household_id, subject, predicate, active);

-- ============================================================================
-- Infrastructure (household-scoped): Poll State, Tokens, Audit, Idempotency (4 tables)
-- ============================================================================

CREATE TABLE poll_state (
    household_id TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    task_key     TEXT NOT NULL CHECK (length(task_key) BETWEEN 1 AND 64),
    ok           INTEGER NOT NULL DEFAULT 1 CHECK (ok IN (0, 1)),
    last_run_at  TEXT NOT NULL,
    last_ok_at   TEXT,
    duration_ms  INTEGER CHECK (duration_ms IS NULL OR duration_ms >= 0),
    error_code   TEXT,
    detail_json  TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (household_id, task_key)
) STRICT;

CREATE TABLE api_tokens (
    token_id     TEXT NOT NULL PRIMARY KEY CHECK (length(token_id) BETWEEN 1 AND 64),
    household_id TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    label        TEXT NOT NULL,
    scope        TEXT NOT NULL CHECK (scope IN ('mcp_read', 'mcp_default', 'mcp_full', 'mcp_chat', 'mcp_plan', 'mcp_retro')),
    token_hash   TEXT NOT NULL UNIQUE,
    created_at   TEXT NOT NULL,
    expires_at   TEXT NOT NULL,
    revoked_at   TEXT,
    last_used_at TEXT
) STRICT;

CREATE INDEX ix_api_tokens_household ON api_tokens (household_id, revoked_at);

CREATE TABLE action_log (
    action_id           INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id        TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    actor               TEXT NOT NULL CHECK (actor IN ('mcp', 'scheduler', 'cli', 'system')),
    scope               TEXT,
    tool_or_job         TEXT NOT NULL,
    mutating            INTEGER NOT NULL DEFAULT 0 CHECK (mutating IN (0, 1)),
    ok                  INTEGER NOT NULL DEFAULT 1 CHECK (ok IN (0, 1)),
    error_code          TEXT,
    idempotency_key     TEXT,
    args_sha256         TEXT,
    result_summary_json TEXT,
    duration_ms         INTEGER CHECK (duration_ms IS NULL OR duration_ms >= 0),
    created_at          TEXT NOT NULL
) STRICT;

CREATE INDEX ix_action_log_recent ON action_log (household_id, created_at DESC);
CREATE INDEX ix_action_log_mutating ON action_log (household_id, mutating, created_at DESC);

CREATE TABLE mcp_idempotency (
    household_id    TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    scope           TEXT NOT NULL,
    tool            TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    args_sha256     TEXT NOT NULL,
    result_json     TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    PRIMARY KEY (household_id, scope, tool, idempotency_key)
) STRICT;

CREATE INDEX ix_mcp_idempotency_created ON mcp_idempotency (created_at);

-- ============================================================================
-- Module 5: meals (Recipes, Dinner Plan, Dinner Pages, Recurring Meals, 5 tables)
-- (Declared before purchase_recipe so composite FKs resolve cleanly)
-- ============================================================================

CREATE TABLE recipes (
    household_id           TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    recipe_id              TEXT NOT NULL CHECK (length(recipe_id) BETWEEN 1 AND 128),
    source                 TEXT NOT NULL,
    store_ref              TEXT,
    title                  TEXT NOT NULL,
    url                    TEXT,
    provider_name          TEXT,
    prep_minutes           INTEGER CHECK (prep_minutes IS NULL OR prep_minutes >= 0),
    ingredients_json       TEXT NOT NULL DEFAULT '[]',
    kinds_json             TEXT NOT NULL DEFAULT '[]',
    base_portions          REAL CHECK (base_portions IS NULL OR base_portions > 0.0),
    default_portions       REAL CHECK (default_portions IS NULL OR default_portions > 0.0),
    store_list_ref         TEXT,
    lead                   TEXT,
    steps_json             TEXT,
    tips_json              TEXT,
    amounts_json           TEXT,
    difficulty             TEXT,
    image_url              TEXT,
    household_version_json TEXT,
    times_used             INTEGER NOT NULL DEFAULT 0 CHECK (times_used >= 0),
    last_used_on           TEXT,
    liked                  INTEGER CHECK (liked IS NULL OR liked IN (-1, 0, 1)),
    created_at             TEXT NOT NULL,
    updated_at             TEXT NOT NULL,
    PRIMARY KEY (household_id, recipe_id)
) STRICT;

CREATE INDEX ix_recipes_source ON recipes (household_id, source);

CREATE TABLE dinner_plan (
    household_id     TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    plan_date        TEXT NOT NULL,
    cycle_anchor_on  TEXT NOT NULL,
    recipe_id        TEXT,
    status           TEXT NOT NULL CHECK (status IN ('proposed', 'accepted', 'skipped', 'dropped', 'cooked')),
    rationale_json   TEXT,
    portions         REAL CHECK (portions IS NULL OR portions > 0.0),
    adjustments_json TEXT,
    chosen_by        TEXT CHECK (chosen_by IS NULL OR chosen_by IN ('household', 'planner', 'fallback')),
    rating           TEXT CHECK (rating IS NULL OR rating IN ('again', 'fine', 'never')),
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    PRIMARY KEY (household_id, plan_date),
    FOREIGN KEY (household_id, recipe_id) REFERENCES recipes(household_id, recipe_id)
) STRICT;

CREATE INDEX ix_dinner_plan_cycle ON dinner_plan (household_id, cycle_anchor_on);

CREATE TABLE dinner_pages (
    household_id    TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    plan_date       TEXT NOT NULL,
    recipe_id       TEXT NOT NULL,
    store_key       TEXT NOT NULL REFERENCES store(store_key),
    cycle_anchor_on TEXT NOT NULL,
    list_ref        TEXT,
    title           TEXT,
    description     TEXT,
    products_json   TEXT,
    state           TEXT NOT NULL DEFAULT 'ours' CHECK (state IN ('ours', 'theirs', 'gone')),
    image_done      INTEGER NOT NULL DEFAULT 0 CHECK (image_done IN (0, 1)),
    checked_at      TEXT,
    written_at      TEXT,
    PRIMARY KEY (household_id, plan_date, recipe_id),
    FOREIGN KEY (household_id, recipe_id) REFERENCES recipes(household_id, recipe_id)
) STRICT;

CREATE INDEX ix_dinner_pages_cycle ON dinner_pages (household_id, cycle_anchor_on);

CREATE TABLE recurring_meals (
    version_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id     TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    meal_id          TEXT NOT NULL CHECK (length(meal_id) BETWEEN 1 AND 64),
    name             TEXT NOT NULL,
    per_weekday_json TEXT NOT NULL,
    member_ids_json  TEXT,
    source           TEXT NOT NULL DEFAULT 'stated'
                     CHECK (source IN ('stated', 'household_toml', 'v1_import')),
    effective_from   TEXT NOT NULL,
    effective_until  TEXT,
    updated_at       TEXT NOT NULL
) STRICT;

CREATE UNIQUE INDEX ux_recurring_meals_active
    ON recurring_meals (household_id, meal_id) WHERE effective_until IS NULL;
CREATE INDEX ix_recurring_meals_temporal
    ON recurring_meals (household_id, meal_id, effective_from, effective_until);

CREATE TABLE written_recipes (
    household_id    TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    fingerprint     TEXT NOT NULL CHECK (length(fingerprint) BETWEEN 1 AND 128),
    recipe_id       TEXT NOT NULL,
    portions        REAL CHECK (portions IS NULL OR portions > 0.0),
    body_json       TEXT,
    model           TEXT,
    attempts        INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_attempt_at TEXT,
    created_at      TEXT NOT NULL,
    PRIMARY KEY (household_id, fingerprint),
    FOREIGN KEY (household_id, recipe_id) REFERENCES recipes(household_id, recipe_id)
) STRICT;

CREATE INDEX ix_written_recipes_recipe ON written_recipes (household_id, recipe_id);

-- ============================================================================
-- Unified Purchases (identity / consumption input, 4 tables)
-- ============================================================================

CREATE TABLE purchase_event (
    purchase_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id       TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    store_key          TEXT NOT NULL REFERENCES store(store_key),
    external_ref       TEXT NOT NULL CHECK (length(external_ref) BETWEEN 1 AND 128),
    kind               TEXT NOT NULL CHECK (kind IN ('main_order', 'top_up', 'receipt')),
    kind_source        TEXT NOT NULL DEFAULT 'inferred'
                       CHECK (kind_source IN ('inferred', 'stated', 'source_default')),
    status             TEXT NOT NULL CHECK (status IN ('placed', 'amendable', 'delivered', 'cancelled', 'settled')),
    ordered_at         TEXT,
    occurred_on        TEXT,
    occurred_at        TEXT,
    cutoff_at          TEXT,
    total_minor        INTEGER NOT NULL DEFAULT 0,
    delivery_fee_minor INTEGER NOT NULL DEFAULT 0 CHECK (delivery_fee_minor >= 0),
    currency           TEXT NOT NULL CHECK (length(currency) = 3 AND currency NOT GLOB '*[^A-Z]*'),
    is_special_event   INTEGER NOT NULL DEFAULT 0 CHECK (is_special_event IN (0, 1)),
    pantry_absorbed_at TEXT,
    settled_at         TEXT,
    fetched_at         TEXT NOT NULL,
    known_at           TEXT NOT NULL,
    UNIQUE (household_id, store_key, external_ref)
) STRICT;

CREATE INDEX ix_purchase_event_occurred
    ON purchase_event (household_id, kind, occurred_on);
CREATE INDEX ix_purchase_event_known
    ON purchase_event (household_id, kind, known_at);
CREATE INDEX ix_purchase_event_store_occurred
    ON purchase_event (household_id, store_key, occurred_on);

CREATE TABLE purchase_line (
    purchase_id      INTEGER NOT NULL REFERENCES purchase_event(purchase_id) ON DELETE CASCADE,
    sku_id           INTEGER NOT NULL REFERENCES sku(sku_id),
    name_at_purchase TEXT NOT NULL,
    quantity_milli   INTEGER NOT NULL CHECK (quantity_milli > 0),
    gross_minor      INTEGER NOT NULL CHECK (gross_minor >= 0),
    currency         TEXT NOT NULL CHECK (length(currency) = 3 AND currency NOT GLOB '*[^A-Z]*'),
    had_discount     INTEGER NOT NULL DEFAULT 0 CHECK (had_discount IN (0, 1)),
    from_recipe_id   TEXT,
    PRIMARY KEY (purchase_id, sku_id)
) STRICT;

CREATE INDEX ix_purchase_line_sku ON purchase_line (sku_id, purchase_id);

CREATE TABLE purchase_line_removal (
    purchase_id            INTEGER NOT NULL REFERENCES purchase_event(purchase_id) ON DELETE CASCADE,
    sku_id                 INTEGER NOT NULL REFERENCES sku(sku_id),
    removed_quantity_milli INTEGER NOT NULL CHECK (removed_quantity_milli > 0),
    removed_gross_minor    INTEGER NOT NULL DEFAULT 0 CHECK (removed_gross_minor >= 0),
    origin                 TEXT NOT NULL DEFAULT 'post_checkout'
                           CHECK (origin IN ('post_checkout', 'agent_amendment', 'stockout_credit', 'legacy_unknown')),
    PRIMARY KEY (purchase_id, sku_id, origin)
) STRICT;

CREATE TABLE purchase_recipe (
    purchase_id       INTEGER NOT NULL REFERENCES purchase_event(purchase_id) ON DELETE CASCADE,
    household_id      TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    recipe_id         TEXT NOT NULL,
    title_at_purchase TEXT,
    provider_name     TEXT,
    PRIMARY KEY (purchase_id, recipe_id),
    FOREIGN KEY (household_id, recipe_id) REFERENCES recipes(household_id, recipe_id)
) STRICT;

CREATE INDEX ix_purchase_recipe_household ON purchase_recipe (household_id, recipe_id);

-- ============================================================================
-- Module 2: presence (Calendar Events & Effective-Dated Presence Slots, 2 tables)
-- ============================================================================

CREATE TABLE calendar_events (
    household_id     TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    source_key       TEXT NOT NULL CHECK (length(source_key) BETWEEN 1 AND 128),
    uid              TEXT NOT NULL CHECK (length(uid) BETWEEN 1 AND 512),
    summary          TEXT NOT NULL,
    summary_sha256   TEXT NOT NULL,
    starts_at        TEXT NOT NULL,
    ends_at          TEXT NOT NULL,
    all_day          INTEGER NOT NULL DEFAULT 0 CHECK (all_day IN (0, 1)),
    classification   TEXT CHECK (classification IS NULL OR classification IN (
                         'normal', 'eating_out', 'guests', 'time_squeezed', 'away', 'covered', 'event'
                     )),
    classified_by    TEXT CHECK (classified_by IS NULL OR classified_by IN ('model', 'human', 'rule')),
    classified_at    TEXT,
    affects_dinner   INTEGER NOT NULL DEFAULT 0 CHECK (affects_dinner IN (0, 1)),
    guests_adults    INTEGER NOT NULL DEFAULT 0 CHECK (guests_adults >= 0),
    guests_children  INTEGER NOT NULL DEFAULT 0 CHECK (guests_children >= 0),
    confidence       REAL CHECK (confidence IS NULL OR (confidence >= 0.0 AND confidence <= 1.0)),
    attribution_json TEXT,
    last_seen_at     TEXT NOT NULL,
    tombstoned_at    TEXT,
    CHECK ((classification IS NULL) = (classified_by IS NULL)),
    PRIMARY KEY (household_id, source_key, uid)
) STRICT;

-- Serves the exact query in Spec 01 §6.5
CREATE INDEX ix_calendar_events_unclassified
    ON calendar_events (household_id, starts_at, uid)
    WHERE classification IS NULL AND tombstoned_at IS NULL;

CREATE INDEX ix_calendar_events_window
    ON calendar_events (household_id, starts_at, ends_at)
    WHERE tombstoned_at IS NULL;

CREATE TABLE presence_slots (
    slot_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id     TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    slot_date        TEXT NOT NULL,
    dinner_needed    INTEGER NOT NULL DEFAULT 1 CHECK (dinner_needed IN (0, 1)),
    adults_home      INTEGER NOT NULL DEFAULT 2 CHECK (adults_home >= 0),
    kids_home        INTEGER NOT NULL DEFAULT 0 CHECK (kids_home >= 0),
    max_prep_minutes INTEGER CHECK (max_prep_minutes IS NULL OR max_prep_minutes >= 0),
    occasion         TEXT NOT NULL DEFAULT 'normal' CHECK (occasion IN (
                         'normal', 'eating_out', 'guests', 'time_squeezed', 'away', 'covered', 'event'
                     )),
    confidence       REAL NOT NULL DEFAULT 0.5 CHECK (confidence >= 0.0 AND confidence <= 1.0),
    evidence_json    TEXT NOT NULL DEFAULT '[]',
    source           TEXT NOT NULL DEFAULT 'calendar' CHECK (source IN ('calendar', 'stated')),
    effective_from   TEXT NOT NULL,
    effective_until  TEXT,
    computed_at      TEXT NOT NULL
) STRICT;

CREATE UNIQUE INDEX ux_presence_slots_active
    ON presence_slots (household_id, slot_date, source) WHERE effective_until IS NULL;
CREATE INDEX ix_presence_slots_temporal
    ON presence_slots (household_id, slot_date, effective_from, effective_until);

-- ============================================================================
-- Module 4: inventory (Policies, Substitutions, Pantry & Usage, 4 tables)
-- ============================================================================

CREATE TABLE product_policy (
    version_id               INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id             TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    policy_id                TEXT NOT NULL CHECK (length(policy_id) BETWEEN 1 AND 64),
    policy                   TEXT NOT NULL CHECK (policy IN (
                                 'human_managed', 'slow_staple', 'weekly_cap', 'keep_on_hand'
                             )),
    sku_id                   INTEGER REFERENCES sku(sku_id),
    concept_pattern          TEXT,
    group_key                TEXT,
    prefer_sku_id            INTEGER REFERENCES sku(sku_id),
    bulk_threshold_milli     INTEGER CHECK (bulk_threshold_milli IS NULL OR bulk_threshold_milli > 0),
    weeks_per_unit           REAL CHECK (weeks_per_unit IS NULL OR weeks_per_unit > 0.0),
    max_units_per_week_milli INTEGER CHECK (max_units_per_week_milli IS NULL OR max_units_per_week_milli >= 0),
    min_units_per_week_milli INTEGER CHECK (min_units_per_week_milli IS NULL OR min_units_per_week_milli >= 0),
    member_min_units_milli   INTEGER CHECK (member_min_units_milli IS NULL OR member_min_units_milli >= 0),
    keep_units_milli         INTEGER CHECK (keep_units_milli IS NULL OR keep_units_milli >= 0),
    reason                   TEXT,
    source                   TEXT NOT NULL DEFAULT 'stated'
                             CHECK (source IN ('stated', 'learned', 'household_toml', 'v1_import')),
    effective_from           TEXT NOT NULL,
    effective_until          TEXT,
    created_at               TEXT NOT NULL,
    CHECK ((sku_id IS NULL) <> (concept_pattern IS NULL))
) STRICT;

CREATE UNIQUE INDEX ux_product_policy_active_id
    ON product_policy (household_id, policy_id) WHERE effective_until IS NULL;
CREATE UNIQUE INDEX ux_product_policy_active_sku
    ON product_policy (household_id, policy, sku_id)
    WHERE sku_id IS NOT NULL AND effective_until IS NULL;
CREATE UNIQUE INDEX ux_product_policy_active_concept
    ON product_policy (household_id, policy, concept_pattern)
    WHERE concept_pattern IS NOT NULL AND effective_until IS NULL;
CREATE INDEX ix_product_policy_temporal
    ON product_policy (household_id, policy, effective_from, effective_until);
CREATE INDEX ix_product_policy_group
    ON product_policy (household_id, group_key) WHERE group_key IS NOT NULL;

CREATE TABLE substitutions (
    substitution_id INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id    TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    from_sku_id     INTEGER NOT NULL REFERENCES sku(sku_id),
    to_sku_id       INTEGER NOT NULL REFERENCES sku(sku_id),
    reason          TEXT NOT NULL CHECK (reason IN ('discontinued', 'seasonal', 'size_change', 'user', 'learned')),
    confidence      REAL NOT NULL DEFAULT 0.5 CHECK (confidence > 0.0 AND confidence <= 1.0),
    source          TEXT NOT NULL DEFAULT 'stated'
                    CHECK (source IN ('stated', 'learned', 'catalogue', 'v1_import')),
    effective_from  TEXT NOT NULL,
    effective_until TEXT,
    created_at      TEXT NOT NULL,
    CHECK (from_sku_id <> to_sku_id)
) STRICT;

CREATE UNIQUE INDEX ux_substitutions_active
    ON substitutions (household_id, from_sku_id, to_sku_id) WHERE effective_until IS NULL;
CREATE INDEX ix_substitutions_temporal
    ON substitutions (household_id, from_sku_id, effective_from, effective_until);

CREATE TABLE pantry (
    household_id          TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    concept_key           TEXT NOT NULL CHECK (length(concept_key) BETWEEN 1 AND 256),
    item_id               INTEGER REFERENCES item(item_id),
    estimated_units_milli INTEGER NOT NULL DEFAULT 0 CHECK (estimated_units_milli >= 0),
    residual_dimension    TEXT CHECK (residual_dimension IS NULL OR residual_dimension IN ('mass', 'volume', 'count')),
    residual_amount_milli INTEGER CHECK (residual_amount_milli IS NULL OR residual_amount_milli >= 0),
    last_confirmed_at     TEXT,
    confirmed_units_milli INTEGER CHECK (confirmed_units_milli IS NULL OR confirmed_units_milli >= 0),
    confidence            REAL NOT NULL DEFAULT 0.5 CHECK (confidence >= 0.0 AND confidence <= 1.0),
    updated_at            TEXT NOT NULL,
    CHECK ((residual_dimension IS NULL) = (residual_amount_milli IS NULL)),
    PRIMARY KEY (household_id, concept_key)
) STRICT;

CREATE INDEX ix_pantry_item ON pantry (household_id, item_id) WHERE item_id IS NOT NULL;

CREATE TABLE pantry_usage (
    household_id   TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    concept_key    TEXT NOT NULL CHECK (length(concept_key) BETWEEN 1 AND 256),
    dinner_factor  REAL CHECK (dinner_factor IS NULL OR (dinner_factor >= 0.25 AND dinner_factor <= 4.0)),
    per_week_milli INTEGER NOT NULL DEFAULT 0,
    observations   INTEGER NOT NULL DEFAULT 0 CHECK (observations >= 0),
    updated_at     TEXT NOT NULL,
    PRIMARY KEY (household_id, concept_key)
) STRICT;

-- ============================================================================
-- Module 6: composer (Proposals & Normalized Lines, 2 tables)
-- ============================================================================

CREATE TABLE cart_proposals (
    proposal_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id       TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    store_key          TEXT NOT NULL REFERENCES store(store_key),
    cycle_id           TEXT NOT NULL CHECK (length(cycle_id) BETWEEN 1 AND 64),
    cycle_anchor_on    TEXT NOT NULL,
    horizon_days       INTEGER NOT NULL DEFAULT 7 CHECK (horizon_days > 0),
    total_minor        INTEGER NOT NULL DEFAULT 0 CHECK (total_minor >= 0),
    delivery_fee_minor INTEGER NOT NULL DEFAULT 0 CHECK (delivery_fee_minor >= 0),
    currency           TEXT NOT NULL CHECK (length(currency) = 3 AND currency NOT GLOB '*[^A-Z]*'),
    item_count         INTEGER NOT NULL DEFAULT 0 CHECK (item_count >= 0),
    dry_run            INTEGER NOT NULL DEFAULT 1 CHECK (dry_run IN (0, 1)),
    created_at         TEXT NOT NULL
) STRICT;

CREATE INDEX ix_cart_proposals_cycle
    ON cart_proposals (household_id, store_key, cycle_id, proposal_id DESC);

CREATE TABLE proposal_lines (
    proposal_id        INTEGER NOT NULL REFERENCES cart_proposals(proposal_id) ON DELETE CASCADE,
    sku_id             INTEGER NOT NULL REFERENCES sku(sku_id),
    name_snapshot      TEXT NOT NULL,
    quantity_milli     INTEGER NOT NULL CHECK (quantity_milli > 0),
    layer              TEXT NOT NULL,
    source             TEXT NOT NULL,
    reason_code        TEXT,
    reason_params_json TEXT,
    unit_price_minor   INTEGER CHECK (unit_price_minor IS NULL OR unit_price_minor >= 0),
    currency           TEXT NOT NULL CHECK (length(currency) = 3 AND currency NOT GLOB '*[^A-Z]*'),
    locked             INTEGER NOT NULL DEFAULT 0 CHECK (locked IN (0, 1)),
    confidence         REAL CHECK (confidence IS NULL OR (confidence >= 0.0 AND confidence <= 1.0)),
    score              REAL,
    PRIMARY KEY (proposal_id, sku_id)
) STRICT;

CREATE INDEX ix_proposal_lines_sku ON proposal_lines (sku_id, proposal_id);

-- ============================================================================
-- Module 7: cart_sync (Baseline, Write Ledger, Human Edits & Order Amendments, 4 tables)
-- ============================================================================

CREATE TABLE cart_baseline (
    household_id   TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    store_key      TEXT NOT NULL REFERENCES store(store_key),
    cycle_id       TEXT NOT NULL CHECK (length(cycle_id) BETWEEN 1 AND 64),
    sku_id         INTEGER NOT NULL REFERENCES sku(sku_id),
    group_ref      TEXT NOT NULL DEFAULT '',
    quantity_milli INTEGER NOT NULL CHECK (quantity_milli >= 0),
    proposal_id    INTEGER REFERENCES cart_proposals(proposal_id) ON DELETE SET NULL,
    from_recipe_id TEXT,
    from_list_ref  TEXT,
    written_at     TEXT NOT NULL,
    PRIMARY KEY (household_id, store_key, cycle_id, sku_id, group_ref)
) STRICT;

-- Durable pre-I/O intent ledger for crash recovery, reconciliation binding, and take_back
CREATE TABLE cart_write_ledger (
    write_id               TEXT NOT NULL PRIMARY KEY CHECK (length(write_id) BETWEEN 1 AND 64),
    household_id           TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    store_key              TEXT NOT NULL REFERENCES store(store_key),
    cycle_id               TEXT NOT NULL CHECK (length(cycle_id) BETWEEN 1 AND 64),
    proposal_id            INTEGER REFERENCES cart_proposals(proposal_id) ON DELETE SET NULL,
    principal_authority    TEXT NOT NULL CHECK (principal_authority IN ('automated', 'mcp_agent', 'local_cli', 'confirmed_code')),
    source                 TEXT NOT NULL CHECK (source IN ('compose', 'mcp', 'cli', 'dinner_edit', 'stand_in', 'take_back')),
    idempotency_key        TEXT,
    snapshot_sha256        TEXT NOT NULL,
    before_ownership_json  TEXT NOT NULL,
    target_ownership_json  TEXT NOT NULL,
    verified_deltas_json   TEXT,
    status                 TEXT NOT NULL CHECK (status IN ('intent', 'in_flight', 'applied', 'partial_failure', 'aborted', 'rolled_back')),
    bound_purchase_id      INTEGER REFERENCES purchase_event(purchase_id) ON DELETE SET NULL,
    created_at             TEXT NOT NULL,
    completed_at           TEXT
) STRICT;

CREATE INDEX ix_cart_write_ledger_cycle
    ON cart_write_ledger (household_id, store_key, cycle_id, created_at DESC);

CREATE TABLE human_cart_edits (
    household_id         TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    store_key            TEXT NOT NULL REFERENCES store(store_key),
    cycle_id             TEXT NOT NULL CHECK (length(cycle_id) BETWEEN 1 AND 64),
    expected_delivery_on TEXT,
    sku_id               INTEGER NOT NULL REFERENCES sku(sku_id),
    name_snapshot        TEXT,
    edit                 TEXT NOT NULL CHECK (edit IN ('removed', 'added', 'fewer', 'more')),
    agent_quantity_milli INTEGER CHECK (agent_quantity_milli IS NULL OR agent_quantity_milli >= 0),
    human_quantity_milli INTEGER CHECK (human_quantity_milli IS NULL OR human_quantity_milli >= 0),
    acknowledged         INTEGER NOT NULL DEFAULT 0 CHECK (acknowledged IN (0, 1)),
    origin               TEXT NOT NULL DEFAULT 'cart' CHECK (origin IN ('cart', 'order', 'desk')),
    seen_at              TEXT NOT NULL,
    PRIMARY KEY (household_id, store_key, cycle_id, sku_id)
) STRICT;

CREATE INDEX ix_human_cart_edits_sku ON human_cart_edits (household_id, sku_id, edit);

CREATE TABLE order_amendments (
    household_id       TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    store_key          TEXT NOT NULL REFERENCES store(store_key),
    external_ref       TEXT NOT NULL CHECK (length(external_ref) BETWEEN 1 AND 128),
    cycle_id           TEXT NOT NULL CHECK (length(cycle_id) BETWEEN 1 AND 64),
    cycle_anchor_on    TEXT NOT NULL,
    baseline_json      TEXT NOT NULL,
    extra_json         TEXT NOT NULL DEFAULT '{}',
    agent_removed_json TEXT NOT NULL DEFAULT '{}',
    updated_at         TEXT NOT NULL,
    PRIMARY KEY (household_id, store_key, external_ref)
) STRICT;

-- ============================================================================
-- Module 8: learning (Reconciliations, Scorecards, Signals, Lessons, Posteriors, 5 tables)
-- ============================================================================

CREATE TABLE reconciliations (
    reconciliation_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id           TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    cycle_id               TEXT NOT NULL CHECK (length(cycle_id) BETWEEN 1 AND 64),
    cycle_anchor_on        TEXT NOT NULL,
    proposal_id            INTEGER REFERENCES cart_proposals(proposal_id) ON DELETE SET NULL,
    write_id               TEXT REFERENCES cart_write_ledger(write_id) ON DELETE SET NULL,
    purchase_id            INTEGER REFERENCES purchase_event(purchase_id) ON DELETE SET NULL,
    exact_sku_recall       REAL CHECK (exact_sku_recall IS NULL OR (exact_sku_recall >= 0.0 AND exact_sku_recall <= 1.0)),
    equivalent_fulfillment REAL CHECK (equivalent_fulfillment IS NULL OR (equivalent_fulfillment >= 0.0 AND equivalent_fulfillment <= 1.0)),
    precision_lines        REAL CHECK (precision_lines IS NULL OR (precision_lines >= 0.0 AND precision_lines <= 1.0)),
    unwanted_spend_minor   INTEGER CHECK (unwanted_spend_minor IS NULL OR unwanted_spend_minor >= 0),
    household_added_minor  INTEGER NOT NULL DEFAULT 0 CHECK (household_added_minor >= 0),
    unresolved_ingredients INTEGER NOT NULL DEFAULT 0 CHECK (unresolved_ingredients >= 0),
    currency               TEXT NOT NULL CHECK (length(currency) = 3 AND currency NOT GLOB '*[^A-Z]*'),
    diff_json              TEXT NOT NULL,
    created_at             TEXT NOT NULL,
    UNIQUE (household_id, cycle_id)
) STRICT;

CREATE TABLE retro_scorecards (
    household_id           TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    cycle_id               TEXT NOT NULL CHECK (length(cycle_id) BETWEEN 1 AND 64),
    cycle_anchor_on        TEXT NOT NULL,
    precision_lines        REAL NOT NULL CHECK (precision_lines >= 0.0 AND precision_lines <= 1.0),
    precision_spend        REAL NOT NULL CHECK (precision_spend >= 0.0 AND precision_spend <= 1.0),
    fp_lines               INTEGER NOT NULL CHECK (fp_lines >= 0),
    fp_spend_minor         INTEGER NOT NULL CHECK (fp_spend_minor >= 0),
    currency               TEXT NOT NULL CHECK (length(currency) = 3 AND currency NOT GLOB '*[^A-Z]*'),
    exact_sku_recall       REAL NOT NULL CHECK (exact_sku_recall >= 0.0 AND exact_sku_recall <= 1.0),
    equivalent_fulfillment REAL CHECK (equivalent_fulfillment IS NULL OR (equivalent_fulfillment >= 0.0 AND equivalent_fulfillment <= 1.0)),
    unresolved_ingredients INTEGER NOT NULL DEFAULT 0 CHECK (unresolved_ingredients >= 0),
    questions_period       INTEGER NOT NULL DEFAULT 0 CHECK (questions_period >= 0),
    gap_share              REAL NOT NULL DEFAULT 0.0 CHECK (gap_share >= 0.0 AND gap_share <= 1.0),
    computed_at            TEXT NOT NULL,
    PRIMARY KEY (household_id, cycle_id)
) STRICT;

CREATE TABLE implicit_signals (
    signal_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id    TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    kind            TEXT NOT NULL,
    source          TEXT NOT NULL CHECK (source IN ('body', 'mcp')),
    anchor_kind     TEXT NOT NULL DEFAULT 'general',
    anchor_id       TEXT,
    sku_id          INTEGER REFERENCES sku(sku_id),
    recipe_id       TEXT,
    cycle_anchor_on TEXT,
    detail_json     TEXT,
    created_at      TEXT NOT NULL
) STRICT;

CREATE INDEX ix_implicit_signals_lookup
    ON implicit_signals (household_id, source, kind, created_at);
CREATE INDEX ix_implicit_signals_sku
    ON implicit_signals (household_id, sku_id, created_at) WHERE sku_id IS NOT NULL;

CREATE TABLE learned_lessons (
    household_id        TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    lesson_id           TEXT NOT NULL CHECK (length(lesson_id) BETWEEN 1 AND 64),
    kind                TEXT NOT NULL CHECK (kind IN (
                            'human_managed', 'weekly_cap', 'slow_staple', 'substitution', 'soft_exclude'
                        )),
    target_table        TEXT NOT NULL,
    target_key          TEXT NOT NULL,
    summary_reason_code TEXT,
    summary_params_json TEXT,
    summary_text        TEXT NOT NULL,
    evidence_json       TEXT NOT NULL,
    prior_state_json    TEXT NOT NULL,
    created_at          TEXT NOT NULL,
    shown_in_summary_at TEXT,
    undone_at           TEXT,
    PRIMARY KEY (household_id, lesson_id)
) STRICT;

CREATE INDEX ix_learned_lessons_recent
    ON learned_lessons (household_id, created_at DESC);

CREATE TABLE learning_posteriors (
    household_id       TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    sku_id             INTEGER NOT NULL REFERENCES sku(sku_id) ON DELETE CASCADE,
    cycle_id           TEXT,
    alpha              REAL NOT NULL CHECK (alpha > 0.0),
    beta               REAL NOT NULL CHECK (beta > 0.0),
    refusal_count      INTEGER NOT NULL DEFAULT 0 CHECK (refusal_count >= 0),
    qty_cap_milli      INTEGER CHECK (qty_cap_milli IS NULL OR qty_cap_milli > 0),
    swap_target_sku_id INTEGER REFERENCES sku(sku_id),
    swap_count         INTEGER NOT NULL DEFAULT 0 CHECK (swap_count >= 0),
    last_event_on      TEXT,
    as_of_utc          TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    PRIMARY KEY (household_id, sku_id)
) STRICT;

-- ============================================================================
-- Inbox, Questions, Messages & Feedback (4 tables)
-- ============================================================================

CREATE TABLE inbox_items (
    household_id  TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    item_id       TEXT NOT NULL CHECK (length(item_id) BETWEEN 1 AND 128),
    fingerprint   TEXT NOT NULL,
    level         TEXT NOT NULL CHECK (level IN ('info', 'warning', 'error')),
    kind          TEXT NOT NULL,
    notify_tag    TEXT NOT NULL CHECK (
                      substr(notify_tag, 1, 9) = 'skafferi-'
                      AND length(notify_tag) BETWEEN 10 AND 73
                      AND substr(notify_tag, 10) NOT GLOB '*[^a-z0-9-]*'
                  ),
    error_code    TEXT,
    first_seen_at TEXT NOT NULL,
    claimed_at    TEXT,
    notified_at   TEXT,
    ignored_at    TEXT,
    opened_at     TEXT,
    resolved_at   TEXT,
    thread_id     TEXT CHECK (
                      thread_id IS NULL
                      OR (
                          length(thread_id) BETWEEN 1 AND 128
                          AND thread_id NOT GLOB '*[^A-Za-z0-9_.:-]*'
                          AND instr(thread_id, '..') = 0
                      )
                  ),
    PRIMARY KEY (household_id, item_id)
) STRICT;

CREATE INDEX ix_inbox_items_open
    ON inbox_items (household_id, level, first_seen_at)
    WHERE resolved_at IS NULL AND ignored_at IS NULL;
CREATE INDEX ix_inbox_items_error_dedup
    ON inbox_items (household_id, error_code, notified_at DESC)
    WHERE error_code IS NOT NULL;

CREATE TABLE questions (
    question_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id         TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    subject              TEXT,
    question_reason_code TEXT,
    question_params_json TEXT,
    question_text        TEXT NOT NULL,
    options_json         TEXT,
    form_json            TEXT,
    expected_value_minor INTEGER NOT NULL DEFAULT 0 CHECK (expected_value_minor >= 0),
    currency             TEXT NOT NULL CHECK (length(currency) = 3 AND currency NOT GLOB '*[^A-Z]*'),
    status               TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'answered', 'expired', 'withdrawn')),
    answer               TEXT,
    answered_by          TEXT,
    answered_at          TEXT,
    asked_via            TEXT,
    asked_at             TEXT,
    expires_at           TEXT,
    created_at           TEXT NOT NULL
) STRICT;

CREATE INDEX ix_questions_open
    ON questions (household_id, status, expected_value_minor DESC);
CREATE INDEX ix_questions_asked
    ON questions (household_id, asked_at);

CREATE TABLE messages (
    message_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    role         TEXT NOT NULL CHECK (role IN ('user', 'agent')),
    content      TEXT NOT NULL,
    channel      TEXT NOT NULL CHECK (channel IN ('mcp', 'cli', 'notification', 't3', 'assist', 'ui')),
    author       TEXT,
    action_id    INTEGER REFERENCES action_log(action_id) ON DELETE SET NULL,
    created_at   TEXT NOT NULL
) STRICT;

CREATE INDEX ix_messages_thread ON messages (household_id, created_at);

CREATE TABLE feedback (
    feedback_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id TEXT NOT NULL REFERENCES household(household_id) ON DELETE CASCADE,
    channel      TEXT NOT NULL,
    author       TEXT,
    anchor_kind  TEXT NOT NULL DEFAULT 'general',
    anchor_id    TEXT,
    choice       TEXT,
    words        TEXT,
    status       TEXT NOT NULL,
    outcome      TEXT,
    became_json  TEXT,
    action_id    INTEGER REFERENCES action_log(action_id) ON DELETE SET NULL,
    reading      TEXT,
    missing      TEXT,
    gap_class    TEXT,
    fixed_in     TEXT,
    note         TEXT,
    told_at      TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT
) STRICT;

CREATE INDEX ix_feedback_status ON feedback (household_id, status, created_at);

COMMIT;
