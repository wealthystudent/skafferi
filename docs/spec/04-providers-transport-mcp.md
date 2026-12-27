# skafferi v2 Spec 04: Providers, Transport, Services, MCP & CLI

Implementation-ready specification of `skafferi.providers` structural capability protocols, `skafferi.transport`, the three concrete workspace providers (`skafferi-oda`, `skafferi-kassal` + physical receipt ingestion, `skafferi-fixture`), the unified domain service layer and pinned `apply_cart` seam contract, the hardened MCP server (`skafferi.mcp`), the scheduler job set (`skafferi.runtime`), and the local administration CLI (`skafferi.cli`).

Companion specs:

* `00-v1-quirks-and-invariants.md` (`00 §n.n`): read-only v1 quirk and F1–F21 invariant audit.
* `01-architecture-and-workspace.md` (`01 §n.n`): workspace layout, `import-linter` contracts, AST gate, `$SKAFFERI_HOME`, `config.toml`, secrets, runtime, sentinel, `skafferi.cards`, `CalendarSource`, `Notifier`, headless deep links.
* `02-identity-and-schema.md` (`02 §n.n`): `skafferi.identity` domain types, unified purchases, `001_initial.sql`, §3.3 canonical table/column index, `v1_import`.
* `03-consumption-composer-replay.md` (`03 §n.n`): deterministic domain engines (`presence`, `consumption`, `inventory`, `meals`, `composer`, `cart_sync`, `learning`, `replay`) owning the single normative `apply_cart` seam (`03 §7.1`) referenced in §4.2 below.

All citations to v1 use repository-relative `v1:...` paths.

---

## 0. Scope, Conventions & Cross-Spec Alignment

### 0.1 Spec Numbering

`00-v1-quirks-and-invariants.md` used an earlier 4-way split. The canonical five-document map is:

| Spec | Canonical Scope | Translates old Spec 00 owning labels |
|---|---|---|
| `00` | v1 Quirk & Regression Invariant Audit (F1–F21). Read-only input. | — |
| `01` | Architecture, Workspace, `import-linter`, `$SKAFFERI_HOME`, Config, Secrets, Runtime, Sentinel, `skafferi.cards`, `CalendarSource`, `Notifier`, Deep Links. | Spec 00 `"01"` (config, limits, `$SKAFFERI_HOME`, test isolation) + deep links |
| `02` | `skafferi.identity` Types, EU-14 Allergens, Unified Purchases, `001_initial.sql`, §3.3 Table/Column Index, v1 Importer. | Spec 00 `"01"` (identity, schema, migration) |
| `03` | Deterministic Engines & Replay (`presence`, `consumption`, `inventory`, `meals`, `composer`, `cart_sync`, `learning`, `replay`). | Spec 00 `"02"` + `"03"` |
| `04` (this) | `skafferi.providers`, `skafferi.transport`, `skafferi-oda`, `skafferi-kassal` + Receipts, `skafferi-fixture`, `skafferi.services`, `apply_cart` Seam, `skafferi.mcp`, `skafferi.runtime` Jobs, `skafferi.cli`. | Spec 00 `"04"` |

No renumbering of Spec 00 is required; Spec 00 remains a read-only audit artifact and this table is the authoritative cross-reference.

### 0.2 Normative Conventions & Cross-Spec Schema Alignment

* **Normative words:** **MUST**, **MUST NOT**, **SHOULD** are normative.
* **Python 3.12+ & annotations (`01 §0.3`):** No `from __future__ import annotations`; runtime annotations drive MCP schema generation. All domain/protocol DTOs are `@dataclass(frozen=True, slots=True)`.
* **Verbatim Spec 02 §3.3 schema alignment:** Every table and column referenced here matches `02 §3.3` verbatim (`transport_budgets`, `poll_state`, `api_tokens`, `action_log`, `mcp_idempotency`, `store`, `sku`, `offer_observation`, `item`, `item_sku`, `sku_similarity_prior`, `sku_allergen`, `household`, `household_setting`, `household_rules`, `household_sku_allergen`, `household_trusted_sku`, `purchase_event`, `purchase_line`, `purchase_line_removal`, `purchase_recipe`, `recipes`, `dinner_plan`, `dinner_pages`, `cart_proposals`, `proposal_lines`, `cart_baseline`, `cart_write_ledger`, `human_cart_edits`, `order_amendments`, `reconciliations`, `retro_scorecards`, `implicit_signals`, `learned_lessons`, `inbox_items`, `questions`, `messages`, `feedback`, `instance_state`).
* **Resolved cross-spec alignments:**
  1. **`api_tokens.scope` CHECK includes `'mcp_read'`:** `02 §3.2` now includes `'mcp_read'` alongside `'mcp_default'`, `'mcp_full'`, `'mcp_chat'`, `'mcp_plan'`, `'mcp_retro'`. For `mode="ro"` HTTP reads, token `last_used_at` updates and live transport quota bookkeeping occur strictly in an isolated metadata path separate from household DB mutations (or read-only scopes serve cached data only).
  2. **`store_cart` persistence without v1 `cart_snapshot`:** `02 §3.6` deliberately dropped v1's ephemeral `cart_snapshot` table. In the post-write order `set_baseline -> store_cart -> acknowledge -> finalize_write_ledger` (`03 §7.2`), `store_cart` atomically updates `poll_state(household_id, 'cart:' || store_key)` (`detail_json` carrying the allowlisted post-write cart summary, `fetched_at`, and `cart_sha256`) and records observed live prices/availability in `offer_observation`.
* **Import & AST boundaries (`01 §2.3`, `§2.4`):**
  * `skafferi.providers` sits in the adapter layer (`store | providers | calendar | notify`) and imports only `skafferi.identity`, `skafferi.transport`, `skafferi.clock`, and stdlib.
  * Concrete providers (`skafferi_oda`, `skafferi_kassal`, `skafferi_fixture`) are independent of each other, never imported by `skafferi`, and import ONLY `skafferi.identity`, `skafferi.providers`, `skafferi.transport`, `skafferi.clock`, and stdlib (`providers-public-api-only`).
  * `httpx` is imported ONLY inside `skafferi.transport` (`transport-sole-http-client`).
  * `skafferi.config.write` and `tomlkit` are imported ONLY by `skafferi.cli` (`limits-writer-cli-only`).
  * AST rule R7 (`tools/check_determinism.py`) bans any function or method name matching `checkout`, `place_order`, `submit_order`, or `pay` across the entire workspace.

---

## 1. Provider Protocols & Registry (`skafferi.providers`)

Module layout under `packages/skafferi/src/skafferi/providers/`:

* `models.py` — provider-agnostic DTOs using `skafferi.identity` types.
* `protocols.py` — structural `@runtime_checkable` `typing.Protocol` interfaces and `StoreDescriptor` / `ProviderHandle`.
* `context.py` — `ProviderContext` and scoped `SecretAccessor`.
* `registry.py` — entry-point discovery and validation (`ENTRY_POINT_GROUP = "skafferi.providers"`, `PROVIDER_API_VERSION = 1`, `01 §1.5`).
* `errors.py` — typed provider exception hierarchy.

### 1.1 Capabilities, Host Validation & `StoreDescriptor`

```python
# packages/skafferi/src/skafferi/providers/protocols.py
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Literal, Protocol, runtime_checkable
from zoneinfo import ZoneInfo

from skafferi.clock import Clock
from skafferi.identity.allergens import AllergenLevel, AllergenSource, Eu14Allergen
from skafferi.identity.gtin import Gtin
from skafferi.identity.ids import StoreKey, StoreKind
from skafferi.identity.money import Money
from skafferi.identity.purchases import PurchaseKind, PurchaseStatus
from skafferi.identity.quantity import Dimension, Quantity
from skafferi.identity.taxonomy import CategoryMapper
from skafferi.transport.client import TransportClient


class ProviderCapability(StrEnum):
    CATALOG = "catalog"
    HISTORY = "history"
    CART = "cart"
    RECIPE_CART_GROUPS = "recipe_cart_groups"
    RECIPES = "recipes"
    DINNER_PAGES = "dinner_pages"
    SLOTS = "slots"
    POST_CHECKOUT_AMEND = "post_checkout_amend"   # strictly off generic automation
    ENRICHER = "enricher"


@dataclass(frozen=True, slots=True)
class StoreDescriptor:
    store_key: StoreKey
    kind: StoreKind
    display_name: str
    currency: str                                 # ISO-4217 uppercase (e.g. "NOK")
    country_code: str                             # ISO-3166-1 alpha-2 (e.g. "NO")
    locale: str                                   # e.g. "nb"
    capabilities: frozenset[ProviderCapability]
    image_hosts: frozenset[str]                   # exact lowercase HTTPS hostnames for skafferi.cards (01 §5.4)
    link_hosts: frozenset[str]                    # exact lowercase HTTPS hostnames for notifications (01 §8.1)
    cart_url: str | None                          # https:// link to store cart page (must be in link_hosts)
    allowed_mutations: tuple[tuple[str, str, str], ...] = ()  # reviewed (METHOD, origin, path_template) allowlist for non-GET
    forbidden_paths: tuple[str, ...]              # defense-in-depth denylist merged atop GLOBAL_FORBIDDEN_PATH_PATTERNS
    pack_units: Mapping[str, tuple[Dimension, int]] = field(default_factory=dict)
```

**Allowlist invariants on `image_hosts` and `link_hosts` (`01 §1.5`, `§5.4`, `§8.1`):**

1. Every hostname in `image_hosts` and `link_hosts` MUST be a normalized lowercase FQDN (`^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$`). Wildcards (`*`), IP literals, schemes, ports, and `localhost` are rejected at provider load time.
2. `skafferi.cards.render()` receives `image_hosts=handle.image_hosts` and renders an inline SVG placeholder for any image URL whose scheme is not `https` or whose `urlsplit(url).hostname` is not in `image_hosts`.
3. `services.notify_gate` accepts a provider-supplied push link ONLY when `[notify] provider_links = true`, the URL scheme is `https`, there is no userinfo or non-default port, and `hostname in handle.descriptor.link_hosts`.

### 1.2 Provider DTOs (`skafferi.providers.models`)

All monetary values use `Money` (exact integer minor units); all quantities use `int` milli-units (`*_milli`) or `Quantity`; all timestamps are aware UTC `datetime`; all product/recipe/order identifiers are opaque `str` refs (`02 §1.1`).

```python
# packages/skafferi/src/skafferi/providers/models.py
@dataclass(frozen=True, slots=True)
class ProviderAllergenClaim:
    eu14_code: Eu14Allergen
    level: AllergenLevel
    source: AllergenSource                        # AllergenSource.PROVIDER or AllergenSource.KASSAL


@dataclass(frozen=True, slots=True)
class ProviderProduct:
    ref: str                                      # opaque store SKU ref (stored in sku.ref)
    name: str
    brand: str | None
    gtin: Gtin | None                             # validated GS1 check digit; None if absent/invalid
    category_path: tuple[str, ...]                # store-native root -> leaf hierarchy
    classifiers: frozenset[str]                   # e.g. frozenset({"frysevare"})
    is_organic: bool
    quantity: Quantity | None                     # None if pack size unparseable
    unit_price: Money | None
    is_discounted: bool
    available: bool | None                        # None when source does not certify online availability
    generic_name: str | None
    image_url: str | None
    alternative_refs: tuple[str, ...] = ()
    allergens: tuple[ProviderAllergenClaim, ...] = ()
    observed_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ProviderCartLine:
    ref: str
    name: str
    quantity_milli: int                           # > 0
    unit_price: Money | None
    from_recipe_ref: str | None = None            # store recipe ref if inside a store recipe group
    from_list_ref: str | None = None              # store dinner-list ref if inside a list group


@dataclass(frozen=True, slots=True)
class ProviderCartGroup:
    group_kind: Literal["recipe", "dinner_list"]
    group_ref: str
    title: str
    portions: Decimal | None
    lines: tuple[ProviderCartLine, ...]


@dataclass(frozen=True, slots=True)
class ProviderCart:
    lines: tuple[ProviderCartLine, ...]           # flattened totals summed per ref across loose + groups
    groups: tuple[ProviderCartGroup, ...]         # only genuine recipe / dinner_list groups (never shop categories)
    delivery_fee: Money | None
    currency: str
    fetched_at: datetime


@dataclass(frozen=True, slots=True)
class CartLineTarget:
    ref: str
    target_quantity_milli: int                    # ABSOLUTE target >= 0 (0 = remove completely)
    from_recipe_ref: str | None = None
    from_recipe_portions: Decimal | None = None
    from_list_ref: str | None = None


@dataclass(frozen=True, slots=True)
class ProviderPurchaseLine:
    ref: str
    name_at_purchase: str
    quantity_milli: int                           # net > 0 after negative-line credit netting (02 §2.2)
    gross: Money                                  # net >= 0
    had_discount: bool
    from_recipe_ref: str | None = None
    product_hint: ProviderProduct | None = None   # optional metadata extracted from order/receipt line


@dataclass(frozen=True, slots=True)
class ProviderPurchaseRemoval:
    ref: str
    removed_quantity_milli: int                   # > 0
    removed_gross: Money


@dataclass(frozen=True, slots=True)
class ProviderPurchaseRecipe:
    recipe_ref: str
    title_at_purchase: str | None
    provider_name: str | None


@dataclass(frozen=True, slots=True)
class ProviderPurchaseSummary:
    external_ref: str
    kind_hint: PurchaseKind | None                # PurchaseKind.RECEIPT for receipt_source; None for cart_store
    status: PurchaseStatus
    occurred_on: date | None
    occurred_at: datetime | None
    total: Money
    location_ref: str = ""                        # "" for national online store; store/branch code for receipts


@dataclass(frozen=True, slots=True)
class ProviderPurchaseDetail:
    external_ref: str
    kind_hint: PurchaseKind | None
    status: PurchaseStatus
    ordered_at: datetime | None
    occurred_on: date | None
    occurred_at: datetime | None
    cutoff_at: datetime | None                    # parsed ONLY from order detail, anchored to fetched_at (00 §2.6)
    total: Money
    delivery_fee: Money
    lines: tuple[ProviderPurchaseLine, ...]       # strictly net > 0
    removals: tuple[ProviderPurchaseRemoval, ...] # extracted negative removal rows (02 §2.2)
    recipes: tuple[ProviderPurchaseRecipe, ...]
    fetched_at: datetime
    location_ref: str = ""


@dataclass(frozen=True, slots=True)
class ProviderRecipeIngredient:
    ref: str
    name: str
    portion_quantity_milli: int                   # > 0 (fallback 1000 for non-basic zero-conversion items, 00 §2.3)
    is_basic: bool
    display_amount: str | None = None
    group_label: str | None = None


@dataclass(frozen=True, slots=True)
class ProviderRecipeSummary:
    ref: str
    title: str
    url: str | None
    provider_name: str | None
    prep_minutes: int | None
    image_url: str | None


@dataclass(frozen=True, slots=True)
class ProviderRecipe:
    ref: str
    title: str
    url: str | None
    provider_name: str | None
    prep_minutes: int | None
    default_portions: Decimal | None
    difficulty: str | None
    lead: str | None
    ingredients: tuple[ProviderRecipeIngredient, ...]
    steps: tuple[str, ...]
    tips: tuple[str, ...]
    image_url: str | None
    discontinued: bool = False                    # True on HTTP 404 so backfill never re-fetches (00 §2.3)


@dataclass(frozen=True, slots=True)
class ProviderDeliveryAddress:
    address_ref: str                              # opaque ref; NEVER logged or exposed over MCP
    is_primary: bool
    is_delivery_available: bool


@dataclass(frozen=True, slots=True)
class ProviderSlot:
    slot_ref: str
    starts_at: datetime                           # aware UTC
    ends_at: datetime                             # aware UTC
    cutoff_at: datetime                           # aware UTC (slot-owned deadline, 00 §2.5)
    price: Money
    is_full: bool
    is_unavailable: bool
    is_cheapest: bool
    is_selected: bool
    route_group: str | None = None


@dataclass(frozen=True, slots=True)
class ProviderSlotPicker:
    slots: tuple[ProviderSlot, ...]
    addresses: tuple[ProviderDeliveryAddress, ...]
    unattended_available: bool
    is_unattended_selected: bool | None           # explicit store UI switch -> Provenance.STATED (00 §1.4)
    currency: str
    fetched_at: datetime


@dataclass(frozen=True, slots=True)
class ProviderSlotReservation:
    slot_ref: str
    address_ref: str
    unattended: bool
    reserved_at: datetime


@dataclass(frozen=True, slots=True)
class AmendableItem:
    ref: str
    quantity_ordered: int                         # whole sale units
    eligible_for_removal: bool
    entire_quantity_removal_only: bool


@dataclass(frozen=True, slots=True)
class AmendResult:
    external_ref: str
    removed: Mapping[str, int]                    # ref -> whole units removed via API
    manual_in_app: tuple[str, ...]                # refs blocked by ineligible or entire_quantity_removal_only
    errors: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class EnricherOffer:
    location_ref: str                             # e.g. "kassal:meny_no"
    price: Money
    is_discounted: bool
    observed_on: date


@dataclass(frozen=True, slots=True)
class EnricherProduct:
    gtin: Gtin
    name: str
    brand: str | None
    quantity: Quantity | None
    allergens: tuple[ProviderAllergenClaim, ...]  # source = AllergenSource.KASSAL
    offers: tuple[EnricherOffer, ...]
    observed_at: datetime


@dataclass(frozen=True, slots=True)
class ProviderDinnerPage:
    list_ref: str
    title: str
    description: str
    products: Mapping[str, int]                   # ref -> whole units
    url: str | None


@dataclass(frozen=True, slots=True)
class CapabilityProbeResult:
    capability: str                               # e.g. "dinner_lists", "dinner_cart_groups"
    ok: bool
    detail: Mapping[str, object]
    checked_at: datetime
```

### 1.3 Structural `typing.Protocol` Interfaces

All eight provider interfaces are structural `@runtime_checkable` protocols (no mandatory inheritance). Every method is `async def` because `skafferi.transport` is async.

```python
# packages/skafferi/src/skafferi/providers/protocols.py (continued)
@runtime_checkable
class Catalog(Protocol):
    async def get_product(self, ref: str, /) -> ProviderProduct | None: ...
    async def search_products(
        self, query: str, /, *, limit: int = 20
    ) -> tuple[ProviderProduct, ...]: ...
    async def get_alternatives(self, ref: str, /) -> tuple[ProviderProduct, ...]: ...


@runtime_checkable
class History(Protocol):
    async def list_purchases(
        self, *, since: date | None = None, max_pages: int = 50
    ) -> tuple[ProviderPurchaseSummary, ...]: ...
    async def get_purchase(self, external_ref: str, /) -> ProviderPurchaseDetail | None: ...


@runtime_checkable
class Cart(Protocol):
    async def read_cart(self) -> ProviderCart: ...
    async def set_line(
        self,
        ref: str,
        /,
        *,
        target_quantity_milli: int,
        from_recipe_ref: str | None = None,
        from_recipe_portions: Decimal | None = None,
        from_list_ref: str | None = None,
    ) -> ProviderCart: ...
    async def set_lines(self, targets: Sequence[CartLineTarget], /) -> ProviderCart: ...
    async def remove_recipe_group(self, recipe_ref: str, /) -> ProviderCart: ...


@runtime_checkable
class Recipes(Protocol):
    async def get_recipe(self, ref: str, /) -> ProviderRecipe | None: ...
    async def search_recipes(
        self, query: str, /, *, limit: int = 20
    ) -> tuple[ProviderRecipeSummary, ...]: ...


@runtime_checkable
class DinnerPages(Protocol):
    """Optional extension for stores hosting editable meal lists (e.g. Oda Dine middager)."""
    async def list_pages(self) -> tuple[ProviderDinnerPage, ...]: ...
    async def get_page(self, list_ref: str, /) -> ProviderDinnerPage | None: ...
    async def create_page(
        self, *, title: str, description: str, products: Mapping[str, int]
    ) -> ProviderDinnerPage: ...
    async def update_page_text(
        self, list_ref: str, /, *, title: str, description: str
    ) -> ProviderDinnerPage: ...
    async def set_page_products(
        self, list_ref: str, /, *, products: Mapping[str, int]
    ) -> ProviderDinnerPage: ...
    async def upload_page_image(self, list_ref: str, /, *, source_image_url: str) -> bool: ...
    async def delete_page(self, list_ref: str, /) -> None: ...
    async def probe_capabilities(self) -> tuple[CapabilityProbeResult, ...]: ...


@runtime_checkable
class Slots(Protocol):
    async def list_slots(self) -> ProviderSlotPicker: ...
    async def reserve_slot(
        self, *, slot_ref: str, address_ref: str, unattended: bool
    ) -> ProviderSlotReservation: ...


@runtime_checkable
class Amend(Protocol):
    """Post-checkout order item removal. Strictly off generic automation (00 §2.6)."""
    async def get_amendable_items(self, external_ref: str, /) -> tuple[AmendableItem, ...]: ...
    async def remove_items(
        self, external_ref: str, /, *, removals: Mapping[str, int]
    ) -> AmendResult: ...


@runtime_checkable
class Enricher(Protocol):
    async def lookup_by_gtin(self, gtin: Gtin, /) -> EnricherProduct | None: ...
    async def search_by_name(
        self, name: str, /, *, limit: int = 5
    ) -> tuple[EnricherProduct, ...]: ...
```

**Critical protocol invariants:**

1. **Absolute-quantity `Cart.set_line` / `Cart.set_lines` invariant:** `target_quantity_milli` is ALWAYS the final desired absolute quantity (`0` means delete/remove completely; negative values raise `ValueError`). Any store whose wire API speaks relative deltas (Oda) MUST translate `target - current` internally inside the provider, including reading the fresh live cart and cleaning up grouped excess (§3.1). Core services and `skafferi.cart_sync` NEVER compute relative wire deltas.
2. **Zero checkout methods:** `Cart`, `Slots`, and `Amend` expose zero checkout, payment, or order-submission methods. `Slots.reserve_slot` requires an explicit `address_ref` with no default (`00 §1.5`).
3. **`Amend` isolation:** `Amend` is never passed into `composer`, `cart_sync.apply_cart`, or background scheduler jobs. Only explicit human-initiated `CartService.amend_order` / `remove_from_order` may invoke it.
4. **Transient errors never fabricate unavailability:** Network/HTTP 5xx failures raise `ProviderTransientError` (never returning `available = False`). `404` on a product/recipe returns `None` (or `ProviderRecipe(..., discontinued=True)`).

### 1.4 `ProviderContext`, `ProviderHandle`, Capability Probing & Entry-Point Registration

```python
# packages/skafferi/src/skafferi/providers/context.py
@runtime_checkable
class SecretAccessor(Protocol):
    """Read-only secret accessor scoped strictly to secret names declared in this provider's config."""
    def get(self, name: str, /) -> str | None: ...   # reveals secret on demand; KeyError if outside scope


@dataclass(frozen=True, slots=True)
class ProviderContext:
    store_key: StoreKey
    transport: TransportClient
    clock: Clock
    timezone: ZoneInfo
    secrets: SecretAccessor
    config: Mapping[str, object]
    household_currency: str
    # Explicitly NO database handle and NO skafferi.config module reference (01 §1.5).


@dataclass(frozen=True, slots=True)
class ProviderHandle:
    descriptor: StoreDescriptor
    category_mapper: CategoryMapper
    pack_units: Mapping[str, tuple[Dimension, int]]
    image_hosts: frozenset[str]                      # == descriptor.image_hosts (01 §1.5)
    link_hosts: frozenset[str]                       # == descriptor.link_hosts (01 §8.1)
    catalog: Catalog | None = None
    history: History | None = None
    cart: Cart | None = None
    recipes: Recipes | None = None
    dinner_pages: DinnerPages | None = None
    slots: Slots | None = None
    amend: Amend | None = None
    enricher: Enricher | None = None

    async def verify_auth(self) -> bool: ...         # non-mutating credential probe for `skafferi auth test`
    async def aclose(self) -> None: ...
```

**Capability probing (two-tier):**

1. **Static probing:** Services check both `cap in handle.descriptor.capabilities` AND the matching facet is non-`None` (verified against `@runtime_checkable` `Protocol` by `registry.load()`). Attempting an unsupported capability raises `ProviderCapabilityUnavailable(store_key, capability)`.
2. **Dynamic runtime probing (replacing v1 `oda_checks`):** Fragile/undocumented store features (`ProviderCapability.DINNER_PAGES`, `ProviderCapability.RECIPE_CART_GROUPS`) require a passing live probe persisted in `poll_state` (`task_key = f"probe:{store_key}:{capability}"`, `ok = 1`, `detail_json`). Services MUST refuse production writes to that capability until `poll_state.ok == 1` (re-verified via `skafferi auth probe` or after provider version bumps).

**Entry-point registration (`skafferi.providers.registry`, `01 §1.5`):**

* `ENTRY_POINT_GROUP = "skafferi.providers"`, `PROVIDER_API_VERSION = 1`.
* `available()` inspects `importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)` without importing provider code.
* `load(name)` imports ONLY the single requested entry point (never scans or imports unconfigured providers), validates `factory.api_version == PROVIDER_API_VERSION`, `factory.store_key == ep.name`, `validate_store_key(ep.name)`, uniqueness across installed distributions, and refuses `kind == "fixture"` unless `[provider] store = "fixture"` explicitly.
* `skafferi.app` reads `factory.descriptor` **before** constructing `TransportClient` and `ProviderContext`, builds `TransportPolicy` (including `allowed_mutations` and `forbidden_paths`), validates `descriptor.image_hosts` / `link_hosts`, and seeds the `store(store_key, kind, display_name, currency, created_at)` row in SQLite (`skafferi.providers` never touches SQLite directly, `01 §1.5`). Installed Python provider packages are treated as trusted code (not sandboxed by `import-linter`).

---

## 2. Hardened Transport Layer (`skafferi.transport`)

Module layout under `packages/skafferi/src/skafferi/transport/`:

* `client.py` — `TransportClient` wrapping `httpx.AsyncClient`.
* `policy.py` — `TransportPolicy`, `forbidden_paths` URL normalization and per-hop denylist.
* `budgets.py` — `BudgetLedger` protocol (consumer-owned port implemented by `skafferi.store` over `transport_budgets`), in-process rate pacing, and priority lanes.
* `polling.py` — adaptive cycle-gated polling state machine over `poll_state`.
* `cache.py` — ETag / `If-Modified-Since` conditional GET cache.
* `errors.py` — `ForbiddenPathError`, `BudgetExhaustedError`, `WafChallengeError`, `AuthFailedError`, `TransportHttpError`.

`skafferi.transport` is the **only** module in the entire workspace permitted to import `httpx` (`01 §2.3` `transport-sole-http-client`).

### 2.1 Injected `TransportClient` & Honest User-Agent

```python
# packages/skafferi/src/skafferi/transport/client.py
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal, Protocol

from skafferi.clock import Clock

HttpMethod = Literal["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "REPORT"]
BudgetLane = Literal["interactive", "background"]


@dataclass(frozen=True, slots=True)
class BudgetQuota:
    per_minute: int                               # clamped <= ABSOLUTE_MAX_PER_MINUTE (60)
    per_hour: int                                 # clamped <= ABSOLUTE_MAX_PER_HOUR (600)
    per_day: int                                  # clamped <= ABSOLUTE_MAX_PER_DAY (3000)
    min_spacing_ms: int = 0                       # politeness delay for bulk pagination (e.g. 350 ms)
    background_reserve_share: float = 0.15        # background lane stops at 85% of hour/day quota


@dataclass(frozen=True, slots=True)
class TransportPolicy:
    budget_key: str                               # e.g. "provider:oda", "enricher:kassal", "calendar:home"
    allowed_hosts: frozenset[str]                 # strict host allowlist; prevents SSRF & redirect leaks
    allowed_origins: frozenset[tuple[str, str, int]] = frozenset()  # exact (scheme, host, port) binding
    allowed_mutations: tuple[tuple[str, str, str], ...] = ()  # reviewed (method, origin, path_template) allowlist; default deny all non-GET
    allow_loopback_http: bool = False             # True ONLY for local loopback test/bridge/healthcheck targets
    allow_private_ips: bool = False               # False for public egress; explicit True opt-in for HA/CalDAV LAN hosts
    forbidden_paths: tuple[str, ...] = ()         # defense-in-depth merged atop GLOBAL_FORBIDDEN_PATH_PATTERNS
    quota: BudgetQuota = field(default_factory=lambda: BudgetQuota(30, 300, 1500))
    timeout_seconds: float = 30.0                 # clamped to [1.0, 60.0]
    max_response_bytes: int = 10 * 1024 * 1024    # 10 MiB hard cap
    max_get_redirects: int = 5                    # mutations NEVER follow redirects (0 hops)
    honor_etag: bool = True
    use_cookies: bool = False                     # in-memory cookie jar only; never persisted to disk
    contact: str = ""                             # from config.toml [transport] contact
    allow_unauthorized_retry: bool = False        # True only for session-based providers (e.g. Oda)
```

Core `TransportClient` rules:

1. **No ambient proxy or `.netrc`:** `httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=...)`. Ambient `HTTP_PROXY` / `HTTPS_PROXY` / `.netrc` variables can never intercept credentials or redirect traffic.
2. **Honest User-Agent:** Every request sends `User-Agent: skafferi/{__version__} (+https://github.com/wealthystudent/skafferi; {contact})` (omitting `; {contact}` if `[transport] contact` is empty). Spoofed browser UAs (`Chrome/120`, `v1:src/oida/oda/client.py:24`) are forbidden.
3. **In-memory cookies only:** When `use_cookies=True`, cookies live strictly in process memory inside `TransportClient` (never serialized to disk, neutralized in test fixtures).

### 2.2 Mutation Allowlist, URL Normalization & Manual Per-Hop Redirect Denylist

Checkout blocking is **allowlist-first** for every non-GET mutation (denylist `GLOBAL_FORBIDDEN_PATH_PATTERNS + policy.forbidden_paths` stays active as defense-in-depth on ALL methods including GET). Every outbound URL — both the initial target AND every `3xx` `Location` hop — passes through `check_request_allowed(method, url, policy)` BEFORE any socket I/O occurs, and `TransportClient` transmits the **exact normalized URL object** returned by `normalize_url` (never the raw input string):

```python
# Global baseline denylist active for EVERY TransportClient instance:
GLOBAL_FORBIDDEN_PATH_PATTERNS: Final[tuple[str, ...]] = (
    r"(^|/)checkout(/|$)",
    r"(^|/)check-out(/|$)",
    r"(^|/)place[-_]?order(/|$)",
    r"(^|/)submit[-_]?order(/|$)",
    r"(^|/)confirm[-_]?order(/|$)",
    r"(^|/)payment(s|[-_]?method(s)?)?(/|$)",
    r"(^|/)pay(/|$)",
    r"(^|/)billing(/|$)",
    r"(^|/)vipps(/|$)",
    r"(^|/)klarna(/|$)",
    r"(^|/)stripe(/|$)",
    r"(^|/)adyen(/|$)",
    r"(^|/)nets(/|$)",
    r"(^|/)3ds(ecure)?(/|$)",
)
```

**Canonical URL normalization algorithm (`skafferi.transport.policy.normalize_url`):**

1. Parse via `urllib.parse.urlsplit(url)`. Reject any URL containing control characters (`ord(c) < 0x20` or `0x7F`), userinfo (`username`/`password`), or non-HTTPS scheme (unless `policy.allow_loopback_http` and host is `127.0.0.1`, `::1`, or `localhost`).
2. Enforce exact origin `(scheme, hostname.lower(), effective_port)` in `policy.allowed_origins` (when set) and `hostname.lower() in policy.allowed_hosts`. For public egress (`allow_private_ips=False`), validate resolved IPv4/IPv6 peer addresses (rejecting RFC 1918, loopback, link-local, and CGNAT destinations before connect). Any unknown host/origin/port raises `ForbiddenHostError` immediately.
3. **Iterative percent-decoding:** Reject `;` path parameters outright. Decode `path` with `urllib.parse.unquote` up to 3 iterations until fixed point (defeating double-encoded bypasses such as `/api/v1/%2563heckout/`). Reject malformed `%` escapes, NUL bytes (`\x00`), or CR/LF (`\r`, `\n`) with `ForbiddenPathError`.
4. **Canonical path folding:** Replace `\` with `/`, collapse repeated `/` into `/`, resolve `.` and `..` segments via `posixpath.normpath` (defeating `/api/v1/cart/../checkout/`), strip trailing `/` (preserving root `/`), and ASCII-casefold.
5. **Query inspection:** Percent-decode and casefold query parameter names and values; reject if any query segment matches checkout/payment action tokens (e.g. `action=checkout`, `step=payment`).
6. **Allowlist-first mutation check + denylist defense-in-depth:** For any method other than `GET`/`HEAD`, require `(method, origin, normalized_path)` to match a reviewed entry in `policy.allowed_mutations` (default-deny: anything unlisted, including `POST /api/v1/orders/`, add-to-order endpoints, and `/api/v1/cart/clear/`, raises `ForbiddenPathError` immediately!). Then match the normalized path against every compiled pattern in `GLOBAL_FORBIDDEN_PATH_PATTERNS + policy.forbidden_paths`. Any match raises `ForbiddenPathError(budget_key, normalized_path)` with zero network traffic and zero retry.

**Manual per-hop redirect handling (`follow_redirects=False`):**

1. **Mutations never redirect:** If `method in ("POST", "PUT", "PATCH", "DELETE", "REPORT")` receives `301`/`302`/`303`/`307`/`308`, `TransportClient` raises `ForbiddenRedirectError` immediately (preventing silent method downgrade or credential forwarding).
2. **`GET` / `HEAD` manual loop:** Follows at most `policy.max_get_redirects` (default 5). On each `3xx`:
   * Resolve `Location` against the current URL via `urllib.parse.urljoin`.
   * Run full `normalize_url` + `allowed_origins` + `allowed_hosts` + `forbidden_paths` validation on the resolved hop URL.
   * If the hop **origin** `(scheme, host, port)` differs from the previous hop origin, strip `Authorization`, `Cookie`, and `X-CSRFToken` headers (and if `use_cookies=True`, reject cross-origin redirects outright).
   * Charge the hop as 1 request against the rate limiter and `transport_budgets` before issuing it.

### 2.3 Hard Rate-Limit Ceilings & Persistent `transport_budgets` Quotas

```python
# packages/skafferi/src/skafferi/transport/budgets.py
@runtime_checkable
class BudgetLedger(Protocol):
    """Consumer-owned port implemented by skafferi.store over SQLite `transport_budgets` (02 §3.3)."""
    def consume(
        self,
        *,
        budget_key: str,
        now: datetime,
        quota: BudgetQuota,
        lane: BudgetLane,
    ) -> BudgetDecision: ...          # atomic BEGIN IMMEDIATE check-and-increment
```

1. **Hard compile-time caps:** Regardless of `config.toml`, `TransportPolicy` clamps `per_minute <= 60`, `per_hour <= 600`, and `per_day <= 3000`.
2. **Default quotas per consumer:**
   * `provider:oda`: `per_minute=30, per_hour=300, per_day=1500` (overridable downward in `[transport.budgets."provider:oda"]`, `01 §3.2`).
   * `enricher:kassal`: `per_minute=20, per_hour=120, per_day=500`.
   * `calendar:<household_id>`: `per_minute=10, per_hour=60, per_day=300`.
   * `notify:<household_id>`: `per_minute=10, per_hour=60, per_day=200` (covers both `HaRestNotifier` and `WebhookNotifier`; `apprise` excluded from v2.0).
3. **Atomic SQLite persistence (`transport_budgets`, `02 §3.3`):** `BudgetLedger.consume()` runs inside a **brief standalone `BEGIN IMMEDIATE` transaction that commits strictly BEFORE any `await` network I/O** (never holding a SQLite write lock across HTTP requests!). Windows roll over deterministically on UTC `strftime` keys (`%Y-%m-%dT%H:%MZ`, `%Y-%m-%dT%HZ`, `%Y-%m-%d`). Surviving restarts prevents restart-loop request storms.
4. **Priority lanes:** `lane="background"` (scheduled polling, catalogue prefetch, Kassal backfill) stops at `floor(limit * (1 - background_reserve_share))` (85% of hour/day quota), reserving 15% strictly for `lane="interactive"` (human MCP turns, deadline cart sync).
5. **In-process pacing & `Retry-After`:** Uses `Clock.monotonic()` to enforce `min_spacing_ms` (e.g. `350 ms` during multi-page Oda order harvests, `00 §2.6`) and honors HTTP `429` `Retry-After` (capped at 60 s for interactive calls; background calls immediately yield and record backoff in `poll_state`).

### 2.4 Adaptive Cycle-Gated Polling State Machine (`poll_state`)

Background polling replaces v1's fixed-interval unbudgeted loops (`00 §5` item 12) with a cycle-gated state machine persisted in `poll_state(household_id, task_key, ok, last_run_at, last_ok_at, duration_ms, error_code, detail_json)` (`02 §3.3`).

```mermaid
stateDiagram-v2
    [*] --> IdlePostDelivery
    IdlePostDelivery --> PlanningOpen: cycle opens or cart becomes non-empty
    PlanningOpen --> DeadlineApproaching: now >= cutoff_at - 12h
    DeadlineApproaching --> OrderAmendable: placed order harvested and now < cutoff_at
    PlanningOpen --> OrderAmendable: early order placed
    OrderAmendable --> OrderInFlight: now >= cutoff_at
    OrderInFlight --> IdlePostDelivery: occurred_on + 3d reached (settled)
    PlanningOpen --> QuietHours: local time outside active_hours and > 12h to cutoff
    QuietHours --> PlanningOpen: local time enters active_hours
    PlanningOpen --> AuthOrWafHalted: AuthFailedError or WafChallengeError
    DeadlineApproaching --> AuthOrWafHalted: AuthFailedError or WafChallengeError
    OrderAmendable --> AuthOrWafHalted: AuthFailedError or WafChallengeError
    AuthOrWafHalted --> PlanningOpen: operator runs `skafferi auth test` or cooldown expires
```

| Polling State | `cart` cadence | `orders` cadence | `slots` cadence | `catalogue` cadence | `calendar` cadence |
|---|---|---|---|---|---|
| `IdlePostDelivery` | 4 h (paused if empty) | 6 h | 12 h | 24 h | 60 m (`[polling] calendar_minutes`) |
| `PlanningOpen` | `cart_minutes` (10 m; backs off to 30 m after 3 unchanged polls) | `orders_minutes` (60 m) | 4 h | `catalogue_hours` (12 h) | 60 m |
| `DeadlineApproaching` (`<= 12 h`) | 10 m (no backoff) | 30 m | 30 m | 2 h (cart/proposal SKUs only) | 60 m |
| `OrderAmendable` (`now < cutoff`) | 30 m (detect add-to-order edits) | 30 m (detect post-checkout removals) | paused | 12 h | 60 m |
| `OrderInFlight` (`cutoff..+3d`) | paused until next cycle | 4 h until `SETTLED_AFTER_DAYS = 3` | paused | 24 h | 60 m |
| `QuietHours` (outside `active_hours`) | paused | paused | paused | paused | paused |
| `AuthOrWafHalted` | **0 (hard stopped)** | **0 (hard stopped)** | **0 (hard stopped)** | **0 (hard stopped)** | unaffected (separate key) |

`poll_state.detail_json` stores `{"phase": ..., "next_due_at": ..., "unchanged_streak": int, "backoff_until": ..., "etag_meta": {...}}` (and for `task_key = "cart:<store_key>"`, the canonical latest cart snapshot). Every scheduler tick computes whether `now >= next_due_at` from `poll_state` before touching the network.

### 2.5 ETag Caching & Hard Stop on `401` / `403` / WAF

* **Conditional GET (`ETag` / `Last-Modified`):** When `policy.honor_etag` is `True`, `TransportClient` attaches `If-None-Match` / `If-Modified-Since` from its bounded LRU cache **partitioned by credential identity hash** (never leaking authenticated cached bodies across credentials; capacity 512 entries per client; validator keys stored in `poll_state.detail_json` only for unauthenticated/public calendar/catalogue URLs — never persisting raw authenticated response bodies or secret-bearing URLs!). On `304 Not Modified`, returns the cached body with `from_cache=True` (still consumes 1 budget unit).
* **WAF / Bot-Challenge Detection & Hard Stop (Zero Bypasses):**
  * A response is classified as a WAF/bot challenge ONLY when **explicit challenge markers** are present: `status_code in (403, 429, 503)` AND (`cf-mitigated: challenge`, `x-amzn-waf-action: challenge|captcha`, `x-datadome`, OR challenge body markers `__cf_chl_`, `Just a moment`, `cf-turnstile`, `g-recaptcha`, `hcaptcha`). Plain Django `403` CSRF HTML or generic `503` maintenance pages do **not** trip the 6-hour WAF breaker (plain `403` routes through `on_unauthorized` once!).
  * Reaction: immediately raise `WafChallengeError`, trip the per-`budget_key` circuit breaker for at least 6 hours (`backoff_until = now + 6h`), record `poll_state(ok=0, error_code='transport.waf_blocked')`, and emit one deduplicated `inbox_items` error (`F2`; elevated to `urgency = "time_sensitive"` if the breaker window straddles an open order deadline!). `skafferi.transport` NEVER attempts TLS fingerprint spoofing, header rotation, CAPTCHA solving, headless-browser scraping, or cookie extraction.
* **`401` / `403` Auth Hard Stop:**
  * If `policy.allow_unauthorized_retry` is `False` (Kassal, HA, CalDAV, ICS), any `401`/`403` immediately raises `AuthFailedError` with zero retries.
  * If `policy.allow_unauthorized_retry` is `True` (Oda Django session), `TransportClient` invokes the provider's `on_unauthorized` callback at most **once** per request (`_retried` guard, `00 §2.1`). If `on_unauthorized` fails OR the single retry returns `401`/`403`, `TransportClient` clears the in-memory session, transitions `poll_state` to `AuthOrWafHalted` (`ok=0, error_code='provider.auth_failed'`), and raises `AuthFailedError`. Background polling remains halted until `skafferi auth test` succeeds or credentials change.

---

## 3. Concrete Providers

### 3.1 `skafferi-oda` (`packages/skafferi-oda`)

Owns every Oda-specific URL, header, payload quirk, and Norwegian category string (`00 §2`). Imports only `skafferi.identity`, `skafferi.providers`, `skafferi.transport`, `skafferi.clock`, and stdlib.

* **Entry point:** `oda = "skafferi_oda:provider"` (`api_version = 1`).
* **`StoreDescriptor`:**
  * `store_key = StoreKey("oda")`, `kind = StoreKind.CART_STORE`, `display_name = "Oda"`, `currency = "NOK"`, `country_code = "NO"`, `locale = "nb"`.
  * `capabilities = {CATALOG, HISTORY, CART, RECIPE_CART_GROUPS, RECIPES, DINNER_PAGES, SLOTS, POST_CHECKOUT_AMEND}`.
  * `image_hosts = frozenset({"images.oda.com"})`, `link_hosts = frozenset({"oda.com"})`, `cart_url = "https://oda.com/no/cart/"`.
  * `allowed_hosts` on `TransportClient`: `frozenset({"oda.com", "images.oda.com"})` (`images.oda.com` permitted solely for `GET` image fetches during dinner-page uploads, stripped of Oda cookies/CSRF).

#### Oda Quirk-by-Quirk Mapping (Complete Spec 00 §2 Coverage)

| Spec 00 Quirk | `skafferi-oda` Implementation Contract |
|---|---|
| **Configured guard (`00 §1.9`, `§2.1`)** | Checks `ctx.secrets.get("oda_email")` and `ctx.secrets.get("oda_password")` before ANY call (including anonymous-capable `/api/v1/products/*`, `/search/*`, `/recipes/*`). Cookie-only auth is not supported in v2 (`00 §1.9`, `01 §3.5`). Never logs email or cookies. |
| **Django login & CSRF (`00 §2.1`)** | 1. `GET /no/user/login/` to obtain `csrftoken`. 2. `POST /api/v1/user/login/` with `{"username": email, "password": password}`, `X-CSRFToken`, `Referer: https://oda.com/no/user/login/`. Requires `status < 400` AND non-empty `sessionid`. Every non-GET sends `X-CSRFToken`. Process-memory session cache keyed by `(base_url, sha256(email))`. |
| **Session probe (`00 §2.1`)** | `verify_auth()` calls `GET /api/v1/orders/` (since `/api/v1/user/` 404s; 401 anonymously, 200 authenticated). |
| **Anonymous HTTP 200 trap (`00 §2.1`)** | **Proactive `ensure_session()`** runs BEFORE every request to `/api/v1/cart*`, `/api/v1/product-lists*`, `/api/v1/slot-picker/*`, or non-GET `/api/v1/orders/*`. Guarantees an expired/absent session triggers explicit login (or `AuthFailedError`) instead of silently reading an empty cart or writing to a throwaway cart. |
| **Empty/array JSON responses (`00 §2.1`)** | Empty body -> `{}`; top-level JSON list -> `{"results": parsed}`. |
| **Grouped cart read & flattening (`00 §2.2`)** | Always calls `GET /api/v1/cart/?group_by=recipes`. Flattens both top-level `items[]` and `groups[].items[]`, summing quantities per `product_id` across loose and grouped occurrences. Discriminates Oda recipe groups (`group_type == "recipes"` + truthy `id`/`recipe_id`), *Dine middager* groups (`group_type == "categories"` + truthy `id` without `recipe_id`), and shop category groups (no `id`; NEVER treated as a dinner). |
| **Relative-delta translation & grouped excess cleanup (`00 §2.2`)** | Implements `Cart.set_line` / `Cart.set_lines` with **absolute target quantities**: (1) read live `GET /api/v1/cart/?group_by=recipes`; (2) compute exact non-zero deltas `target - current` per product ref (attaching `from_recipe_id` + `from_recipe_portions` for unshared recipe lines, `from_list_id` for own-dinner lines, omitting group IDs for SKUs shared across two planned dinners); (3) batch `POST /api/v1/cart/items/?group_by=recipes`; (4) **always issue a fresh `GET /api/v1/cart/?group_by=recipes`** because Oda write responses ignore `group_by=recipes`; (5) compute remaining `grouped_excess` (by `recipe_id`) and `listed_excess` (by `list_id`) and send targeted negative deltas carrying `from_recipe_id`+`from_recipe_portions` or `from_list_id`; (6) final grouped read to verify. Whole-recipe removal sends `{"items": [{"recipe_id": int(ref), "quantity": -1, "delete": True}]}` + verification read. Never calls `/api/v1/cart/clear/` in normal sync. |
| **Product availability, frozen & alternatives (`00 §2.3`)** | `GET /api/v1/products/{ref}/`: explicitly reads `bool((p.get("availability") or {}).get("is_available"))` (Oda cart API accepts discontinued SKUs silently); sets `classifiers = {"frysevare"}` when any `client_classifiers[].name.casefold() == "frysevare"`; extracts `alternative_products[]`, validated `Gtin` (when present), and `image_url`. Transient HTTP errors raise `ProviderTransientError` so stored availability is unchanged (`00 §2.7`). |
| **Dual concurrent search (`00 §2.3`)** | Concurrently executes `GET /api/v1/search/mixed/?q={q}&type=product&size={limit}` (`items[i]["attributes"]` where `type == "product"`) and `GET /api/v1/search/?q={q}&page=1` (`products[]`) via `asyncio.gather(..., return_exceptions=True)`, merging `/search/mixed/` first and deduplicating by `ref`. If a multi-word query returns zero relevant hits, searches words `>= 4` chars longest-first and re-ranks by matched-word count. |
| **Recipes & discontinued 404s (`00 §2.3`)** | `GET /api/v1/recipes/{ref}/` and `/search/mixed/?type=recipe`: parses `cooking_duration_iso8601` (`P0DT00H25M00S`), normalizes relative `front_url` to `https://oda.com/...`, extracts `instructions` + `tips` + `ingredients_display_list`, substitutes `1000` milli-units (`1.0` pack) for non-basic `portion_quantity == 0` conversion gaps, and returns `discontinued=True` on 404. |
| ***Dine middager* pages (`00 §2.4`)** | `DinnerPages` implementation sends `X-Requested-Case: camel` on `/api/v1/product-lists/*`; guards `next` pagination with a `seen` URL set; caps descriptions at 8000 chars (dropping `TIPS` first) and compares via `normal()` (`\r\n -> \n`, `.strip()`); changes product quantities via delete (`delete: True`) + add; restricts image upload (`<= 1_000_000` bytes) to `https://images.oda.com/`; exposes deep-link `https://oda.com/no/recipes/your-dinners/{list_id}/`; runs `probe_capabilities()` (`dinner_lists`, `dinner_cart_groups`) before production writes. |
| **Slots, addresses & `is_unattended_delivery` (`00 §1.4`, `§1.5`, `§2.5`)** | `GET /api/v1/slot-picker/slots/`: parses UTC `open_datetime`, `close_datetime`, `cutoff_time`; parses Norwegian price strings (`"kr 9"`, `"Gratis"`) to `Money`; filters `delivery_addresses[]` (`is_delivery_available is not False`, preferring `is_primary == True`); returns `cart_info.is_unattended_delivery` as `is_unattended_selected` (persisted by `CartService` as `household_setting(key='unattended_delivery', provenance='stated', source='provider')`). `POST /api/v1/slot-picker/info/` sends camelCase JSON *without* `X-Requested-Case`: `{"deliverySlotId", "deliveryAddressId", "isUnattendedDelivery", "inModal": True}` with mandatory `address_ref`. |
| **Orders, Norwegian dates & negative-line credit netting (`00 §2.6`)** | Walks `GET /api/v1/orders/` (`has_more` + `get_more_url`, `max_pages=50`, `min_spacing_ms=350` on bulk details). Parses abbreviated (`"fre 11. september, 08:24"`), full (`"fredag 18. september 13:00 - 18:00"`), and `"i dag, ..."` (cross-checking detail `info[key == "delivery-time"]`) dates with year rollback `FUTURE_TOLERANCE_DAYS = 14` anchored to `clock.now()`. Sums positive and negative `Fjernet` rows per `ref` using `Decimal` (`ROUND_HALF_UP`), emitting strictly net `> 0` lines in `lines` and negative totals in `removals` (`02 §2.2`). Discards raw payload in memory (zero PII stored). |
| **Order-detail cut-off parsing (`00 §2.6`)** | Parses `options.can_remove_from_order` + `kl\.?\s*(\d{1,2})[:.](\d{2})` with `"i dag"` / `"i morgen"` / Norwegian weekday anchored strictly to `fetched_at` in `ctx.timezone` (`Europe/Oslo`), converted to UTC. NEVER reads cut-off from the slot picker. Fails closed (`cutoff_at = None`) if unparseable or `can_remove_from_order` is falsy. |
| **Post-checkout `Amend` (`00 §2.6`)** | `GET /api/v1/orders/{number}/items_eligible_for_removal/` and `POST /api/v1/orders/{number}/remove-items/` (`X-Requested-Case: camel`, `Referer: https://oda.com/no/account/orders/remove-items/{number}/`, body `{"productIdsAndQuantities": {"<ref>": <int>}}`). Validates `external_ref` against `^[A-Za-z0-9_-]{1,64}$`, positive integer refs and quantities; routes `entire_quantity_removal_only` partial requests to `AmendResult.manual_in_app`. Strictly off generic automation. |

#### Oda Category-to-`(Dept, Storage)` Data File & `pack_units`

Stored as package data in `packages/skafferi-oda/src/skafferi_oda/data/categories.toml` (never hardcoded in `packages/skafferi`), loaded once into `OdaCategoryMapper` implementing `skafferi.identity.CategoryMapper` (`02 §1.7`):

* **Merchandising trees excluded from primary-leaf selection:** `"Økologisk hos Oda"`, `"Mathall"`, `"Trening"`, `"Tilbud"`, `"Nyheter"`, `"Sesong"`, `"Inspirasjon"`. Among remaining trees, primary leaf is selected deterministically by `(is_non_merchandising, len(parents), -position)`; SKUs with zero categories receive `primary_leaf_key = "0"` so backfill never re-queries them (`00 §2.3`).
* **Root category -> `(Dept, default Storage)` mapping:**
  * `"Fisk og sjømat"` -> `(Dept.FISH, Storage.CHILLED)`
  * `"Kylling og kjøtt"` -> `(Dept.MEAT, Storage.CHILLED)`
  * `"Plantebasert"` -> `(Dept.PLANT_PROTEIN, Storage.CHILLED)`
  * `"Frukt og grønt"` -> `(Dept.PRODUCE, Storage.CHILLED)`
  * `"Meieri, ost og egg"` -> `(Dept.DAIRY, Storage.CHILLED)`
  * `"Bakeri og konditori"` -> `(Dept.BAKERY, Storage.AMBIENT)`
  * `"Frossent"` -> `(Dept.FROZEN, Storage.FROZEN)`
  * `"Tørrvarer"`, `"Bakevarer og matlaging"`, `"Middagstilbehør"`, `"Frokost og pålegg"` -> `(Dept.DRY_GOODS, Storage.AMBIENT)` (chilled leaf overrides like `"Pålegg"` -> `Storage.CHILLED` with `storage_confidence = "inferred_from_dept"`)
  * `"Drikke"` -> `(Dept.DRINKS, Storage.AMBIENT)`
  * `"Snacks og godteri"` -> `(Dept.SNACKS, Storage.AMBIENT)`
  * `"Hus og hjem"`, `"Personlig pleie"`, `"Barn og baby"`, `"Dyremat"` -> `(Dept.HOUSEHOLD, Storage.AMBIENT)`
  * Unmapped -> `(Dept.OTHER, Storage.AMBIENT)` (total, never raises).
* **Explicit classifier override:** Any `classifiers` entry matching `"frysevare"` overrides `storage = Storage.FROZEN`, `storage_confidence = "explicit"` while preserving `dept` (e.g. frozen salmon -> `Dept.FISH`, `Storage.FROZEN`, `02 §1.7`).
* **Norwegian `pack_units` extensions on `StoreDescriptor.pack_units`:** `bunt`, `brett`, `rull`, `nett`, `pose`, `boks`, `glass`, `flaske`, `eske`, `beger`, `kartong` -> `(Dimension.COUNT, 1_000)`.

#### Oda `forbidden_paths`

Layered atop `GLOBAL_FORBIDDEN_PATH_PATTERNS` (§2.2):

```python
ODA_ALLOWED_MUTATIONS: Final[tuple[tuple[str, str, str], ...]] = (
    ("POST", "https://oda.com:443", r"^/api/v\d+/user/login$"),
    ("POST", "https://oda.com:443", r"^/api/v\d+/cart/items$"),
    ("POST", "https://oda.com:443", r"^/api/v\d+/cart/items/\d+$"),
    ("POST", "https://oda.com:443", r"^/api/v\d+/product-lists$"),
    ("POST", "https://oda.com:443", r"^/api/v\d+/product-lists/\d+(/products|/image)?$"),
    ("PATCH", "https://oda.com:443", r"^/api/v\d+/product-lists/\d+$"),
    ("DELETE", "https://oda.com:443", r"^/api/v\d+/product-lists/\d+$"),
    ("POST", "https://oda.com:443", r"^/api/v\d+/slot-picker/info$"),
    ("POST", "https://oda.com:443", r"^/api/v\d+/orders/[^/]+/remove-items$"),  # gated behind Amend only
)
# Anything outside ODA_ALLOWED_MUTATIONS (including POST /api/v1/orders/, add-to-order, /cart/clear/) is denied by default.
ODA_FORBIDDEN_PATHS: Final[tuple[str, ...]] = (
    r"^/api/v\d+/checkout(/|$)",
    r"^/api/v\d+/cart/checkout(/|$)",
    r"^/api/v\d+/cart/clear(/|$)",
    r"^/api/v\d+/orders/create(/|$)",
    r"^/api/v\d+/orders/[^/]+/add",
    r"^/api/v\d+/orders/[^/]+/pay(/|$)",
    r"^/api/v\d+/orders/[^/]+/confirm(/|$)",
    r"^/api/v\d+/payment",
    r"^/api/v\d+/user/payment",
    r"^/api/v\d+/subscriptions",
    r"^/no/checkout(/|$)",
    r"^/no/cart/checkout(/|$)",
)
```

> **Erratum:** `r"^/api/v\d+/orders/?$"` was removed from `ODA_FORBIDDEN_PATHS` because the denylist applies to `GET` as well (blocking `verify_auth()` and `list_purchases()`); `POST /api/v1/orders/` remains denied by allowlist-first `ODA_ALLOWED_MUTATIONS`. `POST /api/v\d+/product-lists/\d+(/products|/image)?$` was added to match v1 *Dine middager* writes.

> **Relative-write race note (`00 §2.2`):** Because Oda's cart API takes relative deltas without conditional ETag preconditions (`If-Match`), `skafferi-oda` binds every delta to `expected_live_milli`, re-reads immediately before writing (aborting with `CartGatewayError("drift")` if any line drifted since validation!), and executes **reductions before increases**. A tiny non-conditional race window remains if a household member taps the Oda app at the exact millisecond a request is in flight; post-write grouped verification detects and preserves any concurrent human change on the next read.

### 3.2 `skafferi-kassal` (`packages/skafferi-kassal`) & Physical Receipt Ingestion

#### `skafferi-kassal` Official API Enricher

* **Entry point:** `kassal = "skafferi_kassal:provider"` (`api_version = 1`).
* **`StoreDescriptor`:** `store_key = StoreKey("kassal")`, `kind = StoreKind.ENRICHER`, `display_name = "Kassal.app"`, `currency = "NOK"`, `country_code = "NO"`, `locale = "nb"`, `capabilities = frozenset({ProviderCapability.ENRICHER})`, `image_hosts = frozenset()`, `link_hosts = frozenset()`, `cart_url = None`.
* **API & Auth:** Official Kassal.app REST API (`https://kassal.app/api/v1/products/ean/{gtin}` and `/api/v1/products?search={q}`) through `skafferi.transport` with `Authorization: Bearer <kassal_api_key>` (from `ctx.secrets.get("kassal_api_key")`), `allowed_hosts = frozenset({"kassal.app"})`, `allow_unauthorized_retry = False`, `honor_etag = True`, default budget `per_minute=20, per_hour=120, per_day=500`.
* **GTIN -> EU-14 `sku_allergen` mapping (`source = 'kassal'`):**
  1. Only SKUs with a valid, **non-restricted** `Gtin` (`sku.gtin IS NOT NULL AND sku.gtin_restricted = 0`, `02 §1.2`) are eligible for `lookup_by_gtin(gtin)`.
  2. Kassal allergen codes map via an explicit data table (`packages/skafferi-kassal/src/skafferi_kassal/data/allergens.toml`) onto all 14 `Eu14Allergen` enum values (`02 §1.8`):
     * Kassal `"YES"` -> `AllergenLevel.CONTAINS`
     * Kassal `"MAY_CONTAIN"` -> `AllergenLevel.MAY_CONTAIN`
     * Kassal `"NO"` -> `AllergenLevel.FREE`
     * Kassal `"UNKNOWN"` or omitted -> **no `sku_allergen` row written** (remains `unknown`, triggering **Novelty × Unknown = Ask** for hard-allergen households).
  3. Persisted to `sku_allergen(sku_id, eu14_code, level, source='kassal', gtin_at_observation=gtin.raw, observed_at=now)`.
  4. **Automatic trust revocation check (`02 §1.8`):** If a newly persisted Kassal row reports `contains` (or `may_contain` against `trust_scope = 'unknown_only'`), `InventoryService` immediately revokes any active `household_trusted_sku` row for `(household_id, sku_id, eu14_code)` with `revoke_reason = 'allergen_update'` and raises a high-priority `inbox_items` warning.
  5. `search_by_name()` is strictly for candidate discovery and MUST NEVER write `sku_allergen(level='free')` or `item_sku(evidence='gtin')`.
* **Cross-store price observations (`offer_observation`):**
  * Each Kassal store listing (`store.code`, e.g. `MENY_NO`, `KIWI`, `REMA_1000`, `COOP_EXTRA`, `SPAR_NO`) writes `offer_observation(sku_id, location_ref=f"kassal:{store.code.lower()}", observed_on=on, source='enricher', amount_minor=..., currency='NOK', is_discounted=..., available=NULL, observed_at=now)`.
  * `available` is strictly `NULL` so physical-store listings never spoof online cart availability (`02 §1.3`).
* **Background enrichment priority queue:** Runs in `job_enrich` (§5.6) under `lane="background"`, ordering candidate SKUs as: (1) novel `ASK`-blocked SKUs for households with active hard EU-14 rules, (2) grandfathered `unknown` SKUs (`basis='grandfathered_history'`), (3) top active staples with a valid GTIN lacking recent `kassal` observations (`> 30 days`).

#### Physical Receipt Ingestion Pipeline (Trumf / Rema / Coop -> `purchase_event kind='receipt'`, `stock_only`)

Proves multi-source boundaries before adding a second cart store (`02 §2.3`):

1. **Store registration:** Each receipt source registers as `store(store_key, kind='receipt_source', ...)` — e.g. `trumf_receipt`, `rema_receipt`, `coop_receipt`.
2. **Ingestion entry points:**
   * **File/export importer (`skafferi receipt import PATH --store <store_key>`):** Parses exported Trumf, Rema 1000, or Coop digital receipt JSON/CSV bundles into `ProviderPurchaseDetail(kind_hint=PurchaseKind.RECEIPT, status=PurchaseStatus.SETTLED, location_ref=<branch_code>, ...)`. Zero unofficial mobile-API scraping or OTP automation.
   * **Optional `History` provider protocol:** Any future official receipt API adapter implements `History` with `StoreKind.RECEIPT_SOURCE` and flows through the exact same `InventoryService.ingest_receipt()` service method.
3. **Strict `stock_only` enforcement (`02 §2.3`):**
   * `InventoryService.ingest_receipt()` ALWAYS writes `purchase_event(kind='receipt', kind_source='source_default', status='settled', ...)`.
   * Re-bootstrapping (`F21`) MUST NEVER reclassify `kind = 'receipt'` into `'main_order'` or `'top_up'`.
   * **Identity linking:** If a receipt line carries a valid non-restricted `Gtin`, link `(receipt_sku_id, existing_cart_sku_id)` via `item_sku(evidence='gtin')` (checking compatible `Quantity` dimension, `02 §1.4`). Lines without valid GTINs create receipt-store `sku` rows and optional `sku_similarity_prior(method='name_overlap')` only — NEVER fabricating `item_sku` rows from text.
   * **Downstream consumption:** Feeds `consumption` usage rates, `inventory` pantry absorption (guarded by `pantry_absorbed_at`) and F13 residual carryover, and `offer_observation(source='receipt', location_ref=branch, available=NULL)`. **Strictly excluded** from main-order cadence, Otsu `main_shop_threshold`, budget target/headroom, delivery slot preferences, menu reconciliation, and **`household_trusted_sku` allergen trust** (receipt GTINs NEVER grant exact-SKU allergen trust, `02 §1.8`, `02 §2.3`).

### 3.3 `skafferi-fixture` (`packages/skafferi-fixture`)

* **Entry point:** `fixture = "skafferi_fixture:provider"` (`api_version = 1`). Loaded ONLY when `[provider] store = "fixture"` explicitly (`01 §1.5`).
* **`StoreDescriptor`:** `store_key = StoreKey("fixture")`, `kind = StoreKind.FIXTURE`, `display_name = "Fixture Store"`, `currency = "NOK"`, `country_code = "NO"`, `locale = "nb"`, `capabilities = {CATALOG, HISTORY, CART, RECIPE_CART_GROUPS, RECIPES, DINNER_PAGES, SLOTS, POST_CHECKOUT_AMEND}`, `image_hosts = frozenset()`, `link_hosts = frozenset()`, `cart_url = None`.
* **Zero network I/O:** Backed purely by packaged synthetic JSON datasets under `packages/skafferi-fixture/src/skafferi_fixture/data/` and in-memory mutable cart/slot/order state. Passes under `pytest --disable-socket`.
* **Packaged datasets & irregular-cadence archetypes:**
  * A packaged synthetic baseline order history (generated, zero PII).
  * Synthetic archetypes for `replay` benchmarks: `regular_weekly`, `irregular_4_to_12d`, `receipt_heavy_hybrid`, `hard_allergen_novelty`, `vacation_gaps`.
* **Deterministic fault-injection controls (for contract tests):** Supports toggling simulated `401`/`403` auth failure, `WafChallengeError`, sold-out SKUs, anonymous-empty cart read, partial mid-batch write failure, stuck grouped recipe line after loose write, and unparseable order cut-off — verifying every `00 §1`–`§4` regression invariant offline.

---

## 4. Unified Domain Service Layer & Pinned `apply_cart` Seam

### 4.1 Unified Service Layer (`skafferi.services`)

CLI (`skafferi.cli`), scheduler (`skafferi.runtime`), and MCP (`skafferi.mcp`) are thin edge adapters over one shared application service layer (`packages/skafferi/src/skafferi/services/`). No business logic, guard check, or SQL query is duplicated in edges.

| Service | Module | Responsibilities |
|---|---|---|
| `CartService` | `skafferi.services.cart` | `check_cart`, `explain_cart`, `build_proposal` (two-pass offline compose -> targeted refresh -> re-compose, `00 §2.7`), `sync_proposal` (fresh `proposal_id` + placed-order harvest check -> `apply_cart`), `set_item_quantity`, `add_item`, `remove_item`, `apply_stand_in`, `take_back` (clears `cart_baseline` BEFORE write; restores only agent-untouched lines, `00 §1.2`), `review_cart_edits`, `reserve_slot` (preserves human-selected slot; writes `STATED` `unattended_delivery`), `show_open_order`, `amend_order` / `remove_from_order` (human-initiated only, off generic automation), `search_products`. |
| `MealsService` | `skafferi.services.meals` | `show_dinners`, `show_dinner`, `search_recipes`, `plan_dinners` (preserves `chosen_by='household'` and `status='skipped'`, refuses hard-allergen recipes, arranges freshness), `edit_dinner` (F18 `sku_id` precedence + canonical SKU/pack echo + brand/name conflict warning; routes cart updates via `apply_cart(source='dinner_edit')`), `save_own_dinner`, `rate_dinner`, `record_cooking_event`, `sync_dinner_pages` (gated on live capability probe + `ours`/`theirs`/`gone` primacy), `run_deterministic_fallback_plan` (F1/F5). |
| `InventoryService` | `skafferi.services.inventory` | `get_situation` (with verified `ix_calendar_events_unclassified` query, `01 §6.5`), `recall`, `note_depletion` (triggers `implicit_signals` `mcp` stock-contradiction signal), `manage_policy` (`human_managed`, `weekly_cap`, `weekly_minimum`, `slow_staple`, `keep_on_hand`), `manage_rule` (`remember_constraint` with `MIN_CONSTRAINT_LEN=3` and `<=25%` catalogue share cap, `limit_dinners`, `prefer_dinner_day`, `exclude_recipe`), `manage_substitution` (`prefer_instead` with hard-allergen check), `confirm_trusted_sku` (`household_trusted_sku(basis='human_confirmed')`), `set_absence`, `mark_event` (headcount cap `[0, max(household_size*2, 12)]`), `remember_fact`, `answer_question`, `ask_human`, `cannot_do_yet`, `get_pending_inbox`, `register_inbox_thread`, `ingest_receipt`, `run_enrichment`. |
| `RetroService` | `skafferi.services.retro` | `settle_delivery` (F20 deterministic settlement into `reconciliations`, `implicit_signals`, `retro_scorecards`), `get_retro_evidence`, `get_scorecard_history`, `file_learned_lesson` (strict `00 §1.10` guardrails: precision-only kinds, `>=2` distinct-cycle `body` signals or `1` explicit non-model `feedback_id`, `<=15%` swap price increase, `<=25%` `soft_exclude` catalogue share, `prior_state_json`), `undo_learned_lesson`, `propose_retro_question`, `record_turn`, `mark_lessons_shown`. |
| `PresenceService` | `skafferi.services.presence` | `sync_calendar` (`01 §6.4` state machine + effective-dated `presence_slots` recomputation). |
| `ServiceGuards` | `skafferi.services.guards` | Per-household turn lock (`run/turn-<household_id>.lock` + `asyncio.Lock`, reentrant via `ContextVar`), sentinel re-stat (`01 §4.3`), live stat-cached `[limits]` re-read (`01 §3.3`), `action_log` persistence. |
| `NotifyGate` | `skafferi.services.notify_gate` | Dedup, stable tags, F2 7-day error dedup, quiet hours, daily cap, `client_url_template` hold/fallback (`01 §7.2`, `§8`). |

Every service mutation executes inside `guards.run_mutating(household_id, actor, scope, tool_or_job, ...)`:
1. Acquire per-household turn lock.
2. Re-stat `$SKAFFERI_HOME/DECOMMISSIONED` and check `instance_state.state` -> fail with `instance.decommissioned`.
3. Re-read `[limits]` from `config.toml` (fail-closed if missing/invalid) -> fail with `blocked_kill_switch` if `enabled = false`.
4. Pin single `now = clock.now()` and `on = now.astimezone(tz).date()` for the entire unit of work.
5. Run handler and write an `action_log` row (`actor`, `scope`, `tool_or_job`, `mutating`, `ok`, `error_code`, `idempotency_key`, `args_sha256`, `result_summary_json`, `duration_ms`, `created_at`).

### 4.2 Orchestration Around the Normative `apply_cart` Seam (`03 §7.1`)

**Single source of truth:** All shared contract types (`DesiredCartLine`, `DesiredRecipeGroup`, `CartWritePlan`, `AppliedCartDelta`, `PreservedHumanLine`, `CartBlocker`, `ApplyCartResult`, `CartGatewayError`, `PrincipalAuthority`) are defined in `skafferi.identity.cart_contract`, and the **normative** `CartGatewayPort`, `CartSyncStorePort`, `ApplyCartContext`, and `apply_cart()` specification lives solely in **`03 §7.1`–`§7.2`** (zero duplicated dataclass definitions here, preventing contract drift!).

`CartService` (in `skafferi.services.cart`) implements the imperative shell around `skafferi.cart_sync.apply_cart`:

1. **Acquire turn lock & check guards:** Acquires `run/turn-<household_id>.lock`, checks **both** `$SKAFFERI_HOME/DECOMMISSIONED` and `instance_state.state` (`01 §4.3`), and re-reads stat-cached `[limits]` (`01 §3.3`).
2. **Server-derived authority:** Sets `plan.authority` from the caller's verified principal (`"automated"` for scheduler, `"mcp_agent"` for MCP bearer/stdio — **never** `"local_cli"` or `"confirmed_code"`!, `"local_cli"` for local TTY CLI). For v2.0, human confirmation is local CLI only; `"confirmed_code"` stays reserved in the schema/enum for potential v2.1+ use and is NOT exposed in v2.0.
3. **Wire ports & translate exceptions:** Wraps `ProviderHandle.cart` + `history` + `catalog` into `CartGatewayPort` (translating `skafferi.transport` `AuthFailedError` / drift into `CartGatewayError("auth_failed" | "drift" | "unavailable")` so `skafferi.cart_sync` never imports `skafferi.transport`!), and wires `skafferi.store` (`cart_write_ledger`, `cart_baseline`, `human_cart_edits`, `poll_state`, `offer_observation`, `evaluate_hard_rules`) into `CartSyncStorePort`.
4. **Delegate to `03 §7.2`:** Calls `await apply_cart(ctx, plan)`, which enforces kill-switch, idempotency (with `args_sha256`), fresh live cart read + `detect_human_edits()` over `standing ∪ live`, mass-empty blocking (`blocked_mass_empty`), fresh complete same-currency quote + full hard-rule checks (bounded compose drop loop for unlocked lines; complete fee/price quote BEFORE ceiling comparison), pre-I/O `cart_write_ledger` intent, reductions-before-increases bound to `expected_live_milli`, and strict post-write persistence order `set_baseline (absolute agent lines) -> store_cart -> acknowledge -> finalize_write_ledger`.
5. **Convert result & notify:** Maps `ApplyCartResult` + `Reason` codes to allowlisted `skafferi.services.views` DTOs and raises deduplicated `inbox_items` alerts on `blocked_auth`, `blocked_allergen`, `blocked_ceiling`, or `partial_failure`.

---

## 5. Hardened MCP Server (`skafferi.mcp`) & Scheduler Jobs (`skafferi.runtime`)

### 5.1 Single Declarative Tool Registry & Default 15-Tool Public English-Schema Profile

v2 eliminates v1's split between `tools.REGISTRY` and `mcp_tools.MCP_EXTRA_TOOLS` and eliminates the duplicate UI tool map that caused F17. A single declarative `TOOL_REGISTRY` in `packages/skafferi/src/skafferi/mcp/registry.py` owns every tool's `name`, `mutating`, `ceiling_guarded`, `profiles`, English JSON Schema, and service binding. Tool lists for every profile are sorted alphabetically at startup so external client prompt caches remain deterministic (`F6`).

**Default Public English-Schema Profile (`mcp_default` — exactly 15 tools, sorted alphabetically):**

| # | Tool Name | Mutating | Ceiling Guarded | Purpose & Contract |
|---|---|---|---|---|
| 1 | `answer_question` | yes | no | Answer preference, stocktake, or dinner-rating questions (`questions.question_id`). **Safety boundary:** MUST NOT grant `household_trusted_sku(basis='human_confirmed')` or record `household_sku_allergen` over ordinary MCP (for v2.0, `local_cli` only, `02 §1.8`; `confirmed_code` is reserved for potential v2.1+ use); allergen `ASK` replies relay confirmation instructions pointing to `skafferi safety trust`. |
| 2 | `build_cart` | yes (DB) | no (dry-run default) | Run two-pass deterministic composer (`dry_run=True` default) over the active cycle; returns `proposal_id`, lines, projected totals, `Reason` codes, and any allergen/budget/sold-out warnings. |
| 3 | `edit_dinner` | yes | yes (if synced) | Plan, swap, skip, adjust portions/ingredients, or rate a dinner. Preserves F18 `sku_id` precedence, echoes canonical SKU name + pack size, warns on explicit brand/name mismatch, and routes any cart sync through `apply_cart(source="dinner_edit")`. |
| 4 | `explain_cart` | no | no | Explain active cart/proposal lines, budget target, headroom, human-edit summary, and F16 household-filled-budget reasons. Optional `include_html=True` attaches `cart_summary` card. |
| 5 | `get_card` | no (strict read-only) | no | Build any of the 5 `skafferi.cards` views (`week`, `recipe`, `stock_check`, `swap_picker`, `cart_summary`) through allowlisted `skafferi.services.views` DTOs. Returns `{kind, schema_version, data, text, html?}`. Always strictly read-only (no `mark_lessons_shown` side effect). |
| 6 | `get_cart` | no | no | Read live/cached cart lines (human vs agent attribution), delivery slot + local-timezone cut-off, and open order status. |
| 7 | `get_dinners` | no | no | Show upcoming cycle dinner schedule or detailed single-evening recipe (ingredients with bought/at-home/theirs/missing statuses, steps, tips, thaw notes). Optional `include_html=True` attaches `week` or `recipe` card. |
| 8 | `get_situation` | no | no | Authoritative household snapshot: cycle anchor, local deadline, budget headroom, open questions, pending inbox items, `untrusted_calendar_events` (using Spec 01 §6.5 overlap query), pending auto-lessons, and passive health status from `poll_state` (distinguishing "external planner failed" from "never ran", F11). |
| 9 | `record_household_rule` | yes | no | Typed statement router enforcing household-data routing (`00 §3.2`): creates/tightens `household_rules` (**MCP may only add or tighten hard rules, never weaken/close hard rules or set `allow_may_contain=1`!**), `product_policy`, `substitutions`, `presence_slots`, `calendar_events` classification, `facts`, or `feedback` gap (`cannot_do_yet`). Enforces `MIN_CONSTRAINT_LEN = 3` and `MAX_CONSTRAINT_CATALOGUE_SHARE = 0.25`. |
| 10 | `save_own_dinner` | yes | no | Create or update a household-authored recipe (`recipes.source = 'own'`) with resolved `sku_id` ingredients, base portions, and steps. An ingredient's `quantity` and `unit` are for all base portions and are turned into packs; an unknown unit is refused. |
| 11 | `search_products` | no | no | Search store catalogue (`Catalog.search_products`), returning `sku_id`, canonical name, pack `Quantity`, `Money`, availability, `Dept`/`Storage`, and effective EU-14 allergen verdict for this household. |
| 12 | `search_recipes` | no | no | Search store and own recipes (`Recipes.search_recipes` + `recipes` table) annotated with allergen verdicts, prep time, and recent usage. |
| 13 | `set_cart_item` | yes | yes | Add, set absolute `quantity_milli` (or whole units), or remove (`quantity = 0`) a SKU in the live cart. Routed strictly through `apply_cart(source="mcp")` with live ceiling, allergen, and availability enforcement. |
| 14 | `sync_cart` | yes | yes | Apply a fresh `proposal_id` (enforcing `proposal_id == MAX(proposal_id)` for active cycle) to the live cart via `apply_cart(source="compose")` with placed-order guard, live ceiling check, and human-edit primacy; optionally reserves the computed slot without overwriting a human-selected slot. |
| 15 | `update_pantry` | yes | no | Record household cupboard stock level / depletion (`have_enough`, `low`, `empty`, `discarded`, or explicit units), updating `pantry`/`pantry_usage` online learning and logging an `implicit_signals(source='mcp')` contradiction signal. |

*`get_card` is always strictly read-only (`mark_lessons_shown` is removed from `get_card`; acknowledging shown lessons uses an explicit mutating action in `mcp_chat` / `mcp_retro` if desired).*

**MCP Response Envelope (all tools):**

* Every tool returns MCP `structuredContent` (JSON object passed through allowlisted `skafferi.services.views` DTOs with exact integer `Money` `{amount_minor, currency, display}`, `Reason` `{code, params, text}`, and local-timezone timestamps) PLUS a concise localized plain-text content block (`skafferi.locale` pack: `nb` default or `en`).
* When `include_html=True` is passed on card-capable tools (`get_card`, `explain_cart`, `get_dinners`), the response also attaches an MCP embedded resource (`mimeType="text/html"`, `uri=f"skafferi://card/{kind}/{cycle_anchor_on}"`, payload `<= 48 KiB`, `01 §5.4`).
* `TELL_DESCRIPTION` and `allow_tell` from v1 (`v1:src/oida/mcp_server.py:95`) are **permanently deleted**; no dead `tell` surface exists.

### 5.2 Scoped Profiles & Chat Profile

Both tool listing AND execution dispatch read from the **single per-operation capability map** in `TOOL_REGISTRY` (including aliases and argument-dependent authorization, re-checked after turn-lock acquisition). **CRITICAL:** Ordinary MCP calls (`mcp_default`, `mcp_chat`, `mcp_plan`, `mcp_retro`) run with **`authority="mcp_agent"` (`manual=False`)** — never `manual=True`!

| Profile / Scope | Token Scope Value | Tools Exposed (Alphabetically Sorted) | Key Guards & Behavioral Flags |
|---|---|---|---|
| **Read** | `mcp_read` *(or stdio `--scope read`)* | `explain_cart`, `get_card`, `get_cart`, `get_dinners`, `get_retro_evidence`, `get_scorecard_history`, `get_situation`, `review_cart_edits`, `search_products`, `search_recipes`, `show_open_order` (11 reads, 0 writes) | Zero mutating tools; zero live store writes; cached reads only (no transport quota mutation from read-only DB handle). |
| **Default** | `mcp_default` | The public English-schema tools in §5.1 plus `show_recipe`, `write_recipe`, `change_recipe` and `add_missing_to_cart` (20 tools). | `authority="mcp_agent"`, `manual=False`; zero `amend_order`/`remove_from_order`; zero allergen trust grants or hard-rule relaxations; zero `retro` auto-lesson filing. |
| **Plan** | `mcp_plan` | Reads: `explain_cart`, `get_card`, `get_cart`, `get_dinners`, `get_situation`, `review_cart_edits`, `search_products`, `search_recipes`. Writes: `ask_human`, `build_cart`, `edit_dinner`, `mark_event`, `plan_dinners`, `record_turn`, `show_recipe`, `write_recipe`, `change_recipe`, `sync_cart` (19 tools). | `authority="mcp_agent"`, `manual=False`, `person_chose=False` on `plan_dinners` (never overwrites `chosen_by='household'` or `status='skipped'`, `00 §1.8`). |
| **Retro** | `mcp_retro` | Reads: `get_retro_evidence`, `get_scorecard_history`, `get_situation`, `recall`, `review_cart_edits`. Writes: `cannot_do_yet`, `file_learned_lesson`, `propose_retro_question`, `record_turn` (9 tools). | **Zero** cart, cart-alias, store, dinner, or push tools (`00 §1.10`). |
| **Chat** | `mcp_chat` | Full v1-compatible household chat capability set: all `default` capabilities + `ask_human`, `file_learned_lesson`, `get_pending_inbox`, `get_retro_evidence`, `get_scorecard_history`, `mark_lessons_shown`, `plan_dinners`, `propose_retro_question`, `recall`, `record_turn`, `register_inbox_thread`, `review_cart_edits`, `show_open_order`, `undo_learned_lesson`. (`amend_order` & `remove_from_order` are **removed from MCP**; post-checkout amendments require `local_cli` / `confirmed_code`.) | `authority="mcp_agent"`, `manual=False`, `person_chose=False` on `plan_dinners`. Preserves v1 chat prompt compatibility without granting model self-attestation or amendment powers. |
| **Full** | `mcp_full` | Union of `default`, `chat`, `plan`, `retro`. | Still structurally excludes `[limits]`, kill switch, token management, allergen trust grants, hard-rule relaxation, `amend_order`/`remove_from_order`, secrets, checkout, and raw logs. |

*No legacy v1 tool aliases (Locked for v2.0):* v2.0 drops legacy v1 tool aliases completely. Assistant prompts use v2 canonical tool names across `mcp_default`, `mcp_plan`, `mcp_retro`, and `mcp_chat` (see `examples/prompts/`). Spoken-cart edits matching multiple SKUs return an explicit ambiguity error (`candidates[]`) rather than guessing.

### 5.3 MCP Prompts & `$SKAFFERI_HOME/prompts/` Overrides

`skafferi.mcp` registers five built-in MCP Prompts (`prompts/list`, `prompts/get`):

| Prompt Name | Purpose |
|---|---|
| `weekly_plan` | Guides weekly dinner selection, calendar classification, allergen safety, freshness ordering, and `build_cart` -> `sync_cart`. |
| `deadline_check` | Guides pre-cutoff cart review, sold-out repair, slot confirmation, and concise localized summary. |
| `weekly_retro` | Guides post-delivery evidence review (`get_retro_evidence`), guarded precision lesson filing, and high-EV question proposals. |
| `household_chat` | Interactive household assistant prompt: statement routing to `record_household_rule`, honest allergen `ASK` handling, locale voice. |
| `inbox_triage` | Triages `get_pending_inbox` items and claims threads via `register_inbox_thread`. |

Operators may override any registered prompt by placing UTF-8 Markdown at `$SKAFFERI_HOME/prompts/<prompt_name>.md` (`<= 32 KiB`, reloaded on `SIGHUP`, `01 §3.7`). Unknown filenames are logged and ignored; prompt files never alter tool scopes or read secrets.

### 5.4 Per-Call Isolation, Shielding, Locking & HTTP Hardening

1. **Per-call isolated context:** Every tool invocation constructs a fresh frozen `McpCallContext(household_id, token_id, scope, authority, now, on, person_chose, idempotency_key)` never shared across concurrent calls (`00 §1.10`). Authorization is re-checked after turn-lock acquisition.
2. **`asyncio.shield` & graceful drain:** Every mutating tool runs as a tracked `asyncio.Task` inside `in_flight` wrapped in `asyncio.shield(task)`, preventing client disconnects or reverse-proxy timeouts from aborting an Oda cart write or SQLite transaction mid-flight. `SIGTERM`/`SIGINT` waits up to 25 s for `in_flight` to finish (`01 §4.8`).
3. **Per-household turn lock:** Acquired via `ServiceGuards` before every mutation; decommission sentinel and `[limits]` are re-checked *after* acquiring the lock.
4. **HTTP transport hardening (`_HttpTransportGuard` ASGI middleware on `[mcp] bind`):**
   * **`MAX_HTTP_BODY_BYTES = 64 * 1024` (64 KiB):** Enforced across **all** HTTP routes (not only `/mcp`). Rejects missing/malformed/negative `Content-Length` on body-bearing methods with `400`, declared `> 64 KiB` with `413`, and tracks streaming chunks inside `bounded_receive()` returning `413` on overflow (`dossier §2`).
   * **`MAX_HTTP_SESSIONS = 64`:** Overrides `mcp` SDK 10,000 default; runs with `stateless_http = True`, `json_response = True`.
   * **DNS rebinding protection:** Forces `enable_dns_rebinding_protection = True`, refuses startup if `[mcp] allowed_hosts` is empty, validates `Host` (`421`) and `Origin` (`403` against `[mcp] allowed_origins`, denying cross-origin browser requests by default) across every MCP route. Loopback `GET /health` from `127.0.0.1:<port>` is explicitly exempt from external `[mcp] allowed_hosts` so Docker `HEALTHCHECK` succeeds behind a reverse proxy (`01 §4.5`, `01 §4.7`).
   * **Scoped Bearer auth & `validate_token_resource`:**
     * Never trusts peer IP. Only `GET /health` is unauthenticated (`{"status", "schema", "version"}`).
     * Requires `Authorization: Bearer skafferi_mcp_<secret>`, SHA-256 lookup in `api_tokens(token_hash)`, constant-time `hmac.compare_digest`, `revoked_at IS NULL`, `expires_at > now`, and `api_tokens.household_id == config.household.id` (`403` on mismatch). Updates `api_tokens.last_used_at` at most once every 5 minutes.
     * Optional OAuth mode fails closed at startup unless `auth.resource_server_url is not None` AND `auth.validate_token_resource is True` (RFC 8707 audience check, fixing `mcp==2.2` default).
   * **Per-`token_id` rate limiting (fixes v1's per-scope bug):** Sliding 60-second window keyed by `f"tok:{token.token_id}"` on HTTP (and `"stdio:local"` on stdio) rather than v1's `f"http:{scope_name}"` (`dossier §2`). Enforces `[limits] max_mcp_calls_per_minute` (default 60) and `max_mcp_mutations_per_minute` (default 20), returning HTTP `429` / `ToolError(code="mcp.rate_limited")` with `Retry-After`.
   * **`mcp_idempotency`:** Every mutating tool accepts optional `idempotency_key: str` (`1..128` chars). Stored in `mcp_idempotency(household_id, scope, tool, idempotency_key, args_sha256, result_json, created_at)` (`02 §3.3`). Re-submitting the same key with identical canonical `args_sha256` returns the cached `result_json`; re-using a key with different arguments raises `ToolError(code="mcp.idempotency_conflict")`. Entries older than 7 days are pruned by `job_daily`.
   * **PII scrubbing (`scrub_pii`):** Recursively strips sensitive keys (`delivery_address_ref`, `address`, `oda_email`, `oda_password`, `email`, `token`, `token_hash`, `api_key`, `password`) and redacts household member labels (`len >= 3`) on both tool outputs and `ToolError` messages.
5. **Remote stdio bridge (`skafferi mcp --remote <URL>`):**
   * Bridges newline-delimited JSON-RPC over stdin/stdout to a remote `skafferi serve` Streamable HTTP endpoint (`v1:src/oida/mcp_remote.py` hardened for v2).
   * `validate_remote_url()`: allows `http://` ONLY for loopback (`127.0.0.1`, `::1`, `localhost`); requires `https://` everywhere else.
   * Token loaded exclusively from `--token-file PATH` or `$SKAFFERI_HOME/secrets/mcp_remote_token` (refuses symlinks, requires `st_uid == geteuid()` and `st_mode & 0o077 == 0`; plain env-var tokens rejected per `01 §3.5`).
   * Uses `skafferi.transport` with `follow_redirects=False`, `trust_env=False`, `timeout=60s`, `Accept: application/json, text/event-stream`; forwards `application/json` directly, unwraps SSE `data:` frames, ignores `202`/empty bodies, emits JSON-RPC `-32000` on unexpected content types.

### 5.5 Structural Unreachability Matrix (Default MCP Surface)

| Sensitive Capability | Structurally Unreachable Over Default MCP By |
|---|---|
| **`config.toml [limits]` & kill switch** | (1) No `agent_limits` table in `001_initial.sql` (`02 §3.6`); (2) `import-linter` `limits-writer-cli-only` bans `skafferi.config.write` & `tomlkit` from `skafferi.mcp` / `skafferi.services` (`01 §2.3`); (3) zero limits tools in `TOOL_REGISTRY`. |
| **`api_tokens` creation / revocation** | Only `skafferi.cli.token` writes `api_tokens`; zero token tools in `TOOL_REGISTRY`. |
| **Secrets (`$SKAFFERI_HOME/secrets/*`)** | Scoped `SecretAccessor` injected only into adapters by `skafferi.app`; `scrub_pii` redacts output; zero secret-reading tools. |
| **Store checkout / payment** | (1) AST rule R7 bans checkout/payment method names workspace-wide (`01 §2.4`); (2) `Cart`/`Slots`/`Amend` expose zero checkout methods; (3) `skafferi.transport` `forbidden_paths` + manual per-hop redirect denylist blocks checkout/payment URLs before socket I/O (§2.2). |
| **Post-checkout `Amend`** | Absent from ALL MCP scopes (`mcp_read`, `mcp_default`, `mcp_plan`, `mcp_retro`, `mcp_chat`, `mcp_full`); requires `local_cli` (`skafferi amend`) for v2.0 (`confirmed_code` reserved for potential v2.1+); excluded from `apply_cart` and background scheduler jobs. |
| **Allergen trust & hard-rule relaxation** | Ordinary MCP calls run with `authority="mcp_agent"` and may only tighten safety or relay `ASK` questions; granting `household_trusted_sku(human_confirmed)`, recording `household_sku_allergen`, or weakening/closing a `hard` rule requires `skafferi safety trust` / `skafferi safety rule-relax` (`local_cli` only in v2.0; `confirmed_code` reserved for potential v2.1+). |

### 5.6 Scheduler Jobs (`skafferi.runtime`)

`skafferi serve` hosts `apscheduler` `AsyncIOScheduler` in the household IANA timezone (`01 §4.1`). Every job wrapper checks **both** `$SKAFFERI_HOME/DECOMMISSIONED` and `instance_state.state` before running (switching `serve` to tombstone mode if either is decommissioned, `01 §4.3`), acquires the turn lock for mutations, and records `poll_state` + `action_log`:

| Job ID | Cadence / Trigger | Mutates Cart? | Responsibilities |
|---|---|---|---|
| `poll_tick` | Every 10 m (`coalesce=True`, `max_instances=1`) | conditional (`stand_in` only) | Drives the cycle-gated polling state machine (§2.4): refreshes `cart`, `orders`, `slots`, `catalogue`, and `calendar` ONLY when each task's `poll_state.next_due_at <= now` and not in `QuietHours` / `AuthOrWafHalted`. **Under the turn lock**, runs `detect_human_edits()` into `human_cart_edits`, runs `budget_watch`, and applies strong-`item_sku` sold-out `stand_in`s via `apply_cart` (never weak similarity!). |
| `deadline_guard` | Cycle-anchored (`cutoff - 12h` and `cutoff - 1h`) | fallback only | Inspects persisted `poll_state` `plan_owed` / `sync_owed` flags (`F4`/`F5`); if an owed plan failed (`F1`/`F5`), runs deterministic dinner fallback (`MealsService.run_deterministic_fallback_plan`) + `apply_cart(source="compose")` and pushes an alert (`F4`). The delivery it prepares for comes from `services/delivery.py`: the override, the slot the household picked, the planned cycle, or the usual rhythm, never a day when nobody eats at home. Within 4 h of the cutoff it also makes a cart that was never composed, was lost with a cancelled order, or no longer matches the plan, and plans dinners only from the delivery day on. A failure is pushed to the household once per cycle. A paid order holding something a hard rule forbids, and a dinner the moved delivery misses, are pushed too. A delivery day stated in `build_cart` is kept until a slot is picked. If a paid order lacks food for a planned dinner, the household is told while the order can still be changed. At `cutoff - 1h`, re-asserts slot reservation (preserving human choice) and pushes 1h `time_sensitive` reminder. |
| `reconcile` | Daily `20:00` local (acts when an unsettled order crosses `occurred_on + 3d`) | no | Deterministic post-delivery settlement (`F20`): settles `purchase_event`, runs `RetroService.settle_delivery` (`reconciliations`, `implicit_signals`, `retro_scorecards`), queues miss questions. |
| `daily` | Daily `06:00` local | no | Prunes expired `mcp_idempotency` (>7d) and old `action_log` rows; refreshes calendar presence; runs continuous provenance-guarded re-bootstrapping (`F21`, never reclassifying `kind='receipt'` or overwriting `Provenance.STATED`). |
| `enrich` | Daily `03:30` local (when `[enrichers.kassal] enabled = true`) | no | Runs prioritized Kassal.app GTIN -> EU-14 allergen & offer enrichment (`lane="background"`, §3.2) and revokes affected `household_trusted_sku` rows on allergen changes. |
| `cookbook` | Every 15 m during `active_hours` (when `DinnerPages` probed `ok`) | no | Settles upcoming menus and syncs store dinner pages (`ours`/`theirs`/`gone` human primacy, `KEEP_DAYS_AFTER = 2`). |
| `inbox_dispatch` | Every 10 m during `active_hours` | no | Runs `NotifyGate` over `inbox_items`: respects 45 m `client_url_template` hold (bypassed within `late_hours`), enforces F2 7-day per-cause error dedup, quiet hours, and `max_per_day`. |
| `dinner_and_thaw` | Daily at `(dinner_hour - 1):00` and `20:00` local | no | Marks yesterday cooked if there was food for it, pushes tonight's dinner (plus store dinner-page link if `provider_links=true`) and tomorrow's frozen-main thaw reminder (respecting `[notify.ha] dinner_service`). |
| `ask_daily` | Daily at `(dinner_hour - 1):30` local | no | Expires stale `questions`, pushes at most 1 open question/day with `expected_value_minor >= 2500` (25 NOK equivalent) or open `ASK` allergen confirmation. |

---

## 6. Local CLI (`skafferi.cli`) Below MCP & Sentinel Enforcement

`skafferi.cli` is the sole edge allowed to import `skafferi.config.write` (`limits-writer-cli-only`). Every interactive secret/limit mutation runs locally on the host or inside the container shell — structurally unreachable over MCP.

### 6.1 Complete Command Surface

| Command | Mutates | Notes & Contracts |
|---|---|---|
| `skafferi init [--home PATH]` | `$SKAFFERI_HOME` | Creates `0700` dirs (`secrets/`, `prompts/`, `run/`, `backups/`, `import/`), writes starter `config.toml` (`0600`, `enabled = true`, `max_cart_amount` commented out for fail-closed ceiling), initializes `skafferi.db` (`001_initial.sql`). |
| `skafferi config check` | no | Validates `config.toml`, `0700`/`0600` ownership/mode, required secret presence (never prints values), `PRECEDENCE`, `allowed_link_schemes`, and provider `api_version` + host allowlists. |
| `skafferi config show` | no | Prints resolved non-secret config with provenance source for each knob. |
| `skafferi limits show` | no | Prints live `[limits]` from `config.toml` (fail-closed status if absent/invalid). |
| `skafferi limits enable` / `skafferi enable` | `config.toml` | Sets `[limits] enabled = true` and clears `halted_reason`. Requires local TTY unless `--yes`. Atomic `tomlkit` + `fsync` + `os.replace`. Fails cleanly if `config.toml` is mounted read-only (`01 §3.3`). |
| `skafferi limits disable --reason TEXT` / `skafferi kill [--reason TEXT]` | `config.toml` | Immediate kill switch (`enabled = false`, `halted_reason = TEXT`). Takes effect on the next mutation without restarting `skafferi serve` (stat-cached live re-read, `01 §3.3`). |
| `skafferi limits set <key> <value>` | `config.toml` | Updates `max_cart_amount` (decimal string), `max_line_quantity`, `max_mcp_calls_per_minute`, or `max_mcp_mutations_per_minute`. Local TTY unless `--yes`. |
| `skafferi limits apply-suggested PATH` | `config.toml` | Validates and applies `import/<stamp>/limits.suggested.toml` emitted by `skafferi import-v1` (`02 §4.4`). |
| `skafferi token create --label TEXT --scope <scope> [--ttl-days N] [--out-file PATH]` | `api_tokens` | Mints `skafferi_mcp_<43-char-base64url>`, stores ONLY SHA-256 hash in `api_tokens` bound to `config.household.id`, prints raw token once (or writes `0600` file). |
| `skafferi token list` / `skafferi token revoke <token_id>` | no / `api_tokens` | Lists active/revoked metadata (never hashes) or stamps `revoked_at = now`. |
| `skafferi auth set <secret_name>` | `secrets/<name>` | Reads secret from TTY `getpass` or stdin (never a CLI positional arg, keeping secrets out of shell history and `/proc/<pid>/cmdline`), writes `0600` regular file under `$SKAFFERI_HOME/secrets/`. |
| `skafferi auth test [--provider <key>]` | `poll_state` | Runs non-mutating `ProviderHandle.verify_auth()` (`GET /api/v1/orders/` for Oda; API check for Kassal) and clears `AuthOrWafHalted` on success. |
| `skafferi auth probe [--provider <key>]` | `poll_state` | Runs live capability smoke test (e.g. Oda `dinner_lists` / `dinner_cart_groups`, `00 §2.4`) and persists results to `poll_state`. |
| `skafferi household apply [--dry-run] [--file PATH]` | DB (`household_toml`) | Diffs and applies `$SKAFFERI_HOME/household.toml`, setting `effective_until = now` on removed file-sourced rows without touching MCP/CLI rows, and updates `household_setting(key='household_toml_sha256')` (`01 §3.4`). |
| `skafferi receipt import PATH --store <store_key> [--dry-run]` | DB (`purchase_event`) | Ingests Trumf/Rema/Coop receipt exports as `kind='receipt'`, `stock_only` (§3.2). |
| `skafferi import-v1 SOURCE_DB [--dry-run] [--replace] [--household-id ID] [--migrate-tokens] [--skip-corrupt-null-pks]` | DB + `import/` | Executes one-way `02 §4` migration (refuses while `run/serve.lock` is held). |
| `skafferi replay [--from DATE] [--to DATE] [--mode staples\|oracle] [--archetype NAME] [--json]` | no | Runs zero-leak replay harness (`03`) over migrated history or `skafferi-fixture` archetypes. |
| `skafferi run <job_name> [--dry-run]` | varies (turn lock) | Executes one scheduler job (`poll_tick`, `deadline_guard`, `reconcile`, `daily`, `enrich`, `cookbook`, `inbox_dispatch`) synchronously under the turn lock. |
| `skafferi serve` | runtime | Acquires `run/serve.lock` (exit 75 if held), starts scheduler + MCP Streamable HTTP + `/health`, or enters tombstone mode if decommissioned (`01 §4.1`–`§4.3`). |
| `skafferi mcp stdio [--scope <profile>]` | varies (turn lock) | Runs in-process MCP server over stdio (coexists with `serve` via WAL + turn lock). |
| `skafferi mcp --remote URL [--token-file PATH]` | remote | Hardened stdio-to-Streamable-HTTP bridge (§5.4). |
| `skafferi status [--json]` / `skafferi card <kind> [--date D] [--recipe-id ID] [--html]` / `skafferi log [--limit N]` / `skafferi healthcheck` | no | Local inspection, terminal card output, `action_log` viewer, container healthcheck (`01 §4.7`). |
| `skafferi safety trust <sku_id> --eu14 CODE` / `skafferi safety trust --from-import PATH` / `skafferi safety rule-relax <rule_id>` | DB (`local_cli`) | Independently authenticated local TTY commands for human allergen label checks (`household_sku_allergen`), trust grants (`household_trusted_sku`), and hard-rule relaxations (`02 §1.8`). |
| `skafferi amend <order_ref> ...` | provider + DB (`local_cli`) | Local post-checkout item removal (`Amend`, never exposed on ordinary MCP). |
| `skafferi export --to PATH` / `skafferi decommission --moved-to TEXT` / `skafferi decommission status` / `skafferi reactivate --instance-id ID` / `skafferi version` | backup / sentinel | Lifecycle and migration commands (`01 §4.3`). |

### 6.2 Sentinel Enforcement & Standard Exit Codes

Both markers (`instance_state.state = 'decommissioned'` in SQLite AND `$SKAFFERI_HOME/DECOMMISSIONED` TOML file, `01 §4.3`) are enforced uniformly:

* **Exit codes:**
  * `0`: success
  * `1`: runtime/provider error
  * `2`: invalid CLI usage / arguments
  * `75` (`EX_TEMPFAIL`): `run/serve.lock` already held by another `skafferi serve` process
  * `78` (`EX_CONFIG`): installation is decommissioned, config/permissions invalid, or `import-v1` refused overwrite without `--replace`
* **CLI allowlist while decommissioned:** ONLY `skafferi decommission status`, `skafferi export --to PATH` (opens DB `mode="ro"`), `skafferi reactivate --instance-id ID`, and `skafferi version` execute. Every other CLI command (including `skafferi run`, `skafferi mcp stdio`, `skafferi import-v1`, `skafferi limits`) exits `78` printing `moved_to_hint` before opening the database read-write.
* **Server & service enforcement:** `skafferi.store.open_database(mode="rw")` raises `DecommissionedError`; `skafferi serve` starts in tombstone mode (`/health` returns `{"status": "decommissioned"}`, zero MCP tools, zero scheduler jobs); `ServiceGuards` re-stats `$SKAFFERI_HOME/DECOMMISSIONED` after acquiring the turn lock before every mutation.

---

## 7. Resolved Design Decisions

1. **HTTP `mcp_read` token scope — Locked:** Included in `02 §3.2` `api_tokens.scope` CHECK.
2. **Honest User-Agent — Locked:** The honest UA is verified against Oda by the operator; never fall back to UA spoofing.
3. **v1 tool aliases — Locked:** Dropped for v2.0; assistant prompts use v2 canonical tool names directly.
4. **Receipt importer format scope for v2.0 — Locked:** Trumf/Rema/Coop JSON/CSV file import via `skafferi receipt import`; live third-party receipt APIs deferred.
5. **Human confirmation surface for v2.0 — Locked:** Local CLI only (`skafferi safety trust`, `skafferi safety rule-relax`, `skafferi amend`); out-of-band confirmation codes deferred to v2.1+.
