# Design specs

These are the detailed design documents skafferi was built from. Code comments cite them as `Spec NN §x.y`, and CI checks the schema index in spec 02 against the SQL migration (`tools/schema_index.py --check`).

| Spec | Covers |
|---|---|
| [00](00-v1-quirks-and-invariants.md) | Invariants and store quirks carried over from v1 |
| [01](01-architecture-and-workspace.md) | Workspace, import contracts, config, secrets, runtime, cards, calendar, notifications |
| [02](02-identity-and-schema.md) | Domain types, allergens, purchases, SQLite schema, v1 importer |
| [03](03-consumption-composer-replay.md) | Deterministic engines and zero-leak replay |
| [04](04-providers-transport-mcp.md) | Transport, providers, services, MCP, CLI, scheduler |

Notes for readers:

- "v1" is the earlier private version of this project, originally named `oida`. `v1:...` paths point into that code, which is not published.
- The specs were written before the code. Where they disagree, the code and its tests win. Fixes to the specs are welcome.
- Benchmark figures come from synthetic archetypes. Figures from real order histories are not published.
