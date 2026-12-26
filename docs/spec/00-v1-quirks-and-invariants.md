# skafferi v2 Spec 00: v1 Quirk & Regression Invariant Audit

Implementation-ready audit of v1 (the private predecessor, named `oida`) safety invariants, battle-tested Oda API quirks, deterministic engine invariants, `F1`–`F21` regression traceability, and known v1 gaps to eliminate in v2. All source citations are relative to the v1 repository root (`v1:...`).

Owning v2 spec map used in this document:

* **`01`**: Domain Model, Identity, Schema & Config (`identity`, SQLite schema, `$OIDA_HOME`, `config.toml`, v1-to-v2 migration, limits/kill switch).
* **`02`**: Consumption, Inventory, Presence & Meals (`consumption`, `inventory`, `presence`, `meals`, freshness, cookbook data).
* **`03`**: Composer, Cart Sync, Learning & Replay (`composer`, guarded `apply_cart`, `cart_sync`, `cart_baseline`, `learning`, `replay`, budget, sold-out repair).
* **`04`**: Providers, Transport, Services & MCP (`oida.transport`, `oida-oda`, `oida-kassal`, `oida-fixture`, `CalendarSource`, `Notifier`, hardened MCP, CLI, `oida.cards`).

---

## 1. Non-Negotiable Safety Invariants

Every invariant below was established in v1 to prevent real monetary loss, broken household trust, allergen exposure, or silent data corruption. All of them are mandatory in v2.

### 1.1 Structural Checkout Ban
* **v1 evidence:** `v1:src/oida/oda/client.py`, `v1:src/oida/agents/tools.py` (`_sync_cart_locked`, `_amend_order_locked`, `reserve_slot`).
* **Invariant:** No provider client, service, or MCP tool may check out, submit payment, or confirm an order amendment.
  * `OdaClient` exposes zero checkout or payment methods.
  * `sync_cart` leaves the basket in Oda for a human to press *Bestill*.
  * `select_slot` reserves a delivery window without paying (reservations lapse after ~1 hour).
  * `amend_order` puts new lines into the cart for a human to press *Legg til i eksisterende bestilling* before cut-off.
* **v2 reinforcement (`04`):** `oida.transport` hard-blocks checkout/payment/order-submit URL patterns via `forbidden_paths` at the HTTP layer, independent of provider code.

### 1.2 `cart_baseline` & Human-Edit Primacy
* **v1 evidence:** `v1:src/oida/engines/cart_edits.py`, `v1:src/oida/engines/compose.py`, `v1:src/oida/agents/tools.py` (`_sync_cart_locked`), `v1:src/oida/cart_ops.py` (`take_back`, `amend_baseline`, `set_quantity`).
* **Invariant:** What a person did to their cart always wins over any model or engine output.
  * **Baseline ownership:** `cart_baseline` stores strictly what the agent last asked Oda to hold (replaced wholesale on each sync, never merged across syncs). `cart_edits.standing()` returns the baseline only while the delivery has not yet been ordered (`not _ordered(db, week_of)`). Once ordered, the cart belongs to the next cycle and nothing in it is attributed to the agent.
  * **Mass-empty guard (`CYCLE_ENDED_SHARE = 0.9`):** If 90% or more of baseline lines disappear simultaneously between snapshots, `cart_edits.detect()` treats it as a cart-level event (checkout, *tøm handlekurven*, or a failed/anonymous read), records **zero** individual removals, and **retains** `cart_baseline` until a harvested order confirms checkout. Discarding the baseline on an empty read lost an entire week of human edits after a login failure.
  * **Last-word-wins retraction (`_retract`):** Within a cycle, a stored edit survives only while the live cart still agrees with `human_quantity` (within `QUANTITY_EPSILON = 0.01`). If a person changes `4 -> 1 -> 4`, the `quantity=1` edit is retracted so the next sync does not revert their cart back to `1`.
  * **Composer ordering:** `cart_edits.apply()` runs **last** in `compose()` (after budget trimming). Human removals drop the line; human quantities are copied verbatim and marked `locked = True`. Nothing downstream may reintroduce a removed line.
  * **Live-cart diff at sync time:** `_sync_cart_locked` reads the live Oda cart immediately before writing. Any line whose live quantity differs from `standing` (including edits not yet seen by a background poll) is added to `theirs` and omitted from all writes and from the new `cart_baseline`.
  * **Strict post-write persistence order:** After Oda writes succeed, v1 persists strictly in the order `set_baseline` -> `store_cart` -> `acknowledge`. Storing the snapshot before updating the baseline causes `detect()` to misclassify the agent's new additions as human edits.
  * **Approved suggestions vs human edits:** Applying a household-approved budget suggestion (`apply_suggestion`) or automatic sold-out stand-in (`stand_ins.fix`) moves `cart_baseline` via `amend_baseline()` (only if a baseline already exists) so it is not misclassified as a human rejection or dislike.
  * **Safe rollback (`take_back`):** Clears `cart_baseline` *before* writing to Oda (preventing a concurrent refresh from recording rollbacks as human removals) and restores only products whose live quantity still equals the agent's last `sync_cart` write from the action trace ledger (`agent_writes`), never touching human additions, desk requests, or approved suggestions.

### 1.3 `sync_cart` Own-Additions-Only & Placed-Order Guard
* **v1 evidence:** `v1:src/oida/agents/tools.py` (`_sync_cart_locked`), `v1:src/oida/oda/harvest.py` (`sync_new`).
* **Invariant:**
  * `sync_cart` may withdraw (`quantity -> 0`) **only** products present in `standing(db)` that are no longer in the current proposal. Unproposed lines already in the live cart are left untouched and reported as `already_in_cart_but_not_proposed`.
  * Stale Oda recipes are removed via `remove_recipe_from_cart` **only** if every line in that recipe group is still at the exact quantity in `standing` and not in `theirs`. Any recipe added or modified by a human stays.
  * Before any cart sync, `Harvester.sync_new(pages=1)` fetches the newest page of Oda orders. Because Oda empties the cart at checkout, skipping this check causes a post-checkout sync to refill an empty cart with a full duplicate basket for an already-paid delivery. If an order exists in the delivery window (`delivery.placed_order`), `sync_cart` refuses to write.

### 1.4 Slot Reservation & Unattended-Delivery Primacy
* **v1 evidence:** `v1:src/oida/agents/tools.py` (`reserve_slot`), `v1:src/oida/oda/prefetch.py` (`refresh_delivery`).
* **Invariant:**
  * `reserve_slot` never replaces a delivery slot that Oda marks `is_selected = 1` when its `slot_id` differs from the agent's computed choice. It only asserts or re-asserts when no slot is held or the held slot matches the agent's choice.
  * `cart_info.is_unattended_delivery` read from Oda's slot picker is stored as `Provenance.STATED` (not `OBSERVED`), because it is an explicit switch the household toggled in Oda's UI. Defaulting it to `False` and sending `isUnattendedDelivery: false` on `select_slot` would silently turn off an account-level preference.

### 1.5 Never Guess a Delivery Address
* **v1 evidence:** `v1:src/oida/oda/client.py` (`select_slot`, `primary_address_id`), `v1:src/oida/oda/prefetch.py`.
* **Invariant:** `select_slot` requires an explicit `address_id` with no default. The address ID is learned exclusively from `/api/v1/slot-picker/slots/` (`delivery_addresses[]`), filtering out entries where `is_delivery_available is False` and preferring `is_primary == True` before falling back to the first deliverable entry.

### 1.6 `agent_limits` Isolation & Spending-Ceiling Enforcement
* **v1 evidence:** `v1:src/oida/agents/tools.py` (`_enforce_ceiling`, `_amend_order_locked`), `v1:src/oida/cart_ops.py` (`check_limits`, `set_quantity`, `apply_suggestion`), `v1:src/oida/stand_ins.py` (`fix`), `v1:src/oida/mcp_server.py`.
* **Invariant:**
  * Kill switch (`enabled`), `max_cart_amount`, and rate/spend ceilings live strictly below the agent. No MCP scope or model-callable tool may write `agent_limits` (or v2 `$OIDA_HOME/config.toml`).
  * Every cart-mutating path checks the kill switch and rejects non-finite quantities or totals (`math.isfinite`).
  * Whenever `max_cart_amount` is configured and a mutation increases spend, the guard must read the **live** cart (never a stale snapshot), price every active line, and **fail closed** if any line's price is unknown (`price is None` or `not all_priced`).
  * **v1 gap to close in v2 (`03`):** `_sync_cart_locked` (`v1:src/oida/agents/tools.py:2739`) checked `row["total_amount"]` (the proposal total, excluding human lines in the cart), whereas `cart_ops.set_quantity`, `apply_suggestion`, `stand_ins.fix`, and `_amend_order_locked` checked the full live projected cart total. v2 routes all mutations through one guarded `apply_cart` boundary that validates the full fresh projected final cart (human lines + agent lines + delivery fee).

### 1.7 Deterministic Purity & No `date.today()` in Engines
* **v1 evidence:** `v1:src/oida/engines/` (all 24 modules), `v1:src/oida/engines/replay.py`.
* **Invariant:** No LLM calls and no ambient wall-clock reads (`date.today()`, `datetime.now()`) in deterministic domain logic. Explicit `on` / `now` clock parameters are required so baskets, burn rates, pantry decay, and replays are byte-reproducible.
* **v1 leaks audited (must be eliminated in v2):** Default fallbacks to `date.today()` or `datetime.now(UTC)` still exist in `v1:src/oida/engines/pantry.py:197`, `stocktake.py:151,270`, `staples.py:617`, `delivery.py:162`, `sold_out.py:50,212`, `household/profile.py:233`, `oda/harvest.py:119,170,179,250,517`, and `oda/prefetch.py:250,330`.

### 1.8 Atomic Dinner Protection & Hard Allergen Dominance
* **v1 evidence:** `v1:src/oida/engines/compose.py` (`_apply_rules`, `_trim_to_budget`), `v1:src/oida/household/rules.py`, `v1:src/oida/agents/tools.py` (`_plan_dinners`), `v1:src/oida/stand_ins.py`, `v1:src/oida/engines/signals.py`.
* **Invariant:**
  * Planned dinner lines are `locked = True` so budget trimming never strips ingredients from a planned meal to save money (dropping an ingredient ruins the meal instead of saving budget).
  * **Hard exclusions override `locked = True`.** Allergen/hard rules (`household_rules` + `rules_from_member_diets`) execute *after* layer merging, *after* substitutions, and *after* pantry restocks so neither a brand preference nor an empty cupboard can smuggle an allergen into the basket. A blocked locked ingredient emits an explicit warning that the dinner must be swapped.
  * `_plan_dinners` refuses any recipe containing a hard-excluded ingredient before writing `dinner_plan` (unless `person_chose=True`, in which case composer still drops the forbidden line).
  * Both automatic sold-out repairs (`stand_ins.fix`, `catalogue_stand_in`) and auto-learned substitutions (`signals.file_learned_lesson`) verify candidates against hard exclusion rules before applying.
  * `household_rules.ALLERGEN_GROUPS` folds Norwegian/Latin diacritics, expands allergen families to derivatives, enforces word boundaries on short ambiguous stems (`ost` vs `frokost`, `egg` vs `pålegg`, `smør` vs `peanøttsmør`), ignores false compounds (`muskatnøtt`, `kokosnøtt`), and applies explicit `-fri` / `uten X` / plant-milk exemptions first. `unmatched_rules` surfaces rules matching zero catalogue items so typos never create silent safety holes.
  * Household-chosen dinners (`chosen_by = 'household'`) and household-skipped evenings (`status = 'skipped'`) are never overwritten by the automated planner (`_plan_dinners`, `clear_planned`, `freshness.arrange`).

### 1.9 Preflight, Credential & Test Isolation
* **v1 evidence:** `v1:tests/conftest.py`, `v1:src/oida/preflight.py`, `v1:src/oida/oda/client.py` (`configured`).
* **Invariant:**
  * Autouse test fixtures unconditionally neutralize OS keyring access (`credentials.get_secret`), `.env` files, `OIDA_*` environment variables (F15), and process-wide session caches (`_SESSIONS`). Tests needing credentials pass them explicitly.
  * `OdaClient.configured` gates public catalogue endpoints so unconfigured installs and tests never silently hit `oda.com` anonymously.
  * `preflight` flags cookie-only Oda auth (no stored email/password) as `fail` because expired cookies cause silent cart-sync failure; checks the latest run's failure status for `credit`/`key` errors (F11); and never triggers live network probes on HTTP/UI page loads.

### 1.10 Concurrency, MCP Hardening & Guarded Self-Learning
* **v1 evidence:** `v1:src/oida/agents/loop.py` (`turn`), `v1:src/oida/mcp_server.py`, `v1:src/oida/engines/signals.py`, `v1:src/oida/oda/dinner_pages.py`.
* **Invariant:**
  * **Per-household serialization:** `loop.turn()` combines an in-process `asyncio.Lock` with an advisory POSIX `fcntl.flock` file lock (`.turn-<id>.lock`, reentrant via `ContextVar`) across MCP, scheduler, and CLI processes.
  * **MCP hardening:** Fresh per-call `ToolContext`, `asyncio.shield` on mutating tool calls, optional `idempotency_key`, `proposal_id` freshness binding on `sync_cart`, `MAX_HTTP_BODY_BYTES = 64 KiB`, `MAX_HTTP_SESSIONS = 64`, DNS rebinding protection, token resource validation, alphabetically sorted scope allowlists, and zero cart/Oda/dinner tools in the `retro` scope.
  * **Guarded self-learning (`signals.py`):** Auto-filed lessons are strictly restricted to precision-improving mechanisms (`human_managed`, `weekly_cap`, `slow_staple`, `substitution`, `soft_exclude`); spend-increasing floors (`keep_on_hand`, `weekly_minimum`) and hard allergy rules are forbidden. Evidence must be either `>=2` unused `source='body'` delivery signals from distinct non-NULL weeks matching the target, or `1` unused non-model explicit `feedback_id` anchored to the line. Auto-substitutions cannot override `reason='user'` rows, violate hard rules, or raise price by `>15%`. Auto `soft_exclude` patterns cannot match `>25%` of the catalogue (`MAX_SOFT_EXCLUDE_SHARE = 0.25`). Every lesson stores `prior_state_json` for one-call deterministic undo.
  * **Dinner-page human primacy (`dinner_pages.py`):** Mirrors `cart_baseline` with states `ours`/`theirs`/`gone`. Before updating or deleting any Oda dinner page, reads live title, normalised description, and product map; any human edit flips state to `theirs`, freezes the page from further writes/deletes, and extracts human-added text lines into `recipes.household_version`. No writes occur until live capability probes (`oda_checks`) have passed.

---

## 2. Battle-Tested Oda API Quirks & Edge Cases

All paths, headers, payloads, and failure behaviors below were verified against Oda's live REST API in `v1:src/oida/oda/`.

### 2.1 Transport, Auth, Cookies & CSRF
* **Base URL & defaults:** `https://oda.com`, `timeout = 45.0s`, `follow_redirects = True`, `Accept: application/json`, default `Referer: https://oda.com/no/`. (v1 sent a Chrome 120 UA; v2 `oida.transport` replaces this with an honest User-Agent and hard rate limits/request budgets, verified against Oda before release.)
* **Django session login (`v1:src/oida/oda/client.py:129-156`):**
  1. `GET /no/user/login/` to populate the `csrftoken` cookie.
  2. `POST /api/v1/user/login/` with JSON `{"username": email, "password": password}` and headers `X-CSRFToken`, `Referer: https://oda.com/no/user/login/`, `Content-Type: application/json`.
  3. Success requires `status_code < 400` **and** a non-empty `sessionid` cookie.
* **Non-GET CSRF header:** Every `POST`, `PUT`, and `DELETE` requires `X-CSRFToken: <csrftoken>`.
* **Session probe (`verify_session`):** `/api/v1/user/` does **not** exist (returns 404). Cheapest reliable auth check is `GET /api/v1/orders/` (returns 401 `{"errors": ["Login required"]}` anonymously, 200 when authenticated).
* **In-memory session reuse:** `_SESSIONS[(base_url, email)]` caches `sessionid` and `csrftoken` in process memory (never written to disk) so short-lived client instances do not burn 3 requests (401 + GET login + POST login) on every refresh or turn. Transparent single re-login on 401/403 (`_retried` flag prevents loops).
* **CRITICAL Quirk — Anonymous HTTP 200 on Cart & Product Lists (`client.py:188-210`):**
  * `/api/v1/cart/*` and `/api/v1/product-lists/*` return **HTTP 200 with empty payloads** to unauthenticated callers instead of 401! An anonymous cart read is indistinguishable from an emptied cart, and an anonymous cart write succeeds against a throwaway session silently.
  * **Required rule:** Always call `ensure_session()` *before* sending any request to `/api/v1/cart*`, `/api/v1/product-lists*`, or non-GET `/api/v1/orders/*`.
* **CRITICAL Quirk — Anonymous Catalogue Responses (`client.py:115-127`):**
  * `/api/v1/products/{id}/`, `/api/v1/search/*`, and `/api/v1/recipes/{id}/` answer anonymously. Unconfigured installs must check `configured` before issuing requests so tests/offline runs never contact Oda.
* **Empty-body and list-body JSON responses (`client.py:234-237`):** Some endpoints return empty bodies (`{}`) or top-level JSON arrays (wrapped as `{"results": parsed}`).

### 2.2 Cart Reads, Relative-Delta Writes & Grouping Quirks
* **Recipe-grouped read (`GET /api/v1/cart/?group_by=recipes`):**
  * Omitting `group_by=recipes` returns items grouped by shop category, stripping all recipe attribution.
  * **Dual-location flattening (`cart_lines`):** Lines appear in both top-level `items[]` (loose) and `groups[].items[]` (grouped). A single `product_id` bought both loose and under a recipe appears **twice**; total quantity must be summed across all occurrences.
  * **Group-type discrimination (`group_recipe_id`, `group_list_id`, `group_dinner`):**
    * Oda recipe group: `group_type == "recipes"` with truthy `id` (or explicit `recipe_id`).
    * *Dine middager* list group: `group_type == "categories"` with truthy `id` (and no `recipe_id`).
    * Shop category group: has no `id` (e.g. `"Kylling og kjøtt"`). Must NEVER be treated as a dinner title.
* **CRITICAL Quirk — Cart Writes Take Relative Deltas (`POST /api/v1/cart/items/?group_by=recipes`):**
  * `quantity` is a **delta**, NOT an absolute target. Posting `quantity: 0` is a silent no-op; posting `quantity: 1` against existing `1` results in `2`.
  * Batch absolute writes (`set_cart_quantities`) must read the live cart once, sum current quantities per `product_id`, and send only non-zero deltas `{"items": [{"product_id": pid, "quantity": target - current}]}` in one request (avoiding 2N round trips).
  * Single-line desk writes (`cart_ops.set_quantity`) can compute delta from the snapshot to save one round trip when no ceiling is active, inspect the returned cart, and issue a single corrective delta if the snapshot was stale. When a spending ceiling is active and `target > 0`, reading the live cart first is mandatory.
* **CRITICAL Quirk — Write Responses Ignore `group_by=recipes`:**
  * Oda's response to a loose write groups lines by shop category regardless of `?group_by=recipes`, omitting recipe and list IDs. Detecting stuck grouped lines after a write requires a fresh `GET /api/v1/cart/?group_by=recipes`.
* **CRITICAL Quirk — Loose Writes Do Not Always Move Grouped Dinner Lines:**
  * Decreasing or removing a product held inside a recipe group or dinner-list group via the loose endpoint can silently leave the grouped line intact.
  * Callers (`_sync_cart_locked`, `cart_ops.set_quantity`, `cart_ops.take_back`) must re-read the grouped cart, find `grouped_excess` (by `recipe_id`) and `listed_excess` (by `list_id`), and send negative deltas with `from_recipe_id` + `from_recipe_portions` or `from_list_id`.
* **Grouped Write Payloads:**
  * Oda recipe line: `{"product_id": pid, "quantity": delta, "from_recipe_id": recipe_id, "from_recipe_portions": portions}`. Products shared by two planned dinners clear `recipe_id = None` and `own_dinner_date = None` so they go in loose rather than being misattributed to one meal.
  * Whole recipe removal: `POST /api/v1/cart/items/?group_by=recipes` with `{"items": [{"recipe_id": recipe_id, "quantity": -1, "delete": True}]}`. Always verify removal on the subsequent cart read because Oda occasionally leaves the recipe behind.
  * Dinner-list line: `{"product_id": pid, "quantity": delta, "from_list_id": list_id}` (snake_case without camel header, whereas Oda's web client sends `fromListId`).
* **Other cart endpoints:** `POST /api/v1/cart/clear/` (never used by normal sync), `GET /api/v1/cart/recommendations/`.

### 2.3 Products, Availability, Search & Recipes
* **Product endpoint (`GET /api/v1/products/{product_id}/`):**
  * **CRITICAL Quirk — Discontinued Products Accepted Silently by Cart API:** Oda's cart write endpoint accepts `not_for_sale` / unavailable products without error. Availability must be checked explicitly via `bool((product.get("availability") or {}).get("is_available"))`.
  * **No Per-Slot Availability:** `availability` is flat (`is_available`, `code`, `description`, `description_short`) with no delivery-date dimension; it reflects availability *now* only.
  * **Frozen detection:** Any entry in `client_classifiers[]` with `name.casefold() == "frysevare"`.
  * **Alternatives:** `alternative_products[]` on the product detail payload.
  * **Category/Need selection (`v1:src/oida/engines/needs.py`):** Products belong to multiple trees including merchandising categories (*Økologisk hos Oda*, *Mathall*, *Trening*). Primary leaf need is selected by `max` over `(household_root_frequency_in_orders, len(parents), -position)`. Products with no category get `need_id = 0` so they are not repeatedly re-queried.
* **Dual Search Endpoints (`v1:src/oida/oda/client.py:265-302`, `v1:src/oida/cart_ops.py:296-318`):**
  * `GET /api/v1/search/mixed/?q={q}&type=product&size={limit}` (products live under `items[i]["attributes"]` where `type == "product"`): fuzzy/typo-tolerant, used by Oda's own web search, but returns empty for certain short phrases.
  * `GET /api/v1/search/?q={q}&page=1` (`products[]`): legacy endpoint that finds short phrases missed by `/search/mixed/`, but fails on typos/variants.
  * Both are queried concurrently via `asyncio.gather(..., return_exceptions=True)`, merged with `/search/mixed/` first and deduplicated by `id`. If a multi-word phrase yields zero relevant hits, `cart_ops.search` searches individual words `>=4` chars longest-first and re-ranks by matched-word count.
* **Recipes (`GET /api/v1/recipes/{id}/`, `GET /api/v1/search/mixed/?q={q}&type=recipe&size={limit}`):**
  * Search hits place `id` on the outer `item["id"]` and fields in `item["attributes"]`.
  * **Duration quirk:** No `cooking_time` or `total_time` field exists. Parse `cooking_duration_iso8601` (`P0DT00H25M00S`).
  * **URL quirk:** `front_url` / `absolute_url` is relative in search hits and absolute in detail responses.
  * **Ingredient scaling quirks (`v1:src/oida/engines/dinners.py`):**
    * `portion_quantity == 0` occurs when Oda cannot convert recipe units into the product's sale unit (e.g. 60 g from a 190 ml bottle). For non-basic ingredients, fall back to `1.0` pack instead of `0`.
    * `portion_quantity >= 1.0` whole units per portion is frequently an Oda data artifact (e.g. 1 bottle of condiment per portion). Capped by `max(UNSEEN_CEILING=2.0, historical_max_bought_in_one_order)` across substitution-equivalent products (`compose._cap_to_what_they_buy`).
    * Whole-unit rounding: `max(1, math.ceil(round(needed - 0.1, 6)))` (`_WHOLE_UNIT_SLACK = 0.1`), avoiding both buying an extra pack for `2.05` and Python's banker's rounding pitfall (`round(needed + 0.4)` rounded `2.1 -> 2` but `3.1 -> 4`).
  * **Method/display amounts (`recipe_method`):** `instructions` is `{"instructions": [{ordering, text}], "tips": [text]}`; `ingredients_display_list` holds amounts for `default_num_portions` linked to orderable ingredients via `id == ingredient.item_id`.
  * **Discontinued recipes (404):** Backfill stores an empty `ingredients` list so deleted Oda recipes are never fetched again.

### 2.4 *Dine middager* Dinner-Page API & Lifecycle
* **v1 evidence:** `v1:src/oida/oda/client.py:708-865`, `v1:src/oida/oda/dinner_check.py`, `v1:src/oida/oda/dinner_pages.py`.
* **Endpoints & CamelCase contract:**
  * All product-list endpoints require `X-Requested-Case: camel` and use camelCase JSON request/response payloads:
    * `GET /api/v1/product-lists/?filter=dinner_lists` (paginated via `next` URL; guard against pagination loops with a `seen` URL set).
    * `GET /api/v1/product-lists/{list_id}/` (returns 404 when human deleted it).
    * `POST /api/v1/product-lists/` with `{"title", "description", "isDinnerList": True, "legacyOperations": [{"productId": pid, "quantity": qty}]}`.
    * `POST /api/v1/product-lists/{list_id}/` with `{"title", "description"}`.
    * `POST /api/v1/product-lists/{list_id}/products/` with a top-level JSON array `[{"productId": pid, "quantity": qty, "delete"?: True}]`.
    * `DELETE /api/v1/product-lists/{list_id}/`.
    * `POST /api/v1/product-lists/{list_id}/image/` (multipart field `image`, max `1_000_000` bytes; image fetches restricted to `https://images.oda.com/`).
  * App deep-link URL: `https://oda.com/no/recipes/your-dinners/{list_id}/`.
* **Quantity-edit safety quirk:** Because additive-vs-absolute semantics on `/products/` are unverified, changing a product's quantity sends a delete operation (`delete: True`) followed by an add operation with the new quantity.
* **Text comparison & length limits:** Oda forms may convert `\n` to `\r\n` and alter trailing whitespace; compare using `normal()` (`replace("\r\n", "\n").strip()`). Description capped at `8000` chars (drops `TIPS` section first if over limit).
* **Live capability gates (`dinner_check.py`):** Must pass a live round-trip smoke test (create with product, create text-only, read back, verify listed, update text, swap product, test cart grouping with a non-cart product, delete both) recording `dinner_lists` and `dinner_cart_groups` gates before production writes.
* **Page lifecycle (`dinner_pages.py`):** Own dinners publish bought products (never cupboard items, so Oda's *Kjøp middag* button does not rebuy pantry staples); Oda recipes publish text-only pages (preserving recipe-grouped cart writes for `recipe_habits`). Untouched `ours` pages persist for `KEEP_DAYS_AFTER = 2` days past their evening before cleanup.

### 2.5 Delivery Slots, Deadlines & Timezone Quirks
* **v1 evidence:** `v1:src/oida/oda/client.py:924-1013`, `v1:src/oida/oda/prefetch.py:396-512`, `v1:src/oida/engines/delivery.py`.
* **Slot list (`GET /api/v1/slot-picker/slots/`):** Returns `delivery_slots[]`, `delivery_addresses[]`, `cart_info`, `currency`, `unattended_available`.
  * Availability flags: open iff `not is_full` and `not is_unavailable` and `cutoff_time > now_utc`.
  * **Slot-owned deadlines:** One delivery day has multiple cut-offs (e.g., morning slots close 20:00 local / 18:00Z; afternoon slots close 23:59 local / 21:59Z). Deadlines belong to the slot, not the weekday.
  * **CRITICAL UTC-vs-Local Quirk:** Slot timestamps (`open_datetime`, `close_datetime`, `cutoff_time`) arrive in UTC (`...Z`). Passing raw UTC timestamps to a model caused it to tell the household "innen kl 18" for a 20:00 Oslo deadline. Store UTC in SQLite, always convert to household `ZoneInfo(timezone)` (`local_stamp`) for prompts/users.
  * **Display-string slot prices:** Slot `price` arrives as Norwegian display strings (`"kr 9"`, `"Gratis"`), parsed via `(\d+(?:[.,]\d+)?)` with `,` -> `.`, defaulting to `0.0`.
* **Slot selection (`POST /api/v1/slot-picker/info/`):**
  * `GET` returns 405; `OPTIONS` returns `Allow: POST`.
  * Sends **camelCase** JSON *without* `X-Requested-Case`: `{"deliverySlotId": slot_id, "deliveryAddressId": address_id, "isUnattendedDelivery": unattended, "inModal": True}` (`inModal: True` mirrors Oda's app request).

### 2.6 Order History Pagination, Norwegian Dates, Net Lines & Post-Checkout Removal
* **v1 evidence:** `v1:src/oida/oda/harvest.py`, `v1:src/oida/oda/client.py:244-262,866-923`, `v1:src/oida/engines/delivery.py:302-359`, `v1:src/oida/agents/tools.py:2097-2315`.
* **Pagination (`GET /api/v1/orders/`):** Walks `has_more` + `get_more_url` (capped at `max_pages = 50`). Orders are nested in month groups `results[].orders[]` with label `results[].name` (`_month_group`). Detail endpoint: `GET /api/v1/orders/{order_number}/` (politeness delay `0.35s` during full sync).
* **Norwegian delivery-date parsing (`harvest.parse_delivery`):**
  * Receipts use abbreviated weekday (`"fre 11. september, 08:24"`); unshipped order confirmations use spelled-out weekday (`"fredag 18. september 13:00 - 18:00"`).
  * Unshipped orders put `"i dag, 13:00 - 18:00"` in summary `delivery.delivery_time`, hiding the calendar date inside detail `info[]` where `key == "delivery-time"`. Both sources must be inspected.
  * Oda omits the year from current-year month-group labels (`"September"` vs `"Desember 2025"`). Year is extracted from `_month_group` or `fallback_year`, and rolled back by 1 year if `(parsed - today).days > 14` (`FUTURE_TOLERANCE_DAYS`).
* **In-flight order refetch & single-absorption guard:**
  * Because households can edit placed orders until cut-off, orders are re-fetched until `SETTLED_AFTER_DAYS = 3` days after `delivered_on` (or while `delivered_on IS NULL`).
  * `pantry.absorb_delivery()` runs **only** the first time an order is stored (`number not in already_stored`), in both `sync()` and `sync_new()`, so re-fetching an in-flight order never double-restocks the cupboard.
* **CRITICAL Quirk — Negative Removal Lines in Placed Orders (`harvest._store`, `removed_lines`):**
  * Taking a product off a placed order does not edit the original item line; Oda appends a second line with negative `quantity` (e.g. `-1`, labelled *Fjernet*) and negative `gross_amount`.
  * `harvest._store` sums `quantity` and `gross_amount` per `product_id` across all `items.item_groups[].items[]`, storing only rows with net `quantity > 0` in `order_items`, while `removed_lines()` extracts negative rows separately for reconciliation (`taken_off_order`).
* **Post-checkout item removal (`client.py:868-923`, `tools.py:2108-2314`):**
  * Eligibility check: `GET /api/v1/orders/{number}/items_eligible_for_removal/`.
  * Removal write: `POST /api/v1/orders/{number}/remove-items/` with headers `X-Requested-Case: camel` and `Referer: https://oda.com/no/account/orders/remove-items/{number}/`, body `{"productIdsAndQuantities": {"<product_id>": <int_qty>}}`.
  * Strict validation: `order_number` matches `^[A-Za-z0-9_-]{1,64}$`; `product_id` is a positive `int` (non-bool); `quantity` is a positive finite whole integer.
  * Respects line flags `eligible_for_removal` and `entire_quantity_removal_only` (partial removal forbidden when set -> returned in `remove_in_app` for human action).
  * **CRITICAL Order Cut-Off Quirk (`delivery.order_cutoff`):** Must be parsed from the order's own detail (`options.can_remove_from_order` + regex `kl\.?\s*(\d{1,2})[:.](\d{2})` with `"i dag"` / `"i morgen"` / Norwegian weekday relative to `fetched_at`), **never** from the slot picker! Once a slot closes, the slot picker advances to the next open slot (e.g. afternoon 23:59), falsely keeping a closed morning order amendable for hours. Unparseable cut-offs fail closed (`None`).
  * `amend_order` takes reductions out of the live cart first before calling `remove_from_order`, caps reductions at `dinner_drop = max(0, baseline - wanted)` so human post-order additions are preserved, and saves `progress_baseline` + `agent_removed` in a `finally` block so a mid-batch failure cannot double-remove on retry.

### 2.7 Prefetch & Two-Pass Basket Build Quirks
* **v1 evidence:** `v1:src/oida/oda/prefetch.py`, `v1:src/oida/basket.py`, `v1:src/oida/oda/harvest.py:455-625`.
* **Prioritized catalogue refresh budget:** Live cart lines (`CART_AVAILABILITY_TTL_HOURS = 2h`) -> current proposal lines + upcoming dinner ingredients/alternatives -> top `burn_rates` staples up to `MAX_CATALOGUE_PRODUCTS = 140` (`AVAILABILITY_TTL_HOURS = 12h`) -> `NEED_BACKFILL = 40` products with `need_id IS NULL`. Recipe backfill capped at `RECIPE_BACKFILL = 40` per pass (upcoming planned dinners with missing steps prioritized first).
* **Every price recorded + deterministic same-day tie-break:** `refresh_catalogue` records `source = 'catalogue'` prices for *all* checked products (not just unpriced ones, preventing 90-to-1400-day stale receipt prices from skewing budget trims). `compose.latest_prices()` breaks same-day ties deterministically so `source = 'order'` (actual paid receipt price) beats `source = 'catalogue'`.
* **Network blip tolerance:** Failed `client.product(id)` lookups leave stored `available` unchanged (never guess unavailable on a transient error). `refresh_all` isolates every task, never raises, and records `refresh_log` with timezone-safe `freshness()` age calculation.
* **Single two-pass build path (`basket.build`):** Offline compose -> catalogue refresh for only the ~90 proposed lines -> re-compose if `checked > 0`. Shared by CLI and agent so both produce identical baskets.

---

## 3. Engine & Domain Invariants

### 3.1 Composer Pass Order (`v1:src/oida/engines/compose.py`)
The 14-stage order in `compose()` encodes hard-won precedence invariants:

1. **Snapshot context:** Load `policies`, `lessons` (strictly `before=week_of`, so a week's own draft cannot skew its rebuild), `burn`, and `stock` projected through `week_of + coverage_days - 1`.
2. **Generate layers independently:** `dinner_lines` + `staple_lines`. **Critical invariant:** Staple line budget (`basket_lines * 1.15`) is **never** reduced by the number of dinner lines; subtracting dinner count dropped 32 high-rate staples while sitting under budget.
3. **`_merge`:** Deduplicate by `product_id`. Dinner wins `layer`/`locked`; `quantity = max(existing, line)` (non-additive because staples already model baseline weekly usage).
4. **`substitutions.apply` + conditional re-`_merge`:** Applied after merge so a swapped product inherits merged quantity; re-merged because two lines can collide onto the same target SKU. Stated `user` swaps beat learned `learn.swaps()` (`confidence = 0.7`). Chains follow at most `MAX_CHAIN = 4` hops with a `seen` cycle guard and carry `min(confidence)`. **F3 invariant:** If target is sold out and original is available, keep the original with a note.
5. **`_apply_lessons` (F19):** Runs *before* stated policies/floors and skips `own_dinner_date` lines so explicit household statements and own dinners always override statistical refusal lessons.
6. **`_apply_dinner_needs`:** Reduces unlocked `SOURCE_WEEKLY` staples (excluding counted `min_units` groups) when a dinner already buys the same `Kind` (`kinds.same`). Compares in mass/volume when all pack sizes are known, else units.
7. **`_apply_weekly_cap`:** After substitutions (so caps apply to the real SKU) and before pantry (so stock is weighed against the capped need).
8. **`_apply_pantry`:** Applies decayed stock levels, overrides dinners only on `weekly_cap` items with non-empty stock, locks/pins confirmed or dinner-depleted empties, and never auto-restocks `empty_by_time` items.
9. **`_apply_keep_on_hand`:** Runs last among quantity-sizing passes so stock floors have final sizing authority (before rules, budget trim, and human cart edits).
10. **`_apply_availability`:** Runs *after* pantry and `keep_on_hand` (both can add lines), dropping `available = 0` from all layers and flagging locked dinner lines loudly.
11. **`_apply_rules`:** Runs after all additions/substitutions; hard exclusions override `locked = True`, soft rules scale `score`.
12. **`_apply_household_cart`:** Drops SKUs already present in the household's own live cart lines so they are not double-counted against the budget, and sums `household_kr`.
13. **Pricing & `_trim_to_budget`:** Drops lowest-score unlocked priced lines until `proposal.total <= max(0, min(plan.ceiling, plan.target - household_kr))`. Never touches locked lines. Warns if `priced_share < 0.8`.
14. **`cart_edits.apply`:** Runs strictly last so nothing can resurrect a human-removed line or alter a human-set quantity.

### 3.2 Policy Precedence, Groups & Floors (`policy.py`, `staples.py`, `compose.py`)
* **Four policy kinds:** `human_managed`, `slow_staple`, `weekly_cap`, `keep_on_hand`.
* **Specificity tie-break (`PolicySet._match`):** `min` by `(product_id is None, group_key is None, policy_id)`: exact `product_id` beats `concept_pattern`, grouped beats ungrouped. Overlapping policies accumulate safely without order-dependent ambiguity.
* **`human_managed` semantics:** Distinct from an exclusion rule. Drops the product from staple ranking (before `limit` cutoff so it does not shrink basket size), skips it in dinners while letting the dinner proceed, and blocks pantry restock (`hand_bought_ids`). Spreads via `by_need` to other SKUs sharing the same Oda `need_id` (e.g. one hand-bought salt covers other salts). Optional `bulk_threshold` is evaluated against **rounded-up whole units** (`dinners.whole_units`), and is ignored in `hand_bought_ids` where no quantity exists.
* **`slow_staple` delegation guard:** Removed from staple ranking **only if** its concept is tracked in `pantry` (`tracked_concepts`). Otherwise it stays in ranking so it is never silently orphaned. Overrides the 6-order burn rate in `pantry.burn_by_concept` with `1.0 / weeks_per_unit`.
* **`weekly_cap` & counted groups (`min_units_per_week`, `member_min_units`):**
  * Group members are ranked jointly as `group:<key>` in `staples.compute_burn_rates`.
  * A group with `min_units_per_week` is forced into candidates even if unranked, planned at its lower bound (`min_units`), and allocated via `staples.allocate` (`member_min_units` first, remainder proportional to recent main-shop shares via largest remainder; unbought unnamed members receive 0).
  * When over `max_units_per_week`: counted groups (any member with `min_units_per_week` or `member_min_units`) trim excess off weakest unlocked lines down to `member_min_units`; alternative groups keep one winner ranked by `(in prefer_product_id, pack_size, quantity, score)`.
  * `policy.weekly_minimum` attaches to an existing `weekly_cap` group rather than creating a competing need.
* **`keep_on_hand` stock floors:**
  * Single floor: `buy = ceil(keep + rate * weeks_to_next - max(have, 0) - FLOOR_SLACK=0.25)`. If `buy <= 0`, removes any ranker-proposed line; if `buy > 0`, sets quantity, `locked = True`, `score = inf`.
  * Grouped floor (`_top_up_group`): Pools consumption across all group members over recent main shops and replays pool stock over `GROUP_POOL_WEEKS = 8` (using reported pantry levels when confidence `> CONFIDENCE_DELIVERED`). Allocates `buy` via `_spread`: **one unit to each recently bought kind first (heaviest first) before two to any**, remainder by proportional weight (largest remainder).
* **Cross-variant stock coverage (`staples.stock_covers`):** Pack-size variants of the same concept or group share a depleted g/ml pool; if remaining stock covers `order_cadence_days`, the staple is skipped.

### 3.3 Equivalence (`concepts`, `needs`, `kinds`) & Spoken Matching (`cart_ops`)
* **`concepts.normalise`:** Strips pack sizes, multipacks, count ranges, seasonal origin countries, and punctuation, while **preserving brand and organic markers** (merging organic and conventional would destroy the organic policy signal).
* **`kinds.same` (F8 & shelf-mate bug):** Oda's leaf category (`need_id`) is often a shelf, not a product equivalence (*Sushi* contains salmon, rice vinegar, and soy sauce; *Druer, kiwi og steinfrukt* holds grapes and mango). Two SKUs are the same `Kind` iff:
  * Both have `need_id` and `one.need_id == other.need_id` **and** their stemmed non-descriptive generic words (excluding `DESCRIPTIVE` stopwords and brand tokens, folding `mjølk`/`melk`) share an equal word or compound prefix/suffix (`len >= 4`); OR
  * Neither/one lacks `need_id` and their word sets are strictly equal.
  * Used everywhere equivalence can buy or suppress an item (`stand_in`, `pantry` kind-suppression, `_apply_dinner_needs`, `sold_out.dinners_missing_main`, `menu._kept`, `reconcile.review` swaps).
* **Spoken cart resolution (`cart_ops`):** `as_said` strips brand words invented by a model that the person did not speak; `usual_in_need` picks the household's habitual SKU within the same need/group when generic words are spoken; `AmbiguousError` returns candidates to the model whenever `len(matches) > 1` or score `< DECISIVE_SCORE = 1.5` instead of guessing.

### 3.4 Pantry Decay, Cupboard Learning & Stocktake (`pantry.py`, `stocktake.py`)
* **Non-double-counting decay:** `used = max(burn * home_weeks, dinner_factor * dinner_use) + per_week * home_weeks`. Taking `max` (not sum) prevents double-counting baseline habits and planned dinners.
* **Home-days clock (`presence.Clock`):** Decay, burn spans, and due-scores count `home_days` (`calendar_days - away_days`). `away` pauses the clock; `covered` (shopped elsewhere) skips dinners while keeping the cupboard clock running.
* **Decay safety bounds:** No decay below `MIN_OBSERVATIONS_FOR_DECAY = 2` purchases. Staleness horizon dynamically scales with burn rate: `clamp(STALE_AFTER_DAYS=42, (units / burn) * 7 * 1.5, MAX_STALE_AFTER_DAYS=180)`. `EMPTY_BELOW = 0.35`.
* **Forecast vs fact asymmetry:** `confirmed_empty` and dinner-depleted empties are pinned into the basket with distinct Norwegian explanations; `empty_by_time` (calendar decay alone) is **never** auto-bought and is instead surfaced in `stocktake.due_by_time`.
* **Cupboard `at_home` & `in_the_cupboard`:** Oda recipe lines are marked `at_home` if `is_basic` OR (`quantity <= CUPBOARD_SHARE=1/3` and not in `PERISHABLE_DEPARTMENTS` and not already tracked in `pantry`). `in_the_cupboard` returns True if tracked in `pantry` or purchased within `KNOWN_FOR_DAYS = 365` (including any SKU with the same `need_id`).
* **Online pantry learning:** `note_level` compares reported vs predicted stock, updating `dinner_factor` (clamped `[0.25, 4.0]`) when dinners dominated or `per_week` (floored at `-time_part / weeks`) otherwise, at `LEARNING_RATE = 0.5`. Coarse reports (`har_nok` >= 1.0, `mye` >= 2.0) only correct under-predictions.
* **Stocktake bounds (`stocktake.py`):** Excludes `PERISHABLE_CATEGORIES`, hard/soft excluded items, `human_managed` items, recently confirmed items, items with `< 3` purchases, items with `median_gap <= order_cadence_days`, and items outside `DUE_AT_LEAST (0.5) <= overdue <= ABANDONED_AFTER_GAPS (2.5)`. Capped at `MAX_SESSION = 15`.

### 3.5 Dinners, Presence, Absence, Menu & Freshness
* **Delivery-week anchoring:** `Household.delivery_week_of` anchors weeks to `order_weekday`, never ISO Monday (anchoring to ISO Monday split weekly plans across two deliveries).
* **Dinner count & `recipe_habits`:** `Week.needed = max(0, min(dinners_per_week - skipped, open_needed_days) - len(planned) - len(in_cart))`. `recipe_habits` auto-skips Oda-recipe concepts with smoothed buy share `(bought + 1) / (asked + 2) <= 0.2` (requires `>=3` recipes with 0 bought) unless `stated` or `swapped_away`.
* **Calendar geometry & persistence (`presence.py`):** HA all-day events have exclusive `ends_at`. Non-away all-day markers return `prep_minutes_left = None` (never `0`, which forced fast-food-only plans). `store_event` guards upsert on `excluded.classification IS NOT NULL` so re-syncs never overwrite `affects_dinner = 1` with `0`. Stated slots (`source = 'stated'`) are never overwritten by calendar sync.
* **Absence & one-off events (`absence.py`):** A delivery is `is_skipped` iff all 7 days have `presence_slots` and none needs dinner. One-off `event` slots (parties/visits) stamp overlapping orders `is_main_shop = 0` (`mark_special_orders`), excluding them from burn rates, headroom, and reconciliation.
* **Freshness ordering (`freshness.py`):** `GOOD_FOR = {"Fisk og sjømat": 2, "Kylling og kjøtt": 3, "Plantebasert": 5}` evenings after delivery (delivery evening = 0). Frozen mains (`frozen = 1`) have no freshness limit and trigger `to_thaw` notes. `arrange()` swaps only movable planner dinners (never `chosen_by`, custom `portions`, or `weekday_dinners` preferred dishes), placing fish earliest.
* **Post-order menu settlement (`menu.py`):** Runs only after a main shop is ordered (`what_was_ordered` ignores small top-ups). Keeps a planned dinner if its Oda recipe is on the order, its main ingredient is covered by `kinds.covering`, or `>=50%` of its bought lines are covered; marks absent dinners `dropped` (reversible until cut-off) and slots unscheduled Oda recipes from the order into dropped/empty evenings.

### 3.6 Budget Headroom, Human-Line Dominance & Budget Watch
* **Headroom (`budget.py`):** `ceiling = max(0, target - headroom)`. Headroom uses stated value if set; otherwise median of last 4 reconciled `egne_kr` capped at `MAX_HEADROOM_SHARE = 0.35` of target; otherwise `DEFAULT_HEADROOM_SHARE = 0.10`.
* **Human-line dominance (`compose._trim_to_budget`):** `ceiling = max(0, min(plan.ceiling, plan.target - household_kr))`. Human additions consume headroom first and then trim unlocked agent staples while preserving locked dinners. **F16 invariant:** When `household_kr >= target`, explanations state that household lines filled the budget and remaining agent items are locked dinner lines (never "mot grensen på 0 kr").
* **Budget watcher (`budget_watch.py`):** Monitors live snapshot only after a basket is written (`dry_run = 0`) and before the delivery is ordered. `BAND = ±10%` (`trim` above `target * 1.10`, `add` below `ceiling * 0.90`). State-transition debounced via `cart_suggestions` (must return to `ok` before re-alerting). Never proposes cutting human-added, human-quantity-edited, locked, or recipe lines; never proposes `add` when shortfall `<= their_cuts` (human removals).

### 3.7 Refusal Learning (F19), Unreviewed Settlement (F20), Re-Bootstrapping (F21), Protein Swaps (F8) & `edit_dinner` (F18)
* **Refusal persistence (`engines/learn.py`, F19):** Recomputed cleanly before every `compose()` from the last `HISTORY_BASKETS = 26` written baskets before `week_of`, keeping up to `RECENT_PROPOSALS = 6` most recent proposals per product. `PATTERN = 2`. Beta posterior `keep = (kept + 2.0) / (kept + refused + 2.5)` (prior mean `0.8`).
  * Staple probability multiplier: `min(1.0, keep / 0.8)` once `refused >= 2`.
  * Non-own dinner ingredient: omitted when `refused >= 2` and `keep < 0.5`.
  * Quantity cap: `max(fewer + bought)` once `len(fewer) >= 2`.
  * Learned swap: applied at `confidence = 0.7` once swapped to the same target `>= 2` times (subordinate to stated swaps).
  * `learned_from()` reports newly crossed lessons to the household once.
* **Unreviewed-delivery learning (`reconcile.settle`, F20):** Scheduled job deterministically settles every delivery into `reconciliations`, `implicit_signals`, and `retro_scorecards` without waiting for any LLM run, keeping `confidence_floor` (`RAMP_DELIVERIES = 3` at `>= 0.80`), measured headroom, and repeat counts continuously up to date.
* **Protein-swap classification & yardstick invariant (`reconcile.review`, F8):** Matches missing and extra lines first by policy group/concept, then by `kinds.same` so brand/cut swaps (e.g. one salmon product for another) classify as `swapped` (hit) rather than `removed` + `blind_spot`. **Metric invariant:** Changing reconcile's equivalence classifier shifts precision and accelerates confidence-ramp warm-up without improving the basket; outcome definitions must stay frozen across identity/classifier comparisons.
* **Continuous re-bootstrapping (`bootstrap.py`, `runtime._remeasure`, F21):** Runs daily without LLM, updating `main_shop_threshold` (1D Otsu over 250 orders requiring `MIN_ORDERS_FOR_THRESHOLD = 12`, `MIN_SEPARATION = 1.8`, `MIN_CLUSTER_SHARE = 0.15`), `order_weekday`, `order_cadence_days`, `preferred_delivery_hour` (low median over last 52 deliveries, `>=4` required), `slot_deadline_time`, `budget_target`, `organic_share`, and `burn_rates`. Strict `Provenance` monotonicity (`DEFAULT=0 < INFERRED=1 < OBSERVED=2 < STATED=3`) ensures stated settings are never overwritten.
* **`edit_dinner` identity verification (`tools._resolve_ingredient`, F18):** When `product_id` is passed alongside descriptive words, `product_id` takes precedence (because human labels like "pastaen" or "kyllingen" frequently share no tokens with the SKU name). When only words are passed, matching is strictly restricted to that dinner's own ingredients (returning candidates on ambiguity and refusing unknown additions until looked up via `search_products`).

---

## 4. Complete F1–F21 Traceability Matrix

Source: v1 review notes. Every finding `F1` through `F21` is explicitly mapped below.

| ID | Anonymised Failure Mode | v1 Fix / Status | v2 Architectural Prevention | Owning v2 Spec |
|---|---|---|---|---|
| **F1** | Model provider credit exhaustion broke scheduled weekly planning and calendar classification; deadline morning risked shipping a cart with zero dinners. | Owner top-up; mitigated by F5 (`_plan_owed`) + `cart_without_brain` staples fallback. | Decouple external MCP brain billing from deterministic body; add replay-tested deterministic dinner fallback (`meals`) when no brain plans before deadline. | `02`, `04` |
| **F2** | Failed runs pushed raw English SDK/provider errors repeatedly without actionable instructions. | Fixed (`v1:src/oida/failures.py` classifier + once-per-week push dedup per failure kind). | Structured typed error taxonomy rendered through locale packs (`oida.locale.*`) with per-cause notification deduplication in `Notifier`. | `04` |
| **F3** | Preferred substitution target was sold out while original dinner SKU was available; swap dropped ingredient and caused an edit/rebuild loop to turn cap. | Fixed (`substitutions.apply` keeps available original when target is sold out). | Declarative substitution resolver checks target availability before swapping and preserves available original with typed `Reason`. | `03` |
| **F4** | Run failed after `build_cart` before calling `sync_cart`, leaving Oda cart empty and forcing manual shopping. | Fixed (`loop._finish_cart`, later replaced by T3 + `cart_without_brain`). | Single guarded `apply_cart` boundary + deterministic deadline-day cart sync fallback whenever a scheduled external brain fails to sync. | `03`, `04` |
| **F5** | Failed weekly plan was never retried; deadline job synced without dinners. | Fixed (`Runtime._plan_owed` keyed on failed run, not missing dinners alone). | Scheduler tracks owed plans explicitly by failed run (leaving intentionally cleared evenings untouched) and triggers retry or deterministic fallback before cut-off. | `02`, `04` |
| **F6** | In-body Anthropic SDK loop cached only the static prefix, missing a moving tail breakpoint and burning ~4x input tokens. | Fixed in retired in-body loop (`_cache_tail`); retired when LLM moved to external MCP clients. | **N/A (v1-only):** v2 has no in-process LLM loop or Anthropic SDK. MCP tool schemas remain deterministically sorted to preserve external client prompt caches. | N/A (`04` schema sort) |
| **F7** | Autonomous discovery scout ran weekly and paid LLM cost to reread an already-answered wish. | Fixed (`Runtime._wished_since_scout` gated on new facts/feedback). | **N/A (v1-only):** Autonomous LLM discovery scout is retired in v2 headless core; optional external brain triggers gate on unread household input. | N/A (`04` trigger gating) |
| **F8** | Protein swap (salmon product A removed, salmon product B bought) misclassified as removal + blind spot; changing classifier shifted precision & ramp yardstick. | Fixed (`reconcile.review` pairs swaps via `kinds.same`). | Conservative `identity.item` equivalence + frozen outcome definitions during identity changes; report exact SKU recall, equivalent fulfillment, unwanted spend, and unresolved ingredients separately. | `01`, `03` |
| **F9** | Reconcile saw only the latest delivery, treating multi-week dinner/staple refusals as isolated one-offs and filing unenforceable `facts`. | Fixed (`reconcile.recurring` 8-week lookback + routing to enforceable policies). | Time-decayed incremental `learning` posteriors + structured retro evidence bundle exposing multi-week counts and permitting only enforceable policy/substitution mutations. | `03` |
| **F10** | Deadline summary LLM hallucinated "safely within budget" when the cart was well over budget. | Fixed (removed total calculation from model prompt). | All totals, variances, and budget verdicts are computed deterministically by `composer`/`cart_sync` and rendered via structured JSON / `oida.cards`. | `03`, `04` |
| **F11** | Preflight reported model API key "ok" while every run failed on exhausted credit or rejected key. | Fixed (`preflight._model_account` checks latest run's failure kind). | CLI/service health check inspects store auth validity, recent job outcomes, ceiling config, and calendar/notifier health without live network spam. | `04` |
| **F12** | Recurring weekly household statements ("every week") were stored as unenforced `facts`; legacy facts stayed unenforced even after `weekly_minimum` was added. | Partially fixed in tree (`weekly_minimum` tool added; old facts required manual restatement). | First-class recurring floor/cap policies in `inventory`, strict statement-routing rules, and v1-to-v2 importer audit report surfacing legacy unenforced `facts`. | `01`, `02` |
| **F13** | Dinner ingredients already on hand from recent packs (hard cheese, mayo, ginger, herbs, nuts) were the single largest false-positive kroner class. | Open / filed in v1 (only non-perishable `<=1/3` pack covered by `CUPBOARD_SHARE`). | Unified `inventory` residual-pack depletion over typed `Quantity` (mass/volume/count) and `storage` (`chilled`/`ambient`/`frozen`) so opened/recent semi-durable packs suppress redundant dinner buys. | `02`, `03` |
| **F14** | High-frequency staples bought ~5 of 6 weeks naturally miss ~1 week in 6; one 75% week snapped the confidence ramp straight back to cold. | Dropped in v1 (accepted variance). | Continuous-time renewal/hazard `consumption` model + time-decayed smoothed precision gating in `learning` to avoid single-week whiplash. | `02`, `03` |
| **F15** | Test suite read developer's `~/.oida/.env`, repo `.env`, `OIDA_*` env vars, and OS keyring, causing failures and risking live Oda access. | Fixed (`v1:tests/conftest.py` autouse isolation fixtures). | Explicit `$OIDA_HOME` injection with zero ambient env/keyring reads in core libraries + mandatory autouse isolation fixture in v2 test harness from Phase 2. | `01`, `04` |
| **F16** | When household's own lines filled the entire budget, over-budget UI displayed "mot grensen på 0 kr". | Fixed (explains household lines filled budget and remaining agent items are locked dinners). | Typed `Reason` code distinguishing household-exhausted budget from normal trim ceiling, rendered cleanly by locale packs. | `01`, `03` |
| **F17** | Glassbox UI classified 13 mutating tools as reads due to a duplicate hand-maintained tool map. | Fixed (fallback to architecture map). | **N/A (v1-only):** Glassbox and SPA are dropped in headless v2.0; a single declarative tool registry owns `mutating` flags and scope allowlists. | N/A (`04` single registry) |
| **F18** | `edit_dinner` accepted a conflicting product name with a `product_id`, letting `product_id` silently win. | Intentionally unchanged in v1 (generic user words do not overlap SKU names; loop root cause was F3). | Keep `sku_id` precedence for generic references, always echo resolved canonical SKU name + pack size in tool output, and attach a warning if caller's text names a different known brand/SKU. | `02`, `04` |
| **F19** | Refused lines were forgotten next week unless the model manually filed a rule (up to 28 repeat refusals in replay). | Fixed (`v1:src/oida/engines/learn.py` Beta posterior over 26 baskets, `PATTERN=2`, quantity caps, learned swaps). | Incremental time-decayed `learning` posteriors suppressing repeat refusals, capping over-proposed quantities, and learning swap priors without double-counting. | `03` |
| **F20** | Deliveries with no LLM review never wrote `reconciliations`, stalling confidence ramp, headroom measurement, and repeat counts. | Fixed (`reconcile.settle` runs deterministically in scheduled job before any LLM run). | Deterministic post-delivery settlement pipeline runs automatically upon order settlement in `learning`/`cart_sync`, completely decoupled from MCP/LLM availability. | `03` |
| **F21** | Household profile (`bootstrap`) and burn rates were measured only once at CLI install and stayed frozen. | Fixed (`Runtime._remeasure` in `job_daily`, never overwriting `STATED` provenance). | Continuous deterministic re-estimation of cadence, spend, delivery window, and burn parameters on settled deliveries with strict provenance protection. | `01`, `02` |

---

## 5. Known v1 Gaps, Unenforced Classes & Debt to Eliminate in v2

1. **Unclosed F13 (semi-durable dinner ingredients):** `v1:src/oida/engines/dinners.py` excludes entire Oda departments (`PERISHABLE_DEPARTMENTS`) from `CUPBOARD_SHARE`, leaving chilled semi-durables (hard cheeses, condiments, root ginger, herbs) and dry nuts/spices with no residual-pack carryover model. v2 `inventory` + `storage` + typed `Quantity` must close this class.
2. **Unclosed F12 (unenforced `facts` drift):** Free-form `facts` rows are context-only and never enforced. v2 must route actionable statements strictly to typed policies/rules, log unrepresentable asks as explicit gaps (`cannot_do_yet`), and audit legacy `facts` during v1-to-v2 DB import.
3. **Silent `product_id` vs text mismatch (F18):** Keep `sku_id` precedence but always echo resolved canonical product metadata and warn on explicit brand/name conflict.
4. **`sync_cart` ceiling loophole (`v1:src/oida/agents/tools.py:2739`):** `_sync_cart_locked` validated `proposal.total_amount` (agent lines only) instead of `live_cart_total + net_delta`. v2's unified `apply_cart` boundary must enforce `max_cart_amount` against the full fresh projected final cart (human lines + agent lines + delivery fee) and fail closed on any unpriced item.
5. **Mass/volume unit conflation (`v1:src/oida/engines/concepts.py:69`):** `_TO_GRAMS` maps `g`/`kg` and `ml`/`dl`/`l` into one untyped float, risking invalid cross-dimension arithmetic in `stock_covers` and `_apply_dinner_needs`. v2 `identity.Quantity(dimension, amount, sale_unit)` makes mixing dimensions impossible.
6. **Rigid weekly/Friday cadence assumptions:** `delivery_week_of`, `next_order_date`, `placed_order(..., days=7)`, `DEFAULT_WINDOW = 6` main shops, and `recent_low = min(last 3)` break on irregular 4-to-12-day gaps and multi-source shopping (top-ups + physical-store receipts). Replaced in v2 by continuous-time renewal/hazard `consumption` over home-days and trimmed/median quantity estimators.
7. **Temporal leakage in v1 replay (`v1:src/oida/engines/replay.py`):**
   * `WORLD["products"]` peeks at future orders (`delivered_on >= :delivery`) to set historical `available = 1`.
   * `WORLD["price_history"]` peeks at the first future price after `:delivery` for previously unbought items.
   * `household_rules`, `product_policy`, and `substitutions` lack effective-dating (`valid_from`/`valid_to`), so later deactivations leak backward.
   * `household` stated values (budget, headroom, portions) are read as of today rather than as of `:cutoff`.
   * v2 `replay` (`03`) must enforce zero future peeking and effective-dated state.
8. **Ambient wall-clock fallbacks in engines:** Remove all `date.today()` / `datetime.now()` fallbacks from deterministic modules (`pantry`, `stocktake`, `staples`, `delivery`, `sold_out`, `profile`, `harvest`, `prefetch`).
9. **Name-only allergen matching:** v1 relies solely on Norwegian regex expansion over product names (`household/rules.py`). v2 adds structured EU-14 `sku_allergen` metadata (`oida-kassal`) with **novelty x unknown = ask** for households with hard allergen rules.
10. **Float currency arithmetic:** v1 stores and sums NOK prices as Python `float`. v2 uses integer minor units (`amount_minor INTEGER`) + ISO currency throughout.
11. **Oda-specific strings and imports inside core engines:** v1 hardcodes Norwegian Oda department names in `sold_out.py`, `dinners.py`, `stocktake.py`, and `freshness.py`, and imports `oda.harvest` / `agents.forms` directly inside `engines/`. v2 isolates all Oda strings and APIs inside `packages/oida-oda` behind `Dept` mapping and structural protocols enforced by `import-linter`.
12. **Unbudgeted polling & spoofed User-Agent:** v1 polls on fixed intervals with a hardcoded Chrome UA and no persistent request budget. v2 `oida.transport` enforces an honest UA, hard rate-limit ceilings, persistent request budgets, and cycle-gated polling.
13. **Brittle Oda payload dependencies:** `order_cutoff_from_detail` regex over Norwegian status strings, `inModal: True` on slot selection, `edit_dinner_list_products` delete+add workaround, and `remove_recipe_from_cart` occasional silent non-removal must remain isolated in `packages/oida-oda`, fail closed on parse/shape changes, and be covered by contract tests against anonymized fixtures.
