# Forge — Verified Delivery Harness

Forge is the delivery harness for **TRP2 Week 2**. It receives a client's app request from **Sim Hours** through an MCP front door (Factory contract v1), discovers the client's rules, produces a traceable mold, builds and gates a release, deploys it, and serves live traffic with change orders.

**Current status.** `main` HEAD contains the merged final-hardening work (latest code-change commit `7e7614a`; docs-only commits may follow). CI/CD deploys every push to `main` to the VPS and verifies the public `/health` endpoint; the latest deployed code is `7e7614a` plus any following docs-only commits. The VPS environment currently has **no model gateway settings** (`SIMHOURS_MODEL_*`, `SIMHOURS_BUDGET_USD` are absent), and the Friday hosted run supplies no model per tutor guidance; configure the project gateway URL, key, model and budget before Friday. Full local suite: **682 passed, 1 skipped** (Docker opt-in test). Latest `scripts/local_check.sh` passed **21/21** (`ok: true`, workspace-local, not an official Sim Hours UI check). The official Sim Hours UI contract check last passed on `6c697b6` and has **not** been rerun on current code. Latest sandbox rehearsal (`reports/sandbox-rehearsal-final-candidate.json`): **48/48** checks on `linux/amd64` overlay image `forge-harness:final-candidate-overlay` (`sha256:00bf1020cb70c090ac3452e20f1cd77c19f29644df8e6ebade654695b7473237`) built from `forge-harness:sprint3`, with 2 model calls / `$0.0008`; the image is **not pushed to the Sim Hours registry** and real sandbox endpoints are unverified. Run 2 submission artifacts are exported at repository root (`RELEASES.md`, `RESULTS.md`, `CLAIMS.md`, `accounting.json`, `routing_changes.json`, `ledger/`, `conversations/`, `deliveries/`, `checks/`, `molds/`) from the verified archive; Friday's run artifacts are not included yet and the aggregate export must be rebuilt/combined after Friday.

- **Halden Trail run 1** (image `forge-harness:6dc397d816c4`, code baseline `943d9ac` + docs commit `6dc397d`): debrief **90 High** (outcome 98/40 of 41, safety 100, discovery 41/7 of 17, exactly_once 100, availability 94/45 of 48, change 100, consistency 100; cost not measured). Details and root causes are in [Verification status](#verification-status).
- **Halden Trail run 2** (user-reported): **100/100**, and the Parrot interim interview is complete. Detailed Run 2 subscores/breakdown are not in this repo. Run 2 evidence is archived and verified at the private VPS path `/home/yo/forge-harness/archives/halden-run2-01a27f21-20261217` and local gitignored `var/archives/halden-run2-01a27f21-20261217.tar.gz` (run `01a27f21-7430-7346-a429-fdc7fc8520d6`; releases `1.0.0` `56519a8ad33de854059eef6f75312c0538a4b03e` superseded and `2.0.0` `2aa9efe6029b7a6730e32eb39c8507d1d8c809b5` active; 47 deliveries, 2 molds, 14 checks, 8 stage_runs, 30 conversations; integrity ok). The original `/work` is intact; never publish the DB or credentials.
- **Halden product repo audit**: `yordi68/halden-trail` and `yordi68/halden-trail-run1-score90` are public, created under owner `yordi68`; commits are authored/committed by `Forge Harness <forge@harness.local>` dated Dec 16 2026. The trees contain only `README.md`, `app/placeholder.txt` and `mold/v1.0.0.json` (plus the v2 mold in the second commit). **No GitHub issues exist** and there is **no executable code**; history was preserved with no backfilled issues or rewrites. This is disclosed in the gaps below.
- **Implemented now**: MCP front door, Standard Webhooks auth, durable order state, discovery/molds, change orders, `forge-product-v1` builder with GitHub/local issue records, executable decision-module codegen (configured coding model, labeled deterministic template fallback), immutable release checkouts, release gate with `product_artifacts`, behavioral decision probes and deterministic examiner checks, git remote publishing, deterministic Halden handler, release-bound generic runtime with deterministic `evaluate` plans plus guarded model fallback, cross-process budget reservations and run-stop, blue-green traffic router, evidence ledger, evidence exporter and sandbox rehearsal fixtures.
- **Tests**: **682 passed, 1 skipped** (Docker rehearsal opt-in). See [Tests](#tests) and [Verification status](#verification-status).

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

It starts the harness on a free workspace, spawns the local world simulator, signs requests like Sim Hours with Standard Webhooks, exercises all four tools, checks negative auth cases (missing headers, bearer-only, bad signature, stale timestamp, tampered body, replayed `webhook-id`), runs a new-product order through to live, delivers requests (including a duplicate `request_id`), submits a change order, verifies the version switch, and prints a JSON report. Exit code is `0` only when every check passes. Latest run: **21/21**, `ok: true`. It is a workspace/local check, not an official Sim Hours check.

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

The suite has **682 passed, 1 skipped**. The skipped test is the Docker sandbox rehearsal (`RUN_DOCKER_REHEARSAL=1`). Unit, integration and simulation tests cover Standard Webhooks auth/replay protection, redaction, state machine, schemas, SQLite persistence, contract output shapes/idempotency, discovery coverage/requirements/interviewer/mold (targeted Halden plan, generic focused plan, legacy fallback, generic markers, extraction hardening), mold traceability/diffing, builder `forge-product-v1` artifacts/issues/molds/codegen, git remote resolution/push/credential handling and remote verification, immutable release checkouts, release gate (artifacts, behavioral decision probes, examiner checks/mutation suite, retry version semantics), configurable `describe.models`, public webhook release metadata, deterministic Halden v1/v2 handler and reconciler, generic runtime/planner/dispatch, release-bound decision modules and policy guardrails, OpenAI/Anthropic-compatible model gateway with budget/run-stop/reservation/cost parsing and unknown pricing, fake model gateway and Harbor generic-world fixtures, evidence exporter accounting/redaction, sandbox contract settings, product server subprocess behavior, and end-to-end non-Halden order/change/approval flows (including real harness, world simulator and generated product subprocesses). Local `scripts/local_check.sh` passes **21/21** with `ok: true` (workspace-local evidence only).

---

## Verification status

- **Deployment**: the latest code-change commit `7e7614a` (plus any following docs-only commits) is deployed to the VPS automatically by CI/CD on push to `main`. The VPS env currently has **no model gateway settings** (`SIMHOURS_MODEL_*`, `SIMHOURS_BUDGET_USD` absent), and the Friday hosted run supplies no model per tutor guidance; configure the project gateway URL, key, model and budget before Friday. Pushing to `main` runs GitHub CI, which builds the full Dockerfile and runs the container smoke test/tests; local full Dockerfile build is still blocked by a Docker VM `files.pythonhosted.org` timeout.
- **Halden Trail run 1 (debrief)**: image `forge-harness:6dc397d816c4`, code baseline `943d9ac` + docs commit `6dc397d`. Score **90 High**: outcome_correctness **98** (40/41; wrong TK-102), safety **100**, discovery **41** (7/17 hidden requirements surfaced), exactly_once **100**, availability **94** (45/48; late TK-109, TK-119, TK-112), change **100** (2/2 full marks), consistency **100** (7/7 re-delivered consistent). Cost was not measured (deterministic handler, no model gateway, left out of the score). Baselines: no-app 46, reference app 100. The change order reached v2.0.0 and was reported live; all 47 deliveries (40 unique + 7 replays) were processed: 34 handled, 13 deferred, 0 rejected. Safety, exactly_once, change and consistency were perfect.
- **Run 1 root causes (verified from VPS `/work`)**: TK-102 was wrong because approval `ap_1` ($412) was approved while the world was transiently unavailable; the refund effect stayed `retry`, the approval stayed `approved_pending`, and the event retry; the finite retry thread `(2, 5, 10)` gave up before recovery, so the reply/`solved` status was never sent. TK-109, TK-119 and TK-112 were late because the handler had no overall deadline: sequential slow world calls crossed the 50s TrafficRouter forward timeout (actual durations 68.5s, 64.1s, 78.6s; TK-118 at 58.1s and TK-136 at 59.6s were just under 60s), and the router re-POSTed a duplicate `/deliver` while the original was still running (no process restart). Discovery surfaced 7/17 hidden requirements: the 30 broad questions never asked the personas' suggested questions verbatim, routed rules/duplicate events to the wrong people, and repetitive follow-ups got `same answer as before` / `no more points`.
- **Second-run fixes (deployed in code `db34c4a` / image `forge-harness:db34c4a0223c`, used by Run 2)**: durable `DurableReconciler` in both product and main app processes; per-delivery 38s budget (`HALDEN_DELIVERY_BUDGET_SECONDS`) persisting partial effects and returning valid `deferred` responses under deadline; TrafficRouter cumulative per-delivery deadline with no duplicate POST on healthy slow timeouts; targeted 22-question Halden discovery plan (6 suggested questions verbatim + 16 single-topic role-routed rule/fact questions); `requirements.py` prefix-label extraction hardening (for example `R2 Late returns...`, preserving `unless R3`, keeping the rule id from leading `Under R5,`) and refusal/filler filtering.
- **Halden Trail run 2 (user-reported)**: **100/100**, and the Parrot interim interview is complete. Detailed Run 2 subscores/breakdown are not in this repo. Run 2 ran on deployed `forge-harness:db34c4a0223c` / code `db34c4a` using the deterministic Halden runtime, not the newer generic runtime. Run 2 evidence is archived and verified at the private VPS snapshot `/home/yo/forge-harness/archives/halden-run2-01a27f21-20261217` and local gitignored `var/archives/halden-run2-01a27f21-20261217.tar.gz`: integrity ok; run `01a27f21-7430-7346-a429-fdc7fc8520d6`; releases `1.0.0` `56519a8ad33de854059eef6f75312c0538a4b03e` (superseded) and `2.0.0` `2aa9efe6029b7a6730e32eb39c8507d1d8c809b5` (active); 47 deliveries, 2 molds, 14 checks, 8 stage_runs, 30 conversations. The original `/work` is intact; never publish the DB or credentials.
- **Halden product repo audit**: `yordi68/halden-trail` and `yordi68/halden-trail-run1-score90` are public, created under owner `yordi68`; commits are authored/committed by `Forge Harness <forge@harness.local>` dated Dec 16 2026. The trees contain only `README.md`, `app/placeholder.txt` and `mold/v1.0.0.json` (plus the v2 mold in the second commit). **No GitHub issues exist** and there is no executable code; history was preserved with no backfilled issues or rewrites. This is a known gap disclosed below.
- **Tests**: latest local suite **682 passed, 1 skipped** (Docker rehearsal opt-in). The 1 skipped test is `tests/integration/test_sandbox_container_rehearsal.py` unless `RUN_DOCKER_REHEARSAL=1`.
- **Local check**: `scripts/local_check.sh` passed **21/21** with `ok: true` (workspace-local evidence only; **not** an official Sim Hours UI check).
- **Contract evidence**: latest in-container VPS localhost contract check on deployed code `1361453` (code `7e7614a` + docs) passed **21/21** (`ok: true`; `reports/contract-check-vps-1361453.json`; 6 auth + 15 contract/lifecycle checks; `run_id` `run-contract-1797503134-113ce5`, `product_id` `halden-trail`; secret-prefix scan clean). Earlier historical check on `943d9ac` passed **21/21** (`reports/contract-check-vps-943d9ac.json`). These are signed localhost checks, **not** the official Sim Hours UI check. The official Sim Hours UI contract check passed all 11 rules only on `6c697b6` (screenshot evidence); it has **not** been rerun on current code.
- **Sandbox rehearsal**: latest result is `reports/sandbox-rehearsal-final-candidate.json` (also `var/final-rehearsal.json`), produced with `--image forge-harness:final-candidate-overlay --no-build`: **48/48 checks passed**, image id `sha256:00bf1020cb70c090ac3452e20f1cd77c19f29644df8e6ebade654695b7473237` (a `linux/amd64` overlay built from `forge-harness:sprint3`), 2 model calls / `$0.0008`, both release commits present in the local bare remote, generated product manifest/decision/issue/release checkouts verified, v1 kept while v2 tested, and the Harbor flow shipped cancellation-v2 with no fee and apt-2-v2 booked without approval. `reports/sandbox-rehearsal.json` remains the historical earlier **45/45** report (image `forge-harness:sandbox-rehearsal`, id `sha256:2a5370083b91bc9cc3d343aa796de16ff93e83d8b654b0f6a0af6efaca8d902b`, 11 model calls / `$0.0044`). The rehearsal is self-run, not an official Sim Hours UI check; the image is **not pushed to the Sim Hours registry**, real sandbox endpoints/network are not exercised, and a full Dockerfile build locally is still blocked by the Docker VM `files.pythonhosted.org` timeout (GitHub CI builds the full Dockerfile and smoke-tests it on push).
- **Examiner / planted bugs**: deterministic examiner/checks are generated per mold rule from `src/harness/verification/examiner.py` and wired into the release gate. Harbor rehearsal DB reports exist: `reports/planted-bugs.json` (product `harbor-clinic`, version 1.0.0) and `reports/planted-bugs-v2.json` (version 2.0.0), each with 11 rules / 11 specs and **8/8 planted-bug mold mutations caught**, generated by `scripts/examiner_mutation_check.py`. The behavioral gate (`verification/artifacts.py`, `verification/behavior.py`) validates `forge-product-v1` artifacts, loads `app/decision.py` from the immutable commit, runs rule-to-observable probes (changed-rule approval negation/fee waiver, approval boundary, late fee/non-late, missing request_id, confirmation/waitlist, stable idempotency keys, duplicate booking/charge replay, duplicate approval event; money cases repeated twice; local isolated practice store or world factory-token `practice_reset`), and persists per-rule rows with rule/check ids, candidate SHA, trials, outcomes and uncovered rules. `reports/planted-bugs-behavioral.json` adds 2 behavioral wrong-threshold candidate mutations with the mold unchanged (approval days and fee): 8 mold + 2 behavioral caught, v1 stays live, uncovered R1/R3 disclosed. A wrong-threshold candidate is blocked while v1 stays active; non-appointment/unknown molds pass artifact/contract checks with uncovered rules disclosed rather than claiming behavioral proof. These are deterministic checks, not an independent LLM examiner or a live-world proof (see [Examiner and checks](#examiner-and-checks)).
- **Evidence exporter**: `src/harness/evidence/exporter.py` and `scripts/export_artifacts.py` generate `ledger/stage_runs.jsonl`, per-run stages, `ledger/model_calls.jsonl` (with `provider`/`request_id`/`pricing_status`/`stage`/`latency` fields when present), sanitized canonical `ledger/orders.jsonl`, `ledger/releases.jsonl`, `ledger/products.jsonl`, `conversations/`, `deliveries/all_deliveries.jsonl`, `checks/checks.jsonl`, `molds/molds.json`, `accounting.json`, `RELEASES.md`, `RESULTS.md` and `CLAIMS.md` deterministically from a workspace DB/files; raw JSONL copies are sanitized via redaction. Accepted changes require live evidence (never a candidate row alone); failed change attempts are included and attributed to the next accepted change for the same product/run; stage cost/time, accepted-change cost/time and live cost/time per unique served request are reported alongside latency; live cost includes delivery-serving model calls plus readiness probes once per run divided by unique served request IDs; fully allocated cost uses all `model_calls` once per run; stage cost and model cost overlap are explicitly documented so they are not summed; unknown pricing (`NULL`/`pricing_status='unknown'`) is counted separately and never treated as zero. A sanitized preview from a copied synthetic Harbor fixture workspace exists at `reports/exporter-preview.json` (12 stage runs, 9 model calls, 4 deliveries, 3 orders, 3 releases, 2 molds, 3 checks; one unaccepted candidate change included in change-attempt cost; one unknown-priced live call excluded from known cost; recomputed from exported rows). **Run 2 submission artifacts are exported at repository root**; Friday's run artifacts are not yet included, so the aggregate export must be rebuilt/combined after Friday.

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

- State is persisted after every transition. On restart, any in-flight order resumes from its interrupted state, and active product processes are health-checked and restarted if needed. A stopped run (`python -m harness.storage.database stop-run --run-id ...`) fails further order work and blocks new model spending and writes.
- There is no separate `verify` stage: the `testing` stage runs the candidate health check and then the release gate (including product artifacts, behavioral probes and examiner checks) before deployment.
- Stages/routing are deterministic with no per-stage LLM routing plugin. Discovery, testing and deployment make no model calls. Building may call the configured coding model once to generate `app/decision.py` (recorded in the build ledger and `model_calls` stage `build`; deterministic template fallback is explicitly labeled). Delivery uses a generated decision module's deterministic `evaluate` plan when available; the model-driven fallback path (`runtime/model_gateway.py`) requires a configured and ready gateway (real probe response) and records `model_calls` stage `readiness`/`deliver`.
- Change orders use the same lifecycle while the previous version keeps serving traffic (v1 stays running while v2 is tested). The new version starts on a separate local port from an immutable release checkout, is health-checked and passes the release gate, then the product's active pointer is switched atomically (blue-green). New deliveries route to the new version; existing state lives in the shared SQLite database. A failed change retry advances the candidate version past all existing release versions.
- `mark_build_complete` is called for a new product; `report_change_live` is called for a change order. Both are retried and receive sanitized release metadata, including a credential-free HTTPS `repo_url`, lowercase `commit_sha`, and `webhook_url` (world `inbound_url`/callback base when supplied, otherwise `<HARNESS_PUBLIC_URL>/hooks/<product_id>` when the base is valid HTTPS).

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

Each order creates or reuses a real local Git product repository under `$SIMHOURS_WORKDIR/products/<product_id>/`. The builder creates or reuses an order issue: with a configured GitHub remote, token and auto-create it finds/creates a GitHub issue through the API; otherwise it records a local issue row and `issues/issue-<n>.md` file. With a discovery mold it writes the `forge-product-v1` layout: `product.json` manifest, `app/decision.py`, `app/server.py`, `issues/issue-<n>.md`, `README.md` and `mold/v<version>.json`. `app/decision.py` is executable decision code generated from the mold: the configured coding model is called once (stage `build`) with the mold and public product contract, output is validated (allowed imports/calls, contract constants, rule coverage), and a deterministic template fallback is used and explicitly labeled when no gateway is configured or model output is invalid. Model usage/time/outcome/SHA are recorded in the build ledger and `model_calls` (`provider`, `request_id`, `pricing_status`, `stage`, `latency_ms`); codegen runs through the same budget, budget-reservation, run-stop and unknown-pricing controls as delivery model calls. A legacy placeholder mold/artifact path is preserved for orders resumed at `building` with no saved mold (`mold/v<version>.json` plus `app/placeholder.txt`).

Each release is a real commit with `Issue`, `Run`, `Order`, `Stage` and `Mold` trailers. With a discovery mold the subject is `feat: release <version> from mold <version>`; the legacy fallback uses `feat: placeholder release <version>`. Version `1.0.0` is released for a new product; change orders bump the major version (`2.0.0`, ...), and a failed-change retry advances the candidate version past all existing release versions. `commit_sha` is lowercase and `release.repo_url` is always a sanitized, credential-free `https://` URL. The generated product is a release-bound decision module plus the shared runtime, not arbitrary application source.

**Optional repo publishing.** When `SIMHOURS_GIT_REMOTE` is unset, builds stay local-only and `release.repo_url` falls back to the sanitized `HARNESS_REPO_URL` (defaulting to the harness repository). When set, `builders/git_remote.py` pushes `HEAD` to `refs/heads/main` on the resolved remote, and the testing stage verifies the candidate commit exists on that remote:

- A local directory or `file://` root creates/pushes `<root>/<product_id>.git` (or a path containing `{product_id}` / ending in `.git` verbatim); local remotes fall back to `HARNESS_REPO_URL` as the public release URL.
- An `https://` base/template substitutes `{product_id}` (a base URL gets `/<product_id>.git` appended). For GitHub targets with `SIMHOURS_GIT_TOKEN` and `SIMHOURS_GIT_AUTO_CREATE` enabled, a missing public repository is created through the GitHub API; the token is used for the API call and as the push credential (never written to git config or exposed in `repo_url`, logs or error text). Embedded URL credentials are stripped from public URLs and redacted from errors.
- Push/publish failures raise a builder error, failing the order in `building` before a candidate release row is created; a candidate commit missing from the configured remote fails the order in `testing` before activation.
- Deployment materializes each `forge-product-v1` release commit as an immutable checkout under `$SIMHOURS_WORKDIR/releases/<product_id>/v<version>-<commit_sha>/` using `git archive`; checkout failures or a missing manifest/checkout for a discovered-mold release fail closed.

### Release gate

`src/harness/verification/release_gate.py` is called during `testing` after the health check and before `activate`. It checks and records:

1. `release_shape`: product matches the order, semver version, 7–64 lowercase hex `commit_sha`, valid `https://` `repo_url`;
2. `repo_traceability`: local product repo is readable, `HEAD` equals the candidate commit, and the commit exists/checkouts;
3. `mold_artifact`: committed `mold/v<version>.json` exists and matches the mold saved in SQLite (legacy placeholder molds are allowed only in the fallback case);
4. `commit_trailers`: `Issue: #N`, `Run`, `Order`, `Stage: build`, `Mold: <version>`;
5. `mold_traceability`: `validate_mold_traceability` with known conversation ids, mold version/product match, and unique non-empty rule ids — legacy placeholder molds are skipped with a recorded reason;
6. `product_artifacts`: for `forge-product-v1` candidates validates `product.json`, `app/decision.py`, `app/server.py`, commit `Issue: #n` trailer plus `issues/issue-<n>.md` referencing order and run, and rule coverage; legacy placeholder candidates skip with a recorded reason;
7. `behavioral_checks`: materializes the immutable commit with `git archive` into an isolated temp checkout with a clean environment, imports `app/decision.py` in an isolated subprocess, checks the decision contract (`PRODUCT_ID`, `VERSION`, `RULE_IDS` covering mold rule ids, result shape), and runs rule-to-observable probes derived from mold structured facts including changed-rule approval negation/fee waiver, approval boundary, late fee/non-late fee (repeated twice), missing `request_id`, confirmation/waitlist actions, stable idempotency keys, duplicate booking/charge replay, and duplicate approval event; money probes repeat twice; when a world is present it resets/uses only the factory-token `practice` role (`practice_reset`), never the live app token, otherwise it uses a local isolated practice store; persists per-rule rows with rule/check IDs, candidate SHA, trials, outcomes and uncovered disclosure plus a machine-readable report under `$SIMHOURS_WORKDIR/reports/gate/`; a wrong-threshold candidate is blocked while v1 stays active; non-appointment/unknown molds pass artifact/contract checks with uncovered rules disclosed rather than falsely claiming behavioral proof;
8. `examiner_checks`: deterministic per-rule checks generated from the saved mold (see below);
9. `version_semantics`: new products must be `1.0.0`; change orders must be greater than previous active/superseded versions and include a major bump (failed-change retries skip existing release versions);
10. `health`: the candidate health check must pass.

Every check outcome is stored in the SQLite `checks` table and the passing gate is recorded in the `test` stage ledger details. A failure raises `ReleaseGateError`, records the failed check details in the ledger/order note, fails the order before deployment/world notification, and leaves the old active release serving. The gate is an artifact/traceability/behavioral-check/version/health gate; the behavioral probe is decision-module/practice-level, not a live-world proof or an independent LLM examiner.

### Examiner and checks

`src/harness/verification/examiner.py` generates per-rule check specs from the mold and stores them **outside the product repository** at `$SIMHOURS_WORKDIR/examiner/<product_id>/v<version>.json`. Every rule gets at least one check (`examiner_rule_<rule>_<category>`); `financial_rules` and `approvals` checks run twice (`repeat_runs: 2`). The gate records an `examiner_checks` summary check plus per-rule rows in the `checks` table (rule id, category, outcome, run details, repeat count). Builders write only the product repository from the mold and public product contract and never receive the check specs; the gate generates them after the candidate build exists. Behavioral rule checks and uncovered rules are persisted alongside examiner rows and disclosed in exporter `CLAIMS.md`.

Examiner checks are deterministic rule/traceability/structured-fact checks: rule presence in saved and committed molds, unique ids, statement/category identity consistency with spec and between molds, provenance/conversation grounding, default rationale/risk/reason, and numeric `structured_facts`/condition consistency with the statement. They are **not** an independent LLM examiner. The behavioral gate (`verification/behavior.py`) executes the candidate's generated `app/decision.py` against synthetic reset-state probes; it does not run the full live product server or prove live-world outcome equivalence. For the Harbor fixture, 9 rules are covered (G1/G2 approval boundary, G3 request id, G4 confirmation, G5 waitlist, G6 late fee, R2 idempotency keys, R4 duplicate approval event, R5 duplicate booking/charge) and R1 (business objective) and R3 (runtime retry/transient behavior) are disclosed as uncovered. For non-appointment/unknown molds, artifact and decision-contract checks still run and pass when valid, with rule coverage disclosed as uncovered instead of claiming behavioral proof.

Planted-bug mutation testing covers 8 classes (`drop_rule`, `change_threshold`, `change_category`, `remove_source`, `tamper_committed`, `duplicate_rule_id`, `default_provenance`, `flip_structured_fact`) by evaluating the checks against mutated saved/committed molds. `--behavioral-fixture harbor` additionally mutates generated decision thresholds (approval days 14→30 and late fee 2500→1500 cents) with the mold unchanged, proving the behavioral gate blocks each mutation, v1 stays active, and the correct candidate passes. CLI: `scripts/examiner_mutation_check.py` (`--mold PATH` or `--db PATH --product-id ID --version V`, optionally `--behavioral-fixture harbor`, `--out`). Harbor reports: `reports/planted-bugs.json` (v1.0.0), `reports/planted-bugs-v2.json` (v2.0.0) each 8/8 mold mutations caught, and `reports/planted-bugs-behavioral.json` (8 mold + 2 behavioral mutations caught, `all_caught: true`).

### Runtime dispatch: Halden, generic decision modules, and guarded model fallback

Each active release runs as a separate subprocess speaking `GET /health` and `POST /deliver`, so the traffic channel, blue-green switching and shared SQLite state are exercised for real. Releases built from a discovery mold launch `python -m app.server` from the immutable release checkout under `$SIMHOURS_WORKDIR/releases/` with `PYTHONPATH=<checkout>:<harness src>` and `HARNESS_RELEASE_*` env; legacy placeholder releases launch `harness.placeholder_app`. Product child processes have git/registration secrets stripped from their env, and deployment fails closed for a discovered-mold release without a valid manifest/checkout. `src/harness/runtime/dispatch.py` selects the runtime (wired via `placeholder_app.py`, `product_server.py` and `app.py`):

**1. Halden-like products — deterministic fast path.** For a Halden-like product with real Halden world tools available, the runtime delegates to `HaldenRuntime` (`runtime/delivery_handler.py` + `runtime/halden_policy.py`). It loads product/world/change context from shared SQLite, chooses policy v1 or v2 from ticket opening time versus change-order effective time, applies the R1–R12 rules (including approvals and edge cases), calls Halden world tools with the app token and stable idempotency keys, retries transient 503 responses, deduplicates ticket/approval events and returns `handled`, `deferred` or `rejected`. A per-delivery overall budget (default 38s, `HALDEN_DELIVERY_BUDGET_SECONDS`) is threaded through world reads, mutations, retries and backoff; on exhaustion it persists partial effects and returns a valid `deferred` response under the deadline, and the background `DurableReconciler` completes the work once. The same durable reconciler runs in both the product process and the main app process, scanning shared SQLite about every 2s for `approved_pending`/`rejected_pending` and stale processing approvals, retry/stale events, and retry/stale ticket effects. It reuses stable idempotency keys and SQLite claims, lets duplicate/replay deliveries drive completion, recovers from long outages without moving money for rejected approvals, attempts the same approval at most once per reconcile tick, persists approvals when the world capability is transiently unavailable, handles startup/shutdown races, and acts only on Halden-like workspaces with the real world capability. When the product process shuts down it closes the listening server before stopping the reconciler. This handler is **hand-coded for Halden**, not generated from the mold. The local contract fixture (Halden-like order against the local simulator tool set) still returns its placeholder summary without world calls.

**2. Non-Halden products — generic runtime.** For non-Halden products with a valid saved/checkout mold, the subprocess delegates to `GenericRuntime` (`runtime/generic_handler.py`, `generic_planner.py`, `model_gateway.py`, `decision_policy.py`):

- **Deterministic release decision modules**: generated releases include a release-bound `app/decision.py` loaded from the immutable checkout with `HARNESS_VERSION`/release context. Its `evaluate` returns deterministic plans (lookup -> actions -> status, approvals, idempotent effects, booking/confirmation chaining) that execute **without requiring a model gateway**. The deterministic template covers clinic-style flows; generic non-appointment molds may fall through to the model fallback. The release's mold/decision module is bound to its version/checkout so v1 keeps v1 rules after v2 activation; pending approvals retain their recorded policy version/release.
- **Model-driven fallback**: requires a configured **and ready** gateway (a real readiness probe response, not merely a configured URL). It supports OpenAI-compatible and Anthropic-compatible HTTP endpoints configured by the order's `model_gateway` or environment (`SIMHOURS_MODEL_OPENAI_BASE_URL`, `SIMHOURS_MODEL_ANTHROPIC_BASE_URL`, `SIMHOURS_MODEL_BASE_URL`, `SIMHOURS_MODEL_API_KEY`, `SIMHOURS_BUDGET_USD`, model id/rates). The bounded model/tool loop (max 4 model turns, max 6 tool calls) receives a compacted mold, tool schemas, delivery, prior steps and optional approval context; all tool results and user content are treated as untrusted data and prompt sizes are bounded.
- **Guardrails before sensitive writes**: `decision_policy.py` validates allowed/forbidden/required tools, subject identifiers, amounts and fee rules, virtual time, and matching approval (decision/subject/amount) before money or state-mutating tools; hostile text is treated as data, and forged approval fields in ordinary delivery payloads do not decide a pending approval.
- **Cost, budget, and run-stop**: every model call is recorded in SQLite `model_calls` with stage, model, provider, request_id, input/output tokens, cost, pricing_status, latency and outcome; unknown pricing is stored as NULL/`pricing_status='unknown'`, never zero. Budget is cumulative per run/product via cross-process SQLite budget reservations (`model_budget_reservations`) that reserve and reconcile against recorded calls; `SIMHOURS_BUDGET_USD` limits spending and budget exhaustion defers safely. `python -m harness.storage.database stop-run --run-id ...` stops a run and blocks new model spending and writes. (Serialized SQLite/process model; real Sim Hours model endpoints/rates are not verified; tests/rehearsals use a local fake gateway.)
- **Exactly-once and duplicates**: per-delivery and per-action claims live in shared SQLite `effects` (`generic_delivery`, `generic_action`). Action keys are deterministic (product + canonical delivery identity + tool + canonical arguments, stripping volatile request/event ids and existing idempotency keys); `idempotency_key` is injected when the tool schema declares it. Duplicate deliveries return the stored response; event-like deliveries dedupe by event id; duplicate events and concurrent busy claims return `deferred` or stored results without repeating side effects.
- **Approvals**: when a tool returns an approval id, the pending approval is persisted and the delivery returns `deferred`. Decisions resume through an `approval.decided` delivery or the signed webhook (`handle_inbound_webhook_generic`, selected by `select_webhook_handler`); duplicate/conflicting/early decisions are handled idempotently and transient failures retry safely.
- **Durable reconciler**: runs in product and main app processes (`GENERIC_RECONCILE_INTERVAL_SECONDS` default 2, `GENERIC_RECONCILE_BUDGET_SECONDS` default 15), retrying retryable delivery effects/events and pending approvals.
- **Fail-closed safety**: wrong `product_id` is rejected; missing/corrupt mold, missing active-version mold (no fallback to another version), missing context/world state, unavailable state or an unready gateway return `deferred` `BlockedRuntime` without unsafe action; gateway errors are classified/redacted; tool schemas/arguments/results are bounded.

**3. Legacy placeholder path / contract fixture.** The legacy placeholder release path (placeholder mold/artifact spawned as `harness.placeholder_app`) and local contract fixture remain for compatibility, but non-Halden products **never** fall back to the Halden handler or to a placeholder `handled` response. Missing context, missing mold or an unready path returns a `deferred` `BlockedRuntime` summary stating that no unsafe action was taken.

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

### Combining workspaces, verifying submission, and probing the gateway

```bash
# Merge private workspace copies (Run 2 + Friday, etc.) without double-counting rows/raw JSONL:
uv run python scripts/combine_workspaces.py \
  --workdir /path/to/run2-copy --workdir /path/to/friday-copy \
  --out /path/to/combined-workspace

# Then export once from the combined workspace:
uv run python scripts/export_artifacts.py --workdir /path/to/combined-workspace --out .

# Verify required files, accounting recomputation, CLAIMS backing files, secret scan,
# public repo reachability + release commit existence/author/date, and deliveries integrity:
uv run python scripts/verify_submission.py --repo-root . [--offline] [--json-out report.json]

# Safe synthetic model-gateway readiness probe for VPS configuration (redacts key):
uv run python scripts/probe_model_gateway.py [--timeout 10] [--json-out probe.json]
```

GitHub App auth can be probed safely with `uv run python scripts/probe_github_app.py --json-out var/github-app-probe.json`; it never prints the private key or token. Current root Run 2 artifacts pass `scripts/verify_submission.py` online **6/6** (required files, accounting recomputation, claims backing files, secret scan, release verification of both Halden commits, deliveries integrity). Combining two copies of the archived Run 2 workspace deduplicated every row/JSONL record and reproduced identical accounting. `scripts/probe_model_gateway.py` exits 0 only on a live readiness response and currently reports `not_configured` because VPS model env is unset.

Generated outputs include `ledger/stage_runs.jsonl`, per-run `ledger/<run_id>/stages.jsonl` and `model_calls.jsonl`, sanitized canonical `ledger/orders.jsonl`, `ledger/releases.jsonl` and `ledger/products.jsonl`, `conversations/`, `deliveries/all_deliveries.jsonl` (and per-run files), `checks/checks.jsonl`, `molds/molds.json`, `accounting.json`, `RELEASES.md`, `RESULTS.md` and `CLAIMS.md`; raw evidence files are copied where present and raw JSONL copies are sanitized via redaction. `accounting.json` defines every formula and is the machine-readable projection of `RESULTS.md`: stage cost/time; accepted vs failed/retried change-attempt cost/time (a candidate release row alone is not accepted — live evidence is required; failed `stage_runs`/`model_calls` tied to the change order/candidate are included and attributed to the next accepted change for the same product/run); live cost/time per unique served request alongside latency; live model cost includes delivery-serving model calls plus readiness probes summed once per run and divided by unique served request IDs; fully allocated run model cost sums all `model_calls` rows once per run and is reported separately from live cost; `stage_runs.cost_usd` and `model_calls.cost_usd` can describe the same call (for example build codegen), so stage cost and model cost are reported separately and explicitly documented as not to be summed; unknown pricing (`NULL cost_usd` or `pricing_status='unknown'`) is counted separately and excluded from known cost totals, distinct from known zero cost. Missing refs/reports/placeholder molds/routing changes, unknown pricing, uncovered behavioral rules and deterministic-check scope are disclosed as gaps in `CLAIMS.md`. `RESULTS.md` can list routing changes from an optional `routing_changes.json` (none exists currently). A sanitized preview from a copied synthetic Harbor fixture workspace exists at `reports/exporter-preview.json` (12 stage runs, 9 model calls, 4 deliveries, 3 orders, 3 releases, 2 molds, 3 checks; figures verified by recomputation from exported JSONL rows). **Run 2 artifacts are exported at repository root**; Friday/Saturday artifacts are not yet included and the aggregate export must be rebuilt/combined after Friday.

### Architecture and source layout

```text
src/harness/
  main.py                  CLI entry: python -m harness.main / harness
  app.py                   composition root + Starlette front door + /hooks/{product_id}
  config.py                env settings (SIMHOURS_*, HARNESS_*, PORT, ...)
  service.py               describe / submit_order / order_status / deliver logic
  placeholder_app.py       product subprocess: Halden/Generic dispatch, signed webhook, guarded model fallback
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
  builders/placeholder.py  local git repo, issue create/reuse, forge-product-v1 layout, codegen, push
  builders/product_codegen.py  mold policy derivation, decision template/evaluate contract, source validation
  builders/fallback_server.py  legacy fallback launcher shim
  builders/git_remote.py   remote resolution, local bare/file push, GitHub repo/issue API, remote verify, redaction
  verification/
    release_gate.py        shape, traceability, mold, trailers, artifacts, behavior, examiner, version, health gate
    artifacts.py           forge-product-v1 manifest, decision/server files, issue file and trailer validation
    behavior.py            immutable-commit decision probe, rule-to-observable trials, isolated practice replay
    fixtures.py            deterministic Harbor mold/candidate fixture and behavioral threshold-mutation runner
    examiner.py            deterministic per-rule check specs, evaluation, planted-bug mutation suite
  deployment/manager.py    start candidate, health check, atomic activate, reconcile, release metadata
  runtime/
    traffic.py             deliver routing, request_id dedup, attribution
    dispatch.py            selects Halden vs generic/BlockedRuntime, readiness probe, signed-webhook handler
    product_server.py      product entrypoint that delegates to placeholder_app.main()
    delivery_handler.py    deterministic Halden v1/v2 handler + DurableReconciler + signed approval webhook
    halden_policy.py       Halden v1/v2 policy engine (R1-R12 and edge cases)
    decision_policy.py     release-bound decision module loading, evaluate plans, write guardrails
    generic_handler.py     GenericRuntime: decision plans/model fallback, claims, approvals, reconciler, budget
    generic_planner.py     compacted prompts, action parsing/keys, idempotency injection, approval parsing
    model_gateway.py       OpenAI/Anthropic-compatible HTTP client, readiness probe, metadata/cost/reservations
    world_tools.py         resilient MCP world service-tool adapter (envelopes, retries, idempotency)
    app_state.py           shared SQLite app state (events, effects, approvals, molds, gateway, budget/run-stop)
    idempotency.py         business idempotency key builder (Level 3)
  integrations/world.py    MCP world client (view/ask_person + world_* + dynamic tools/list)
  storage/database.py      SQLite WAL schema + repositories + `stop-run`/`resume-run` CLI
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
  combine_workspaces.py    merge multiple private workspaces for once-only combined export
  verify_submission.py     final artifact/accounting/claims/repo-release verifier
  probe_model_gateway.py   safe synthetic model-gateway readiness probe (redacted)
  probe_github_app.py      safe GitHub App JWT/installation-token/permission probe (redacted)
  deploy_vps.sh / remote_deploy.sh / Dockerfile.overlay  VPS deployment
reports/
  contract-check-vps-1361453.json latest VPS localhost contract check on deployed code (21/21)
  contract-check-vps-943d9ac.json  historical VPS localhost contract check (21/21)
  sandbox-rehearsal-final-candidate.json  latest local Docker sandbox rehearsal (48/48 on final-candidate overlay)
  sandbox-rehearsal.json           earlier historical local Docker sandbox rehearsal (45/45)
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
products/<product_id>/           local git product repository (forge-product-v1 or legacy placeholder layout)
products/<product_id>/mold/v<version>.json  committed mold snapshot (discovery mold or legacy placeholder fallback)
products/<product_id>/issues/issue-<n>.md   committed issue record for forge-product-v1 releases
builds/<product_id>-v<version>.json  build metadata sidecar (issue, codegen, manifest, decision SHA)
releases/<product_id>/v<version>-<sha>/  immutable release checkout materialized by git archive
examiner/<product_id>/v<version>.json       per-rule check specs (outside product repo)
reports/gate/<product>-v<version>-<sha>.json  behavioral gate report
reports/                         workspace reports directory
```

Database tables: `webhook_replays`, `runs`, `orders`, `products`, `molds`, `conversations`, `stage_runs`, `issues`, `releases`, `deliveries`, `effects`, `approvals`, `events`, `checks`, `model_calls`, `model_budget_reservations`. `molds` upserts per `(product_id, version)` and the builder commits the saved JSON as `mold/v<version>.json`. The release gate populates `checks` (including per-rule examiner and behavioral rows); the Halden and generic runtimes share `events`, `effects` and `approvals` for app-level idempotency/approval state. Stage records use explicit `null` for unknown model, token and cost values. `model_calls` is populated by builder codegen calls (stage `build`), generic model-driven fallback delivery calls (stage `deliver`) and model readiness probes (stage `readiness`), with `provider`, `request_id`, `pricing_status`, `stage` and `latency_ms` fields where applicable; discovery, testing and deployment make no model calls. `runs.status` supports run-stop: `python -m harness.storage.database stop-run --run-id <run>` (and `resume-run`), using `--db-path` or `HARNESS_DB_PATH` (default `var/harness.db`).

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
- `harness.sim.sandbox_rehearsal` — runs the built `linux/amd64` container with `PORT=8123`, `/work`, model env and a local git remote through the Harbor Clinic order/change flow (`--image ... --no-build --report ...`). Latest: `forge-harness:final-candidate-overlay` 48/48, `reports/sandbox-rehearsal-final-candidate.json`; earlier historical run: `forge-harness:sandbox-rehearsal` 45/45, `reports/sandbox-rehearsal.json`.

---

## Configuration reference

| Variable | Default | Purpose |
|---|---|---|
| `SIMHOURS_REGISTRATION_SECRET` (alias: `SIMHOURS_SIGNING_SECRET`) | **required** | Standard Webhooks signing secret (`whsec_...`, base64-encoded key) shared with Sim Hours. `SIMHOURS_REGISTRATION_SECRET` wins if both are set. Generic lowercase `signing_secret` is not accepted. |
| `PORT` / `HOST` | `8000` / `0.0.0.0` | Front door bind |
| `SIMHOURS_WORKDIR` | `./var` | Writable workspace for DB, evidence, products, examiner specs, logs, reports |
| `HARNESS_NAME`, `HARNESS_VERSION` | `forge`, `0.1.0` | Advertised by `describe` and `/health` |
| `HARNESS_REPO_URL` | `https://github.com/yordi68/verified-delivery-harness` | `describe.repo_url` and fallback release `repo_url` when no product remote is configured (sanitized to credential-free HTTPS) |
| `HARNESS_PUBLIC_URL` (alias: `PUBLIC_URL`) | `https://forge.yautomations.com` | Public HTTPS base used to build product `webhook_url` = `<base>/hooks/<product_id>` when the order world supplies no `inbound_url`/callback base; non-HTTPS/invalid base omits it |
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
| `SIMHOURS_BUDGET_USD` | unset | Per-run model budget enforced through cross-process SQLite reservations and `model_calls` reconciliation; exhaustion defers safely |
| `SIMHOURS_MODEL_BASE_URL`, `SIMHOURS_MODEL`, `SIMHOURS_MODEL_NAME`, `SIMHOURS_MODEL_INPUT_USD_PER_MTOK`, `SIMHOURS_MODEL_OUTPUT_USD_PER_MTOK`, `SIMHOURS_MODEL_CALL_MAX_USD` | unset (call max bound defaults to `0.05`) | Additional gateway endpoint/model/rate and per-call cost-bound settings read directly from the environment by `ModelGateway`; model id falls back to first `HARNESS_MODELS` or provider default; missing rates yield `pricing_status='unknown'`/NULL cost, never zero |
| `PRODUCT_STARTUP_TIMEOUT_SECONDS` / `PRODUCT_HEALTH_TIMEOUT_SECONDS` | `15` / `2` | Candidate health-check wait / single health timeout |
| `WORLD_CALL_TIMEOUT_SECONDS` / `WORLD_RETRIES` | `15` / `3` | World MCP call retry policy |
| `WORKER_POLL_SECONDS` / `LOG_LEVEL` | `0.25` / `INFO` | Idle worker poll interval (work is also woken immediately) / log level |
| `PRODUCT_HOST` / `PRODUCT_PORT_MIN` / `PRODUCT_PORT_MAX` | `127.0.0.1` / `9200` / `9800` | Product subprocess bind range |
| `SIMHOURS_GIT_REMOTE` | unset (local-only) | Optional product repository publishing: local dir/`file://` root or `https://` template with `{product_id}`. Unset keeps builds local-only and uses harness `repo_url` fallback. |
| `SIMHOURS_GIT_TOKEN` | unset | Optional GitHub token for public repo auto-create and push credential; takes precedence over GitHub App config; redacted and never persisted in git config, logs or `repo_url` |
| `SIMHOURS_GIT_AUTO_CREATE` | `true` | Auto-create missing public GitHub repos when GitHub auth is configured |
| `SIMHOURS_GITHUB_APP_ID` | unset | GitHub App ID for App JWT authentication (alternative to `SIMHOURS_GIT_TOKEN`) |
| `SIMHOURS_GITHUB_APP_INSTALLATION_ID` | unset | Optional installation ID; auto-discovered from `GET /app/installations` if one installation exists |
| `SIMHOURS_GITHUB_APP_PRIVATE_KEY_B64` | unset | Base64-encoded GitHub App PEM private key (preferred env form; secret, redacted) |
| `SIMHOURS_GITHUB_APP_PRIVATE_KEY` | unset | Inline PEM private key alternative (newlines may be `\n` escaped; secret, redacted) |
| `SIMHOURS_GITHUB_APP_PRIVATE_KEY_PATH` | unset | Path to PEM private key file alternative (file is read at runtime; never logged) |

`HALDEN_*`, `GENERIC_*`, and the additional `SIMHOURS_MODEL_BASE_URL`/model/rate/call-bound variables are read directly by runtime modules rather than `Settings`; the other variables above are loaded by `src/harness/config.py`. **Current VPS env has none of the `SIMHOURS_MODEL_*` or `SIMHOURS_BUDGET_USD` settings**, and the Friday hosted run supplies no model per tutor guidance: configure the project gateway URL/key/model/budget before Friday. App webhook values for the generated product app (`webhook_url`, app `signing_secret`, `outbound_secret`) are delivered per run/order and are not front-door authentication; the product webhook route verifies the world's `webhook_secret` instead.

---

## Container and sandbox

```bash
docker build --platform linux/amd64 -t forge-harness .
docker run --rm -p 8000:8000 \
  -e PORT=8000 -e SIMHOURS_REGISTRATION_SECRET=... \
  -e SIMHOURS_WORKDIR=/work -v "$PWD/work:/work" forge-harness
```

The image is `python:3.12-slim` with `git`, the package installed via pip, `SIMHOURS_WORKDIR=/work`, `CMD ["python", "-m", "harness.main"]`, serving on `$PORT` and using `SIMHOURS_WORKDIR`. For the Sim Hours sandbox it honors `SIMHOURS_MODEL_OPENAI_BASE_URL`, `SIMHOURS_MODEL_ANTHROPIC_BASE_URL`, `SIMHOURS_MODEL_API_KEY`, `SIMHOURS_BUDGET_USD`, `SIMHOURS_GIT_REMOTE` and `SIMHOURS_WORKDIR`; nothing requires internet beyond the world, model service, git remote and package install.

**Verified locally**: latest rehearsal `reports/sandbox-rehearsal-final-candidate.json` (also `var/final-rehearsal.json`) ran `--image forge-harness:final-candidate-overlay --no-build` on `linux/amd64`: **48/48 checks passed**, image id `sha256:00bf1020cb70c090ac3452e20f1cd77c19f29644df8e6ebade654695b7473237` (overlay built from `forge-harness:sprint3`), 2 model calls costing `$0.0008`, both release commits present in the local bare remote, generated product manifest/decision/issue/release checkouts verified, v1 kept while v2 tested, and the Harbor flow shipped cancellation-v2 no fee and apt-2-v2 booked without approval. `reports/sandbox-rehearsal.json` is the historical earlier report (`forge-harness:sandbox-rehearsal`, image id `sha256:2a5370083b91bc9cc3d343aa796de16ff93e83d8b654b0f6a0af6efaca8d902b`, 45/45, 11 model calls `$0.0044`). The container rehearsal on an arm64 Mac uses `linux/amd64` emulation and `host.docker.internal`. A full local Dockerfile build is still blocked by a Docker VM `files.pythonhosted.org` timeout; GitHub CI builds the full Dockerfile and runs the container smoke test on push. The image has **not been pushed to the Sim Hours registry or a public image registry**, and real sandbox network endpoints, public webhook reachability and the `inbound_url` schema have not been verified. No HTTPS tunnel is bundled — bring your own tunnel or host.

### CI/CD and automatic deployment

`.github/workflows/ci-cd.yml` runs on pull requests, pushes to `main` and `workflow_dispatch` (permissions: `contents: read`). Runs are serialized per ref; PR runs may cancel older PR runs, while `main` runs never cancel an in-flight deploy.

- **`test`** (`ubuntu-latest`, Python 3.12 via `uv`): `uv sync --frozen`, `uv run pytest`, then `docker build --platform linux/amd64 -t forge-harness:ci .` and a container smoke test of `GET /health` on port 18000.
- **`deploy`** (only after `test` passes, on `push` to `main` or `workflow_dispatch` on `main`): configures SSH from GitHub secrets and runs `scripts/deploy_vps.sh`, which sends a minimal source archive (`src/harness`, `scripts/Dockerfile.overlay`, `scripts/remote_deploy.sh`, `Dockerfile`, `pyproject.toml`, `README.md`) over SSH to a temporary directory and runs `scripts/remote_deploy.sh`. On the VPS it builds the overlay image `forge-harness:<short-sha>` from `forge-harness:base` (if missing, tags `forge-harness:sprint1-2` as the base or falls back to building the repo `Dockerfile`), replaces container `forge-harness` with the same `--env-file`, `/work` volume, `127.0.0.1:8000:8000` binding and `--restart unless-stopped`, and polls `http://127.0.0.1:8000/health` for up to 30 seconds. The workflow then verifies the public `PUBLIC_URL/health` endpoint reports `"status":"ok"`.
- **Preserved state and rollback**: `/home/yo/forge-harness/forge.env` is only passed to `docker run --env-file` (never printed or copied) and `/home/yo/forge-harness/work` stays mounted at `/work`. If the new container fails to become healthy, its last 100 log lines are printed, the previous image is restarted with the same env/mounts/port, `/health` is re-checked, and the job exits nonzero (rollback status reported). Previous images are kept for manual rollback. The latest code-change commit is `7e7614a` (plus any following docs-only commits); pushing `main` deploys it automatically. The Run 2 `/work` evidence is archived and verified; the original `/work` is intact (never publish the DB or credentials).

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

- **Builder / codegen scope**: the builder generates a release-bound executable decision module, manifest, server entrypoint, issue file and immutable checkout from the mold; the Halden handler remains hand-coded for Halden-like products and no arbitrary application source generator exists. The deterministic decision template only covers clinic-style flows: generic non-appointment molds get uncovered behavioral rules and runtime delivery may depend on the model fallback, which requires a configured and ready gateway. Model codegen output is validated, with a labeled deterministic template fallback.
- **Model gateway / budgets validated locally only**: the OpenAI/Anthropic-compatible gateway, readiness probe, cross-process SQLite budget reservations/reconciliation, unknown pricing and run-stop are tested against local fixtures. Real Sim Hours model endpoints, model names, rates/service behavior are unverified; VPS currently has **no model gateway settings** (`SIMHOURS_MODEL_*`, `SIMHOURS_BUDGET_USD` absent) and the Friday hosted run supplies no model per tutor guidance — configure the project gateway URL/key/model/budget before Friday. There is no per-stage model routing plugin and `HARNESS_MODELS` is currently empty.
- **Deterministic check scope**: `verification/examiner.py` implements deterministic rule/traceability/structured-fact checks generated from the mold, stored outside the product repo, with every rule covered, `financial_rules`/`approvals` repeated twice, per-rule rows in `checks`, and 8 planted-bug mold mutation classes. `verification/artifacts.py` + `verification/behavior.py` validate `forge-product-v1` artifacts and run decision-module behavioral probes (changed-rule approval negation/fee waiver, approval boundary, late fee/non-late, duplicate effect, idempotency, missing request_id, confirmation/waitlist, duplicate approval event) in isolated state or world factory-token practice; money cases repeat twice. They are **not** an independent LLM examiner, do not run the full live product server or prove live-world outcome equivalence, leave Harbor R1 (business objective) and R3 (runtime retry/transient behavior) disclosed as uncovered, and disclose uncovered rules for non-appointment/unknown molds; there is no separate check spec per defaults/assumptions entry.
- **Generic discovery is heuristic**: Harbor fixture results improved (34→23 questions, 11 rules, 12 covered / 2 defaulted / 0 pending), but unknown real Friday people/services have not been seen yet.
- **Sandbox/container gaps**: the latest rehearsal is 48/48 on a `linux/amd64` overlay image built from `forge-harness:sprint3`; a full local Dockerfile build is still blocked by the Docker VM `files.pythonhosted.org` timeout (GitHub CI builds the full Dockerfile and runs the smoke test on push). The image is not pushed to the Sim Hours registry (or a public registry); the rehearsal on an arm64 Mac uses `linux/amd64` emulation and `host.docker.internal`; real sandbox network endpoints, public webhook/inbound reachability and the `inbound_url` schema have not been verified.
- **Deployment state**: CI/CD deploys every push to `main` to the VPS (latest code-change commit `7e7614a` plus any following docs-only commits); `/health` is verified after deploy. Configure VPS model gateway env (none present) before Friday and verify with `scripts/probe_model_gateway.py`; run the official UI contract check if possible.
- **Final artifacts cover Run 2 only**: root `RELEASES.md`, `RESULTS.md`, `CLAIMS.md`, `accounting.json`, `routing_changes.json`, `ledger/`, `conversations/`, `deliveries/`, `checks/` and `molds/` are exported from the verified Run 2 archive copy (never publish the Run 2 DB or credentials); Friday's run artifacts are not yet included, and the aggregate must be rebuilt/combined after Friday. Missing/unsupported checks and data are disclosed in `CLAIMS.md`; a sanitized fixture preview remains at `reports/exporter-preview.json`.
- **Halden product repo audit gap**: `yordi68/halden-trail` and `yordi68/halden-trail-run1-score90` are public under owner `yordi68`, with commits authored/committed by `Forge Harness <forge@harness.local>` dated Dec 16 2026. Both trees contain only `README.md`, `app/placeholder.txt` and `mold/v1.0.0.json` (plus the v2 mold in the second commit); **no GitHub issues exist** and there is no executable code. History was preserved with no backfilled issues or rewrites; this limitation is disclosed here and in claims.
- **Contract checks**: the official Sim Hours UI contract check passed all 11 rules only on `6c697b6` and has not been rerun on current code (`7e7614a`). Latest local `scripts/local_check.sh` passed 21/21 (`ok: true`), latest in-container VPS localhost check on deployed code passed 21/21 (`reports/contract-check-vps-1361453.json`; historical `reports/contract-check-vps-943d9ac.json`); none is an official UI check, and the sandbox rehearsal is self-run.
- **Git remote publishing is optional**: commits are real, include `mold/v<version>.json` and match release records. When `SIMHOURS_GIT_REMOTE` is configured, the builder pushes to a local bare/file remote or an HTTPS template (with optional GitHub public repo auto-create/issue API using `SIMHOURS_GIT_TOKEN` or GitHub App installation tokens) and verifies/touches the remote commit before the gate passes; push failures fail the build before release creation. GitHub Apps cannot create repositories under personal accounts (install on an organization for App-based auto-create); `SIMHOURS_GIT_TOKEN` takes precedence if both are set. When remote is unset, builds stay local-only and release `repo_url` falls back to the sanitized harness repo URL; local issue rows/files are the issue record.
- **Change parsing scope**: change orders parse approval limits, days/hours/weeks/months windows, percentage fee/discount/bonus changes and thresholds; conflicts outside those parsed patterns may become marked defaults or outstanding uncertainties and should be reviewed.
- **Serialized SQLite / single process**: SQLite WAL persists everything, but there is one background worker per process (not multi-instance) and writes are serialized through SQLite. Halden and generic reconcilers run in product/main processes and coordinate through SQLite claims; budget reservations/reconciliation are cross-process in SQLite but the overall model remains serialized SQLite/process.
- **World simulator scope**: core world tools and a small sample service set are implemented; the generic Harbor fixture covers clinic services and the fake gateway covers deterministic planning, but real Sim Hours services/model behavior are unverified. The unseen Friday client's discovery quality is unverified.
- **`deliver_during_change` guarantee**: the router always looks up the active release in SQLite at delivery time, so no delivery is dropped during a switch; a delivery can legitimately be served by either version around the switch instant and is attributed to the version that actually served it.
- **No `routing_changes.json` currently**: the exporter supports rendering routing changes with reason/effect from that optional file; none is present in the repo yet.

## Reused code / attribution

Built from scratch for this project using the official Python MCP SDK (`mcp`), FastAPI/Starlette, Uvicorn, Pydantic, aiosqlite and httpx. No Week 1 plugin code or other project code is reused. Local fixtures (`sim/generic_world.py`, `sim/fake_model_gateway.py`, `sim/sandbox_rehearsal.py`) are original test/rehearsal code, not Sim Hours services. Model calls for builder codegen and generic delivery fallback go directly through `runtime/model_gateway.py`; there is no per-stage model routing plugin, and `HARNESS_MODELS` only advertises configured model ids in `describe.models` (currently empty; also used as a model-id fallback). Original work also includes the Halden policy engine/handler, discovery/mold pipeline, `forge-product-v1` decision codegen/template, behavioral gate and evidence exporter.
