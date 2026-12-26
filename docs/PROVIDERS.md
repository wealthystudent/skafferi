# Building a Store Provider

The `skafferi` core never imports a store provider package (enforced automatically by `import-linter` in CI) and discovers store integrations through Python entry points (`skafferi.providers`).

If you want to connect `skafferi` to another online grocer (such as Picnic, Ocado, Mathem, Meny, REMA, Coop, Instacart, Kroger, or a local co-op), you can build a provider package using the narrow public provider API.

> **Current alpha note on secrets & config:** While store transport, catalog, history, cart, slots, and recipes are fully decoupled via entry points, `[provider.<store>]` config parsing (`config/model.py`) and provider secret scoping (`app/__init__.py`) currently wire credentials specifically for `oda` (and `kassal` for enrichers). A provider that needs login credentials or custom config keys currently requires a small core PR to register its config/secret schema — contributions generalizing this are very welcome.

---

## How providers plug in

A provider is a regular Python package (for example, `skafferi-mystore`) that:

1. Declares an entry point in `pyproject.toml` whose name matches `descriptor.store_key`:
   ```toml
   [project.entry-points."skafferi.providers"]
   mystore = "skafferi_mystore:provider"
   ```
2. Exports a `ProviderFactory` object with `api_version = PROVIDER_API_VERSION`, `descriptor: StoreDescriptor`, and `__call__(ctx: ProviderContext) -> ProviderHandle`:
   ```python
   from skafferi.identity.ids import StoreKey, StoreKind
   from skafferi.providers import (
       PROVIDER_API_VERSION,
       ProviderCapability,
       ProviderContext,
       ProviderHandle,
       StoreDescriptor,
   )

   DESCRIPTOR = StoreDescriptor(
       store_key=StoreKey("mystore"),
       kind=StoreKind.CART_STORE,
       display_name="My Store",
       currency="EUR",
       country_code="NL",
       locale="en",
       capabilities=frozenset({ProviderCapability.CATALOG, ProviderCapability.CART}),
       image_hosts=frozenset({"images.example.com"}),
       link_hosts=frozenset({"shop.example.com"}),
       cart_url="https://shop.example.com/cart",
       allowed_mutations=(("POST", "https://shop.example.com", r"^/api/cart/.*"),),
       forbidden_paths=(r"checkout", r"payment"),
   )

   class MyStoreProviderFactory:
       api_version: int = PROVIDER_API_VERSION
       descriptor: StoreDescriptor = DESCRIPTOR

       def __call__(self, ctx: ProviderContext, /) -> ProviderHandle:
           ...

   provider = MyStoreProviderFactory()
   ```
3. Imports **only** from `skafferi`'s narrow public provider API:
   - `skafferi.identity`
   - `skafferi.providers`
   - `skafferi.transport` (all HTTP traffic must flow through `skafferi.transport` — never import `httpx`/`requests` directly)
   - `skafferi.clock`

---

## Capability protocols

Providers implement only the protocols their store supports and declare them in `StoreDescriptor.capabilities` (`packages/skafferi/src/skafferi/providers/protocols.py`):

| Protocol | Capability flag | What it enables |
|---|---|---|
| `Catalog` | `CATALOG` | Product lookup, keyword search, and substitute suggestions |
| `History` | `HISTORY` | Past order list and line-item details (feeds burn-rate learning) |
| `Cart` | `CART` | Reading the live cart and setting slot-keyed absolute line quantities |
| *(with `Cart`)* | `RECIPE_CART_GROUPS` | Grouping cart lines by recipe (requires `Cart`) |
| `Slots` | `SLOTS` | Listing delivery windows/cutoffs and optionally reserving a slot |
| `Recipes` | `RECIPES` | Searching and loading store recipes |
| `DinnerPages` | `DINNER_PAGES` | Optional editable store meal lists |
| `Amend` | `POST_CHECKOUT_AMEND` | Optional post-checkout item removal (local CLI only, never MCP) |
| `Enricher` | `ENRICHER` | Non-store product enricher (e.g., GTIN / EU-14 allergen data like `skafferi-kassal`) |

You can also start with a **receipt-only** workflow — `skafferi.providers.FileReceiptHistory` supports importing physical-store receipts via `skafferi receipt import <path> --store <store>`.

---

## Safety & trust model

Provider entry points execute Python **in-process**, so operators should install only providers they trust. Within `skafferi`, `StoreDescriptor` and `skafferi.transport` enforce hard guardrails automatically:

- **No checkout or payment.** Declare checkout/payment URL patterns in `StoreDescriptor.forbidden_paths` and allowlist only the exact mutation endpoints in `StoreDescriptor.allowed_mutations`. Checkout is structurally blocked at the transport layer.
- **No CAPTCHA, WAF, or OTP bypasses.** Stop cleanly and surface `ProviderAuthError` / `ProviderTransientError` instead.
- **Strict FQDN allowlists.** Every external host (API, images, cart links) must be a normalized lowercase FQDN — no wildcards, IP literals, or `localhost`.
- **Use official APIs where available.** Prefer official OAuth/API/MCP interfaces over private website APIs whenever a store offers one, and respect the store's developer terms and rate limits.
- **Conservative allergen data.** Never infer "allergen-free" from missing fields; omit unknown claims so the core engine fails safe (`ASK`).

---

## Reference implementations

- **Minimal offline example:** [`packages/skafferi-fixture/`](../packages/skafferi-fixture/) — implements all core protocols cleanly against synthetic data with zero network calls.
- **Real store example:** [`packages/skafferi-oda/`](../packages/skafferi-oda/) — shows session handling, parsing, category mapping, and contract tests.
- **Enricher example:** [`packages/skafferi-kassal/`](../packages/skafferi-kassal/) — shows how to add EU-14 allergen and barcode enrichment without touching any store cart.
- **Full protocol spec:** [`docs/spec/04-providers-transport-mcp.md`](spec/04-providers-transport-mcp.md).

If you're planning a provider for a new grocery store, open a [Store Provider proposal](https://github.com/wealthystudent/skafferi/issues/new?template=store_provider.yml) so others using the same store can collaborate.
