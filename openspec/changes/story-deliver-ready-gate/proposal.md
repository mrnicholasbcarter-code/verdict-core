# Run the delivery ready gate in the story lifecycle

Refs #1557.

## Why

The production story DELIVER stage currently skips the delivery ready gate. It publishes a draft PR without producing `delivery-ready-evidence.json`, so READY cannot satisfy its evidence requirements and the durable lifecycle holds indefinitely.

## What Changes

- Run the existing `deliver_run` ready-gate path from the story DELIVER stage.
- Treat a delivery whose ready gate did not pass as a blocked lifecycle stage.
- Preserve at-most-once delivery behavior by reconciling an already-published delivery record, including its ready state, without dispatching publication again.

## Capabilities

### New Capabilities

- `story-lifecycle-delivery`: require a passed ready gate before the story lifecycle proceeds from DELIVER.

## Impact

This changes `verdict/story_lifecycle/deliver_stage.py` and the lifecycle delivery/consumer tests. The existing delivery service remains the sole implementation of cross-family review, exact-head CI, `gh pr ready`, and ready evidence persistence.

## Evidence boundary

- **KNOWN:** `deliver_run` runs its existing PR ready gate when `run_ready_gate=True`; it writes ready evidence through that gate path and records the ready outcome. The DELIVER stage currently passes `False` and does not preserve the observed ready state during reconciliation.
- **INFERRED:** enabling the existing gate and blocking unready outcomes closes the DELIVER→READY deadlock without duplicating gate logic.
- **NOT AVAILABLE:** this change does not run against live GitHub; injected delivery fakes cover the lifecycle behavior.

## Acceptance criteria

- DELIVER requests `run_ready_gate=True` and proceeds only when the delivery service reports `ready=True`.
- A failed or unproven ready gate blocks DELIVER, preserving the service's ready-gate reason when supplied.
- An interrupted delivery with a persisted ready delivery record reconciles as ready without a second delivery dispatch.
- Lifecycle consumer tests, strict OpenSpec validation, and repository quality gates pass.
