# Forge — Verified Delivery Harness

Forge is the delivery harness for **TRP2 Week 2**. It receives a client's app request from **Sim Hours** through an MCP front door (Factory contract v1), discovers the client's rules, produces a traceable mold, builds and gates a release, deploys it, and serves live traffic with change orders.

**Current status.** The VPS currently serves code `db34c4a` (image `forge-harness:db34c4a0223c`), which includes the second-run fixes. The newer generic runtime, generic discovery, examiner/checks, evidence exporter, sandbox rehearsal and fixtures are in the working tree and are **not yet committed or deployed**; the new sandbox, planted-bug and exporter-preview reports are also uncommitted.

- **Halden Trail run 1** (image `forge-harness:6dc397d816c4`, code baseline `943d9ac` + docs commit `6dc397d`): debrief **90 High** (outcome 98/40 of 41, safety 100, discovery 41/7 of 17, exactly_once 100, availability 94/45 of 48, change 100, consistency 100; cost not measured). Details and root causes are in [Verification status](#verification-status).
- **Halden Trail run 2** (user-reported): **100/100**, and the Parrot interim interview is complete. No further Run 2 subscores or delivery counts are claimed here.
- **Implemented now**: MCP front door, Standard Webhooks auth, durable order state, discovery/molds, change orders, release gate with deterministic examiner checks, local/Git remote publishing, deterministic Halden handler, generic mold-interpreting runtime with OpenAI/Anthropic-compatible model gateway and dispatch, blue-green traffic router, evidence ledger, evidence exporter and sandbox rehearsal fixtures.
- **Tests**: **569 passed, 1 skipped** (Docker rehearsal opt-in). See [Tests](#tests) and [Verification status](#verification-status).

---

## Quick start

Requirements: [uv](https://docs.astral.sh/uv/) (it manages Python 3.12) and `git`.

```bash
uv sync
cp .env.example .env
# edit .env and set SIMHOURS_REGISTRATION_SECRET (or SIMHOURS_SIGNING_SECRET)
# to the whsec_... secret Sim Hours shows at registration
export PYTHONPATH=src   # uv installs dependencies only; the package is not installed editable
uv run python -m harness.main --port 8000
```

In an environment where the wheel is installed with `pip install .` (such as the Docker image), `harness` and `python -m harness.main` work without `PYTHONPATH`.

Check it is alive (`/health` is public; `/hooks/{product_id}` is outside front-door middleware and verifies its own world webhook signature):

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

It starts the harness on a free workspace, spawns the local world simulator, signs requests like Sim Hours with Standard Webhooks, exercises all four tools, checks negative auth cases (missing headers, bearer-only, bad signature, stale timestamp, tampered body, replayed `webhook-id`), runs a new-product order through to live, delivers requests (including a duplicate `request_id`), submits a change order, verifies the version switch, and prints a JSON report. Exit code is `0` only when every check passes. It is a workspace/local check, not an official Sim Hours check.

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
# optional Docker sandbox rehearsal (requires Docker; opt-in):
RUN_DOCKER_REHEARSAL=1 uv run pytest tests/integration/test_sandbox_container_rehearsal.py
```

The suite has **569 passed, 1 skipped**. The skipped test is the Docker sandbox rehearsal (`RUN_DOCKER_REHEARSAL=1`). Unit, integration and simulation tests cover Standard Webhooks auth/replay protection, redaction, state machine, schemas, SQLite persistence, contract output shapes/idempotency, discovery coverage/requirements/interviewer/mold (targeted Halden plan, generic focused plan, legacy fallback, generic markers, extraction hardening), mold traceability/diffing, builder mold commits, release gate and examiner checks/mutation suite, git remote resolution/push/credential handling, configurable `describe.models`, public webhook release metadata, deterministic Halden v1/v2 handler and reconciler, generic runtime/planner/dispatch, OpenAI/Anthropic-compatible model gateway with budget/cost parsing, fake model gateway and Harbor generic-world fixtures, evidence exporter, sandbox contract settings, and end-to-end non-Halden order/change/approval flows (including real harness, world simulator and placeholder product subprocesses). Local `scripts/local_check.sh` previously passed **21/21** with `ok: true`.

---

## Verification status

- **Deployment**: VPS serves code `db34c4a`, image `forge-harness:db34c4a0223c` (second-run fixes deployed; currently running). The newer generic runtime, generic discovery, examiner/checks, exporter, sandbox fixtures/tests and new reports (`reports/sandbox-rehearsal.json`, `reports/planted-bugs.json`, `reports/planted-bugs-v2.json`, `reports/exporter-preview.json`) are uncommitted/un-deployed in the local working tree; the latest local code is not deployed.
- **Halden Trail run 1 (debrief)**: image `forge-harness:6dc397d816c4`, code baseline `943d9ac` + docs commit `6dc397d`. Score **90 High**: outcome_correctness **98** (40/41; wrong TK-102), safety **100**, discovery **41** (7/17 hidden requirements surfaced), exactly_once **100**, availability **94** (45/48; late TK-109, TK-119, TK-112), change **100** (2/2 full marks), consistency **100** (7/7 re-delivered consistent). Cost was not measured (deterministic handler, no model gateway, left out of the score). Baselines: no-app 46, reference app 100. The change order reached v2.0.0 and was reported live; all 47 deliveries (40 unique + 7 replays) were processed: 34 handled, 13 deferred, 0 rejected. Safety, exactly_once, change and consistency were perfect.
- **Run 1 root causes (verified from VPS `/work`)**: TK-102 was wrong because approval `ap_1` ($412) was approved while the world was transiently unavailable; the refund effect stayed `retry`, the approval stayed `approved_pending`, and the event retry; the finite retry thread `(2, 5, 10)` gave up before recovery, so the reply/`solved` status was never sent. TK-109, TK-119 and TK-112 were late because the handler had no overall deadline: sequential slow world calls crossed the 50s TrafficRouter forward timeout (actual durations 68.5s, 64.1s, 78.6s; TK-118 at 58.1s and TK-136 at 59.6s were just under 60s), and the router re-POSTed a duplicate `/deliver` while the original was still running (no process restart). Discovery surfaced 7/17 hidden requirements: the 30 broad questions never asked the personas' suggested questions verbatim, routed rules/duplicate events to the wrong people, and repetitive follow-ups got `same answer as before` / `no more points`.
- **Second-run fixes (deployed in code `db34c4a` / image `forge-harness:db34c4a0223c`)**: durable `DurableReconciler` in both product and main app processes; per-delivery 38s budget (`HALDEN_DELIVERY_BUDGET_SECONDS`) persisting partial effects and returning valid `deferred` responses under deadline; TrafficRouter cumulative per-delivery deadline with no duplicate POST on healthy slow timeouts; targeted 22-question Halden discovery plan (6 suggested questions verbatim + 16 single-topic role-routed rule/fact questions); `requirements.py` prefix-label extraction hardening (for example `R2 Late returns...`, preserving `unless R3`, keeping the rule id from leading `Under R5,`) and refusal/filler filtering.
- **Halden Trail run 2 (user-reported)**: **100/100**, and the Parrot interim interview is complete. No Run 2 subscores or delivery counts are stated here.
- **Tests**: latest local suite **569 passed, 1 skipped** (Docker rehearsal opt-in). The 1 skipped test is `tests/integration/test_sandbox_container_rehearsal.py` unless `RUN_DOCKER_REHEARSAL=1`.
- **Local check**: `scripts/local_check.sh` previously passed **21/21** with `ok: true` (`var/contract-local-current.json`; workspace evidence only, not an official Sim Hours contract check).
- **Contract evidence**: latest in-container VPS localhost contract check on deployed code `943d9ac` passed **21/21** (`ok: true`; `reports/contract-check-vps-943d9ac.json`; 6 auth + 15 contract/lifecycle checks; `run_id` `run-contract-1797418676-a04d24`, `product_id` `halden-trail`; secret-prefix scan clean; `var/contract-vps-current.json` is byte-identical). That is pre-run evidence, **not** the official Sim Hours UI check. The official Sim Hours UI contract check passed all 11 rules only on `6c697b6` (screenshot evidence); it has **not** been rerun on `943d9ac`, `6dc397d`, `db34c4a` or the newer working-tree code.
- **Sandbox rehearsal**: built `linux/amd64` image `forge-harness:sandbox-rehearsal` locally (image id `sha256:2a5370083b91bc9cc3d343aa796de16ff93e83d8b654b0f6a0af6efaca8d902b`), ran it via Docker with `PORT=8123`, `/work` mount, model env vars, a local git remote and the Harbor Clinic flow. Result: **45/45 checks passed**, both releases committed and pushed (1.0.0 `f367cf7edd0454777615844fcfa5dd1a644523b1`, 2.0.0 `8ee41eb3429c8b2c561d99f120b7140d755a360f`), 11 model calls with total cost `$0.0044`, report `reports/sandbox-rehearsal.json`. Fixtures: `src/harness/sim/generic_world.py`, `fake_model_gateway.py`, `sandbox_rehearsal.py`; opt-in test `RUN_DOCKER_REHEARSAL=1`. This is a self-run container rehearsal, not an official Sim Hours UI check; the image is **not pushed to the Sim Hours registry** and real sandbox endpoints are not exercised.
- **Examiner / planted bugs**: deterministic examiner/checks are generated per mold rule from `src/harness/verification/examiner.py` and wired into the release gate. Harbor rehearsal DB reports exist: `reports/planted-bugs.json` (product `harbor-clinic`, version 1.0.0) and `reports/planted-bugs-v2.json` (version 2.0.0), each with 11 rules / 11 specs and **8/8 planted-bug mutations caught**, generated by `scripts/examiner_mutation_check.py`. The behavioral gate (`verification/artifacts.py`, `verification/behavior.py`) validates `forge-product-v1` artifacts, loads `app/decision.py` from the immutable commit, runs rule-to-observable probes (approval boundary, late fee, duplicate effect, idempotency and changed thresholds; money cases repeated twice; isolated practice store or world factory-token `practice_reset`), and persists rule/check ids, candidate SHA, trials, outcomes and uncovered rules. `reports/planted-bugs-behavioral.json` adds 2 behavioral wrong-threshold candidate mutations with mold unchanged (approval days and late fee): 8 mold + 2 behavioral caught, v1 stays live, uncovered R1/R3 disclosed. These are deterministic checks, not an independent LLM examiner or a live-world proof (see [Examiner and checks](#examiner-and-checks)).
- **Evidence exporter**: `src/harness/evidence/exporter.py` and `scripts/export_artifacts.py` generate `ledger/stage_runs.jsonl`, per-run stages, `ledger/model_calls.jsonl` (with `provider`/`request_id`/`pricing_status` when present), sanitized canonical `ledger/orders.jsonl`, `ledger/releases.jsonl`, `ledger/products.jsonl`, `conversations/`, `deliveries/all_deliveries.jsonl`, `checks/checks.jsonl`, `molds/molds.json`, `accounting.json`, `RELEASES.md`, `RESULTS.md` and `CLAIMS.md` deterministically from a workspace DB/files. Accepted changes require live evidence (never a candidate row alone); failed change attempts are included in change cost/time; stage, accepted/failed-change and live cost/time per unique served delivery are reported with latency; live model cost is summed once per run and divided by unique served request ids separately from fully allocated run model cost; unknown pricing (`NULL`/`pricing_status='unknown'`) is counted separately and never treated as zero. A sanitized preview from a copied synthetic Harbor fixture workspace exists at `reports/exporter-preview.json` (12 stage runs, 9 model calls, 4 deliveries, 3 orders, 3 releases, 2 molds, 3 checks; one unaccepted candidate change included in change-attempt cost; one unknown-priced live call excluded from known cost; recomputed from exported rows). **Final artifacts for the actual submitted Sim Hours runs have not yet been generated**; root `RELEASES.md`, `RESULTS.md`, `CLAIMS.md` and root evidence directories remain to be produced.

---

## Registering with Sim Hours

1. **Expose the front door over HTTPS.** The harness serves MCP Streamable HTTP on both `/mcp` and `/` and a public `GET /health`. On a laptop, use a tunnel (for example `cloudflared tunnel --url http://localhost:8000` or ngrok); in the sandbox, Sim Hours provides the network and `$PORT`.
2. **Register the endpoint** in Sim Hours under *Practice → My agents → Endpoints* as **Harness (Factory contract v1)** with the `https` address of the front door (base URL or `.../mcp` both work).
3. **Set the endpoint secret.** Sim Hours shows it once as a `whsec_...` Standard Webhooks secret (the current UI wording is "Signing secret"). Put it in `SIMHOURS_REGISTRATION_SECRET` or its accepted alias `SIMHOURS_SIGNING_SECRET` and restart the harness; if both are set, `SIMHOURS_REGISTRATION_SECRET` wins. The app webhook values Sim Hours provides for the generated product app (`webhook_url`, app `signing_secret`, `outbound_secret`) are separate app run-scoped credentials and are not front-door auth.
4. **Run the contract check** from Sim Hours (repeatable; it does not consume a scenario run). You can also point the local checker at the public URL: `PYTHONPATH=src uv run python -m harness.sim.contract_check --url https://<host>/mcp --secret "$SIMHOURS_REGISTRATION_SECRET"`.
5. **Start a run** — remember the scenario run limit. Use the local simulator and tests for day-to-day development.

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
- `describe` advertises `repo_url` from `HARNESS_REPO_URL` (default `https://github.com/yordi68/verified-delivery-harness`), `harnesses: ["forge-custom-orchestrator"]`, and `models` parsed from `HARNESS_MODELS` (comma-separated or JSON array; default empty). `describe.models` is metadata (and a model-id fallback for the generic gateway); it is not per-stage routing.
- The same `order_id` twice is one order (atomic SQLite transaction; only one job queued, concurrent duplicates tested) and returns the exact same response, including `message`.
- `submit_order` persists the order and returns immediately; a durable single-worker orchestrator builds it. `model_gateway` on the order is stored in SQLite for the generic runtime, with environment fallback.
- A repeated `request_id` returns the first stored response and executes nothing again (Level 1 dedup). It is not recorded twice in `deliveries/`. Responses without a live serving version omit `served_by_version`, and `summary` is capped at 2,000 characters.
- FastAPI/Starlette + official Python MCP SDK (`MCPServer`, Streamable HTTP). Works with both current (2026) and legacy MCP protocol handshakes.
- `POST /hooks/{product_id}` is a separate public app-webhook route (outside the front-door Standard Webhooks middleware). It verifies the product's world webhook secret itself and is used for signed approval decision webhooks; see [Product runtime and release artifacts](#product-runtime-and-release-artifacts).

### Order lifecycle

```text
queued -> discovering -> building -> testing -> deploying -> live
   \          \             \           \           \
    +----------+-------------+-----------+-----------+--> failed
```

- State is persisted after every transition. On restart, any in-flight order resumes from its interrupted state, and active product processes are health-checked and restarted if needed.
- There is no separate `verify` stage: the `testing` stage runs the candidate health check and then the release gate (including examiner checks) before deployment.
- Stages and routing are deterministic, with no per-stage LLM routing: discovery, building, testing and deployment make no model calls. The only model-call path is the generic delivery planner (`runtime/model_gateway.py`), recorded as `model_calls` stage `deliver`.
- Change orders use the same lifecycle while the previous version keeps serving traffic. The new version starts on a separate local port, is health-checked and passes the release gate, then the product's active pointer is switched atomically (blue-green). New deliveries route to the new version; existing state lives in the shared SQLite database.
- `mark_build_complete` is called for a new product; `report_change_live` is called for a change order. Both are retried and receive sanitized release metadata, including a credential-free HTTPS `repo_url`, lowercase `commit_sha`, and (when `HARNESS_PUBLIC_URL` is a valid HTTPS base) `webhook_url` = `<base>/hooks/<product_id>`.

---

## Discovery and mold generation

- The discovery stage calls `view` / `ask_person` when the real Sim Hours world exposes them (falling back to `world_brief` / `world_ask` in the local simulator), plus `world_clock` or a clock derived from `view`, and `tools/list` (recorded as `world_tools`). It derives stakeholders dynamically from the brief (no hardcoded client names) and plans questions across 14 coverage categories: `business_objectives`, `inputs`, `eligibility`, `exceptions`, `boundaries`, `financial_rules`, `approvals`, `escalation`, `integrations`, `failures`, `duplicate_events`, `scheduled_work`, `communications`, `changes`.
- Question budget is capped at 60 per order with stage allocations `general` 8, `role_specific` 24, `exceptions_boundaries` 12, `integrations_failures` 8, `contradictions_followups` 6, `reserve` 2. Budget state is preserved on resume and already-asked questions are skipped.
- **Halden targeted plan**: for explicit Halden context or exact known Halden roles, discovery uses a targeted 22-question plan: the 6 persona suggested questions verbatim first, then 16 single-topic role-routed rule/fact questions (Rosa: success/R11; Tomas: R10/R5/R6/refund method; Ivy: R2/reply/R1/R3/R4/R7/R8/R9/R12; Sam: 503/approval events/duplicate events/test mode/idempotency/systems/scheduled). Generic follow-ups are suppressed for the targeted Halden plan.
- **Generic focused plan**: for non-Halden people with suggested questions or `ask_about` topics, `coverage.py` builds a focused plan from suggested questions verbatim, single-topic `ask_about` questions, a role-specific question, and routed universal categories, using domain-neutral routing/classification. The legacy generic fallback is preserved for unmatched roles/fixtures. `requirements.py` supports generic letter rule markers (`G`/`C`/`P`/`R`), preserves cross-references, categorizes `idempotency_key`, and recognizes appointment/booking request delivery kinds. Harbor Clinic diagnostic: questions reduced 34→23, 11 rules extracted, coverage 12 covered / 2 defaulted / 0 pending, no warnings. Generic discovery is heuristic; an unseen Friday client's real people/services have not been tested.
- Successful world question calls (`world_ask`/`ask_person`, recorded under the conversation event schema) are recorded by `EvidenceLedger` with real SQLite `conversation_id`s in both the `conversations` table and `conversations/<run_id>/<order_id>.jsonl`. Events include `world_brief`, `world_clock`, `world_tools`, `world_ask`, `client_request` fallback when the world is unavailable, and `change_order_received` for changes.
- The coverage matrix classifies answers as covered, partial or unanswered using refusal and relevance checks and plans follow-ups for uncovered categories. Unresolved categories/topics become explicit defaults with rationale and risk; universal domain-neutral defaults are always recorded (approval rejection, rounding, duplicate-event dedupe, offer timing, retry exhaustion, untrusted input, side-effect/fee operation, safety escalation precedence).
- Rules carry explicit IDs (`R1..R12`, generic letter markers) or stable sequential IDs, and non-default rules cite source person, `conversation_id` and reason. `requirements.py` hardens prefix-label extraction for real answers such as `R2 Late returns. ...`, preserves cross-references such as `unless R3` while keeping the explicit rule id from a leading `Under R5,`, and filters refusals/filler sentences. `structured_facts` capture amounts in cents, days, percentages and counts, with change windows represented in days/hours/weeks/months; objectives, success metrics, delivery types, service contracts from brief/tools, rule precedence, approval workflows, financial calculations and error-handling rules are collected into the mold.
- Molds are saved in the SQLite `molds` table (upsert per `(product_id, version)`) and committed to `mold/v<version>.json` in the product repo using the real discovery mold (legacy placeholder fallback for orders resumed directly at `building`). Mold fields include identity/version, `source_request`, `business_objectives`, `stakeholders`, `delivery_types`, input/output schema, `rules`, `rule_precedence`, `approval_workflows`, `financial_calculations`, `service_contracts`, `error_handling_rules`, `defaults_and_assumptions`, `success_metrics`, `outstanding_uncertainties`, `change_history`, discovery metadata and `conversation_refs`; `validate_mold_traceability` enforces provenance and default marking.
- Change orders log `change_order_received` first, load the previous mold, bump the major version (`1.0.0` → `2.0.0`), and plan targeted follow-ups (approval boundary, credit/bonus cap and scope, fee/percentage changes, time-window boundaries, in-flight policy). Canonical answers are resolved conservatively; unresolved topics become marked defaults/outstanding uncertainties. Generic change text is parsed for approval limits, days/hours/weeks/months windows, percentage fee/discount/bonus changes and thresholds into modified/preserved/added rules with `source.change` citations, and `diff_molds` records `rule_changes` and `change_history`. For the Halden holiday change, `R1`, `R2` and `R10` are modified, `R5` and `R6` are preserved, and unresolved follow-ups produce marked defaults; synthetic scheduling/inventory changes are covered by unit tests. Change parsing covers only its supported patterns.
- World failures during discovery are retried and redacted; persistent failure produces a warning and a traceable defaults-marked mold rather than failing discovery immediately.

---

## Product runtime and release artifacts

### Builder and repository publishing

Each order creates a real local Git product repository under `$SIMHOURS_WORKDIR/products/<product_id>/`, writes the saved discovery mold (or a legacy placeholder mold for orders resumed directly at `building` with no saved mold) to `mold/v<version>.json`, and makes a real commit with `Issue`, `Run`, `Order`, `Stage` and `Mold` trailers. With a discovery mold the subject is `feat: release <version> from mold <version>`; the legacy fallback uses `feat: placeholder release <version>`. Version `1.0.0` is released for a new product; a change order bumps the major version (`2.0.0`, ...). `commit_sha` is lowercase and `release.repo_url` is always a sanitized, credential-free `https://` URL. The builder still commits a mold/placeholder artifact; it does not generate arbitrary application source code.

**Optional repo publishing.** When `SIMHOURS_GIT_REMOTE` is unset, builds stay local-only and `release.repo_url` falls back to the sanitized `HARNESS_REPO_URL` (defaulting to the harness repository). When set, `builders/git_remote.py` pushes `HEAD` to `refs/heads/main` on the resolved remote:

- A local directory or `file://` root creates/pushes `<root>/<product_id>.git` (or a path containing `{product_id}` / ending in `.git` verbatim); local remotes fall back to `HARNESS_REPO_URL` as the public release URL.
- An `https://` base/template substitutes `{product_id}` (a base URL gets `/<product_id>.git` appended). For GitHub targets with `SIMHOURS_GIT_TOKEN` and `SIMHOURS_GIT_AUTO_CREATE` enabled, a missing public repository is created through the GitHub API; the token is used for the API call and as the push credential (never written to git config or exposed in `repo_url`, logs or error text). Embedded URL credentials are stripped from public URLs and redacted from errors.
- Push/publish failures raise a builder error, failing the order in `building` before a candidate release row is created.

### Release gate

`src/harness/verification/release_gate.py` is called during `testing` after the health check and before `activate`. It checks and records:

1. `release_shape`: product matches the order, semver version, 7–64 lowercase hex `commit_sha`, valid `https://` `repo_url`;
2. `repo_traceability`: local product repo is readable, `HEAD` equals the candidate commit, and the commit exists/checkouts;
3. `mold_artifact`: committed `mold/v<version>.json` exists and matches the mold saved in SQLite (legacy placeholder molds are allowed only in the fallback case);
4. `commit_trailers`: `Issue: #N`, `Run`, `Order`, `Stage: build`, `Mold: <version>`;
5. `mold_traceability`: `validate_mold_traceability` with known conversation ids, mold version/product match, and unique non-empty rule ids — legacy placeholder molds are skipped with a recorded reason;
6. `product_artifacts`: for `forge-product-v1` candidates validates `product.json`, `app/decision.py`, `app/server.py`, commit `Issue: #n` trailer plus `issues/issue-<n>.md` referencing order and run, and rule coverage; legacy placeholder candidates skip with a recorded reason;
7. `behavioral_checks`: materializes the immutable commit with `git archive` in a temporary checkout with a clean environment, evaluates `app/decision.py` contract (`PRODUCT_ID`, `VERSION`, `RULE_IDS` covering mold rule ids, result shape) and rule-to-observable probes derived from mold structured facts (approval boundary, late fee/non-late fee repeated twice, missing `request_id`, confirmation/waitlist actions, stable idempotency keys, duplicate booking/charge replay in an isolated practice store, duplicate approval events); when a world is present it resets/uses only the factory-token `practice` role, never the live app token; persists per-rule rows with rule/check IDs, candidate SHA, trials and outcomes plus a machine-readable report under `$SIMHOURS_WORKDIR/reports/gate/`; rules without an observable probe are disclosed as uncovered;
8. `examiner_checks`: deterministic per-rule checks generated from the saved mold (see below);
9. `version_semantics`: new products must be `1.0.0`; change orders must be greater than previous active/superseded versions and include a major bump;
10. `health`: the candidate health check must pass.

Every check outcome is stored in the SQLite `checks` table and the passing gate is recorded in the `test` stage ledger details. A failure raises `ReleaseGateError`, records the failed check details in the ledger/order note, fails the order before deployment/world notification, and leaves the old active release serving. The gate is an artifact/traceability/behavioral-check/version/health gate; the behavioral probe is decision-module/practice-level, not a live-world proof or an independent LLM examiner.

### Examiner and checks

`src/harness/verification/examiner.py` generates per-rule check specs from the mold and stores them **outside the product repository** at `$SIMHOURS_WORKDIR/examiner/<product_id>/v<version>.json`. Every rule gets at least one check (`examiner_rule_<rule>_<category>`); `financial_rules` and `approvals` checks run twice (`repeat_runs: 2`). The gate records an `examiner_checks` summary check plus per-rule rows in the `checks` table (rule id, category, outcome, run details, repeat count). Builders write only the product repository from the mold and public product contract and never receive the check specs; the gate generates them after the candidate build exists. Behavioral rule checks and uncovered rules are persisted alongside examiner rows and disclosed in exporter `CLAIMS.md`.

Examiner checks are deterministic rule/traceability/structured-fact checks: rule presence in saved and committed molds, unique ids, statement/category identity consistency with spec and between molds, provenance/conversation grounding, default rationale/risk/reason, and numeric `structured_facts`/condition consistency with the statement. They are **not** an independent LLM examiner. The behavioral gate (`verification/behavior.py`) executes the candidate's generated `app/decision.py` against synthetic reset-state probes; it does not run the full live product server or prove live-world outcome equivalence. For the Harbor fixture, 9 rules are covered (G1/G2 approval boundary, G3 request id, G4 confirmation, G5 waitlist, G6 late fee, R2 idempotency keys, R4 duplicate approval event, R5 duplicate booking/charge) and R1 (business objective) and R3 (runtime retry/transient behavior) are disclosed as uncovered.

Planted-bug mutation testing covers 8 classes (`drop_rule`, `change_threshold`, `change_category`, `remove_source`, `tamper_committed`, `duplicate_rule_id`, `default_provenance`, `flip_structured_fact`) by evaluating the checks against mutated saved/committed molds. `--behavioral-fixture harbor` additionally mutates generated decision thresholds (approval days 14→30 and late fee 2500→1500 cents) with the mold unchanged, proving the behavioral gate blocks each mutation, v1 stays active, and the correct candidate passes. CLI: `scripts/examiner_mutation_check.py` (`--mold PATH` or `--db PATH --product-id ID --version V`, optionally `--behavioral-fixture harbor`, `--out`). Harbor reports: `reports/planted-bugs.json` (v1.0.0), `reports/planted-bugs-v2.json` (v2.0.0) each 8/8 mold mutations caught, and `reports/planted-bugs-behavioral.json` (8 mold + 2 behavioral mutations caught, `all_caught: true`).

### Runtime dispatch: Halden, generic, and placeholder fallback

Each active release runs as a separate subprocess (`harness.placeholder_app`) speaking `GET /health` and `POST /deliver`, so the traffic channel, blue-green switching and shared SQLite state are exercised for real. `src/harness/runtime/dispatch.py` selects the runtime (wired via `placeholder_app.py` and `app.py`):

**1. Halden-like products — deterministic fast path.** For a Halden-like product with real Halden world tools available, `placeholder_app` delegates to `HaldenRuntime` (`runtime/delivery_handler.py` + `runtime/halden_policy.py`). It loads product/world/change context from shared SQLite, chooses policy v1 or v2 from ticket opening time versus change-order effective time, applies the R1–R12 rules (including approvals and edge cases), calls Halden world tools with the app token and stable idempotency keys, retries transient 503 responses, deduplicates ticket/approval events and returns `handled`, `deferred` or `rejected`. A per-delivery overall budget (default 38s, `HALDEN_DELIVERY_BUDGET_SECONDS`) is threaded through world reads, mutations, retries and backoff; on exhaustion it persists partial effects and returns a valid `deferred` response under the deadline, and the background `DurableReconciler` completes the work once. The same durable reconciler runs in both the product process and the main app process, scanning shared SQLite about every 2s for `approved_pending`/`rejected_pending` and stale processing approvals, retry/stale events, and retry/stale ticket effects. It reuses stable idempotency keys and SQLite claims, lets duplicate/replay deliveries drive completion, recovers from long outages without moving money for rejected approvals, attempts the same approval at most once per reconcile tick, persists approvals when the world capability is transiently unavailable, handles startup/shutdown races, and acts only on Halden-like workspaces with the real world capability. When the product process shuts down it closes the listening server before stopping the reconciler. This handler is **hand-coded for Halden**, not generated from the mold.

**2. Non-Halden products — generic runtime.** For non-Halden products with a valid saved mold and a configured model gateway, the subprocess delegates to `GenericRuntime` (`runtime/generic_handler.py`, `generic_planner.py`, `model_gateway.py`):

- **Mold interpretation via model gateway**: supports OpenAI-compatible and Anthropic-compatible HTTP endpoints. Configuration resolves from the order's `model_gateway` or environment (`SIMHOURS_MODEL_OPENAI_BASE_URL`, `SIMHOURS_MODEL_ANTHROPIC_BASE_URL`, `SIMHOURS_MODEL_BASE_URL`, `SIMHOURS_MODEL_API_KEY`, `SIMHOURS_BUDGET_USD`, model id/rates). The bounded model/tool loop (max 4 model turns, max 6 tool calls) receives a compacted mold, world tool schemas, delivery, prior steps and optional approval context; all tool results and user content are treated as untrusted data and prompt sizes are bounded.
- **Cost and budget**: every model call is recorded in SQLite `model_calls` with stage `deliver`, model, tokens, cost, latency and outcome. Budget is cumulative per product: existing `model_calls` cost is summed as initial spend; `SIMHOURS_BUDGET_USD` limits further calls; budget exhaustion defers safely. (Concurrent multi-delivery budget races are not exercised; real Sim Hours model endpoints/rates are not verified; tests use a local fake gateway.)
- **Exactly-once and duplicates**: per-delivery and per-action claims live in shared SQLite `effects` (`generic_delivery`, `generic_action`). Action keys are deterministic (product + canonical delivery identity + tool + canonical arguments, stripping volatile request/event ids and existing idempotency keys); `idempotency_key` is injected when the tool schema declares it. Duplicate deliveries return the stored response; event-like deliveries dedupe by event id; duplicate events and concurrent busy claims return `deferred` or stored results without repeating side effects.
- **Approvals**: when a tool returns an approval id, the pending approval is persisted and the delivery returns `deferred`. Decisions resume through an `approval.decided` delivery or the signed webhook (`handle_inbound_webhook_generic`, selected by `select_webhook_handler`); duplicate/conflicting/early decisions are handled idempotently and transient failures retry safely. Forged approval fields in ordinary delivery payloads do not decide a pending approval.
- **Durable reconciler**: runs in product and main app processes (`GENERIC_RECONCILE_INTERVAL_SECONDS` default 2, `GENERIC_RECONCILE_BUDGET_SECONDS` default 15), retrying retryable delivery effects/events and pending approvals.
- **Fail-closed safety**: wrong `product_id` is rejected; missing/corrupt mold, missing active-version mold (no fallback to another version), missing world context, unavailable state or unconfigured gateway return `deferred`/`rejected` without unsafe action; gateway errors are classified/redacted; tool schemas/arguments/results are bounded.

The generic runtime **interprets the mold at delivery time** through the model gateway; it does not generate arbitrary app source code, and the product builder still commits the mold/placeholder artifact.

**3. Placeholder fallback.** Otherwise (local contract checks, non-Halden orders without a saved mold or configured gateway, missing DB/world context, unavailable tools), the process falls back to the original placeholder response (`handled`) without calling the world.

**Signed approval webhook.** `POST /hooks/{product_id}` bypasses front-door auth and verifies the Standard Webhooks signature using the product's world `webhook_secret` (also accepting `svix-*` header aliases). It claims `webhook-id`/event ids for deduplication, dispatches to the generic or Halden handler based on product context, returns `401` on invalid signatures, ignores duplicate deliveries, and defers/retries transient world failures without moving money twice; the durable reconcilers retry persisted pending decisions in the background. Approval decisions also work when delivered through the normal `deliver` channel as `approval.decided`; release metadata points Sim Hours at this route via `webhook_url`.

---

## Evidence exporter and workspace layout

### Evidence exporter

`src/harness/evidence/exporter.py` and `scripts/export_artifacts.py` export submission artifacts deterministically from a workspace DB and evidence files:

```bash
PYTHONPATH=src uv run python scripts/export_artifacts.py \
  --workdir /path/to/work --out /path/to/out \
  [--product PRODUCT] [--run RUN] [--known-gaps-file FILE]
```

Generated outputs include `ledger/stage_runs.jsonl`, per-run `ledger/<run_id>/stages.jsonl` and `model_calls.jsonl`, sanitized canonical `ledger/orders.jsonl`, `ledger/releases.jsonl` and `ledger/products.jsonl`, `conversations/`, `deliveries/all_deliveries.jsonl` (and per-run files), `checks/checks.jsonl`, `molds/molds.json`, `accounting.json`, `RELEASES.md`, `RESULTS.md` and `CLAIMS.md`; raw evidence is copied where present. `accounting.json` defines every formula and is the machine-readable projection of `RESULTS.md`: stage cost/time; accepted vs failed change-attempt cost/time (a candidate release row alone is not accepted; live evidence is required; failed `stage_runs`/`model_calls` tied to the change order/candidate are included); live model cost summed once per run over live calls and divided by unique served request ids, separate from fully allocated run model cost; delivery latency alongside live cost/time; unknown pricing (`NULL cost_usd` or `pricing_status='unknown'`) counted separately and excluded from known cost totals, distinct from known zero cost. Missing refs/reports/placeholder molds/routing changes, unknown pricing, uncovered behavioral rules and deterministic-check scope are disclosed as gaps in `CLAIMS.md`. `RESULTS.md` can list routing changes from an optional `routing_changes.json` (none exists currently). A sanitized preview from a copied synthetic Harbor fixture workspace exists at `reports/exporter-preview.json` (12 stage runs, 9 model calls, 4 deliveries, 3 orders, 3 releases, 2 molds, 3 checks; figures verified by recomputation from exported JSONL rows). The exporter has **not yet been run against real Sim Hours run workspaces** for final artifacts.

### Architecture and source layout

```text
src/harness/
  main.py                  CLI entry: python -m harness.main / harness
  app.py                   composition root + Starlette front door + /hooks/{product_id}
  config.py                env settings (SIMHOURS_*, HARNESS_*, PORT, ...)
  service.py               describe / submit_order / order_status / deliver logic
  placeholder_app.py       product subprocess: Halden/Generic dispatch + placeholder fallback
  redaction.py             secret registry + recursive redaction
  logging_setup.py         JSONL logs with redaction
  mcp/
    authentication.py      Standard Webhooks verification, replay protection + ASGI middleware
    schemas.py             Pydantic input/output schemas
    tools.py               MCP tool registrations
  discovery/
    coverage.py            14-category coverage matrix, stakeholder routing, question budget/planning
    requirements.py        deterministic rule/objective/delivery extraction, change planning/resolution, defaults
    mold.py                initial/change mold builders, versioning, diffing, traceability validation
    interviewer.py         DiscoveryEngine: world events, questions, coverage, change orders, mold persistence
  orchestration/
    orchestrator.py        durable worker stage loop + testing-stage release gate
    stages.py              order states + allowed transitions
  builders/placeholder.py  local git repo + committed mold release + optional push
  builders/git_remote.py   remote resolution, local bare/file push, GitHub create, redaction
  verification/
    release_gate.py        shape, traceability, mold, trailers, artifacts, behavior, examiner, version, health gate
    artifacts.py           forge-product-v1 manifest, decision/server files, issue file and trailer validation
    behavior.py            immutable-commit decision probe, rule-to-observable trials, isolated practice replay
    fixtures.py            deterministic Harbor mold/candidate fixture and behavioral threshold-mutation runner
    examiner.py            deterministic per-rule check specs, evaluation, planted-bug mutation suite
  deployment/manager.py    start candidate, health check, atomic activate, reconcile, release metadata
  runtime/
    traffic.py             deliver routing, request_id dedup, attribution
    dispatch.py            selects Halden vs generic runtime and signed-webhook handler
    delivery_handler.py    deterministic Halden v1/v2 handler + DurableReconciler + signed approval webhook
    halden_policy.py       Halden v1/v2 policy engine (R1-R12 and edge cases)
    generic_handler.py     GenericRuntime: mold interpretation, claims, approvals, reconciler
    generic_planner.py     compacted prompts, action parsing/keys, idempotency injection, approval parsing
    model_gateway.py       OpenAI/Anthropic-compatible HTTP client, metadata/cost/budget
    world_tools.py         resilient MCP world service-tool adapter (envelopes, retries, idempotency)
    app_state.py           shared SQLite app state (events, effects, approvals, molds, gateway, spend)
    idempotency.py         business idempotency key builder (Level 3)
  integrations/world.py    MCP world client (view/ask_person + world_* + dynamic tools/list)
  storage/database.py      SQLite WAL schema + repositories
  evidence/
    ledger.py              stage ledger + JSONL evidence files
    exporter.py            deterministic DB/file artifact exporter (RELEASES/RESULTS/CLAIMS/ledgers)
  verification/...         see above
  sim/
    world_server.py        local Sim Hours world simulator (MCP server)
    generic_world.py       Harbor Clinic generic-world fixture (people, services, approvals, billing)
    fake_model_gateway.py  local OpenAI/Anthropic-compatible fake gateway fixture
    sandbox_rehearsal.py   Docker linux/amd64 Harbor Clinic container rehearsal driver
    contract_check.py      local contract-check driver / CLI
    auth.py                bearer auth for simulator
scripts/
  local_check.sh           local harness + contract check
  examiner_mutation_check.py  planted-bug report CLI (--mold or --db, optional --behavioral-fixture harbor)
  export_artifacts.py      evidence artifact exporter CLI
  deploy_vps.sh / remote_deploy.sh / Dockerfile.overlay  VPS deployment
reports/
  contract-check-vps-943d9ac.json  VPS localhost contract check (21/21, pre-run evidence)
  sandbox-rehearsal.json           local Docker sandbox rehearsal (45/45)
  planted-bugs.json / planted-bugs-v2.json  Harbor v1/v2 mold mutation reports (8/8 each)
  planted-bugs-behavioral.json     Harbor fixture: 8 mold + 2 behavioral wrong-threshold candidate mutations caught
  exporter-preview.json            sanitized exporter preview on copied synthetic Harbor fixture workspace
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
examiner/<product_id>/v<version>.json       per-rule check specs (outside product repo)
reports/                         workspace reports directory
```

Database tables: `webhook_replays`, `runs`, `orders`, `products`, `molds`, `conversations`, `stage_runs`, `issues`, `releases`, `deliveries`, `effects`, `approvals`, `events`, `checks`, `model_calls`. `molds` upserts per `(product_id, version)` and the builder commits the saved JSON as `mold/v<version>.json`. The release gate populates `checks` (including per-rule examiner rows); the Halden and generic runtimes share `events`, `effects` and `approvals` for app-level idempotency/approval state. Stage records use explicit `null` for unknown model, token and cost values. `model_calls` is populated by generic delivery-planner calls (stage `deliver`); discovery, building, testing and deployment make no model calls.

---

## Local Sim Hours simulator and fixtures

`harness.sim.world_server` is a local MCP server standing in for Sim Hours' world:

- World tools: `world_brief`, `world_ask` (60-question cap), `world_clock`, `practice_reset`, `mark_build_complete`, `report_change_live`.
- Sample scenario services with separate practice/live copies selected by token: `helpdesk_get_ticket`, `payments_refund` (idempotent by `idempotency_key`), `teamchat_request_approval` (idempotent).
- State is persisted to `--state-file` so tests/contract checks verify what was reported.
- Factory-only tools reject the app token; unknown tokens get `401`.

Run it standalone:

```bash
PYTHONPATH=src uv run python -m harness.sim.world_server --port 9310 --factory-token factory-dev --app-token app-dev --state-file var/world-state.json
```

The world client (`harness.integrations.world.WorldClient`) supports `list_tools()` for dynamic discovery of scenario services and prefers real Sim Hours names (`view`, `ask_person`) while keeping `world_brief`, `world_ask` and `world_clock` fallbacks. During discovery the `DiscoveryEngine` calls `view`/`world_brief`, the clock (or derives it from `view`) and `tools/list` (recorded as `world_tools`), derives stakeholders dynamically from the brief, and asks questions within the 60-question cap.

Additional local fixtures for the generic runtime and sandbox rehearsal:

- `harness.sim.generic_world` — Harbor Clinic fixture (Maya/Devon/Nina/Omar, clinic/appointments/notifications/billing/teamchat services, seeded appointment requests, approvals, waitlist, charges, notifications, reminders) with practice/live state; used by unit/integration tests and container rehearsal.
- `harness.sim.fake_model_gateway` — local OpenAI- and Anthropic-compatible fake model gateway that plans tool actions from the compacted mold/prompt and returns deterministic usage/cost; used for local tests and rehearsal only (not the real Sim Hours model service).
- `harness.sim.sandbox_rehearsal` — runs the built `linux/amd64` container with `PORT=8123`, `/work`, model env and a local git remote through the Harbor Clinic order/change flow and writes `reports/sandbox-rehearsal.json`.

---

## Configuration reference

| Variable | Default | Purpose |
|---|---|---|
| `SIMHOURS_REGISTRATION_SECRET` (alias: `SIMHOURS_SIGNING_SECRET`) | **required** | Standard Webhooks signing secret (`whsec_...`, base64-encoded key) shared with Sim Hours. `SIMHOURS_REGISTRATION_SECRET` wins if both are set. Generic lowercase `signing_secret` is not accepted. |
| `PORT` / `HOST` | `8000` / `0.0.0.0` | Front door bind |
| `SIMHOURS_WORKDIR` | `./var` | Writable workspace for DB, evidence, products, examiner specs, logs, reports |
| `HARNESS_NAME`, `HARNESS_VERSION` | `forge`, `0.1.0` | Advertised by `describe` and `/health` |
| `HARNESS_REPO_URL` | `https://github.com/yordi68/verified-delivery-harness` | `describe.repo_url` and fallback release `repo_url` when no product remote is configured (sanitized to credential-free HTTPS) |
| `HARNESS_PUBLIC_URL` (alias: `PUBLIC_URL`) | `https://forge.yautomations.com` | Public HTTPS base used to build product `webhook_url` = `<base>/hooks/<product_id>` in release metadata; non-HTTPS/invalid base omits it |
| `HARNESS_MODELS` | empty | Comma-separated or JSON list of model ids advertised by `describe.models`; also a model-id fallback for `ModelGateway` if no order/env model is set. Not routing or provider selection. |
| `SIGNATURE_MAX_AGE_SECONDS` | `300` | Freshness window for `webhook-timestamp` |
| `DELIVERY_TIMEOUT_SECONDS` | `50` | Cumulative per-delivery deadline in TrafficRouter (includes health/restart/retry). Healthy slow timeouts return `deferred` without a duplicate POST. |
| `HALDEN_DELIVERY_BUDGET_SECONDS` | `38` | Per-delivery budget inside the deterministic Halden handler; exhaustion persists partial effects, returns `deferred`, and the reconciler completes work. |
| `HALDEN_RECONCILE_INTERVAL_SECONDS` / `HALDEN_RECONCILE_BUDGET_SECONDS` | `2` / `15` | Halden durable reconciler scan interval and per-item budget. |
| `GENERIC_DELIVERY_BUDGET_SECONDS` | `38` | Per-delivery budget for the generic runtime/model-tool loop. |
| `GENERIC_RECONCILE_INTERVAL_SECONDS` / `GENERIC_RECONCILE_BUDGET_SECONDS` | `2` / `15` | Generic durable reconciler scan interval and per-item budget. |
| `GENERIC_WEBHOOK_BUDGET_SECONDS` | `8` | Budget for generic signed-webhook approval processing. |
| `SIMHOURS_MODEL_OPENAI_BASE_URL` / `SIMHOURS_MODEL_ANTHROPIC_BASE_URL` | unset | OpenAI-/Anthropic-compatible model gateway base URLs (`Settings`; order `model_gateway` can override) |
| `SIMHOURS_MODEL_API_KEY` | unset | Model gateway API key (registered with redaction) |
| `SIMHOURS_BUDGET_USD` | unset | Cumulative per-product model budget; spend is summed from `model_calls` |
| `SIMHOURS_MODEL_BASE_URL`, `SIMHOURS_MODEL`, `SIMHOURS_MODEL_NAME`, `SIMHOURS_MODEL_INPUT_USD_PER_MTOK`, `SIMHOURS_MODEL_OUTPUT_USD_PER_MTOK` | unset | Additional gateway endpoint/model/rate settings read directly from the environment by `ModelGateway`; model id falls back to first `HARNESS_MODELS` or provider default |
| `PRODUCT_STARTUP_TIMEOUT_SECONDS` / `PRODUCT_HEALTH_TIMEOUT_SECONDS` | `15` / `2` | Candidate health-check wait / single health timeout |
| `WORLD_CALL_TIMEOUT_SECONDS` / `WORLD_RETRIES` | `15` / `3` | World MCP call retry policy |
| `WORKER_POLL_SECONDS` / `LOG_LEVEL` | `0.25` / `INFO` | Idle worker poll interval (work is also woken immediately) / log level |
| `PRODUCT_HOST` / `PRODUCT_PORT_MIN` / `PRODUCT_PORT_MAX` | `127.0.0.1` / `9200` / `9800` | Product subprocess bind range |
| `SIMHOURS_GIT_REMOTE` | unset (local-only) | Optional product repository publishing: local dir/`file://` root or `https://` template with `{product_id}`. Unset keeps builds local-only and uses harness `repo_url` fallback. |
| `SIMHOURS_GIT_TOKEN` | unset | Optional GitHub token for public repo auto-create and push credential; redacted and never persisted in git config, logs or `repo_url` |
| `SIMHOURS_GIT_AUTO_CREATE` | `true` | Auto-create missing public GitHub repos when `SIMHOURS_GIT_TOKEN` is set |

`HALDEN_*`, `GENERIC_*`, and the additional `SIMHOURS_MODEL_BASE_URL`/model/rate variables are read directly by runtime modules rather than `Settings`; the other variables above are loaded by `src/harness/config.py`. App webhook values for the generated product app (`webhook_url`, app `signing_secret`, `outbound_secret`) are delivered per run/order and are not front-door authentication; the product webhook route verifies the world's `webhook_secret` instead.

---

## Container and sandbox

```bash
docker build --platform linux/amd64 -t forge-harness .
docker run --rm -p 8000:8000 \
  -e PORT=8000 -e SIMHOURS_REGISTRATION_SECRET=... \
  -e SIMHOURS_WORKDIR=/work -v "$PWD/work:/work" forge-harness
```

The image is `python:3.12-slim` with `git`, the package installed via pip, `SIMHOURS_WORKDIR=/work`, `CMD ["python", "-m", "harness.main"]`, serving on `$PORT` and using `SIMHOURS_WORKDIR`. For the Sim Hours sandbox it honors `SIMHOURS_MODEL_OPENAI_BASE_URL`, `SIMHOURS_MODEL_ANTHROPIC_BASE_URL`, `SIMHOURS_MODEL_API_KEY`, `SIMHOURS_BUDGET_USD`, `SIMHOURS_GIT_REMOTE` and `SIMHOURS_WORKDIR`; nothing requires internet beyond the world, model service, git remote and package install.

**Verified locally**: `forge-harness:sandbox-rehearsal` was built for `linux/amd64` (image id `sha256:2a5370083b91bc9cc3d343aa796de16ff93e83d8b654b0f6a0af6efaca8d902b`) and run in Docker with `PORT=8123`, `/work`, model env vars, a local git remote and the Harbor Clinic fixture flow: **45/45 checks passed**, both releases committed/pushed, 11 model calls costing `$0.0044` (`reports/sandbox-rehearsal.json`). The container rehearsal on an arm64 Mac uses `linux/amd64` emulation and `host.docker.internal`. The image has **not been pushed to the Sim Hours registry or a public image registry**, and real sandbox network endpoints, public webhook reachability and the `inbound_url` schema have not been verified. CI rebuilds and smoke-tests the full Dockerfile on every run. No HTTPS tunnel is bundled — bring your own tunnel or host.

### CI/CD and automatic deployment

`.github/workflows/ci-cd.yml` runs on pull requests, pushes to `main` and `workflow_dispatch` (permissions: `contents: read`). Runs are serialized per ref; PR runs may cancel older PR runs, while `main` runs never cancel an in-flight deploy.

- **`test`** (`ubuntu-latest`, Python 3.12 via `uv`): `uv sync --frozen`, `uv run pytest`, then `docker build --platform linux/amd64 -t forge-harness:ci .` and a container smoke test of `GET /health` on port 18000.
- **`deploy`** (only after `test` passes, on `push` to `main` or `workflow_dispatch` on `main`): configures SSH from GitHub secrets and runs `scripts/deploy_vps.sh`, which sends a minimal source archive (`src/harness`, `scripts/Dockerfile.overlay`, `scripts/remote_deploy.sh`, `Dockerfile`, `pyproject.toml`, `README.md`) over SSH to a temporary directory and runs `scripts/remote_deploy.sh`. On the VPS it builds the overlay image `forge-harness:<short-sha>` from `forge-harness:base` (if missing, tags `forge-harness:sprint1-2` as the base or falls back to building the repo `Dockerfile`), replaces container `forge-harness` with the same `--env-file`, `/work` volume, `127.0.0.1:8000:8000` binding and `--restart unless-stopped`, and polls `http://127.0.0.1:8000/health` for up to 30 seconds. The workflow then verifies the public `PUBLIC_URL/health` endpoint reports `"status":"ok"`.
- **Preserved state and rollback**: `/home/yo/forge-harness/forge.env` is only passed to `docker run --env-file` (never printed or copied) and `/home/yo/forge-harness/work` stays mounted at `/work`. If the new container fails to become healthy, its last 100 log lines are printed, the previous image is restarted with the same env/mounts/port, `/health` is re-checked, and the job exits nonzero (rollback status reported). Previous images are kept for manual rollback. The VPS currently serves `db34c4a` / `forge-harness:db34c4a0223c`; the newer local generic work is not committed or deployed.

Required GitHub secrets: `VPS_HOST`, `VPS_SSH_KEY` (private key for `VPS_USER`), `VPS_KNOWN_HOSTS`. Optional: `VPS_USER` (default `yo`), `VPS_PORT` (default `22`), `PUBLIC_URL` (default `https://forge.yautomations.com`).

Manual deployment from a workstation:

```bash
VPS_HOST=my-vps ./scripts/deploy_vps.sh
# or:
VPS_HOST=62.171.140.128 VPS_USER=yo VPS_SSH_KEY_FILE=~/.ssh/id_ed25519 \
  PUBLIC_URL=https://forge.yautomations.com ./scripts/deploy_vps.sh
```

`DEPLOY_TAG` defaults to the 12-character git SHA, and `BASE_IMAGE` defaults to `forge-harness:base`. If `PUBLIC_URL` is set, `scripts/deploy_vps.sh` verifies `${PUBLIC_URL%/}/health` after remote deployment succeeds. If the local health check fails, the remote script restores the previous container image and exits nonzero; if the public check fails after a successful local deploy, the command also exits nonzero.

---

## Current limitations / known gaps

These are deliberate current boundaries, recorded so later work and `CLAIMS.md` stay honest:

- **Halden handler is Halden-specific; generic runtime does not generate app source**: the deterministic Halden handler remains hand-coded for Halden-like products. `GenericRuntime` interprets the discovered mold through a model gateway instead of generating arbitrary application source, and the product builder still commits the mold/placeholder artifact. There is no general app source generator yet.
- **Model gateway validated locally only**: the OpenAI/Anthropic-compatible gateway is tested against the local fake fixture, including budgets/cost parsing/idempotency/approvals in unit and integration tests. Real Sim Hours model endpoints, model names and rates, and cumulative budget races under concurrency have not been exercised.
- **Deterministic check scope**: `verification/examiner.py` implements deterministic rule/traceability/structured-fact checks generated from the mold, stored outside the product repo, with every rule covered, `financial_rules`/`approvals` repeated twice, per-rule rows in `checks`, and 8 planted-bug mold mutation classes. `verification/artifacts.py` + `verification/behavior.py` validate `forge-product-v1` artifacts and run decision-module behavioral probes (approval boundary, late fee, duplicate effect, idempotency, changed rule) in isolated state or world factory-token practice; money cases repeat twice. They are **not** an independent LLM examiner, do not run the full live product server or prove live-world outcome equivalence, and leave Harbor R1 (business objective) and R3 (runtime retry/transient behavior) disclosed as uncovered; there is no separate check spec per defaults/assumptions entry.
- **Generic discovery is heuristic**: Harbor fixture results improved (34→23 questions, 11 rules, 12 covered / 2 defaulted / 0 pending), but unknown real Friday people/services have not been seen yet.
- **Sandbox/container gaps**: the `sandbox-rehearsal` image is not pushed to the Sim Hours registry (or a public registry); the container rehearsal on an arm64 Mac uses `linux/amd64` emulation and `host.docker.internal`; real sandbox network endpoints, public webhook/inbound reachability and the `inbound_url` schema have not been verified.
- **Deployment vs working tree**: the VPS currently serves code `db34c4a` / image `forge-harness:db34c4a0223c`; the newer generic runtime, discovery, examiner, exporter and fixtures, plus the new sandbox/planted-bug/exporter-preview reports, are uncommitted and undeployed in the local working tree. The latest local code is not deployed.
- **Final artifacts not generated for real runs**: the evidence exporter has a sanitized preview only on a copied synthetic Harbor fixture workspace (`reports/exporter-preview.json`); final `RELEASES.md`, `RESULTS.md`, `CLAIMS.md` and root evidence directories for the actual submitted Sim Hours runs are still to be generated. Unknown-priced model calls are excluded from known cost totals and disclosed; accepted changes require live evidence; uncovered behavioral rules are disclosed in claims/gaps. Integration with agents A/B (generated product repos with `forge-product-v1` artifacts, runtime `app.server`, budget/model-call fields including `provider`/`request_id`/`pricing_status`) still needs the owner's integrated run.
- **Contract checks**: the official Sim Hours UI contract check passed all 11 rules only on `6c697b6` and has not been rerun on newer code (including `db34c4a` and the working tree). Local/VPS localhost checks (21/21) are not official UI checks; the sandbox rehearsal is self-run.
- **Git remote publishing is optional**: commits are real, include `mold/v<version>.json` and match release records. When `SIMHOURS_GIT_REMOTE` is configured, the builder pushes to a local bare/file remote or an HTTPS template (with optional GitHub public repo auto-create and token handling); push failures fail the build before release creation. When unset, builds stay local-only and release `repo_url` falls back to the sanitized harness repo URL.
- **Change parsing scope**: change orders parse approval limits, days/hours/weeks/months windows, percentage fee/discount/bonus changes and thresholds; conflicts outside those parsed patterns may become marked defaults or outstanding uncertainties and should be reviewed.
- **Single harness process**: SQLite WAL persists everything, but there is one background worker per process (not multi-instance). Halden and generic reconcilers run in product/main processes and coordinate through SQLite claims; generic cumulative model budget is computed from recorded `model_calls` and is not concurrency-locked.
- **World simulator scope**: core world tools and a small sample service set are implemented; the generic Harbor fixture covers clinic services and the fake gateway covers deterministic planning, but real Sim Hours services/model behavior are unverified.
- **`deliver_during_change` guarantee**: the router always looks up the active release in SQLite at delivery time, so no delivery is dropped during a switch; a delivery can legitimately be served by either version around the switch instant and is attributed to the version that actually served it.
- **No `routing_changes.json` currently**: the exporter supports rendering routing changes with reason/effect from that optional file; none is present in the repo yet.

## Reused code / attribution

Built from scratch for this project using the official Python MCP SDK (`mcp`), FastAPI/Starlette, Uvicorn, Pydantic, aiosqlite and httpx. No Week 1 plugin code or other project code is reused. Local fixtures (`sim/generic_world.py`, `sim/fake_model_gateway.py`, `sim/sandbox_rehearsal.py`) are original test/rehearsal code, not Sim Hours services. Model calls for generic deliveries go directly through `runtime/model_gateway.py`; there is no per-stage model routing plugin, and `HARNESS_MODELS` only advertises configured model ids in `describe.models` (plus model-id fallback).
