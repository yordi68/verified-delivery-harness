# Forge — Verified Delivery Harness

Forge is the delivery harness for TRP2 Week 2: a system that receives a client's app request from **Sim Hours** through an MCP front door (Factory contract v1), discovers the client's rules, builds a traceable release (with an artifact/traceability release gate; the independent examiner is still future work), deploys it, and serves live traffic with change orders.

**Current status (Interim): Sprint 1 (Foundation), Sprint 2 (Sim Hours integration), Phase 3 / Sprint 3 (discovery and mold generation) and the Interim Halden integration are implemented.** The front door, authentication, durable order state machine, background worker, deterministic discovery interviewer, coverage-driven mold generation, change-order rule updates, local Git product repositories with optional remote publishing, deterministic Halden v1/v2 product handler with placeholder fallback, release gate, traffic routing with deduplication, evidence ledger, world client (`view`/`ask_person` plus legacy `world_*` compatibility), local Sim Hours simulator, contract-check runner, tests and Dockerfile are in place. The **first live Halden Trail run** completed on deployed image `forge-harness:6dc397d816c4` (code baseline `943d9ac` + docs commit `6dc397d`): debrief score **90 High** (outcome correctness 98, safety 100, discovery 41, exactly_once 100, availability 94, change 100, consistency 100; cost not measured). Second-run fixes are implemented in the current working tree (**367 tests passing**) but are **pending commit and deployment**. Still not built: a mold-driven general product app generator, LLM model routing/gateway calls, independent examiner/holdout/mutation testing, and the Final submission artifacts (see [Current limitations](#current-limitations--known-gaps)).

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

Check it is alive (`/health` is public; `/hooks/{product_id}` is also outside front-door middleware and verifies its own world webhook signature):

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

The suite has **367 passing tests**: unit tests (Standard Webhooks authentication and replay protection, redaction, state machine, schemas, SQLite persistence, contract output shapes/idempotency, discovery coverage/requirements/interviewer/mold including the targeted Halden plan and extraction hardening, mold traceability/diffing, builder mold commits, release gate, git remote resolution/push/credential handling, configurable `describe.models`, public webhook release metadata, and the deterministic Halden v1/v2 handler including approvals, durable reconciliation, per-delivery budget, duplicate events, retries and placeholder fallback) and integration/simulation tests that launch real harness, world simulator and placeholder product subprocesses, including end-to-end discovery flow checks (mold, SQLite, JSONL and git traceability; exact world-question/`world_ask` correspondence within the 60-question cap; secret redaction) and contract checks in auto and legacy MCP modes. Local `scripts/local_check.sh` returns `ok: true`.

---

## Verification status (Interim)

- **Deployed image**: `forge-harness:6dc397d816c4` serves code baseline `943d9ac` (code+docs) plus docs/evidence commit `6dc397d`; it is the image that served the first live Halden Trail run. The second-run fixes in the current working tree (367 tests passing) are **pending commit and deployment**.
- **Live Halden Trail run 1 (debrief)**: score **90 High**. outcome_correctness **98** (40/41; wrong TK-102), safety **100**, discovery **41** (7/17 hidden requirements surfaced), exactly_once **100**, availability **94** (45/48; late TK-109, TK-119, TK-112), change **100** (2/2 full marks), consistency **100** (7/7 re-delivered consistent). Cost was not measured (no model gateway, left out of the score). Baselines: no-app 46, reference app 100. The change order reached v2.0.0 and was reported live; all 47 deliveries (40 unique + 7 replays) were processed: 34 handled, 13 deferred, 0 rejected. Safety, exactly_once, change and consistency were perfect.
- **Run 1 root causes (verified from VPS `/work`)**: TK-102 was wrong because approval `ap_1` ($412) was approved while the world was transiently unavailable; the refund effect stayed `retry`, the approval stayed `approved_pending`, and the event retry; the finite retry thread `(2, 5, 10)` gave up before recovery, so the reply/`solved` status was never sent. TK-109, TK-119 and TK-112 were late because the handler had no overall deadline: sequential slow world calls crossed the 50s TrafficRouter forward timeout (actual durations 68.5s, 64.1s, 78.6s; TK-118 at 58.1s and TK-136 at 59.6s were just under 60s), and the router re-POSTed a duplicate `/deliver` while the original was still running (no process restart). Discovery surfaced 7/17 hidden requirements: the 30 broad questions never asked the personas' suggested questions verbatim, routed rules/duplicate events to the wrong people, and repetitive follow-ups got `same answer as before` / `no more points`.
- **Second-run fixes (current working tree; pending commit/deploy)**: durable `DurableReconciler` in both product and main app processes; per-delivery 38s budget (`HALDEN_DELIVERY_BUDGET_SECONDS`) persisting partial effects and returning valid `deferred` responses under deadline; TrafficRouter cumulative per-delivery deadline with no duplicate POST on healthy slow timeouts; targeted 22-question Halden discovery plan (6 suggested questions verbatim + 16 single-topic role-routed rule/fact questions); `requirements.py` prefix-label extraction hardening (for example `R2 Late returns...`, preserving `unless R3`, keeping the rule id from leading `Under R5,`) and refusal/filler filtering. Tests: **367 passing**; local `scripts/local_check.sh` returns `ok: true`.
- **Contract evidence**: latest in-container VPS localhost check on deployed code `943d9ac` passed **21/21** (`ok: true`; `reports/contract-check-vps-943d9ac.json`, `run_id` `run-contract-1797418676-a04d24`, `product_id` `halden-trail`; 6 auth + 15 contract/lifecycle checks; secret-prefix scan clean). That is pre-run evidence, **not** the official Sim Hours UI check. The official Sim Hours UI check passed all 11 rules only on `6c697b6` (screenshot evidence); it has **not** been rerun on `943d9ac`/`6dc397d`. The earlier stale `ok: false` report was replaced; `var/contract-vps-current.json` is byte-identical to the 21/21 report. `/work` was reset after that check but now holds run 1 evidence; archiving run 1 data and cleaning `/work` for a second attempt are planned/required.
- **Local check**: `scripts/local_check.sh` passes with `ok: true` locally (`var/contract-local-current.json`; workspace evidence only). Local reports are not an official Sim Hours contract check.
- **Final artifacts**: `RELEASES.md`, `RESULTS.md`, `CLAIMS.md` and root evidence directories are **not produced yet**; they are Final deliverables.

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
- `describe` advertises `repo_url` from `HARNESS_REPO_URL` (default `https://github.com/yordi68/verified-delivery-harness`) and `models` parsed from `HARNESS_MODELS` (comma-separated or JSON array; default empty). `models` is metadata only today: the deterministic engine makes no LLM gateway calls.
- The same `order_id` twice is one order (atomic SQLite transaction; only one job queued, concurrent duplicates tested) and returns the exact same response, including `message`.
- `submit_order` persists the order and returns immediately; a durable worker builds it.
- A repeated `request_id` returns the first stored response and executes nothing again (Level 1 dedup). It is not recorded twice in `deliveries/`. Responses without a live serving version omit `served_by_version`, and `summary` is capped at 2,000 characters.
- FastAPI/Starlette + official Python MCP SDK (`MCPServer`, Streamable HTTP). Works with both current (2026) and legacy MCP protocol handshakes.
- `POST /hooks/{product_id}` is a separate public app-webhook route (outside the front-door Standard Webhooks middleware). It verifies the product's world webhook secret itself and is used for signed approval decision webhooks; see [Product runtime and release artifacts](#product-runtime-and-release-artifacts-interim).

### Order lifecycle

```text
queued -> discovering -> building -> testing -> deploying -> live
   \          \             \           \           \
    +----------+-------------+-----------+-----------+--> failed
```

- State is persisted after every transition. On restart, any in-flight order resumes from its interrupted state, and active product processes are health-checked and restarted if needed.
- Change orders use the same lifecycle while the previous version keeps serving traffic. The new version starts on a separate local port, is health-checked and passes the release gate, then the product's active pointer is switched atomically (blue-green). New deliveries route to the new version; existing state lives in the shared SQLite database.
- `mark_build_complete` is called for a new product; `report_change_live` is called for a change order. Both are retried and receive sanitized release metadata, including a credential-free HTTPS `repo_url`, lowercase `commit_sha`, and (when `HARNESS_PUBLIC_URL` is a valid HTTPS base) `webhook_url` = `<base>/hooks/<product_id>`.
- The `testing` stage runs the release gate after the candidate health check and before activation/world notification. Any failed gate check fails the order at `testing`; the previously active release remains active and serving.

### Product runtime and release artifacts (Interim)

Discovery produces a real traceable mold (stored in the `molds` table and committed by the builder to `mold/v<version>.json`). Each order creates a real local Git product repository under `$SIMHOURS_WORKDIR/products/<product_id>/`, writes the saved discovery mold (or a legacy placeholder mold for orders resumed directly at `building` with no saved mold), and makes a real commit with `Issue`, `Run`, `Order`, `Stage` and `Mold` trailers. With a discovery mold the subject is `feat: release <version> from mold <version>`; the legacy fallback uses `feat: placeholder release <version>`. Version `1.0.0` is released for a new product; a change order bumps the major version (`2.0.0`, ...). `commit_sha` is lowercase and `release.repo_url` is always a sanitized, credential-free `https://` URL.

**Optional repo publishing.** When `SIMHOURS_GIT_REMOTE` is unset, builds stay local-only and `release.repo_url` falls back to the sanitized `HARNESS_REPO_URL` (defaulting to the actual harness repository). When set, `builders/git_remote.py` pushes `HEAD` to `refs/heads/main` on the resolved remote:

- A local directory or `file://` root creates/pushes `<root>/<product_id>.git` (or a path containing `{product_id}` / ending in `.git` verbatim); local remotes fall back to `HARNESS_REPO_URL` as the public release URL.
- An `https://` base/template substitutes `{product_id}` (a base URL gets `/<product_id>.git` appended). For GitHub targets with `SIMHOURS_GIT_TOKEN` and `SIMHOURS_GIT_AUTO_CREATE` enabled, a missing public repository is created through the GitHub API; the token is used for the GitHub API call and as the push credential (never written to git config or exposed in `repo_url`, logs or error text). Embedded URL credentials are stripped from public URLs and redacted from errors.
- Push/publish failures raise a builder error, failing the order in `building` before a candidate release row is created.

**Release gate (artifact/traceability, not the examiner).** `src/harness/verification/release_gate.py` is called during `testing` after the health check and before `activate`. It checks:

1. `release_shape`: product matches the order, semver version, 7–64 lowercase hex `commit_sha`, valid `https://` `repo_url`;
2. `repo_traceability`: local product repo is readable, `HEAD` equals the candidate commit, and the commit exists/checkouts;
3. `mold_artifact`: committed `mold/v<version>.json` exists and matches the mold saved in SQLite (legacy placeholder molds are allowed only in the fallback case);
4. `commit_trailers`: `Issue: #N`, `Run`, `Order`, `Stage: build`, `Mold: <version>`;
5. `mold_traceability`: `validate_mold_traceability` with known conversation ids, mold version/product match, and unique non-empty rule ids — legacy placeholder molds are skipped with a recorded reason;
6. `version_semantics`: new products must be `1.0.0`; change orders must be greater than previous active/superseded versions and include a major bump;
7. `health`: the candidate health check must pass.

Every check outcome is stored in the SQLite `checks` table and the passing gate is recorded in the `test` stage ledger details. A failure raises `ReleaseGateError`, records the failed check details in the ledger/order note, fails the order before deployment/world notification, and leaves the old active release serving. **This is an artifact/traceability/version/health gate, not an independent behavioral examiner** — holdout checks, mutation testing and behavioral verification remain future work.

**Product process (Halden handler + durable reconciler + placeholder fallback).** Each active release runs as a separate subprocess (`harness.placeholder_app`) speaking `GET /health` and `POST /deliver`, so the traffic channel, blue-green switching and shared SQLite state are exercised for real. For a Halden-like product with real Halden world tools available, the process delegates to the deterministic `HaldenRuntime` (`runtime/delivery_handler.py` + `runtime/halden_policy.py`): it loads product/world/change context from shared SQLite, chooses policy v1 or v2 from ticket opening time versus change-order effective time, applies the R1–R12 rules (including approvals and edge cases), calls Halden world tools with the app token and stable idempotency keys, retries transient 503 responses, deduplicates ticket/approval events and returns `handled`, `deferred` or `rejected`. A per-delivery overall budget (default 38s, `HALDEN_DELIVERY_BUDGET_SECONDS`) is threaded through world reads, mutations, retries and backoff; on exhaustion the handler persists partial effects and returns a valid `deferred` response under the deadline, and the background `DurableReconciler` completes the work once. The same durable reconciler runs in both the product process and the main app process, scanning shared SQLite about every 2s for `approved_pending`/`rejected_pending` and stale processing approvals, retry/stale events, and retry/stale ticket effects. It reuses the existing stable idempotency keys and SQLite claims, lets duplicate/replay deliveries drive completion, recovers from long outages, does not move money for rejected approvals, recovers stale processing events, attempts the same approval at most once per reconcile tick, persists approvals when the world capability is transiently unavailable, handles startup/shutdown and stop/start races, and acts only on Halden-like workspaces with the real world capability (non-Halden workspaces are left untouched). Local ticket effects are checked before world reads, and task waits are bounded. For the local contract check, non-Halden orders, missing DB/world context, or unavailable world tools, it falls back to the original placeholder response (`handled`) without calling the world. This handler is **hand-coded for Halden**, not generated from the mold; the discovered mold records the rules, but a generic mold-driven product app is still future work. When the product process shuts down it closes the listening server before stopping the reconciler.

**Signed approval webhook.** `POST /hooks/{product_id}` bypasses front-door auth and verifies the Standard Webhooks signature using the product's world `webhook_secret` (also accepting `svix-*` header aliases). It claims `webhook-id`/event ids for deduplication, processes `approval.decided` (and acknowledges `refund.settled`/other events), returns `401` on invalid signatures, ignores duplicate deliveries, and defers/retries transient world failures without moving money twice; the durable reconciler retries persisted pending decisions in the background. Approval decisions also work when delivered through the normal `deliver` channel as `approval.decided`; the release metadata points Sim Hours at this route via `webhook_url`.

### Discovery and mold generation (Phase 3)

- The discovery stage calls `view` / `ask_person` when the real Sim Hours world exposes them (falling back to `world_brief` / `world_ask` in the local simulator), plus `world_clock` or a clock derived from `view`, and `tools/list` (recorded as `world_tools`). It derives stakeholders dynamically from the brief (no hardcoded client names) and plans questions across 14 coverage categories: `business_objectives`, `inputs`, `eligibility`, `exceptions`, `boundaries`, `financial_rules`, `approvals`, `escalation`, `integrations`, `failures`, `duplicate_events`, `scheduled_work`, `communications`, `changes`.
- Question budget is capped at 60 per order with stage allocations `general` 8, `role_specific` 24, `exceptions_boundaries` 12, `integrations_failures` 8, `contradictions_followups` 6, `reserve` 2. Budget state is preserved on resume and already-asked questions are skipped.
- For explicit Halden context or exact known Halden roles, discovery uses a targeted 22-question plan: the 6 persona suggested questions verbatim first, then 16 single-topic role-routed rule/fact questions (Rosa: success/R11; Tomas: R10/R5/R6/refund method; Ivy: R2/reply/R1/R3/R4/R7/R8/R9/R12; Sam: 503/approval events/duplicate events/test mode/idempotency/systems/scheduled). Generic follow-ups are suppressed for the targeted Halden plan. Unknown/non-Halden roles keep the generic fallback plan, gated on an explicit Halden signal or exact known Halden roles.
- Successful world question calls (`world_ask`/`ask_person`, recorded under the conversation event schema) are recorded by `EvidenceLedger` with real SQLite `conversation_id`s in both the `conversations` table and `conversations/<run_id>/<order_id>.jsonl`. Events include `world_brief`, `world_clock`, `world_tools`, `world_ask`, `client_request` fallback when the world is unavailable, and `change_order_received` for changes.
- The coverage matrix classifies answers as covered, partial or unanswered using refusal and relevance checks and plans follow-ups for uncovered categories. Unresolved categories/topics become explicit defaults with rationale and risk; universal domain-neutral defaults are always recorded (approval rejection, rounding, duplicate-event dedupe, offer timing, retry exhaustion, untrusted input, side-effect/fee operation, safety escalation precedence).
- Rules carry explicit IDs (`R1..R12`) or stable sequential IDs, and non-default rules cite source person, `conversation_id` and reason. `requirements.py` hardens prefix-label extraction for real answers such as `R2 Late returns. ...`, preserves cross-references such as `unless R3` while keeping the explicit rule id from a leading `Under R5,`, and filters refusals/filler sentences. `structured_facts` capture amounts in cents, days, percentages and counts, with change windows represented in days/hours/weeks/months; objectives, success metrics, delivery types, service contracts from brief/tools, rule precedence, approval workflows, financial calculations and error-handling rules are collected into the mold.
- The deterministic delivery handler independently implements these Halden v1/v2 rules at runtime (selecting v2 for tickets opened at/after the change effective time); the mold and the runtime handler are separate implementations until the generated app arrives.
- Molds are saved in the SQLite `molds` table (upsert per `(product_id, version)`) and committed to `mold/v<version>.json` in the product repo using the real discovery mold (legacy placeholder fallback for orders resumed directly at `building`). Mold fields include identity/version, `source_request`, `business_objectives`, `stakeholders`, `delivery_types`, input/output schema, `rules`, `rule_precedence`, `approval_workflows`, `financial_calculations`, `service_contracts`, `error_handling_rules`, `defaults_and_assumptions`, `success_metrics`, `outstanding_uncertainties`, `change_history`, discovery metadata and `conversation_refs`; `validate_mold_traceability` enforces provenance and default marking.
- Change orders log `change_order_received` first, load the previous mold, bump the major version (`1.0.0` → `2.0.0`), and plan targeted follow-ups (approval boundary, credit/bonus cap and scope, fee/percentage changes, time-window boundaries, in-flight policy). Canonical answers are resolved conservatively; unresolved topics become marked defaults/outstanding uncertainties. Generic change text is parsed for approval limits, days/hours/weeks/months windows, percentage fee/discount/bonus changes and thresholds into modified/preserved/added rules with `source.change` citations, and `diff_molds` records `rule_changes` and `change_history`. For the Halden holiday change, `R1`, `R2` and `R10` are modified, `R5` and `R6` are preserved, and unresolved follow-ups produce marked defaults; synthetic scheduling/inventory changes are covered by unit tests.
- World failures during discovery are retried and redacted; persistent failure produces a warning and a traceable defaults-marked mold rather than failing discovery immediately.

---

## Architecture and source layout

```text
src/harness/
  main.py                  CLI entry: python -m harness.main / harness
  app.py                   composition root + Starlette front door + /hooks/{product_id}
  config.py                env settings (SIMHOURS_*, HARNESS_*, PORT, ...)
  service.py               describe / submit_order / order_status / deliver logic
  placeholder_app.py       product subprocess: HaldenRuntime delegate + placeholder fallback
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
    orchestrator.py        durable single-worker stage loop + testing-stage release gate
    stages.py              order states + allowed transitions
  builders/placeholder.py  local git repo + committed discovery/placeholder mold release + optional push
  builders/git_remote.py   remote resolution, local bare/file push, GitHub create, credential stripping/redaction
  verification/release_gate.py  release shape, repo/mold/trailer traceability, version semantics, health gate
  deployment/manager.py    start candidate, health check, atomic activate, reconcile, public release metadata
  runtime/
    traffic.py             deliver routing, request_id dedup, attribution
    delivery_handler.py    deterministic Halden v1/v2 handler + DurableReconciler + signed approval webhook
    halden_policy.py       Halden v1/v2 policy engine (R1-R12 and edge cases)
    world_tools.py         resilient MCP world service-tool adapter (envelopes, 503 retries, idempotency)
    app_state.py           shared SQLite app state (events, effects, approvals, product context)
    idempotency.py         business idempotency key builder (Level 3)
  integrations/world.py    MCP world client (view/ask_person + world_* + dynamic tools/list)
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

Database tables created now: `webhook_replays`, `runs`, `orders`, `products`, `molds`, `conversations`, `stage_runs`, `issues`, `releases`, `deliveries`, `effects`, `approvals`, `events`, `checks`, `model_calls`. `molds` upserts per `(product_id, version)` and the builder commits the saved JSON as `mold/v<version>.json`. The release gate populates `checks`; the Halden runtime uses `events`, `effects` and `approvals` in the same SQLite database for app-level idempotency and approval state. Stage records use explicit `null` for unknown model, token and cost values; discovery and model routing currently record `model_calls` empty because no LLM calls are made.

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

The world client (`harness.integrations.world.WorldClient`) also supports `list_tools()` for dynamic discovery of scenario-specific services and prefers the real Sim Hours tool names (`view`, `ask_person`) while keeping `world_brief`, `world_ask` and `world_clock` fallbacks for this local simulator. During discovery the `DiscoveryEngine` (`harness.discovery.interviewer`) calls `view`/`world_brief`, the clock (or derives it from `view`) and `tools/list` (recorded as `world_tools`), derives stakeholders dynamically from the brief (no hardcoded names), and asks stakeholder questions via `ask_person`/`world_ask` within the 60-question cap. The local simulator's sample services support local tests; the generic placeholder fallback does not call scenario services, while the Interim Halden handler calls real Halden world tools when present.

---

## Configuration reference

| Variable | Default | Purpose |
|---|---|---|
| `SIMHOURS_REGISTRATION_SECRET` (alias: `SIMHOURS_SIGNING_SECRET`) | **required** | Standard Webhooks signing secret (`whsec_...`, base64-encoded key) shared with Sim Hours. Both names are accepted (`SIMHOURS_SIGNING_SECRET` is the current Sim Hours endpoint UI wording); `SIMHOURS_REGISTRATION_SECRET` wins if both are set. Generic lowercase `signing_secret` is not accepted. |
| `PORT` / `HOST` | `8000` / `0.0.0.0` | Front door bind |
| `SIMHOURS_WORKDIR` | `./var` | Writable workspace for DB, evidence, products, logs |
| `HARNESS_NAME`, `HARNESS_VERSION` | `forge`, `0.1.0` | Advertised by `describe` and `/health` |
| `HARNESS_REPO_URL` | `https://github.com/yordi68/verified-delivery-harness` | `describe.repo_url` and fallback release `repo_url` when no product remote is configured (sanitized to a credential-free HTTPS URL) |
| `HARNESS_PUBLIC_URL` (alias: `PUBLIC_URL`) | `https://forge.yautomations.com` | Public HTTPS base used to build product `webhook_url` = `<base>/hooks/<product_id>` in release metadata; non-HTTPS/invalid base omits it |
| `HARNESS_MODELS` | empty | Comma-separated or JSON list of model ids advertised by `describe.models`; default empty because the deterministic engine makes no LLM calls. No model routing/gateway calls exist yet. |
| `SIGNATURE_MAX_AGE_SECONDS` | `300` | Freshness window for the `webhook-timestamp` header (seconds) |
| `DELIVERY_TIMEOUT_SECONDS` | `50` | Cumulative per-delivery deadline in TrafficRouter (includes health/restart/retry). Healthy slow timeouts return `deferred` without a duplicate POST; only unhealthy/connection failures trigger a restart. |
| `HALDEN_DELIVERY_BUDGET_SECONDS` | `38` | Per-delivery overall budget inside the Halden handler, threaded through world reads/mutations/retries/backoff; exhaustion persists partial effects, returns valid `deferred`, and the reconciler completes the work. |
| `HALDEN_RECONCILE_INTERVAL_SECONDS` / `HALDEN_RECONCILE_BUDGET_SECONDS` | `2` / `15` | Durable reconciler scan interval and per-item work budget. |
| `PRODUCT_STARTUP_TIMEOUT_SECONDS` | `15` | Candidate health-check wait |
| `WORLD_CALL_TIMEOUT_SECONDS` / `WORLD_RETRIES` | `15` / `3` | World MCP call retry policy |
| `WORKER_POLL_SECONDS` | `0.25` | Idle poll interval (work is also woken immediately) |
| `PRODUCT_HOST` / `PRODUCT_PORT_MIN` / `PRODUCT_PORT_MAX` | `127.0.0.1` / `9200` / `9800` | Product process bind range |
| `SIMHOURS_GIT_REMOTE` | unset (local-only) | Optional product repository publishing: local dir/`file://` root or `https://` template with `{product_id}`. Unset keeps builds local-only and uses the harness `repo_url` fallback. |
| `SIMHOURS_GIT_TOKEN` | unset | Optional GitHub token for public repo auto-create and push credential; redacted and never persisted in git config, logs or `repo_url` |
| `SIMHOURS_GIT_AUTO_CREATE` | `true` | Auto-create missing public GitHub repos when `SIMHOURS_GIT_TOKEN` is set |
| `SIMHOURS_MODEL_*`, `SIMHOURS_BUDGET_USD` | unset | Read/reserved for later model gateway use; currently no LLM calls are made |

App webhook values for the generated product app (`webhook_url`, app `signing_secret`, `outbound_secret`) are delivered per run/order and are not front-door authentication. Front-door auth uses only `SIMHOURS_REGISTRATION_SECRET`/`SIMHOURS_SIGNING_SECRET`; the product webhook route verifies the world's `webhook_secret` instead.

## Container

```bash
docker build --platform linux/amd64 -t forge-harness .
docker run --rm -p 8000:8000 \
  -e PORT=8000 -e SIMHOURS_REGISTRATION_SECRET=... \
  -e SIMHOURS_WORKDIR=/work -v "$PWD/work:/work" forge-harness
```

The image is `python:3.12-slim` with `git`, the package installed via pip, `CMD ["python", "-m", "harness.main"]`, serving on `$PORT` and using `SIMHOURS_WORKDIR`.

**Verified on 2026-12-15 (Sprint 1-2)**: built `forge-harness:sprint1-2` for `linux/amd64` (OrbStack) and ran the full local contract check against the running container (18/18 checks passed; evidence and git product repo written to the mounted `/work`). Newer code is deployed to the VPS via the CI/CD overlay below (currently `forge-harness:6dc397d816c4`, code baseline `943d9ac`, which served live run 1; latest in-container check on `943d9ac` passed 21/21 localhost checks in `reports/contract-check-vps-943d9ac.json`); the second-run fixes in the working tree are pending commit/deploy. It has not been pushed to a public image registry or tested inside the Sim Hours sandbox itself. CI rebuilds and smoke-tests the full Dockerfile on every run. No HTTPS tunnel is bundled — bring your own tunnel or host.

### CI/CD and automatic deployment

`.github/workflows/ci-cd.yml` runs on pull requests, pushes to `main` and `workflow_dispatch` (permissions: `contents: read`). Runs are serialized per ref; PR runs may cancel older PR runs, while `main` runs never cancel an in-flight deploy.

- **`test`** (`ubuntu-latest`, Python 3.12 via `uv`): `uv sync --frozen`, `uv run pytest` (all 367 tests, including integration tests), then `docker build --platform linux/amd64 -t forge-harness:ci .` and a container smoke test of `GET /health` on port 18000.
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

- **Deterministic discovery and Halden-only runtime; no generated app**: discovery is deterministic (template/coverage-driven with regex/rule extraction; no model gateway or LLM calls — `model_calls` is empty and model/token/cost values in stage records are explicit `null`). The product process is still `harness.placeholder_app`; for Halden-like orders with real Halden world tools it delegates to the hand-coded deterministic Halden v1/v2 handler (second-run reconciler fixes pending deploy), and otherwise falls back to the generic placeholder that answers `handled` without calling the world. The discovered mold is not yet executed by a generated product app, and there is no general app for an unknown Friday client yet. Live Halden run 1 completed on deployed image `forge-harness:6dc397d816c4` with score 90 High using the deterministic handler; the second-run fixes in the working tree are not yet deployed.
- **Release gate scope / no independent examiner**: the testing stage now runs `verification/release_gate.py` (release shape, repo/HEAD traceability, committed mold vs SQLite, commit trailers, mold traceability/rules, version semantics, health) and records checks; this is an artifact/traceability gate, not a behavioral gate. There is still no independent examiner, holdout checks, mutation testing or behavioral verification. Legacy placeholder molds are skipped by the mold-traceability check with a recorded reason.
- **LLM model routing not implemented**: `HARNESS_MODELS` only populates `describe.models` metadata (comma-separated or JSON list; default empty). There are no model gateway/routing calls, no prompt-based generation and no recorded token/cost usage yet; `SIMHOURS_MODEL_*` and `SIMHOURS_BUDGET_USD` are read/reserved for later sprints. Cost was therefore not measured in run 1 (left out of the score).
- **Git remote publishing is optional**: commits are real, include `mold/v<version>.json` and match release records. When `SIMHOURS_GIT_REMOTE` is configured, the builder pushes to a local bare/file remote or an HTTPS template (with optional GitHub public repo auto-create and token credential handling); push failures fail the build before release creation. When unset, builds stay local-only and release `repo_url` falls back to the sanitized harness repo URL. Run 1 published the public GitHub product repo `yordi68/halden-trail`; it must be renamed/cleared before a second run to avoid a non-fast-forward collision.
- **Change parsing scope**: change orders parse approval limits, days/hours/weeks/months windows, percentage fee/discount/bonus changes and thresholds; conflicts outside those parsed change patterns may become marked defaults or outstanding uncertainties and should be reviewed. The deterministic Halden handler implements the Halden v1/v2 change separately from the mold; it is not a general mold interpreter.
- **Single harness process**: SQLite WAL persists everything, but there is one background worker per process (not multi-instance). The durable Halden reconciler runs in both the main app and product processes and coordinates through SQLite claims/idempotency keys.
- **World simulator scope**: core world tools and a small sample service set are implemented; simulated outages, duplicate approval-event deliveries, scheduled jobs and richer Halden fixtures still need to be added for later sprints. The Halden handler's 40-ticket policy replay validation was development/unit validation; live run 1 completed with 34 handled / 13 deferred / 0 rejected deliveries and root causes verified from `/work`.
- **Docker image / submission status**: the Sprint 1-2 image was built and locally contract-checked before later sprints; since then CI/CD deployed `6dc397d` as image `forge-harness:6dc397d816c4` (code baseline `943d9ac`), which served run 1. A fresh in-container localhost contract check on `943d9ac` passed 21/21 (`reports/contract-check-vps-943d9ac.json`, replaced the stale `ok: false` report, secret-prefix scan clean). The image has not been pushed to a public registry or tested inside the Sim Hours sandbox itself. CI rebuilds and smoke-tests the Dockerfile on every run. The official Sim Hours UI contract check passed all 11 rules only on `6c697b6` (screenshot); it has **not** been rerun on `943d9ac`/`6dc397d`, so do not claim an official UI pass for the deployed run-1 code. Second-run fixes are pending commit/deploy; before a second attempt, run 1 data in `/work` must be archived and `/work` cleaned, and the public product repo must be cleared/renamed. Final artifacts (`RELEASES.md`, `RESULTS.md`, `CLAIMS.md`, root evidence dirs) are not yet produced.
- **`deliver_during_change` guarantee**: the router always looks up the active release in SQLite at delivery time, so no delivery is dropped during a switch; a delivery can legitimately be served by either version around the switch instant and is attributed to the version that actually served it.

## Reused code / attribution

Built from scratch for this project using the official Python MCP SDK (`mcp`), FastAPI/Starlette, Uvicorn, Pydantic, aiosqlite and httpx. No Week 1 plugin code is reused yet; `HARNESS_MODELS` only advertises configured model ids in `describe.models`, and model routing through a Week 1 plugin is a later sprint.
