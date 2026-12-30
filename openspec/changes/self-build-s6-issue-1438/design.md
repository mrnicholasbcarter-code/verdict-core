# Design: S06 proof runner, metrics, and fault harness

## Context

S06 on `main` had evidence that the proof CLI, ten metrics, and four named faults were missing. The production self-build path is `verdict story run`, not a non-existent `orchestrate --lifecycle` flag. This change adds the missing S06 machinery on that path.

## Goals / Non-Goals

Goals:
- Provide `SelfBuildProof` and `verdict self-build-proof`.
- Compute the ten S06 metrics from recorded evidence.
- Inject and label the four S06 faults with real process, environment, and port effects.
- Refuse unauthorized merge and label assisted runs.

Non-Goals:
- Live consecutive real-story proof on installed main.
- Automatic merge or any change to ADR-052 authority.
- Replacing generic `FaultInjectingExecutor` chaos kinds.

## Decisions

1. **Production command path.** The runner calls doctor, then `story-run`, then closeout status. It never supplies a DAG or route scope.
2. **Fail closed metrics.** Missing `issue_created_at` or intervention counts raise. Missing ready/merge/done timestamps or token usage yield `null` plus a reason.
3. **Real fault harness.** `planner_timeout` and `worker_crash` SIGKILL a real pid. `ci_failure` sets `VERDICT_S06_CI_FAILURE=1`. `network_partition` binds the serve port. Orchestrate proof-mode wraps planner/worker executors and can arm CI/port faults for the run.
4. **Autonomous claim.** `interventions_manual == 0`, no supplied graph or scope, recorded authorized approvals, and fault labels when a fault was requested.
5. **Merge.** `refuse_unauthorized_merge` is the default. This runner does not call `gh pr merge`.

## Risks / Trade-offs

- Process-level fault drills prove the harness; they are not a live planner or worker crash inside a paid story run.
- Null merge/done metrics are expected until an operator-authorized merge and closeout complete.
- Binding port 8000 for `network_partition` fails closed if the port cannot be occupied.

## Security / trust implications

The runner reads GitHub issues and local Verdict state. It does not merge, label, or close issues. Fault injection is opt-in and labeled. Evidence is written under the caller-chosen output directory. Secrets in `gh` errors are redacted.

## Routing / context / memory implications

No admission or ranking change. Measurements are recorded for later comparison. Hindsight is not given operational authority.

## Migration / rollback

No state-file migration. Rollback removes the new CLI command and S06 modules. Existing receipts without `fault_type` stay valid.

## ADR impact

ADR-052 merge authority is unchanged: the proof runner refuses unauthorized merge. ADR-0001 admission invariants are unchanged.
