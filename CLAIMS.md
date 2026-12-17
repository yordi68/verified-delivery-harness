# Claims

Source: generated from harness.db, exported evidence files, and workspace reports present at export time. Each claim below cites files that exist in the export directory or workspace.

| Claim | Backing files |
| --- | --- |
| All 8 stage_runs rows in harness.db are exported to the canonical stage ledger with timestamps, run, product, order, stage, tokens, cost, duration, outcome, commit and details. | `ledger/stage_runs.jsonl` |
| All 2 order rows, 2 release rows and 1 product rows are exported as sanitized canonical rows in ledger/orders.jsonl, ledger/releases.jsonl and ledger/products.jsonl so change acceptance and live accounting can be recomputed from exported rows. | `ledger/orders.jsonl`, `ledger/releases.jsonl`, `ledger/products.jsonl` |
| All 2 releases in harness.db are listed in RELEASES.md grouped by product with version, full commit SHA, repository URL, status, timestamps, run id, order id and order kind. | `RELEASES.md`, `ledger/releases.jsonl`, `ledger/stage_runs.jsonl` |
| Every release commit SHA in RELEASES.md also appears in stage_runs.commit_sha in ledger/stage_runs.jsonl. | `RELEASES.md`, `ledger/stage_runs.jsonl` |
| All 47 deliveries in harness.db are exported with request id, product, run, order, kind, virtual time, status, served-by version, summary, response, received and completed times, and duration. | `deliveries/all_deliveries.jsonl`, `deliveries/01a27f21-7430-7346-a429-fdc7fc8520d6/deliveries.jsonl` |
| All 2 molds in harness.db are exported in molds/molds.json with recorded content and conversation_refs. | `molds/molds.json` |
| Every mold conversation_ref resolves to an exported conversation log or a conversation row in harness.db. | `molds/molds.json`, `conversations/01a27f21-7430-7346-a429-fdc7fc8520d6/halden-change-1.jsonl`, `conversations/01a27f21-7430-7346-a429-fdc7fc8520d6/halden-order-1.jsonl` |
| 2 raw conversation JSONL files (30 records) are copied preserving run and order paths. | `conversations/01a27f21-7430-7346-a429-fdc7fc8520d6/halden-change-1.jsonl`, `conversations/01a27f21-7430-7346-a429-fdc7fc8520d6/halden-order-1.jsonl` |
| All 14 release-gate check rows in harness.db are exported to checks/checks.jsonl with product, version, run, order, rule id, check name, outcome and details. | `checks/checks.jsonl` |

## Known gaps

- Run 2 used the deterministic Halden handler on deployed code db34c4a / image forge-harness:db34c4a0223c, not the newer generic runtime/codegen/behavioral gate; its 14 checks are legacy gate/examiner rows, and no behavioral_checks rows or model_calls rows exist for this run. Cost was not measured.
- Root reports/planted-bugs*.json and reports/contract-check-vps-*.json are code-level evidence (Harbor fixture mutation reports and signed localhost contract checks) and are not Run 2 workspace reports; fixture/rehearsal data (Harbor rehearsal workspace, exporter preview) is excluded from the submitted Run 2 artifacts.
- Run 2 routing stayed fixed (empty routing_changes.json); no in-run routing changes occurred. Stage routing in the current code and reasons/effects are documented in DESIGN.md/README.md; no measured routing-change effect exists for Run 2.
- Both public Halden product repositories (yordi68/halden-trail and yordi68/halden-trail-run1-score90) were created under owner yordi68, not a separate bot/app identity; they contain no GitHub issues and their trees contain only README.md, app/placeholder.txt and mold JSON files (no executable product code). Release commits were authored by Forge Harness <forge@harness.local> on Dec 16 2026; history is preserved and issues were not backfilled or release commits rewritten.
- Halden Trail run 2 score 100/100 is user-reported and the Parrot interim interview is complete; detailed Run 2 debrief subscores are not present in the repository/workspace and are not claimed.
- This export covers the archived Run 2 workspace only. Friday's unknown-client run and its evidence/artifacts are not yet included; aggregate root artifacts must be rebuilt/combined after that run per NEXT_STEPS.md.
- At export time the VPS environment had no model gateway configuration (SIMHOURS_MODEL_*, SIMHOURS_BUDGET_USD absent), so no real model-provider call was verified; the official Sim Hours UI contract check last passed on historical code 6c697b6 and was not rerun for Run 2 or current code.
- No model_calls rows were recorded in harness.db; model costs and token totals are zero.
- 8 stage_runs rows have unknown cost (NULL cost_usd or pricing_status='unknown'); stage known cost totals exclude them.
- Release commit SHAs are recorded in RELEASES.md but were not verified against remote product repositories by this exporter.
- No planted-bug report matching reports/planted-bugs*.json was found.
- No passing front-door contract check report (reports/contract-check-vps-*.json) was found.
- routing_changes.json contains no routing changes.
- Deterministic checks in checks/checks.jsonl cover mold/examiner contracts, forge-product-v1 artifacts, decision behavior probes and isolated practice replay; they do not prove live-world outcome equivalence or runtime policy/retry behavior beyond the recorded rows.
- No behavioral_checks rows were recorded in harness.db; deterministic behavioral rule coverage is not available for these releases.

Review before submission: confirm each known gap above against the submission before filing.

## Note to a client

You can trust the exported ledger, delivery, conversation, release and result tables as a direct projection of the workspace harness.db and evidence files at export time: counts and totals are computed from those rows, no figure is estimated, and accounting.json defines every cost and time formula so a reviewer can recompute each figure from ledger/orders.jsonl, ledger/products.jsonl, ledger/releases.jsonl, ledger/stage_runs.jsonl, ledger/model_calls.jsonl and deliveries/all_deliveries.jsonl. A change counts as accepted only when exported rows show live evidence (switched_live_at, active/superseded release, active product pointer, or live order with matching release version); failed stage_runs and model_calls tied to the change order are included in change cost and time. Live model cost is summed once per run and divided by unique served request ids, separately from fully allocated run model cost. Unknown-priced rows (NULL cost_usd or pricing_status='unknown') are excluded from known cost sums and reported as unknown counts, never as zero. Deterministic checks cover mold/examiner contracts, forge-product-v1 artifacts, decision behavior probes and isolated practice replay; they do not prove live-world outcome equivalence or cover rules disclosed as uncovered. The artifacts show what the harness recorded, not that every source record is true or complete. You would still need to verify that each commit SHA in RELEASES.md exists in its product repository and was made by the harness, confirm that product repositories and issues were created by the harness rather than a person, inspect the front-door contract check and planted-bug reports, confirm the traffic channel handles repeated request_id values and version routing as the delivery records show, and review every known gap above. This exporter does not verify remote repositories, does not rerun checks, and does not inspect product code.
