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
