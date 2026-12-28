# Supersede an unused plan without resetting the run

## Why

[Design B](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1744#issuecomment-8127817338) was approved by the operator on 2026-12-27. #1745 fixed new planner inputs but normal recovery reuses the existing graph. #1724 reached a preflight block without a worker launch, leaving a real receipt, checkpoint and spent stage attempts.

## Evidence boundary

- KNOWN: #1745 fixed new planner inputs while normal recovery reuses the existing graph. #1724 reached a preflight block without a worker launch, leaving a receipt, checkpoint and spent stage attempts. Synthetic fixtures exercise clearance, single linked replacement, interruption recovery and node isolation.
- INFERRED: Recording a fenced, digest-linked replacement under the existing run preserves verifiable history without resetting accounting, deadlines or approvals.
- NOT AVAILABLE: Post-merge installed acceptance verification and a fresh read-only check of the real pilot state and deadline before any separately authorized operator action.

## What Changes

Offer explicit, one-shot `story clear-block --replan` with a reason. Preserve the original run, evidence, deadlines and spend. Check the approved identity again before normal planning. Record a digest-linked replacement and keep prior node history separate. Reject uncertain dispatch or publication rather than retrying. Neither deleting the old graph nor creating a second run preserves the required proof.

## Capabilities

### Modified Capabilities

- `story-lifecycle`: authorize and recover one pre-worker plan replacement under the existing binding.

## Acceptance criteria

- Require a nonblank reason, exclusive lease, matching binding and affirmative terminal pre-worker-only evidence before recording one fenced authorization; preserve ordinary `clear-block` and graph reuse without `--replan`.
- Recheck pinned approval without redrafting or repinning, preserve the prior graph, receipt, checkpoint reference and event prefix as independently verifiable evidence, debit normally and publish at most one digest-linked replacement without repeating uncertain planner invocations.
- Isolate current node projections and checkpoint restoration to the current verified generation while keeping the full event stream digest-bound and preserving cumulative spend, controls, supervisor state and deadlines; block on tampered or ambiguous evidence.

## Impact

Story CLI and action, fenced clearance, planning, checkpoint restoration and receipt projection. Ordinary clearance is unchanged. No pilot mutation, approval bypass or new merge authority. See `docs/superpowers/plans/2026-12-27-zero-dispatch-replan.md` for tests and rollout.
