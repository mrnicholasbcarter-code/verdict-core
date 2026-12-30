# Global pack and per-node slicing (PK1)

## Why

Workers today each retrieve their own pack. Research is repeated per node, and a
later node cannot reuse a cited fact another node already needed. PK1 (#1247)
stores one cited pack per run and cuts each node's pack from it.

KNOWN: `ResearchPack` already binds a node pack to repo SHA and source revisions.
KNOWN: `build_worker_context` is today's retrieval-only pack.
INFERRED: a deterministic scope match can slice a run pack without a frontier call.
NOT AVAILABLE: RS1 live lift; this change builds the global pack from today's retrieval.

## What Changes

- Store one cited global pack per run, bound to repo SHA and source revisions.
- Slice each node pack as shared core plus scope-matched items. No frontier call.
- Refresh or drop items whose source changed. Never serve stale content.
- Withdraw an item contradicted by a later verified result.
- Attribute misses as slicing misses or research misses on the receipt.
- Keep the existing 4096-token cap in `build_worker_context`. Pack budget still
  follows `ContextPlan` when a candidate window is known.

## Capabilities

### New Capabilities

- `global-pack-slicing`: one cited pack per run, deterministic per-node slices,
  staleness refresh or drop, contradiction withdrawal, and miss attribution.

### Modified Capabilities

- `worker-context`: hydration may project a node slice of the run pack.

## Impact

Admission, spend and route selection are unchanged. Packs stay advisory.
The research-stage bench (RS1) still does not change orchestrate by itself.

## Acceptance criteria

- The stored pack has cited items, scope tags, repo SHA and source revisions.
- A node slice is deterministic and makes no model call.
- A changed source is refreshed or dropped.
- A contradicted item is withdrawn for remaining nodes.
- The receipt records slicing-miss and research-miss counts.
