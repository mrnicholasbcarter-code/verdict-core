# Proposal: audit the shortest self-build path (#1433, S01)

## Why

[Issue #1433](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1433) asks which parts of [#1432](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1432) are already wired. A replayable session, a published PR and verified Done are different claims. Treating any one as proof of the others risks duplicate writes and premature closure.

## What Changes

- Submit the [production matrix](../../../docs/plan/epic-1432-preparation/production-matrix.md) and [reuse audit](../../../docs/plan/epic-1432-preparation/reuse-audit.md) for review at `8f4c5192495a69ad5af77b5fc497bd2e0d50f062`.
- Connect their evidence to the [design](design.md), including admission, recovery examples, trust boundaries, dependencies and falsifiable acceptance checks. Use the [checklist](tasks.md) to separate preparation from authorization.
- Add a dated [reconciliation at `391d4b4b`](design.md#reconciliation-at-391d4b4b): rechecked call paths, merge and approval evidence, the #1434/#1435 handover, and supply-chain, diagnostic-secret and restart threats. It records changes since the baseline without replacing the baseline evidence. It is not approved. Independent review is tracked under task 3.1.

## Evidence boundary

- **KNOWN:** The matrix links production callers and tests at the pinned revision. The reuse audit identifies which upstream evidence was available.
- **INFERRED:** The proposed dependency order is the shortest viable path. The three recovery traces illustrate it; they are not executions.
- **NOT AVAILABLE:** Installed end-to-end proof, automatic merge authorization and measured repeatability.

## Acceptance criteria

An independent reader can trace each of the six issue checks through the [checklist](tasks.md), distinguish existing calls from proposed transitions and identify the owner and rejection condition for each remaining gate. Preparation alone cannot authorize dispatch.

## Capabilities

### New Capabilities

- `self-build-s01-shortest-path-audit`: [review criteria for this preparation package](specs/self-build-s01-shortest-path-audit/spec.md).

### Modified Capabilities

None. [Story lifecycle](../story-lifecycle/design.md) owns transitions; its dependencies own their respective contracts.

## Impact

Documentation only. No changes to callers, CLI, schemas, installed main, active specifications, providers, spend, credentials, policy, GitHub state or merge authority. No selection or dispatch. Expected benefit is fewer interventions and less wasted quota per accepted result; measurement belongs to #1438, not this proposal.
