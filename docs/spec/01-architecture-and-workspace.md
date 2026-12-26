# skafferi v2 Spec 01: Architecture, Workspace & Runtime

Implementation-ready specification of the `skafferi` v2 repository layout, package boundaries, import contracts, CI gate, `$SKAFFERI_HOME`, configuration and secret precedence, runtime and deployment, the headless card renderer, the pluggable `CalendarSource` and `Notifier` edges, and the headless notification deep-link design.

Companion spec: `02-identity-and-schema.md` owns domain types, enums and the SQLite DDL. Every module, enum and table name used here is defined there; the two documents are authored together and must stay consistent. v1 citations are relative to the v1 repository root (`v1:...`). Spec 00 invariants are cited as `00 §n.n`.

---

## 0. Scope, Spec Map & Conventions

### 0.1 Spec map

| Spec | Owns |
|---|---|
| `00` | v1 quirk and regression-invariant audit (F1 to F21). Read-only input. |
| `01` (this) | Workspace monorepo, module map, `import-linter` contracts, CI gate, `$SKAFFERI_HOME`, config and secrets, runtime, Docker and `systemd`, decommission sentinel, `skafferi.cards`, `CalendarSource`, `Notifier`, notification deep links. |
| `02` | `identity` domain types, enums, `Money`, `Quantity`, EU-14 allergens, `Reason`, unified purchases, complete `001_initial.sql`, table and column index, v1-to-v2 importer. |
| `03` | Deterministic engines: `presence`, `consumption`, `inventory`, `meals`, `composer`, `cart_sync`, `learning`, `replay` (math, pass order, budget, reconciliation). |
| `04` | `skafferi.transport`, provider protocols and `skafferi-oda` / `skafferi-kassal` / `skafferi-fixture`, services, hardened MCP profiles, CLI surface, scheduler jobs. |

> [!NOTE]
> Spec numbering is **locked** as above (`03` = deterministic engines + replay, `04` = transport, providers, services, MCP, CLI; resolved jointly with Spec 04 §0.1). Spec 00 remains an unmodified read-only audit input written against an earlier owning map: where 00 says `01` for schema, config or migration, read `01` + `02`; where it says `02` for engines, read `03`. Notification deep links are specified here in §8.

### 0.2 Normative words

**MUST**, **MUST NOT**, **SHOULD** are normative. Anything marked **USER DECISION PENDING** is not in v2.0 scope until signed off.

### 0.3 Global conventions

* Python 3.12+ only. `from __future__ import annotations` is not used (PEP 695/649 era code; runtime annotations are needed by the MCP schema generator).
* Code, identifiers, comments, docs: English. Household-facing strings: rendered only through `skafferi.locale` packs (`nb` default, `en`).
* Every instant crossing a module boundary is a timezone-aware `datetime` in UTC. Every local calendar day is a `date` interpreted in the household timezone. Conversion happens at edges only.
* Domain code receives time as explicit parameters (`on: date`, `now: datetime`). It never reads a clock (00 §1.7).

---

## 1. `uv` Workspace Monorepo

### 1.1 Repository layout

```text
skafferi-v2/
├── LICENSE                      # Apache-2.0 full text
├── NOTICE                       # "skafferi, Copyright <year> The skafferi authors" + third-party notices
├── README.md
├── pyproject.toml               # virtual workspace root (no [project]); tool config lives here
├── uv.lock                      # single lock for the whole workspace
├── Makefile                     # `make check` = the CI gate (§1.7)
├── Dockerfile                   # §4.4
├── compose.example.yaml         # §4.5
├── deploy/
│   └── systemd/skafferi.service     # §4.6
├── tools/
│   ├── check_determinism.py     # AST gate (§2.4); not shipped in wheels
│   └── schema_index.py          # regenerates the table/column index in Spec 02 §3.3
├── docs/
│   ├── ARCHITECTURE.md
│   ├── OPERATIONS.md
│   └── spec/00..04-*.md
├── .github/workflows/ci.yml     # §1.7
└── packages/
    ├── skafferi/                    # core: engines, store, services, MCP, CLI, cards. Zero store clients.
    │   ├── pyproject.toml
    │   ├── src/skafferi/
    │   │   ├── __init__.py      # __version__ only
    │   │   ├── __main__.py      # `python -m skafferi` -> skafferi.app.main()
    │   │   ├── py.typed
    │   │   ├── app/             # composition root
    │   │   ├── cli/  mcp/  runtime/
    │   │   ├── cards/
    │   │   ├── services/
    │   │   ├── store/           # sqlite, migrations/001_initial.sql, repositories, v1_import/
    │   │   ├── providers/       # Store/Enricher protocols, ProviderContext, registry (entry points)
    │   │   ├── calendar/  notify/
    │   │   ├── transport/  config/  locale/
    │   │   ├── clock.py
    │   │   └── identity/ presence/ consumption/ inventory/ meals/
    │   │       composer/ cart_sync/ learning/ replay/
    │   └── tests/
    ├── skafferi-oda/                # Oda provider (auth, cart, recipes, Dine middager, slots, amend, dept map)
    │   ├── pyproject.toml
    │   ├── src/skafferi_oda/
    │   └── tests/               # contract tests against anonymised payload fixtures
    ├── skafferi-kassal/             # Kassal.app official-API enricher (EU-14, GTIN)
    │   ├── pyproject.toml
    │   ├── src/skafferi_kassal/
    │   └── tests/
    └── skafferi-fixture/            # offline demo & replay provider + synthetic irregular-cadence archetypes
        ├── pyproject.toml
        ├── src/skafferi_fixture/    # data/*.json (synthetic, seeded generator; never real history)
        └── tests/
```

Distribution names use dashes (`skafferi-oda`); import names use underscores (`skafferi_oda`). The `skafferi` core distribution never depends on any provider distribution.

### 1.2 Root `pyproject.toml` (virtual workspace)

```toml
# pyproject.toml (workspace root; not a package)
[tool.uv]
package = false
required-version = ">=0.5"

[tool.uv.workspace]
members = ["packages/*"]

[tool.uv.sources]
skafferi = { workspace = true }
skafferi-oda = { workspace = true }
skafferi-kassal = { workspace = true }
skafferi-fixture = { workspace = true }

[dependency-groups]
dev = [
  "skafferi", "skafferi-oda", "skafferi-kassal", "skafferi-fixture",
  "ruff>=0.8",
  "mypy>=1.13",
  "pytest>=8.3",
  "pytest-asyncio>=0.24",
  "pytest-socket>=0.7",
  "hypothesis>=6.112",
  "import-linter>=2.1",      # `containers` + `exhaustive` on layers contracts
  "respx>=0.21",             # httpx mocking for transport/provider contract tests
]

[tool.ruff]
target-version = "py312"
line-length = 100
src = ["packages/skafferi/src", "packages/skafferi-oda/src", "packages/skafferi-kassal/src", "packages/skafferi-fixture/src"]

[tool.ruff.lint]
select = ["E", "W", "F", "I", "B", "UP", "SIM", "RUF", "DTZ", "S", "PT", "TID", "PERF", "C4", "PIE", "RET"]
ignore = ["S101"]            # asserts allowed in tests only (see per-file-ignores)

[tool.ruff.lint.per-file-ignores]
"packages/*/src/**" = []
"packages/*/tests/**" = ["S101", "S105", "S106", "TID251"]
"packages/skafferi/src/skafferi/clock.py" = ["TID251"]
"packages/skafferi-fixture/src/**" = ["TID251"]

[tool.ruff.lint.flake8-tidy-imports.banned-api]
"datetime.datetime.now".msg = "Use an injected skafferi.clock.Clock (00 §1.7)."
"datetime.datetime.utcnow".msg = "Use an injected skafferi.clock.Clock (00 §1.7)."
"datetime.datetime.today".msg = "Use an injected skafferi.clock.Clock (00 §1.7)."
"datetime.date.today".msg = "Pass `on: date` explicitly (00 §1.7)."
"time.time".msg = "Use an injected skafferi.clock.Clock."
"time.time_ns".msg = "Use an injected skafferi.clock.Clock."
"time.monotonic".msg = "Use skafferi.clock.Clock.monotonic()."
"random.random".msg = "No ambient randomness; use an explicit seeded random.Random."
"random.randint".msg = "No ambient randomness; use an explicit seeded random.Random."
"random.choice".msg = "No ambient randomness; use an explicit seeded random.Random."
"random.shuffle".msg = "No ambient randomness; use an explicit seeded random.Random."
"random.seed".msg = "No ambient randomness; use an explicit seeded random.Random."

[tool.mypy]
strict = true
python_version = "3.12"
warn_unreachable = true
enable_error_code = ["ignore-without-code", "redundant-expr", "truthy-bool", "possibly-undefined"]
files = ["packages/skafferi/src", "packages/skafferi-oda/src", "packages/skafferi-kassal/src", "packages/skafferi-fixture/src", "tools"]
mypy_path = ["packages/skafferi/src", "packages/skafferi-oda/src", "packages/skafferi-kassal/src", "packages/skafferi-fixture/src"]
explicit_package_bases = true

[tool.pytest.ini_options]
minversion = "8.3"
testpaths = ["packages/skafferi/tests", "packages/skafferi-oda/tests", "packages/skafferi-kassal/tests", "packages/skafferi-fixture/tests"]
addopts = "-ra --strict-markers --strict-config --disable-socket --allow-unix-socket"
asyncio_mode = "strict"
xfail_strict = true
filterwarnings = ["error"]

# [tool.importlinter] lives here too: see §2.3 for the complete block.
```

### 1.3 Package `pyproject.toml` files

All four packages version in lockstep (`2.0.0.devN` until cutover). The build backend is `hatchling>=1.26` (PEP 639 SPDX `license` strings).

```toml
# packages/skafferi/pyproject.toml
[project]
name = "skafferi"
version = "2.0.0.dev0"
description = "Deterministic grocery planning engine with a hardened MCP surface"
readme = "README.md"
license = "Apache-2.0"
license-files = ["LICENSE", "NOTICE"]
requires-python = ">=3.12"
dependencies = [
  "httpx>=0.27,<1",               # imported only by skafferi.transport (§2.3)
  "mcp>=2.2,<3",                  # skafferi.mcp only
  "starlette>=0.40",              # skafferi.mcp / skafferi.runtime HTTP host
  "uvicorn>=0.30",
  "apscheduler>=3.10,<4",         # skafferi.runtime only
  "icalendar>=6.0",               # skafferi.calendar only
  "recurring-ical-events>=3.3",   # skafferi.calendar only
  "tomlkit>=0.13",                # skafferi.config.write only (comment-preserving writes)
  "tzdata>=2024.1",               # zoneinfo data on slim images
]

[project.optional-dependencies]
apprise = ["apprise>=1.8"]        # AppriseNotifier (§7.4)

[project.scripts]
skafferi = "skafferi.app:main"

[build-system]
requires = ["hatchling>=1.26"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["src/skafferi"]
```

```toml
# packages/skafferi-oda/pyproject.toml
[project]
name = "skafferi-oda"
version = "2.0.0.dev0"
description = "Oda store provider for skafferi"
license = "Apache-2.0"
license-files = ["LICENSE", "NOTICE"]
requires-python = ">=3.12"
dependencies = ["skafferi==2.0.0.dev0"]

[project.entry-points."skafferi.providers"]
oda = "skafferi_oda:provider"

[build-system]
requires = ["hatchling>=1.26"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["src/skafferi_oda"]
```

`skafferi-kassal` is identical in shape with `kassal = "skafferi_kassal:provider"`; `skafferi-fixture` with `fixture = "skafferi_fixture:provider"` and its synthetic `data/` (generated by `tools/gen_synthetic_fixture.py`) declared as package data. Provider packages add no HTTP client dependency: all network access goes through the injected `skafferi.transport` (§2.3 `providers-public-api-only`).

### 1.4 Versioning & provider API version

* `skafferi.providers.PROVIDER_API_VERSION: Final[int] = 1`. Every provider factory exposes `api_version: int`. The registry refuses (with a typed `ProviderApiMismatch`) any factory whose `api_version` differs. Bumped only on breaking protocol changes in Spec 04.
* Workspace packages pin each other exactly (`skafferi==X`). External third-party providers pin a compatible range and rely on `api_version` for runtime safety.

### 1.5 Entry-point discovery (`skafferi.providers`)

```python
# packages/skafferi/src/skafferi/providers/registry.py
from importlib.metadata import EntryPoint, entry_points
from typing import Final, Literal, Protocol, runtime_checkable

ENTRY_POINT_GROUP: Final = "skafferi.providers"
PROVIDER_API_VERSION: Final = 1
ProviderKind = Literal["cart_store", "receipt_source", "enricher", "fixture"]   # == store.kind (Spec 02)

@runtime_checkable
class ProviderFactory(Protocol):
    api_version: int
    descriptor: "StoreDescriptor"       # exposed before TransportClient construction (Spec 04 §1.4)
    def __call__(self, ctx: "ProviderContext", /) -> "ProviderHandle": ...

def available() -> tuple[str, ...]:
    """Entry point names, sorted. Never imports provider code."""

def load(name: str) -> ProviderFactory:
    """Import exactly one named provider; validates api_version, kind, store_key == name."""
```

Rules:

1. Discovery lists names only (`available()`); code is imported only for providers named in `config.toml` (`[provider] store`, enabled `[enrichers.*]`). An installed but unconfigured provider is never executed.
2. `ep.name` MUST equal `factory.store_key`, match the `store.store_key` CHECK in Spec 02 (`^[a-z][a-z0-9_]{1,31}$`, not `own`), and be unique across installed distributions (duplicate names are a startup error naming both distributions).
3. `kind = "fixture"` loads only when `[provider] store = "fixture"` explicitly; it can never be selected implicitly.
4. `ProviderContext` (Spec 04) carries the injected `Transport`, `Clock`, a read-only secret accessor scoped to the names declared in that provider's config section, the household timezone, and the provider's config section. It carries no database handle.
5. `ProviderHandle` (Spec 04) exposes the capability protocols plus `category_mapper: CategoryMapper` (Spec 02 §1.7), `pack_units: Mapping[str, tuple[Dimension, int]]` (Spec 02 §1.6), `image_hosts: frozenset[str]` (§5.4), and `link_hosts: frozenset[str]` (§8.1). `StoreDescriptor` sits on `ProviderFactory` so `skafferi.app` can seed SQLite `store` and build `TransportPolicy` (including provider `forbidden_paths`) *before* constructing `TransportClient` and `ProviderContext`.
6. Dynamic import (`importlib.import_module`, `__import__`, `EntryPoint.load`) is allowed only in `skafferi/providers/registry.py` (AST rule R3, §2.4). Plugins are never loaded from `$SKAFFERI_HOME`.

### 1.6 Licensing & repository hygiene

* Apache-2.0 `LICENSE` at the root and in every package (`license-files`). Every source file starts with `# SPDX-License-Identifier: Apache-2.0`.
* Fresh history, zero PII from commit 1. Fixtures are generated by an anonymiser or synthesised; no real order numbers, names, addresses, emails, tokens, network names or host paths in the repository. Enforced by `tests/contracts/test_repo_hygiene.py` (§1.7) plus a secret scanner in CI.

### 1.7 CI gate

`make check` is the single gate, identical locally and in CI. Every target MUST exit 0.

```make
.PHONY: check lock fmt lint types imports determinism test
check: lock fmt lint types imports determinism test

lock:        ; uv lock --check
fmt:         ; uv run ruff format --check .
lint:        ; uv run ruff check .
types:       ; uv run mypy
imports:     ; uv run lint-imports
determinism: ; uv run python tools/check_determinism.py packages
test:        ; uv run pytest
```

```yaml
# .github/workflows/ci.yml
name: ci
on: [push, pull_request]
permissions: { contents: read }
jobs:
  check:
    runs-on: ubuntu-24.04
    strategy: { matrix: { python: ["3.12", "3.13"] } }
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v5
        with: { enable-cache: true }
      - run: uv python install ${{ matrix.python }}
      - run: uv sync --locked --all-packages --python ${{ matrix.python }}
      - run: make check
```

Mandatory contract tests under `packages/skafferi/tests/contracts/` (part of `pytest`):

| Test | Guards |
|---|---|
| `test_isolation_fixture.py` | Root autouse fixture (F15): sets `SKAFFERI_HOME` to `tmp_path`, deletes every `SKAFFERI_*`, `CREDENTIALS_DIRECTORY`, `XDG_STATE_HOME`, `HTTP_PROXY`, `HTTPS_PROXY`, and `ALL_PROXY` env var, sets `HOME` to `tmp_path`, makes `skafferi.clock.SystemClock()` raise unless a test opts in, and keeps sockets disabled (`pytest-socket`). |
| `test_sql_statements.py` | Every SQL string constant in `skafferi.store` is prepared with `EXPLAIN` against a fresh `001_initial.sql` database. A column-name drift (the v1 `unclassified_calendar_events()` class of bug, §6.5) fails CI instead of returning `[]` at runtime. |
| `test_schema_index.py` | `tools/schema_index.py` output equals the table/column index block in Spec 02 §3.3 (zero drift between DDL and spec). |
| `test_locale_coverage.py` | Every `REASON_CODES` entry of every domain module renders in `skafferi.locale.nb` and `skafferi.locale.en` (Spec 02 §1.9). |
| `test_cards_budget.py` | The HTML/CSS rendering modules under `skafferi/cards/` stay at or under 400 non-blank, non-comment lines and contain no `<script` (§5). |
| `test_config_precedence.py` | The precedence docstring is generated from `skafferi.config.PRECEDENCE`, and resolution order matches it (§3.6). |
| `test_replay_reproducible.py` | The golden replay runs twice under `PYTHONHASHSEED=0` and `=1` in subprocesses and produces byte-identical output digests. |
| `test_repo_hygiene.py` | Scans tracked text files for email addresses, `/home/`, private network domains, bearer-token shapes and v1 raw payload markers. |

### 1.8 Clock

```python
# packages/skafferi/src/skafferi/clock.py  (the ONLY module allowed to read wall or monotonic time)
from datetime import UTC, datetime
from typing import Protocol

class Clock(Protocol):
    def now(self) -> datetime: ...          # aware, UTC
    def monotonic(self) -> float: ...       # seconds, for rate limiting only

class SystemClock:
    def now(self) -> datetime: return datetime.now(UTC)
    def monotonic(self) -> float: ...       # time.monotonic()

class FixedClock:
    def __init__(self, at: datetime) -> None: ...   # rejects naive datetimes
    def advance(self, seconds: float) -> None: ...
```

Services, scheduler and transport take a `Clock`. They resolve `now` once at the start of a unit of work and pass `now` / `on` into domain functions, so a whole MCP call or job sees one instant (v1 `ToolContext` pinned `on`/`now` the same way, 00 §1.10).

---

## 2. Module Map & Import Contracts

### 2.1 Module map

Functional core, imperative shell: the nine domain modules are pure functions over frozen dataclasses. They never perform I/O, never read time, never log, and never call a model. Adapters move data in and out; services orchestrate transactions and locks; edges talk to humans and clients.

| Layer (top to bottom) | Module | Responsibility |
|---|---|---|
| entry | `skafferi.__main__` | `python -m skafferi` → `skafferi.app.main()`. |
| composition root | `skafferi.app` | Builds `Clock`, `Transport`, store, providers, calendar, notifier, services; registers CLI commands; `serve` wires `runtime` + `mcp`. The only module that sees every concrete adapter. |
| edges | `skafferi.cli` | Local admin CLI (§3.3, §4). The only edge that may import `skafferi.config.write`. |
| | `skafferi.mcp` | MCP server, profiles, guards wiring, stdio and `--remote` bridge (Spec 04). |
| | `skafferi.runtime` | Process lifecycle: serve lease, scheduler host, ASGI host, signals, tombstone mode (§4). |
| edge renderer | `skafferi.cards` | Structured JSON + plain text + optional HTML card payloads (§5). |
| application | `skafferi.services` | Use cases, transactions, turn lock, kill switch and ceiling guards, notification gate, view models (`skafferi.services.views`). |
| adapters | `skafferi.store` | SQLite connection, migrations, repositories per domain module, ledger implementations, `v1_import/`. |
| | `skafferi.providers` | Capability protocols, `ProviderContext`, entry-point registry (§1.5). |
| | `skafferi.calendar` | `CalendarSource` implementations (§6). |
| | `skafferi.notify` | `Notifier` implementations (§7). |
| infrastructure | `skafferi.transport` | The only HTTP client: budgets, rate limits, honest UA, `forbidden_paths` (Spec 04). Defines `BudgetLedger` protocol implemented by `skafferi.store`. |
| | `skafferi.config` | `$SKAFFERI_HOME` resolution, `config.toml` / `household.toml` parsing, secrets (read). Submodule `skafferi.config.write` writes TOML (CLI only). |
| | `skafferi.locale` | `nb` and `en` packs rendering `Reason`, money, quantities, dates. |
| time | `skafferi.clock` | `Clock`, `SystemClock`, `FixedClock` (§1.8). |
| domain | `skafferi.replay` | Zero-leak temporal replay over effective-dated state. |
| | `skafferi.cart_sync` · `skafferi.learning` | Cart differ and human-edit primacy · posteriors, lessons, reconciliation, scorecards. |
| | `skafferi.composer` | Declarative constraint resolver producing a projected cart. |
| | `skafferi.consumption` · `skafferi.inventory` · `skafferi.meals` | Renewal/hazard rates · policies, groups, pantry, substitutions · dinners, recipes, freshness, fallback planner. |
| | `skafferi.presence` | Home-days clock, calendar event and classification types, presence slots. |
| | `skafferi.identity` | IDs, `Money`, `Quantity`/`Measure`, `Dept`/`Storage`, SKU/item/GTIN, allergens and trust, household profile and rules, purchases, `Reason` (Spec 02). |

Cross-module data flows only through types owned by the lower module. Two consequences the specs rely on:

* Ports live with their consumer. `skafferi.replay` defines `HistoryView`; `skafferi.transport` defines `BudgetLedger`; `skafferi.identity` defines `CategoryMapper`, plus shared pure domain value objects (`AllergenVerdict`, `evaluate_hard_rules`, `RefusalSignal`, `PantryResidual`, `DesiredCartLine`, `DesiredRecipeGroup`, `CartWritePlan`, `ApplyCartResult`, `CartBlocker`, `CartGatewayError`); `skafferi.cart_sync` defines `CartGatewayPort` and `CartSyncStorePort` for pure projection/diff (while live I/O orchestration runs in `skafferi.services.cart`). `skafferi.store` / providers implement ports; `skafferi.app` wires them.
* Siblings exchange plain data. `inventory` never imports `consumption` or `cart_sync`; `meals` never imports `inventory`; `composer` never imports `learning` or `cart_sync` — `skafferi.services` and `skafferi.replay` pass precomputed `UsageRate`, `PantryResidual`, `RefusalSignal`, and `AllergenVerdict` snapshots down into `inventory`, `meals`, and `composer`. `skafferi.cart_sync` never imports `skafferi.transport` errors; `CartGatewayPort` translates transport failures to `CartGatewayError`.
* `skafferi.app` dispatches `serve` and `mcp` subcommands (injecting runners into `skafferi.cli`) so sibling edges `cli`, `mcp`, and `runtime` never import each other. `skafferi/config/__init__.py` MUST NOT import `skafferi.config.write`.

### 2.2 Placement decisions (why)

* `skafferi.store` sits above every domain module because each repository maps rows to that module's types, and below `services` so no domain or edge code touches SQL directly.
* `skafferi.transport` sits below every adapter so `providers`, `calendar` and `notify` share one budgeted client, and above `clock` because rate limiting needs monotonic time.
* `skafferi.cards` sits above `services` (it renders `skafferi.services.views`) and below `cli`/`mcp` (both render cards) so neither edge depends on the other.
* `skafferi.runtime` and `skafferi.mcp` are independent; `skafferi.app.serve()` hands the MCP ASGI app to `runtime`. This keeps the scheduler from importing MCP and MCP from importing the scheduler.

### 2.3 Complete `[tool.importlinter]` block

Verified with `import-linter` 2.18 against a skeleton of this layout: all contracts are kept on a clean tree and each one breaks on a planted violation (HTTP import in `composer`, `clock` import in `identity`, `calendar` importing `notify`, `services` importing `skafferi.config.write`, `skafferi_oda` importing `skafferi.services`, `meals` importing `skafferi_oda`, an unlisted top-level module).

```toml
# pyproject.toml (workspace root), continued
[tool.importlinter]
root_packages = ["skafferi", "skafferi_oda", "skafferi_kassal", "skafferi_fixture"]
include_external_packages = true

[[tool.importlinter.contracts]]
id = "skafferi-layers"
name = "skafferi: strict layering (edges > services > adapters > infra > clock > domain)"
type = "layers"
containers = ["skafferi"]
exhaustive = true            # a new top-level module must be placed deliberately
layers = [
  "__main__",
  "app",
  "cli | mcp | runtime",
  "cards",
  "services",
  "store | providers | calendar | notify",
  "transport | config | locale",
  "clock",
  "replay",
  "cart_sync | learning",
  "composer",
  "consumption | inventory | meals",
  "presence",
  "identity",
]

[[tool.importlinter.contracts]]
id = "domain-purity"
name = "domain modules: no I/O, no wall clock source, no edges"
type = "forbidden"
source_modules = [
  "skafferi.identity", "skafferi.presence", "skafferi.consumption", "skafferi.inventory", "skafferi.meals",
  "skafferi.composer", "skafferi.cart_sync", "skafferi.learning", "skafferi.replay",
]
forbidden_modules = [
  # skafferi infrastructure and edges (also implied by skafferi-layers; explicit for clear errors)
  "skafferi.clock", "skafferi.transport", "skafferi.config", "skafferi.locale", "skafferi.store", "skafferi.providers",
  "skafferi.calendar", "skafferi.notify", "skafferi.services", "skafferi.cards", "skafferi.mcp", "skafferi.cli",
  "skafferi.runtime", "skafferi.app",
  # network clients and servers
  "httpx", "httpcore", "h11", "requests", "urllib3", "aiohttp", "socket", "ssl", "http", "urllib",
  "mcp", "starlette", "uvicorn", "apscheduler", "apprise", "icalendar", "recurring_ical_events",
  # persistence, environment, ambient time and randomness, concurrency, logging
  "sqlite3", "tomllib", "tomlkit", "os", "pathlib", "subprocess", "time", "random", "secrets",
  "uuid", "asyncio", "threading", "logging",
]

[[tool.importlinter.contracts]]
id = "core-no-concrete-providers"
name = "skafferi core never imports a concrete provider package"
type = "forbidden"
source_modules = ["skafferi"]
forbidden_modules = ["skafferi_oda", "skafferi_kassal", "skafferi_fixture"]

[[tool.importlinter.contracts]]
id = "providers-independent"
name = "provider packages are independent of each other"
type = "independence"
modules = ["skafferi_oda", "skafferi_kassal", "skafferi_fixture"]

[[tool.importlinter.contracts]]
id = "providers-public-api-only"
name = "providers import only skafferi.identity, skafferi.providers, skafferi.transport, skafferi.clock"
type = "forbidden"
allow_indirect_imports = true      # importing skafferi.transport (which uses httpx internally) is required
source_modules = ["skafferi_oda", "skafferi_kassal", "skafferi_fixture"]
forbidden_modules = [
  "skafferi.app", "skafferi.cli", "skafferi.mcp", "skafferi.runtime", "skafferi.cards", "skafferi.services",
  "skafferi.store", "skafferi.calendar", "skafferi.notify", "skafferi.config", "skafferi.locale",
  "skafferi.replay", "skafferi.cart_sync", "skafferi.learning", "skafferi.composer",
  "skafferi.consumption", "skafferi.inventory", "skafferi.meals", "skafferi.presence",
  "httpx", "httpcore", "h11", "http.client", "urllib.request", "requests", "aiohttp",
  "urllib3", "socket", "apprise", "tomlkit", "sqlite3", "mcp",
]

[[tool.importlinter.contracts]]
id = "transport-sole-http-client"
name = "only skafferi.transport imports an HTTP client"
type = "forbidden"
allow_indirect_imports = true      # importing skafferi.transport (which imports httpx) is the point
source_modules = [
  "skafferi.identity", "skafferi.presence", "skafferi.consumption", "skafferi.inventory", "skafferi.meals",
  "skafferi.composer", "skafferi.cart_sync", "skafferi.learning", "skafferi.replay", "skafferi.clock",
  "skafferi.config", "skafferi.locale", "skafferi.store", "skafferi.providers", "skafferi.calendar", "skafferi.notify",
  "skafferi.services", "skafferi.cards", "skafferi.cli", "skafferi.mcp", "skafferi.runtime", "skafferi.app",
]
forbidden_modules = ["httpx", "httpcore", "h11", "http.client", "urllib.request", "requests", "urllib3", "aiohttp", "apprise"]

[[tool.importlinter.contracts]]
id = "limits-writer-cli-only"
name = "config.toml writer is reachable only from the local CLI"
type = "forbidden"
source_modules = [
  "skafferi.mcp", "skafferi.runtime", "skafferi.cards", "skafferi.services", "skafferi.store", "skafferi.providers",
  "skafferi.calendar", "skafferi.notify", "skafferi.transport", "skafferi.locale",
  "skafferi_oda", "skafferi_kassal", "skafferi_fixture",
]
forbidden_modules = ["skafferi.config.write", "tomlkit"]
```

Notes:

* `skafferi.notify` ships `HaRestNotifier`, `WebhookNotifier` (over `skafferi.transport`), and `NullNotifier` in v2.0; `apprise` is excluded from v2.0 dependencies so no notifier can bypass `skafferi.transport` SSRF/redirect/budget controls (§7.4).
* External-package contracts list top-level names only, as `import-linter` requires (`http.client` and `urllib.request` are checked by AST rule R6 if `import-linter` requires top-level `http`/`urllib`). Standard-library modules count as external packages when `include_external_packages = true`.
* `limits-writer-cli-only` checks indirect chains (default), and `skafferi/config/__init__.py` MUST NOT import `skafferi.config.write`, so no path from MCP, runtime, services, or providers can reach the writer even through a helper.

### 2.4 AST gate (`tools/check_determinism.py`)

`import-linter` cannot see attribute calls, so a small AST checker runs over `packages/*/src` only (skipping `packages/*/tests`; resolving `import x as y` and `from x import y as z` aliases per module). Ruff `TID251` (§1.2) is the first line; this gate is authoritative.

| Rule | Forbidden | Allowed only in |
|---|---|---|
| R1 wall clock | `datetime.now`, `datetime.utcnow`, `datetime.today`, `date.today`, `time.time`, `time.time_ns`, `time.monotonic`, `time.localtime`, `time.gmtime` with no argument | `skafferi/clock.py` |
| R2 ambient randomness | `random.*` (module-level calls), `uuid.uuid1`, `uuid.uuid4`, `secrets.*` | outside domain modules only (`store`, `cli`, `services`, `mcp` for ids and tokens; `skafferi-fixture` uses seeded `random.Random`) |
| R3 dynamic import | `importlib.import_module`, `__import__`, `EntryPoint.load`, `entry_points(...)` | `skafferi/providers/registry.py` |
| R4 swallowed SQL errors | an `except` clause catching `sqlite3.Error` or a subclass (or bare / `Exception` around `execute`) that does not re-raise | nowhere in `skafferi/store` (v1 calendar bug, §6.5) |
| R5 environment reads | `os.environ`, `os.getenv`, `os.putenv` | `skafferi/config/` |
| R6 raw HTTP / apprise | `import apprise`, `import http.client`, `import urllib.request` | nowhere in v2.0 (`skafferi/transport/` uses `httpx` only) |
| R7 checkout vocabulary | function or method names matching `checkout`, `place_order`, `submit_order`, `pay` (word-bounded) | nowhere (00 §1.1; provider allowlist + `forbidden_paths` in Spec 04 are the runtime twins) |

Exit status is non-zero with `file:line rule message` per finding. There is no inline suppression syntax.

---

## 3. `$SKAFFERI_HOME`

### 3.1 Resolution and layout

`$SKAFFERI_HOME` resolves as: `--home PATH` CLI flag, else `SKAFFERI_HOME` env, else `${XDG_STATE_HOME:-~/.local/state}/skafferi`. Docker sets `/data` (§4.4); `systemd` sets `/var/lib/skafferi` (§4.6).

```text
$SKAFFERI_HOME/                   0700, owned by the service user
├── config.toml               0600 (or 0640 / read-only bind mount, §3.3)
├── household.toml            0600, optional (§3.4)
├── skafferi.db                   0600  SQLite, WAL (Spec 02)
├── skafferi.db-wal, skafferi.db-shm  0600
├── secrets/                  0700
│   └── <name>                0600, one secret per file (§3.5)
├── prompts/                  0700, optional MCP Prompt overrides (§3.7)
├── run/                      0700
│   ├── serve.lock            serve lease (§4.2)
│   └── turn-<household_id>.lock
├── import/<UTC stamp>/       0700  v1 import reports + limits.suggested.toml (Spec 02 §4)
├── backups/                  0700  pre-import / pre-replace database copies
└── DECOMMISSIONED            present only on a retired install (§4.3)
```

On every start `skafferi.config.home.check()` verifies ownership (`st_uid == geteuid()`) and that no group/world bits are set on `$SKAFFERI_HOME`, `secrets/`, `run/`, `skafferi.db` and secret files. Violations are fatal with a message naming the path and the `chmod` to run. Nothing is created world-readable (`umask 077` is set at process start).

### 3.2 `config.toml` schema

Parsed with stdlib `tomllib` into frozen dataclasses (`skafferi.config.model`). Unknown keys are errors. Money is always a decimal string (TOML floats are rejected for money). Secret values never appear here: fields ending in `_secret` name a file in the secret sources (§3.5).

```toml
schema = 1

[household]
id = "home"                     # HouseholdId: ^[a-z0-9][a-z0-9_-]{0,31}$ (Spec 02 §1.1)
timezone = "Europe/Oslo"        # authoritative over SQLite household.timezone (synced on init/config check)
locale = "nb"                   # authoritative over SQLite household.locale (nb | en)
currency = "NOK"                # ISO-4217; changing it after data exists is refused

[limits]                        # TOML + local CLI only. Never env, never DB, never MCP (§3.3)
enabled = true                  # kill switch: false = read-only agent (reads still work)
halted_reason = ""              # shown by `skafferi status` and in the inbox while disabled
max_cart_amount = "2500.00"     # projected final cart incl. human lines and fees (00 §1.6)
                                # absent = every spend-increasing cart write is refused
max_line_quantity = 24          # per-SKU sale units ceiling for any agent write
max_mcp_calls_per_minute = 60   # v1 parity (RateLimiter)
max_mcp_mutations_per_minute = 20

[provider]
store = "oda"                   # entry point name in group `skafferi.providers`

[provider.oda]
email_secret = "oda_email"
password_secret = "oda_password"

[enrichers.kassal]
enabled = false
api_key_secret = "kassal_api_key"

[transport]
contact = ""                    # operator contact appended to the honest User-Agent (Spec 04)

[transport.budgets."provider:oda"] # hard ceilings keyed by TransportPolicy.budget_key (downward-only override; Spec 04 §2.3)
per_minute = 30
per_hour = 300
per_day = 1500

[polling]                       # cycle-gated polling budgets (Spec 04 owns semantics)
active_hours = "07:00-22:00"
cart_minutes = 10
orders_minutes = 60
catalogue_hours = 12
calendar_minutes = 60

[calendar]
source = "none"                 # ics | caldav | ha | none (§6)
slug = "default"                # used in calendar_events.source_key (e.g. "ics:default")
window_days = 14
# [calendar.ics]    url_secret = "calendar_ics_url"
#                   allowed_hosts = ["calendar.google.com"]  # required for redirects; Google Calendar uses private ICS URL
# [calendar.caldav] url = "https://dav.example.invalid/calendars/home/family/"
#                   username = "skafferi"
#                   password_secret = "caldav_password"
# [calendar.ha]     base_url = "https://ha.example.invalid"
#                   entity_id = "calendar.family"
#                   token_secret = "ha_token"

[notify]
backend = "none"                # ha | webhook | none (§7; apprise deferred to v2.1+)
link_mode = "informational"     # informational | client_url_template (§8)
card_links = false              # reserved for §8.4 if approved (must stay false in v2.0)
provider_links = true           # allow store-hosted https links (e.g. a dinner page) in pushes
client_url_template = ""        # e.g. "t3-thread://v2/{environment_id}/{thread_id}"
environment_id = "local"
allowed_link_schemes = ["https", "t3-thread"]
hold_minutes = 45               # client_url_template only: wait for a client to claim a thread
late_hours = 12                 # never hold within this many hours of a cut-off
quiet_hours = "22:00-07:00"     # time_sensitive pushes ignore quiet hours
max_per_day = 6
# [notify.ha]      base_url = "https://ha.example.invalid"
#                  service = "mobile_app_phone"      # the part after `notify.`
#                  dinner_service = ""               # "" = suppress dinner/thaw pushes
#                  token_secret = "ha_token"
# [notify.webhook] url_secret = "notify_webhook_url"
#                  allowed_hosts = ["ntfy.sh"]
#                  format = "json"                   # json | ntfy | pushover

[mcp]
bind = "127.0.0.1:8767"
allowed_hosts = ["127.0.0.1:8767", "localhost:8767"]
allowed_origins = []
profile = "default"             # read | default | plan | retro | chat | full (Spec 04 §5.2)
token_ttl_days = 90

[logging]
level = "info"                  # debug | info | warning | error
format = "json"                 # json | text
```

### 3.3 Limits isolation (structural, not by convention)

`[limits]` is the v2 replacement for v1 `agent_limits` and is the only place spending ceilings and the kill switch exist (00 §1.6). It is unreachable over MCP by construction:

1. **No SQLite copy.** There is no `agent_limits` table (Spec 02 §3.6). Nothing a model can write is consulted for a limit.
2. **No writer on the MCP path.** `skafferi.config.write` (the only TOML writer, using `tomlkit` to preserve comments, atomic temp-file + `fsync` + `os.replace`) is importable only from `skafferi.cli`; `limits-writer-cli-only` (§2.3) fails CI otherwise. The MCP tool registry (Spec 04) has no limits tool.
3. **No env or flag override.** `[limits]` keys are TOML-only (§3.6). `serve` has no `--no-limits` flag.
4. **Fail closed.** At startup, a TOML syntax error in `config.toml` exits `78` (`EX_CONFIG`). An absent `[limits]` section, or a live mid-run edit making `[limits]` unparseable, fails closed to `enabled = false` plus an `error` inbox item `config.limits_invalid`. Missing `max_cart_amount` = every spend-increasing cart write refused (v1 `enforce_mcp_cart_ceiling` parity). `skafferi init` writes `enabled = true` with `max_cart_amount` commented out.
5. **Live re-read.** `services.guards` re-reads `[limits]` via a stat-cached reader `(st_ino, st_size, st_mtime_ns)` after acquiring the turn lock on every mutating call, before every mutating job, and on every MCP rate-limit check (including read-only calls enforcing `max_mcp_calls_per_minute` without the turn lock). A CLI `skafferi limits disable` (or `skafferi kill`) therefore takes effect immediately without restarting `serve`.
6. **Hard mode (recommended for Docker).** Operators MAY bind-mount `config.toml` read-only. `skafferi limits ...` then fails with a message to edit on the host. The serve process never needs write access to `config.toml`.

CLI surface touching limits (local TTY only; refuses when stdin is not a TTY unless `--yes`): `skafferi limits show`, `skafferi limits enable` (`skafferi enable`), `skafferi limits disable --reason TEXT` (`skafferi kill`), `skafferi limits set max_cart_amount 2500.00` (or `clear max_cart_amount`), `skafferi limits apply-suggested PATH` (applies the importer's snippet, Spec 02 §4.4).

### 3.4 `household.toml` (optional)

Declarative seed for statements a household prefers to keep in a file (`schema = 1`, strict unknown-key rejection, money as decimal strings):

```toml
schema = 1

[settings]
dinners_per_week = 5
budget_target = "2200.00"       # optional decimal string; never floats

[members.adult_1]
role = "adult"                  # adult | child | guest
diet = ["omnivore"]

[[allergies]]
id = "shellfish_adult_1"        # stable deterministic logical id for diffing
member_id = "adult_1"           # optional; omit for household-wide
kind = "exclude"                # exclude | limit
severity = "hard"               # hard | soft
match_on = "eu14"               # eu14 | name | dept | recipe
pattern = "crustaceans"

[[recurring_meals]]
id = "friday_tacos"             # stable deterministic logical id for diffing
weekday = 4                     # 0=Mon..6=Sun
title = "Tacos"
```

It is applied only by `skafferi household apply [--dry-run]` (never silently by `serve`), because it can create hard allergen rules.

* Rows written carry `source = 'household_toml'` (Spec 02 `household_setting`, `household_member`, `household_rules`, `recurring_meals`, `product_policy`).
* Re-apply is a diff: modified or removed rows close the previous version (`effective_until = now`) and insert a new version (`effective_from = now`, `effective_until = NULL`) using Spec 02's surrogate `version_id` PKs; rows created by MCP or CLI are never touched.
* `skafferi household apply` records the file's SHA-256 (`household_setting` key `household_toml_sha256`); if the file on disk differs or exists without a recorded digest, `serve` raises a `warning` inbox item `config.household_toml_changed` instead of applying it.

### 3.5 Secrets

Secrets are never stored in SQLite, `config.toml`, logs, MCP output, cards, notifications or exceptions.

* Names: `^[a-z][a-z0-9_]{0,63}$`. Known names: `oda_email`, `oda_password`, `kassal_api_key`, `ha_token`, `caldav_password`, `calendar_ics_url` (an ICS URL usually embeds a token), `notify_webhook_url`, `mcp_remote_token`, and, only if §8.4 is approved, `card_link_key`.
* Every secret file MUST be a regular file (no symlink), owned by `geteuid()`, with `st_mode & 0o077 == 0` (v1 `PrivateSecretFileSource` rules). Trailing newline is stripped.
* Values are wrapped in `skafferi.config.Secret` (`__repr__`/`__str__` return `Secret('***')`; `.reveal()` is the only accessor, used by `skafferi.transport` and adapters).
* There is no keyring source and no `.env` source in v2. Plain-value env vars such as `SKAFFERI_ODA_PASSWORD` are rejected at startup with a message pointing to the `_FILE` form (keeps secrets out of `/proc/<pid>/environ`).

### 3.6 Precedence (fixes the v1 docstring/code mismatch)

v1's `config.py` docstring listed "keyring, .env, secrets dir" while the code placed the secrets-dir source above keyring and `.env` (`v1:src/oida/config.py`). v2 has one source of truth: the tuple `skafferi.config.PRECEDENCE`, from which both the resolver and its docstring are generated (`test_config_precedence.py`).

| Setting class | 1 (highest) | 2 | 3 | 4 |
|---|---|---|---|---|
| Deployment knobs: home, log level, log format | CLI flag (`--home`, `--log-level`, `--log-format`) | `SKAFFERI_HOME`, `SKAFFERI_LOG_LEVEL`, `SKAFFERI_LOG_FORMAT` | `config.toml` | built-in default |
| All other settings | CLI flag where a command defines one | `config.toml` | built-in default | none |
| `[limits]` | `config.toml` | fail-closed default (§3.3) | none | none |
| Secrets | `SKAFFERI_SECRET_<NAME>_FILE` (path to a 0600 file) | `$CREDENTIALS_DIRECTORY/<name>` (systemd `LoadCredential`) | `$SKAFFERI_HOME/secrets/<name>` | absent: the feature needing it is disabled and `skafferi config check` reports it |

No other `SKAFFERI_*` variable is read. Domain and adapter code never read the environment (AST rule R5).

### 3.7 `prompts/` (optional)

Overrides for the built-in MCP Prompts defined in Spec 04: `prompts/<prompt_name>.md`, where `<prompt_name>` must be a registered prompt (unknown files are reported and ignored). UTF-8, at most 32 KiB each, read at startup and on `SIGHUP`. Prompts never contain secrets and never change tool scopes.

### 3.8 Database open contract

`skafferi.store.open_database(home: Home, *, mode: Literal["rw", "ro"], clock: Clock, allow_decommissioned: bool = False) -> Database` is the single choke point used by CLI, MCP stdio, `serve`, scheduler jobs and the importer:

1. Refuse `mode="rw"` when the decommission sentinel is present (§4.3), unless `allow_decommissioned=True` (reserved solely for `skafferi reactivate`, which holds `run/serve.lock` exclusively first).
2. Require `sqlite3.sqlite_version_info >= (3, 38)` (STRICT tables, JSON functions).
3. On fresh DB creation, initialize `PRAGMA journal_mode = WAL` and `PRAGMA application_id` before verification. Per connection: `PRAGMA foreign_keys = ON`, `PRAGMA busy_timeout = 5000`, `PRAGMA synchronous = NORMAL`; verify `PRAGMA journal_mode` is `wal` and `PRAGMA application_id` matches Spec 02.
4. Apply pending migrations (`schema_migrations`), each inside `BEGIN IMMEDIATE`, after copying the database to `backups/` when migrating an existing file.
5. `mode="ro"` opens with `file:...?mode=ro` URI and fails cleanly if pending migrations exist.

---

## 4. Runtime & Deployment

### 4.1 Process model

| Command | What runs | Mutates |
|---|---|---|
| `skafferi serve` | One asyncio process: serve lease, scheduler (`apscheduler` `AsyncIOScheduler` in the household timezone; job set in Spec 04), MCP Streamable HTTP on `[mcp] bind`, unauthenticated `GET /health`. No web UI port. | yes (turn lock) |
| `skafferi mcp stdio [--scope <profile>]` | MCP over stdio in-process for local clients; coexists with `serve` (WAL + turn lock). `--remote URL` bridges stdio to a remote `serve` (v1 `mcp_remote` rules: `https` except loopback, token file 0600, no redirects, no ambient proxy). | yes (turn lock) |
| `skafferi <admin command>` | Local CLI (`init`, `status`, `config check`, `limits ...`, `kill`/`enable`, `token create/list/revoke`, `auth`, `household apply`, `receipt import`, `import-v1`, `export`, `decommission [status]`, `reactivate`, `safety ...`, `amend`, `card <kind>`, `replay`, `run`, `log`, `healthcheck`). Spec 04 §6.1 owns the full surface. | some (turn lock) |

`skafferi.app.serve()` builds the MCP ASGI app from `skafferi.mcp` and hands it with the job table to `skafferi.runtime.serve()`; `runtime` and `mcp` never import each other (§2.2).

### 4.2 Locks

* **Serve lease:** `run/serve.lock`, `fcntl.flock(LOCK_EX | LOCK_NB)` held for the life of `skafferi serve`, file content = PID. A second `serve` against the same home exits with code 75 (`EX_TEMPFAIL`) and a clear message.
* **Turn lock:** `run/turn-<household_id>.lock`, advisory `flock` plus an in-process `asyncio.Lock`, reentrant via `ContextVar` (00 §1.10). Every mutation (MCP tool, scheduler job, CLI write) takes it; the kill switch, sentinel and ceilings are re-checked after acquiring it.

### 4.3 Decommission sentinel (generalises v1 `MOVED`)

v1 checked `{data_dir}/MOVED` only in `cli.main()` (`v1:src/oida/config.py`, `v1:src/oida/cli.py`), so a scheduler or server started another way would still write to the live cart. v2 makes the guard a property of the data, checked at every entry point.

**Two markers, either one is sufficient:**

1. `instance_state.state = 'decommissioned'` (singleton row, Spec 02) travels with the database file.
2. `$SKAFFERI_HOME/DECOMMISSIONED` (TOML: `decommissioned_at`, `instance_id`, `moved_to_hint`) survives a database restore into the old home.

**Checked at:**

| Point | Behaviour |
|---|---|
| `skafferi.store.open_database(mode="rw")` | raises `DecommissionedError` (all processes, including the importer) |
| CLI dispatch | exit 78 (`EX_CONFIG`) printing `moved_to_hint`, except the allowlist: `decommission status`, `export` (read-only), `reactivate`, `version` |
| `skafferi serve` startup | enters **tombstone mode**: no scheduler, no MCP tools, `/health` returns `{"status": "decommissioned"}`; the process stays up so container restart policies do not loop |
| Scheduler job wrapper | checks both `$SKAFFERI_HOME/DECOMMISSIONED` and `instance_state.state` before every job; if either is decommissioned, the job is skipped and `serve` switches to tombstone mode |
| `services.guards` (after turn lock) | checks both `$SKAFFERI_HOME/DECOMMISSIONED` and `instance_state.state` before every mutation; refuses with `instance.decommissioned` |

**Lifecycle commands (local CLI):**

* `skafferi export --to PATH`: consistent copy via the SQLite backup API; in the copy, `instance_state` gets a fresh `instance_id` and `state = 'active'`. If the source `instance_state.state == 'decommissioned'`, prints a prominent warning reminding the operator to verify destination activation.
* `skafferi decommission --moved-to TEXT`: refuses while the serve lease is held ("stop the service first"); writes the DB marker, then the file marker.
* `skafferi reactivate --instance-id ID`: refuses while `run/serve.lock` is held (acquires `serve.lock` exclusively), opens DB with `allow_decommissioned=True`, requires typing the current `instance_id`, clears DB state + assigns a new `instance_id`, and unlinks `DECOMMISSIONED`.

Moving an install: stop `serve` → `export` → `decommission` → copy the export into the new `$SKAFFERI_HOME/skafferi.db` → `serve`.

### 4.4 `Dockerfile`

```dockerfile
# syntax=docker/dockerfile:1.7
FROM python:3.12-slim-bookworm AS build
COPY --from=ghcr.io/astral-sh/uv:0.5 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/skafferi
WORKDIR /src
COPY pyproject.toml uv.lock ./
COPY packages ./packages
RUN uv sync --locked --no-dev --all-packages --no-editable

FROM python:3.12-slim-bookworm
RUN groupadd --system --gid 10001 skafferi \
 && useradd --system --uid 10001 --gid skafferi --home-dir /data --no-create-home \
            --shell /usr/sbin/nologin skafferi \
 && install -d -o 10001 -g 10001 -m 0700 /data
COPY --from=build /opt/skafferi /opt/skafferi
ENV PATH=/opt/skafferi/bin:$PATH SKAFFERI_HOME=/data \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
VOLUME ["/data"]
USER 10001:10001
EXPOSE 8767
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 CMD ["skafferi", "healthcheck"]
ENTRYPOINT ["skafferi"]
CMD ["serve"]
```

Run contract: read-only root filesystem, a small `tmpfs` at `/tmp`, all capabilities dropped, `no-new-privileges`, `/data` the only writable path. The image contains no shell tools beyond the base, no `curl`, no compiler. Secrets arrive as files under `/data/secrets/` or via `SKAFFERI_SECRET_<NAME>_FILE` pointing at a Docker/Podman secret mount.

### 4.5 `compose.example.yaml`

```yaml
services:
  skafferi:
    image: ghcr.io/OWNER/skafferi:2
    restart: unless-stopped
    stop_grace_period: 30s                               # matches SIGTERM 25s drain + WAL checkpoint (§4.8)
    read_only: true
    tmpfs: ["/tmp:rw,noexec,nosuid,size=16m"]
    cap_drop: ["ALL"]
    security_opt: ["no-new-privileges:true"]
    user: "10001:10001"
    volumes:
      - ./skafferi-home:/data
      - ./skafferi-home/config.toml:/data/config.toml:ro     # hard mode (§3.3)
    ports:
      - "127.0.0.1:8767:8767"                            # expose via a reverse proxy, never 0.0.0.0
```

First-time bootstrap on Linux hosts: `mkdir -p skafferi-home && sudo chown 10001:10001 skafferi-home && chmod 0700 skafferi-home && docker compose run --rm skafferi init`. When `/data/config.toml` is missing, `skafferi serve` exits `78` (`EX_CONFIG`) with a message pointing to `skafferi init`. With a published port, set `[mcp] bind = "0.0.0.0:8767"` inside the container and keep `allowed_hosts` to the external host name; Host/Origin validation and bearer tokens stay mandatory on MCP routes, while loopback `GET /health` is exempt from external `allowed_hosts` (§4.7).

### 4.6 `systemd` unit

```ini
# deploy/systemd/skafferi.service
[Unit]
Description=skafferi grocery planning engine
Wants=network-online.target
After=network-online.target

[Service]
Type=exec
User=skafferi
Group=skafferi
Environment=SKAFFERI_HOME=/var/lib/skafferi
ExecStart=/opt/skafferi/bin/skafferi serve
ExecReload=/bin/kill -HUP $MAINPID
Restart=on-failure
RestartSec=10s
TimeoutStopSec=30s
StateDirectory=skafferi
StateDirectoryMode=0700
UMask=0077
LoadCredential=oda_email:/etc/skafferi/credentials/oda_email
LoadCredential=oda_password:/etc/skafferi/credentials/oda_password
# Hardening
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths=/var/lib/skafferi
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
ProtectClock=yes
ProtectHostname=yes
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
RestrictNamespaces=yes
RestrictRealtime=yes
RestrictSUIDSGID=yes
LockPersonality=yes
MemoryDenyWriteExecute=yes
SystemCallArchitectures=native
SystemCallFilter=@system-service
SystemCallFilter=~@privileged @resources
CapabilityBoundingSet=

[Install]
WantedBy=multi-user.target
```

A static `skafferi` system user (not `DynamicUser`) is used so operators can run admin commands as the same uid: `sudo -u skafferi SKAFFERI_HOME=/var/lib/skafferi skafferi limits show`. Because `CREDENTIALS_DIRECTORY` is unset outside the systemd service, admin commands that need store/enricher credentials (`skafferi auth test`, `skafferi run poll_tick`) MUST either store secrets in `/var/lib/skafferi/secrets/` (`0700`/`0600`) or pass `SKAFFERI_SECRET_<NAME>_FILE` / `CREDENTIALS_DIRECTORY` explicitly. CI/packaging tests SHOULD verify `MemoryDenyWriteExecute=yes` against installed C-extension wheels before locking the unit file.

### 4.7 Healthcheck

`skafferi healthcheck` exits 0 when: a non-blocking `flock(LOCK_EX | LOCK_NB)` probe on `run/serve.lock` confirms `serve` holds it (avoiding PID-reuse false positives), `skafferi.db` opens read-only, and `GET http://127.0.0.1:<port>/health` (via `skafferi.transport` with `allow_loopback_http=True`, exempt from external `[mcp] allowed_hosts`) answers within 3 s with `status` in `ok | degraded`. It never contacts a store, calendar or notifier (F11: no live probes on health). `/health` returns only `{"status", "schema", "version"}`; detailed health (auth validity from recent job outcomes, ceilings configured, calendar and notifier last results from `poll_state`) is `skafferi status` and an MCP read tool.

### 4.8 Signals & shutdown

* `SIGTERM` / `SIGINT`: stop accepting MCP requests, stop the scheduler from launching new jobs, wait up to 25 s for in-flight jobs and shielded mutating tool calls (00 §1.10 `asyncio.shield`), then `PRAGMA wal_checkpoint(TRUNCATE)` and release locks.
* `SIGHUP`: reload `prompts/` and `[logging]`; `[limits]` needs no reload (§3.3 item 5). Other config changes need a restart.

### 4.9 Logging

JSON lines to stderr (journald / container logs). Fields: `ts`, `level`, `event`, `household_id`, `job` or `tool`, `duration_ms`, `error_code`. Never logged: secrets, member labels, addresses, provider raw payloads, calendar summaries, message contents, token values or hashes.

---

## 5. Headless UX & `skafferi.cards`

### 5.1 What replaces the v1 SPA

v2.0 ships no SPA, no Architecture Atlas, no Glassbox and no Home Assistant Ingress. Their jobs move as follows:

| v1 surface | v2 replacement |
|---|---|
| Settings screens | `config.toml`, `household.toml`, `skafferi limits/config/token` CLI |
| Household statements, desk edits, questions | MCP tools (Spec 04) |
| Week / recipe / stock-check / swap / cart screens | `skafferi.cards` payloads through MCP (and `skafferi card <kind>` in a terminal) |
| Glassbox run audit | `action_log` (Spec 02) + `skafferi log` CLI + an MCP read tool |
| Architecture Atlas | `docs/` |
| Ingress push deep links | §8 |

### 5.2 Payload contract

```python
# packages/skafferi/src/skafferi/cards/__init__.py
from enum import StrEnum

class CardKind(StrEnum):
    WEEK = "week"
    RECIPE = "recipe"
    STOCK_CHECK = "stock_check"
    SWAP_PICKER = "swap_picker"
    CART_SUMMARY = "cart_summary"

type JsonValue = None | bool | int | str | list["JsonValue"] | dict[str, "JsonValue"]

@dataclass(frozen=True, slots=True)
class CardPayload:
    kind: CardKind
    schema_version: int                 # bumped on any breaking change to `data`
    data: Mapping[str, JsonValue]       # structured, no floats, Money as {amount_minor, currency, display}
    text: str                           # plain text, always present, <= 2000 chars, no Markdown
    html: str | None                    # only when include_html=True

def render(
    view: CardView,                     # union of skafferi.services.views.{Week,Recipe,StockCheck,SwapPicker,CartSummary}View
    *,
    locale: Locale,
    include_html: bool = False,
    image_hosts: frozenset[str] = frozenset(),   # from the active ProviderHandle (§1.5)
) -> CardPayload: ...
```

Every MCP client gets `data` + `text`. A client that renders HTML cards gets `html` only when it asks (`include_html=true`) on a card-returning tool; MCP framing (structured content plus an embedded `text/html` resource) is Spec 04's.

### 5.3 Card kinds

Data shapes carry forward v1 `t3_cards.py` with money and quantities typed:

| Kind | `data` essentials |
|---|---|
| `week` | `cycle_id`, `anchor_on`, `deadline` (local), `days[]: {date, weekday, title, recipe_id, minutes, portions, status ∈ planned·ordered·delivered·skipped·away·missing·sold_out, image_url?}` (`skafferi.services.views` maps `dinner_plan.status`: `proposed`/`accepted` -> `planned` or `ordered`/`delivered` per purchase state, `dropped` -> `skipped`) |
| `recipe` | `recipe_id`, `title`, `portions`, `minutes`, `difficulty`, `intro`, `thaw[]`, `ingredients[]: {label, amount, group, status ∈ bought·at_home·theirs·missing}`, `steps[]`, `tips[]` |
| `stock_check` | `items[]: {item_id, label, last_bought_on, expected_left, mistake_cost}` (1 to 10 items); answer labels come from the locale pack |
| `swap_picker` | `replacing`, `options[]: {title, price_diff?, why: {code, params, text}, is_dinner}` (max 5) |
| `cart_summary` | `total`, `budget`, `headroom`, `lines_count`, `changes[]: {label, change, why: {code, params, text}}` (max 12), `auto_lessons[]: {lesson_id, summary}` |

All card inputs pass through allowlisted view DTOs in `skafferi.services.views` before rendering or caching (no raw payloads, secrets, addresses, or internal paths). CLI `skafferi card <kind>` accepts `--date` / `--recipe-id` for `recipe` and `swap_picker`. v1 `cooking_mode` (timers, Wake Lock, WebAudio) is dropped: it needs JavaScript and does not fit the budget.

### 5.4 HTML contract

* `<!doctype html><html lang="{locale}">`, one inline `<style>`, no `<script>`, no forms, no event handlers, no external CSS or fonts, no links to skafferi-hosted URLs.
* Images only from `https://` URLs whose host is in `image_hosts`; anything else renders an inline SVG placeholder (v1 `_safe_img_url` generalised from one hard-coded host to the provider's declaration).
* All text through `html.escape(quote=True)`; `data` is never embedded as raw JSON.
* T3-compatible theme variables with fallbacks (`var(--card, #fff)`, `--foreground`, `--muted-foreground`, `--secondary`, `--border`, `--primary`, `--primary-foreground`, `--accent-surface`, `--accent-foreground`, `--warning`, `--warning-surface`, `--success`, `--destructive`, `--destructive-surface`, `--radius`, `--font-sans`, `--font-mono`); transparent `html, body`, no `vh`, fluid grid, `@media (max-width: 440px)`.
* At most 48 KiB per card; lists truncate with a localized "+N more" line.
* Budget: HTML/CSS rendering modules under `skafferi/cards/` ≤ 400 non-blank, non-comment lines including CSS (`test_cards_budget.py`).

---

## 6. `CalendarSource`

### 6.1 Types (owned by `skafferi.presence`)

```python
# packages/skafferi/src/skafferi/presence/calendar.py
class EventClassification(StrEnum):         # == calendar_events.classification CHECK set (Spec 02)
    NORMAL = "normal"
    EATING_OUT = "eating_out"
    GUESTS = "guests"
    TIME_SQUEEZED = "time_squeezed"
    AWAY = "away"
    COVERED = "covered"
    EVENT = "event"

class ClassifiedBy(StrEnum):                # == calendar_events.classified_by
    MODEL = "model"
    HUMAN = "human"
    RULE = "rule"

@dataclass(frozen=True, slots=True)
class TimeWindow:
    start: datetime                         # aware UTC, inclusive
    end: datetime                           # aware UTC, exclusive; 0 < end - start <= 62 days

@dataclass(frozen=True, slots=True)
class CalendarEvent:
    uid: str                                # stable per occurrence (§6.3), 1..512 chars
    summary: str                            # UNTRUSTED text, truncated to 200 chars at ingest
    starts_at: datetime                     # aware UTC
    ends_at: datetime                       # aware UTC, exclusive, >= starts_at
    all_day: bool
```

### 6.2 Protocol (owned by `skafferi.calendar`)

```python
# packages/skafferi/src/skafferi/calendar/__init__.py
@dataclass(frozen=True, slots=True)
class CalendarFetch:
    events: tuple[CalendarEvent, ...]       # sorted by (starts_at, uid)
    complete: bool                          # True only if the entire window was read successfully
    fetched_at: datetime

class CalendarUnavailable(Exception):
    def __init__(self, code: str) -> None: ...   # e.g. "calendar.http_401", "calendar.parse_error"

@runtime_checkable
class CalendarSource(Protocol):
    @property
    def source_key(self) -> str: ...        # stored verbatim in calendar_events.source_key, e.g. "ics:family"
    async def fetch(self, window: TimeWindow, /) -> CalendarFetch: ...
    async def aclose(self) -> None: ...
```

Implementations receive `Transport`, `Clock`, household `ZoneInfo` and their config section at construction (by `skafferi.app`). All network access is through `skafferi.transport` with budget key `calendar:<household_id>`.

| Implementation | `source_key` | Fetch |
|---|---|---|
| `IcsCalendarSource` | `ics:<slug>` | `GET` of the secret ICS URL (restricted to `[calendar.ics] allowed_hosts` via `skafferi.transport`, preventing arbitrary cross-host redirects; Google Calendar works via its private ICS URL); parse with `icalendar`; expand `RRULE`/`RDATE`/`EXDATE` inside the window with `recurring-ical-events`. |
| `CalDavCalendarSource` | `caldav:<slug>` | One `REPORT` (`calendar-query` with `<c:time-range>` and `<c:expand>`) on the configured calendar collection URL, Basic auth from secrets, implemented directly over `skafferi.transport`. Parse XML with `defusedxml` (preventing XXE/entity-expansion attacks) and `VCALENDAR` data with `icalendar`. |
| `HaCalendarSource` | `ha:<entity_id>` | `GET {base_url}/api/calendars/{entity_id}?start=..&end=..` with a bearer token from secrets. No implicit supervisor token (v2 is not an add-on). |
| `NullCalendarSource` | `none` | Returns `CalendarFetch(events=(), complete=True, fetched_at=now)` without I/O. |

### 6.3 Normalisation rules (all implementations)

* `uid`: the source UID; for recurring instances `f"{UID}#{RECURRENCE-ID or DTSTART as UTC Z}"`. If a source supplies no UID: `"anon-" + sha256(summary + "\x1f" + start)[:24]` (v1 fell back to `summary@start` in clear).
* All-day events (`DATE` values): `starts_at` = local midnight of the start date in the household timezone converted to UTC; `ends_at` = local midnight of the exclusive end date (ICS `DTEND` and HA are exclusive; 00 §3.5). Missing `DTEND` = start + 1 day (all-day) or start (timed).
* Floating times are interpreted in the household timezone. `TZID`s resolve via `zoneinfo`; unknown `TZID` = household timezone, with a `calendar.unknown_tzid` count in `poll_state.detail_json`.
* Attendees, descriptions, locations, organisers and raw payloads are discarded at the adapter. Only `summary` survives, marked untrusted (prompt-injection surface, v1 `untrusted_title`).

### 6.4 Sync & classification lifecycle (fixes the v1 silent-empty bug)

All writes go through `services.presence.sync_calendar(now)`, under the turn lock, into `calendar_events` (Spec 02; columns `starts_at`, `ends_at`, `classification`, `classified_by`, `classified_at`, `tombstoned_at`).

```mermaid
stateDiagram-v2
    [*] --> Unclassified: first fetch (classification NULL)
    Unclassified --> Classified: rule / model / human classifies
    Classified --> Unclassified: summary_sha256 changed and classified_by != human
    Classified --> Classified: time moved (keeps classification, presence recomputed)
    Unclassified --> Tombstoned: absent from a complete fetch
    Classified --> Tombstoned: absent from a complete fetch
    Tombstoned --> Classified: reappears (summary unchanged)
    Tombstoned --> Unclassified: reappears (new or changed summary)
```

1. **Upsert:** `(household_id, source_key, uid)`; update `summary`, `summary_sha256`, `starts_at`, `ends_at`, `all_day`, `last_seen_at`; clear `tombstoned_at`.
2. **Preserve classification:** an upsert never overwrites a non-NULL `classification` (v1 `store_event` `COALESCE` guard, 00 §3.5), except: if `summary_sha256` changed and `classified_by <> 'human'`, set `classification`, `classified_by`, `classified_at` to NULL and `affects_dinner = 0` (re-ask; the meaning may have changed). A human classification is never reset.
3. **Tombstone only on complete fetches:** events in the window missing from a `complete=True` fetch get `tombstoned_at = now`. A `CalendarUnavailable` or `complete=False` fetch deletes and tombstones nothing (same philosophy as the cart mass-empty guard, 00 §1.2).
4. **Classify:** deterministic rules first (stated `presence_slots` overlapping the event; household rules in Spec 03), then the brain via an MCP tool that writes `classification` + `classified_by = 'model'`, then human corrections (`classified_by = 'human'`). `guests` classifications carry `guests_adults` / `guests_children`, bounded like v1 `enforce_event_headcount`.
5. **Recompute presence:** after any change, `presence` recomputes calendar-sourced `presence_slots` for affected dates (effective-dated rows, Spec 02). Stated slots always win (00 §3.5).

### 6.5 The v1 bug and how v2 makes it impossible

`v1:src/oida/mcp_tools.py` `unclassified_calendar_events()` selected `start_at`, `end_at` and filtered `occasion IS NULL` from a table whose columns are `starts_at`, `ends_at`, `classification`, then caught `sqlite3.OperationalError` and returned `[]`; `get_situation()["untrusted_calendar_events"]` was therefore always empty. v2 closes the class three ways: the query lives as a constant in `skafferi.store` using interval overlap bounds (`SELECT uid, summary, starts_at, ends_at FROM calendar_events WHERE household_id = ? AND classification IS NULL AND tombstoned_at IS NULL AND starts_at < ? AND ends_at > ? ORDER BY starts_at, uid LIMIT 20`, catching multi-day trips already underway at `window.start`, served by `ix_calendar_events_unclassified`), it is `EXPLAIN`-checked in CI (`test_sql_statements.py`), and swallowing SQL errors is banned (AST rule R4).

---

## 7. `Notifier`

### 7.1 Types & protocol (owned by `skafferi.notify`)

```python
# packages/skafferi/src/skafferi/notify/__init__.py
class NotificationCategory(StrEnum):
    ERROR = "error"
    DEADLINE = "deadline"
    BUDGET = "budget"
    QUESTION = "question"
    DINNER = "dinner"
    THAW = "thaw"
    LEARNED = "learned"
    SOLD_OUT = "sold_out"
    CART = "cart"

@dataclass(frozen=True, slots=True)
class Notification:
    tag: str                                # ^skafferi-[a-z0-9-]{1,64}$ (== inbox_items.notify_tag CHECK)
    fingerprint: str                        # content identity; same (tag, fingerprint) is never resent
    category: NotificationCategory
    title: str                              # <= 80 chars, rendered by skafferi.locale
    body: str                               # <= 480 chars, self-contained (§8.1)
    link: str | None                        # validated per §8; None in informational mode unless provider_links = true
    urgency: Literal["normal", "time_sensitive"]

@dataclass(frozen=True, slots=True)
class NotifyResult:
    delivered: bool
    error_code: str | None                  # e.g. "notify.http_401"; None when delivered

@runtime_checkable
class Notifier(Protocol):
    @property
    def name(self) -> str: ...              # "ha" | "webhook" | "none"
    @property
    def supports_replace(self) -> bool: ... # a newer push with the same tag replaces the older one on the device
    async def send(self, notification: Notification, /) -> NotifyResult: ...
    async def aclose(self) -> None: ...
```

Notifiers never raise for delivery failures; they return `NotifyResult(delivered=False, error_code=...)`. They never see the database.

### 7.2 Notification gate (`services.notify_gate`)

Every push goes through one gate, under the turn lock:

1. **Dedup:** skip if `inbox_items` already has `notified_at` (or `ignored_at`) for this `(item_id, fingerprint)` (v1 `inbox.pushable()`).
2. **One tag per thing, no stacking:** tags are stable per inbox item (`"skafferi-" + slug(item_id)`), with fixed shared tags where newest-wins is the intent: `skafferi-budget`, `skafferi-dinner`, `skafferi-thaw`, `skafferi-deadline`. With `supports_replace = True` (HA companion `data.tag`), a newer fingerprint replaces the older push on the lock screen. With `supports_replace = False` (generic webhook), a tag is re-sent only for `error` and `deadline` categories when the fingerprint changes; other categories send once per item lifetime.
3. **Per-cause error dedup (F2):** skip pushing an `error` if `SELECT 1 FROM inbox_items WHERE household_id = ? AND error_code = ? AND notified_at >= ? AND resolved_at IS NULL` matches within 7 days. Clear `resolved_at = NULL` only when emitting a new push for a recurred error.
4. **Quiet hours and daily cap:** `[notify] quiet_hours` and `max_per_day`; `urgency = "time_sensitive"` (deadline within `late_hours`, failed cart sync) bypasses both.
5. **Persist then stamp:** every notification is appended to `messages` (`channel = 'notification'`) whether or not it is pushed. `NotifyGate` is the **sole writer** of `inbox_items.notified_at`, stamping it only after `delivered = True`. Claim state lives separately in `inbox_items.claimed_at` / `thread_id` so claiming never suppresses or blocks delivery.

### 7.3 `HaRestNotifier`

`POST {base_url}/api/services/notify/{service}` (service validated `^[a-z0-9_]+$`) with bearer token from secrets, through `skafferi.transport` (budget key `notify:<household_id>`):

```json
{"title": "...", "message": "...",
 "data": {"tag": "skafferi-...", "group": "skafferi",
          "url": "<link>", "clickAction": "<link>",
          "push": {"interruption-level": "time-sensitive"}}}
```

`url` and `clickAction` are both set (iOS/macOS and Android, v1 parity) only when `link` is non-NULL. `push.interruption-level` only for `time_sensitive`. `supports_replace = True`. `dinner_service = ""` suppresses `dinner`/`thaw` categories (v1 `ha_dinner_notify_service`). Actionable buttons and lock-screen reply (v1 `SKAFFERI_REPLY_`, `SKAFFERI_ANSWER_`, `SKAFFERI_APPLY_`) are not sent in v2.0: they need an HA event listener the headless core does not run. Answers happen in the chat client or CLI.

### 7.4 `WebhookNotifier`

Replaces `AppriseNotifier` in v2.0 so **zero** outbound HTTP bypasses `skafferi.transport` (`allowed_hosts`, `follow_redirects=False`, `trust_env=False`, persistent `transport_budgets` key `notify:<household_id>`). Posts to the secret URL in `notify_webhook_url` (validated against `[notify.webhook] allowed_hosts`) using compact JSON (`{"title", "body", "tag", "category", "urgency", "link"}` or `ntfy`/`pushover` body adapter, ~50 LOC). `supports_replace = False` (except `ntfy` header mode). `apprise` is deferred to v2.1+ as an optional user-approved trade-off.

### 7.5 `NullNotifier`

`name = "none"`, `supports_replace = True`, returns `NotifyResult(delivered=True, error_code=None)` without I/O. Its delivery channel is the `messages` row the gate always writes, which MCP clients read.

---

## 8. Headless Push Deep Links

v1 pushes linked into the Ingress SPA (`{ui_url}/saker/<item>`) or, in T3 inbox mode, to a rendered chat thread URL. v2 has no SPA, so the link target is configurable with `[notify] link_mode`.

### 8.1 `informational` (default)

* The push text is the whole message: what happened, by when, and what to do, rendered from a `Reason` by the locale pack. Example shape (nb pack): title "Handlekurven er klar", body "Bestill innen kl. 20:00 i dag. 41 varer, 2 310 kr av 2 500 kr."
* `link` is `None`, except store-hosted `https` links when `provider_links = true` and the action really happens there (the provider's cart page, a store dinner page; v1 dinner push parity). Provider links come from the `ProviderHandle`, are `https` only, and their host must be one the provider declares.
* Works with every notifier, every phone, no reachable skafferi HTTP endpoint and no client app.

### 8.2 `client_url_template` (carries forward v1 `t3_thread_url_template`)

For households that run a chat client with deep links (T3 or similar):

1. A client claims an inbox item through the MCP tool `register_inbox_thread(item_id, fingerprint, thread_id)` (Spec 04). The service validates `thread_id` against `^[A-Za-z0-9_.:-]{1,128}$` with no `..` (also a CHECK on `inbox_items.thread_id`, Spec 02), checks the item is live (`ignored_at IS NULL AND resolved_at IS NULL`) with that fingerprint, and records the claim **without touching `notified_at`** (except clearing `notified_at` only if `thread_id` changed from `NULL` or a different thread so a late claim can emit a linked replacement push):

   ```sql
   UPDATE inbox_items
      SET thread_id  = ?,
          claimed_at = ?,
          notified_at = CASE
              WHEN thread_id IS NOT DISTINCT FROM ? THEN notified_at
              ELSE NULL
          END
    WHERE household_id = ?
      AND item_id      = ?
      AND fingerprint  = ?
      AND ignored_at IS NULL
      AND resolved_at IS NULL;
   ```

   `NotifyGate` (§7.2) remains the sole writer of `notified_at` after `delivered = True`. Claiming during the 45-minute hold window no longer suppresses the push, and a late claim after an informational push can still replace it.

2. The link is `client_url_template` with `{thread_id}` (percent-encoded, safe `":-_."`) and optional `{environment_id}` substituted (v1 `render_thread_url`). The template MUST contain `{thread_id}`; the rendered URL's scheme MUST be in `allowed_link_schemes` (default `https`, `t3-thread`), otherwise the push degrades to informational and `skafferi config check` reports it.
3. **Hold and fallback:** for `error` and `question` items the gate waits up to `hold_minutes` (default 45, measured from `inbox_items.first_seen_at`) for a claim. Within `late_hours` of a cut-off it never holds. An unclaimed item after the hold is pushed informationally.
4. **Tag dedup:** the push uses the item's stable tag, so a later claimed push replaces the earlier informational one on devices that support replace.

### 8.3 Why not revive an SPA

* The headless thesis: one hardened MCP surface. Every SPA screen re-renders what a tool already returns and drifts from it (F17: a hand-maintained tool map misclassified 13 mutating tools as reads).
* An SPA needs its own auth, sessions, CSRF, Host/Origin checks, a public route through a proxy, and a Norwegian string surface per screen: a second attack and maintenance surface for little gain.
* Chat clients that render cards already show `week`, `recipe` and `cart_summary`; pushes that are self-contained need no destination at all.

### 8.4 Optional signed read-only card link (Deferred to v2.1+)

| | |
|---|---|
| **Shape** | One route, `GET /c/{token}`, on the `serve` HTTP port. `token = base64url(item_id, card_kind, cycle_id, exp)` + HMAC-SHA256 with secret `card_link_key`; TTL 24 h; renders the same `skafferi.cards` HTML read-only; no cookies, no JavaScript; `Content-Security-Policy: default-src 'none'; img-src https://<image_hosts>; style-src 'unsafe-inline'`, `Referrer-Policy: no-referrer`, `Cache-Control: no-store`. Off by default (`[notify] card_links = false`). |
| **For** | Glanceable rich content (week plan, recipe, cart summary) from a push, for households that do not use a chat client. No app install. Reuses the card renderer, so no new UI code. |
| **Against** | The `serve` port must be reachable from phones (reverse proxy or VPN), creating the first non-MCP HTTP surface. Links can be forwarded, and cards contain household meal and cart data. Needs key rotation and expiry handling. Partly re-opens the SPA door. |
| **Status** | Deferred to v2.1+ (locked for v2.0). If enabled in a future release, it stays behind a flag and gets its own security review. |

---

## 9. Resolved Design Decisions

1. **Spec numbering (resolved):** Locked in §0.1 and Spec 04 §0.1 (`03` = engines + replay, `04` = providers/transport/services/MCP/CLI; `00` remains unmodified audit input).
2. **Signed card link (§8.4) — Locked:** Deferred to v2.1+. v2.0 ships `informational` (default) and `client_url_template`.
3. **Lock-screen actions (§7.3) — Locked:** Dropped for v2.0.
4. **`household.toml` auto-apply (§3.4) — Locked:** Explicit `skafferi household apply` retained so hard allergen rules never apply silently on boot.
5. **One household per `$SKAFFERI_HOME` (§3.2, Spec 04 §5.4) — Locked:** Multi-household schema preserved while `serve` pins one `[household] id` for v2.0.
6. **Apprise vs `WebhookNotifier` (§7.4) — Locked:** v2.0 ships `HaRestNotifier` + `WebhookNotifier` over `skafferi.transport` + `NullNotifier`; `Apprise` dropped for v2.0 (deferred to v2.1+).

---

## Appendix A: v1 Cross-References Resolved Here

| v1 source / 00 ref | v1 behaviour | v2 location |
|---|---|---|
| `v1:src/oida/config.py`, `v1:src/oida/cli.py` (`MOVED`) | CLI-only guard | §4.3 sentinel at DB open, serve, scheduler, guards |
| `v1:src/oida/config.py` (`settings_customise_sources`) | docstring and code disagree; keyring and `.env` sources | §3.6 single `PRECEDENCE`; no keyring, no `.env` |
| `v1:src/oida/mcp_tools.py` (`unclassified_calendar_events`) | wrong column names, error swallowed | §6.5 |
| `v1:src/oida/ha/bridge.py`, `v1:src/oida/inbox.py` | Ingress links, T3 thread links, `tag` dedup, claim/unclaim | §7.2, §8 |
| `v1:src/oida/t3_cards.py` | six card kinds, one hard-coded image host | §5 (five kinds, provider-declared hosts, no JS) |
| `v1:addon/run.sh` | tmpfs secret staging for the add-on | §3.5 file secrets, `LoadCredential`, `_FILE` env |
| 00 §1.6 `agent_limits` | SQLite table below the agent | §3.3 `[limits]` in TOML, CLI-only writer |
| 00 §1.7 wall-clock fallbacks | `date.today()` defaults in engines | §1.8 `Clock`, §2.3 `domain-purity`, §2.4 R1 |
| 00 §1.9 / F15 test isolation | autouse fixtures | §1.7 `test_isolation_fixture.py` |
| 00 §1.10 turn lock, `asyncio.shield` | per-household serialisation | §4.2, §4.8 |
| F11 health without live probes | preflight | §4.7 |
| F17 duplicate tool map | Glassbox misclassification | §5.1, §8.3 (no second UI registry) |
