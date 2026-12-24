# Tasks: Verdict builds Verdict Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Move from the verified SPECIFY stop to repeatable installed issue-to-Done proof, preserving interrupted work.

**Architecture:** Compose the existing lifecycle, DAG, delivery and closeout ports. This is an acceptance index, not a combined implementation PR. Follow the detailed task steps and interfaces in each referenced change, recording evidence on that story.

**Tech Stack:** Python, pytest, git, GitHub CLI, OpenSpec, installed Verdict, OmniRoute and independent OCR.

**Spec:** [Completion scenarios](specs/self-build-completion/spec.md) · [design and resume procedure](design.md) · [live index](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1432#issuecomment-8034124011)

## Global Constraints

Use the locked environment. One issue and branch per independently reviewable change. Require an observed failing regression, minimal change, focused green run, full applicable CI and a commit with the issue reference. Never tick a parent task based on a worker report. Preserve the older stage task IDs and link their evidence. No untrusted issue text as commands. No bypass, new paid spend or authority from this plan.

## Review Focus

- #1633: valid structure rejected before a single planner attempt; retain negative placeholder coverage.
- #1271: newer intake or changed design between verification and dispatch; send nothing.
- #1383: remote success with a lost response; reconcile without duplicate writes.
- #1436: stale SHA or incomplete independent coverage; refuse submission.
- #1437: green CI with no fresh non-author evidence; remain waiting.

## 1. Delivery slices

The order below prioritizes unblocking; parallel tracks are explicit. For each target run `python -m pytest -q` with the listed Python test paths (omit annotations). For #1433 run the link checker directly. Stage checks are not post-merge proof.

- [ ] 1.1 [#1633: P0 · Restore installed planning](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1633#issuecomment-8034116474) · [stage tasks](../story-spec-drafting/tasks.md). Start here. Reproduce before retrying any model.
  - **Files:** verdict/openspec_lifecycle.py; openspec/changes/story-spec-drafting/design.md.
  - **Regression targets:** tests/test_openspec_placeholder.py.
  - **Work:** Run the actual placeholder check against the active change. Keep a negative empty Decisions fixture. Explain why the standalone validator passes but runtime rejects it. Supply a substantive Decisions summary if that is the only missing content; never turn off the check.
  - **Verify:** Record the next installed planner event, or a distinct downstream refusal, with zero placeholder errors. Keep conformance mandatory; a new error is not a completed build.

- [ ] 1.2 [#1271: P0 · Replace the missing SPECIFY port](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1271#issuecomment-8034117181) · [stage tasks](../story-spec-drafting/tasks.md). After #1633 for installed planning; use #1270 and #1434 interfaces.
  - **Files:** verdict/intake.py; verdict/intake_record.py; verdict/orchestration/spec_draft*.py (new); verdict/story_lifecycle/controller.py; verdict/story_run.py.
  - **Regression targets:** tests/test_spec_draft_state.py (new), tests/test_build_issue_intake.py, tests/test_story_run.py.
  - **Work:** Tasks 1.1–1.5: typed outcomes, atomic state and digest outside intake, advisory lock, three started attempts per content digest. Consume VerifiedIntake.decision and decision_digest, never reopen the intake log. Call recheck_eligibility before each action. A newer incomplete claim or lost authorization must dispatch nothing. Then tasks 2–3: sanitized fenced fields only, tool-free draft, shape and secret checks, both validators, builder questions and independent review, at most two revisions.
  - **Verify:** Tasks 4–6: create-only branch and durable intent; no push until separate wip-at-creation permission and tests. Leave the PR draft. Resume without duplicate spend or PR. Only verified operator merge, ancestry, token, live intake and file fingerprints authorize build. Verify changed tasks invalidate approval. Show installed S/M run reaching awaiting_approval, then approved, not just a direct helper call.

- [ ] 1.3 [#1383: P0 parallel · Recover delivery safely](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1383#issuecomment-8034117806) · [stage tasks](../deliver-hands-off/tasks.md). Independent of drafting; requires #1434 binding. Inspect existing work before branching.
  - **Files:** verdict/orchestration/deliver_service.py; deliver_publish.py, deliver_worktree.py and ready_gate.py in the same package.
  - **Regression targets:** tests/test_deliver*.py, tests/test_ready_gate.py.
  - **Work:** Resume section 2, not slice 1. Recover the pending and evidence journal work; verify canonical PR URL and real gh fields (baseRepository is unsupported). Check open → repo/branches → current head → pending/marker, in order. Only a verified ready final is terminal. Confirm exact checkout, holder-aware cleanup, completed checks and full review digest before ready.
  - **Verify:** Crash at each journal boundary and retry twice. Assert no second push/create/ready and no adoption on a foreign URL, non-ready record alone, invalid evidence or obsolete repair tip. Re-read the PR immediately after ready. Verify installed outside-checkout delivery and document retained paths. Archive canonical story-delivery before its dependent delta.

- [ ] 1.4 [#1434: P0 · Connect the durable controller](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1434#issuecomment-8034118577) · [stage tasks](../story-lifecycle/tasks.md). Start recovery tests now. Bind #1271, #1383 and #1272 adapters as each becomes available.
  - **Files:** verdict/story_run.py; verdict/story_lifecycle/{controller,machine,binding,lease,effects,budget,checkpoint}.py.
  - **Regression targets:** tests/test_story_run.py, tests/test_story_lifecycle*.py.
  - **Work:** Do not rebuild the FSM. Replace NotInstalled ports one at a time. Verify stage inputs and bind repository, issue, content digest, approved revision and run. Reconcile reserved versus populated run_start. Route design_pr, deliver_publish, ready_mark and repair_push through durable intent before mutation. Resume the existing DAG, never invent a second scheduler.
  - **Verify:** Run crash replay before and after each external effect, stale writer fencing, concurrent invocation, depleted budgets and cancellation. Require one effect or a typed stop. Tasks 7–9: recompute receipt/events, lineage, raw review coverage and exact-head checks; demonstrate two installed invocations share one story and progress beyond SPECIFY.

- [ ] 1.5 [#1435: P1 parallel · Prove context reaches consumers](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1435#issuecomment-8034119292) · [stage tasks](../story-lifecycle/tasks.md). Use existing research port; no new research model or executor prerequisite.
  - **Files:** verdict/story_lifecycle/research.py; verdict/context_intelligence.py; verdict/context_pack.py; verdict/orchestration/worker_context.py.
  - **Regression targets:** tests/test_context_intelligence*.py, tests/test_context_provider_conformance.py, tests/test_context_pack.py.
  - **Work:** Trace Hindsight history, Codebase Memory callers, Serena references, Code Review Graph impact and Context7 versioned docs. Bind source spans, revision, digest, permissions, time and byte limits. Coalesce equivalent retrievals, invalidate changed facts, block missing mandatory facts, and exclude author conclusions from reviewer context.
  - **Verify:** Record provider invocation AND downstream planner, worker, reviewer and recovery consumption by linked receipt. Inject stale, malformed, denied and unavailable inputs. Compare bytes and repeated retrievals against baseline; advisory memory never changes authority. Track #1516 independently.

- [ ] 1.6 [#1272: P1 · Diagnose red checks before enabling writes](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1272#issuecomment-8034119962) · [stage tasks](../red-ci-fix-loop/tasks.md). Read-only evidence can start now; mutations require #1383, #1434 and operator-owned policy.
  - **Files:** verdict/orchestration/ready_gate.py; verdict/orchestration/ci_repair_evidence.py (new); verdict/orchestration/deliver_service.py.
  - **Regression targets:** tests/test_ci_repair_evidence.py (new), tests/test_ready_gate.py.
  - **Work:** Start tasks 2–3 with failing required jobs on the exact head. Sanitize and cap logs; test unavailable logs, instruction injection, secrets, unknown causes and protected paths. No rerun, model, comment or push in the detector. Scope later fixes to permitted touched paths; persist started before spend, maximum two attempts, exclude every fixer family from review.
  - **Verify:** Before mutations resolve policy, watcher destinations and migration, registry ownership and expected-old lease semantics. Never allow a non-fast-forward or deleted branch recreation. Fail closed without ci.repair; no automatic autofix adoption. Test interrupted writes, duplicate comments, moved heads, red exhaustion exit 5, fresh CI and independent review of each tip. READY is not merge permission.

- [ ] 1.7 [#1436: P1 · Enforce exact-head merge authority](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1436#issuecomment-8034120594) · [stage tasks](../issue-1436-s04-merge-guards/tasks.md). Guard work can proceed independently. Enablement waits on #1434, #1272, operator trust and policy.
  - **Files:** verdict/orchestration/merge_guard.py; verdict/orchestration/merge_origin.py; guard modules named in section 2.
  - **Regression targets:** tests/test_merge_guard*.py, tests/test_ready_gate.py.
  - **Work:** Audit #1574 origin, #1575 pinned trust, #1576 binding, #1573 effective checks, #1577 full-diff independent review, #1578 risk/train scope, #1579 at-most-once submission. Check main and open branches before recreating each guard. Default refuse on any missing fact.
  - **Verify:** Prove wrong repo, untrusted key, changed base/head, stale check, incomplete review, raised risk and lost response cannot merge twice or merge the wrong commit. Only operator-controlled activation under ADR-052 Amendment 1 can enable submission. Verify exact merged SHA separately. No bypass or admin merge.

- [ ] 1.8 [#1437: P1 parallel · Close out installed main](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1437#issuecomment-8034121256) · [stage tasks](../dod-closeout-command/tasks.md). Reuse #1352 timer/setup, #1353 confirmation/evidence and #1289 backlog. #1309 tracks standing acceptance.
  - **Files:** verdict/closeout/{cycle,identity,onmain,ledger,execute,status}.py; scripts/check_dod.py; proof/dod.schema.json.
  - **Regression targets:** tests/test_closeout*.py.
  - **Work:** Observe the actual squash commit and clean installed revision. Reuse the existing allowlist and ledger. Run doctor and real acceptance, retain scrubbed raw evidence, schedule freshness, require a different person or agent to rerun acceptance. Resume waits without repeating writes.
  - **Verify:** Prove stale output, wrong installation, failed acceptance, missing confirmation and restart cannot report Done. Record all seven AGENTS.md parts in docs/proof/dod/<story>.json. Validate with python scripts/check_dod.py --all. Archive only when eligible. Merged, waiting, and Done are distinct.

- [ ] 1.9 [#1438: P2 · Prove repeatability on real stories](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1438#issuecomment-8034121901) · [proof scenarios](specs/self-build-completion/spec.md). Requires production paths from #1434–#1437; prepare fixtures now, do not count them as live proof.
  - **Files:** verdict/story_run.py; verdict/story_lifecycle/controller.py; scripts/proof/run.py; docs/proof/dod/.
  - **Regression targets:** tests/test_story_run.py, tests/test_story_lifecycle*.py; installed acceptance below.
  - **Work:** Select consecutive eligible real stories: at least one simple and one multi-node. Use the installed entry points, no supplied DAG, route scope, controller-authored code, manual repair or hand-driven lifecycle. Exercise interruption and recovery, unauthorized merge refusal and an authorized path only if granted. Label injected faults separately.
  - **Verify:** For each run preserve story/run IDs, source and installed SHAs, receipts, exact review and checks, PR/merge links, timings, retries, free contribution, paid quota, intervention log, freshness and independent confirmation. Report eligible denominator and failures, not cherry-picked wins. Any manual coordination is assisted; repeat until consecutive qualifying runs pass.

- [ ] 1.10 [#1433: Audit · Keep the map current](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1433#issuecomment-8034122629) · [stage tasks](../self-build-s1-issue-1433/tasks.md). Parallel reconciliation only. Never restart the entire research phase.
  - **Files:** docs/plan/epic-1432-preparation/production-matrix.md; docs/plan/epic-1432-preparation/reuse-audit.md.
  - **Regression targets:** scripts/check_doc_links.py.
  - **Work:** Compare pinned source rows with current main and PRs. Mark implemented, connected, installed and proven separately. Verify #1270, #1269, #1367, #1354, #1372 and #1552 before opening more work. Route each genuine gap to one owner.
  - **Verify:** Post evidence links and next unblocked issue to #1432. The preparation audit is not S06 proof. #1421 and #1246 stay off the critical path unless a reproduced gate requires them.

- [ ] 1.11 [#1270: Audit · Verify intake on installed main](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1270#issuecomment-8034123323) · [stage tasks](../build-issue-intake/tasks.md). Merged #1625. Do not implement intake twice.
  - **Files:** verdict/intake.py; verdict/intake_record.py; verdict/intake_reads.py.
  - **Regression targets:** tests/test_build_issue_intake.py.
  - **Work:** Confirm accepted and refused live issues, provenance, immutable claims, digest verification, and the expected sequence callback under lock. Test newer refusal or incomplete claim supersedes an old acceptance.
  - **Verify:** Show real installed build-issue creates intake only, no run or PR; #1271 consumes the verified newest record. Link proof and remaining DoD items before closure.

## 2. Verification and handoff

- [ ] 2.1 Check the plan with `openspec validate self-build-completion --type change --strict --no-interactive`, `python -m verdict.openspec_vendor.validate_openspec_change openspec/changes/self-build-completion` and `python scripts/check_doc_links.py openspec/changes/self-build-completion/*.md`. Verify: zero errors and no runtime placeholder warnings. Check that GitHub links resolve and a successor can identify the first unblocked story.
- [ ] 2.2 On every implementation branch run `ruff check .`, `ruff format --check .`, `mypy verdict --strict`, `python scripts/check_reachability.py --ratchet-base origin/main`, applicable pytest suites and the unmodified push gate. Verify: zero new unreachable symbols, independent review of the exact SHA, all checks passed and no unresolved review. Update linked issues when PR status changes.
- [ ] (post-merge) 2.3 From the clean installed merge run `verdict doctor`, `verdict build-issue <N>` and `verdict story run <N>` for an eligible real issue. Follow approved stage waits; repeat the same invocation after interruption. Verify: one identity, one effect per intent, no controller-authored code and evidence tied to the installed revision. A refusal must leave the issue open and include the precise next action.
- [ ] (post-merge) 2.4 Repeat on the next eligible story with a different graph shape. Verify: simple and multi-node receipts, exact-head review/CI, real merge identity where permitted, scheduled freshness and independent acceptance. Run `python scripts/check_dod.py --all` against the completed evidence. Treat missing permission, an assisted run or an unmet freshness interval as outstanding, not success.
