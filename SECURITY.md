# Security

## Reporting a vulnerability

Please report security problems privately through GitHub: open the repository's **Security** tab and choose **Report a vulnerability**. Do not open a public issue.

Include what you found, how to reproduce it and which version or commit you tested. Leave out real credentials and personal data.

This is a hobby project with one maintainer. I aim to reply within two weeks and will credit you in the fix unless you prefer otherwise.

## Supported versions

Only the latest commit on `main` gets fixes while the project is in alpha.

## Scope

In scope: the MCP server and its auth, token handling, the local CLI trust boundary, secret storage, the HTTP transport and the provider packages.

Out of scope: wrong allergen data from third parties (see the README), Oda or Kassal.app themselves, and setups that expose `skafferi serve` beyond loopback without TLS.
