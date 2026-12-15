# Forge — Verified Delivery Harness

Forge is the delivery harness for TRP2 Week 2: a system that receives a client's app request from **Sim Hours** through an MCP front door (Factory contract v1), discovers the client's rules, builds and independently verifies the app, deploys it, and serves live traffic with change orders.

**Current status: Sprint 1 (Foundation) and Sprint 2 (Sim Hours integration) are implemented.** The front door, authentication, durable order state machine, background worker, placeholder product deployment, traffic routing with deduplication, evidence ledger, world client, local Sim Hours simulator, contract-check runner, tests and initial Dockerfile are in place. Discovery intelligence, agent-driven generation, the independent examiner and model routing arrive in later sprints (see [Current limitations](#current-limitations--known-gaps)).

---

## Quick start

Requirements: [uv](https://docs.astral.sh/uv/) (it manages Python 3.12) and `git`.

```bash
uv sync
cp .env.example .env
# edit .env and set SIMHOURS_REGISTRATION_SECRET to the whsec_... secret Sim Hours shows at registration
export PYTHONPATH=src   # uv installs dependencies only; the package is not installed editable
uv run python -m harness.main --port 8000
```

(In an environment where the wheel is installed with `pip install .`, such as the Docker image, `harness` and `python -m harness.main` work without `PYTHONPATH`.)

Check it is alive (health is the only unauthenticated route):

```bash
curl http://127.0.0.1:8000/health
# {"status":"ok","name":"forge","version":"0.1.0"}
```

### One-command local contract check

With nothing else running:

```bash
scripts/local_check.sh
# optional: scripts/local_check.sh --mode legacy --order-prefix my-check
```

It starts the harness on a free workspace, spawns the local world simulator, signs requests like Sim Hours with Standard Webhooks, exercises all four tools, checks negative auth cases (missing headers, bearer-only, bad signature, stale timestamp, tampered body, replayed `webhook-id`), runs a new-product order through to live, delivers requests (including a duplicate `request_id`), submits a change order, verifies the version switch, and prints a JSON report. Exit code is `0` only when every check passes.

Against an already running front door:

```bash
PYTHONPATH=src uv run python -m harness.sim.contract_check \
  --url http://127.0.0.1:8000/mcp \
  --secret "$SIMHOURS_REGISTRATION_SECRET" \
  --json-out var/contract-report.json
```

### Tests

```bash
uv run pytest
```

The suite has 103 passing tests: unit tests (Standard Webhooks authentication and replay protection, redaction, state machine, schemas, SQLite persistence) and integration/simulation tests that launch real harness, world simulator and placeholder product subprocesses.

---

## Registering with Sim Hours

1. **Expose the front door over HTTPS.** The harness serves MCP Streamable HTTP on both `/mcp` and `/` and a public `GET /health`. On a laptop, use a tunnel (for example `cloudflared tunnel --url http://localhost:8000` or ngrok); in the sandbox, Sim Hours provides the network and `$PORT`.
2. **Register** the harness in Sim Hours under *My agents* as **Harness (Factory contract v1)** with the `https` address of the front door (base URL or `.../mcp` both work).
3. **Set the registration secret.** Sim Hours shows it once as a `whsec_...` Standard Webhooks secret. Put it in `SIMHOURS_REGISTRATION_SECRET` and restart the harness.
4. **Run the contract check** from Sim Hours (repeatable; it does not consume a scenario run). You can also point the local checker at the public URL: `PYTHONPATH=src uv run python -m harness.sim.contract_check --url https://<host>/mcp --secret "$SIMHOURS_REGISTRATION_SECRET"`.
5. **Start a Halden Trail run** — remember there are only three scenario runs. Use the local simulator and tests for day-to-day development.

---

## Factory contract v1 front door

MCP Streamable HTTP, authenticated on every request with [Standard Webhooks](https://www.standardwebhooks.com/):

- `webhook-id`: unique webhook id per request
- `webhook-timestamp`: Unix seconds
- `webhook-signature`: `v1,<base64 HMAC-SHA256>` over `{webhook-id}.{webhook-timestamp}.{raw request body}`
- Key: base64-decoded `whsec_` registration secret (`SIMHOURS_REGISTRATION_SECRET`)

There is no `Authorization: Bearer` on front-door calls — the signature is the authentication. (The factory/app tokens delivered in an order's `world` object remain bearer tokens for calling the world.)

The middleware verifies the signature over the exact raw request body (constant-time), rejects timestamps more than `SIGNATURE_MAX_AGE_SECONDS` (default 300s) away from the clock (past or future), and rejects repeated `webhook-id` values using a durable SQLite `webhook_replays` table. Invalid calls get `401` and are logged without credentials.

| Tool | Input | Output | Deadline |
|---|---|---|---|
| `describe` | none | `contract_version` ("1"), `name`, `version`, `repo_url`, `harnesses`, `models` | 5 s |
| `submit_order` | `order_id`, `run_id`, `kind` (`new_product`/`change`), `product_id` (change), `client_name`, `request_text`, `world` `{mcp_url, factory_token, app_token, expires_at}`, `virtual_now`, optional `model_gateway` | `accepted`, `product_id`, `message` | 10 s, works in background |
| `order_status` | `order_id` | `state`, `stage`, `note`, `release` | 5 s |
| `deliver` | `product_id`, `request_id`, `kind`, `virtual_now`, `payload` | `request_id`, `status` (`handled`/`deferred`/`rejected`), `served_by_version`, `summary` | scenario deadline (default 60 s) |

- The same `order_id` twice is one order (atomic SQLite transaction; only one job queued, concurrent duplicates tested).
- `submit_order` persists the order and returns immediately; a durable worker builds it.
- A repeated `request_id` returns the first stored response and executes nothing again (Level 1 dedup). It is not recorded twice in `deliveries/`.
- FastAPI/Starlette + official Python MCP SDK (`MCPServer`, Streamable HTTP). Works with both current (2026) and legacy MCP protocol handshakes.

### Order lifecycle

```text
queued -> discovering -> building -> testing -> deploying -> live
   \          \             \           \           \
    +----------+-------------+-----------+-----------+--> failed
```

- State is persisted after every transition. On restart, any in-flight order resumes from its interrupted state, and active product processes are health-checked and restarted if needed.
- Change orders use the same lifecycle while the previous version keeps serving traffic. The new version starts on a separate local port, is health-checked, then the product's active pointer is switched atomically (blue-green). New deliveries route to the new version; existing state lives in the shared SQLite database.
- `mark_build_complete` is called for a new product; `report_change_live` is called for a change order. Both are retried.

### Current placeholder behaviour

Until the builder/examiner pipeline exists, each order creates a real local Git product repository under `$SIMHOURS_WORKDIR/products/<product_id>/` with a placeholder mold and a real commit (`feat: placeholder release <version>` naming the issue, run, order, stage and mold). Version `1.0.0` is released for a new product; a change order bumps the major version (`2.0.0`, ...). The release is deployed as a separate placeholder app subprocess (`harness.placeholder_app`) speaking `GET /health` and `POST /deliver`, so the traffic channel and version switching are exercised for real. Placeholder deliveries always answer `handled`.

---

## Architecture and source layout

```text
src/harness/
  main.py                  CLI entry: python -m harness.main / harness
  app.py                   composition root + Starlette front door + lifespan
  config.py                env settings (SIMHOURS_*, PORT, ...)
  service.py               describe / submit_order / order_status / deliver logic
  placeholder_app.py       subprocess product protocol for Sprint 1-2
  redaction.py             secret registry + recursive redaction
  logging_setup.py         JSONL logs with redaction
  mcp/
    authentication.py      Standard Webhooks verification, replay protection + ASGI middleware
    schemas.py             Pydantic input/output schemas
    tools.py               MCP tool registrations
  orchestration/
    orchestrator.py        durable single-worker stage loop
    stages.py              order states + allowed transitions
  builders/placeholder.py  local git repo + placeholder release
  deployment/manager.py    start candidate, health check, atomic activate, reconcile
  runtime/
    traffic.py             deliver routing, request_id dedup, attribution
    idempotency.py         business idempotency key builder (Level 3)
  integrations/world.py    MCP world client (world_* tools + dynamic tools/list)
  storage/database.py      SQLite WAL schema + repositories
  evidence/ledger.py       stage ledger + JSONL evidence files
  sim/
    world_server.py        local Sim Hours world simulator (MCP server)
    contract_check.py      local contract-check driver / CLI
    auth.py                bearer auth for simulator
```

### Workspace / evidence layout (`$SIMHOURS_WORKDIR`, default `./var`)

```text
harness.db                       SQLite (WAL) with all tables from the plan
ledger/<run_id>/stages.jsonl     one record per stage (discover, build, test, deploy)
conversations/<run_id>/<order>.jsonl   world_brief, world_clock, change order events
deliveries/<run_id>/deliveries.jsonl   request_id, version, status, timings (unique deliveries)
logs/harness.jsonl               structured logs, secrets redacted
logs/products/<product>-<version>.log  product subprocess output
products/<product_id>/           local git product repository
```

Database tables created now: `webhook_replays`, `runs`, `orders`, `products`, `molds`, `conversations`, `stage_runs`, `issues`, `releases`, `deliveries`, `effects`, `approvals`, `events`, `checks`, `model_calls`. Stage records use explicit `null` for unknown model, token and cost values.

---

## Local Sim Hours simulator

`harness.sim.world_server` is a local MCP server standing in for Sim Hours' world:

- World tools: `world_brief`, `world_ask` (60-question cap), `world_clock`, `practice_reset`, `mark_build_complete`, `report_change_live`.
- Sample scenario services with separate practice/live copies selected by token: `helpdesk_get_ticket`, `payments_refund` (idempotent by `idempotency_key`), `teamchat_request_approval` (idempotent).
- State is persisted to `--state-file` so tests/contract checks verify what was reported.
- Factory-only tools reject the app token; unknown tokens get `401`.

Run it standalone:

```bash
PYTHONPATH=src uv run python -m harness.sim.world_server --port 9310 --factory-token factory-dev --app-token app-dev --state-file var/world-state.json
```

The world client (`harness.integrations.world.WorldClient`) also supports `list_tools()` for dynamic discovery of scenario-specific services. `practice_reset` and service calls are ready for the discovery/builder sprints; the placeholder worker currently calls `world_brief` and `world_clock` during discovery.

---

## Configuration reference

| Variable | Default | Purpose |
|---|---|---|
| `SIMHOURS_REGISTRATION_SECRET` | **required** | Standard Webhooks signing secret (`whsec_...`, base64-encoded key) shared with Sim Hours |
| `PORT` / `HOST` | `8000` / `0.0.0.0` | Front door bind |
| `SIMHOURS_WORKDIR` | `./var` | Writable workspace for DB, evidence, products, logs |
| `HARNESS_NAME`, `HARNESS_VERSION`, `HARNESS_REPO_URL` | `forge`, `0.1.0`, placeholder URL | Advertised by `describe` |
| `SIGNATURE_MAX_AGE_SECONDS` | `300` | Freshness window for the `webhook-timestamp` header (seconds) |
| `DELIVERY_TIMEOUT_SECONDS` | `50` | Forwarding timeout to product app |
| `PRODUCT_STARTUP_TIMEOUT_SECONDS` | `15` | Candidate health-check wait |
| `WORLD_CALL_TIMEOUT_SECONDS` / `WORLD_RETRIES` | `15` / `3` | World MCP call retry policy |
| `WORKER_POLL_SECONDS` | `0.25` | Idle poll interval (work is also woken immediately) |
| `PRODUCT_HOST` / `PRODUCT_PORT_MIN` / `PRODUCT_PORT_MAX` | `127.0.0.1` / `9200` / `9800` | Placeholder process bind range |
| `SIMHOURS_MODEL_*`, `SIMHOURS_BUDGET_USD`, `SIMHOURS_GIT_REMOTE` | unset | Read now, used in later sprints |

## Container

```bash
docker build --platform linux/amd64 -t forge-harness .
docker run --rm -p 8000:8000 \
  -e PORT=8000 -e SIMHOURS_REGISTRATION_SECRET=... \
  -e SIMHOURS_WORKDIR=/work -v "$PWD/work:/work" forge-harness
```

The image is `python:3.12-slim` with `git`, the package installed via pip, `CMD ["python", "-m", "harness.main"]`, serving on `$PORT` and using `SIMHOURS_WORKDIR`.

**Verified on 2026-12-15**: built `forge-harness:sprint1-2` for `linux/amd64` (OrbStack) and ran the full local contract check against the running container (18/18 checks passed; evidence and git product repo written to the mounted `/work`). The image has not yet been pushed to a registry or run inside the Sim Hours sandbox.

---

## Current limitations / known gaps

These are deliberate Sprint 1-2 boundaries, recorded so later sprints and `CLAIMS.md` stay honest:

- **Placeholder product**: no discovery questions, molds or real refund policy yet; every delivery returns `handled`. `describe.models` is empty and no model gateway/router calls are made.
- **No independent examiner or release gate yet**: "testing" currently only starts the candidate and checks `GET /health`.
- **Product repositories are local git only**: commits are real and match release records, but nothing is pushed to `SIMHOURS_GIT_REMOTE` yet.
- **Single harness process**: SQLite WAL persists everything, but there is one background worker per process (not multi-instance).
- **World simulator scope**: core world tools and a small sample service set are implemented; simulated outages, duplicate approval-event deliveries, scheduled jobs and richer Halden fixtures still need to be added for later sprints.
- **Docker image built and locally contract-checked**, but not pushed to a registry or tested inside the Sim Hours sandbox; no HTTPS tunnel is bundled — bring your own tunnel or host.
- **`deliver_during_change` guarantee**: the router always looks up the active release in SQLite at delivery time, so no delivery is dropped during a switch; a delivery can legitimately be served by either version around the switch instant and is attributed to the version that actually served it.

## Reused code / attribution

Built from scratch for this project using the official Python MCP SDK (`mcp`), FastAPI/Starlette, Uvicorn, Pydantic, aiosqlite and httpx. No Week 1 plugin code is reused yet; model routing through a Week 1 plugin is a later sprint.
