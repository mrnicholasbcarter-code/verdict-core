# Proposal: production context providers (#1435)

## Why

Worker packs already compile native code and docs facts, but Verdict does not
invoke a versioned provider stack for ADRs, live Hindsight, code intelligence
or settled research. Issue #1435 requires those providers to run, tag every
hit with `source_sha`, redact queries before egress, fail open on timeout, and
disclose L0/L1/L2 slices inside the worker token budget.

KNOWN: `verdict/orchestration/worker_context.py` compiles native retrieval and
records named omissions for absent code-review-graph, Serena and Hindsight
clients. `ResearchBasis.record_context_consumption()` already binds a pack
digest to a story ledger.

INFERRED: wiring a first-party provider package into `build_worker_context`
and `ResearchBasis.node_pack()` will make those facts reach the worker prompt
without changing admission.

NOT AVAILABLE: live installed-main proof that Hindsight recall is invoked on
the operator host. That check is post-merge.

## What Changes

- Add `verdict/providers/` with docs, ADR, Hindsight (local/GCP/Cloudflare),
  code intelligence and research providers.
- Compile disclosed units through `ResearchBasis.node_pack()` and record
  consumption with `ResearchBasis.record_context_consumption()`.
- Keep provider failures as named omissions. Advisory memory never changes
  admission or policy.

## Capabilities

### New Capabilities

- `context-providers`: docs, ADR, Hindsight, code intelligence and research
  providers with `source_sha` tagging, pre-egress redaction, fail-open
  timeouts and L0/L1/L2 disclosure.

### Modified Capabilities

- `orchestration.worker-context`: worker packs include disclosed provider
  units and keep provider failures as named omissions.
- `story-lifecycle-research-basis`: `ResearchBasis.node_pack()` compiles the
  provider stack for a node.

## Impact

- **Admission invariants**: provider hits are advisory context. They never
  change admission, ranking or the execution-path authority.
- **Receipt binding**: consumption receipts bind the pack digest. Provider
  output does not enter `events.jsonl`.
- **Secrets**: Hindsight queries are redacted before egress. Tokens stay in
  environment variables and are never written to packs.
- **Timeouts**: a slow or missing provider becomes a named omission. The
  worker pack still builds.

## Acceptance criteria

- Each provider returns cited hits or a named gap.
- Hindsight redacts the query before the HTTP body is sent.
- Timeouts fail open.
- Every hit carries `source_sha`.
- Disclosure stays inside the token budget.
- `node_pack` and `record_context_consumption` are production-wired. Not met:
  `node_pack` is wired in tests only; the production caller is missing.
- Focused pytest, ruff, strict mypy and the reachability ratchet pass.
- (post-merge) Live Hindsight recall is invoked on installed main and the
  consumed pack digest is recorded.
