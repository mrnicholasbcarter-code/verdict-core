# Verdict drafts the OpenSpec change for an accepted issue and opens it as a design PR

Refs #1271 (SB3), epic #1432. Implements [ADR-052](../../../docs/adr/ADR-052-github-issue-to-ready-pr.md) decision 2 (D37). Slow lane: this change is the design only; no code is built until the operator approves it.

## Why

`verdict build-issue N` (#1270) accepts a story and produces a sanitised intake. Today the next step is a person writing the OpenSpec change by hand, and the build can only start after that. On 2026-11-23 the operator decided that Verdict drafts the change itself and that nothing is built until the operator has approved it. This is one of the two operator touches per story. It advances the mission by moving the drafting work off the operator while keeping the decision with them, and by stopping a build that starts from a misread issue.

## What Changes

- New function `draft_spec(intake) -> DraftOutcome`, called by `build-issue` after intake. It drafts `proposal.md`, `design.md`, `tasks.md` and one to three `specs/<capability>/spec.md` under `openspec/changes/issue-<N>-<slug>/`.
- **Issue text is data.** Only the parsed sections Goal, Outcome and Acceptance check, plus the size label and the sanitised title, reach a model. They sit in a fenced data block. The model has no tools, so no instruction in the issue can run anything. Verdict writes every file, at paths Verdict computes.
- **Who drafts.** One frontier-band route (ADR-051; no metered route, none hardcoded) returns the artifacts as JSON.
- **How quality is checked, in this order.** Each step is a gate. A failure sends the draft back for at most two revision rounds, or ends the attempt:
  1. size and shape checks, including that the issue's acceptance check is quoted and a `(post-merge)` task exists;
  2. `openspec validate --strict` and the vendored validator, the same two checks CI runs;
  3. a builder check: a worker-class route reads the change as the builder would and lists blocking questions;
  4. an independent review by a route of a different family from the drafter, checking fidelity to the issue.
- **Design PR.** Verdict pushes the change to `verdict/spec-issue-<N>-<slug>` (create-only, through vgate) and opens a **draft** PR titled `spec: <title>`, labelled `wip`, with `Refs #N` and never a closing keyword. The PR holds only files under the change directory. The body is built by Verdict and holds no model text.
- **Approval.** The operator approves by merging the PR. GitHub does not let a PR's author approve it, and Verdict opens the PR under the operator's own login (ADR-052 decision 6), so a review approval cannot exist. `design_status(intake)` detects the merge from GitHub and git on every call, with no daemon, and records a `DesignApproval`. A comment, a review, a label, marking the PR ready, or a merge by another login is not approval.
- **Edits.** Operator edits before the merge are part of what is approved and are re-validated. A change to the approved files after approval makes the approval stale unless it arrived through another merged operator PR. An issue edit after drafting stops the flow until the operator asks for a redraft.
- **Bounds.** Only `size:S` and `size:M` stories are drafted. Artifacts, task count and model calls have fixed ceilings. Three failed attempts per issue text stop the flow until the issue text changes.
- **Failure.** Every failure ends with a named status, is recorded, and pushes nothing unless it happened after the push.
- **Hand-off.** Whatever starts the build reads `design_status`, then runs `verdict orchestrate --openspec-change <id>` from a checkout at the approved SHA. Drafting never starts the build.
- A story that changes no behaviour is never waived by a model. The drafter may propose `not_applicable`; only an explicit operator waiver records it.

## Capabilities

### New Capabilities

- `story-spec-drafting`: draft, gate, publish and approval detection for a story's OpenSpec change.

### Modified Capabilities

None. The intake contract belongs to #1270; this change reads it and adds only the stages it owns to the same record. The red-CI loop (#1272) starts after the build PR exists and is not touched.

## Impact

- New modules under `verdict/orchestration/` for drafting, the gates, publishing and approval polling, reached from `build-issue` so the reachability ratchet passes.
- Reuses `deliver_publish.push_branch` (create-only push through vgate), `planner` (answer-only executor, repo map), `ready_gate` family exclusion and `route_family`, `openspec_lifecycle.spec_revision_digest`, `deliver.slugify_title` and `verdict.security.redact_text`.
- No change to `deliver`'s behaviour, `orchestrate`, vgate, CI or the vendored validator. Model calls use the existing selection under three new purposes: `spec_drafting`, `spec_builder_check`, `spec_review`.
- Depends on SB2 (#1270) for `StoryIntake` and `record_stage`; the assumed shape is in `design.md`.
- Interacts with ADR-052 Amendment 1 (proposed, not agreed): `design.md` Decision 5 flags the `wip` label against its no-labels rule.

## Evidence boundary

- **KNOWN:**
  - `deliver_publish.push_branch` is create-only and the pre-push hook (vgate) runs on it; `deliver_publish` and `ready_gate` have no merge, approve, close or label verb, enforced by `tests/test_deliver_github_surface.py`.
  - CI runs `openspec validate --all --strict` pinned at `@fission-ai/openspec@1.13.2` and `scripts/check_openspec_vendor.py`; `scripts/check_openspec_tasks.py --wip` lets a PR labelled `wip` merge with open tasks, and `(post-merge)` tasks may stay open.
  - `gh pr list --json` offers `mergedBy`, `mergeCommit`, `isDraft`, `headRefOid` and `files`.
  - ADR-052 decisions 2, 5, 6 and 7 are agreed. The `wip` label exists in the repository.
- **INFERRED:**
  - The ceilings (artifact sizes, 30 tasks, 3 attempts, 2 revision rounds) come from the sizes of the 126 changes under `openspec/changes/` (p90 proposal 5.5 KB, design 14.7 KB, spec 10.8 KB, 24 tasks) and need tuning on real runs.
  - The shape of `StoryIntake` and `record_stage` is assumed from the proposals for #1270; #1270's design is not yet merged.
- **NOT AVAILABLE:**
  - Whether a real frontier route drafts a change for #1214 that passes both validators. This is proven only by the post-merge task.
  - Whether a model's draft is a good design. That is judged by the independent review and the operator, not by a test.
  - ADR-052 Amendment 1's final wording on labels.

## Acceptance criteria

From #1271: on installed main, `verdict build-issue 1214` produces a design PR whose OpenSpec change passes `openspec validate --strict` and the vendored validator, and no code is built before the operator approves.
