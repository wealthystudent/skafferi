# skafferi

Core of [skafferi](https://github.com/wealthystudent/skafferi): a store-agnostic, deterministic grocery planning engine with a hardened MCP server, a local CLI, HTML cards, and a SQLite store.

Alpha software. Pair it with a store provider — `skafferi-fixture` (offline demo/tests), `skafferi-oda` (Oda, unofficial web API — see its README), or your own provider package (see `docs/PROVIDERS.md`). `skafferi-kassal` is an optional EU-14 allergen enricher.

Not on PyPI yet. Install from a checkout of the repository:

```bash
pip install ./packages/skafferi ./packages/skafferi-fixture
skafferi init --store fixture --locale en --demo
skafferi preflight
skafferi status
```

See the [project README](https://github.com/wealthystudent/skafferi#readme) for quickstart, MCP scopes, the T3 Code setup guide, and the allergen safety notice.

`skafferi` is not a medical or food safety device. Allergen data comes from third parties and may be wrong. Always read the physical package.

Not affiliated with, endorsed by, or sponsored by Oda Norway AS, Oda Group, Kassal.app, or T3 Code.

Licensed under Apache-2.0.
