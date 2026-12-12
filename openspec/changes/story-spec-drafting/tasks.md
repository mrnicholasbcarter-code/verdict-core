# Tasks — story spec drafting

Each task names its check. Evidence is added when the task is ticked. Tasks run in order; section 6 cannot start until #1270 (`build-issue`, `StoryIntake`, `record_stage`) is on `main`.

## 1. State, statuses and the data boundary

- [ ] 1.1 `DraftOutcome`, the status enum from design Decision 9, `DesignApproval`, and `spec-draft.json` (`verdict.spec_draft/1`) with atomic write and sha256 file. A status outside the enum cannot be constructed. Verify: unit tests for round trip, tamper detection and the enum; `python -m pytest -q tests/test_spec_draft_state.py`.
- [ ] 1.2 Attempt accounting: record `started` with the issue digest before any model call; three attempts per digest; a changed digest resets; a crash after `started` counts as spent; an advisory lock gives `already_running`. Verify: tests that kill the writer between `started` and result, a two-process lock test, and the fourth-call `attempts_exhausted` with a model double asserting zero calls.
- [ ] 1.3 Data boundary: the second sanitising pass (HTML comments, zero-width, bidi, `Cf`), the nonce fence, and a prompt builder that takes only the three sections, size value and title. Verify: tests that an issue body, comments and other labels never appear in a prompt, that a nonce present in the data is redrawn, and that hidden characters are removed.

## 2. Drafting and shape

- [ ] 2.1 Drafter call through `AnswerOnlyExecutor` with a frontier-band selection (no name, no metered route), JSON output parsed with a strict schema, and no tool-capable executor accepted. Verify: tests with fake executors for `route_unavailable` (empty band, tool-capable executor) and for a selection that carries no route literal (grep test on the module).
- [ ] 2.2 Output rejection: unknown keys, capability name pattern, hidden characters, HTML comments, closing keywords, text `redact_text` would change, links leaving the change directory. Verify: one test per rejection, each asserting no file is written.
- [ ] 2.3 Size and shape gate with the design's ceilings as named constants; the acceptance check quoted verbatim in `proposal.md`; a `(post-merge)` task present. Verify: boundary tests at each ceiling and at ceiling plus one byte; a test that the ceilings still admit the existing `verdict-deliver` and `issue-1461-bounded-worker-reroute` changes.
- [ ] 2.4 Path table: Verdict writes `proposal.md`, `design.md`, `tasks.md`, `specs/<capability>/spec.md` into `openspec/changes/issue-<N>-<slug>/` of a detached scratch worktree of `origin/main`, removes the worktree on every exit path, and returns `change_exists` for a change or archive entry already on `origin/main`. Verify: a real temporary git repository test, including the failure path leaving no worktree.

## 3. Gates and revision

- [ ] 3.1 Validator gate: run `openspec validate --all --strict --no-interactive` at the version pinned in `scripts/check_lint_gates.py`, `verdict/openspec_vendor/validate_openspec_change.py`, and `scripts/check_openspec_tasks.py --wip`, and map their failures to `validate_failed` with the redacted tail. Verify: a test that the pin read equals the pin in `scripts/check_lint_gates.py`; tests with a runner double for each validator failing; one real run on a known-good fixture change (serial, no `-n`).
- [ ] 3.2 Builder check with a worker-class route returning `{"blocking": [...]}`; `builder_blocked` when questions remain after revision. Verify: tests with fake routes.
- [ ] 3.3 Independent review: route of a different family via the ready gate's family-exclusion rule; `no_independent_reviewer` when none is admitted; a blocking finding is `review_failed`. Verify: tests for same-family exclusion, none available, pass, and fail.
- [ ] 3.4 Revision loop: gate order, two revision rounds counted across gates, 8 model calls, 600-second call timeout, 40-minute wall clock (`budget_exhausted`), and the failure text fenced as data in the next prompt. Verify: tests that a later gate does not run before an earlier one passes, that the third revision is never requested, and that call and clock ceilings stop the attempt (injected clock).

## 4. Publish the design PR

- [ ] 4.1 Scope check and push: `git diff --name-only origin/main..HEAD` must be a non-empty subset of the change directory (`scope_violation`); push through `deliver_publish.push_branch` with the pre-push hook; `branch_exists`, `vgate_rejected`, `push_failed` pass through; `-r<k>` branch for a redraft. Verify: tests with a bare remote, including a refused overwrite and a failing hook; if the `DeliverPlan` adapter is brittle, extract the push helper instead of copying it and say so in the task evidence.
- [ ] 4.2 PR module: `gh pr create --draft --base main --head <branch> --label wip --title "spec: <title>" --body-file <tmp>`, create-intent token and read-only lookup so a crash cannot create a second PR (`creation_unconfirmed`), and the post-creation check of draft state, head, base, files and label (`pr_unexpected`). Verify: tests with a `gh` double for each branch of the flow; an idempotent re-run returns the open draft with zero model calls.
- [ ] 4.3 PR body renderer: Verdict-written only; contains `Refs #N`, change id, issue digest, gates passed, route families, resolved builder questions and the approval instruction; no closing keyword and no model text. Verify: a rendered-body test with a hostile title and a drafter proposal of `not_applicable` (shown, not waived).
- [ ] 4.4 GitHub surface test for the new module: argv literals and public names contain no merge, approve, close, ready, edit, comment or label verb other than the creation flag. Verify: a test modelled on `tests/test_deliver_github_surface.py`.

## 5. Approval, records and edits

- [ ] 5.1 `design_status`: read the PR by head-branch prefix, check merged, `mergedBy` equals the operator login, merge commit an ancestor of `origin/main`, the change valid at that commit in a detached worktree, and the create token in the PR body. Comments, reviews, reactions, labels, ready state and pushes are ignored. Verify: one test per row of the design's "what counts" list and per "not approval" item, and one for an unreadable `gh` result giving `unknown`.
- [ ] 5.2 `DesignApproval` record: fields from Decision 7, one record per merge SHA, history list kept, `record_stage("design_approved")` on first sight. Verify: tests for idempotence, supersession and `extra_files`.
- [ ] 5.3 Post-approval classification: tick-only changes keep `approved`; an operator-merged design edit supersedes; a non-PR change gives `design_changed`; task add/remove/renumber gives `design_changed`; an issue-digest mismatch gives `issue_changed`; a deleted or archived change gives `design_missing`. Verify: a table-driven test with a real temporary repository and history, one row per case in design Decision 8.
- [ ] 5.4 `require_approved_design(intake)`: returns the approval only when `approved` and the digest matches; otherwise a refusal naming the status. Verify: unit tests; a call-graph test that every path from `build-issue` to `orchestrate` passes through it.

## 6. Wiring and documentation

- [ ] 6.1 Gate: confirm #1270 is on `main` and its `StoryIntake` fields, `operator_login` and `record_stage` match the assumptions in design Context; if not, adapt only the adapter and record the difference in this task's evidence. Verify: `git log origin/main` shows the intake merge; the adapter test passes against the real type.
- [ ] 6.2 Call `draft_spec` from `build-issue` after intake, print the outcome status and the PR URL (never a token), and map statuses to exit codes per the operator's choice in the design summary (decision 5). Verify: CLI tests for waiting, approved, and each failing class; the reachability ratchet reports nothing orphaned.
- [ ] 6.3 Docs: one section in `docs/CLI_REFERENCE.md` for the stage and its statuses, and a short note in the operator guide on how to approve. Verify: `python scripts/check_doc_links.py` passes.
- [ ] 6.4 Ledger or record kinds `spec_drafting`, `spec_builder_check`, `spec_review` in `spec-draft.json`; no schema change elsewhere. Verify: a test that a draft's calls are listed with route, family, status and seconds.

## 7. Verification

- [ ] 7.1 `openspec validate story-spec-drafting --strict` and `python verdict/openspec_vendor/validate_openspec_change.py openspec/changes/story-spec-drafting` pass. Verify: both exit 0.
- [ ] 7.2 Full suite and lint gates pass: `python -m pytest -q`, `python scripts/check_lint_gates.py --wip`. Verify: both exit 0 (the full xdist run goes through `flock /tmp/verdict-full-suite.lock`).
- [ ] 7.3 Push through vgate. CI exact-head checks green on the PR head, then the operator merges. Verify: `gh pr checks` on the head SHA.

## 8. Post-merge live checks

- [ ] (post-merge) 8.1 From installed merged main, on a `size:S` story whose Goal, Outcome and Acceptance check are filled in, run `verdict build-issue <N>`. Record that the status is `awaiting_approval`, that the draft PR is a draft titled `spec: ...` labelled `wip` with `Refs #N`, that its files are all under `openspec/changes/issue-<N>-<slug>/`, and that `openspec validate --all --strict` and the vendored validator pass on the PR head. Verify: paste the command, exit code, PR URL and the validator outputs.
- [ ] (post-merge) 8.2 Run `verdict build-issue 1214` as in the acceptance criterion of #1271. Record the design PR and that no code was built (no `verdict/issue-1214-*` branch exists and no run started). Verify: the PR URL, and `git ls-remote origin 'verdict/issue-1214-*'` printing nothing.
- [ ] (post-merge) 8.3 Approval: with the design PR from 8.2 still open, add a comment "approved" and mark nothing; run `verdict build-issue 1214` and record `awaiting_approval`. Then, as the operator, mark ready and merge, run again, and record `approved` with the `DesignApproval` fields. Verify: the two outputs and `spec-draft.json`.
- [ ] (post-merge) 8.4 Edit check: tick one task in a follow-up commit and record `approved` unchanged; change one sentence of `design.md` on a branch that is not merged through a PR (a local clone only) and record that `design_status` does not accept it. Verify: the two outputs. Do not push an unreviewed edit to `main`.
- [ ] (post-merge) 8.5 Fail-closed check on installed main: run once with the gateway band empty or unreachable (use a scratch config, not the operator's) and record `route_unavailable` with nothing pushed; run once on a `size:L` story and record `size_not_drafted`. Verify: outputs and `git ls-remote` showing no new branch.
