# Planner hints from existing decomposability and ambiguity signals

## Why

The decision-signal call already runs before planning, as stated in `verdict/decision_signals/openjev.py`. The accepted story asks for its decomposability and ambiguity results to become planner hints, to lift first-attempt node results at zero extra calls. This serves the mission of more accepted work per paid dollar: a node that passes first time needs no reassignment.

Risk tier: medium

The code change is small, but it alters planner prompt text whenever hints are active.

## What Changes

- Add a pure, deterministic hint renderer that reads the decision-signal set already obtained for the run.
- Pass its bounded text into planner prompt assembly in `verdict/orchestration/planner.py` as an optional input.
- Emit hints only in ADVISORY mode. In SHADOW mode, or when signals are missing or unusable, the planner prompt stays byte-identical to today's.
- Make no new model, gateway or network call, and no change to event, receipt or signal schemas.
- Leave admission, ranking, plan validation and review unchanged.

## Capabilities

### New Capabilities

- `planner-signal-hints`: renders existing decomposability and ambiguity signals as bounded, advisory planner prompt hints without extra calls.

## Impact

KNOWN:
- `verdict/decision_signals/contracts.py` defines `DecisionSignalSetV1`, rejects unknown signal keys and requires numeric values.
- `verdict/decision_signals/openjev.py` states that its call runs before planning and refers to SHADOW and ADVISORY calls.
- `verdict/orchestration/receipt.py` contains a per-node first-attempt pass rate calculation that considers attempts with a non-local route.
- `verdict/story_lifecycle/replan.py` accepts `decision_signals` events before `run_started`. This change leaves that event unchanged.

INFERRED:
- The signal set can be handed to prompt assembly in process, because it is obtained before planning. The exact caller is not in the snapshot; task 1.2 must confirm it before code is written.
- The AGENTS.md rule that advisory signals may reorder only governs route candidates. Hints do not touch candidates. Approval of this change must explicitly accept that reading.

NOT AVAILABLE:
- The literal decomposability and ambiguity keys, their ranges and their polarity. The design uses no thresholds, and task 1.1 stops the work if the contract does not match the stated assumptions.
- The M0 baseline revision, sample, value and method. MASTER-PLAN.md is not in the snapshot. No baseline value is claimed here, and merge is blocked until the record is supplied.
- Current installed revision, active signal mode and any live pass rate.

## Acceptance Criteria

The issue's acceptance_check, verbatim:

```text
First-attempt node pass rate against M0 baseline.

Refs: MASTER-PLAN.md §2B.
```

- The first-attempt node pass rate measured with hints active is strictly higher than the M0 baseline, using the metric method recorded for M0.
- The measured sample has at least as many eligible nodes as the M0 sample.
- Hint rendering adds zero calls, proven by a call-count test.
- SHADOW, missing and unusable signals leave the planner prompt byte-identical to the no-hint prompt.
- A missing or non-comparable baseline leaves acceptance unproven; it never counts as a pass.
