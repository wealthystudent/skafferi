# skafferi

Core of [skafferi](https://github.com/wealthystudent/skafferi): a deterministic grocery planning engine with a hardened MCP server, a local CLI and a SQLite store.

Alpha software. You also need a store provider: `skafferi-oda` (unofficial, see its README) or `skafferi-fixture` (offline, synthetic data). `skafferi-kassal` is an optional allergen enricher.

Not on PyPI yet. Install from a checkout of the repository:

```bash
pip install ./packages/skafferi ./packages/skafferi-fixture
skafferi init --store fixture --locale en
skafferi status
```

See the [project README](https://github.com/wealthystudent/skafferi#readme) for setup, MCP scopes and the allergen safety notice.

skafferi is not a medical or food safety device. Allergen data comes from third parties and may be wrong. Always read the physical package.

Not affiliated with, endorsed by, or sponsored by Oda Norway AS, Oda Group, or Kassal.app.

Licensed under Apache-2.0.
