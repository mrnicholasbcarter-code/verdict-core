## Why

A worker attempt was spent on a route whose reply the edit parser rejected (#1591). A model listing, a chat reply or cached health does not show that a route can answer under the contract the worker will use. ETHOS already requires tool proof before dispatch; the runtime did not enforce it per route and executor.

KNOWN: the runtime dispatched a route whose reply failed the edit parser; probes for OpenCode, ACP, Prime and the direct gateway pass offline tests.
INFERRED: a route that answers this small contract is much more likely to complete a worker turn.
NOT AVAILABLE: live results against the operator's gateway.

Risk tier: medium

## What Changes

- Before an attempt is charged, the runtime sends one bounded, no-write probe that exercises the selected executor's real response contract: an `edit` tool call, or a `FILE:` text result for the direct gateway executor.
- A refused route is excluded and the selector picks another. No worktree, dispatch permit or worker attempt is used for it.
- A rate-limit refusal stops the node instead of trying many unproven routes.
- The qualification is bound to the contract digest, route and expiry, and is checked again after a slot wait and at the send boundary.
- Passing and refused probes are both recorded as `preflight` run events.

## Capabilities

### New Capabilities

- `route-preflight`: contract-bound qualification of a worker route before dispatch.

## Impact

`verdict/orchestration/model_preflight.py` (new), `runtime.py`, `executors.py`, `executor_opencode.py`, `acp_executor.py`, `controller_operations.py`, `receipt.py`, `contracts.py`, and `verdict/story_lifecycle/execute_stage.py`. Each worker dispatch now costs one extra small model request on the selected route. Admission rules, ranking and budget ceilings do not change.

## Acceptance criteria

- A route that fails its probe never receives a worker dispatch, worktree or charged attempt.
- A passing probe is recorded before the dispatch it authorizes, with its contract digest and expiry.
- Expired, mismatched or missing proof refuses at the slot and at the send.
- A run in which every route was refused leaves the story's EXECUTE budget unspent.
