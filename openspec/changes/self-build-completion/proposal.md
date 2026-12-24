# Proposal: finish Verdict builds Verdict (#1432)

## Why

The installed entry point exists but stops at SPECIFY. Merged components, a local passing suite and an assisted PR have repeatedly been mistaken for a working workflow. A new session needs one verifiable next step, not another architecture investigation.

## What Changes

- Define one completion contract across the existing stage OpenSpecs and the `self-build` GitHub queue. Keep one implementation owner per effect and one issue per independently useful result.
- Specify the missing cross-stage tests for provenance, restart, exact-head authority, installed closeout and repeatability. Record negative results and the resumption protocol in [the design](design.md) and [work queue](tasks.md).
- Keep individual changes authoritative for their implementation. This coordination delta does not enable a service, grant a GitHub permission, loosen a guard, change policy, or claim completion.

## Impact

Refs #1432, #1433, #1434, #1435, #1436, #1437, #1438, #1270, #1271, #1272, #1383 and #1633. Risk tier: high for eventual autonomous effects; this PR is design and planning only. No new dependency, model pin, parallel orchestrator or standing spend.

## Evidence boundary

KNOWN: the baseline and installed diagnostic below. INFERRED: the shortest order between outstanding tasks. NOT AVAILABLE: autonomous issue-to-Done proof, authorization for new writes, or a measured completion date. Recheck GitHub and main before acting.

## Capabilities

### New Capabilities

- `self-build-completion`: cross-stage resumption, authority boundaries and installed acceptance for #1432. No existing stage contract is replaced.

## Acceptance Criteria

- A fresh worker can identify the first blocker, existing work, exact evidence and authority limits from GitHub without prior chat.
- Interrupted publication never duplicates an effect; incomplete or stale trust cannot authorize a merge.
- Installed consecutive-story proof satisfies the scenarios in [the delta](specs/self-build-completion/spec.md) and every applicable DoD gate.
