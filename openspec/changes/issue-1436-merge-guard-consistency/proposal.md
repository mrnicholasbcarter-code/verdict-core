## Why

The merge guards of ADR-052 A5 could never allow a merge, even with complete evidence: the function that runs them rejected the fields its own guards need. They also had three gaps against the accepted text (#1436).

KNOWN: each guard checked only its own fields, so a signature for one pull request could stand beside the checks of another.
KNOWN: a skipped or neutral required check counted as green, which A1.5 forbids.
KNOWN: nothing asked for the proof that GitHub blocks a merge when the base moves (A5).
KNOWN: Amendment 2 removed the three-ready-runs condition, but the code still had it.
INFERRED: no run was affected, because nothing in Verdict merges and the switch is off.
NOT AVAILABLE: that proof itself. It is an operator step.

Risk tier: high. It changes the merge guards. No merge becomes possible.

## What Changes

- The guards accept complete evidence and refuse evidence about different merges.
- Only a successful required check is green.
- A merge needs recorded proof of server-side enforcement.
- The first delivery no longer waits for three earlier ready runs.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `merge-guards`: how the guards are combined, and the points above.

## Impact

Code: `verdict/orchestration/merge_guard.py`. The only production caller passes no policy, so its answer stays "switch off".

## Acceptance criteria

- Complete, consistent evidence passes with the switch on, and every missing field refuses.
- With the switch off, complete evidence is refused.
