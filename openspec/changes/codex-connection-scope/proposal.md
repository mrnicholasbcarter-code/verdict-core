# Scope Codex cooldowns to selectable accounts

## Why

[Design A](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1724#issuecomment-8127816923) was approved by the operator on 2026-12-27. #1724 exposed an incorrect provider-wide exclusion. OmniRoute 3.8.56 separates normal and Spark quota buckets per account. Verdict can reject both when one is cooling. The original live key is unknown; the scope error is reproducible offline.

## Evidence boundary

- KNOWN: The gateway distinguishes Codex and Spark windows per connection. Sanitized fixtures reproduce the incorrect exclusion.
- INFERRED: A scope mismatch could explain the original denial.
- NOT AVAILABLE: The original live cooldown key and a fresh live mixed-window observation.

## What Changes

Share the applicable set across admission, eligibility and launch. Do not replace the current veto with a simple all-accounts check: the account with quota might also be the one that is cooling. Retain hard blocks and require compatible gateway choices. No new fallback system or paid route authority.

## Capabilities

### Modified Capabilities

- `verified-model-projection`: enforce connection-scoped availability consistently through dispatch.

## Acceptance criteria

- Respect bindings, bucket isolation, hard denials and wider restrictions in either connection order. Report the first safe recovery across viable paths.
- Never combine quota, authorization or billing across incompatible accounts. Revoke a rescued selection before dispatch if supporting evidence is lost.

## Impact

Admission, sanitized evidence, eligibility and dispatch revalidation. Preserve the quota semantics of #1416 and existing ranking order. The implementation plan and acceptance tests are in `docs/superpowers/plans/2026-12-27-codex-connection-scope.md`.
