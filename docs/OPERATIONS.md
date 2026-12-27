# Operations

How to install, configure, run and look after `skafferi`.

> **Allergen safety.** skafferi is not a medical or food safety device. Allergen data comes from third parties (the store and Kassal.app) and may be wrong or missing. Both describe it as informational only. Always read the physical package.

## 1. Installation Options

`skafferi` core has zero store-client dependencies and runs with `skafferi-oda` (unofficial, see the README) or `skafferi-fixture` (offline, synthetic data). `skafferi-kassal` is strictly optional; households without a Kassal.app API key do not need to install or enable it.

### Standalone Python (`uv` / virtualenv)

Install from a local checkout or built wheels (`uv build --all-packages`):

```bash
# Create an isolated runtime environment matching deploy/systemd/skafferi.service
uv venv /opt/skafferi --python 3.12
uv pip install --python /opt/skafferi/bin/python ./packages/skafferi ./packages/skafferi-oda

# Optional: add Kassal.app EU-14 allergen/GTIN enricher
uv pip install --python /opt/skafferi/bin/python ./packages/skafferi-kassal
```

### Docker Compose (Recommended)

See [`Dockerfile`](../Dockerfile) and [`compose.example.yaml`](../compose.example.yaml). No image is published. `docker compose build` builds `skafferi:local` from your checkout. Base images are pinned by digest.

- Runs as non-root `10001:10001` with `read_only: true`, `cap_drop: ["ALL"]`, `no-new-privileges:true`, and `tmpfs` at `/tmp`.
- `stop_grace_period: 30s` matches `skafferi serve`'s shared 25-second SIGTERM drain of shielded mutations and in-flight jobs plus `PRAGMA wal_checkpoint(TRUNCATE)`.
- `HEALTHCHECK` invokes `skafferi healthcheck`, which verifies `run/serve.lock`, read-only SQLite access, and loopback `GET /health` (exempt from external `[mcp] allowed_hosts`).
- Always keep private household data (`SKAFFERI_DATA_DIR`, e.g. `/var/lib/skafferi`) **outside** any git checkout.

First-time Linux bootstrap (initialize BEFORE enabling the read-only `config.toml` mount):

```bash
export SKAFFERI_DATA_DIR=/var/lib/skafferi
sudo install -d -o 10001 -g 10001 -m 0700 "$SKAFFERI_DATA_DIR"
docker compose -f compose.example.yaml build
docker compose -f compose.example.yaml run --rm skafferi init
```

Before starting the container with a published port, read [section 3](#3-exposing-mcp-beyond-loopback), then edit `"$SKAFFERI_DATA_DIR/config.toml"` to set `[mcp] bind = "0.0.0.0:8767"` and configure `[mcp] allowed_hosts` with every host header MCP clients will send (for example your external hostname, plus `"127.0.0.1:8767"` if you also run local loopback MCP smoke tests). Loopback `GET /health` from inside the container always succeeds without adding `127.0.0.1` to `allowed_hosts`. Once configured, you may uncomment the read-only `config.toml:ro` bind mount in `compose.example.yaml` for hard mode (`[limits]` editable on host only) and run `docker compose -f compose.example.yaml up -d`.

### systemd Service

See [`deploy/systemd/skafferi.service`](../deploy/systemd/skafferi.service).

- Install the Python environment at `/opt/skafferi` as shown above and create the static `skafferi` system user (`useradd --system --home-dir /var/lib/skafferi --shell /usr/sbin/nologin skafferi`).
- Uses `StateDirectory=skafferi`, `StateDirectoryMode=0700`, `UMask=0077`, `TimeoutStopSec=30s`, and `ExecReload=/bin/kill -HUP $MAINPID` (reloads `prompts/` and `[logging]`; `[limits]` is re-read live via stat cache without restart).
- By default, store secrets in `/var/lib/skafferi/secrets/` (`0700`/`0600`, owned by `skafferi`), which works identically for the service and interactive CLI admin commands (`sudo -u skafferi SKAFFERI_HOME=/var/lib/skafferi /opt/skafferi/bin/skafferi auth test`). Optionally, uncomment the `LoadCredential=` lines in `skafferi.service` if you prefer root-managed credentials under `/etc/skafferi/credentials/` (in that case pass `SKAFFERI_SECRET_<NAME>_FILE` for interactive CLI commands).

## 2. Configuration, Secrets, and Limits

`$SKAFFERI_HOME` resolves in order: `--home PATH`, `SKAFFERI_HOME`, `${XDG_STATE_HOME:-~/.local/state}/skafferi`. Note that `--json` and `--home` are global flags placed **before** the subcommand (`skafferi --json status`).

```bash
# Initialize $SKAFFERI_HOME (0700 dirs, starter config.toml with fail-closed ceiling, skafferi.db)
skafferi init --store oda --household-id home --timezone Europe/Oslo --locale nb --currency NOK

# Store Oda credentials in 0600 files under $SKAFFERI_HOME/secrets/ (never env values or config.toml)
skafferi auth set oda_email
skafferi auth set oda_password

# Optional Kassal.app API key (only if [enrichers.kassal] enabled = true)
skafferi auth set kassal_api_key

# Verify permissions, config, secrets, and providers
skafferi config check
skafferi auth test
skafferi auth probe
```

Spending ceilings and the kill switch live strictly in `$SKAFFERI_HOME/config.toml` under `[limits]` and are structurally unreachable over MCP. Each change asks you to type the target (the new value, `enable`, `disable`, ...) on the terminal:

```bash
skafferi limits show
skafferi limits set max_cart_amount 2500.00
skafferi kill --reason "paused for travel"
skafferi enable
```

`--yes` skips that typed confirmation. Use it only in scripts you wrote yourself, because with `--yes` no human check happens at all. Never give an AI agent a shell where it can run these commands with `--yes`.

Mint scoped Bearer tokens directly into `0600` files (only SHA-256 hashes are stored in `api_tokens`):

```bash
skafferi token create --label chat --scope mcp_chat --out-file "$SKAFFERI_HOME/secrets/token_chat"
skafferi token create --label weekly-plan --scope mcp_plan --out-file "$SKAFFERI_HOME/secrets/token_plan"
skafferi token create --label weekly-retro --scope mcp_retro --out-file "$SKAFFERI_HOME/secrets/token_retro"
skafferi token create --label readonly-audit --scope mcp_read --out-file "$SKAFFERI_HOME/secrets/token_read"
skafferi token list
```

## 3. Exposing MCP Beyond Loopback

`skafferi serve` speaks plain HTTP and binds `127.0.0.1:8767` by default. Bearer tokens travel in request headers, so **TLS is required for any client that is not on the same host**. `serve` logs a warning when it binds a non-loopback address.

- Put a TLS terminating reverse proxy (Caddy, nginx, Traefik) in front of it, or reach it over an encrypted tunnel such as WireGuard or Tailscale. Never publish port 8767 directly to a LAN or the internet.
- Keep the container port mapped to loopback (`127.0.0.1:8767:8767`, as in `compose.example.yaml`) and let the proxy connect to it.
- List every `Host` header your clients send in `[mcp] allowed_hosts`, and only the browser origins you trust in `[mcp] allowed_origins`.
- Give each client its own token with the smallest scope it needs. Revoke tokens you no longer use.

## 4. Calendar & Notifications (Least-Privilege Patterns)

`skafferi` is designed to work cleanly without granting an external container broad Home Assistant admin access. Never place an unscoped Home Assistant Long-Lived Access Token (LLAT) on a separate host unless it is mediated by a default-deny policy proxy.

### Pattern A (Recommended Default): Private ICS / CalDAV + Webhook (Zero HA Token)

Works for both Home Assistant users and non-HA self-hosters with minimal blast radius:

- **Calendar:** Subscribe to a revocable, read-only private ICS URL (`[calendar] source = "ics"`) or a server-enforced read-only CalDAV principal (`source = "caldav"`). Store the secret URL via `skafferi auth set calendar_ics_url`.
- **Notifications (HA Webhook automation or `ntfy`):** Store the webhook URL via `skafferi auth set notify_webhook_url` and configure:
  ```toml
  [notify]
  backend = "webhook"

  [notify.webhook]
  url_secret = "notify_webhook_url"
  allowed_hosts = ["ha.example.invalid"] # or your tailnet/ntfy host
  format = "json"                        # or "ntfy"
  allow_private_ips = true               # set true only for LAN / Tailscale destinations
  supports_replace = true                # set true when your HA webhook forwards data.tag
  ```
  For Home Assistant Companion App notifications with **zero HA Bearer token**, create one HA automation with a random webhook ID (`POST` only, fixed target service so the payload can never choose a target or action). Note that Home Assistant does **not** treat Tailscale's `100.64.0.0/10` CGNAT range as `local_only: true` (and returns HTTP 200 silently if blocked), so set `local_only: false` when calling over Tailscale or a reverse proxy while keeping HA off the public internet, and verify a real test push arrives on the phone:
  ```yaml
  alias: Skafferi push notifications
  trigger:
    - platform: webhook
      webhook_id: "<long-random-secret-id>"
      allowed_methods: [POST]
      local_only: false # true only for direct RFC1918 LAN calls; Tailscale CGNAT requires false
  action:
    - action: notify.mobile_app_<your_device>
      data:
        title: "{{ trigger.json.title | string | truncate(120, true) }}"
        message: "{{ trigger.json.body | string | truncate(500, true) }}"
        data:
          tag: "{{ trigger.json.tag | default('skafferi') | string }}"
          group: skafferi
          url: "{{ trigger.json.link | default('') | string }}"
          clickAction: "{{ trigger.json.link | default('') | string }}"
          push:
            interruption-level: "{{ 'time-sensitive' if trigger.json.urgency == 'time_sensitive' else 'active' }}"
  ```

### Pattern B (Optional): Home Assistant Notifications via Scoped Policy Proxy

If you already run a default-deny policy proxy (such as Caddy or nginx) in front of Home Assistant and want to use it strictly for mobile push notifications (keeping calendars on ICS or CalDAV):

1. Issue a **dedicated `skafferi` proxy bearer token** on the proxy (the real HA LLAT stays on the proxy, never inside `$SKAFFERI_HOME/secrets/`).
2. Allow **only** the notify route for that token (default-deny everything else):
   - `POST /api/services/notify/mobile_app_<exact_device>` (and optionally one `dinner_service`)
3. Store the proxy token (`skafferi auth set ha_proxy_token`) and configure `[notify]`:
   ```toml
   [notify]
   backend = "ha"

   [notify.ha]
   base_url = "https://proxy.example.invalid"
   service = "mobile_app_<exact_device>" # verify exact name in HA Developer Tools -> Actions
   dinner_service = ""                   # set to the same service to also receive dinner/thaw pushes
   token_secret = "ha_proxy_token"
   ```
4. Verify with `skafferi --json preflight` before starting `skafferi serve`.

## 5. Local-CLI Safety & Maintenance Commands

Certain high-trust actions require local CLI authority (`authority = "local_cli"`) and are intentionally absent from MCP. `safety trust`, `safety rule-relax`, `amend`, and a `household apply` that changes or closes a hard rule ask you to type the target on the terminal, as `[limits]` changes do, and `--yes` skips that check. The others do not prompt:

- **Allergen label confirmation & bulk import trust:**
  ```bash
  skafferi safety trust <sku_id> --eu14 peanuts --level free
  skafferi safety trust --from-import "$SKAFFERI_HOME/import/<stamp>/trusted_candidates.json"
  ```
- **Relaxing or closing a hard household rule:**
  ```bash
  skafferi safety rule-relax <rule_id> --allow-may-contain --reason "confirmed with household"
  skafferi safety rule-relax <rule_id> --close --reason "no longer applies"
  ```
- **Post-checkout order item removal:**
  ```bash
  skafferi amend <order_ref> --remove <sku_id>:1
  ```
- **Lifecycle (export, decommission, reactivate):**
  ```bash
  skafferi export --to /path/to/skafferi-export.db
  skafferi decommission --moved-to "new-host"
  skafferi decommission status
  skafferi reactivate --instance-id <instance_id>
  ```

## 6. Importing a v1 Database

Only relevant if you ran the earlier private v1. Never run v1 and this version against the same store account at the same time.

1. Stop v1 and take a WAL-safe backup with SQLite `.backup`. Keep it on private storage, outside any git checkout.
2. Initialize and dry-run the import, then read `$SKAFFERI_HOME/import/<stamp>/report.md`:
   ```bash
   skafferi init --store oda --household-id home
   skafferi import-v1 /path/to/v1-backup.db --household-id home --dry-run
   ```
3. Run the import:
   ```bash
   skafferi import-v1 /path/to/v1-backup.db --household-id home --replace
   ```
4. Review `trusted_candidates.json` and remove any SKU you have not checked against the physical package. Then approve trust and limits:
   ```bash
   skafferi safety trust --from-import "$SKAFFERI_HOME/import/<stamp>/trusted_candidates.json"
   skafferi limits apply-suggested "$SKAFFERI_HOME/import/<stamp>/limits.suggested.toml"
   skafferi limits show
   ```
   If v1 was halted, writes stay halted until you run `skafferi enable`.
5. Check replay on the imported history. `history_mode` should be `"legacy_reconstructed"`:
   ```bash
   skafferi --json replay --mode staples
   ```
6. v1 tokens are dropped by default. Mint new scoped tokens (section 2).

## 7. Recipe Cards

`show_recipe` finds a recipe, writes a self contained page to the cards folder and returns its path for `html_render`. Pages contain no remote requests, and recipe data enters only as escaped JSON.

- Cards folder: `SKAFFERI_CARDS_DIR` (default `$SKAFFERI_HOME/cards`). When the server runs in a container, mount a host folder there and set `SKAFFERI_CARDS_HOST_DIR` to the host path (see `compose.example.yaml`). Pages older than three days are pruned.
- Writer: `tools/recipe_writer.py` runs on the assistant host and takes jobs from the queue with `skafferi recipes next-job`. It writes with `claude -p` on the existing subscription and falls back to `opencode` (Neon), marking the card for a rewrite. Install `deploy/systemd/skafferi-recipe-writer.service` as a user unit.
- Dinners are queued for polish when planned, swapped or chosen; the 16:00 and 20:00 jobs only requeue what is missing. `skafferi recipes status` shows the queue.
- Import a finished card with `skafferi recipes import card.json --type breakfast --alias pancakes`. `skafferi recipes polish --all-written` queues old recipe text for the new format.

## 8. Start and Verify

```bash
skafferi preflight
skafferi serve
# In another shell or with `docker compose exec`:
skafferi --json healthcheck   # ok=true and health.status == "ok"
skafferi --json status
# Authenticated read-only MCP smoke test (use a host listed in [mcp] allowed_hosts):
printf '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}\n' \
  | skafferi mcp --remote http://127.0.0.1:8767/mcp --token-file "$SKAFFERI_HOME/secrets/token_read"
```

The `daily` scheduler job writes an automatic WAL-safe SQLite backup to `$SKAFFERI_HOME/backups/daily-YYYY-MM-DD.db` and retains the 14 most recent copies. You can also run `skafferi export --to PATH` at any time for a manual backup while `serve` is running.
