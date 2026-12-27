# Supersede an unused plan without resetting the run

## Why

[Design B](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1744#issuecomment-8127817338) was approved by the operator on 2026-12-27. #1745 fixed new planner inputs but normal recovery reuses the existing graph. #1724 reached a preflight block without a worker launch, leaving a real receipt, checkpoint and spent stage attempts.

## What Changes

Offer explicit, one-shot `story clear-block --replan` with a reason. Preserve the original run, evidence, deadlines and spend. Check the approved identity again before normal planning. Record a digest-linked replacement and keep prior node history separate. Reject uncertain dispatch or publication rather than retrying. Neither deleting the old graph nor creating a second run preserves the required proof.

## Capabilities

### Modified Capabilities

- `story-lifecycle`: authorize and recover one pre-worker plan replacement under the existing binding.

## Impact

Story CLI and action, fenced clearance, planning, checkpoint restoration and receipt projection. Ordinary clearance is unchanged. No pilot mutation, approval bypass or new merge authority. See `docs/superpowers/plans/2026-12-27-zero-dispatch-replan.md` for tests and rollout.
