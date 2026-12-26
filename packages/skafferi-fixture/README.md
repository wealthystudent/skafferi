# skafferi-fixture

Offline fixture store for [skafferi](https://github.com/wealthystudent/skafferi). Use it to try skafferi without a store account, to run replay benchmarks, and in tests. It makes no network calls.

Alpha software.

All products, orders, prices and households in this package are synthetic. They are generated and do not describe any real household or store.

## Use

Not on PyPI yet. Install from a checkout of the repository:

```bash
pip install ./packages/skafferi ./packages/skafferi-fixture
skafferi init --store fixture --locale en
skafferi auth test
skafferi run poll_tick
skafferi status
```

It also ships five synthetic irregular-cadence household archetypes (A1 to A5) and fault injection switches for contract tests.

Licensed under Apache-2.0.
