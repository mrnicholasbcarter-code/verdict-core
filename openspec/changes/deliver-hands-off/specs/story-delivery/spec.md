# Spec Delta

## MODIFIED Requirements

### Requirement: Push only through the pre-push gate to a Verdict branch

Delivery SHALL push the receipt-verified integration commit to `verdict/issue-N-<slug>` with a create-only push, so that the pre-push vgate runs and an existing remote branch is never moved. It SHALL NOT set `VERDICT_PREPUSH_SKIP` and SHALL NOT overwrite a branch. A branch that exists at another commit, or that another writer creates while the push is in flight, SHALL end delivery with `branch_exists`. A gate rejection SHALL end delivery with `vgate_rejected` and the gate output tail. Delivery SHALL push from a directory whose checkout is the integration commit with a clean working tree, because the pre-push gate tests the checkout and not the pushed commit. By default that directory is a detached worktree that delivery creates itself and removes (see "Delivery pushes from its own worktree"). When the operator names a directory with `--push-from`, delivery SHALL push from exactly that directory, SHALL NOT create a worktree, and SHALL check before pushing that it has the integration commit checked out with a clean working tree, ending with `worktree_not_at_integration_commit` otherwise.

#### Scenario: The checkout is not at the integration commit
- **WHEN** the operator passes `--push-from DIR` and `DIR` is at another commit, or has uncommitted or untracked changes
- **THEN** delivery ends with `worktree_not_at_integration_commit`, creates no worktree and nothing is pushed or created

#### Scenario: The explicit directory is exactly right
- **WHEN** the operator passes `--push-from DIR` and `DIR` is at the integration commit with a clean working tree
- **THEN** delivery pushes from `DIR` and creates no worktree

#### Scenario: Gate rejects the push
- **WHEN** the pre-push hook exits non-zero
- **THEN** delivery ends with `vgate_rejected` and no PR exists

#### Scenario: Another writer creates the branch during the push
- **WHEN** the branch appears on the remote, even at an ancestor of the integration commit, after delivery checked that it was absent
- **THEN** delivery ends with `branch_exists` and the other writer's branch is unchanged

### Requirement: Draft PR, ready only after cross-family review and green CI

Delivery SHALL open a draft PR whose body carries `Refs #N`, the run id, the events digest and the OpenSpec change id, and SHALL NOT use a closing keyword. It SHALL mark the PR ready only when two conditions hold. First, every required check passes on the exact head SHA. Second, a reviewer from a model family different from every implementer has passed the change. The in-run review SHALL count as cross-family only when the receipt names the reviewer route and the reviewer's family is none of the implementer families; a passing review that names no reviewer route SHALL be refused. If the in-run review used route-level independence, delivery SHALL run an extra cross-family review on the PR diff first. Delivery SHALL read every page of check runs, SHALL re-read the PR head immediately before marking it ready, and SHALL stop with `head_moved` if it is no longer the reviewed SHA. It SHALL reuse an open PR for the branch only while that PR is a draft, with one exception: a ready PR that is proven to be this run's own is adopted as described in "A retry adopts this run's ready PR". Any other ready PR for the branch SHALL end delivery with `pr_not_draft`. Otherwise the PR SHALL stay draft with one of `ci_red`, `ci_pending`, `review_failed`, `no_cross_family_reviewer` or `head_moved`.

#### Scenario: Same-family in-run reviewer
- **WHEN** the in-run reviewer shared a model family with an implementer and no other family is admissible
- **THEN** the PR stays draft with `no_cross_family_reviewer`

#### Scenario: Reviewer in an implementer family despite a recorded family level
- **WHEN** the run recorded family-level independence but the reviewer route is in an implementer family
- **THEN** delivery treats the review as route-level and runs the extra cross-family review, or leaves the PR draft with `no_cross_family_reviewer`

#### Scenario: Head moves while checks are pending
- **WHEN** another commit is pushed to the PR branch while delivery waits for checks
- **THEN** the PR stays draft with `head_moved` and `gh pr ready` is not run

#### Scenario: Open PR is already ready
- **WHEN** an open PR for the branch is not a draft and nothing proves it is this run's PR
- **THEN** delivery ends with `pr_not_draft`, records nothing as delivered and changes nothing on that PR

#### Scenario: All green
- **WHEN** a cross-family review has passed and all required checks pass on the head SHA
- **THEN** the PR is marked ready, and delivery neither approves nor merges it

### Requirement: Delivery never merges, approves or closes

The delivery GitHub client SHALL expose no merge, approve, close or label operation. Delivery SHALL record its outcome in `delivery.json` next to the run and SHALL NOT modify `events.jsonl` or `receipt.json`. Before the ready gate runs, delivery SHALL record the PR identity in `delivery-pending.json` (see "Delivery records the PR before the ready gate"); `delivery.json` remains the only final record.

#### Scenario: Record from another run
- **WHEN** `delivery.json` is valid for the same issue but names a different run id, integration commit, receipt digest or events digest
- **THEN** delivery ends with `delivery_record_mismatch` and runs no command

#### Scenario: Record without touching the receipt
- **WHEN** delivery finishes in any state
- **THEN** `delivery.json` records branch, head SHA, PR, repository, review evidence, CI result, ready state and reason, and the receipt still verifies

## ADDED Requirements

### Requirement: Delivery pushes from its own worktree

Unless `--push-from` is given, delivery SHALL create a detached worktree of the run's integration commit, push from it through the pre-push gate, and remove it, so that the caller's checkout, index, branch and working tree are never read for the push and never modified, whether they are clean, dirty or at another commit. The worktree SHALL live at `<verdict home>/deliver/<run id>/worktree`, outside every checkout, and SHALL exist only while the push runs; it SHALL be removed before the ready gate and any CI wait begin. Delivery SHALL hold an exclusive non-blocking lock on `<verdict home>/deliver/<run id>.lock` for the whole delivery and SHALL end with `delivery_in_progress`, changing nothing, when another delivery of the same run holds it. The worktree SHALL be removed, and `git worktree prune` run, on success, on every failure, on push timeout, on `SIGINT` and on `SIGTERM`. Delivery SHALL NOT run `uv sync` or create a virtual environment in it. A cross-family review that needs a checkout SHALL use its own short-lived detached worktree of the same commit, never the caller's checkout.

#### Scenario: Dirty caller checkout at another commit
- **WHEN** the caller's checkout is on another branch with uncommitted and untracked changes and `verdict deliver` runs without `--push-from`
- **THEN** the branch is pushed from a detached worktree at the integration commit, and the caller's HEAD, branch, index and working tree are byte-identical before and after

#### Scenario: Push succeeds
- **WHEN** the gate passes and the create-only push succeeds
- **THEN** the worktree is removed and `git worktree list` no longer names it before the ready gate starts

#### Scenario: Gate rejects the push
- **WHEN** the pre-push hook exits non-zero inside the delivery worktree
- **THEN** delivery ends with `vgate_rejected`, the worktree is removed and no PR exists

#### Scenario: Push times out
- **WHEN** the push exceeds the push timeout
- **THEN** delivery ends the push process group, ends with `push_failed`, and the worktree is removed

#### Scenario: Interrupted delivery
- **WHEN** delivery receives `SIGINT` or `SIGTERM` while the push runs
- **THEN** the push process group is ended, the worktree is removed and pruned, and the signal still ends the process

#### Scenario: Killed delivery leaves a worktree
- **WHEN** delivery is killed without a chance to run cleanup and a later `verdict deliver` starts
- **THEN** that delivery removes every worktree under `<verdict home>/deliver/` whose run lock is not held and prunes git's registrations, before it creates its own

#### Scenario: A live delivery is not swept
- **WHEN** a later delivery finds a worktree whose run lock is held by a running delivery
- **THEN** it leaves that worktree alone

#### Scenario: Second delivery of the same run
- **WHEN** a delivery of run R starts while another delivery of run R holds its lock
- **THEN** it ends with `delivery_in_progress` and creates, pushes and changes nothing

#### Scenario: No environment is built
- **WHEN** delivery creates its worktree
- **THEN** the worktree has no virtual environment and the pre-push gate runs with the main checkout's tools

#### Scenario: Review uses its own checkout
- **WHEN** the extra cross-family review runs while the caller's checkout is at another commit
- **THEN** the reviewer reads a detached worktree at the integration commit and that worktree is removed when the review returns

### Requirement: Delivery records the PR before the ready gate

After the draft PR exists and before the ready gate runs, delivery SHALL write `delivery-pending.json` next to the run with `ready` false and reason `ready_gate_pending`. It SHALL carry the run id, issue number, PR URL, branch, base branch, integration commit, receipt digest, events digest and repository, and SHALL be written atomically as a single file. When the final `delivery.json` is written, delivery SHALL remove `delivery-pending.json` if it can; if both exist, `delivery.json` wins. A failure to write the pending record SHALL end delivery with `record_write_failed` before the ready gate runs and SHALL leave the PR a draft. A retry that finds a valid `delivery-pending.json` and no `delivery.json` SHALL NOT push or create a PR, SHALL read the PR, and SHALL end with `pr_not_open` when it is no longer open and with `head_moved` when its head is not the integration commit. A pending record whose run id, issue, branch, base, integration commit, digests or repository differs from the plan SHALL end with `delivery_record_mismatch` and run no command.

#### Scenario: Pending record precedes the gate
- **WHEN** the draft PR has just been created
- **THEN** `delivery-pending.json` exists with `ready` false before any check-run or review call is made

#### Scenario: Final record write fails after the PR was marked ready
- **WHEN** the ready gate marks the PR ready and writing `delivery.json` then fails
- **THEN** delivery ends with `record_write_failed` and `delivery-pending.json` still names the PR

#### Scenario: Pending record cannot be written
- **WHEN** writing `delivery-pending.json` fails
- **THEN** delivery ends with `record_write_failed`, the PR stays a draft and no check-run, review or `gh pr ready` call is made

#### Scenario: Retry with a draft PR
- **WHEN** a valid pending record exists, there is no `delivery.json`, and the PR is an open draft at the integration commit
- **THEN** delivery pushes and creates nothing, runs the ready gate on that PR and writes the final record

#### Scenario: Pending record for another run
- **WHEN** `delivery-pending.json` names a different run id, integration commit, digest, branch or repository
- **THEN** delivery ends with `delivery_record_mismatch` and runs no command

#### Scenario: The PR was closed meanwhile
- **WHEN** a valid pending record exists and the PR is closed or merged
- **THEN** delivery ends with `pr_not_open` and changes nothing

#### Scenario: Final record removes the pending record
- **WHEN** `delivery.json` is written
- **THEN** `delivery-pending.json` is removed, and a failure to remove it does not fail delivery

### Requirement: A retry adopts this run's ready PR

When the open PR for the branch is not a draft, delivery SHALL adopt it, ending with `adopted_ready` and a final record with `ready` true and reason `adopted_ready`, only when all of these hold: the PR is open; its head SHA is the integration commit; its head branch is the run's branch and its base branch is the run's base; and either a valid `delivery-pending.json` names the same PR URL or the PR body carries this run's `verdict-create` marker. Adoption SHALL NOT re-run the ready gate, review or CI collection, SHALL leave review and CI fields empty in the record because they were not collected on this attempt, and SHALL NOT change the PR. When any condition fails, delivery SHALL end with `pr_not_draft` and change nothing. `adopted_ready` SHALL be a successful status.

#### Scenario: Ready PR left by a failed record write
- **WHEN** a run's PR was marked ready, the final record was never written, and delivery is retried
- **THEN** delivery ends with `adopted_ready`, writes `delivery.json` with `ready` true, makes no push, create or `gh pr ready` call, and exits successfully

#### Scenario: Ready PR with the run's marker and no pending record
- **WHEN** an open ready PR carries the run's marker, is at the integration commit and its branches match
- **THEN** delivery adopts it

#### Scenario: Someone else's ready PR
- **WHEN** an open ready PR for the branch has neither a pending record naming it nor the run's marker
- **THEN** delivery ends with `pr_not_draft` and changes nothing

#### Scenario: Ready PR at another head
- **WHEN** a ready PR matches the run's marker but its head is not the integration commit
- **THEN** delivery ends with `pr_not_draft` and changes nothing

#### Scenario: Ready PR on another base
- **WHEN** a ready PR matches the run's marker and head but its base branch is not the run's base
- **THEN** delivery ends with `pr_not_draft` and changes nothing

### Requirement: Every GitHub call names the repository from origin

Delivery SHALL resolve the repository once, as `OWNER/REPO`, from `git remote get-url origin` of the repository being delivered, and SHALL end with `origin_unresolved` before any push or GitHub call when origin is missing or is not a github.com remote. It SHALL pass that repository explicitly on every `gh` call that targets a repository: `--repo OWNER/REPO` on `gh pr list`, `gh pr create`, `gh pr view`, `gh pr ready` and `gh issue view`, and literal `repos/OWNER/REPO/...` paths instead of `{owner}/{repo}` placeholders on `gh api`. `gh --version` and `gh auth status` are not repository calls. The repository SHALL be recorded as `repository` in `delivery-pending.json` and `delivery.json`.

#### Scenario: Fork with an upstream remote
- **WHEN** origin is `me/proj` and a second remote `upstream` is `org/proj`
- **THEN** every repository-targeting `gh` call carries `me/proj` and none targets `org/proj`

#### Scenario: Origin is not GitHub
- **WHEN** origin is missing or points at another host
- **THEN** delivery ends with `origin_unresolved` and neither pushes nor calls `gh`

#### Scenario: Both URL forms resolve
- **WHEN** origin is `git@github.com:me/proj.git` or `https://github.com/me/proj`
- **THEN** both resolve to `me/proj`

#### Scenario: Repository changed between attempts
- **WHEN** a pending or final record names one repository and origin now resolves to another
- **THEN** delivery ends with `delivery_record_mismatch` and runs no command
