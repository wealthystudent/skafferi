# skafferi-oda

Oda store provider for [skafferi](https://github.com/wealthystudent/skafferi). It reads your Oda catalog, order history, delivery slots, recipes, and cart, and syncs cart lines planned by `skafferi`. It never checks out or pays.

Alpha software.

## Official Oda MCP vs. `skafferi-oda`

Oda now runs an **official remote MCP server** at [`https://oda.com/mcp`](https://oda.com/mcp) (OAuth sign-in, 25 tools plus category tree for product search, recipes, saved lists, orders, delivery slots, and cart management; no checkout; governed by [Oda's MCP Developer Terms](https://oda.com/no-en/legal/mcp-developer-terms/)).

- **If you only want an AI assistant to search Oda, browse recipes/orders, pick slots, and edit your cart directly,** connect Oda's official MCP at `https://oda.com/mcp` in Claude, ChatGPT, Gemini, or Cursor.
- **`skafferi` solves a different layer:** deterministic pantry & burn-rate tracking, budget ceilings enforced below the AI, human-edit preservation, EU-14 allergen gating, visual HTML cards, and closed-loop learning from delivered orders.
- **Current status of `skafferi-oda`:** This provider has **not yet been migrated** to Oda's official OAuth MCP interface. It currently authenticates with your Oda email and password against the private web API behind `oda.com`.

## Read this before you use it

- **Unofficial web API:** Automated access via Oda's private web API may violate Oda's website terms, can break whenever Oda changes its site, and could put your account at risk. Use it at your own risk.
- **Migration under evaluation:** Moving `skafferi-oda` onto Oda's official OAuth MCP interface is being evaluated against [Oda's MCP Developer Terms](https://oda.com/no-en/legal/mcp-developer-terms/) (including its rules on catalog/price caching and brand naming) so no password storage or private web API calls are required.
- **Local credentials:** Credentials are stored as `0600` files under `$SKAFFERI_HOME/secrets/` and sent only to `oda.com`.
- **Polite client:** Sends an honest User-Agent, enforces hard rate limits and request budgets, and stops cleanly on bot challenges instead of attempting bypasses.

## Install

Not on PyPI yet. Install from a checkout of the repository:

```bash
pip install ./packages/skafferi ./packages/skafferi-oda
skafferi init --store oda --locale nb --currency NOK
skafferi auth set oda_email
skafferi auth set oda_password
skafferi auth test
```

## Allergen data

Allergen information from Oda is third-party data and may be wrong or missing. Oda presents it as informational only. `skafferi` is not a medical or food safety device. Always read the physical package.

## Disclaimer

Not affiliated with, endorsed by, or sponsored by Oda Norway AS or Oda Group.

Licensed under Apache-2.0.
