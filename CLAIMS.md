# Claims

Source: generated from harness.db, exported evidence files, and workspace reports present at export time. Each claim below cites files that exist in the export directory or workspace.

Export filters: runs=01a27f21-7430-7346-a429-fdc7fc8520d6, 01a29101-0d7e-70ab-8e47-6f5ca2d81062.

| Claim | Backing files |
| --- | --- |
| All 14 stage_runs rows from the selected runs are exported to the canonical stage ledger with timestamps, run, product, order, stage, tokens, cost, duration, outcome, commit and details. | `ledger/stage_runs.jsonl` |
| All 4 order rows, 3 release rows and 2 product rows are exported as sanitized canonical rows in ledger/orders.jsonl, ledger/releases.jsonl and ledger/products.jsonl so change acceptance and live accounting can be recomputed from exported rows. | `ledger/orders.jsonl`, `ledger/releases.jsonl`, `ledger/products.jsonl` |
| All 3 releases from the selected runs are listed in RELEASES.md grouped by product with version, full commit SHA, repository URL, status, timestamps, run id, order id and order kind. | `RELEASES.md`, `ledger/releases.jsonl`, `ledger/stage_runs.jsonl` |
| Every release commit SHA in RELEASES.md also appears in stage_runs.commit_sha in ledger/stage_runs.jsonl. | `RELEASES.md`, `ledger/stage_runs.jsonl` |
| All 358 deliveries from the selected runs are exported with request id, product, run, order, kind, virtual time, status, served-by version, received and completed times, and duration. | `deliveries/all_deliveries.jsonl`, `deliveries/01a27f21-7430-7346-a429-fdc7fc8520d6/deliveries.jsonl`, `deliveries/01a29101-0d7e-70ab-8e47-6f5ca2d81062/deliveries.jsonl` |
| All 4 molds from the selected runs are exported in molds/molds.json with recorded content and conversation_refs. | `molds/molds.json` |
| 90 conversation rows without raw JSONL records were reconstructed from harness.db conversations into per-run fallback files. | `conversations/01a27f21-7430-7346-a429-fdc7fc8520d6/db_conversations.jsonl`, `conversations/01a29101-0d7e-70ab-8e47-6f5ca2d81062/db_conversations.jsonl` |
| All 54 release-gate check rows from the selected runs are exported to checks/checks.jsonl with product, version, run, order, rule id, check name, outcome and details. | `checks/checks.jsonl` |
| checks/checks.jsonl records checks for 15 distinct rule id(s). | `checks/checks.jsonl` |
| Deterministic checks cover 10 rule id(s) with behavioral probes and disclose 5 uncovered rule id(s) in Known gaps; deterministic checks do not prove live-world outcome equivalence or runtime retry/policy behavior. | `checks/checks.jsonl` |
| Model call tokens and known cost totals in RESULTS.md are summed from all 8 model_calls rows, exported to ledger/model_calls.jsonl; every row has known pricing. | `RESULTS.md`, `ledger/model_calls.jsonl`, `accounting.json` |

## Known gaps

- Export is filtered (runs=01a27f21-7430-7346-a429-fdc7fc8520d6, 01a29101-0d7e-70ab-8e47-6f5ca2d81062); artifacts cover only the selected subset.
- 13 stage_runs rows have unknown cost (NULL cost_usd or pricing_status='unknown'); stage known cost totals exclude them.
- 90 conversation rows had no matching raw JSONL record and were reconstructed from harness.db.
- The online submission verifier confirmed that all three release SHAs in [RELEASES.md](RELEASES.md) exist in the original product repositories, including the Larkspur commit after Friday opened.
- Deterministic checks in checks/checks.jsonl cover mold/examiner contracts, forge-product-v1 artifacts, decision behavior probes and isolated practice replay; they do not prove live-world outcome equivalence or runtime policy/retry behavior beyond the recorded rows.
- Behavioral checks do not cover rule(s): larkspur-pantry 1.0.0 R7 (no_observable_probe_for_rule); larkspur-pantry 1.0.0 R8 (no_observable_probe_for_rule); larkspur-pantry 1.0.0 R9 (no_observable_probe_for_rule); larkspur-pantry 1.0.0 R14 (no_observable_probe_for_rule); larkspur-pantry 1.0.0 R15 (no_observable_probe_for_rule). These rules are not verified by the deterministic gate.


- Halden Run 2 used a legacy runtime and did not record model calls. Its published product repository contains placeholder product files and molds rather than executable product code or GitHub issues. The original release commits are listed in [RELEASES.md](RELEASES.md).
- The selected Larkspur run scored 89/100 as reported by the operator. The official debrief for that run is absent from this evidence bundle. Forge recorded 311 deliveries, one active release, and a failed change build after four invalid model outputs. Treat the score and the VPS event counts as different sources. [Order and model records](ledger/)
- The Larkspur run did not prove a successful switch. The previous release continued serving. The VPS also recorded a €12.50 refund request for LK-4 and no second payment effect for its replay. The payment service returned pending at the time of the original call. [Allowlisted effect audit](checks/larkspur-live-effect-audit.json)
- Delivery payloads, summaries and response bodies were excluded from this export. The exported join keys and timing fields come from the recorded database rows. Conversation IDs in the combined export are remapped across workspaces, with mold references remapped to match.
- No routing change was recorded for either selected run. Recorded build-model usage is separate from the Sim Hours score and any platform-metered cost. The initial Larkspur build stage records successful model-generated code, but the corresponding successful model call is absent from the per-attempt model ledger. The recorded model total covers the eight rows present and should not be treated as a complete provider bill. [Stage and model records](ledger/)
- Historical mutation and contract reports are code-level fixture evidence. They do not establish coverage for every rule in the selected runs. [Mutation report](reports/planted-bugs-behavioral.json) · [Contract report](reports/contract-check-vps-1361453.json)

## Note to a client

You can trust the exported ledger, delivery, conversation, release and result tables as a direct projection of the workspace harness.db and evidence files at export time: counts and totals are computed from those rows, no figure is estimated, and accounting.json defines every cost and time formula so a reviewer can recompute each figure from ledger/orders.jsonl, ledger/products.jsonl, ledger/releases.jsonl, ledger/stage_runs.jsonl, ledger/model_calls.jsonl and deliveries/all_deliveries.jsonl. A change counts as accepted only when exported rows show live evidence (switched_live_at, active/superseded release, active product pointer, or live order with matching release version); failed stage_runs and model_calls tied to the change order are included in change cost and time. Live model cost is summed once per run and divided by unique served request ids, separately from fully allocated run model cost. Unknown-priced rows (NULL cost_usd or pricing_status='unknown') are excluded from known cost sums and reported as unknown counts, never as zero. Deterministic checks cover mold/examiner contracts, forge-product-v1 artifacts, decision behavior probes and isolated practice replay; they do not prove live-world outcome equivalence or cover rules disclosed as uncovered. The artifacts show what the harness recorded, not that every source record is true or complete. You would still need to verify that each commit SHA in RELEASES.md exists in its product repository and was made by the harness, confirm that product repositories and issues were created by the harness rather than a person, inspect the front-door contract check and planted-bug reports, confirm the traffic channel handles repeated request_id values and version routing as the delivery records show, and review every known gap above. This exporter does not verify remote repositories, does not rerun checks, and does not inspect product code.
