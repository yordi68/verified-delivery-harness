# Forge — Design (working draft after Sprint 1-2)

## Front door

Forge is a single Starlette ASGI app (`harness.app:create_app`) serving MCP Streamable HTTP at `/mcp` and `/`, plus public `GET /health`. The official Python MCP SDK (`MCPServer`) registers the four Factory contract v1 tools: `describe`, `submit_order`, `order_status`, `deliver`.

Every non-health request passes `SimHoursAuthMiddleware` (`harness.mcp.authentication`). It buffers the raw body and verifies Standard Webhooks headers — `webhook-id`, `webhook-timestamp` (Unix seconds), and `webhook-signature: v1,<base64 HMAC-SHA256>` over `{webhook-id}.{webhook-timestamp}.{raw body}` — keyed with the base64-decoded `whsec_` registration secret, using constant-time comparisons. Timestamps outside the freshness window (default 300s past or future) are rejected with `401`. After signature verification the middleware claims the `webhook-id` in the SQLite `webhook_replays` table (a durable replay-protection table), so a repeated `webhook-id` is rejected with `401`; it then replays the exact bytes to MCP. No `Authorization: Bearer` is required on front-door calls; factory and app bearer tokens are only used for calls to the world. Rejected calls are logged without credentials.

## Order intake, state and worker

`submit_order` validates the payload with Pydantic, registers world/model tokens with the redaction registry, and calls `Database.submit_order_atomic`. One `BEGIN IMMEDIATE` transaction checks for an existing `order_id`, resolves or creates the product (new products get a slug of `client_name`, collisions get an order suffix; change orders must reference an existing product), inserts the order in `queued`, and commits. Duplicate submissions return the existing order and only the first queues work. The tool answers in milliseconds.

A single durable worker (`Orchestrator`) polls SQLite for orders in `queued/discovering/building/testing/deploying` and drives each through the legal transitions enforced in `stages.py`: discovery → build → test → deploy → live (or failed). State is written after each transition, so after a restart an interrupted order resumes at its interrupted stage. Each stage writes a redacted record to `stage_runs` and `ledger/<run_id>/stages.jsonl` with explicit `null` for unknown models, tokens and costs.

## Discovery and world integration (current placeholder)

`integrations/world.py` is an MCP Streamable HTTP client using the factory or app token: `world_brief`, `world_ask`, `world_clock`, `practice_reset`, `mark_build_complete`, `report_change_live`, plus `tools/list` for dynamic service discovery. In Sprint 1-2 the worker's discovery stage calls `world_brief` and `world_clock` (retried), records them in `conversations/`, and asks no stakeholder questions yet. The local simulator (`harness.sim.world_server`) provides the world tools, a 60-question budget, token roles, separate practice/live service copies and idempotent sample money calls.

## Build, test and deployment (current placeholder)

`PlaceholderBuilder` creates a local Git repository per product under `$SIMHOURS_WORKDIR/products/<product_id>`, writes a placeholder mold and commits with issue/run/order/stage/mold trailers. A new product gets version `1.0.0`; a change order bumps the major version. `DeploymentManager` launches each candidate as its own subprocess on a free local port (`harness.placeholder_app`, which implements `GET /health` and `POST /deliver`), waits for health, then atomically switches the product's `active_release_id` in SQLite (old active becomes `superseded`, candidate becomes `active`) before reporting `mark_build_complete` or `report_change_live` to the world with retries. The previous version stays running for rollback. On startup, active releases are health-checked and restarted if their process died.

## Traffic channel and deduplication

`TrafficRouter.deliver` first reserves the `request_id` in `deliveries` (`PRIMARY KEY`). A duplicate returns the stored first response without re-executing and without writing a second evidence record (concurrent duplicates wait for the first to finish). New deliveries resolve the product's active release at that moment, forward the payload to `POST /deliver` with the configured timeout, store status/summary/`served_by_version`, and append to `deliveries/<run_id>/deliveries.jsonl`. If a product process is unreachable the router restarts that release once and retries; otherwise it answers `rejected` with a sanitized summary. Because routing reads the active pointer per delivery, the switch is atomic and no delivery is attributed to a version that did not serve it. Business-level idempotency keys (Level 3) have a stable builder in `runtime/idempotency.py` for generated products.

## Isolation and checks (planned)

The independent examiner, holdout checks, mutation testing and the release gate are not implemented in Sprint 1-2; the `checks` table and `verify` stage boundary exist as extension points. Later sprints move private checks outside builder-accessible directories, give the examiner a separate model, and gate releases on passing checks before traffic switches.

## Evidence and redaction

SQLite and the JSONL files are written through `EvidenceLedger`; every record is passed through recursive redaction of secret values and sensitive keys (while preserving usage counters such as `input_tokens`). Logs go to JSONL on stderr and `logs/harness.jsonl`. The contract-check test scans ledger, conversation, delivery and log files to prove neither the registration secret nor world tokens appear.

## Testing

Unit tests cover auth verification, redaction, transitions, schemas and database atomicity. Integration tests spawn real harness and world subprocesses: full contract check with both MCP protocol modes, restart persistence, resume from interrupted state, concurrent duplicate orders, failed world reporting, and simulator idempotency/practice-vs-live behavior.
