# Architecture

skafferi is a deterministic grocery planning engine with a hardened MCP surface. An AI assistant chooses meals and interprets what the household says. Deterministic Python calculates consumption, inventory, budgets, cart diffs and learning.

The detailed design is in [docs/spec/](spec/README.md).

## Invariants

- **No checkout.** No provider or tool can check out or pay. The transport layer blocks checkout and payment paths.
- **Human cart edits win.** skafferi tracks what it added (`cart_baseline`). Anything a person removed stays removed and any quantity a person set stands. Sync only withdraws its own past additions.
- **No LLM in the deterministic path.** Burn rates, budget trimming, cart merging, substitution, policy filtering, stock decay, slot choice and replay are reproducible.
- **No ambient clock or randomness in engines.** Engines get explicit dates and clocks. `ruff`, `import-linter` and an AST check enforce it.
- **Limits live below the agent.** Spending ceilings, the kill switch, tokens, allergen trust and hard rule relaxation live in `config.toml` and the local CLI. They are unreachable over MCP.
- **Allergens fail safe.** Unknown allergen data on a new product means ask, never include. Weak matches can tighten a block, never clear one.
- **Precision over recall.** An unwanted line costs more trust than a missed staple.
- **No bypasses.** No CAPTCHA, WAF or OTP bypasses, and an honest User-Agent with hard rate limits.
- **Generic, then parameterised.** No household specific habits, brands or products in code.

## Packages

| Package | Role |
|---|---|
| `skafferi` | Core: domain engines, SQLite store, config, HTTP transport, provider protocols, services, CLI, MCP server, calendar and notifier adapters, HTML cards. No store client. |
| `skafferi-oda` | Oda store provider (unofficial). |
| `skafferi-kassal` | Optional Kassal.app allergen and GTIN enricher. |
| `skafferi-fixture` | Offline store and synthetic replay archetypes. |

Providers are found through the `skafferi.providers` entry point group and may only import `skafferi.identity`, `skafferi.providers`, `skafferi.transport` and `skafferi.clock`.

## Layers

`import-linter` enforces this order. Each layer may only import layers below it.

```text
__main__ > app > cli | mcp | runtime > cards > services
  > store | providers | calendar | notify > transport | config | locale > clock
  > replay > cart_sync | learning > composer > consumption | inventory | meals
  > presence > identity
```

Everything from `replay` down is pure domain code with no I/O, no clock and no logging. Only `skafferi.transport` imports an HTTP client. Only the local CLI can write `config.toml`.

## Data

One SQLite database per `$SKAFFERI_HOME`, `STRICT` tables, money in integer minor units, quantities typed by dimension. Policies, prices and rules are effective dated so replay never sees the future.
