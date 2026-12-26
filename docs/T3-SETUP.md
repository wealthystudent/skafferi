# Opinionated Setup: T3 Code + skafferi (+ Oda)

`skafferi` works with any MCP client and any store provider. If you want a concrete, working setup you can copy without designing a workflow from scratch, this is the pattern `skafferi` was built around:

- **[T3 Code](https://github.com/pingdotgg/t3code)** as the household chat and scheduling interface (works from desktop, web, or mobile)
- **`skafferi`** running locally (or in Docker) to manage pantry state, meal plans, budgets, allergen gates, and cart sync
- **A store provider** — start with the offline `skafferi-fixture` demo, or connect `skafferi-oda` (or another store provider)

Nothing in this guide requires exposing `skafferi` to the public internet, and checkout always stays in your store's own app or website.

> **Security & privacy note:**
> - **Isolation:** Putting your grocery assistant in its own folder with `AGENTS.md` keeps chats tidy, but it is **not** operating-system isolation. Do not grant your grocery assistant unrestricted shell, Docker, or filesystem access to `$SKAFFERI_HOME` or `config.toml` (otherwise an agent could bypass CLI-only limits with `--yes`). See [docs/OPERATIONS.md](OPERATIONS.md#2-configuration-secrets-and-limits).
> - **Cloud AI data sharing:** Any hosted AI model you connect in T3 Code will receive the messages, fridge photos, calendar summaries, dietary notes, budgets, and cart/order details shared in conversation. Use a provider and privacy policy you are comfortable with.

---

## What the daily experience looks like

Once set up, you interact with a single T3 Code project (for example, `groceries`):

- **Chat naturally:** *"What's for dinner this week?"*, *"Swap Thursday for something faster"*, or *"We have guests on Saturday — bump portions to 6."*
- **Visual cards inline:** The assistant renders clean HTML cards for the week plan, tonight's recipe, stock checks, swap options, and cart summaries.
- **Fridge-photo stock check:** Snap photos of your fridge or pantry in chat; the assistant drafts what it sees, asks 3–5 quick tap-to-answer clarifying questions, and updates your pantry before syncing the cart.
- **Quiet scheduled routines:** Three lightweight weekly jobs handle meal planning, a pre-deadline cart reminder, and a weekly retrospective — staying silent whenever nothing needs your attention.
- **You stay in control:** If you manually remove or adjust an item in your store's app, `skafferi` respects that edit and never re-adds it. You always review and pay yourself.

---

## Step 1: Clone and run `skafferi`

Requires **Linux or macOS** and **Python 3.12+** (or Docker for Option B). First clone the repository:

```bash
git clone https://github.com/wealthystudent/skafferi
cd skafferi
```

Then pick **Option A** (fastest local Python setup to try right away) or **Option B** (Docker Compose on a Linux home server for always-on polling and daily backups).

### Option A: Local Python (easiest to try)

```bash
python3.12 -m venv .venv
```

Start with the offline demo store (no store account needed):

```bash
.venv/bin/pip install ./packages/skafferi ./packages/skafferi-fixture
export SKAFFERI_HOME="$HOME/.local/state/skafferi-demo"
.venv/bin/skafferi init --store fixture --locale en --demo
.venv/bin/skafferi preflight
```

Or install with the Oda provider (read the [Oda provider notice](../packages/skafferi-oda/README.md) first):

```bash
.venv/bin/pip install ./packages/skafferi ./packages/skafferi-oda
export SKAFFERI_HOME="$HOME/.local/state/skafferi"
.venv/bin/skafferi init --store oda --locale nb --currency NOK
.venv/bin/skafferi auth set oda_email
.venv/bin/skafferi auth set oda_password
.venv/bin/skafferi limits set max_cart_amount 3500.00   # asks you to retype the value to confirm
.venv/bin/skafferi preflight
.venv/bin/skafferi run poll_tick
```

> **Background sync & backups:** `skafferi mcp stdio` serves MCP tools on demand without running background polling or daily SQLite backups. For live household use on Option A, keep `skafferi serve` running (for example via systemd or a background service) so order history stays fresh and automatic daily backups run.

### Option B: Docker Compose (Linux always-on home server)

For background polling, automatic daily backups, and optional calendar/push alerts, run `skafferi serve` in a hardened container on Linux *(on macOS Docker Desktop, use a writable directory under `$HOME` instead of `/var/lib/skafferi` with uid `10001`)*:

```bash
export SKAFFERI_DATA_DIR=/var/lib/skafferi
sudo install -d -o 10001 -g 10001 -m 0700 "$SKAFFERI_DATA_DIR"
docker compose -f compose.example.yaml build
docker compose -f compose.example.yaml run --rm skafferi init --store oda --locale nb --currency NOK
docker compose -f compose.example.yaml run --rm skafferi auth set oda_email
docker compose -f compose.example.yaml run --rm skafferi auth set oda_password
docker compose -f compose.example.yaml run --rm skafferi limits set max_cart_amount 3500.00
```

*(Note: `limits set` will ask you to retype `3500.00` to confirm. Spending limits and `skafferi kill` / `skafferi enable` are local CLI only and unreachable over MCP.)*

Mint a scoped bearer token for your project (`mcp_chat` gives the 32-tool household chat assistant; use `mcp_full` if you want one single T3 project MCP entry to also run the `mcp_plan` calendar-classification and `mcp_retro` gap-logging tools in Step 5, or mint separate `mcp_plan` and `mcp_retro` tokens for strictest least privilege):

```bash
docker compose -f compose.example.yaml run --rm skafferi \
  token create --label t3-groceries --scope mcp_chat --out-file /data/secrets/token_chat
```

Start the container and verify it is healthy:

```bash
docker compose -f compose.example.yaml up -d
docker compose -f compose.example.yaml exec skafferi skafferi --json healthcheck
```

*(By default `skafferi serve` binds `127.0.0.1:8767` inside the container, which works directly with the `docker compose exec -T` bridge below. If you want to reach port `8767` over HTTP from the host or another machine, set `[mcp] bind = "0.0.0.0:8767"` and configure TLS/Tailscale + `allowed_hosts` — see [docs/OPERATIONS.md](OPERATIONS.md#3-exposing-mcp-beyond-loopback).)*

---

## Step 2: Create a dedicated T3 Code project

Create a dedicated folder for your household assistant, separate from your code repositories:

```bash
mkdir -p ~/groceries
```

Copy one of the ready-made household assistant prompts into that folder as `AGENTS.md`:

- **English:** [`examples/prompts/household-assistant.en.md`](../examples/prompts/household-assistant.en.md)
- **Norwegian (`nb`):** [`examples/prompts/household-assistant.nb.md`](../examples/prompts/household-assistant.nb.md)

```bash
# English
cp /path/to/skafferi/examples/prompts/household-assistant.en.md ~/groceries/AGENTS.md

# Or Norwegian
cp /path/to/skafferi/examples/prompts/household-assistant.nb.md ~/groceries/AGENTS.md
```

Open **T3 Code** and add `~/groceries` as a project. T3 Code reads `AGENTS.md` in the project root so the assistant knows how to render visual cards, ask one-tap questions, avoid technical jargon, and respect allergen and checkout boundaries.

---

## Step 3: Connect `skafferi` as a project MCP server

In T3 Code, attach `skafferi` **only to your `groceries` project** (under project MCP settings, rather than globally across all coding projects).

### If you used Option A (Local Python, stdio)

- **Command:** `/path/to/skafferi/.venv/bin/skafferi`
- **Arguments:** `["mcp", "stdio", "--scope", "mcp_chat"]` *(use `"mcp_default"` for a smaller 16-tool chat surface, or `"mcp_full"` if this single connection will also run the `mcp_plan`/`mcp_retro` scheduled workflows in Step 5)*
- **Environment:** `SKAFFERI_HOME=/path/to/your/skafferi-home`

### If you used Option B (Docker Compose on the same host)

When T3 Code runs on the **same machine** as Docker, `docker compose exec -T` bridges stdio directly to the running container's loopback server without exposing any port:

- **Command:** `docker`
- **Arguments:**
  ```json
  [
    "compose",
    "-f", "/path/to/skafferi/compose.example.yaml",
    "exec", "-T", "skafferi",
    "skafferi", "mcp",
    "--remote", "http://127.0.0.1:8767/mcp",
    "--token-file", "/data/secrets/token_chat"
  ]
  ```

*(If T3 Code runs on a laptop and `skafferi` runs on a separate home server, connect over TLS or Tailscale using `skafferi mcp --remote https://... --token-file ...` — see [docs/OPERATIONS.md](OPERATIONS.md#3-exposing-mcp-beyond-loopback) and configure rate limiting on your reverse proxy.)*

> **Note on Oda's official MCP (`https://oda.com/mcp`):** Oda also provides an official OAuth MCP server at `https://oda.com/mcp`. You do **not** need to connect both to the same chat project — `skafferi` manages your cart through its own store provider so it can track baselines, budgets, and allergens. If you only want quick one-off Oda lookups without `skafferi`'s planning engine, Oda's official MCP can be connected directly in any MCP client.

---

## Step 4: Try your first chat

Open a new thread in your `groceries` project and try:

1. *"Show me this week's dinner plan."* -> renders a visual week card.
2. *"What's in the cart and why?"* -> explains every planned staple and recipe ingredient against your budget.
3. *"Do a quick stock check."* -> renders a stock-check card with one-tap answers (*Have enough / Low / Empty*).
4. *"Swap Tuesday for something else."* -> searches recipes, updates the plan, and syncs the cart while keeping your manual edits intact.

*(If you are testing the offline `--demo` fixture store, note that UI labels follow `--locale en`, while the synthetic demo product and recipe catalog uses Norwegian names such as `"laks"` or `"kylling"`.)*

---

## Step 5 (Optional): Add gentle weekly schedules in T3 Code

Once chat feels natural, you can add three lightweight scheduled tasks in your `groceries` project so the weekly loop runs on autopilot. Note that `mcp_plan` uses `mark_event` and `mcp_retro` uses `cannot_do_yet`, so running all three workflows through a single T3 project MCP entry requires the `mcp_full` scope (which still cannot touch spending caps, the kill switch, tokens, allergen trust, or relaxing hard rules):

| Schedule | Example timing | What to ask the assistant |
|---|---|---|
| **Weekly dinner plan** | 2 days before your order cutoff (e.g., Tue 19:00) | *"Run the weekly dinner plan workflow from AGENTS.md and show this week's card."* |
| **Pre-deadline cart check** | Morning of your order cutoff (e.g., Thu 07:30) | *"Run the deadline check workflow from AGENTS.md. Stay silent if there is no order cutoff today."* |
| **Weekly retro** | Evening after delivery (e.g., Sat 20:30) | *"Run the weekly retrospective workflow from AGENTS.md. Stay silent unless something changed or needs a decision."* |

Each workflow is already spelled out in `AGENTS.md` and is designed to **stay quiet** when nothing needs attention (for example, if you paused automation or shopped in a physical store that week).

> **Strictest least-privilege option:** If you run scheduled jobs via separate MCP connections or clients, mint dedicated narrow tokens (`mcp_plan` for weekly planning and `mcp_retro` for retrospectives — `mcp_retro` has zero cart write access).

---

## Keeping control

- **Need to pause while traveling?** Run `skafferi kill --reason "traveling"` in your terminal, and `skafferi enable` when you're back.
- **Want to verify a new product for a household allergy?** Check the physical package and confirm locally with `skafferi safety trust <sku_id> --eu14 <allergen> --level free`.
- **Want to inspect everything the assistant did?** Run `skafferi log` to view the local audit trail.
