## Why

A provider outage and a genuine design defect both used up a story's design attempts. A run of rate limits or truncated replies could end a story whose design was never judged (#1719, #1720, #1722).

KNOWN: every SPECIFY failure stayed charged as a design attempt and blocked the story until an operator resumed it.
KNOWN: the gateway client already reports failures as an HTTP status, a stop reason or its own error token.
INFERRED: most of these failures pass within minutes, so a few spaced retries recover without an operator.
NOT AVAILABLE: live failure rates; the gateway is not reachable from the session that wrote this change.

Risk tier: high (story spend accounting). The operator approved the design in #1722 on 2026-12-30.

## What Changes

- New stories get two extra counters: 5 infrastructure failures and 3 malformed replies.
- When only a provider failed, the design attempt is returned and the matching counter is charged, in one ledger entry.
- The story then tries again by itself, and stops when a counter is used up.
- Stories bound earlier keep their current behaviour.

## Capabilities

### New Capabilities

- `story-recovery-counters`: how provider failures while drafting are charged and retried.

### Modified Capabilities

None.

## Impact

Code: `budget.py`, `controller.py`, `size_policy.py` and `replan.py` in `verdict/story_lifecycle/`, `verdict/orchestration/spec_draft.py`, and the `build-issue` run loop.

Spend: at most 8 more design attempts can start for one story, but its 24 draft calls, 2 drafting hours and 48-hour deadline do not change. Route eligibility and financial caps do not change.

## Acceptance criteria

- Truncated replies, malformed JSON, 429 and timeouts are charged to their own counter; a valid negative review is not.
- A crash before or after the accounting never refunds twice and never adds a retry.
- A story bound without counters keeps its original debit.
