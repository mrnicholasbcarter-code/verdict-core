# Spec Delta

## MODIFIED Requirements

### Requirement: Push only through the pre-push gate to a Verdict branch

Delivery SHALL push the receipt-verified integration commit to `verdict/issue-N-<slug>` with a create-only push, so that the pre-push vgate runs and an existing remote branch is never moved. It SHALL NOT set `VERDICT_PREPUSH_SKIP` and SHALL NOT overwrite a branch. A branch that exists at another commit, or that another writer creates while the push is in flight, SHALL end delivery with `branch_exists`. A gate rejection SHALL end delivery with `vgate_rejected` and the gate output tail, which SHALL be redacted before it is cut to its tail and before it is logged, recorded or returned (see "Git diagnostics are redacted before they are logged or returned"). Delivery SHALL push from a directory whose checkout is the integration commit with a clean working tree, because the pre-push gate tests the checkout and not the pushed commit. By default that directory is a detached worktree that delivery creates itself and removes (see "Delivery pushes from its own worktree"). When the operator names a directory with `--push-from`, delivery SHALL push from exactly that directory, SHALL NOT create a worktree, and SHALL check before pushing that it has the integration commit checked out with a clean working tree, ending with `worktree_not_at_integration_commit` otherwise.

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

Delivery SHALL open a draft PR whose body carries `Refs #N`, the run id, the events digest and the OpenSpec change id, and SHALL NOT use a closing keyword. It SHALL mark the PR ready only when two conditions hold. First, every required check passes on the exact head SHA. Second, a reviewer from a model family different from every implementer has passed the change. The in-run review SHALL count as cross-family only when the receipt names the reviewer route and the reviewer's family is none of the implementer families; a passing review that names no reviewer route SHALL be refused. If the in-run review used route-level independence, delivery SHALL run an extra cross-family review on the PR diff first. Delivery SHALL read every page of check runs, SHALL re-read the PR head immediately before marking it ready, and SHALL stop with `head_moved` if it is no longer the reviewed SHA. It SHALL reuse an open PR for the branch only while that PR is a draft, with one exception: a ready PR that is proven to be this run's own is adopted only as described in "A retry adopts this run's ready PR", which requires durable gate evidence for its exact head or a fresh revalidation of that head. Any other ready PR for the branch SHALL end delivery with `pr_not_draft`. Otherwise the PR SHALL stay draft with one of `ci_red`, `ci_pending`, `review_failed`, `no_cross_family_reviewer` or `head_moved`.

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

The delivery GitHub client SHALL expose no merge, approve, close or label operation. Delivery SHALL record its outcome in `delivery.json` next to the run and SHALL NOT modify `events.jsonl` or `receipt.json`. Before the ready gate runs, delivery SHALL record the PR identity in `delivery-pending.json`, and before it runs `gh pr ready` it SHALL record its gate evidence in `delivery-ready-evidence.json` (see "Delivery records the PR before the ready gate" and "Delivery records its gate evidence before marking ready"); `delivery.json` remains the only final record. Delivery SHALL NOT create or edit labels and SHALL NOT apply a merge label.

#### Scenario: Record from another run
- **WHEN** `delivery.json` is valid for the same issue but names a different run id, integration commit, receipt digest or events digest
- **THEN** delivery ends with `delivery_record_mismatch` and runs no command

#### Scenario: Record without touching the receipt
- **WHEN** delivery finishes in any state
- **THEN** `delivery.json` records branch, head SHA, PR, repository, review evidence, CI result, ready state and reason, and the receipt still verifies

#### Scenario: Delivery leaves labels alone
- **WHEN** delivery runs to any outcome
- **THEN** no label is created, edited, added or removed and no merge label is applied

## ADDED Requirements

### Requirement: Delivery pushes from its own worktree

Unless `--push-from` is given, delivery SHALL create a detached worktree of the run's integration commit, push from it through the pre-push gate, and remove it, so that the caller's checkout, index, branch and working tree are never read for the push and never modified, whether they are clean, dirty or at another commit. Delivery SHALL write no file inside any checkout of the repository. It SHALL keep its state in a trusted Verdict home per repository, `<verdict home>/repos/<key>/deliver/`, where `<verdict home>` is the configured Verdict home outside every checkout and `<key>` is `<owner>-<repo>-<12 hex>`, the hex being the start of the SHA-256 of `github.com/<owner>/<repo>` built from the identity's ASCII-lowercased owner and name, the one comparison rule of "Every GitHub call names the repository from origin" (so the SSH and HTTPS forms of one origin give one key and different repositories never share one). Delivery SHALL end with `home_inside_checkout`, changing nothing, when that home lies inside the repository root or any worktree of the repository. The repository SHALL be named explicitly (`--repo DIR`, defaulting to the git top-level of the working directory, resolved once) and SHALL NOT be inferred from the run directory, which need not be inside a git checkout. Before any push, pull request or other mutation, delivery SHALL verify the run's binding. In the default (autonomous) mode it SHALL read the trusted run binding recorded by the story lifecycle (#1434) and SHALL require that it names this run id, this repository (the identity resolved from the explicitly named root, compared by that same rule, so letter case alone never makes a binding differ), this issue, this content digest and this run's integration receipt; it SHALL end with `run_binding_missing` when no trusted binding exists for the run and with `run_repository_mismatch` when a binding exists and any of those fields differs, changing nothing in either case. The presence of the integration commit in the repository is necessary and never sufficient: delivery SHALL also check that the commit exists in the named repository, and SHALL still end with `run_repository_mismatch` when it does not, when the run recorded a repository that differs, or when origin does not resolve to the repository identity. A binding that is unreadable, malformed, unverifiable or that names a different run, repository, issue, content digest or receipt SHALL NOT make delivery fall back to the commit check or to any other mode. A separate, explicit manual mode (`--manual-unbound`) MAY be used by an operator delivering a run for which the binding store has been read successfully and confirms that no binding exists; it runs only the commit, recorded-repository and effective-destination checks, SHALL be chosen only by that flag and never by delivery itself or by an autonomous caller, SHALL end with `run_binding_missing` when the store cannot be read or the binding is present but malformed, unreadable or unverifiable, and with `run_repository_mismatch` when a binding exists and differs, and SHALL be recorded in `delivery.json` as `binding: manual_unbound`; autonomous delivery records `binding: bound`. The push worktree SHALL live at `<verdict home>/repos/<key>/deliver/<run id>/<attempt id>/push/worktree`, where `<attempt id>` is new for each delivery so that a retained worktree never blocks or collides with a later one, and SHALL exist only while the push runs; it SHALL be removed before the ready gate and any CI wait begin. Delivery SHALL hold an exclusive non-blocking lock on `<verdict home>/repos/<key>/deliver/<run id>.lock` for the whole delivery and SHALL end with `delivery_in_progress`, changing nothing, when another delivery of the same run holds it. Delivery SHALL remove the worktree, with `git worktree remove --force <its own path>`, only on a path where it has positive evidence that nothing it started can still use the worktree: the push's process group has ended and been reaped, and a scan finds no surviving process whose working directory, root or open files lie inside the worktree. That applies on success, on every failure, on push timeout, on `SIGINT` and on `SIGTERM`. The scan is a veto and never proof: when it finds a holder, or cannot run, delivery SHALL retain the worktree. Delivery SHALL NOT run `git worktree prune` or touch any worktree it does not own. The push SHALL run in its own process group and session and SHALL inherit the run lock, which gives mutual exclusion between deliveries and a hint that the push is alive; a lock that reads free is NOT evidence that the push and everything it started have exited, because a process the push started can close the inherited descriptor and keep running. After abnormal death of delivery (`SIGKILL`, out-of-memory kill, power loss, any end without a recorded `closed` state), delivery SHALL NOT remove or sweep the worktree, however the lock reads and whatever a scan finds, because no evidence of whole-tree quiescence exists; it SHALL retain the worktree and its git registration for manual cleanup, and a later delivery of the repository SHALL report each retained worktree (path, run id and the command `git worktree remove --force <path>`) without removing it. Delivery SHALL fail closed when it cannot establish its protection: it SHALL NOT start the push when the lock cannot be taken or inherited, and it SHALL leave a worktree alone when its lock or ownership record is missing, unreadable or inconclusive. Delivery SHALL NOT run `uv sync` or create a virtual environment in it. A review or revalidation that needs a checkout SHALL use its own short-lived detached worktree, checked out at the exact SHA being judged (the integration commit, or the accepted repair head the PR is at), at `<verdict home>/repos/<key>/deliver/<run id>/<attempt id>/review/worktree`, never the caller's checkout. Delivery SHALL own only worktrees under `<verdict home>/repos/<key>/deliver/` and SHALL remove only the ones it created in the current delivery; worktrees made for repair belong to the repair capability and delivery SHALL NOT remove them.

#### Scenario: Dirty caller checkout at another commit
- **WHEN** the caller's checkout is on another branch with uncommitted and untracked changes and `verdict deliver` runs without `--push-from`
- **THEN** the branch is pushed from a detached worktree at the integration commit, and the caller's HEAD, branch, index and working tree are byte-identical before and after

#### Scenario: Delivery run from an unrelated directory
- **WHEN** `verdict deliver --repo DIR` is run with a working directory outside `DIR`, or inside another repository
- **THEN** the worktree, the lock and the pushed commit all belong to `DIR`, and the working directory's repository is untouched

#### Scenario: Nothing is written inside a checkout
- **WHEN** delivery runs to any outcome
- **THEN** no file or directory is created or modified inside the repository root or any of its worktrees, apart from the detached worktree git registers under the common git directory and removes again

#### Scenario: Home inside a checkout
- **WHEN** the configured Verdict home lies inside the repository root or one of its worktrees
- **THEN** delivery ends with `home_inside_checkout` and creates, pushes and changes nothing

#### Scenario: Run directory is not a checkout
- **WHEN** the run directory lies outside every git checkout
- **THEN** delivery works, taking the repository from `--repo` and not from the run directory

#### Scenario: Run from another repository
- **WHEN** the run's integration commit is not present in the named repository, or the run recorded another repository
- **THEN** delivery ends with `run_repository_mismatch` and creates, pushes and changes nothing

#### Scenario: Shared-history fork
- **WHEN** the integration commit exists in the named repository because a fork or sibling repository shares its history, but the trusted binding names a different repository, issue, content digest or integration receipt
- **THEN** delivery ends with `run_repository_mismatch` before any push or `gh` call, even though the commit exists

#### Scenario: Binding missing
- **WHEN** no trusted binding exists for the run in autonomous mode, the integration commit exists in the named repository and origin resolves
- **THEN** delivery ends with `run_binding_missing` and creates, pushes and changes nothing

#### Scenario: Binding unreadable is not downgraded
- **WHEN** the binding store is unreadable or the binding is malformed in autonomous mode
- **THEN** delivery ends with `run_binding_missing` and does not fall back to the commit check or to manual mode

#### Scenario: Binding matches
- **WHEN** the trusted binding names this run id, repository, issue, content digest and integration receipt, and the commit exists in the repository
- **THEN** delivery proceeds and records `binding: bound`

#### Scenario: Explicit manual path
- **WHEN** an operator passes `--manual-unbound`, the binding store reads successfully and confirms no binding for the run, and the commit, recorded-repository and destination checks pass
- **THEN** delivery proceeds and records `binding: manual_unbound`

#### Scenario: Manual mode with an unreadable store
- **WHEN** `--manual-unbound` is passed and the binding store cannot be read
- **THEN** delivery ends with `run_binding_missing` and pushes and creates nothing

#### Scenario: Manual mode with a malformed binding
- **WHEN** `--manual-unbound` is passed and a binding exists but is malformed or fails verification
- **THEN** delivery ends with `run_binding_missing` and does not use the legacy checks

#### Scenario: Manual mode with a mismatched binding
- **WHEN** `--manual-unbound` is passed and a binding exists that names another repository, issue, content digest or receipt
- **THEN** delivery ends with `run_repository_mismatch` and does not use the legacy checks

#### Scenario: Manual path is never chosen automatically
- **WHEN** autonomous delivery finds no binding and no `--manual-unbound` was passed
- **THEN** delivery ends with `run_binding_missing`, and no other mode is tried

#### Scenario: Same repository, two spellings
- **WHEN** origin is `git@github.com:Me/Proj.git` in one checkout and `https://github.com/me/proj` in another
- **THEN** both resolve to the same key and the same Verdict home

#### Scenario: Push succeeds
- **WHEN** the gate passes and the create-only push succeeds
- **THEN** the worktree is removed, after the quiescence evidence above, and `git worktree list` no longer names it before the ready gate starts

#### Scenario: Gate rejects the push
- **WHEN** the pre-push hook exits non-zero inside the delivery worktree
- **THEN** delivery ends with `vgate_rejected`, the worktree is removed and no PR exists

#### Scenario: Push times out
- **WHEN** the push exceeds the push timeout
- **THEN** delivery ends the push process group, ends with `push_failed`, and the worktree is removed

#### Scenario: Interrupted delivery
- **WHEN** delivery receives `SIGINT` or `SIGTERM` while the push runs
- **THEN** the push process group is ended and reaped, the scan finds no holder, the delivery's own worktree is removed with `git worktree remove --force`, no prune runs, and the signal still ends the process

#### Scenario: A survivor with its directory in the worktree
- **WHEN** a push ends normally or by failure but a process it started, outside the push's process group, still has its working directory or an open file inside the worktree
- **THEN** delivery retains the worktree and reports it, and does not remove it

#### Scenario: Quiescence cannot be determined
- **WHEN** the scan of processes cannot run
- **THEN** delivery retains the worktree and reports it

#### Scenario: Killed delivery leaves a worktree
- **WHEN** delivery is killed without a chance to run cleanup and a later `verdict deliver` of the same repository starts
- **THEN** that delivery reports the retained worktree with its path and the manual removal command, does not remove it, does not prune, and creates its own worktree at a new path

#### Scenario: Parent killed while the push runs
- **WHEN** delivery is killed with `SIGKILL` while its push, started in its own process group, is still running
- **THEN** the run lock stays held while the push holds it, a later delivery leaves the worktree alone, and the worktree is still retained and reported, not removed, after the push has exited

#### Scenario: A child drops the lock and survives
- **WHEN** delivery is killed with `SIGKILL`, the push process exits, and a real child it started has closed its inherited lock descriptor and keeps running inside the worktree
- **THEN** the run lock reads free, a later delivery still does not remove or sweep the worktree, reports it as retained, and the surviving process keeps its working tree intact

#### Scenario: Lock cannot be inherited
- **WHEN** delivery cannot take the run lock or cannot pass it to the push process
- **THEN** it ends with `delivery_protection_unavailable` before the push and creates and pushes nothing

#### Scenario: Uncertain ownership is left alone
- **WHEN** a worktree's lock or ownership record is missing, unreadable or names another repository
- **THEN** delivery leaves that worktree and its git registration untouched and does not remove it

#### Scenario: No global prune
- **WHEN** a delivery runs while the repository has another prunable worktree it does not own
- **THEN** that worktree's git registration is unchanged afterwards

#### Scenario: A live delivery is left alone
- **WHEN** a later delivery finds a worktree whose run lock is held, by a running delivery or by a surviving push
- **THEN** it leaves that worktree alone

#### Scenario: Repair worktrees are not delivery's
- **WHEN** a delivery runs while a repair worktree exists under the repair capability's own directory
- **THEN** delivery does not list as its own, remove, prune or modify it

#### Scenario: Second delivery of the same run
- **WHEN** a delivery of run R starts while another delivery of run R holds its lock
- **THEN** it ends with `delivery_in_progress` and creates, pushes and changes nothing

#### Scenario: No environment is built
- **WHEN** delivery creates its worktree
- **THEN** the worktree has no virtual environment and the pre-push gate runs with the main checkout's tools

#### Scenario: Review uses its own checkout
- **WHEN** the extra cross-family review runs while the caller's checkout is at another commit
- **THEN** the reviewer reads a detached worktree at the integration commit and that worktree is removed, by its own path, when the review returns

### Requirement: Delivery records the PR before the ready gate

After the draft PR exists and before the ready gate runs, delivery SHALL write `delivery-pending.json` next to the run with `ready` false and reason `ready_gate_pending`. It SHALL carry the run id, issue number, PR URL, branch, base branch, integration commit, receipt digest, events digest and repository, and SHALL be written atomically as a single file. The pending record is identity only: it says which PR belongs to the run and SHALL NOT be treated as evidence that review or CI passed. When the final `delivery.json` is written, delivery SHALL remove `delivery-pending.json` and `delivery-ready-evidence.json` if it can; if `delivery.json` and a pending record both exist, `delivery.json` wins. A failure to write the pending record SHALL end delivery with `record_write_failed` before the ready gate runs and SHALL leave the PR a draft. A retry that finds a valid `delivery-pending.json` and no `delivery.json` SHALL NOT push or create a PR, SHALL read the PR, and SHALL end with `pr_not_open` when it is no longer open and with `head_moved` when its head is not an accepted head (see "A retry adopts this run's ready PR"). A pending record whose run id, issue, branch, base, integration commit, digests or repository differs from the plan SHALL end with `delivery_record_mismatch` and run no command. Delivery SHALL write only its own records; the durable binding of repository, issue and content digest to a run, stage tracking, reconciliation and closeout are owned by the story lifecycle (#1434), and delivery SHALL NOT claim them.

#### Scenario: Pending record precedes the gate
- **WHEN** the draft PR has just been created
- **THEN** `delivery-pending.json` exists with `ready` false before any check-run or review call is made

#### Scenario: Pending record is not evidence
- **WHEN** a valid pending record exists for an open ready PR and no gate evidence exists
- **THEN** delivery does not report the PR delivered on the strength of the pending record

#### Scenario: Final record write fails after the PR was marked ready
- **WHEN** the ready gate marks the PR ready and writing `delivery.json` then fails
- **THEN** delivery ends with `record_write_failed`, and `delivery-pending.json` and `delivery-ready-evidence.json` still name the PR and the evidence

#### Scenario: Pending record cannot be written
- **WHEN** writing `delivery-pending.json` fails
- **THEN** delivery ends with `record_write_failed`, the PR stays a draft and no check-run, review or `gh pr ready` call is made

#### Scenario: Retry with a draft PR
- **WHEN** a valid pending record exists, there is no `delivery.json`, and the PR is an open draft at an accepted head
- **THEN** delivery pushes and creates nothing, runs the ready gate on that PR and writes the final record

#### Scenario: Pending record for another run
- **WHEN** `delivery-pending.json` names a different run id, integration commit, digest, branch or repository
- **THEN** delivery ends with `delivery_record_mismatch` and runs no command

#### Scenario: The PR was closed meanwhile
- **WHEN** a valid pending record exists and the PR is closed or merged
- **THEN** delivery ends with `pr_not_open` and changes nothing

#### Scenario: Final record removes the transient records
- **WHEN** `delivery.json` is written
- **THEN** `delivery-pending.json` and `delivery-ready-evidence.json` are removed, and a failure to remove them does not fail delivery

### Requirement: Delivery records its gate evidence before marking ready

Before it runs `gh pr ready`, delivery SHALL write `delivery-ready-evidence.json` atomically next to the run. It SHALL carry the repository, PR URL, the exact head SHA the evidence is for, the cross-family review result (reviewer route, family, verdict and a digest of the review output), the required checks with their conclusions on that head, and the time they were collected. A failure to write it SHALL end delivery with `record_write_failed` and SHALL leave the PR a draft, so a PR is never marked ready without durable evidence of why. Evidence is valid only for the head it names and only for the repository it names.

#### Scenario: Evidence precedes ready
- **WHEN** the review has passed and all required checks are green on the head SHA
- **THEN** `delivery-ready-evidence.json` exists for that head before `gh pr ready` is called

#### Scenario: Evidence cannot be written
- **WHEN** writing `delivery-ready-evidence.json` fails
- **THEN** delivery ends with `record_write_failed`, `gh pr ready` is not called and the PR stays a draft

#### Scenario: Evidence for another head
- **WHEN** `delivery-ready-evidence.json` names a head SHA other than the PR's current head
- **THEN** the evidence is not valid for that head

### Requirement: A retry adopts this run's ready PR

Delivery SHALL adopt an open, non-draft PR for the branch, ending with `adopted_ready` and a final record with `ready` true and reason `adopted_ready`, only when it holds both of these:

1. Identity. The PR is open; its head branch is the run's branch and its base branch is the run's base; its head SHA is an accepted head; and either a valid `delivery-pending.json` names the same PR URL or the PR body carries this run's `verdict-create` marker. An accepted head is the integration commit, or the tip of a chain of recorded repair commits that each verify as a direct descendant of the previous accepted head and were recorded by the repair capability before they were pushed; while no repair record exists the integration commit is the only accepted head.
2. Gate evidence. A valid `delivery-ready-evidence.json` for this repository, this PR and this exact head records a passing cross-family review and green required checks; or, when there is no such evidence, delivery revalidates, running the review and collecting the required checks on the PR's current head, and both pass.

The marker and the pending record establish only identity; they SHALL NOT satisfy the second condition. A revalidation that does not pass SHALL end delivery with the gate's named reason (`ci_red`, `ci_pending`, `review_failed`, `no_cross_family_reviewer` or `head_moved`), SHALL record nothing as delivered and SHALL NOT change the PR, including not marking it draft. Adoption SHALL NOT call `gh pr ready` and SHALL record whether its evidence was `recorded` or `revalidated`. When the identity condition fails, delivery SHALL end with `pr_not_draft` and change nothing. `adopted_ready` SHALL be a successful status.

#### Scenario: Ready PR left by a failed record write
- **WHEN** a run's PR was marked ready with evidence recorded, the final record was never written, and delivery is retried
- **THEN** delivery ends with `adopted_ready` with evidence `recorded`, writes `delivery.json` with `ready` true, makes no push, create or `gh pr ready` call, and exits successfully

#### Scenario: PR readied by hand after failed checks
- **WHEN** a run's PR has a pending record or marker, its checks failed or its review did not pass, someone marked it ready by hand, and delivery is retried
- **THEN** no evidence exists, delivery revalidates on the current head, ends with the gate's named reason, records nothing as delivered and leaves the PR as it is

#### Scenario: PR readied by hand and now green
- **WHEN** the same PR has since passed review and every required check on its head
- **THEN** delivery ends with `adopted_ready` with evidence `revalidated`

#### Scenario: Ready PR with the run's marker and no pending record
- **WHEN** an open ready PR carries the run's marker, is at an accepted head, its branches match and valid evidence exists for that head
- **THEN** delivery adopts it

#### Scenario: Evidence is for an older head
- **WHEN** the ready PR is at an accepted head but the only evidence names a different head
- **THEN** delivery revalidates on the current head instead of adopting

#### Scenario: Head is a verified repair descendant
- **WHEN** the PR head is the tip of a chain of recorded repair commits, each a direct descendant of the previous accepted head
- **THEN** the head is accepted and evidence must name that exact tip

#### Scenario: Revalidation judges the exact head
- **WHEN** delivery revalidates a PR whose head is an accepted repair descendant
- **THEN** the reviewer reads a detached worktree checked out at that exact head, not the integration commit, and the checks are collected for that same SHA

#### Scenario: Revalidation head cannot be checked out
- **WHEN** the accepted head cannot be fetched or checked out exactly
- **THEN** delivery ends with `head_moved` and runs no review, collects no checks and changes nothing

#### Scenario: Head is not on the recorded chain
- **WHEN** the PR head is a commit that no recorded repair record accounts for
- **THEN** delivery ends with `pr_not_draft` and changes nothing

#### Scenario: Someone else's ready PR
- **WHEN** an open ready PR for the branch has neither a pending record naming it nor the run's marker
- **THEN** delivery ends with `pr_not_draft` and changes nothing

#### Scenario: Ready PR on another base
- **WHEN** a ready PR matches the run's marker and head but its base branch is not the run's base
- **THEN** delivery ends with `pr_not_draft` and changes nothing

### Requirement: Every GitHub call names the repository from origin

Delivery SHALL resolve the repository once, as `OWNER/REPO`, from the effective URLs of origin in the explicitly named repository root, and SHALL end with `origin_unresolved` before any push or GitHub call only when origin is absent or its URLs cannot be read. The effective URLs are the ones git itself would use after every rewrite: for fetch, `git remote get-url --all origin` (which applies `url.<base>.insteadOf`), and for push, `git remote get-url --push --all origin` (which applies `remote.origin.pushurl` and `url.<base>.pushInsteadOf`). Delivery SHALL normalize each of them to a github.com `OWNER/REPO` identity and SHALL end with `origin_ambiguous` before any push, pull request or other mutation when origin has more than one effective fetch URL or more than one effective push URL, when any effective URL is not a github.com repository (including a URL for another host), or when the fetch identity and the push identity differ. A rewritten URL is accepted only when the rewrite result is the single destination all of them agree on. One function SHALL parse each effective URL to a host, an owner and a name. The host SHALL be `github.com` or `www.github.com`, compared without regard to case; one trailing `/` and then one trailing `.git` are removed from the path, which must then be exactly `OWNER/REPO`; each of owner and name SHALL match `^[A-Za-z0-9._-]+$` and SHALL NOT be `.` or `..` (the allowlist issue intake already requires of the resolver, with the two dot names added because they match it but are path components). Any other URL is not a github.com repository (`origin_ambiguous`). Userinfo SHALL never take part in identity: it is discarded before any comparison. An effective URL whose userinfo is a credential SHALL end delivery with `origin_credentials_in_url` before any push, pull request or other mutation, and SHALL NOT be accepted with the userinfo stripped. For `https://` and `http://` URLs any userinfo is a credential (a username alone, `user:password`, or a token in either position). For `ssh://` and scp-style URLs the only accepted userinfo is the user `git` with no password; any other userinfo is a credential. The refusal comes from the URL after every rewrite, so a `url.<base>.insteadOf` or `pushInsteadOf` rule that adds credentials is refused exactly like a configured one; it takes precedence over `origin_ambiguous` and `origin_changed`; and its message is fixed text that contains no part of any URL. The parse SHALL keep only the host, owner and name and a flag that userinfo was present, and SHALL drop the userinfo text. Two identities are the same repository when their owner and name are equal after ASCII lowercasing, and that is the only comparison: the resolver SHALL expose it, and every comparison of fetch with push, of the earlier resolution with the push worktree's, of the resolved identity with the trusted run binding, with the recorded `repository` and with the Verdict home key SHALL use it, so `https://github.com/Owner/Repo.git` and `git@github.com:owner/repo` are one repository. Records keep the spelling the resolver returned and never use it to compare. The resolver SHALL be a single shared module that delivery owns and that other capabilities (the doctor, the story lifecycle, issue intake and repair) import, so no second origin parser exists. It SHALL take the repository root as an explicit argument, SHALL return a frozen result holding only the root, the owner and name (spelled as in the effective fetch URL), the `OWNER/REPO` identity and the key, SHALL NOT carry, return, store, log or serialize any effective URL in any field, public or private, so that the result's `repr`, `str`, attribute dictionary and every serialized form contain no URL (a field that is merely hidden from `repr` is not enough), and SHALL read only git configuration, and SHALL need no run, no network and no current directory, so it is usable before any run exists. Delivery SHALL push by the remote name `origin` and never by a URL taken from the resolver, because a URL printed by git is not a fixed point under chained `url.<base>.insteadOf` rewrites: when an alias is rewritten to one repository whose URL is itself rewritten to another, `git remote get-url --push origin` returns the first, and passing that URL back to git reaches the second. Git resolves a remote against configuration that depends on where and how it runs: conditional includes such as `includeIf "onbranch:..."` and `gitdir:` apply in one checkout and not in a detached worktree, and environment such as `GIT_CONFIG_COUNT`, `GIT_CONFIG_GLOBAL` or `GIT_DIR` can add or change rewrites. So the identity that matters is the one git uses for the push itself. Immediately before the push, in the same step that starts it, delivery SHALL resolve the effective fetch URLs (`git remote get-url --all origin`) and push URLs (`git remote get-url --push --all origin`) by running those git commands with the exact push worktree as the working directory and with the same environment, user and system configuration, and global configuration as the `git push origin` it is about to start, and SHALL treat that resolution, not the earlier one made from the repository root, as the effective one. It SHALL compare the fetch identity and the push identity from it with both the identity it resolved earlier and the identity named by the trusted run binding (when the mode has a binding), and SHALL end with `origin_changed`, before any mutation and pushing nothing, when any of them differs under that comparison (a difference of letter case alone is not a difference), and with `origin_ambiguous` when that resolution is itself ambiguous, or with `origin_credentials_in_url` when it finds a credential. After the push it SHALL confirm through the same named remote, from the same directory and environment, that the branch exists at the integration commit and SHALL end with `push_failed` otherwise, so the identity used for `gh` is the repository that actually received the push. Delivery SHALL name the same repository, the one resolved from the push worktree, on every `gh` call: `--repo OWNER/REPO` on `gh pr list`, `gh pr create`, `gh pr view`, `gh pr ready` and `gh issue view`, and literal `repos/OWNER/REPO/...` paths instead of `{owner}/{repo}` placeholders on `gh api`. `gh --version` and `gh auth status` are not repository calls. The repository SHALL be recorded as `repository` in `delivery-pending.json`, `delivery-ready-evidence.json` and `delivery.json`.

#### Scenario: Fork with an upstream remote
- **WHEN** origin is `me/proj` and a second remote `upstream` is `org/proj`
- **THEN** every repository-targeting `gh` call carries `me/proj` and none targets `org/proj`

#### Scenario: Rewrite changes the destination
- **WHEN** origin's configured URL is `https://github.com/me/proj` but `url.<base>.insteadOf` rewrites it to a different github.com repository
- **THEN** the effective fetch URL is used, so the identity is the rewritten repository and every `gh` call and the push name it

#### Scenario: Push rewrite diverges from fetch
- **WHEN** a `pushurl` or `pushInsteadOf` makes the effective push repository differ from the effective fetch repository
- **THEN** delivery ends with `origin_ambiguous` before any push or `gh` call and changes nothing

#### Scenario: Multiple destinations
- **WHEN** origin has more than one URL, or more than one push URL
- **THEN** delivery ends with `origin_ambiguous` before any push or `gh` call and changes nothing

#### Scenario: Push URL is not GitHub
- **WHEN** the effective push URL is not a github.com repository while the fetch URL is
- **THEN** delivery ends with `origin_ambiguous` and changes nothing

#### Scenario: Origin is absent
- **WHEN** origin is missing or its URLs cannot be read
- **THEN** delivery ends with `origin_unresolved` and neither pushes nor calls `gh`

#### Scenario: Origin is not GitHub
- **WHEN** an effective origin URL points at another host or is not a GitHub repository
- **THEN** delivery ends with `origin_ambiguous` and neither pushes nor calls `gh`

#### Scenario: Chained alias rewrite
- **WHEN** origin is `alias:proj.git`, `alias:` is rewritten to `https://github.com/owner/` and that is in turn rewritten to `https://github.com/other/`
- **THEN** delivery resolves the identity git uses for the named remote (`owner/proj`), pushes by the name `origin` and not by the printed URL, and names `owner/proj` on every `gh` call, so the push and the `gh` calls reach the same repository

#### Scenario: Printed URL would reach another repository
- **WHEN** the URL printed for origin, passed back to git, would be rewritten to a different repository
- **THEN** delivery still pushes by the remote name and never passes the printed URL to `git push`

#### Scenario: Rewrite changes between resolution and push
- **WHEN** a rewrite rule is added or changed after delivery resolved origin and before it starts the push
- **THEN** delivery ends with `origin_changed` before pushing

#### Scenario: Conditional config resolves differently in the push worktree
- **WHEN** `includeIf "onbranch:main"` supplies a rewrite of `https://github.com/A/` to `https://github.com/B/`, the root checkout is on `main` and resolves `B/proj`, and the detached push worktree does not match the condition and resolves `A/proj`
- **THEN** delivery resolves from the push worktree, finds `A/proj`, ends with `origin_changed` before any push because it differs from the earlier identity, and never pushes to `B/proj`

#### Scenario: Conditional config agrees with the binding only in the worktree
- **WHEN** the root checkout's resolution matches the trusted binding but the push worktree's resolution does not
- **THEN** delivery ends with `origin_changed` before any mutation, because it compares the push worktree's identities with the binding as well as with the earlier identity

#### Scenario: Environment rewrite reaches only the push
- **WHEN** the environment the push will run with (for example `GIT_CONFIG_COUNT` with a `url.<base>.insteadOf` entry) rewrites origin to a different repository than the root checkout resolved
- **THEN** delivery resolves with that same environment, ends with `origin_changed` before any push, and pushes nothing

#### Scenario: Fetch and push identities both checked in the worktree
- **WHEN** the push worktree's fetch identity matches the earlier identity but its push identity does not, or the reverse
- **THEN** delivery ends with `origin_changed` before any push

#### Scenario: Same resolution in the worktree
- **WHEN** the push worktree's fetch and push identities equal the earlier identity and the trusted binding's repository
- **THEN** delivery proceeds to push by the name `origin`

#### Scenario: Branch absent after the push
- **WHEN** the push returns success but the named remote does not list the branch at the integration commit
- **THEN** delivery ends with `push_failed` and creates no PR

#### Scenario: Resolver before any run
- **WHEN** the resolver is called with a repository root and no run exists
- **THEN** it returns the identity and key without reading any run or the working directory

#### Scenario: Both URL forms resolve
- **WHEN** origin is `git@github.com:me/proj.git` or `https://github.com/me/proj`
- **THEN** both resolve to `me/proj`

#### Scenario: The result carries no URL
- **WHEN** origin is the plain `https://github.com/me/proj.git` and the resolver returns its result
- **THEN** the result has no field, public or private, that holds a URL, and its `repr`, its `str`, its attribute dictionary and its JSON and pickle forms contain neither `://` nor `@`, and the result is frozen

#### Scenario: HTTPS with a credential is refused, not stripped
- **WHEN** origin is `https://x-access-token:<fake token>@github.com/me/proj.git`, or `https://<fake token>@github.com/me/proj`, or `https://:<fake password>@github.com/me/proj`, or `https://git@github.com/me/proj`
- **THEN** delivery ends with `origin_credentials_in_url` before any push, pull request or other mutation, pushes nothing and calls no `gh`, and the captured output, the exception text, the result's `repr` and every written record contain neither fake secret nor any part of the URL

#### Scenario: A rewrite adds credentials
- **WHEN** origin is `https://github.com/me/proj` and `url."https://deploy:<fake password>@github.com/".insteadOf` (or `pushInsteadOf`, or `remote.origin.pushurl`) makes an effective URL carry that password
- **THEN** delivery ends with `origin_credentials_in_url` before any push or `gh` call, even though the configured origin text carries no credential, and the captured output, the exception text, the result's `repr` and every written record contain no fake secret

#### Scenario: A credential appears only in the push worktree
- **WHEN** the resolution from the repository root is clean and the resolution from the push worktree (through `includeIf` or `GIT_CONFIG_COUNT`) yields a URL that carries a fake token
- **THEN** delivery ends with `origin_credentials_in_url`, not `origin_changed`, before any push, and nothing it prints, raises or writes contains the fake token

#### Scenario: SSH userinfo
- **WHEN** origin is `git@github.com:me/proj.git` or `ssh://git@github.com/me/proj`
- **THEN** both are accepted and resolve to `me/proj`
- **WHEN** origin is `ssh://deploy:<fake password>@github.com/me/proj` or `deploy@github.com:me/proj`
- **THEN** delivery ends with `origin_credentials_in_url` and neither the output nor the exception contains the fake password

#### Scenario: A credential on another host
- **WHEN** origin is `https://user:<fake password>@example.com/me/proj`
- **THEN** delivery ends with `origin_credentials_in_url` and no output, exception or record contains the fake password

#### Scenario: One identity across spellings and case
- **WHEN** the effective fetch URL is `https://github.com/Owner/Repo.git` and the effective push URL is `git@github.com:owner/repo`
- **THEN** they are one identity, delivery proceeds and does not end with `origin_ambiguous`

#### Scenario: Case alone is no change
- **WHEN** the identity from the root is `Owner/Repo`, the identity from the push worktree is `owner/repo` and the trusted run binding names `OWNER/repo`
- **THEN** delivery does not end with `origin_changed` or a binding refusal and pushes by the name `origin`

#### Scenario: Records keep the spelling and compare without case
- **WHEN** a pending record names `Owner/Repo` and origin now resolves to `owner/repo`
- **THEN** delivery does not end with `delivery_record_mismatch`, rewrites no record spelling, and the Verdict home key is the same as for any other case spelling of that repository

#### Scenario: Different names are different repositories
- **WHEN** one identity is `owner/repo` and the other is `owner/repo2` or `owner2/repo`
- **THEN** they are different identities

#### Scenario: Owner and name allowlist
- **WHEN** an effective URL is `https://github.com/me/pro%6Aj`, `https://github.com/me/pro j`, `https://github.com/me/..`, `https://github.com/me/proj/extra`, `https://github.com/me/proj?x=1`, `https://github.com/me/` or `https://github.com/me`
- **THEN** delivery ends with `origin_ambiguous` and no output contains the rejected text of the URL beyond the fixed reason

#### Scenario: Every failure has a reason code
- **WHEN** the resolver cannot give an identity
- **THEN** it raises one error that carries exactly one of `origin_unresolved`, `origin_ambiguous` or `origin_credentials_in_url` and fixed text, so that a consumer such as issue intake can map any failure to its own reason (intake maps all three to `repository_unknown`) without reading a message

#### Scenario: Repository changed between attempts
- **WHEN** a pending record, evidence or final record names one repository and origin now resolves to another
- **THEN** delivery ends with `delivery_record_mismatch` and runs no command

### Requirement: Git diagnostics are redacted before they are logged or returned

Delivery SHALL pass every piece of Git diagnostic text through one redaction function before it is cut to a tail, logged, written to a record, placed in an exception or returned. That text is the stdout and stderr of every `git` command delivery runs and the output of the pre-push gate, which includes the gate output tail of `vgate_rejected` and the text of `push_failed`, `branch_exists` and every `origin_*` refusal. The function SHALL live in the shared resolver module, so no second one exists. It SHALL remove the userinfo, and the `@` that ends it, from every URL that has a scheme (`scheme://userinfo@host/...` becomes `scheme://host/...`), taking the userinfo to be everything between `://` and the last `@` before the next `/`, `?`, `#`, quote or whitespace, and SHALL remove any userinfo other than the user `git` with no password from an scp-style `userinfo@host:path`. Redaction SHALL run before the tail is cut, so that a cut cannot leave part of a secret. If redaction raises, the text SHALL be replaced by the fixed text `diagnostic withheld`; unredacted text SHALL NOT be a fallback. An error from the resolver or from a git command SHALL carry a reason code and fixed text, and SHALL NOT carry a URL or an unredacted diagnostic. The resolver SHALL write no log record that contains a URL.

Tests for this requirement SHALL use synthetic sentinels only: a fake token and a fake password that are generated at run time, that do not match the format of any real credential and are never read from the environment. They SHALL check that a sentinel is absent from every surface (captured stdout and stderr, captured logs, the `repr`, `str`, attribute dictionary and serialized form of each result, the text of each exception and each written record) by computing the boolean first and asserting on it with a message that names the surface and not the data, so that a failing run does not print the sentinel in an assertion, a traceback, a local variable or a parametrized test id, and the suite SHALL NOT run with `--showlocals`. They SHALL run against local temporary repositories with `HOME`, `XDG_CONFIG_HOME` and `VERDICT_HOME` set to temporary directories, `GIT_CONFIG_GLOBAL` and `GIT_CONFIG_SYSTEM` pointed at an empty file, `GIT_CONFIG_NOSYSTEM=1`, and no network, so the user's own Git configuration, credential helpers and rewrite rules cannot change a result; a URL for `github.com` is only ever read from configuration and never contacted. A test that cannot set up this isolation SHALL fail, not skip.

#### Scenario: Redaction removes userinfo from every URL form
- **WHEN** a diagnostic contains `https://user:<fake password>@github.com/me/proj`, `https://<fake token>@github.com/me/proj`, `ssh://deploy:<fake password>@github.com/me/proj`, `deploy:<fake password>@github.com:me/proj` and `https://git:<fake token>@example.com/x` (several in one line, one in quotes, one followed by punctuation)
- **THEN** the redacted text contains neither fake secret and still contains the hosts and paths, and `git@github.com:me/proj` is left as it is

#### Scenario: A password containing an at sign
- **WHEN** a diagnostic contains `https://user:<fake password containing an @>@github.com/me/proj` (the password has an `@` inside it)
- **THEN** the redacted text contains no part of the password, on either side of its inner `@`

#### Scenario: The gate output tail is redacted
- **WHEN** the pre-push hook prints `remote: https://user:<fake password>@github.com/me/proj` among many lines and exits non-zero
- **THEN** delivery ends with `vgate_rejected`, the tail it returns, logs and writes contains no fake password and no part of one, and the tail is still the last lines of the redacted output

#### Scenario: A cut cannot split a secret
- **WHEN** the line with the URL falls across the boundary where the output would be cut to its tail
- **THEN** no fragment of the fake password or the fake token is in the tail

#### Scenario: A failing git command whose stderr contains the URL
- **WHEN** a git test double that fails writes `fatal: unable to access 'https://user:<fake password>@github.com/me/proj/': 403` to stderr during the push, during the listing after it and during the resolution from the push worktree
- **THEN** delivery ends with `push_failed` (or the matching reason), and the captured output, the captured logs, the exception text, the result's `repr` and every written record contain no fake password

#### Scenario: Redaction fails
- **WHEN** the redaction function raises on a diagnostic that carries a fake token
- **THEN** the returned and recorded text is `diagnostic withheld` and contains no fake token

#### Scenario: A failing assertion does not print the sentinel
- **WHEN** a leak test fails because a sentinel is present in a surface
- **THEN** its report names the surface and contains no sentinel, and no test id, fixture value or local variable shown in it carries one

#### Scenario: Tests do not read the user's configuration
- **WHEN** the tests for the resolver run on a machine whose own global Git configuration holds an `insteadOf` rule and a credential helper
- **THEN** results are unchanged, because `HOME`, `XDG_CONFIG_HOME`, `GIT_CONFIG_GLOBAL` and `GIT_CONFIG_SYSTEM` point at temporary or empty paths and no network is opened

### Requirement: Repair pushes are separate from create-only publish

The create-only publish of the integration commit SHALL remain the only push delivery performs. Any later push to the PR branch to repair a red or blocked PR belongs to the repair capability, which SHALL record its repair intent, the commit it is about to push and that commit's parent before it pushes, SHALL own and clean up its own worktrees outside delivery's directory, and SHALL leave a recorded lineage that delivery can verify link by link. Delivery SHALL accept a repair head only by verifying that recorded chain, never by trusting the branch or a pull request body.

#### Scenario: Delivery never force-pushes
- **WHEN** a PR branch has moved past the integration commit
- **THEN** delivery does not push, force-push or reset the branch and decides only by the verified chain

#### Scenario: Chain link missing
- **WHEN** a repair commit sits on the PR branch but its repair intent was not recorded before the push
- **THEN** the commit is not an accepted head
