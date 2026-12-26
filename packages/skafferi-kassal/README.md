# skafferi-kassal

Optional EU-14 allergen and GTIN enricher for [skafferi](https://github.com/wealthystudent/skafferi), backed by the [Kassal.app](https://kassal.app) API. It adds allergen and barcode data to products your store provider already knows about. It is not a store and never touches your cart.

Alpha software.

## Install

You need your own Kassal.app API key. Not on PyPI yet. Install from a checkout of the repository:

```bash
pip install ./packages/skafferi ./packages/skafferi-kassal
skafferi auth set kassal_api_key
```

Then enable it in `$SKAFFERI_HOME/config.toml`:

```toml
[enrichers.kassal]
enabled = true
api_key_secret = "kassal_api_key"
```

## Allergen data

Kassal.app data is third party data and may be wrong, missing or out of date. Kassal.app presents it as informational only. skafferi merges it conservatively (contains beats may contain beats free) but cannot make it correct. skafferi is not a medical or food safety device. Always read the physical package.

## Disclaimer

Not affiliated with, endorsed by, or sponsored by Kassal.app. Follow Kassal.app's API terms and rate limits.

Licensed under Apache-2.0.
