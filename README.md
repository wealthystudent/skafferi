# skafferi

skafferi plans a household's weekly groceries. It tracks what you use, what is in the cupboard, your budget and your allergen rules, and keeps a store cart in sync. Deterministic Python does the planning. An AI assistant of your choice talks to it over [MCP](https://modelcontextprotocol.io) to pick dinners and answer questions.

It never checks out or pays. You always place the order yourself.

## Who it is for

Self hosters who are comfortable with a terminal, run their own AI assistant, and want help with the weekly shop. Today it is built around Norwegian online grocery (Oda) and Norwegian or English text.

## Status

Alpha. One maintainer, no stable release, and the database schema and config may change without a migration path. Expect rough edges.

## Stores

| Package | What it does |
|---|---|
| `skafferi` | Core engine, SQLite store, CLI and MCP server. No store client. |
| `skafferi-fixture` | Offline store with synthetic data. Good for trying it out and for tests. |
| `skafferi-oda` | [Oda](https://oda.com) store provider. **Unofficial**, see below. |
| `skafferi-kassal` | Optional EU-14 allergen and barcode data from [Kassal.app](https://kassal.app). Needs your own API key. |

**About the Oda provider.** Oda now offers an [official MCP server](https://oda.com/mcp) with [developer terms](https://oda.com/no-en/legal/mcp-developer-terms/). `skafferi-oda` has not yet been migrated to that interface. It still logs in with your Oda email and password through the unofficial web API behind the Oda website. Automated access via the private web API may violate Oda's website terms and can break whenever Oda changes its site. Use it at your own risk.

## Requirements

- Linux or macOS
- Python 3.12 or newer
- [uv](https://docs.astral.sh/uv/) for development, or plain `pip`
- Docker, if you want to run it in a container

## Quickstart (offline demo)

This uses the fixture store with synthetic data, so no store account or network is needed. skafferi is not on PyPI yet, so install from a checkout.

```bash
git clone https://github.com/wealthystudent/skafferi
cd skafferi
python3 -m venv .venv
.venv/bin/pip install ./packages/skafferi ./packages/skafferi-fixture

export SKAFFERI_HOME="$PWD/skafferi-home"
.venv/bin/skafferi init --store fixture --locale en --demo
.venv/bin/skafferi preflight
.venv/bin/skafferi card week
.venv/bin/skafferi card stock_check
.venv/bin/skafferi card cart_summary
```

`--demo` seeds 40 weeks of synthetic order history, recipes, four planned dinners, and a synced cart so every command and MCP tool works immediately. Omit `--demo` if you want an empty database.

## Setup for your own household (Oda)

```bash
.venv/bin/pip install ./packages/skafferi ./packages/skafferi-oda
export SKAFFERI_HOME="$HOME/.local/state/skafferi"
.venv/bin/skafferi init --store oda --locale nb --currency NOK
.venv/bin/skafferi auth set oda_email
.venv/bin/skafferi auth set oda_password
.venv/bin/skafferi limits set max_cart_amount 3500.00
.venv/bin/skafferi preflight
.venv/bin/skafferi run poll_tick
```

skafferi runs standalone with no Home Assistant dependency. Calendars use standard ICS or CalDAV feeds, and push notifications are optional via webhook (`ntfy` or Home Assistant webhook) or Home Assistant notify. Daily WAL-safe SQLite backups are written automatically to `$SKAFFERI_HOME/backups/`.

## Use it from an AI assistant (MCP over stdio)

Point your MCP client at the `skafferi` command. Most clients take a config like this:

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

Pick the smallest scope that does the job:

| Scope | For |
|---|---|
| `mcp_read` | Read only. Cart, dinners, situation, search. No writes. |
| `mcp_default` | Everyday use. 15 tools to plan dinners, edit the cart and record household rules. |
| `mcp_plan` | A scheduled weekly planning job. |
| `mcp_retro` | A scheduled weekly review job. No cart access. |
| `mcp_chat` | A full household chat assistant. |
| `mcp_full` | Everything above. |

No scope can change spending limits, the kill switch, tokens, allergen trust or hard allergen rules. Those are local CLI only. [`examples/prompts/household-assistant.nb.md`](examples/prompts/household-assistant.nb.md) is an example assistant prompt (Norwegian).

For remote clients, `skafferi serve` runs the same tools over Streamable HTTP with scoped bearer tokens. See [docs/OPERATIONS.md](docs/OPERATIONS.md).

## Configuration

Everything lives in one directory, `$SKAFFERI_HOME` (default `~/.local/state/skafferi`):

- `config.toml`: household, provider, limits, polling, calendar, notifications and MCP settings
- `skafferi.db`: SQLite database
- `secrets/`: one `0600` file per secret, set with `skafferi auth set <name>`

Spending ceilings and the kill switch can only be changed from the CLI:

```bash
skafferi limits set max_cart_amount 2500.00
skafferi kill --reason "away"
skafferi enable
```

## Deploy

Docker Compose and systemd setups, tokens, calendars, notifications and backups are in [docs/OPERATIONS.md](docs/OPERATIONS.md).

## Development

```bash
uv sync --all-packages
make check              # lock, format, lint, types, import contracts, determinism, tests
uv build --all-packages
```

[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) gives the overview and [docs/spec/](docs/spec/README.md) has the detailed design. See [CONTRIBUTING.md](CONTRIBUTING.md).

## Allergen safety

skafferi is not a medical device and not a food safety device. It can help you avoid products with allergens you have told it about, but it can be wrong.

- Allergen data comes from third parties (the store and Kassal.app) and may be wrong, missing or out of date. Kassal.app and Oda both describe their allergen data as informational only.
- Products and recipes change. A product that was safe last week may not be today.
- **Always read the physical package before you eat or serve anything.**

You use skafferi at your own risk. See the Apache-2.0 license for the warranty disclaimer.

## Disclaimer

skafferi is an independent project. It is not affiliated with, endorsed by, or sponsored by Oda Norway AS, Oda Group, or Kassal.app. Product and company names belong to their owners.

## License

[Apache-2.0](LICENSE). See [NOTICE](NOTICE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
