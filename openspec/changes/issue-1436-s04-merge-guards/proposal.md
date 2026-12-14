# Change: S04 merge guards for ADR-052 Amendment 1 (#1436)

## Why
ADR-052 Amendment 1 was accepted on 2026-12-14. Section A5 says Verdict may not merge
until its guards exist and the operator issues a separate signed grant. None of the guards
is built, and no module under `verdict/` calls `gh pr merge`. This change builds the guards
and their refusing tests. It does not enable merge.

## What Changes
- Add `verdict/orchestration/merge_guard.py`: one `evaluate()` that runs every guard and
  returns the refusals. Unknown, unreadable or ambiguous evidence is a refusal.
- Add seven guard modules (`merge_origin`, `merge_trust`, `merge_binding`, `merge_checks`,
  `merge_review`, `merge_scope`, `merge_submit`), each with its own test file.
- Reuse the head check and checks poll in `verdict/orchestration/ready_gate.py`.
- Keep the delivery client's no-merge surface and extend its test.

## Not in this change
- No production code path submits a merge. The only submitter refuses.
- The enable switch defaults to off and no task flips it.
- No label writes, no `--admin`, no GitHub auto-merge flag.
- The operator's signed grant and the A6 enablement steps are a later, separate change.

## Impact
- New capability spec: `merge-guards`.
- Code: `verdict/orchestration/merge_*.py` (new), `ready_gate.py` (extended).
- Depends on open stories: #1434 (run ledger), #1455 (author model family), #1452 (containment).
- Risk tier: high. This is a slow-lane change and needs operator approval before any build.
