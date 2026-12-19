# Experimental SQLite implementation workflow

The default builder remains active unless the worker process receives
`SIMHOURS_SQLITE_IMPLEMENTATION=1`. Use only in a disposable local workspace.
The branch has no new package dependencies. It uses the existing SQLite file
and a local POSIX advisory lock. It assumes a single implementation worker
on a local filesystem and is unsuitable for a distributed worker pool.

## Execution

1. The gateway proposes a function graph from the discovered mold and public
   contract. Every rule must be assigned. Every function must be reachable
   from evaluate. Each accepts delivery and facts.
2. Generate in topological order. A function receives its own rules, dependency
   interfaces, common context and the public contract. This still repeats the
   contract across calls. No examiner cases are requested or supplied.
3. Validate syntax, names and direct dependencies. A truncated or invalid
   component gets one targeted retry. The retry omits the failed source.
4. Combine the functions and product constants in one deterministic module.
   Existing whole-product validation and independent release checks still apply.
   A function checkpoint proves structural validity only.

## Recovery

The worker creates implementation_builds, implementation_components and
implementation_attempts on first use. The manifest is the @manifest checkpoint.
Each completed build also stores a compact semantic snapshot checkpoint for
change-order comparison. The attempt ID joins each call to model_calls. A short
transaction records the attempt result and its validated source together. No
database transaction is held during generation. Keep this database private with
the rest of the workspace.

Re-entering the same build with identical inputs reuses verified checkpoints.
This does not reopen a terminal order. A pending attempt after process death
blocks automatic replay. Reconcile it against model_calls and provider usage
before authorizing any recovery. No automatic reconciliation is implemented.
An assembled candidate that fails behavioral checks still requires intervention.

For a change order, only a matching function from the same client, run and
product's active version is eligible. Semantic change-impact analysis gates
reuse by component, excluding timestamps and version metadata; component
checkpoint fingerprints still verify the exact sliced inputs. Rule values,
precedence, tool schemas, shared constraints, dependency changes and
added/removed rules invalidate conservatively. Missing, corrupt or ambiguous
prior snapshots regenerate without reuse. Each component receives sliced
contract/context data, including components created by subdivision. Manifest
quality and behavioral correctness need real-model testing.

## Local verification and rollback

Run `uv run pytest tests/unit/test_sqlite_implementation.py` with local fixtures.
Before rollout, rehearse an unfamiliar client and the regression scenario with the
real gateway, measure aggregate usage and latency, exercise a worker restart and
verify v1 and a change order through the signed MCP path. Confirm the examiner
blocks a deliberately faulty candidate. Keep graded attempts on hold.

To roll back, finish or stop the isolated rehearsal, unset the switch for future
builds and retain the workspace. Avoid switching modes mid-order. The default
builder ignores the additional tables. No release, deployment or evidence reset
is required.
