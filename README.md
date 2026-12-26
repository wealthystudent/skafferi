<div align="center">

# skafferi

**Self-hosted, deterministic grocery planning for one household — driven by any AI assistant over MCP.**

[![CI](https://github.com/wealthystudent/skafferi/actions/workflows/ci.yml/badge.svg)](https://github.com/wealthystudent/skafferi/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776ab?style=flat)](https://www.python.org/downloads/)
[![MCP Compatible](https://img.shields.io/badge/MCP-compatible-10b981?style=flat)](https://modelcontextprotocol.io)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue?style=flat)](LICENSE)

[Why skafferi](#why-skafferi) · [Quickstart](#try-it-offline-in-60-seconds) · [Connect AI](#connect-any-ai-assistant-mcp) · [T3 + Oda Setup](#opinionated-setup-t3-code--oda) · [Store Providers](#store-providers) · [Safety](#allergen-safety)

<br>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/how-it-works-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/how-it-works-light.svg">
  <img src="docs/assets/how-it-works-light.svg" alt="How skafferi works: AI assistant over scoped MCP to deterministic local Python and SQLite core with CLI-only guardrails, syncing to pluggable store providers without ever checking out" width="100%">
</picture>

</div>

---

`skafferi` tracks what your household actually eats, what is left in the cupboard, your budget, and your allergen rules — and keeps your grocery cart in sync. Deterministic Python does the planning; your favorite AI assistant chats with it over [MCP](https://modelcontextprotocol.io) to pick dinners, read fridge photos, and answer questions.

**It never checks out or pays. You always review and place the order yourself.**

> **Status:** Alpha. One maintainer, no stable release yet, and the database schema or config may still change without a migration path.

## Why skafferi?

- **Deterministic math, conversational UI** — Pure Python and SQLite compute burn rates, stock decay, budget headroom, and cart diffs reproducibly (zero LLM in the planning math). Your AI handles what LLMs are good at: choosing meals, adapting recipes, and chatting with the household.
- **Your edits always win** — Remove an item or change a quantity in your store's app and `skafferi` remembers (`cart_baseline`). Sync only adjusts its own past additions, never yours.
- **Guardrails the AI can't touch** — Spending ceilings, the kill switch, scoped MCP tokens, allergen trust, and relaxing or closing hard allergen rules live in `config.toml` and the local CLI. They are structurally unreachable over MCP.
- **Store-agnostic & local-first** — Core never imports a store provider package. Plug in a store provider, optional allergen enrichers, standard ICS/CalDAV calendars, and webhook push alerts (`ntfy` or Home Assistant). One SQLite file, with automatic daily WAL-safe backups when running `skafferi serve`.

## Try it offline in 60 seconds

Requires **Linux or macOS** and **Python 3.12+** (or [uv](https://docs.astral.sh/uv/)). No store account or network access is required after installation. `--demo` seeds 40 weeks of synthetic order history, recipes, four planned dinners, and a synced cart using the offline fixture store.

```bash
git clone https://github.com/wealthystudent/skafferi
cd skafferi
python3.12 -m venv .venv
.venv/bin/pip install ./packages/skafferi ./packages/skafferi-fixture

export SKAFFERI_HOME="$PWD/skafferi-home"
.venv/bin/skafferi init --store fixture --locale en --demo
.venv/bin/skafferi preflight
.venv/bin/skafferi card week
.venv/bin/skafferi card stock_check
.venv/bin/skafferi card cart_summary
```

*(Omit `--demo` if you want an empty database. UI labels follow `--locale`; the synthetic fixture catalog uses Norwegian product and recipe names.)*

## Connect any AI assistant (MCP)

Point any MCP client (T3 Code, Claude, Cursor, etc.) at `skafferi mcp stdio`:

```json
{
  "mcpServers": {
    "skafferi": {
      "command": "/path/to/skafferi/.venv/bin/skafferi",
      "args": ["mcp", "stdio", "--scope", "mcp_default"],
      "env": { "SKAFFERI_HOME": "/path/to/skafferi-home" }
    }
  }
}
```

Give each client or scheduled job the smallest scope it needs:

| Scope | Tools | Best for |
|---|---:|---|
| `mcp_read` | 12 | Strictly read-only inspection (cart, dinners, situation, search) |
| `mcp_default` | 16 | Everyday chat: swap/edit dinners, edit cart lines, update pantry, record rules |
| `mcp_plan` | 17 | Scheduled weekly dinner planning job |
| `mcp_retro` | 9 | Scheduled weekly retrospective (no cart access) |
| `mcp_chat` | 32 | Full household assistant (adds fridge-photo stock check, inbox, open orders, lessons) |
| `mcp_full` | 34 | Everything above |

No scope can change spending caps, toggle the kill switch, manage tokens, grant allergen trust, or relax/close hard allergen rules (MCP can still add or tighten household rules). Ready-to-use assistant prompts are included in [`examples/prompts/`](examples/prompts/) ([English](examples/prompts/household-assistant.en.md) · [Norwegian](examples/prompts/household-assistant.nb.md)).

For always-on servers or remote clients, `skafferi serve` runs the background scheduler, daily backups, and the same MCP tools over Streamable HTTP with scoped bearer tokens. See [docs/OPERATIONS.md](docs/OPERATIONS.md).

## Opinionated setup: T3 Code + Oda

`skafferi` works with any MCP client and any store provider. If you want an approachable, real-world household setup you can copy directly, see the **[T3 Code + skafferi Setup Guide](docs/T3-SETUP.md)**:

- **One dedicated T3 Code project** (a separate folder with `AGENTS.md` copied from [`examples/prompts/`](examples/prompts/)) — keeps household grocery chats cleanly separated from coding projects.
- **Visual inline cards & one-tap questions** — week plans, recipes, swap pickers, stock checks, and cart summaries rendered cleanly right inside chat.
- **Fridge-photo stock check** — snap photos of your fridge/pantry before cutoff and confirm items in two quick steps.
- **Three quiet weekly schedules** — weekly dinner plan, pre-cutoff reminder, and post-delivery retro that stay silent whenever nothing needs your attention.
- **Hardened local Docker Compose** — runs `skafferi serve` on loopback with scoped bearer tokens and `docker compose exec -T` bridging.

## Store providers

The `skafferi` core never imports a store provider package (enforced by `import-linter`). Stores and enrichers plug in as separate packages via the `skafferi.providers` entry point:

| Package | Role |
|---|---|
| `skafferi` | Core planning engine, SQLite store, CLI, HTML cards, and MCP server. |
| `skafferi-fixture` | Offline store with synthetic data for demos, replay benchmarks, and tests. |
| `skafferi-oda` | [Oda](https://oda.com) (Norway) store provider. **Unofficial web API** — see below. |
| `skafferi-kassal` | Optional EU-14 allergen & GTIN enricher via [Kassal.app](https://kassal.app) (needs your own API key). |

Want to connect another online grocer (Picnic, Ocado, Mathem, Meny, REMA, Instacart, etc.)? See **[Building a Store Provider](docs/PROVIDERS.md)** or open a [Store Provider proposal](https://github.com/wealthystudent/skafferi/issues/new?template=store_provider.yml).

### About Oda and Oda's official MCP

Oda now operates an **official remote MCP server** at [`https://oda.com/mcp`](https://oda.com/mcp) (OAuth sign-in, 25 tools plus category tree for product search, recipes, saved lists, orders, delivery slots, and cart management; no checkout; governed by [Oda's MCP Developer Terms](https://oda.com/no-en/legal/mcp-developer-terms/)).

- **How they differ:** Oda's official MCP lets an AI search Oda, browse recipes/orders, pick slots, and edit your cart directly. `skafferi` adds the stateful household layer on top of a store — burn-rate tracking, pantry state, CLI-enforced budget ceilings, human-edit preservation, EU-14 allergen gating, visual cards, and closed-loop learning.
- **Current `skafferi-oda` status:** `skafferi-oda` has **not yet been migrated** to Oda's official OAuth MCP interface. Today it still authenticates with your Oda email and password against the unofficial web API behind `oda.com`. Automated access via the private web API may violate Oda's website terms and can break whenever Oda changes its site — use it at your own risk. Moving `skafferi-oda` onto Oda's official OAuth MCP interface is being evaluated against Oda's MCP Developer Terms (including its caching and naming rules). See [`packages/skafferi-oda/README.md`](packages/skafferi-oda/README.md).

## Guardrails, config & deployment

Everything lives in one directory, `$SKAFFERI_HOME` (default `~/.local/state/skafferi`): `config.toml`, `skafferi.db`, and `secrets/` (`0600` files managed via `skafferi auth set <name>`).

High-trust controls are **local CLI only** and prompt for confirmation (`skafferi kill` halts store, cart, and plan mutations while allowing local conversation notes and inbox bookkeeping):

```bash
skafferi limits set max_cart_amount 2500.00
skafferi kill --reason "traveling"
skafferi enable
skafferi safety trust <sku_id> --eu14 peanuts --level free
```

Docker Compose, systemd, TLS/Tailscale exposure, ICS/CalDAV calendars, `ntfy`/Home Assistant webhooks, and backups are documented in **[docs/OPERATIONS.md](docs/OPERATIONS.md)**.

## Development

```bash
uv sync --all-packages
make check              # lock, ruff format/lint, strict mypy, import-linter, determinism, pytest
uv build --all-packages
```

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/spec/](docs/spec/README.md), and [CONTRIBUTING.md](CONTRIBUTING.md).

## Allergen safety

`skafferi` is **not** a medical device and **not** a food safety device. It can help you filter products based on allergen rules you configure, but it can be wrong.

- Allergen data comes from third parties (your store provider and optionally Kassal.app) and may be wrong, incomplete, or out of date. Both Oda and Kassal.app present their allergen data as informational only.
- Recipes and ingredients change. A product that was safe last week may not be today.
- **Always read the physical package before you eat or serve anything.**

You use `skafferi` at your own risk. See [LICENSE](LICENSE) for the warranty disclaimer.

## Disclaimer & License

`skafferi` is an independent project and is not affiliated with, endorsed by, or sponsored by Oda Norway AS, Oda Group, Kassal.app, or T3 Code. Product and company names belong to their respective owners.

Licensed under [Apache-2.0](LICENSE). See [NOTICE](NOTICE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
