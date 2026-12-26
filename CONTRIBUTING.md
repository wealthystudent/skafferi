# Contributing

Thanks for your interest. skafferi is alpha software with one maintainer, so replies can take a while.

## Before you start

- For anything bigger than a small fix, open an issue first so we can agree on the approach.
- Security problems go through [SECURITY.md](SECURITY.md), not public issues.
- Never include real order history, receipts, credentials, tokens, addresses or other personal data in issues, tests or fixtures. Use the synthetic fixture data.

## Setup

You need Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync --all-packages
make check
```

`make check` runs the same gate as CI: lock check, `ruff format`, `ruff check`, strict `mypy`, `import-linter`, the determinism check and `pytest`. It must pass before a PR can be merged. Tests run without network access.

## Guidelines

- Keep engines deterministic. No wall clock, no ambient randomness, no I/O and no LLM calls below the service layer. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).
- Respect the import layers. `make imports` tells you when you cross one.
- Store specific code belongs in its provider package.
- Never add checkout, payment, CAPTCHA or WAF bypass code. It will not be merged.
- Add or update tests with every change, and a line in [CHANGELOG.md](CHANGELOG.md) under Unreleased when users would notice.
- Keep commits and PR descriptions short and focused.

## License

By contributing you agree that your contribution is licensed under the [Apache-2.0](LICENSE) license.
