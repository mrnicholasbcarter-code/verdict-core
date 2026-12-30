# Research-stage bench (RS1)

**Ticket:** #1246 (story RS1). **Operator decision 4:** research can be delegated to cheaper models and synthesised into context packs, so implementation models do not spend usage looking things up.

## Why

Today a worker node gets a retrieval-only pack (`build_worker_context`). Whether a
research stage makes better packs is unknown. Cheap researchers mis-cite (N43), a
bigger pack can look better only because it is bigger (N25), and free routes do
well only at bounded read-only work (N47).

KNOWN: FU1's fusion planner never landed the task-set, arm-runner and comparison
parts. Those parts now live in `verdict/bench_harness.py` and RS1 imports them.
INFERRED: a three-arm bench graded by verified passes can decide whether research
enters the runtime.
NOT AVAILABLE: the live ~6-task run and the operator decision.

## What Changes

- Add `verdict bench research-pack` with arms A (today's pack), B (free researchers
  plus synthesis) and C (arm A padded to arm B's size).
- Require a stop-rule file before any run. Embed its SHA-256 in the report.
- Record the closed-story task set and selection criteria.
- Change no `verdict orchestrate` pack path.

## Capabilities

### New Capabilities

- `research-stage-bench`: three-arm research pack bench graded by verified passes.

## Impact

No runtime pack change. No parallel writers (N41). Nothing enters the runtime
before about 20 tasks and an operator decision.

## Acceptance criteria

- The bench refuses to run without a parseable stop rule and makes no model call.
- Researchers are read-only; uncited findings are dropped; failed citations count.
- Arm C is a deterministic size control.
- The report lists the five metrics per arm.
- Orchestrate still builds the existing retrieval-only pack unless PK1 slicing applies.
