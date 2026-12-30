# Zero-dispatch replan implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let an operator replace an unsuitable plan once after a proven pre-worker block without resetting the run or invalidating its evidence.

**Architecture:** Extend the existing fenced clearance and PLAN paths, not the state machine's authority. Preserve historical evidence under the same run, and use a digest-linked generation boundary to distinguish old node history from current work. Keep global accounting across both generations.

**Tech Stack:** Python, pytest, existing lifecycle ledger, checked filesystem and receipt verifier. No new dependency.

**Spec:** [Approved design B](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1744#issuecomment-8127817338), `openspec/changes/zero-dispatch-replan/specs/story-lifecycle/spec.md`.

## Global Constraints

- Base `fef56380`, branch `fix/1744-zero-dispatch-replan`. No pilot edits, live replay, hand-authored DAG, fresh story, debt forgiveness, deadline extension or approval bypass.
- Preserve ordinary `clear-block` and PLAN reuse. Keep the approved revision, intake decision, binding, exclusive writer, execution base, controls and cumulative spend. Missing or inconsistent proof blocks.
- Use isolated `VERDICT_HOME`, synthetic fixtures and project Python. Never write to a real proof bundle.

## Review Focus

1. A preflight failure in a receipt can look like a worker attempt; require positive evidence, not a counter alone.
2. Concurrent clearance, stale approval, a changed intake or an expired budget must not authorize work.
3. An interrupted planner invocation must never be repeated on ambiguous evidence.
4. New node IDs and reused names must not inherit the old checkpoint or receipt results.
5. Mutation of archived evidence, the old event prefix or the link to the new graph must fail verification.

---

### Task 1: Prove and record operator intent

**Files:** `verdict/commands/{parsers_story,dispatch}.py`, `verdict/actions/registry.py`, `verdict/story_lifecycle/{controller,machine,replan}.py`, `tests/test_story_clear_block.py`, `tests/test_story_replan.py` (new helper module `replan.py` and focused test file).

**Interface:** Add keyword `replan: bool = False` to `clear_block`; forward `--replan` only on `story clear-block`. A nonblank reason remains required. Do not interpret arbitrary strings as true.

- [ ] Add `test_only_proven_preflight_block_allows_replan`. Build a real isolated ledger, binding, graph, pristine checkpoint and verifiable BLOCKED receipt with a terminal eligibility failure and no dispatch. Assert one clear transition to INTAKE, no planner or executor call, and unchanged budget/deadline. Parameterize missing, torn, symlinked or inconsistent evidence, stale decision, missing approval identity, live writer, raced requests, worker events/artifacts, meaningful node state, unmatched debit/intent, completion, publication, exhausted budget and deadline: assert no authorization.
- [ ] Run `python -m pytest -q tests/test_story_clear_block.py tests/test_story_replan.py`; confirm the option or keyword is unsupported before implementing it.
- [ ] Validate under `StoryLease` against the exact binding and checked intake. Cross-check every EXECUTE debit/outcome, recorded plan digest, execution base, event sequence, non-repair receipt verification and checkpoint. Require affirmative terminal preflight-only evidence. Bind the one-shot request to the original plan, evidence digests and approved identity in the fenced `CLEAR_BLOCK` transition. Preserve ordinary transition fields when absent.
- [ ] Rerun both files and `tests/test_story_lifecycle_machine.py`; require all passing. Commit `feat(story): authorize a proven pre-dispatch replan` with tests and OpenSpec delta. Do not publish an intermediate branch.

### Task 2: Publish a single verified replacement

**Files:** `verdict/story_lifecycle/{plan_stage,replan,lease}.py`, `tests/test_story_plan_stage.py`, `tests/test_story_replan.py`.

**Interface:** Keep `make_plan_port` and `_fresh_approval` signatures. Use the existing `StageLedger.append(..., output=...)` through `StoryLease.append(..., *, output: bytes | None = None)` if needed to commit evidence before publishing an active graph.

- [ ] Add `test_replan_consumes_authorization_once` and `test_replan_crash_boundaries`: assert old evidence remains independently verifiable, normal PLAN spend increments once, design drift blocks before planner invocation, ordinary resume never replans, and planner calls stay at most one across interruptions before/after invocation, durable result, graph publication and transition.
- [ ] Run `python -m pytest -q tests/test_story_plan_stage.py tests/test_story_replan.py -k replan`; expect stale graph reuse or missing interruption handling.
- [ ] Revalidate the pending identity and fresh approval against the original base. Preserve exact graph, receipt, checkpoint reference and event prefix before mutation. Record a fenced started marker before invoking the normal approved planner. Stage a validated replacement with old/new digests, then publish atomically and durably in the same run. Recover only a matching durable result; fail closed on uncertain invocation, partial evidence or competing publication. Never reset debits or redraft.
- [ ] Rerun both files plus `tests/test_story_lifecycle_lease.py` and `tests/test_story_lifecycle_budget_integration.py`. Require all passing. Commit `feat(story): publish one digest-linked replacement plan`.

### Task 3: Separate old node evidence from current execution

**Files:** `verdict/story_lifecycle/{execute_stage,checkpoint,replan}.py`, `verdict/orchestration/receipt.py`, `tests/test_story_replan.py`, `tests/test_orch_receipt.py`, `tests/test_story_execute_stage.py`.

**Interfaces:** Preserve `verify_run_receipt(run_dir, *, repair=False)` and `restore_checkpoint(...)`. Bind the event boundary to the recorded graph transition; verify old evidence rather than trusting a mutable marker.

- [ ] Add `test_replanned_checkpoint_and_receipt_isolation` for changed and reused IDs, a second normal resume and tampered archives. Assert current node projections exclude prior failures, both receipts verify independently, the entire event stream remains digest-bound, and supervisor, control, budget and deadline state survive. Assert legacy receipt behavior is unchanged without a replacement.
- [ ] Run `python -m pytest -q tests/test_story_replan.py tests/test_orch_receipt.py tests/test_story_execute_stage.py -k replan`. Confirm old checkpoint mismatch or leaked failure before the fix.
- [ ] Use only the current generation for node restoration and event projection. Restore global state from the full verified ledger. Refuse ambiguous or corrupt generations, including altered event prefixes, and retain ordinary checkpoint strictness after publication.
- [ ] Rerun all task files plus `tests/test_orch_checkpoint_restore.py`, `tests/test_story_lifecycle_checkpoint_budget.py` and `tests/test_story_verify_stage.py`. Run `python scripts/check_lint_gates.py --base origin/main` on the finished branch and `git diff --check`. Require zero failures. Commit `fix(story): isolate node evidence across verified plans` with completed tasks.

Run clean-tree `vgate`, independent exact-head cross-family review and CI. After authorized merge, verify installed acceptance and read-only pilot evidence and deadline again before considering any separately authorized operator action. Never use the real pilot as a fixture.
