# Design: S04 merge guards

## Context
A1 sets six conditions for a merge. A5 lists what must exist first. Today
`verdict/orchestration/deliver.py:261-263` refuses any run that did not end COMPLETE, and
delivery stops at a ready PR. Nothing merges.

## Goals
- Every A5 guard is code with a test that proves it refuses.
- Guards are pure: they take recorded evidence and return refusals. They call no network.
- Each guard family has its own module and test file, so tasks do not collide.

## Non-goals
- Turning automatic merge on.
- Closeout after merge (owned by #1434).
- The trusted review and repair loop (a separate #1436 change).

## Decisions
1. **Fail closed by construction.** Task 1.1 creates all seven guard modules as stubs that
   refuse. A guard that is not built yet blocks merge.
2. **One composer.** `merge_guard.evaluate()` runs a fixed tuple of guards. Later tasks edit
   only their own module and test file.
3. **No submitter.** `merge_submit.py` holds the at-most-once claim and reconcile logic behind
   an injected submitter. The production submitter raises a refusal.
4. **Evidence pairs are exact.** A guard compares the exact reviewed base SHA and the exact
   checked head SHA. Evidence for different pairs is never combined (A1).
5. **Merge is not a delivery method.** The delivery client keeps its no-merge, no-approve,
   no-close and no-label surface (`tests/test_deliver_github_surface.py`).

## Reuse
- `verdict/orchestration/ready_gate.py`: head check and checks poll, extended to read
  effective requirements from branch protection and rulesets.
- `verdict/orchestration/receipt.py:198` `read_complete`: safe read of the run event log.
- `verdict/orchestration/supervisor_admission.py:150`: existing `flock` claim pattern.

## Risks and open questions
- **Origin resolver.** A5 requires one shared resolver owned by delivery. I did not find it.
  Task 2.1 must locate or add it in the delivery component, not in the merge modules.
- **Risk tier source.** I did not find where the tier is recorded. Task 2.6 reads it from
  the approved design record in the #1434 binding.
- **Blocked guards.** 2.3, 2.5, 2.6 and 2.7 need #1434. The same-family check also needs
  #1455. Isolation (2.8) needs #1452.
- **Server-side enforcement.** A1 says polling, a local lock and the head pin cannot supply
  the commit-point guarantee. Code can only refuse when no recorded proof exists.
  The proof itself is an operator demonstration (task 3.2).
