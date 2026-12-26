# skafferi-oda

Oda store provider for [skafferi](https://github.com/wealthystudent/skafferi). It reads your Oda catalog, order history, delivery slots, recipes and cart, and writes cart lines that skafferi plans. It never checks out or pays.

Alpha software.

## Read this before you use it

- **Unofficial.** Oda now offers an [official MCP server](https://oda.com/mcp) with [developer terms](https://oda.com/no-en/legal/mcp-developer-terms/), but this package has not yet been migrated to it. `skafferi-oda` talks to the private web API behind the Oda website and can break at any time.
- **It logs in with your Oda email and password.** They are stored as `0600` files under `$SKAFFERI_HOME/secrets/` and sent only to `oda.com`.
- **Automated web API access may violate Oda's terms.** Your account may be suspended. Use it at your own risk.
- It sends an honest User-Agent, keeps hard rate limits and request budgets, and stops on bot challenges instead of trying to bypass them.

## Install

Not on PyPI yet. Install from a checkout of the repository:

```bash
pip install ./packages/skafferi ./packages/skafferi-oda
skafferi init --store oda
skafferi auth set oda_email
skafferi auth set oda_password
skafferi auth test
```

## Allergen data

Allergen information from Oda is third party data and may be wrong or missing. Oda presents it as informational only. skafferi is not a medical or food safety device. Always read the physical package.

## Disclaimer

Not affiliated with, endorsed by, or sponsored by Oda Norway AS or Oda Group.

Licensed under Apache-2.0.
