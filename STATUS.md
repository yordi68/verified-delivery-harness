# Forge project status & handoff

**Last updated:** 2026-12-17 16:16 UTC (Thursday)
**Repo:** `/Users/yordanosyirgu/Documents/new-code/delivery-harness`
**Branch:** `main`, clean except untracked `NEXT_STEPS.md`; `HEAD = 57a27ef` (`main == origin/main`)
**VPS:** `ssh my-vps`, container `forge-harness`, image `forge-harness:57a27ef1ec0e`, public health `https://forge.yautomations.com/health` → HTTP 200

## Objective & deadlines

TRP2 Week 2 “Verified Delivery Harness” (Forge). Deliver from client request through discovery, mold, release, deployment, live traffic, change orders, and evidence/claims.

- **Friday 18 Dec 2026, 06:00 UTC** (09:00 Addis): unknown-client scenario opens.
- **Saturday 19 Dec 2026, 20:00 UTC** (23:00 Addis): all final submissions due.
- **User clarification (current grading path):** grading uses the **hosted Sim Hours MCP front door** at `https://forge.yautomations.com/mcp` like the interim run. The **registry sandbox image/run (Final 2) is not the grading path** — sandbox rehearsal remains integration evidence only and should be deprioritized unless told otherwise.
- **Final 1:** run/mark the Friday Sim Hours hosted scenario run, close with debrief.
- **Final 3:** code repository deliverables (`README.md`, `DESIGN.md`, `ledger/`, `conversations/`, `deliveries/`, `RELEASES.md`, `RESULTS.md`, `CLAIMS.md`), product repos/molds/issues/commits, public access, submission links/final commit, Parrot interview prep.

## Hard constraints / user preferences

- **No new `#` comments or docstrings in code or tests** (user requirement; verified clean in new diffs). Comments in docs/markdown/strings are fine.
- Use multiple sub-agents for substantial parallel work (done repeatedly; worktrees/branches under `../delivery-harness-wt-*`).
- Keep honest claims: no fabricated scores/subscores/reports or claims of unexecuted checks. Run 2 `100/100` is **user-reported**; detailed Run 2 debrief subscores are not in repo.
- Never publish `/work` DB, tokens, credentials, or private archives to Git/logs. Never print/commit `.env`/`forge.env` secrets.
- Keep Halden deterministic fast path and local contract fixture working.
- Preserve honest history: do not backfill Halden issues or rewrite release commits.

## Read these first

- `NEXT_STEPS.md` (untracked handoff spec from owner; read fully)
- `README.md`, `DESIGN.md`
- Root submission artifacts currently cover **Run 2 only**: `RELEASES.md`, `RESULTS.md`, `CLAIMS.md`, `accounting.json`, `routing_changes.json`, `ledger/`, `conversations/`, `deliveries/`, `checks/`, `molds/`.
- Local gitignored docs (not committed): `docs/` (assignment brief/Final/Interim), `plan/` (`friday_runbook.md`, `final_code_parrot_prep.md`, `instructions.md`, `final_sprint_plan.md`, `interim_parrot_prep.md`, etc.), `var/` (private archives/reports/probes).
- `reports/` (committed code-level evidence): `contract-check-vps-1361453.json` (latest signed localhost check, 21/21, was before GitHub App commit), `contract-check-vps-943d9ac.json`, `sandbox-rehearsal-final-candidate.json` (48/48 overlay rehearsal), `sandbox-rehearsal.json` (historical 45/45), `planted-bugs*.json` (8/8 mold mutations each + 8+2 behavioral), `exporter-preview.json` (fixture preview).

## Current verification

- Full suite: **682 passed, 1 skipped** (`uv run pytest -o addopts='' -q`; skipped is opt-in Docker rehearsal test).
- Local signed contract check: **21/21** (`scripts/local_check.sh`; `var/contract-local-current.json`).
- VPS signed in-container contract check: **21/21** on deployed code `1361453`/code `7e7614a` (`reports/contract-check-vps-1361453.json`); **not rerun yet after GitHub App auth commit `57a27ef`** — rerun via temp `/tmp` workdir inside container so `/work` is not polluted, overriding git env empty.
- Latest VPS deploy CI run `50070522751` success (tests + full Docker build + smoke + deploy) for `57a27ef`; health 200.
- Latest sandbox rehearsal: `reports/sandbox-rehearsal-final-candidate.json` 48/48 on `linux/amd64` overlay image `sha256:00bf1020...` from `forge-harness:sprint3`; 2 model calls `$0.0008`; CI full Dockerfile build passed. Local full Dockerfile build still blocked by Docker VM `files.pythonhosted.org` timeout (environment/network, not code).
- Root Run 2 artifacts verified by `scripts/verify_submission.py --repo-root . --json-out var/verify-submission-current.json`: **6/6 online** (required files, accounting recomputation, claims backing files, secret scan, public repo release commit verification, deliveries integrity).
- Combining two copies of Run 2 workspace with `scripts/combine_workspaces.py` deduplicated rows/JSONL and reproduced identical `accounting.json`; fixed legacy DB missing `model_budget_reservations` table.
- Official Sim Hours **UI** Factory contract check: last passed on historical `6c697b6` only; **not rerun** on current code. Signed localhost checks are not official UI checks.

## Run 2 / Halden evidence & audit

- Run 2 score **100/100** (user-reported), Parrot interim interview complete. Detailed Run 2 debrief breakdown not stored in repo.
- Verified private snapshot:
  - VPS: `/home/yo/forge-harness/archives/halden-run2-01a27f21-20261217/`
  - Local gitignored: `var/archives/halden-run2-01a27f21-20261217.tar.gz` (and extracted folder)
  - `PRAGMA integrity_check = ok`; run `01a27f21-7430-7346-a429-fdc7fc8520d6`; releases `1.0.0` `56519a8ad33de854059eef6f75312c0538a4b03e` (superseded) and `2.0.0` `2aa9efe6029b7a6730e32eb39c8507d1d8c809b5` (active); 47 deliveries, 2 molds, 14 checks, 8 stage_runs, 30 conversations, 186 effects, 5 approvals, 25 events. Original VPS `/work` left intact.
- Run 2 ran on deployed code `db34c4a` / image `forge-harness:db34c4a0223c` using deterministic Halden handler, **not** the newer generic runtime/codegen/behavioral gate; no `model_calls` rows; cost not measured.
- Public Halden product repos: `yordi68/halden-trail` and `yordi68/halden-trail-run1-score90` (public, owner `yordi68`, commits by `Forge Harness <forge@harness.local>` dated Dec 16 2026; trees only `README.md`, `app/placeholder.txt`, mold JSONs; **no GitHub issues**, no executable code). Disclosed in README/DESIGN/CLAIMS; history preserved, no backfills/rewrites.

## What was built/fixed (commits since `183ab6b`)

- `b28ffd8` merge B: runtime dispatch readiness/blocking, release-bound decision modules, guardrails, SQLite cross-process budget reservations + run-stop CLI, nullable/unknown pricing, extended `model_calls`.
- `a588c34` merge A: product builder (`forge-product-v1` manifest, generated executable `app/decision.py` with model codegen + labeled deterministic fallback, `app/server.py`, `issues/issue-<n>.md`, README), issue create/reuse, commit trailers `Issue/Run/Order/Stage/Mold`, remote verification, immutable `git archive` release checkouts, callback/inbound URL base support, mold-driven fake gateway.
- `7748c57` merge C: immutable-commit artifact gate (`verification/artifacts.py`), isolated behavioral decision probes (`verification/behavior.py`, `fixtures.py`, wrong-threshold mutation, factory-token practice_reset only), corrected exporter accounting + raw redaction, mutation reports.
- `0b84914` integration fixes: aligned Harbor generated decision action plans/booking confirmation placeholder resolution, change-aware behavioral probes, full mold fidelity in planner, tests.
- `7e7614a` review fixes: removed false `handled` Halden/placeholder fallbacks, deterministic decision modules serve without gateway, failed-change retry version advancement, builder codegen uses run budget/model_calls and preserves unknown pricing, orchestrator run-stop checks, deployment fail-closed + secret-stripped product env + GitHub commit verification via API, read-only tool mutation classification, decision-source AST safety, raw export sanitization, live cost includes readiness probes.
- `1361453`, `1f2bfd0`: docs/evidence updates, VPS contract report `reports/contract-check-vps-1361453.json`.
- `33bd286`: exported verified Run 2 artifacts to repository root (actual run, fixtures excluded).
- Agent E (`93abf8b`/`4543dd9`): `issues.url` schema + migration; builder persists/restores GitHub issue URLs on retries/sidecars; orchestrator stopped-run regression tests.
- Agent D (`a38363b`/`d04aadd`): `scripts/combine_workspaces.py` offline workspace combiner (dedupe, conflict refusal, ID remap, JSONL dedupe, legacy missing-table support + test).
- Agent F (`ad1bdf1`/`7548479`): `scripts/verify_submission.py`, `scripts/probe_model_gateway.py`, tests.
- `8eaa794`: fixed combiner legacy schema + docs for verification tools, tests 661.
- Agent G (`a41dd84`/`41cb641`) + docs `57a27ef`: GitHub App auth module `builders/github_app.py` (RS256 App JWT -> installation token, auto installation discovery, key env sources base64/inline/path, token cache/refresh, owner mismatch check, org vs personal repo creation handling, secret redaction), builder/deployment token resolution (`SIMHOURS_GIT_TOKEN` precedence), GitHub App env vars in Settings/.env.example/README/DESIGN, stripped App env from product subprocess, `scripts/probe_github_app.py`, tests **682 passed / 1 skipped**, deployed `57a27ef1ec0e`.

## Current open blockers / required user actions

1. **Model gateway still unconfigured on VPS.** Env has no `SIMHOURS_MODEL_*` / `SIMHOURS_BUDGET_USD`; Friday hosted run supplies no model per tutor guidance. Need user to provide:
   - `SIMHOURS_MODEL_OPENAI_BASE_URL` or `SIMHOURS_MODEL_ANTHROPIC_BASE_URL`
   - `SIMHOURS_MODEL_API_KEY`
   - `SIMHOURS_MODEL_NAME` (and `HARNESS_MODELS=["<model>"]`)
   - `SIMHOURS_BUDGET_USD`
   Add to `/home/yo/forge-harness/forge.env` (never print/copy), redeploy/restart container, run `scripts/probe_model_gateway.py` (copy script into container or run safe probe with env) and confirm `ready: true` with no key printed. This is the critical Friday blocker.
2. **GitHub App setup incomplete.**
   - App ID `6267055`, slug `forge-delivery-harness-bot`, name `forge-delivery-harness-bot`, key copied to VPS `/home/yo/forge-harness/github-app.private-key.pem` (chmod 600; local key in gitignored `var/forge-delivery-harness-bot.2026-12-17.private-key.pem`). Do not print key.
   - Probe shows installation `194084103` on personal account `yordi68` type `User`, token minting works, but **App permissions are `{}`** (nothing saved/granted yet) and no org installation exists.
   - GitHub org **`yordanos-org`** exists (note hyphen; `yordanos=org` was typo/404).
   - Next: user must save App permissions (Repository permissions: Administration R/W, Contents R/W, Issues R/W, Metadata read-only) at `https://github.com/settings/apps/forge-delivery-harness-bot/permissions`, then install App on `yordanos-org` with All repositories at `https://github.com/apps/forge-delivery-harness-bot/installations/new`.
   - After user does that: discover org installation ID (App JWT `GET /app/installations`), verify `/app` permissions non-empty + probe, then update VPS `/home/yo/forge-harness/forge.env`:
     - set `SIMHOURS_GITHUB_APP_ID=6267055`
     - set `SIMHOURS_GITHUB_APP_INSTALLATION_ID=<org installation id>`
     - set `SIMHOURS_GITHUB_APP_PRIVATE_KEY_B64=<base64 PEM>` (or get key into container via env; container doesn't mount `/home/yo` path)
     - set `SIMHOURS_GIT_REMOTE=https://github.com/yordanos-org/{product_id}.git`
     - remove or override old `SIMHOURS_GIT_TOKEN` because **token precedence wins** over App; ensure `SIMHOURS_GIT_AUTO_CREATE=true`.
     - restart/deploy container, verify `probe_github_app.py` inside container (or equivalent safe script) and test repo/issue creation permissions; GitHub Apps cannot create repos under personal accounts, hence org install required.
3. **Harness repo is private** (`yordi68/verified-delivery-harness` signed-out HTTP 404). Next Steps/Final 3 requires public signed-out access for harness repo (product Halden repos are public). Need owner permission to make public (and scan history/secrets before doing so; `.env`, `docs/`, `plan/`, `var/` are gitignored; `reports/` checked no secrets). No explicit permission given yet.
4. **Official Sim Hours UI Factory contract check** not rerun on current code; historical pass only `6c697b6`. User can run from Sim Hours UI; local/VPS signed checks are 21/21. Rerun VPS signed check on current `57a27ef` if desired using temp workdir.
5. **Friday run (Final 1) not started** — opens Fri 06:00 UTC. Must use Sim Hours hosted MCP, inspect brief/tools, monitor discovery/build/gate/deploy/deliveries/change, use up to 3 starts wisely, archive each attempt privately, mark strongest eligible closed run, capture run ID/debrief.
6. **Final 3 pending Friday artifacts + submission:** after Friday run, copy/combine Run 2 + Friday private workspaces with `scripts/combine_workspaces.py`, run `export_artifacts.py` into root, rebuild aggregate artifacts once, update README/DESIGN/RESULTS/CLAIMS, run `scripts/verify_submission.py`, make harness repo public (with permission), verify signed-out links for harness + Halden + Friday product repos, submit links + final commit, save submission receipt, prepare Parrot answers from actual Friday debrief (one commit, routing choice, check/rule, change-over code; update `plan/final_code_parrot_prep.md`).
7. **Sandbox Final 2 deprioritized** per user: hosted Sim Hours MCP is the grading path. Existing rehearsal/docs/CI build remain; registry push/run not started.

## Useful commands / environment

- Test suite: `uv run pytest -o addopts='' -q` (from repo root; expect 682 passed, 1 skipped).
- Local contract: `scripts/local_check.sh`; output `var/contract-local-current.json`.
- Verify root artifacts: `uv run python scripts/verify_submission.py --repo-root . --json-out var/verify-submission-current.json` (omit `--offline` for public release commit checks).
- Combine workspaces: `uv run python scripts/combine_workspaces.py --workdir <copy1> --workdir <copy2> --out <combined> [--overwrite]`.
- Export artifacts: `uv run python scripts/export_artifacts.py --workdir <copy> --out <out> [--known-gaps-file file]`.
- Model probe: `uv run python scripts/probe_model_gateway.py [--timeout 10] [--json-out var/probe.json]` (exits 1/not_configured currently).
- GitHub App probe: `SIMHOURS_GITHUB_APP_ID=6267055 SIMHOURS_GITHUB_APP_PRIVATE_KEY_B64=<b64> uv run python scripts/probe_github_app.py --json-out var/github-app-probe.json`; safe metadata only.
- VPS: `ssh my-vps`; env `/home/yo/forge-harness/forge.env` (secret, never print); work volume `/home/yo/forge-harness/work:/work`; container `forge-harness`; deploy is automatic on push to `main` via `.github/workflows/ci-cd.yml` (`scripts/deploy_vps.sh` + `scripts/remote_deploy.sh`, overlay image `forge-harness:<short-sha>`); previous images retained; health check automatic. Run 2 archive `/home/yo/forge-harness/archives/halden-run2-01a27f21-20261217`.
- Git worktrees used by prior agents still exist at `../delivery-harness-wt-{a,b,c,d,e,f,g}` with branches `final/agent-*`; main is merged through G. Do not edit main while sub-agents work; create fresh worktrees from current `main` if parallelizing.
- Local key file is gitignored under `var/`; VPS key `/home/yo/forge-harness/github-app.private-key.pem`; do not commit/copy into image/logs/chat.
- Existing CI/CD deploy preserves `/work`; container startup logs show old Run 2 active `halden-trail 2.0.0` restart fails closed because old repo lacks product manifest — expected/harmless for Friday new product, but be aware.

## Known technical gaps disclosed

- Builder model codegen validated, deterministic template fallback only covers clinic-style Harbor flows; unknown Friday non-appointment molds may fall back to runtime model loop (requires configured+ready gateway) and behavioral probes may disclose uncovered rules rather than prove them.
- Guardrails use schema/heuristic tool classification; unusual Friday tool names without standard markers may still be risky (review noted; read-only mutation markers improved but arbitrary tool names not fully schema-enforced).
- Examiner/behavioral checks deterministic, not independent LLM examiner or full live-world proof; Harbor R1/R3 uncovered disclosed; real remote factory practice only tested with fakes.
- GitHub App real org permissions/repo-create not yet live-tested (code tested with mocks); Halden repos lack issues/executable code (preserved/disclosed).
- Root artifacts currently Run 2 only; Friday not included; `routing_changes.json` is empty (routing fixed in Run 2; no measured routing-change effect).
- Official UI contract check stale; local full Dockerfile build environment-blocked while CI full build passes; real sandbox callback/network unverified (deprioritized).
- `NEXT_STEPS.md` is untracked (user file); `docs/`, `plan/`, `var/`, `.env` gitignored.
