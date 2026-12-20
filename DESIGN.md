# Forge design

## Front door and discovery

Forge receives signed Factory v1 requests over HTTPS MCP. The front door verifies the signature, records the run and accepts `submit_order` into SQLite in one transaction. Repeating an order ID returns the existing acceptance. The worker performs the longer discovery, build, test and deployment stages asynchronously.

Discovery reads the world brief and service contracts, routes questions by stakeholder role and records the actual questions and answers. The mold captures policies, assumptions, issue references and service contracts for a specific version. Update orders link to the previous mold and record policy changes. See [the conversation evidence](conversations/) and [exported molds](molds/molds.json).

## Stage routing and the release gate

| Stage | Route and reason |
| --- | --- |
| Discover | Deterministic question planning, parsing and persistence give each mold a traceable source. |
| Build | The configured coding model generates a Python decision module from the mold and tool schemas. The builder validates its output and makes bounded repair attempts. Build model calls and known usage go in the ledger. |
| Test | The verifier materializes the recorded commit, checks its artifacts and runs behavioral probes before activation. Repeated probes test money actions for consistency. The configured builder gets rule and tool context. The verifier owns the detailed probes and executes them separately. Repair can expose summarized failures, so the evidence does not establish an independent inaccessible examiner for every check. |
| Deploy | The deployment manager starts the candidate from the immutable release checkout and checks its health. SQLite activation determines which healthy release receives new deliveries. |

The live path normally calls the generated decision module, gathers trusted facts through world lookups and validates proposed actions before calling tools. A configured, ready gateway can serve bounded fallback when a delivery needs it. This keeps routine decisions deterministic and makes gateway use visible in the ledger. See [stage and model records](ledger/) and [recorded checks](checks/).

## Traffic and changes

The router forwards each request to the active product subprocess and logs the serving version, status and timing. Persistent effect claims deduplicate retries and store action results. Ticket creation can reuse its existing result when the same ticket arrives under a new request ID. Pending approval processing uses the recorded context and release version.

The old release continues serving while a change builds and is checked. Activation updates the active release and version in one SQLite transaction. Forge reports the new version to Sim Hours after activation. A failed candidate leaves the old version active. In the selected Larkspur run, the change failed at build, so all recorded traffic continued on 1.0.0. This run demonstrates failure containment. It did not exercise a successful Larkspur switch. See [release records](RELEASES.md) and [delivery evidence](deliveries/).

## Evidence and limitations

The submission contains the deployed harness lineage, sanitized evidence from the archived Halden run and the selected Larkspur run, and the known gaps listed in [CLAIMS.md](CLAIMS.md). Raw databases and credentials stay private. Reported model costs and times are reconciled from recorded usage and latency; missing prices are marked unknown.
