# Results

Generated from `harness.db` and workspace evidence by `scripts/export_artifacts.py`. Every figure below is computed from recorded rows; no values are estimated or synthesized. The machine-readable projection is `accounting.json`; definitions and formulas are included there. Known costs exclude unknown-priced rows (NULL cost_usd or pricing_status='unknown'), which are counted separately and never treated as zero.

## Cost and time per stage

Source: `harness.db` table `stage_runs`, exported to `ledger/stage_runs.jsonl`. Known cost sums exclude rows whose cost_usd is NULL or pricing_status is unknown; unknown rows are counted separately.

| Stage | Stage runs | Total duration ms | Avg duration ms | Input tokens | Output tokens | Known cost USD | Unknown cost rows | Outcomes |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| build | 2 | 6067 | 3033.5 | 0 | 0 | 0.000000 | 2 | succeeded=2 |
| deploy | 2 | 10458 | 5229.0 | 0 | 0 | 0.000000 | 2 | succeeded=2 |
| discover | 2 | 122140 | 61070.0 | 0 | 0 | 0.000000 | 2 | succeeded=2 |
| test | 2 | 8433 | 4216.5 | 0 | 0 | 0.000000 | 2 | succeeded=2 |
| **Totals** | 8 | 147098 | 18387.2 | 0 | 0 | 0.000000 | 8 | succeeded=8 |

## Cost and time per accepted change

Source: `harness.db` tables `orders`, `products`, `releases`, `stage_runs` and `model_calls`, exported to `ledger/orders.jsonl`, `ledger/products.jsonl`, `ledger/releases.jsonl`, `ledger/stage_runs.jsonl` and `ledger/model_calls.jsonl`. A change is accepted only with live evidence on a linked release (switched_live_at, release status active/superseded, product active pointer, or order state live with matching release_version); a candidate release row alone is not accepted. Failed stage_runs and model_calls tied to the change order are included in cost and time. Known cost sums exclude unknown-priced rows, which are counted separately.

Stage and model cost columns describe the same underlying calls (for example build codegen) and must not be added together. Accepted rows include earlier failed change attempts attributed to them (listed in `retry_attempt_order_ids` in accounting.json).

| Change order | Product | Run ID | State | Accepted | Live evidence | Stage runs | Failed stage runs | Total duration ms | Input tokens | Output tokens | Stage known cost USD | Stage unknown rows | Model calls | Failed model calls | Model known cost USD | Model unknown calls | Release versions | Release statuses | Commit SHA |
| --- | --- | --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- | --- |
| halden-change-1 | halden-trail | 01a27f21-7430-7346-a429-fdc7fc8520d6 | live | yes | 2.0.0:order_live_release_version; 2.0.0:product_active_release_id; 2.0.0:product_active_version; 2.0.0:release_status_active; 2.0.0:switched_live_at | 4 | 0 | 41976 | 0 | 0 | 0.000000 | 4 | 0 | 0 | 0.000000 | 0 | 2.0.0 | active | 2aa9efe6029b7a6730e32eb39c8507d1d8c809b5 |
| **Accepted totals** (1 accepted changes) |  |  |  |  |  | 4 | 0 | 41976 | 0 | 0 | 0.000000 | 4 | 0 | 0 | 0.000000 | 0 |  |  |  |
| **All change attempts totals** (1 attempts) |  |  |  |  |  | 4 | 0 | 41976 | 0 | 0 | 0.000000 | 4 | 0 | 0 | 0.000000 | 0 |  |  |  |

## Time per delivery

Source: `harness.db` table `deliveries`, exported to `deliveries/all_deliveries.jsonl` and `deliveries/<run_id>/deliveries.jsonl`.

### By status

| Status | Count | Avg duration ms | Max duration ms |
| --- | ---: | ---: | ---: |
| deferred | 6 | 13841.8 | 38455 |
| handled | 41 | 12976.1 | 30234 |
| **Totals** | 47 | 13086.7 | 38455 |

### By served version

| Served version | Count | Avg duration ms | Max duration ms |
| --- | ---: | ---: | ---: |
| 1.0.0 | 24 | 17277.2 | 38455 |
| 2.0.0 | 23 | 8713.9 | 28624 |
| **Totals** | 47 | 13086.7 | 38455 |

### By product and run

| Product | Run ID | Deliveries | Handled | Deferred | Rejected | Other | Avg duration ms | Max duration ms | Versions |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| halden-trail | 01a27f21-7430-7346-a429-fdc7fc8520d6 | 47 | 41 | 6 | 0 | 0 | 13086.7 | 38455 | 1.0.0, 2.0.0 |
| **Totals** |  | 47 | 41 | 6 | 0 | 0 | 13086.7 | 38455 |  |

## Live cost and time per unique served delivery

Source: `harness.db` tables `deliveries` and `model_calls`, exported to `deliveries/all_deliveries.jsonl` and `ledger/model_calls.jsonl`. Unique served requests are distinct delivery request_ids with status handled/deferred/rejected (duplicate rows are counted once). Live model cost sums live model_calls rows once per run and divides by unique served request ids. Fully allocated model cost sums all model_calls rows for the run once, including failed attempts and discovery/build/change calls. Unknown-priced rows are excluded from known cost sums and reported as unknown call counts, never as zero.

| Run ID | Products | Unique served requests | Duplicate rows ignored | Handled | Deferred | Rejected | Live model calls | Live known cost USD | Live unknown calls | Live cost per unique request USD | Fully allocated model calls | Fully allocated known cost USD | Fully allocated unknown calls | Fully allocated cost per unique request USD | Avg delivery latency ms | Max delivery latency ms | Avg live model latency ms |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 01a27f21-7430-7346-a429-fdc7fc8520d6 | halden-trail | 47 | 0 | 41 | 6 | 0 | 0 | 0.000000 | 0 | 0.000000 | 0 | 0.000000 | 0 | 0.000000 | 13086.7 | 38455 | 0.0 |
| **Totals** |  | 47 | 0 | 41 | 6 | 0 | 0 | 0.000000 | 0 | 0.000000 | 0 | 0.000000 | 0 | 0.000000 | 13086.7 | 38455 | 0.0 |

## Model calls and cost

Source: `harness.db` table `model_calls`, exported to `ledger/model_calls.jsonl` with `provider`, `request_id` and `pricing_status` when present; stage costs come from `harness.db` table `stage_runs`. Known cost sums exclude NULL cost_usd or pricing_status='unknown' rows and count those rows separately as unknown.

Total model calls: 0; input tokens: 0; output tokens: 0; known cost USD: 0.000000; unknown cost calls: 0; avg latency ms: 0.0.

### By model

| Model | Calls | Input tokens | Output tokens | Known cost USD | Unknown cost calls | Avg latency ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| No model calls recorded | 0 | 0 | 0 | 0.000000 | 0 | 0.0 |
| **Totals** | 0 | 0 | 0 | 0.000000 | 0 | 0.0 |

### By stage

| Stage | Calls | Input tokens | Output tokens | Known cost USD | Unknown cost calls | Avg latency ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| No model calls recorded | 0 | 0 | 0 | 0.000000 | 0 | 0.0 |
| **Totals** | 0 | 0 | 0 | 0.000000 | 0 | 0.0 |

### By product

| Product | Calls | Input tokens | Output tokens | Known cost USD | Unknown cost calls | Avg latency ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| No model calls recorded | 0 | 0 | 0 | 0.000000 | 0 | 0.0 |
| **Totals** | 0 | 0 | 0 | 0.000000 | 0 | 0.0 |

### By provider

| Provider | Calls | Input tokens | Output tokens | Known cost USD | Unknown cost calls | Avg latency ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| No model calls recorded | 0 | 0 | 0 | 0.000000 | 0 | 0.0 |
| **Totals** | 0 | 0 | 0 | 0.000000 | 0 | 0.0 |

Source note: `model_calls` known cost total is 0.000000 USD across 0 calls (0 unknown cost calls excluded); `stage_runs` known cost total is 0.000000 USD across 8 stage rows (8 unknown cost rows excluded). Both totals are computed directly from their own tables and are not forced to match.

## Routing changes

Source: `routing_changes.json` in the workspace.

No routing changes recorded.
