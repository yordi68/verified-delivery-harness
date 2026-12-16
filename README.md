# Forge — Verified Delivery Harness

Forge is the delivery harness for TRP2 Week 2: a system that receives a client's app request from **Sim Hours** through an MCP front door (Factory contract v1), discovers the client's rules, builds and independently verifies the app, deploys it, and serves live traffic with change orders.

**Current status: Sprint 1 (Foundation), Sprint 2 (Sim Hours integration) and Phase 3 / Sprint 3 (discovery and mold generation) are implemented.** The front door, authentication, durable order state machine, background worker, deterministic discovery interviewer, coverage-driven mold generation, change-order rule updates, placeholder product deployment, traffic routing with deduplication, evidence ledger, world client, local Sim Hours simulator, contract-check runner, tests and initial Dockerfile are in place. Agent-driven generation, the independent examiner and model routing arrive in later sprints (see [Current limitations](#current-limitations--known-gaps)).

---

## Quick start

Requirements: [uv](https://docs.astral.sh/uv/) (it manages Python 3.12) and `git`.

```bash
uv sync
cp .env.example .env
# edit .env and set SIMHOURS_REGISTRATION_SECRET (or SIMHOURS_SIGNING_SECRET) to the whsec_... secret Sim Hours shows at registration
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

The suite has 223 passing tests: unit tests (Standard Webhooks authentication and replay protection, redaction, state machine, schemas, SQLite persistence, contract output shapes/idempotency, discovery coverage/requirements/interviewer/mold, builder mold commits) and integration/simulation tests that launch real harness, world simulator and placeholder product subprocesses, including end-to-end discovery flow checks (mold, SQLite, JSONL and git traceability; exact world-question/`world_ask` correspondence within the 60-question cap; secret redaction) and contract checks in auto and legacy MCP modes.

---

## Registering with Sim Hours

1. **Expose the front door over HTTPS.** The harness serves MCP Streamable HTTP on both `/mcp` and `/` and a public `GET /health`. On a laptop, use a tunnel (for example `cloudflared tunnel --url http://localhost:8000` or ngrok); in the sandbox, Sim Hours provides the network and `$PORT`.
2. **Register the endpoint** in Sim Hours under *Practice → My agents → Endpoints* as **Harness (Factory contract v1)** with the `https` address of the front door (base URL or `.../mcp` both work).
3. **Set the endpoint secret.** Sim Hours shows it once as a `whsec_...` Standard Webhooks secret (the current UI wording is "Signing secret"). Put it in `SIMHOURS_REGISTRATION_SECRET` or its accepted alias `SIMHOURS_SIGNING_SECRET` and restart the harness; if both are set, `SIMHOURS_REGISTRATION_SECRET` wins. The app webhook values Sim Hours provides for the generated product app (`webhook_url`, app `signing_secret`, `outbound_secret`) are separate app run-scoped credentials and are not front-door auth.
4. **Run the contract check** from Sim Hours (repeatable; it does not consume a scenario run). You can also point the local checker at the public URL: `PYTHONPATH=src uv run python -m harness.sim.contract_check --url https://<host>/mcp --secret "$SIMHOURS_REGISTRATION_SECRET"`.
5. **Start a Halden Trail run** — remember there are only three scenario runs. Use the local simulator and tests for day-to-day development.

---

## Factory contract v1 front door

MCP Streamable HTTP, authenticated on every request with [Standard Webhooks](https://www.standardwebhooks.com/):

- `webhook-id`: unique webhook id per request
- `webhook-timestamp`: Unix seconds
- `webhook-signature`: `v1,<base64 HMAC-SHA256>` over `{webhook-id}.{webhook-timestamp}.{raw request body}`
- Key: base64-decoded `whsec_` registration secret (`SIMHOURS_REGISTRATION_SECRET`, or its alias `SIMHOURS_SIGNING_SECRET`; registration name wins if both are set)

There is no `Authorization: Bearer` on front-door calls — the signature is the authentication. (The factory/app tokens delivered in an order's `world` object remain bearer tokens for calling the world.)

The middleware verifies the signature over the exact raw request body (constant-time), rejects timestamps more than `SIGNATURE_MAX_AGE_SECONDS` (default 300s) away from the clock (past or future), and rejects repeated `webhook-id` values using a durable SQLite `webhook_replays` table. Invalid calls get `401` and are logged without credentials.

| Tool | Input | Output | Deadline |
|---|---|---|---|
| `describe` | none | `contract_version` ("1"), `name`, `version`, `repo_url`, `harnesses`, `models` | 5 s |
| `submit_order` | `order_id`, `run_id`, `kind` (`new_product`/`change`), `product_id` (change), `client_name`, `request_text`, `world` `{mcp_url, factory_token, app_token, expires_at}`, `virtual_now`, optional `model_gateway` | `accepted` (required); optional `product_id`, `message` | 10 s, works in background |
| `order_status` | `order_id` | `state` (required); optional `stage`, `note`, `release` (version string, e.g. `"1.0.0"`, not an object; omitted before live) | 5 s |
| `deliver` | `product_id`, `request_id`, `kind`, `virtual_now`, `payload` | `request_id`, `status` (`handled`/`deferred`/`rejected`) required; optional `served_by_version` (omitted on rejected/no-live-release), `summary` (≤ 2,000 chars) | scenario deadline (default 60 s) |

- Optional output fields are omitted when unset; tool outputs never contain `null` values. `order_status.release` is the version string, while internal release records remain full objects in SQLite for `releases`/`mark_build_complete`.
- The same `order_id` twice is one order (atomic SQLite transaction; only one job queued, concurrent duplicates tested) and returns the exact same response, including `message`.
- `submit_order` persists the order and returns immediately; a durable worker builds it.
- A repeated `request_id` returns the first stored response and executes nothing again (Level 1 dedup). It is not recorded twice in `deliveries/`. Responses without a live serving version omit `served_by_version`, and `summary` is capped at 2,000 characters.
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

Discovery now produces a real traceable mold (stored in the `molds` table and committed by the builder to `mold/v<version>.json`), while the product itself is still a placeholder. Each order creates a real local Git product repository under `$SIMHOURS_WORKDIR/products/<product_id>/`, writes the saved discovery mold (or a legacy placeholder mold for orders resumed directly at `building` with no saved mold), and makes a real commit naming the issue, run, order, stage and mold. With a discovery mold the subject is `feat: release <version> from mold <version>`; the legacy fallback uses `feat: placeholder release <version>`. Version `1.0.0` is released for a new product; a change order bumps the major version (`2.0.0`, ...). The release is deployed as a separate placeholder app subprocess (`harness.placeholder_app`) speaking `GET /health` and `POST /deliver`, so the traffic channel and version switching are exercised for real. Placeholder deliveries always answer `handled`; the mold records the discovered rules but is not yet executed by a generated app.

### Discovery and mold generation (Phase 3)

- The discovery stage calls `world_brief`, `world_clock` and `tools/list` (recorded as `world_tools`), derives stakeholders dynamically from the brief (no hardcoded client names), and plans questions across 14 coverage categories: `business_objectives`, `inputs`, `eligibility`, `exceptions`, `boundaries`, `financial_rules`, `approvals`, `escalation`, `integrations`, `failures`, `duplicate_events`, `scheduled_work`, `communications`, `changes`.
- Question budget is capped at 60 per order with stage allocations `general` 8, `role_specific` 20, `exceptions_boundaries` 12, `integrations_failures` 8, `contradictions_followups` 8, `reserve` 4. Budget state is preserved on resume and already-asked questions are skipped.
- Successful `world_ask` calls are recorded by `EvidenceLedger` with real SQLite `conversation_id`s in both the `conversations` table and `conversations/<run_id>/<order_id>.jsonl`. Events include `world_brief`, `world_clock`, `world_tools`, `world_ask`, `client_request` fallback when the world is unavailable, and `change_order_received` for changes.
- The coverage matrix classifies answers as covered, partial or unanswered using refusal and relevance checks and plans follow-ups for uncovered categories. Unresolved categories/topics become explicit defaults with rationale and risk; universal domain-neutral defaults are always recorded (approval rejection, rounding, duplicate-event dedupe, offer timing, retry exhaustion, untrusted input, side-effect/fee operation, safety escalation precedence).
- Rules carry explicit IDs (`R1..R12`) or stable sequential IDs, and non-default rules cite source person, `conversation_id` and reason. `structured_facts` capture amounts in cents, days, percentages and counts, with change windows represented in days/hours/weeks/months; objectives, success metrics, delivery types, service contracts from brief/tools, rule precedence, approval workflows, financial calculations and error-handling rules are collected into the mold.
- Molds are saved in the SQLite `molds` table (upsert per `(product_id, version)`) and committed to `mold/v<version>.json` in the product repo using the real discovery mold (legacy placeholder fallback for orders resumed directly at `building`). Mold fields include identity/version, `source_request`, `business_objectives`, `stakeholders`, `delivery_types`, input/output schema, `rules`, `rule_precedence`, `approval_workflows`, `financial_calculations`, `service_contracts`, `error_handling_rules`, `defaults_and_assumptions`, `success_metrics`, `outstanding_uncertainties`, `change_history`, discovery metadata and `conversation_refs`; `validate_mold_traceability` enforces provenance and default marking.
- Change orders log `change_order_received` first, load the previous mold, bump the major version (`1.0.0` → `2.0.0`), and plan targeted follow-ups (approval boundary, credit/bonus cap and scope, fee/percentage changes, time-window boundaries, in-flight policy). Canonical answers are resolved conservatively; unresolved topics become marked defaults/outstanding uncertainties. Generic change text is parsed for approval limits, days/hours/weeks/months windows, percentage fee/discount/bonus changes and thresholds into modified/preserved/added rules with `source.change` citations, and `diff_molds` records `rule_changes` and `change_history`. For the Halden holiday change, `R1`, `R2` and `R10` are modified, `R5` and `R6` are preserved, and unresolved follow-ups produce marked defaults; synthetic scheduling/inventory changes are covered by unit tests.
- World failures during discovery are retried and redacted; persistent failure produces a warning and a traceable defaults-marked mold rather than failing discovery immediately.

---

## Architecture and source layout

```text
src/harness/
  main.py                  CLI entry: python -m harness.main / harness
  app.py                   composition root + Starlette front door + lifespan
  config.py                env settings (SIMHOURS_*, PORT, ...)
  service.py               describe / submit_order / order_status / deliver logic
  placeholder_app.py       subprocess product protocol (placeholder; answers handled)
  redaction.py             secret registry + recursive redaction
  logging_setup.py         JSONL logs with redaction
  mcp/
    authentication.py      Standard Webhooks verification, replay protection + ASGI middleware
    schemas.py             Pydantic input/output schemas
    tools.py               MCP tool registrations
  discovery/
    coverage.py            14-category coverage matrix, dynamic stakeholder routing, question budget/planning
    requirements.py        deterministic rule/objective/delivery extraction, change planning/resolution, explicit defaults
    mold.py                initial/change mold builders, versioning, diffing, traceability validation
    interviewer.py         DiscoveryEngine: world events, questions, coverage, change orders, mold persistence
  orchestration/
    orchestrator.py        durable single-worker stage loop
    stages.py              order states + allowed transitions
  builders/placeholder.py  local git repo + committed discovery/placeholder mold release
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
conversations/<run_id>/<order>.jsonl   world_brief, world_clock, world_tools, world_ask, client_request fallback, change_order_received
deliveries/<run_id>/deliveries.jsonl   request_id, version, status, timings (unique deliveries)
logs/harness.jsonl               structured logs, secrets redacted
logs/products/<product>-<version>.log  product subprocess output
products/<product_id>/           local git product repository
products/<product_id>/mold/v<version>.json  committed mold snapshot (discovery mold or legacy placeholder fallback)
```

Database tables created now: `webhook_replays`, `runs`, `orders`, `products`, `molds`, `conversations`, `stage_runs`, `issues`, `releases`, `deliveries`, `effects`, `approvals`, `events`, `checks`, `model_calls`. `molds` upserts per `(product_id, version)` and the builder commits the saved JSON as `mold/v<version>.json`. Stage records use explicit `null` for unknown model, token and cost values; discovery currently records `model_calls` empty.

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

The world client (`harness.integrations.world.WorldClient`) also supports `list_tools()` for dynamic discovery of scenario-specific services. During discovery the `DiscoveryEngine` (`harness.discovery.interviewer`) calls `world_brief`, `world_clock` and `tools/list` (recorded as `world_tools`), derives stakeholders dynamically from the brief (no hardcoded names), and asks stakeholder questions with `world_ask` within the 60-question cap. `practice_reset` and service calls remain ready for the builder sprint; the placeholder app does not call scenario services yet.

---

## Configuration reference

| Variable | Default | Purpose |
|---|---|---|
| `SIMHOURS_REGISTRATION_SECRET` (alias: `SIMHOURS_SIGNING_SECRET`) | **required** | Standard Webhooks signing secret (`whsec_...`, base64-encoded key) shared with Sim Hours. Both names are accepted (`SIMHOURS_SIGNING_SECRET` is the current Sim Hours endpoint UI wording); `SIMHOURS_REGISTRATION_SECRET` wins if both are set. Generic lowercase `signing_secret` is not accepted. |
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

App webhook values for the generated product app (`webhook_url`, app `signing_secret`, `outbound_secret`) are delivered per run/order and are not front-door authentication.

## Container

```bash
docker build --platform linux/amd64 -t forge-harness .
docker run --rm -p 8000:8000 \
  -e PORT=8000 -e SIMHOURS_REGISTRATION_SECRET=... \
  -e SIMHOURS_WORKDIR=/work -v "$PWD/work:/work" forge-harness
```

The image is `python:3.12-slim` with `git`, the package installed via pip, `CMD ["python", "-m", "harness.main"]`, serving on `$PORT` and using `SIMHOURS_WORKDIR`.

**Verified on 2026-12-15 (Sprint 1-2)**: built `forge-harness:sprint1-2` for `linux/amd64` (OrbStack) and ran the full local contract check against the running container (18/18 checks passed; evidence and git product repo written to the mounted `/work`). The image has not yet been pushed to a registry or run inside the Sim Hours sandbox, and the Dockerfile has not been rebuilt or re-verified with the Phase 3 discovery/mold changes. CI rebuilds and smoke-tests the full Dockerfile on every run; production uses the overlay deployment below.

### CI/CD and automatic deployment

`.github/workflows/ci-cd.yml` runs on pull requests, pushes to `main` and `workflow_dispatch` (permissions: `contents: read`). Runs are serialized per ref; PR runs may cancel older PR runs, while `main` runs never cancel an in-flight deploy.

- **`test`** (`ubuntu-latest`, Python 3.12 via `uv`): `uv sync --frozen`, `uv run pytest` (all 223 tests, including integration tests), then `docker build --platform linux/amd64 -t forge-harness:ci .` and a container smoke test of `GET /health` on port 18000.
- **`deploy`** (only after `test` passes, on `push` to `main` or `workflow_dispatch` on `main`): configures SSH from GitHub secrets and runs `scripts/deploy_vps.sh`, which sends a minimal source archive (`src/harness`, `scripts/Dockerfile.overlay`, `scripts/remote_deploy.sh`, `Dockerfile`, `pyproject.toml`, `README.md`) over SSH to a temporary directory and runs `scripts/remote_deploy.sh`. On the VPS it builds the overlay image `forge-harness:<short-sha>` from `forge-harness:base` (if missing, tags `forge-harness:sprint1-2` as the base or falls back to building the repo `Dockerfile`), replaces container `forge-harness` with the same `--env-file`, `/work` volume, `127.0.0.1:8000:8000` binding and `--restart unless-stopped`, and polls `http://127.0.0.1:8000/health` for up to 30 seconds. The workflow then verifies the public `PUBLIC_URL/health` endpoint reports `"status":"ok"`.
- **Preserved state and rollback**: `/home/yo/forge-harness/forge.env` is only passed to `docker run --env-file` (never printed or copied) and `/home/yo/forge-harness/work` stays mounted at `/work`. If the new container fails to become healthy, its last 100 log lines are printed, the previous image is restarted with the same env/mounts/port, `/health` is re-checked, and the job exits nonzero (rollback status is reported). Previous images are kept for manual rollback.

Required GitHub secrets: `VPS_HOST`, `VPS_SSH_KEY` (private key for `VPS_USER`), `VPS_KNOWN_HOSTS` (`known_hosts` line(s) for the VPS host key). Optional: `VPS_USER` (default `yo`), `VPS_PORT` (default `22`), `PUBLIC_URL` (default `https://forge.yautomations.com`).

Manual deployment from a workstation (works with an SSH alias or an explicit host/key):

```bash
VPS_HOST=my-vps ./scripts/deploy_vps.sh
# or:
VPS_HOST=62.171.140.128 VPS_USER=yo VPS_SSH_KEY_FILE=~/.ssh/id_ed25519 \
  PUBLIC_URL=https://forge.yautomations.com ./scripts/deploy_vps.sh
```

`DEPLOY_TAG` defaults to the 12-character git SHA, and `BASE_IMAGE` defaults to `forge-harness:base`. If `PUBLIC_URL` is set, `scripts/deploy_vps.sh` verifies `${PUBLIC_URL%/}/health` after the remote deployment succeeds. If the local health check fails, the remote script restores the previous container image and exits nonzero; if the public check fails after a successful local deploy, the command also exits nonzero.

---

## Current limitations / known gaps

These are deliberate current boundaries, recorded so later sprints and `CLAIMS.md` stay honest:

- **Deterministic discovery and placeholder product**: discovery is deterministic (template/coverage-driven with regex/rule extraction; no model gateway or LLM calls in discovery yet — `model_calls` is empty and the discovery stage's model, token and cost values are explicit `null`). The product app is still `harness.placeholder_app`, so every delivery returns `handled`; the discovered mold is not yet executed by a generated app. `describe.models` is empty.
- **Change parsing scope**: change orders parse approval limits, days/hours/weeks/months windows, percentage fee/discount/bonus changes and thresholds; conflicts outside those parsed change patterns may become marked defaults or outstanding uncertainties and should be reviewed.
- **No independent examiner or release gate yet**: "testing" currently only starts the candidate and checks `GET /health`; mold traceability is validated during discovery, but there is no separate verification gate on product behaviour.
- **Product repositories are local git only**: commits are real, include `mold/v<version>.json` and match release records, but nothing is pushed to `SIMHOURS_GIT_REMOTE` yet.
- **Single harness process**: SQLite WAL persists everything, but there is one background worker per process (not multi-instance).
- **World simulator scope**: core world tools and a small sample service set are implemented; simulated outages, duplicate approval-event deliveries, scheduled jobs and richer Halden fixtures still need to be added for later sprints.
- **Docker image**: the Sprint 1-2 image was built and locally contract-checked before Phase 3, but has not been rebuilt or re-verified with the Phase 3 discovery/mold changes, pushed to a registry or tested inside the Sim Hours sandbox; no HTTPS tunnel is bundled — bring your own tunnel or host.
- **`deliver_during_change` guarantee**: the router always looks up the active release in SQLite at delivery time, so no delivery is dropped during a switch; a delivery can legitimately be served by either version around the switch instant and is attributed to the version that actually served it.

## Reused code / attribution

Built from scratch for this project using the official Python MCP SDK (`mcp`), FastAPI/Starlette, Uvicorn, Pydantic, aiosqlite and httpx. No Week 1 plugin code is reused yet; model routing through a Week 1 plugin is a later sprint.
