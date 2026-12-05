# ADR-055: Model admission blocks all review routes except one

**Status:** Proposed (operator decision needed)
**Date:** 2026-12-05
**Deciders:** Operator

## Context

Verdict's review admission (`verdict choose --task-class review --requires tools,code`) rejects every explicitly named model route and selects only one route when no model is specified.

Observed results (installed Verdict `6ffdfab1`, against live OmniRoute at `http://127.0.0.1:20128`):

| Model / invocation | Result | Selected route |
|---|---|---|
| `--model cx/gpt-6-luna` | `explicit_model_ineligible` | None |
| `--model agy/gemini-3.8-flash-high` | `explicit_model_ineligible` | None |
| No model specified | one route selected | `kilocode/baidu/ernie-5.5-flash-preview:free` |

Funnel for unspecified review (4346 discovered routes):

| Stage | Count |
|---|---|
| DISCOVERED | 4346 |
| ENTITLED | 3414 |
| HEALTHY | 44 |
| SELECTED | 1 |
| TASK_ELIGIBLE | 27 |

Rejection categories observed across routes:
- `admission:opaque_route` (67)
- `admission:connection_status:unavailable` (400+)
- `admission:no_connection_evidence` (861+)
- `admission:payment_required` (24–25)
- `admission:catalog_stale` (26)
- `admission:not_found` (5)
- `admission:insufficient_context` (107+)
- `admission:missing_capability:tools` (308+)
- `admission:outside_route_filter` (2904+)
- `session_evidence_insufficient` (1)

## Impact

- `verdict orchestrate` review cannot complete for `cx/gpt-6-luna`, `agy/gemini-3.8-flash-high`, or any other operator-named model.
- #1460 installed-main delivery acceptance is blocked: no live orchestrate run can pass the review gate.
- Cross-model review pause (operator decision, 2026-12-05) remains in effect until this is resolved.

## Decision

Proposed: treat this as a Verdict admission defect. The admission ladder should not reject every named review route; it should either admit them with clear evidence or surface the specific missing evidence per route.

## Consequences

- #1460 story closeout cannot proceed until the review gate is unblocked.
- Cross-family review stays paused for ordinary project work.
- The one admitted route (`kilocode/baidu/ernie-5.5-flash-preview:free`) is not an acceptable long-term substitute for operator-named review models.

## Open questions for diagnosis

1. Which gate rejects `cx/gpt-6-luna` first: catalog staleness, connection evidence, tool proof, or session evidence?
2. Is the route absent from OmniRoute's catalog, present but unhealthy, or present and healthy but lacking recorded session evidence?
3. Does `session_evidence_insufficient` mean no successful task execution was ever recorded for review on this route — a bootstrap paradox for new routes?
4. Is `kilocode/baidu/ernie-5.5-flash-preview:free` the only route with all four proofs, indicating the evidence requirements are too strict for review?

## Diagnosis (resolved 2026-12-05) and the fixes that landed

The review path had three separate defects, all fixed and installed, all verified live:

- **Passport TTL mismatch.** `skipped_fresh` in the screen used the 24h health-cache agentic
  TTL while `choose`/dispatch read a 6h passport with a 10-minute permit window, so a route was
  skipped as "fresh" for 18 of every 24 hours while its passport was dead. Fixed in
  `e4647551`: the screen now also requires a live passport before `skipped_fresh`.
- **Review bootstrap paradox.** No route could pass review because a clean review was never
  recorded as proof of itself. Fixed in `61ceabba`: a clean OCR review mints `review_pass`
  session evidence for the route.
- **Stale session veto.** `session_evidence_insufficient` rejected any route below a 0.5
  14-day score even when its only failure was older than the 7-day window and it held a fresh
  passport and a fresh probe pass. Fixed in `3171273c`: only a recent (7-day) failure vetoes.

Verified on installed main `d6bb362a`: `nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b`,
`codex/gpt-6-luna`, and `codex/gpt-6.2-sol` all probe PASS and admit for review.

Screen fairness and pacing were the 429 storm's cause and are fixed: least-recently-probed
ordering, 12s provider-chunk pause, and large wall-bounded caps (`08ddbec9`, `ff1e8212`), with
discovery given the same `DISCOVERY_PROBE_PAUSE_S` pause.

## Still open: the worker layer (blocks #1460 live acceptance)

Live `verdict orchestrate` on installed main now clears review admission but blocks at the
**worker** layer:

- Attempt 1 dispatched `codestral/codestral-latest`; `verdict serve` denied it
  `serve_denied:provider_unhealthy`.
- The reroute then failed closed with `pool_exhausted`: "2180 free route(s) have no recorded
  tool-use (agentic) check", even though 57 routes are tool-proven in the health cache.

Two defects remain, out of scope for the admission fix:

1. **Reroute pool far smaller than the tool-proven set.** After one routed denial the worker
   selector sees a pool that excludes the 57 tool-proven routes instead of choosing among
   them. The evidence string counts 2,180 unproven free routes but the proven ones are not
   being selected — the worker eligibility/reroute path is narrower than `choose --task-class
   review`.
2. **`unmapped` for the worker, by policy.** The models.dev map (`verdict/data/
   omniroute_models_dev_map.json`) has only 2 explicit entries; its note says "Do not
   fuzzy-match", so every other route is a correct `unmapped` drop for worker dispatch. This
   is intended (BOD-100), not a bug — the worker path is deliberately gated to explicitly
   mapped models, so the effective worker pool is small by design.

Related: `_attempts_for_pool` (`b7944873`) was meant to scale attempts with the pool but
returned 4 in the live run because `selector.routes()` did not return the full inventory at
policy-build time; it needs the discovered count passed explicitly from `fetch_inventory`, not
read off the selector. Filed as a follow-up.

