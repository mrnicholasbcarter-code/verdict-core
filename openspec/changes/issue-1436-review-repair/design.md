# Design

## Flow

1. EXECUTE ends with a failed review. If the switch is on, the rejection is repairable and an
   attempt is left, the stage emits `review_rejected` and the story enters REVIEW_REPAIR.
   Otherwise it blocks as it does now.
2. The controller charges `repair_attempts` before dispatch, as it does for CI_REPAIR.
3. The stage resumes the same run. Validated nodes are not rerun. One fixer worker starts from
   the recorded rejected commit, with the approved goals, the approved file scope and the
   findings.
4. The result is committed, verified with the integration checks, and reviewed.
5. PASS emits `repair_completed` and the story goes on to verification. FAIL returns to step 1
   with the new commit. Anything else blocks.

## Repairable

All of these, else block: status FAIL; no lost findings; at least one blocking finding; every
blocking finding names a file in the approved scope; the reviewer route is known and wrote
nothing; the rejected commit still exists; lease and approval are current.

The blocking findings are written to the run directory and their digest goes in the ledger with
the rejected commit. An attempt that cannot reproduce that digest blocks.

## Holds

An attempt blocks the story, keeping every receipt, when the fixer changes nothing, edits
outside the approved scope, fails verification, or the fresh review is not PASS and no attempt
is left. A used-up allowance is a BLOCK (`repair_exhausted`), not a FAILED story, so the step
checks what is left before the controller charges it.

## Review after a repair

It covers the whole diff from the story's base to the new commit. It excludes every route and
family that implemented or fixed. Unlike the first review, it does not fall back to
route-level independence when no other family has capacity: it blocks. A PASS never carries
to another commit.

## Restart

The charge is durable before the worker starts. A crash uses up that attempt. The next owner
takes a new lease fence, discards the partial worktree and starts again from the rejected
commit if an attempt is left.

## Alternative not taken

A repair loop inside the run's integration barrier needs no new story state, but it would need
its own durable accounting and crash recovery beside the controller's. Two places that can
spend the same allowance is the greater risk.

## Security

Findings are model output about untrusted code. The fixer gets them as delimited data with
fixed instructions around them, never as its instructions. The fixer runs with worker
isolation and no delivery or merge credentials. Per-finding disposition is recorded as the
fixer's claim; only the fresh review decides.

## Routing, context and memory

The fixer is chosen by normal admission and ranking under the same spend limits. The route
that rejected is not used as fixer, so it can review again. No memory writes.

## Migration and rollback

Off by default, enabled by `VERDICT_REVIEW_REPAIR=1`. Only rejections recorded with findings
are eligible, so stories already blocked stay blocked. Rollback is turning the switch off. A
story left in REVIEW_REPAIR then blocks with a named reason.

## ADR impact

None. Admission, receipts and delivery invariants are unchanged; independence is stricter for
a repaired result.
