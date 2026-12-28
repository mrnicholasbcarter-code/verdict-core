# Design: context providers (#1435)

## Context

`build_worker_context` already compiles native retrieval. Optional probes for
code-review-graph, Serena and Hindsight previously returned no client. This
change adds a first-party provider package and binds its output to
`ResearchBasis`.

Issue reference: #1435. Related: #1227 forwarding, ADR-050 Hindsight.

## Goals / Non-Goals

**Goals:**
- Invoke docs, ADR, Hindsight, code intelligence and research providers.
- Tag every hit with the observed repository `source_sha`.
- Redact Hindsight queries before egress.
- Fail open on provider timeout or transport error.
- Disclose L0/L1/L2 slices inside the worker token budget.
- Compile and record node packs through `ResearchBasis`.

**Non-Goals:**
- No new paid spend, no admission change, no Serena client bundle.
- Contradiction withdrawal remains #1247.
- Live installed-main Hindsight proof is post-merge.

## Decisions

- Providers share `ProviderQuery` / `ProviderOutcome` and never raise to the
  worker path.
- Hindsight backends are `local` (default `http://127.0.0.1:8888`), `gcp`
  (`VERDICT_HINDSIGHT_GCP_URL`) and `cloudflare`
  (`VERDICT_HINDSIGHT_CLOUDFLARE_URL`). Optional auth uses
  `VERDICT_HINDSIGHT_TOKEN`, registered in the credential registry.
- Queries are passed through `redact_text` before egress.
- Disclosure starts at L0 and upgrades to L1/L2 while the token budget remains.
- `ResearchBasis.node_pack()` is the story-lifecycle compiler for the same
  stack. `hydrate_with_research_pack` records consumption on the run ledger.

## Risks / Trade-offs

- A live Hindsight call can add latency. The collector bounds each provider
  with a timeout and continues on failure.
- Local docs and ADR scans can miss a relevant file when the query terms are
  too narrow. Required-context paths are always eligible.
- Progressive disclosure can drop L2 detail under a tight budget. L0 titles
  remain so the worker still sees the source.

## Security / trust implications

Provider hits are advisory. Secrets in queries or retrieved text are redacted
before egress or pack assembly. Hindsight tokens are read from the environment
and never copied into `source_uri` or compiled prompts. Untrusted provider
output cannot approve a design, expand file ownership or change policy.

## Routing / context / memory implications

Provider retrieval does not select a route. Context units enter the existing
`ContextPackCompiler` budget. Hindsight is read-only recall; this change does
not write durable memory. Missing optional providers stay named omissions.

## Migration / rollback

No schema change to receipts or `events.jsonl`. Rollback is a revert of
`verdict/providers/` and the worker-context / ResearchBasis wiring. Older
packs remain valid because provider units are additive.

## ADR impact

No new ADR. The change follows ADR-050 (Hindsight is the memory of record)
and ADR-036 (goal-to-receipt orchestration). Advisory context still cannot
override admission.
