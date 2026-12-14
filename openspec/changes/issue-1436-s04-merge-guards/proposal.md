# Change: S04 merge guards for ADR-052 Amendment 1 (#1436)

## Why
ADR-052 Amendment 1 was accepted on 2026-12-14. Section A5 says Verdict may not merge
until its guards exist and the operator issues a separate signed grant. None of the guards
is built, and no module under `verdict/` calls `gh pr merge`. This change builds the guards
and their refusing tests. It does not enable merge.

## What Changes
- Add `verdict/orchestration/merge_guard.py`: one `evaluate()` that runs every guard and
  returns the refusals. Unknown, unreadable or ambiguous evidence is a refusal.
- Add eight guard modules (`merge_origin`, `merge_trust`, `merge_binding`, `merge_checks`,
  `merge_review`, `merge_scope`, `merge_isolation`, `merge_submit`), each with its own test file.
- Reuse the head check and checks poll in `verdict/orchestration/ready_gate.py`.
- Keep the delivery client's no-merge surface and extend its test.

## Not in this change
- No production code path submits a merge. The only submitter refuses.
- The enable switch defaults to off and no task flips it.
- No label writes, no `--admin`, no GitHub auto-merge flag.
- The operator's signed grant and the A6 enablement steps are a later, separate change.

## Capabilities

### New Capabilities

- `merge-guards`: refusing guards for ADR-052 A5; no merge is submitted.

## Impact
- New capability spec: `merge-guards`.
- Code: `verdict/orchestration/merge_*.py` (new), `ready_gate.py` (extended).
- Depends on open stories: #1434 (run ledger), #1455 (author model family), #1452 (containment).
- Risk tier: high. This is a slow-lane change and needs operator approval before any build.

## Evidence boundary
- **KNOWN** (read 2026-12-14): ADR-052 Amendment 1 is Accepted on main (PR #1563). No module under `verdict/` runs `gh pr merge`.
- **INFERRED:** the guards can reuse the head pin and checks poll in `ready_gate.py`; the origin resolver and risk-tier source were not located and must be found by tasks 2.1 and 2.6.
- **NOT AVAILABLE:** server-side proof that the head pin holds at the merge commit point; that is an operator demonstration (task 3.2).

## Acceptance criteria

- Every A5 guard has one task in `tasks.md` naming the test that proves the guard refuses (see that file).
- No task submits a merge, adds `gh pr merge` to any module, or enables `merge:auto`; a test asserts the merge call site is absent.
- Each task lands as one pull request with a disjoint file scope, reviewed by a different model family, with vgate and exact-head CI.
