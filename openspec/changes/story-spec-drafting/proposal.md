# Verdict drafts the OpenSpec change for an accepted issue and opens it as a design PR

Refs #1271 (SB3), epic #1432. Implements [ADR-052](../../../docs/adr/ADR-052-github-issue-to-ready-pr.md) decision 2 (D37). Slow lane: this change is the design only; no code is built until the operator approves it.

## Why

`verdict build-issue N` (#1270) accepts a story and produces a sanitised intake. Today the next step is a person writing the OpenSpec change by hand, and the build can only start after that. On 2026-11-23 the operator decided that Verdict drafts the change itself and that nothing is built until the operator has approved it. This is one of the two operator touches per story. It advances the mission by moving the drafting work off the operator while keeping the decision with them, and by stopping a build that starts from a misread issue.

## What Changes

- New function `draft_spec(repository, issue_number) -> DraftOutcome`, called by `verdict story run N` (#1434) after intake. It gets its input only from `verify_intake(repository, issue, home)` (#1270), which reads the append-only intake log and refuses unless the newest claim is accepted and verified; it never opens an intake file, implements no verifier, never accepts a caller-built intake and never writes to the log. A newer incomplete or refused claim blocks drafting even if an older accepted record verifies. Repository and remote come from delivery's shared origin resolver, never from the current directory. It drafts `proposal.md`, `design.md`, `tasks.md` and one to three `specs/<capability>/spec.md` under `openspec/changes/issue-<N>-<slug>/`.
- **Issue text is data.** Only the parsed sections Goal, Outcome and Acceptance check, plus the `size:` label from the intake's `labels` and the sanitised title, reach a model. They sit in a fenced data block. The model has no tools, so no instruction in the issue can run anything. Verdict writes every file, at paths Verdict computes.
- **Who drafts.** One frontier-band route (ADR-051; no metered route, none hardcoded) returns the artifacts as JSON.
- **How quality is checked, in this order.** Each step is a gate. A failure sends the draft back for at most two revision rounds, or ends the attempt:
  1. size and shape checks, including that the intake's acceptance check is quoted, a `Risk tier:` line exists, and a `(post-merge)` task exists;
  2. `openspec validate --strict` and the vendored validator, the same two checks CI runs;
  3. a builder check: a worker-class route reads the change as the builder would and lists blocking questions;
  4. an independent review by a route of a different family from the drafter, checking fidelity to the issue.
- **Live issue check.** `verify_intake` only reads the local log. Before each model dispatch, push or PR creation, and again before a build may start, Verdict makes a fresh authorized GitHub read through the shared intake policy and compares repository, issue, open state, provenance, `issue_updated_at` and the canonical `content_digest` with the accepted record. A read failure, or any drift, refuses (`live_check_failed`, `issue_not_open`, `issue_provenance_changed`, `issue_changed`) and nothing is pushed.
- **Design PR.** Verdict pushes the change to `verdict/spec-issue-<N>-<slug>` (create-only, through vgate) and opens an **unlabelled draft** PR titled `spec: <title>` with `Refs #N` and never a closing keyword (the operator applies `wip` manually when readying). The PR holds only files under the change directory. The body is built by Verdict and holds no model text.
- **Approval.** The operator approves by merging the PR. GitHub does not let a PR's author approve it, and Verdict opens the PR under the operator's own login (ADR-052 decision 6), so a review approval cannot exist. `design_status` detects the merge from GitHub and git on every call, with no daemon, and records a `DesignApproval` in this stage's own `spec-draft.json`, keyed by `(repository, issue, content_digest)`. #1434 owns the durable binding of that key to a run, the stage order and closeout. A comment, a review, a label, marking the PR ready, or a merge by another login is not approval.
- **Edits.** Operator edits before the merge are part of what is approved and are re-validated. A change to the approved files after approval makes the approval stale unless it arrived through another merged operator PR; the one exception is a checkbox tick or `Evidence:` line, which a build makes. Task wording is hashed, so a reworded task under the same number is a change. A new verified intake with a different `content_digest` stops the flow until the operator asks for a redraft. The merged design declares the story's risk tier.
- **Bounds.** Only `size:S` and `size:M` stories are drafted. Artifacts, task count and model calls have fixed ceilings. Three failed attempts per issue text stop the flow until the issue text changes.
- **Labels.** Verdict never creates, edits, adds or removes any label (repository guard tests forbid runtime label application, including `--label` on `gh pr create` and label API writes). Verdict opens the design PR **without labels**; the operator applies the fixed `wip` label by hand when readying the PR if desired. `merge:auto` is never applied.
- **Crash safety.** A push intent is recorded before the push; a recorded draft is reused only when its checksum verifies and the PR head SHA matches.
- **Failure.** Every failure ends with a named status, is recorded, and pushes nothing unless it happened after the push.
- **Hand-off.** Whatever starts the build reads `design_status`, then runs `verdict orchestrate --openspec-change <id>` from a checkout at the approved SHA. Drafting never starts the build.
- A story that changes no behaviour is never waived by a model. The drafter may propose `not_applicable`; only an explicit operator waiver records it.

## Capabilities

### New Capabilities

- `story-spec-drafting`: draft, gate, publish and approval detection for a story's OpenSpec change.

### Modified Capabilities

None. The intake contract belongs to #1270; this change never modifies it. Draft state belongs in `spec-draft.json`; #1434 owns stage transitions. The red-CI loop (#1272) starts after the build PR exists and is not touched.

## Impact

- New modules under `verdict/orchestration/` for drafting, the gates, publishing and approval polling, reached from the #1434 design stage so the reachability ratchet passes.
- Reuses delivery's shared origin resolver, `deliver_publish.push_branch` (create-only push through vgate), `planner` (answer-only executor, repo map), `ready_gate` family exclusion and `route_family`, `openspec_lifecycle.spec_revision_digest`, `deliver.slugify_title` and `verdict.security.redact_text`.
- No change to `deliver`'s behaviour, `orchestrate`, vgate, CI or the vendored validator. Model calls use the existing selection under three new purposes: `spec_drafting`, `spec_builder_check`, `spec_review`.
- Depends on SB2 (#1270, PR #1502) for `verify_intake(repository, issue, home)`, D12 `recheck_eligibility` and the fields it returns (`repository`, `issue_number`, `operator.login`, `labels`, `title`, `sections`, `content_digest`, `issue_updated_at`). #1434 owns run binding and stages; #1272 is untouched.
- Publication depends on separate operator approval and tests for `wip` at design PR creation. ADR-052 Amendment 1 grants no label writes.

## Evidence boundary

- **KNOWN:**
  - `deliver_publish.push_branch` is create-only and the pre-push hook (vgate) runs on it; `deliver_publish` and `ready_gate` have no merge, approve, close or label verb, enforced by `tests/test_deliver_github_surface.py`.
  - CI runs `openspec validate --all --strict` pinned at `@fission-ai/openspec@1.13.2` and `scripts/check_openspec_vendor.py`; `scripts/check_openspec_tasks.py --wip` lets a PR labelled `wip` merge with open tasks, and `(post-merge)` tasks may stay open.
  - `gh pr list --json` offers `mergedBy`, `mergeCommit`, `isDraft`, `headRefOid` and `files`.
  - ADR-052 decisions 2, 5, 6 and 7 are agreed. The `wip` label exists in the repository.
- **INFERRED:**
  - The ceilings (artifact sizes, 30 tasks, 3 attempts, 2 revision rounds) come from the sizes of the 126 changes under `openspec/changes/` (p90 proposal 5.5 KB, design 14.7 KB, spec 10.8 KB, 24 tasks) and need tuning on real runs.
  - The fields `verify_intake` returns are read from PR #1502's design, which is a draft and not merged; if they change, only the call site changes.
- **NOT AVAILABLE:**
  - Whether a real frontier route drafts a change for #1214 that passes both validators. This is proven only by the post-merge task.
  - Whether a model's draft is a good design. That is judged by the independent review and the operator, not by a test.

## Acceptance criteria

From #1271: on installed main, `verdict build-issue 1214` accepts intake only; `verdict story run 1214` produces a design PR whose OpenSpec change passes `openspec validate --strict` and the vendored validator, and no code is built before the operator approves.
