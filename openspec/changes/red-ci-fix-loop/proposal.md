# Change: Bounded red-CI fix loop for Verdict's own delivered PR

Refs #1272 (SB4), epic #1432, S04 #1436. Implements ADR-052 decisions 4 and 11.

## Why

`verdict deliver` publishes a draft PR and the ready gate waits for checks on the exact head. When a check goes red the gate stops with `ci_red` and the PR stays a draft until the operator looks. Most failed real-story attempts were mechanical (a lint or type error, an environment slip). A bounded repair turns those into delivered work. An unbounded one would burn paid quota and could push anything.

S04 (#1436) lists CI repair among its guards: bounded by the existing two-attempt policy, composed with delivery, independent-family review of the exact diff, and no gate bypass. This change is that piece.

## What Changes

- A new repair loop, `verdict/orchestration/ci_repair.py`, entered from `deliver_run` when the ready gate stops with `ci_red`. It works only on the PR that `deliver` itself opened (`verdict/issue-N-<slug>`).
- Before any model spend, the failing command is run locally on the unmodified head. A failure that does not reproduce gets one rerun and, if still red, a `not_reproducible` stop that costs no attempt.
- Deterministic scope rules decide, with no model, whether a red check is repairable: test, lint or type failures attributable to files the story touched. Infra flakes get a bounded rerun. Unrelated `main` breakage, security and secret/permission failures, and anything touching protected paths stop the loop.
- At most 2 fix attempts and 2 reruns per delivery, counted durably before the work starts. One loop per delivery at a time (a lock).
- A fail-closed fence on what a fix may change: no deleted or skipped tests, no weakened assertions or gates, no workflow, lint, test or gate configuration. Checked by code on the diff, proved by a mutation corpus.
- Fixes are pushed as new fast-forward commits through the pre-push vgate. Never a force-push, never `--no-verify`, never `VERDICT_PREPUSH_SKIP`.
- Every fix head gets a fresh cross-family review. The ready gate gains a `review_required` switch so the original in-run review can never stand in for it.
- The loop ends in exactly one of two ways: the gate marks the PR READY, or the loop does not mark the PR ready and stops with a named reason and the evidence. Its only GitHub writes are the fix push, at most two job reruns and one PR comment per delivery, edited in place.
- `verdict pr-watch` reports to GitHub instead of Linear (the second half of #1272): one PR comment per PR edited in place, one issue comment per blocked head, nothing on an idle run. The Linear path is removed and `--linear-team` becomes a deprecated no-op for one release.
- A new durable record, `ci_repair.json`, sits next to `delivery.json`.

## Capabilities

### New Capabilities

- `ci-repair-loop`: a bounded (2 fix attempts, 2 reruns) repair of a red required check on Verdict's own delivered pull request, behind a fail-closed fence, ending READY or in a named stop.
- `pr-watch-github`: `verdict pr-watch` reports transitions as GitHub comments (PR, and the issue for a blocked hand-over) instead of Linear, with a marker-bound comment write as its only added capability.

## Dependencies and ownership

- #1434 owns the durable `(repository, issue, content_digest)` run binding, its stages, reconciliation and closeout. This change reads its run through it and starts nothing without it.
- The delivery module owns the shared origin resolver (repository and `Refs #N`); the loop and pr-watch call it.
- State is per repository, in its Verdict home, never the current directory.
- The merged design declares its risk (design.md Decision 16).

## Non-goals

- Merging, approving, closing, labelling. The loop never calls them, and a test enforces it (as it does for the gate).
- Repairing review findings. A failed review stops; it is not CI repair.
- Repairing a PR after it is marked READY, or a PR Verdict did not open.
- Changing vgate, CI workflows or branch protection. The operator policy rule `ci.repair` is proposed here and applied only on the operator's approval.
- Giving pr-watch any repair, push, merge, approve, close or label capability. It gains one marker-bound comment write.

## Impact

- Affected capabilities: new `ci-repair-loop` and new `pr-watch-github` (narrows the bod358 `pr-watcher` mutation exclusion by one marker-bound comment write; bod358 is not archived). It composes with `story-delivery` (the `verdict-deliver` change) and does not edit it.
- Code touched on implementation: `verdict/orchestration/ci_repair*.py` (new), `ready_gate.py` (one keyword), `deliver_service.py` and `parsers_deliver.py` (wiring, one flag), `ci_repair_fence.py` (new), `config/known_flaky_checks.json` (new), `pr_watcher*.py` and `parsers_pr_watcher.py` (Linear removed, GitHub comments added), `docs/CONFIGURATION.md`, `CHANGELOG.md`.
- No new paid spend path. The repair run goes through the existing route selection and budget, with no hardcoded model.
- Rollback: `--ci-repair-attempts 0` disables the loop, and removing the wiring returns to today's `ci_red` stop. pr-watch still writes its local digest if GitHub is unreachable; reverting the change restores the previous digest-only behaviour (its Linear path never ran from the CLI).

## Evidence boundary

- **KNOWN** (read in this worktree at the base commit):
  - `run_pr_ready_gate` stops with `ci_red` and leaves the PR draft (`verdict/orchestration/ready_gate.py`).
  - `evaluate_action` denies an action no rule authorizes, reason `no_rule_authorizes_action`; `rules.json` has no `ci.repair` rule (`verdict/operator_policy/`).
  - `verdict pr-watch` passes `linear=None` to `run_watcher` (`verdict/commands/dispatch.py`), so no Linear comment is sent from the CLI today; the installed service runs `pr-watch --json` plus `--repo` and never passes `--linear-team`.
  - The watcher client is an allow-list guarded by `assert_no_mutation` (`verdict/pr_watcher_github.py`).
  - The `lint` job commits ruff autofixes to same-repo PR branches as `verdict-autofix`.
  - `deliver` writes `Refs #N` and a hidden create marker into the PR body.
- **INFERRED:**
  - Most failed real-story attempts were mechanical (from the issue text, not re-measured here).
  - The fence and the local reproduction check will stop a repair that weakens a test; only the mutation corpus in the build proves the listed forms.
- **NOT AVAILABLE:**
  - The share of red PRs a 2-try loop would recover; it is measured by the post-merge checks, not assumed.
  - A measured operator-time saving.

## Acceptance criteria

- A seeded lint failure on a delivered PR is repaired by one fix commit pushed through the gate, reviewed by another family, and READY is confirmed by reading the PR back on that head.
- A seeded unfixable failure stops after exactly 2 fix attempts at a named status, the loop does not mark the PR ready, one evidence comment is on the PR and the command exits with 5.
- A repair that deletes or skips a test, weakens an assertion, or touches a workflow or gate configuration is stopped by the fence and nothing is pushed.
- A failure that does not reproduce locally costs one rerun and no fix attempt.
- The loop never merges, approves, closes or labels, creates a label or applies `merge:auto`.
- `verdict pr-watch` writes at most one PR comment per PR per run (edited in place), one issue comment per blocked head, and nothing on an idle run; no Linear code remains.
- `openspec validate red-ci-fix-loop --strict` and the vendored validator pass; every requirement has scenarios.

## Open questions for the operator

See `design.md`, "Decisions needing the operator". There are seven; each has a recommended default.
