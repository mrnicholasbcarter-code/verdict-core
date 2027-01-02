# Spec Delta

The retry, identity, binding, cleanup, worktree ownership, targeting and diagnostic precedence in this delta SHALL follow the single decision table in `design.md`; these scenarios illustrate it and do not establish alternate precedence.

## MODIFIED Requirements

### Requirement: Push only through the pre-push gate to a Verdict branch

Delivery SHALL push the receipt-verified integration commit to `verdict/issue-N-<slug>` with a create-only push, so that the pre-push vgate runs and an existing remote branch is never moved. It SHALL NOT set `VERDICT_PREPUSH_SKIP` and SHALL NOT overwrite a branch. A branch that already exists at another commit before the push starts, or that another writer creates while the push is in flight so that the create-only push is refused, SHALL end delivery with `branch_exists`; a branch that is absent or at another commit only after a push that exited zero is `push_failed`. A gate rejection SHALL end delivery with `vgate_rejected` and the gate output tail, which SHALL be classified on the whole output before any tail is cut and withheld whole when it is suspect (see "Suspect diagnostics are withheld whole before they are logged or returned"). A push that times out, a failed listing after the push, and a branch that is absent or not at the integration commit after a successful push SHALL each end delivery with `push_failed` and create no PR. Delivery SHALL push from a directory whose checkout is the integration commit with a clean working tree, because the pre-push gate tests the checkout and not the pushed commit. By default that directory is a detached worktree that delivery creates itself and removes (see "Delivery pushes from its own worktree"). When the operator names a directory with `--push-from`, delivery SHALL push from exactly that directory, SHALL NOT create a worktree, and SHALL check before pushing that it has the integration commit checked out with a clean working tree, ending with `worktree_not_at_integration_commit` otherwise.

#### Scenario: The checkout is not at the integration commit
- **WHEN** the operator passes `--push-from DIR` and the separate push worktree `DIR` is at another commit, or has uncommitted or untracked changes
- **THEN** delivery ends with `worktree_not_at_integration_commit`, creates no worktree and nothing is pushed or created

#### Scenario: Protected checkout or alias selected for push
- **WHEN** `--push-from` names a protected checkout, a symlink into it, or a directory whose separation cannot be verified
- **THEN** delivery refuses with `push_worktree_not_isolated` before the gate, push or PR mutation, even if the checkout is clean and at the integration commit

#### Scenario: The explicit directory is exactly right
- **WHEN** the operator passes `--push-from DIR` and the separate push worktree `DIR` is at the integration commit with a clean working tree
- **THEN** delivery pushes from `DIR` and creates no push worktree; a fresh review still uses its own detached worktree

#### Scenario: Gate rejects the push
- **WHEN** the pre-push hook exits non-zero
- **THEN** delivery ends with `vgate_rejected` and no PR exists

#### Scenario: Another writer creates the branch during the push
- **WHEN** the branch appears on the remote, even at an ancestor of the integration commit, after delivery checked that it was absent
- **THEN** delivery ends with `branch_exists` and the other writer's branch is unchanged

### Requirement: Draft PR, ready only after cross-family review and green CI

Delivery SHALL open a draft PR whose body carries `Refs #N`, the run id, the events digest and the OpenSpec change id, and SHALL NOT use a closing keyword. It SHALL mark the PR ready only when two conditions hold. First, every required check passes on the exact head SHA. Second, a reviewer from a model family different from every implementer has passed the change. The in-run review SHALL count as cross-family only when the receipt names the reviewer route and the reviewer's family is none of the implementer families; a passing review that names no reviewer route SHALL be refused. If the in-run review used route-level independence, delivery SHALL run an extra cross-family review on the PR diff first. Delivery SHALL read every page of check runs, SHALL re-read the PR head immediately before marking it ready, and SHALL stop with `head_moved` if it is no longer the reviewed SHA. Immediately after `gh pr ready`, even on an uncertain response, re-read the open PR, repository, branches, head and draft flag. Project READY only for the same verified identity, non-draft and exact evidenced SHA; otherwise stop with `ready_unproven` without merging or reverting to draft. It SHALL reuse an open PR for the branch only while that PR is a draft, with one exception: a ready PR that is proven to be this run's own is adopted only as described in "A retry adopts this run's ready PR", which requires durable gate evidence for its exact head or a fresh revalidation of that head. A ready PR lacking run identity SHALL end delivery with `pr_not_draft` after the preceding live identity and accepted-head checks in decision-table row 2. Otherwise the PR SHALL stay draft with one of `ci_red`, `ci_pending`, `review_failed`, `no_cross_family_reviewer` or `head_moved`.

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

The delivery GitHub client SHALL expose no merge, approve, close or label operation. Delivery SHALL record completed outcomes in `delivery.json` next to the run subject to the persistence state machine in `design.md` decision-table row 1 and SHALL NOT modify `events.jsonl` or `receipt.json`. Before the ready gate runs, delivery SHALL record the PR identity in `delivery-pending.json`, and before it runs `gh pr ready` it SHALL record its gate evidence in `delivery-ready-evidence.json` (see "Delivery records the PR before the ready gate" and "Delivery records its gate evidence before marking ready"); `delivery.json` remains the only final record. Delivery SHALL NOT create or edit labels and SHALL NOT apply a merge label.

#### Scenario: Record from another run
- **WHEN** `delivery.json` is valid for the same issue but names a different run id, integration commit, receipt digest or events digest
- **THEN** delivery ends with `delivery_record_mismatch` and runs no command

#### Scenario: Record a completed outcome without touching the receipt
- **WHEN** a delivery reaches a state for which the state machine permits a final record
- **THEN** `delivery.json` records run id, integration commit, receipt and events digests, binding mode, branch, head SHA, PR, repository, review evidence, CI result, ready state and reason; preflight/refusal or record-write failures leave existing records unchanged, and the receipt still verifies

#### Scenario: Delivery leaves labels alone
- **WHEN** delivery runs to any outcome
- **THEN** no label is created, edited, added or removed and no merge label is applied

## ADDED Requirements

### Requirement: Delivery pushes from its own worktree

Unless `--push-from` is given, delivery SHALL create a detached worktree of the run's integration commit, push from it through the pre-push gate, and remove it, so that the caller's checkout, index, branch and working tree are never read for the push and never modified, whether they are clean, dirty or at another commit. The run directory SHALL be outside every checkout. Delivery SHALL NOT modify the caller/root checkout. Delivery SHALL allow gate-generated caches only in its own detached push worktree or an explicitly selected separate push worktree. It SHALL refuse the caller, repository root and operator checkout, including aliases and unverifiable separation, before invoking the gate. It SHALL keep its state in a trusted Verdict home per repository, `<verdict home>/repos/<key>/deliver/`, where `<verdict home>` is the configured Verdict home outside every checkout and `<key>` is `<owner>-<repo>-<12 hex>`, the hex being the start of the SHA-256 of `github.com/<owner>/<repo>` built from the identity's ASCII-lowercased owner and name, the one comparison rule of "Every GitHub call names the repository from origin" (so the SSH and HTTPS forms of one origin give one key and different repositories never share one). Delivery SHALL end with `home_inside_checkout`, changing nothing, when that home lies inside the repository root or any worktree of the repository. The repository SHALL be named explicitly (`--repo DIR`, defaulting to the git top-level of the working directory, resolved once) and SHALL NOT be inferred from the run directory, which need not be inside a git checkout. Before any push, pull request or other mutation, delivery SHALL verify the run's binding. In the default (autonomous) mode it SHALL read the trusted run binding recorded by the story lifecycle (#1434) and SHALL require that it names this run id, this repository (the identity resolved from the explicitly named root, compared by that same rule, so letter case alone never makes a binding differ), this issue, this content digest and this run's integration receipt; it SHALL end with `run_binding_missing` when no trusted binding exists for the run and with `run_repository_mismatch` when a binding exists and any of those fields differs, changing nothing in either case. The presence of the integration commit in the repository is necessary and never sufficient: delivery SHALL also check that the commit exists in the named repository, and SHALL still end with `run_repository_mismatch` when it does not, when the run recorded a repository that differs, or when origin does not resolve to the repository identity. A binding that is unreadable, malformed, unverifiable or that names a different run, repository, issue, content digest or receipt SHALL NOT make delivery fall back to the commit check or to any other mode. A separate, explicit manual mode (`--manual-unbound`) MAY be used by an operator delivering a run for which the binding store has been read successfully and confirms that no binding exists; it runs only the commit, recorded-repository and effective-destination checks, SHALL be chosen only by that flag and never by delivery itself or by an autonomous caller, SHALL end with `run_binding_missing` when the store cannot be read or the binding is present but malformed, unreadable or unverifiable, and with `run_repository_mismatch` when a binding exists and differs, and SHALL be recorded in `delivery.json` as `binding: manual_unbound`; autonomous delivery records `binding: bound`. The push worktree SHALL live at `<verdict home>/repos/<key>/deliver/<run id>/<attempt id>/push/worktree`, where `<attempt id>` is new for each delivery so that a retained worktree never blocks or collides with a later one, and SHALL exist only while the push runs; it SHALL be removed before the ready gate and any CI wait begin. Delivery SHALL hold an exclusive non-blocking lock on `<verdict home>/repos/<key>/deliver/<run id>.lock` for the whole delivery and SHALL end with `delivery_in_progress`, changing nothing, when another delivery of the same run holds it. Delivery SHALL remove the worktree, with `git worktree remove --force <its own path>`, only on a path where it has positive evidence that nothing it started can still use the worktree: the push's process group has ended and been reaped, and a scan finds no surviving process whose working directory, root or open files lie inside the worktree. That applies on success, on every failure, on push timeout, on `SIGINT` and on `SIGTERM`. The scan is a veto and never proof: when it finds a holder, or cannot run, delivery SHALL retain the worktree. Delivery SHALL NOT run `git worktree prune` or touch any worktree it does not own. The push SHALL run in its own process group and session and SHALL inherit the run lock, which gives mutual exclusion between deliveries and a hint that the push is alive; a lock that reads free is NOT evidence that the push and everything it started have exited, because a process the push started can close the inherited descriptor and keep running. After abnormal death of delivery (`SIGKILL`, out-of-memory kill, power loss, any end without a recorded `closed` state), delivery SHALL NOT remove or sweep the worktree, however the lock reads and whatever a scan finds, because no evidence of whole-tree quiescence exists; it SHALL retain the worktree and its git registration for manual cleanup, and a later delivery of the repository SHALL report each retained worktree (path, run id and the command `git worktree remove --force <path>`) without removing it. Delivery SHALL fail closed when it cannot establish its protection: it SHALL NOT start the push when the lock cannot be taken or inherited, and it SHALL leave a worktree alone when its lock or ownership record is missing, unreadable or inconclusive. Delivery SHALL NOT run `uv sync` or create a virtual environment in it. A review or revalidation that needs a checkout SHALL use its own short-lived detached worktree, checked out at the exact SHA being judged (the integration commit, or the accepted repair head the PR is at), at `<verdict home>/repos/<key>/deliver/<run id>/<attempt id>/review/worktree`, never the caller's checkout. Delivery SHALL own only worktrees under `<verdict home>/repos/<key>/deliver/` and SHALL remove only the ones it created in the current delivery; worktrees made for repair belong to the repair capability and delivery SHALL NOT remove them.

#### Scenario: Dirty caller checkout at another commit
- **WHEN** the caller's checkout is on another branch with uncommitted and untracked changes and `verdict deliver` runs without `--push-from`
- **THEN** the branch is pushed from a detached worktree at the integration commit, and the caller's HEAD, branch, index and working tree are byte-identical before and after

#### Scenario: Delivery run from an unrelated directory
- **WHEN** `verdict deliver --repo DIR` is run with a working directory outside `DIR`, or inside another repository
- **THEN** the worktree, the lock and the pushed commit all belong to `DIR`, and the working directory's repository is untouched

#### Scenario: Caller and run data stay outside checkout writes
- **WHEN** delivery runs without `--push-from`
- **THEN** run records and locks stay outside all checkouts; gate caches are confined to the isolated push worktree and the caller/root and operator checkouts remain unchanged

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
- **WHEN** an available authoritative store confirms that no trusted binding exists for the run in autonomous mode, the integration commit exists in the named repository and origin resolves
- **THEN** delivery ends with `run_binding_missing` and creates, pushes and changes nothing

#### Scenario: Binding store unavailable is not absence
- **WHEN** the production binding adapter/store is unavailable, unreadable, or returns malformed data in either mode
- **THEN** delivery ends with `run_binding_missing` and changes nothing; it does not treat the store as empty or fall back to commit-only validation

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
- **THEN** the worktree is removed before the ready gate starts only after its owner process group is reaped and a successful whole-tree scan proves no holder; otherwise it is retained and reported

#### Scenario: Gate rejects the push
- **WHEN** the pre-push hook exits non-zero inside the delivery worktree
- **THEN** delivery ends with `vgate_rejected`, removes the worktree only after its owner process group is reaped and a successful whole-tree scan proves no holder (otherwise retains and reports it), and no PR exists

#### Scenario: Push times out
- **WHEN** the push exceeds the push timeout
- **THEN** delivery ends and reaps the push process group, ends with `push_failed`, and removes the worktree only if a successful whole-tree scan proves no holder; otherwise it retains and reports it

#### Scenario: Interrupted delivery
- **WHEN** delivery receives `SIGINT` or `SIGTERM` while the push runs
- **THEN** the push process group is ended and reaped; only a successful whole-tree scan with no holder permits removal of its own worktree with `git worktree remove --force`; otherwise the worktree is retained and reported; no prune runs, and the signal still ends the process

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
- **WHEN** delivery cannot take the run lock or cannot pass it to the push process, including when a supplied push runner does not declare that it holds the lock
- **THEN** it ends with `delivery_protection_unavailable` before the push and creates and pushes nothing

#### Scenario: The lock is closed, never unlocked
- **WHEN** delivery returns while a process the push started still holds the inherited lock descriptor
- **THEN** delivery only closes its own descriptor, so the run lock stays held until that process ends

#### Scenario: An earlier push of the run may still be live
- **WHEN** the run lock reads free but an ownership record of this run names a push session that still has a process in the same boot, or a readable process has its working directory or an open file inside that push worktree, or the record cannot be verified or was interrupted without a recorded session
- **THEN** delivery ends with `delivery_in_progress`, creates, pushes and changes nothing, and keeps the worktree; a process delivery cannot read does not by itself refuse it

#### Scenario: A host with no /proc has only the run lock
- **WHEN** `/proc` does not exist, as on macOS
- **THEN** delivery pushes, the owner record and process checks are skipped, and only a held run lock refuses a second delivery or a story retry

#### Scenario: An unreadable /proc is not an absent one
- **WHEN** `/proc` exists but it, its listing, the boot id or a process's `stat` cannot be read
- **THEN** delivery treats an earlier push as possibly live and does not push

#### Scenario: A story dispatch refused before publishing
- **WHEN** delivery answers a story lifecycle dispatch with `delivery_in_progress` or `delivery_protection_unavailable`
- **THEN** the story records the intent's outcome as blocked and not published, not as completed, and a later dispatch is not answered from that refusal and does not count it as an attempt

#### Scenario: A retry after the earlier push is gone
- **WHEN** delivery was killed, no process of its push session remains and no readable process is inside its worktree
- **THEN** a later delivery of the run may push, from a new worktree, and the retained worktree is left in place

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
- **THEN** the reviewer reads a detached worktree at `<home>/repos/<key>/deliver/<run id>/<attempt id>/review/worktree`, with an independent owner record and lifecycle; it is removed only after its review process is reaped and a successful whole-tree scan proves no holder, otherwise retained and reported

### Requirement: Delivery records the PR before the ready gate

Both delivery and repair SHALL serialize final-record readers and writers under the same run lock. The committed format remains `delivery.json` plus `delivery.sha256`. Before replacing a verified pair or creating the first pair, verify the expected prior state and bound identity. Atomically persist `delivery-replace.json` with the run identity, prior verified digest (or absence), and next digest. Replace the digest first and JSON last, preserving unrelated bytes on repair. Fsync each temporary file before rename and the directory after each rename or unlink. The durable JSON rename commits the replacement. Verify the pair before removing the journal or cleaning transient evidence.

On entry under the lock, before ordinary reads, either caller SHALL reconcile a valid bound journal. If JSON matches the prior digest (or JSON is absent and the journal records prior absence), restore the prior digest or remove the provisional digest. If JSON matches the next digest and the new digest file agrees, retain the committed pair. Accept only reachable combinations of old/new digests and valid bound records; otherwise stop with `delivery_record_invalid` without writes. Remove the journal only after durable reconciliation. Recovery is idempotent and never itself authorizes READY. Without a journal, reject mismatched pairs; never infer a new digest from unverified bytes.

After the draft PR exists and before the ready gate runs, delivery SHALL write `delivery-pending.json` next to the run with `ready` false and reason `ready_gate_pending`. It SHALL carry the run id, issue number, PR URL, branch, base branch, integration commit, receipt digest, events digest and repository, and SHALL be written atomically as a single file. The pending record is identity only: it says which PR belongs to the run and SHALL NOT be treated as evidence that review or CI passed. A valid ready final `delivery.json` is terminal and permits removal of pending/evidence records. A non-ready final record is retryable and does not suppress pending identity or evidence; retain transient records until a ready final record is successfully written. Before commit a failed final write SHALL recover the prior pair. Preflight/refusal outcomes leave existing records unchanged. A failure to remove transient files after a ready final write does not fail delivery. A failure to write the pending record SHALL end delivery with `record_write_failed` before the ready gate runs, SHALL leave existing records unchanged and SHALL leave the PR a draft. A retry with a valid pending record and no valid ready final record SHALL NOT push or create a PR; it SHALL read the PR and apply the ordered identity checks in design decision-table row 2. A non-ready final record does not block this retry. A pending record whose run id, issue, branch, base, integration commit or digests differs from the plan SHALL end with `delivery_record_mismatch` and run no command. If only the repository differs, phase (a) SHALL perform the initial root origin validation needed to establish the mismatch, then phase (b) SHALL end with `delivery_record_mismatch` and run no further command. Delivery SHALL write only its own records; the durable binding of repository, issue and content digest to a run, stage tracking, reconciliation and closeout are owned by the story lifecycle (#1434), and delivery SHALL NOT claim them.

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

#### Scenario: Retry after a completed failed gate
- **WHEN** a completed `ci_red` gate left a valid non-ready final and matching pending record, and the accepted draft now passes review and CI
- **THEN** delivery reruns the gate without another push or create, persists exact-head evidence before marking ready and replaces the non-ready final before removing transients

#### Scenario: Retry with a draft PR
- **WHEN** a valid pending record exists, there is no `delivery.json`, and the PR is an open draft at an accepted head
- **THEN** delivery pushes and creates nothing, runs the ready gate on that PR and writes the final record

#### Scenario: Pending record for another run
- **WHEN** `delivery-pending.json` names a different run id, integration commit, digest, branch or repository
- **THEN** delivery ends with `delivery_record_mismatch`; for a repository mismatch it may run only the initial root origin validation required by phase (a), and it SHALL run no further command after detecting the mismatch

#### Scenario: The PR was closed meanwhile
- **WHEN** a valid pending record exists and the PR is closed or merged
- **THEN** delivery ends with `pr_not_open` and changes nothing

#### Scenario: Only a ready final record supersedes transient records
- **WHEN** a ready final `delivery.json` is successfully written
- **THEN** pending and evidence records may be removed; a non-ready final record leaves them available for retry, and failed final writes leave records unchanged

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

#### Scenario: Interrupted final replacement through either caller
- **WHEN** delivery or repair stops after each durable journal, digest, JSON or cleanup step and either caller retries twice
- **THEN** both observe the prior pair before commit and the new verified pair after commit, without duplicate publication or lost evidence

### Requirement: A retry adopts this run's ready PR

A retry SHALL apply the ordered identity checks in design decision-table row 2 before using either recorded or revalidated gate evidence. If the checks pass, delivery SHALL adopt an open, non-draft PR for the branch, ending with `adopted_ready` and a final record with `ready` true and reason `adopted_ready`, only when it holds both of these:

1. Identity. The PR is open; its base and head repositories both equal the resolved repository, its head branch is the run's branch and its base branch is the run's base; its head SHA is an accepted head; and either a valid `delivery-pending.json` names the same PR URL or the PR body carries this run's `verdict-create` marker. Without a repair record only the integration commit is accepted. Once `ci_repair.json` exists, both entry points defer to repair Decision 7 after repository and branch validation. Only its current pushed or observed head is accepted after reconciliation. Historic heads, including a superseded integration commit, stop with `head_not_current`. Invalid or unreadable lineage never falls back to ordinary delivery.
2. Gate evidence. With repair lineage, repair alone SHALL reconcile READY using its persisted exact-head review and green checks. A non-draft PR without matching evidence SHALL stop with `ready_unproven`; neither entry point may substitute fresh review. All ordinary revalidation scenarios below apply only without lineage. A valid `delivery-ready-evidence.json` for this repository, this PR and this exact head records a passing cross-family review and green required checks; or, when there is no such evidence, delivery revalidates, running the review and collecting the required checks on the PR's current head, and both pass.

The marker and the pending record establish only identity; they SHALL NOT satisfy the second condition. Before gate evidence is considered, an identity failure SHALL use the ordered outcomes in design decision-table row 2: a closed PR is `pr_not_open`; cross-repository or unverifiable repository identity, or mismatched branch/base, is `pr_not_draft`; and an unaccepted head is `head_moved`. A revalidation that does not pass SHALL end delivery with the gate's named reason (`ci_red`, `ci_pending`, `review_failed`, `no_cross_family_reviewer` or `head_moved`), SHALL record nothing as delivered and SHALL NOT change the PR, including not marking it draft. Adoption SHALL NOT call `gh pr ready` and SHALL record whether its evidence was `recorded` or `revalidated`. When repository or branch identity fails, delivery SHALL end with `pr_not_draft`; when identity passes but the head is not accepted, it SHALL end with `head_moved`, following decision-table row 2. `adopted_ready` SHALL be a successful status.

#### Scenario: Both callers reconcile the same repair state
- **WHEN** delivery and repair separately resume identical persisted runs with integration A, superseded repair B and current repair C
- **THEN** both reject rollback to A or B with `head_not_current`, and reject a ready C without its exact evidence with `ready_unproven`
- **AND** if the immediate post-call read fails or shows another head neither projects READY, even when the command succeeded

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
- **WHEN** no repair lineage exists and the ready PR is at an accepted head but the only evidence names a different head
- **THEN** delivery revalidates on the current head instead of adopting

#### Scenario: Head is a verified repair descendant
- **WHEN** the PR head is the current pushed or observed tip of a chain of recorded repair commits, each a direct descendant of the previous accepted head
- **THEN** the head is accepted and evidence must name that exact tip

#### Scenario: Revalidation judges the exact head
- **WHEN** delivery revalidates a PR whose head is an accepted repair descendant
- **THEN** the reviewer reads a detached worktree checked out at that exact head, not the integration commit, and the checks are collected for that same SHA

#### Scenario: Revalidation head cannot be checked out
- **WHEN** the accepted head cannot be fetched or checked out exactly
- **THEN** delivery ends with `head_moved` and runs no review, collects no checks and changes nothing

#### Scenario: Same-name, same-SHA fork head or unavailable repository
- **WHEN** an open PR matches the run marker, branch names and accepted SHA, but the live head repository is a fork or either live repository identity is unavailable or differs from the resolved repository
- **THEN** delivery ends with `pr_not_draft` before reuse, review, readiness or adoption, even with recorded evidence

#### Scenario: Unrecorded head on a correctly targeted PR
- **WHEN** an open PR named by pending identity has matching repository and branch identity but its head is not on the accepted integration/repair chain
- **THEN** delivery ends with `head_moved` and changes nothing, whether the PR is draft or ready

#### Scenario: Someone else's ready PR
- **WHEN** an open ready PR with matching repositories, branches and accepted head has neither a pending record naming it nor the run's marker
- **THEN** delivery ends with `pr_not_draft` and changes nothing

#### Scenario: Retargeted draft takes precedence over head state
- **WHEN** a draft PR has a matching marker but its base branch differs from the run's base, whether or not its head is accepted
- **THEN** delivery ends with `pr_not_draft` before head validation or gate execution and changes nothing

### Requirement: Every GitHub call names the repository from origin

Resolution precedence: in both bound and manual-unbound modes, delivery SHALL apply this order at the root and again before push, stopping at the first applicable reason:

1. `origin_credentials_in_url` if any successfully read effective URL carries credentials under the scheme rules below, even if another read fails or returns several URLs.
2. `origin_unresolved` if origin is absent or either direction cannot be read.
3. `origin_ambiguous` if either direction has multiple URLs, any destination is unsupported or invalid, or the fetch and push identities disagree.

Only a single clean identity proceeds to comparison. None of these failures becomes `origin_changed`; that reason belongs to phase (c) only.

Comparison phases:

- (a) INITIAL VALIDATION: delivery resolves the identity from the explicitly named root and compares it with the trusted run binding (when bound) and with the worktree the run was recorded in; a mismatch is `run_repository_mismatch`, and this phase never produces `origin_changed`.
- (b) STORED-RECORD MISMATCH: a pending, evidence or final record that names a different repository is `delivery_record_mismatch`, decided when delivery reads the record after initial validation.
- (c) PRE-PUSH RECHECK: immediately before push, delivery resolves again from the push worktree using the same precedence. Only a single clean identity different from the initial identity ends with `origin_changed`. A mismatch here is never `run_repository_mismatch`.

"Before any mutation" in this requirement means before the push, before any `gh` call and before any change to the repository; it does not forbid the delivery worktree and the advisory lock that phase (c) itself needs, and on a first attempt the pending record is written only after the draft PR exists, after phase (c).

Delivery SHALL resolve the repository once, as `OWNER/REPO`, from the effective URLs of origin in the explicitly named repository root, applying the resolution precedence above before any push or GitHub call. When one of the two `get-url` commands fails and the other returns a URL, the credential refusal wins if any URL that was read successfully is credential-bearing under the scheme rules (a clean `ssh://git@github.com/a/b` is not), and otherwise the reason is `origin_unresolved`; delivery never echoes either value, the failing command's output or any part of the URL that was read. The precedence list is applied to the set of URLs read, so two fetch URLs one of which is credential-bearing end with `origin_credentials_in_url` and are not treated as several URLs. The effective URLs are the ones git itself would use after every rewrite: for fetch, `git remote get-url --all origin` (which applies `url.<base>.insteadOf`), and for push, `git remote get-url --push --all origin` (which applies `remote.origin.pushurl` and `url.<base>.pushInsteadOf`). For the ambiguity check, delivery SHALL require exactly one URL in each direction and normalize both to the same github.com `OWNER/REPO` identity. A rewritten URL is accepted only when the rewrite result is the single destination all of them agree on. One function SHALL parse each effective URL to a host, an owner and a name. The host SHALL be `github.com` or `www.github.com`, compared without regard to case; one trailing `/` and then one trailing `.git` are removed from the path, which must then be exactly `OWNER/REPO`; each of owner and name SHALL match `^[A-Za-z0-9._-]+$` and SHALL NOT be `.` or `..` (the allowlist issue intake already requires of the resolver, with the two dot names added because they match it but are path components). Any other host or path fails the ambiguity check, subject to the resolution precedence above. Userinfo SHALL never take part in identity: it is discarded before any comparison. An effective URL whose userinfo is a credential SHALL end delivery with `origin_credentials_in_url` before any push, pull request or other mutation, and SHALL NOT be accepted with the userinfo stripped. For `https://` and `http://` URLs any userinfo is a credential (a username alone, `user:password`, or a token in either position). For `ssh://` and scp-style URLs the only accepted userinfo is the user `git` with no password; any other userinfo is a credential. Credentials are detected on the raw authority, the text between `://` and the next `/`, `?` or `#`, before any percent-decoding, host validation or other check: an `@` in the raw authority means userinfo is present, so an empty username with a password (`https://:FAKE@github.com/a/b`), a percent-encoded username or password (`u:p%40FAKE`, `%75%3AFAKE`) and a bracketed IPv6 host with userinfo (`https://u:FAKE@[::1]/a/b`) are all credentials, and the check never decodes. A bracketed IPv6 host with no userinfo (`https://[::1]/a/b`) is not github.com and ends `origin_ambiguous`, the reason the host rule gives every other host. Only the URLs git reports as effective are examined: a clean explicit `remote.origin.pushurl` that git reports in place of a `pushInsteadOf` rewrite is the effective push URL, and a credential in configuration that git does not report as an effective URL is not an error. The refusal comes from the URL after every rewrite, so a `url.<base>.insteadOf` or `pushInsteadOf` rule that adds credentials is refused exactly like a configured one; it takes precedence over `origin_ambiguous` and `origin_changed`; and its message is fixed text that contains no part of any URL. The parse SHALL keep only the host, owner and name and a flag that userinfo was present, and SHALL drop the userinfo text. Two identities are the same repository when their owner and name are equal after ASCII lowercasing, and that is the only comparison: the resolver SHALL expose it, and every comparison of fetch with push, of the earlier resolution with the push worktree's, of the resolved identity with the trusted run binding, with the recorded `repository` and with the Verdict home key SHALL use it, so `https://github.com/Owner/Repo.git` and `git@github.com:owner/repo` are one repository. Records keep the spelling the resolver returned and never use it to compare. The resolver SHALL be a single shared module that delivery owns and that other capabilities (the doctor, the story lifecycle, issue intake and repair) import, so no second origin parser exists. It SHALL take the repository root as an explicit argument, SHALL return a frozen result holding only the root, the owner and name (spelled as in the effective fetch URL), the `OWNER/REPO` identity and the key, SHALL NOT carry, return, store, log or serialize any effective URL in any field, public or private, so that the result's `repr`, `str`, attribute dictionary and every serialized form contain no URL (a field that is merely hidden from `repr` is not enough), and SHALL read only git configuration, and SHALL need no run, no network and no current directory, so it is usable before any run exists. Delivery SHALL push by the remote name `origin` and never by a URL taken from the resolver, because a URL printed by git is not a fixed point under chained `url.<base>.insteadOf` rewrites: when an alias is rewritten to one repository whose URL is itself rewritten to another, `git remote get-url --push origin` returns the first, and passing that URL back to git reaches the second. Git resolves a remote against configuration that depends on where and how it runs: conditional includes such as `includeIf "onbranch:..."` and `gitdir:` apply in one checkout and not in a detached worktree, and environment such as `GIT_CONFIG_COUNT`, `GIT_CONFIG_GLOBAL` or `GIT_DIR` can add or change rewrites. So the identity that matters is the one git uses for the push itself. Immediately before the push, in the same step that starts it, delivery SHALL resolve the effective fetch URLs (`git remote get-url --all origin`) and push URLs (`git remote get-url --push --all origin`) by running those git commands with the exact push worktree as the working directory and with the same environment, user and system configuration, and global configuration as the `git push origin` it is about to start, and SHALL treat that resolution, not the earlier one made from the repository root, as the effective one. It SHALL first apply to that resolution every rule above in the stated precedence; only when it is one single clean identity SHALL it, in phase (c) only, require that identity to match the earlier identity (and therefore the trusted binding already verified in bound mode), and SHALL end with `origin_changed` without pushing on a difference (a difference of letter case alone is not a difference). A difference between the push worktree's own fetch and push identities is never `origin_changed`; it is `origin_ambiguous`. After the push it SHALL confirm through the same named remote, from the same directory and environment, that the branch exists at the integration commit and SHALL end with `push_failed` otherwise, so the identity used for `gh` is the repository that actually received the push. Delivery SHALL name the same repository, the one resolved from the push worktree, on every `gh` call: `--repo OWNER/REPO` on `gh pr list`, `gh pr create`, `gh pr view`, `gh pr ready` and `gh issue view`, and literal `repos/OWNER/REPO/...` paths instead of `{owner}/{repo}` placeholders on `gh api`. `gh --version` and `gh auth status` are not repository calls. The repository SHALL be recorded as `repository` in `delivery-pending.json`, `delivery-ready-evidence.json` and `delivery.json`.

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
- **WHEN** origin has more than one URL, or more than one push URL, and none of them is credential-bearing
- **THEN** delivery ends with `origin_ambiguous` before any push or `gh` call and changes nothing

#### Scenario: Several URLs one of which is credential-bearing
- **WHEN** origin has two fetch URLs (or two push URLs), `https://github.com/a/b` and `https://u:FAKE@github.com/a/b`
- **THEN** delivery ends with `origin_credentials_in_url`, not `origin_ambiguous`, by the precedence list, and no surface contains `FAKE`

#### Scenario: Push URL is not GitHub
- **WHEN** the effective push URL is not a github.com repository, with no userinfo, while the fetch URL is
- **THEN** delivery ends with `origin_ambiguous` and changes nothing

#### Scenario: Origin is absent
- **WHEN** origin is missing or none of its URLs can be read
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

#### Scenario: Rewrite makes both URLs another repository
- **WHEN** a rewrite rule is added or changed after delivery resolved `A/proj` and before it starts the push, and both effective URLs now resolve to the same clean different repository `B/proj`
- **THEN** delivery, in the pre-push recheck (phase (c)), ends with `origin_changed` before pushing

#### Scenario: Rewrite changes only the push destination
- **WHEN** the effective fetch URL stays `A/proj` and a `pushInsteadOf` rule, with no explicit `remote.origin.pushurl`, makes the effective push URL `B/proj`
- **THEN** delivery ends with `origin_ambiguous` and not `origin_changed` before pushing, because fetch and push disagree

#### Scenario: An unrelated rewrite changes nothing
- **WHEN** a rewrite rule is added or changed that matches neither effective URL, or maps a URL to itself, so that both effective URLs are unchanged
- **THEN** delivery raises no refusal at all, resolves `A/proj` as before and pushes by the name `origin`

#### Scenario: A rewrite adds credential-bearing userinfo
- **WHEN** a rewrite rule added after resolution makes an effective URL carry credential-bearing userinfo under the scheme-specific rules (a clean SSH `git` user is not credential-bearing)
- **THEN** delivery ends with `origin_credentials_in_url` and not `origin_changed`, by the precedence at the top of this requirement, and no surface contains the fake secret

#### Scenario: One get-url command fails while the other returns a credential-bearing URL
- **WHEN** `git remote get-url --all origin` fails and `git remote get-url --push --all origin` returns `https://u:FAKE@github.com/a/b`, or the reverse
- **THEN** delivery ends with `origin_credentials_in_url` before any push, because a successfully read URL is credential-bearing, and no surface contains `FAKE` or the failing command's output
- **WHEN** one command fails and the other returns a clean `https://github.com/a/b`
- **THEN** delivery ends with `origin_unresolved` and no surface contains either URL

#### Scenario: Partial read with SSH URLs
- **WHEN** both `git remote get-url --all origin` and `git remote get-url --push --all origin` return `ssh://git@github.com/a/b`
- **THEN** delivery resolves `a/b` and continues
- **WHEN** only the fetch read fails and the push read returns `ssh://git@github.com/a/b`
- **THEN** delivery ends with `origin_unresolved`, not `origin_credentials_in_url`, because `ssh://git@host` is not credential-bearing, and no surface contains either URL
- **WHEN** the fetch read fails and the push read returns `https://u:FAKE@github.com/a/b`
- **THEN** delivery ends with `origin_credentials_in_url` and no surface contains `FAKE`

#### Scenario: Pre-push recheck, conditional config resolves differently in the push worktree
- **WHEN** `includeIf "onbranch:main"` supplies a rewrite of `https://github.com/A/` to `https://github.com/B/`, the root checkout is on `main` and resolves `B/proj`, and the detached push worktree does not match the condition and both its effective URLs resolve to the single clean identity `A/proj`
- **THEN** delivery, in phase (c), resolves from the push worktree, finds the single clean different identity `A/proj`, ends with `origin_changed` before any push because it differs from the earlier identity, and never pushes to `B/proj`

#### Scenario: Pre-push recheck, the worktree's single identity differs from the binding
- **WHEN** on a first attempt the root and trusted binding agree on `A/proj` and both push worktree URLs resolve cleanly to `B/proj`
- **THEN** phase (c) ends with `origin_changed` and no push; the delivery worktree and lock exist at the recheck but no pending record has been written

#### Scenario: Manual unbound pre-push resolution still fails closed
In each case the operator passed `--manual-unbound`, the store confirmed no binding, the commit check passed and both the recorded repository and the initial root identity are `A/proj`. Only the push worktree resolution changes.
- **WHEN** the fetch URL is clean but `pushurl` is `https://u:FAKE@github.com/A/proj`
- **THEN** phase (c) ends with `origin_credentials_in_url`, without pushing or exposing `FAKE`
- **WHEN** reading the fetch URL fails and the push URL is `ssh://git@github.com/A/proj`
- **THEN** phase (c) ends with `origin_unresolved` without pushing
- **WHEN** both worktree URLs resolve cleanly to `B/proj`
- **THEN** phase (c) ends with `origin_changed` before pushing, and never `run_repository_mismatch`

#### Scenario: Initial validation mismatch is not origin_changed
- **WHEN** at the start of delivery the identity resolved from the named root differs from the trusted run binding or from the repository the run was recorded in
- **THEN** delivery ends with `run_repository_mismatch` in phase (a), creates no worktree and never ends with `origin_changed`

#### Scenario: A stored record naming another repository is not origin_changed
- **WHEN** initial validation has passed and a pending, evidence or final record names a repository that differs from the resolved one under the case-insensitive comparison
- **THEN** delivery ends with `delivery_record_mismatch` in phase (b) and never with `origin_changed`

#### Scenario: Environment rewrite reaches only the push
- **WHEN** the environment the push will run with (for example `GIT_CONFIG_COUNT` with a `url.<base>.insteadOf` entry) rewrites origin to a different repository than the root checkout resolved
- **THEN** delivery resolves with that same environment, and when both effective URLs resolve to that one different repository ends with `origin_changed` in phase (c) before any push (a fetch and push that disagree end `origin_ambiguous`, by the precedence at the top of this requirement), and pushes nothing

#### Scenario: Fetch and push diverge only in the push worktree
- **WHEN** the root checkout and the trusted binding both say `A/proj`, and the push worktree's effective fetch URL is `A/proj` but an explicit `remote.origin.pushurl` there is `https://github.com/B/proj`, or the reverse
- **THEN** delivery resolves first, finds fetch and push disagreeing, ends with `origin_ambiguous` and not `origin_changed` before any push, and compares nothing with the root or the binding

#### Scenario: Both URLs become another single repository in the worktree
- **WHEN** the root checkout and the trusted binding say `A/proj` and the push worktree's effective fetch URL and effective push URL both resolve to `B/proj`
- **THEN** delivery, in phase (c), ends with `origin_changed` before any push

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

#### Scenario: A credential-bearing rewrite is refused
- **WHEN** origin is `https://github.com/me/proj` and `url."https://deploy:<fake password>@github.com/".insteadOf` (or `pushInsteadOf`, or `remote.origin.pushurl`) makes an effective HTTP(S) URL carry userinfo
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

#### Scenario: A rewrite base carries credentials, for fetch and for push
- **WHEN** origin is `https://github.com/a/b` and `url."https://:FAKE@github.com/".insteadOf` is `https://github.com/` (so the effective fetch URL carries an empty username and a password), and separately `url."https://:FAKE@github.com/".pushInsteadOf` is `https://github.com/` (so only the effective push URL does)
- **THEN** each case ends with `origin_credentials_in_url` before any push or `gh` call, and no captured output, log, exception text, result `repr` or record contains `FAKE`

#### Scenario: Encoded and empty userinfo in a separate pushurl
- **WHEN** `remote.origin.pushurl` is `https://u:p%40FAKE@github.com/a/b`, or `https://%75%3AFAKE@github.com/a/b`, or `https://:FAKE@github.com/a/b`
- **THEN** each ends with `origin_credentials_in_url`, because an `@` in the raw authority means userinfo is present whether or not the username is empty and whether or not it is encoded, and no surface contains `FAKE`

#### Scenario: Bracketed IPv6 host
- **WHEN** an effective URL is `https://u:FAKE@[::1]/a/b`
- **THEN** delivery ends with `origin_credentials_in_url`, checked on the raw authority before host validation, and no surface contains `FAKE`
- **WHEN** an effective URL is `https://[::1]/a/b` with no userinfo
- **THEN** delivery ends with `origin_ambiguous`, the reason the host rule gives any host that is not github.com

#### Scenario: HTTP with a credential
- **WHEN** an effective URL is `http://u:FAKE@github.com/a/b`
- **THEN** delivery ends with `origin_credentials_in_url` and no surface contains `FAKE`

#### Scenario: A clean explicit pushurl overrides pushInsteadOf
- **WHEN** origin is `https://github.com/a/b`, `remote.origin.pushurl` is the clean `https://github.com/a/b`, and a `pushInsteadOf` rule with a credential base `https://:FAKE@github.com/` is also configured, so that git reports the clean URL as the effective push URL
- **THEN** delivery accepts the origin and resolves `a/b`, because it evaluates the effective URLs and not unused configuration
- **WHEN** a credential-bearing `url.<base>.insteadOf` rule makes git report the pushurl with credentials
- **THEN** delivery ends with `origin_credentials_in_url`, because the effective URL is the one git reports

#### Scenario: SSH git user, with and without a password
- **WHEN** an effective URL is `ssh://git@github.com/a/b`
- **THEN** it is accepted and resolves `a/b`
- **WHEN** an effective URL is `ssh://git:FAKE@github.com/a/b`
- **THEN** delivery ends with `origin_credentials_in_url` and no surface contains `FAKE`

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
- **WHEN** the effective fetch URL is `https://github.com/owner/repo` and the effective push URL is `https://github.com/owner/repo2` (and separately `https://github.com/owner2/repo`)
- **THEN** delivery ends with `origin_ambiguous` before any push, and when the same two names are the root's identity and the trusted binding's identity, delivery ends with `run_repository_mismatch` in phase (a); and the Verdict home keys for `owner/repo`, `owner/repo2` and `owner2/repo` are three different keys

#### Scenario: Owner and name allowlist
- **WHEN** an effective URL is `https://github.com/me/pro%6Aj`, `https://github.com/me/pro j`, `https://github.com/me/..`, `https://github.com/me/proj/extra`, `https://github.com/me/proj?x=1`, `https://github.com/me/` or `https://github.com/me`
- **THEN** delivery ends with `origin_ambiguous` and no output contains the rejected text of the URL beyond the fixed reason

#### Scenario: Every failure has a reason code
- **WHEN** the resolver cannot give an identity
- **THEN** it raises one error with fixed text and exactly the first applicable reason in this requirement's resolution precedence, including when only one direction is readable; issue intake can map all three failures to `repository_unknown` without reading a message

#### Scenario: Repository changed between attempts
- **WHEN** initial validation has passed for `A/proj` and a pending, evidence or final record names `B/proj`
- **THEN** phase (b) ends with `delivery_record_mismatch` and runs no further command

### Requirement: Suspect diagnostics are withheld whole before they are logged or returned

Delivery SHALL classify every piece of diagnostic text before it is truncated, cut to a tail, logged, written to a record, placed in an exception or returned, and SHALL replace the whole text when it is suspect. Diagnostic text is the stdout and stderr of every `git` and `gh` command delivery runs when it is logged, recorded or returned as text (not the fields delivery parses out of `gh` JSON), the output of the pre-push gate, which includes the gate output tail of `vgate_rejected`, the text of `push_failed` (a push that times out, a listing that fails after the push, and a branch that is absent or not at the integration commit after a successful push), the text of `branch_exists`, and the text of every `origin_*` refusal and exception delivery raises. The unit of classification is the whole captured stream (stdout and stderr are two streams), classified per stream and never split into chunks, lines or a tail before it is checked; no correlation across streams is promised, so a secret split between stdout and stderr is outside the guarantee. When text that delivery parsed out of `gh` JSON is converted back into diagnostic text (for example to build an error message), that text is a new diagnostic and SHALL be classified again before it is used; a parsed field is copied whole or not at all, and extracting only part of a field that triggered and rebuilding text from that part is forbidden. A clean pass-through of a bare token or of a trigger-free text applies only to the separate diagnostic field that delivery returns, and never permits interpolating captured stderr or `gh` message text into an exception of the resolver, of git handling or of the classifier. One classifier in the shared resolver module SHALL do this, so no second one exists.

The classifier SHALL decode the whole text strictly as UTF-8, SHALL remove every Unicode format character (category `Cf`, which includes the zero-width space and joiner) from the text it examines, and SHALL mark the text suspect when it contains any one of the following: (1) the substring `://`; (2) an `@` in a URL-like token, where a token is a run of non-whitespace characters and it is URL-like when it contains `:` or `/` (this includes the scp-style `user@host:path`); (3) a `?` or `#` in a URL-like token; (4) one of the words `authorization`, `bearer`, `token`, `passwd`, `password`, `secret`, `credential`, `apikey` or `api_key`, matched as a substring without regard to case, or one of the header names `cookie`, `set-cookie` or `x-api-key`, matched without regard to case only as a whole header name, that is at the start of a line or after whitespace and followed immediately by `:`, so `X-Cookie:` and `mycookie:` are near misses that do not match the header-name rule (a header name is a separate identifier from the words); (5) a `KEY=value` shape whose KEY is made only of upper-case ASCII letters, digits and underscore; (6) a quote character (`'`, `"` or a backtick) in a token that contains both a `:` and an `@`; (7) one of the case-sensitive prefixes `ghp_`, `github_pat_` or `sk-` at the start of a token or immediately after a character that is neither a letter nor a digit. The classifier SHALL return a result object and not a bare text: it carries the text, a `checked` marker that is set only when every check ran to completion over the whole text, and the complete matched set, the explicit set of identifiers of every trigger that matched (the words and header names inside (4) are separate identifiers, `authorization`, `bearer`, `token`, `passwd`, `password`, `secret`, `credential`, `apikey`, `api_key`, `cookie`, `set-cookie` and `x-api-key`, and triggers (1) to (3) and (5) to (7) are identified by their number), which is the empty set only when a scan executed and found nothing. An empty matched set without the `checked` marker proves nothing and the text is withheld. Trigger (6) implies (2), a header name matches only as a whole name at the start of a line or after whitespace, so `Set-Cookie: abc` matches `set-cookie` alone and `X-Cookie: abc` matches nothing, and each matched-set test SHALL assert `checked` and the complete set, not only that the text was withheld; deleting any one identifier, including any individual word or header in (4), SHALL change the set for at least one named test. A suspect text SHALL be replaced as a whole by the fixed text `diagnostic withheld (command: <name>, exit: <code>)`, where `<name>` is a constant that delivery gave the command or the gate when it started it (`git push`, `git ls-remote`, `git remote get-url`, `vgate` and so on) and `<code>` is the integer exit status the operating system reported, or the constant `timeout` or `signal` when there is none, or the constant `unknown` when there is neither a status, a timeout nor a signal (a spawn failure), so the label reads `exit: unknown`; neither field is ever derived from the diagnostic, so a diagnostic that itself prints `command: abc, exit: abc` cannot change the label. There SHALL be no partial redaction and no attempt to find where a URL or a secret ends or begins.

For complete captures within the size limit the classifier SHALL run on the full text before any truncation or tail cut, so a boundary cannot hide a match. When the capture is incomplete or a size limit is exceeded, the text SHALL be withheld: a prefix is never called clean, because a limit applies to what is kept and the classifier has not seen the rest; a tail is cut only from text the classifier passed, and the tail of a withheld text is the fixed text. When the text cannot be decoded, or the classifier raises, the result SHALL be the same fixed text. A text SHALL be returned unchanged only when the classifier returned an explicit clean verdict that records that every one of the seven checks ran to completion over the whole text; a verdict that is missing, partial or not clean means the text is withheld, so a classifier that returns its input unchanged without having proven that no trigger is present is not allowed. When the classifier raises, delivery SHALL NOT log the caught exception, SHALL NOT chain it (`__cause__` and `__context__` are not set on any public error) and SHALL NOT keep its traceback or message anywhere. An error from the resolver, a git command or the classifier SHALL carry a reason code and fixed text only. The resolver SHALL write no log record that contains a URL.

The guarantee is narrow: the rule withholds text that looks like a URL or a credential. It does not validate SSH transport configuration, helper output or arbitrary output from a child process that has none of the seven triggers; such text passes. Also outside the guarantee, one sentence each, and operators SHALL NOT rely on the rule for any of them: a line such as `identity file /tmp/<secret> not accessible` passes because a path has no trigger; `pwd:` and `auth:` forms (also `pass:` and `passphrase`) pass, including `auth:` followed by a base64 value; a bare token or a hex or base64 string with no trigger around it passes; a secret split between stdout and stderr is judged per stream and may pass, because no cross-stream correlation is promised; credentials that a helper prints to an inherited stderr, which delivery does not capture, are not seen at all (only captured helper stderr is classified); and a trigger word split by a full-width or look-alike character passes because the classifier does only the Cf removal below and no wider Unicode normalization, whereas a zero-width space inside a trigger word, such as `Auth\u200borization: abc`, is a Cf character, is removed before classification and is withheld. Operators SHALL be told so in the documentation, including that a secret must not be placed in a file path, a host alias or a command argument. The documentation SHALL also say what to do when a diagnostic is withheld: inspect the failing gate or command locally in a trusted environment without sharing its raw output, check the remote state (`git ls-remote origin`) before any retry, never repeat a push blindly, and for each reason (`vgate_rejected`, `push_failed` in its three forms, `branch_exists`, each `origin_*`) which check to make next.

Repository names, filesystem paths and parsed `gh` fields retained as structured data are trusted inputs for disclosure purposes, not guaranteed secret-free. For example, `https://github.com/acme/ghp_fake` can yield `acme/ghp_fake` in the resolver result, `--repo`, API paths, records and output. This does not permit raw URLs in resolver errors or exempt text reused as a diagnostic: `acme/ghp_fake` as diagnostic text triggers (7).

Tests for this requirement SHALL use synthetic sentinels only: a fake token and a fake password generated at run time, that do not match the format of any real credential and are never read from the environment. In the scenarios below `FAKE` and `PASS` stand for distinct, trigger-neutral sentinels. Use long random lowercase hex strings, checked against the trigger words, so substitution adds no matches to the specified sets. In the refusal and withholding scenarios below, a test SHALL check that a sentinel is absent from every surface (captured stdout and stderr, captured logs, the `repr`, `str`, attribute dictionary and serialized form of each result, the gate tail, the text of each exception, its `__cause__`, its `__context__` and its formatted traceback, and each written record) by computing the boolean first and asserting on it with a message that names the surface and not the data (the assertion of absence applies only to the scenarios whose text is refused or withheld; the intentional pass-through scenarios assert the opposite, below), so that a failing run does not print the sentinel in an assertion, a traceback, a local variable or a parametrized test id, and the suite SHALL NOT run with `--showlocals`. Tests SHALL run against local temporary repositories with `HOME`, `XDG_CONFIG_HOME` and `VERDICT_HOME` set to temporary directories, `GIT_CONFIG_GLOBAL` and `GIT_CONFIG_SYSTEM` pointed at an empty file, `GIT_CONFIG_NOSYSTEM=1`, and no network. Empty files do not neutralize inline configuration, so a test SHALL also remove `GIT_CONFIG_COUNT`, every `GIT_CONFIG_KEY_<n>` and `GIT_CONFIG_VALUE_<n>`, and `GIT_CONFIG_PARAMETERS` from the environment it gives a child process unless that test injects them itself; the child environment is built from an allowlist and not copied from the caller. A URL for `github.com` is only ever read from configuration and never contacted. A test that cannot set up this isolation SHALL fail, not skip.

#### Scenario: A quote inside the password
- **WHEN** a diagnostic is `fatal: https://me:FAKE'PASS@github.com/a/b`
- **THEN** the complete matched set is `{1, 2, 6}`, the whole text is withheld as `diagnostic withheld (command: <name>, exit: <code>)`, and no captured output, log, `repr` or gate tail contains `FAKE` or `PASS`
- **WHEN** a diagnostic is `me:FAKE'PASS@host` (no `://`)
- **THEN** the complete matched set is `{2, 6}` and the text is withheld; (6) implies (2), so both quoted examples detect removal of (6) through their matched sets, not withholding alone

#### Scenario: A secret in a query string
- **WHEN** a diagnostic is `remote: https://github.com/a/b?access_token=FAKE`
- **THEN** the complete matched set is `{1, 3, token}`, the whole text is withheld and no captured output, log, `repr` or gate tail contains `FAKE`

#### Scenario: A secret in a fragment
- **WHEN** a diagnostic is `https://github.com/a/b#token=FAKE`
- **THEN** the complete matched set is `{1, 3, token}`, the whole text is withheld and no captured output, log, `repr` or gate tail contains `FAKE`

#### Scenario: A credential helper prints a bearer header
- **WHEN** a helper's captured stderr is `Authorization: Bearer FAKE`
- **THEN** the complete matched set is `{authorization, bearer}`, the whole text is withheld and no captured output, log, `repr` or gate tail contains `FAKE`

#### Scenario: A gate echoes its environment
- **WHEN** the pre-push gate prints `TOKEN=FAKE` and exits with status 1
- **THEN** the complete matched set is `{token, 5}`, delivery ends with `vgate_rejected` (the status is non-zero, which the scenario fixes and the gate's text does not decide), the gate tail is the fixed withheld text with the gate name and `exit: 1`, and no captured output, log, `repr` or gate tail contains `FAKE`

#### Scenario: Identifier deletion and durable-output assertions
- **WHEN** the five singleton diagnostics in “Single matches and clean near misses” are each classified with a distinct fake secret value, and the corresponding refusal/gate scenario is exercised through delivery
- **THEN** each test asserts `checked`, its exact singleton set (`{passwd}`, `{secret}`, `{credential}`, `{apikey}` or `{api_key}`) and whole-text withholding; it scans captured stdout/stderr, logs, exception text and `repr`, returned refusal or gate-tail text, and every pending, evidence, final record or artifact to which that diagnostic is written, and proves its fake value is absent. Removing any one substring identifier causes its named singleton test to fail. The same mutation-sensitive assertion applies to `(github_pat_abc)` -> `{7}` and `agithub_pat_abc` -> empty, so removing the punctuation-boundary alternative or accepting an embedded-after-letter prefix fails its named test.

#### Scenario: Single matches and clean near misses
- **WHEN** the classifier scans each of the following whole diagnostics separately
- **THEN** each named test asserts `checked`, the exact set below and withholding for a nonempty set or unchanged text for an empty set. Deletion coverage relies on all the matched-set scenarios, including the URL and gate cases above.

- `Bearer abc` has the set `{bearer}`; `Authorization: Basic abc` has `{authorization}`; `PaSsWoRd is abc` has `{password}`; `BUILD_ID=abc` has `{5}`
- `xxPaSsWdxx abc` has exactly `{passwd}`; its test asserts `checked` and withholding
- `xxSECRETxx abc` has exactly `{secret}`; its test asserts `checked` and withholding
- `xxCredentialxx abc` has exactly `{credential}`; its test asserts `checked` and withholding
- `xxApiKeyxx abc` has exactly `{apikey}`; its test asserts `checked` and withholding
- `xxAPI_KEYxx abc` has exactly `{api_key}`; its test asserts `checked` and withholding
- `Cookie: abc` has `{cookie}`; `Set-Cookie: abc` has `{set-cookie}` and not `cookie`, because a header name matches only at the start of a line or after whitespace and followed by `:`; `X-API-Key: abc` and `x-api-key: abc` have `{x-api-key}`
- `ghp_abc`, `see github_pat_abc here` and `key sk-abc` have `{7}`
- `(ghp_abc)`, `(github_pat_abc)` and `(sk-abc)` each have `{7}`
- `aghp_abc`, `agithub_pat_abc` and `ask-abc` each have the empty set; in particular, `agithub_pat_abc` proves the embedded-after-letter near miss
- `X-Cookie: abc` and `mycookie: abc` have the empty set, are not withheld, and are the near misses for the header rule
- `risk-assessment ghp-abc skill-set` has the empty set and is not withheld
- `Auth` followed by a zero-width space (U+200B) and `orization: abc` has `{authorization}`, because format characters are removed before the scan, and is withheld

#### Scenario: Passwd trigger without equals
- **WHEN** the classifier scans `passwd FAKE`, where `FAKE` is a runtime-generated sentinel
- **THEN** the result has the `checked` marker and exact matched set `{passwd}`, the whole diagnostic is withheld, and the sentinel is absent from every captured output, log, record, exception, return value and gate tail; the separately named test fails if this trigger is deleted.

#### Scenario: Secret trigger without equals
- **WHEN** the classifier scans `secret FAKE`, where `FAKE` is a runtime-generated sentinel
- **THEN** the result has the `checked` marker and exact matched set `{secret}`, the whole diagnostic is withheld, and the sentinel is absent from every captured output, log, record, exception, return value and gate tail; the separately named test fails if this trigger is deleted.

#### Scenario: Credential trigger without equals
- **WHEN** the classifier scans `credential FAKE`, where `FAKE` is a runtime-generated sentinel
- **THEN** the result has the `checked` marker and exact matched set `{credential}`, the whole diagnostic is withheld, and the sentinel is absent from every captured output, log, record, exception, return value and gate tail; the separately named test fails if this trigger is deleted.

#### Scenario: Apikey trigger without equals
- **WHEN** the classifier scans `apikey FAKE`, where `FAKE` is a runtime-generated sentinel
- **THEN** the result has the `checked` marker and exact matched set `{apikey}`, the whole diagnostic is withheld, and the sentinel is absent from every captured output, log, record, exception, return value and gate tail; the separately named test fails if this trigger is deleted.

#### Scenario: Api key trigger without equals
- **WHEN** the classifier scans `api_key FAKE`, where `FAKE` is a runtime-generated sentinel
- **THEN** the result has the `checked` marker and exact matched set `{api_key}`, the whole diagnostic is withheld, and the sentinel is absent from every captured output, log, record, exception, return value and gate tail; the separately named test fails if this trigger is deleted.

#### Scenario: github_pat prefix at token start
- **WHEN** the classifier scans `github_pat_FAKE`, where `FAKE` is a runtime-generated sentinel
- **THEN** the result has the `checked` marker and exact matched set `{7}`, the whole diagnostic is withheld, and the sentinel is absent from every captured output, log, record, exception, return value and gate tail.

#### Scenario: github_pat prefix after punctuation
- **WHEN** the classifier scans `(github_pat_FAKE)`, where `FAKE` is a runtime-generated sentinel
- **THEN** the result has the `checked` marker and exact matched set `{7}`, the whole diagnostic is withheld, and the sentinel is absent from every captured output, log, record, exception, return value and gate tail.

#### Scenario: github_pat prefix after whitespace
- **WHEN** the classifier scans `see github_pat_FAKE here`, where `FAKE` is a runtime-generated sentinel
- **THEN** the result has the `checked` marker and exact matched set `{7}`, the whole diagnostic is withheld, and the sentinel is absent from every captured output, log, record, exception, return value and gate tail.

#### Scenario: github_pat prefix after underscore
- **WHEN** the classifier scans `_github_pat_FAKE`, where `FAKE` is a runtime-generated sentinel
- **THEN** the result has the `checked` marker and exact matched set `{7}`, the whole diagnostic is withheld, and the sentinel is absent from every captured output, log, record, exception, return value and gate tail; underscore is a non-letter-or-digit boundary.

#### Scenario: github_pat prefix embedded after a letter is clean
- **WHEN** the classifier scans `xgithub_pat_FAKE`
- **THEN** the result has the `checked` marker, exact empty matched set and byte-for-byte unchanged text, because a letter before the prefix is not a permitted boundary.

#### Scenario: github_pat prefix embedded after a digit is clean
- **WHEN** the classifier scans `9github_pat_FAKE`
- **THEN** the result has the `checked` marker, exact empty matched set and byte-for-byte unchanged text, because a digit before the prefix is not a permitted boundary.

#### Scenario: github_pat without underscore is clean
- **WHEN** the classifier scans `github_patx_FAKE`
- **THEN** the result has the `checked` marker, exact empty matched set and unchanged text, because `github_pat_` is the complete prefix.

#### Scenario: github_pat prefix is case-sensitive
- **WHEN** each diagnostic is scanned separately: `GitHub_pat_FAKE` and `github_PAT_FAKE`
- **THEN** each result has the `checked` marker, exact empty matched set and unchanged text, because trigger (7) is case-sensitive.
- `X-Cookie: abc` and `mycookie: abc` have the empty set, are not withheld, and are the near misses for the header rule
- `risk-assessment ghp-abc skill-set` has the empty set and is not withheld
- `Auth` followed by a zero-width space (U+200B) and `orization: abc` has `{authorization}`, because format characters are removed before the scan, and is withheld

#### Scenario: A file path is not a trigger
- **WHEN** an `sshCommand` wrapper prints `identity file /tmp/FAKE not accessible`, which has none of the seven triggers
- **THEN** the matched set is empty with the `checked` marker, the text is NOT withheld, which is the documented narrower guarantee, and the documentation tells operators that a secret must not be put in a file path

#### Scenario: A trigger-free failure diagnostic passes through
- **WHEN** a gate emits a runtime-generated trigger-neutral diagnostic and exits non-zero
- **THEN** the classifier result is `checked` with an empty matched set and delivery ends with `vgate_rejected`; the complete diagnostic is passed through unchanged. The test compares input and output by SHA-256 digest and a boolean computed before the assertion; it does not assert sentinel absence for this pass-through case.

#### Scenario: A tail cut splits a URL
- **WHEN** the entire gate output within the capture limit is `https://me:FAKE@github.com/a/b` (no trailing newline) and the tail would retain exactly `github.com/a/b` after the `@`
- **THEN** the suffix alone is clean, but the full stream has `checked` and `{1, 2}`; the tail is the fixed withheld text, not the suffix, and no surface contains `FAKE`

#### Scenario: A trigger that the tail cut would discard
- **WHEN** the only triggering line in a complete stream within the capture limit is `Authorization: Bearer FAKE` and the tail cut would leave only `build finished`
- **THEN** the full stream has `checked` and `{authorization, bearer}` and the tail is the fixed withheld text, not `build finished`

#### Scenario: Overflow withholds even a clean prefix
- **WHEN** a test sets a 256-byte capture limit and the command prints 256 spaces followed by `Bearer FAKE`
- **THEN** overflow alone withholds the whole diagnostic; no prefix is returned as clean and this test does not require scanning beyond the limit
- **WHEN** the same limit is configured and the command prints 257 spaces with no trigger anywhere
- **THEN** the text is withheld too, because a limit that is exceeded is never called clean, and a test that does not configure the limit does not count as covering this scenario

#### Scenario: The capture is incomplete
- **WHEN** a command's output could only be captured in part (a read error, or a limit reached while output continued) and the part that was read has no trigger
- **THEN** the whole diagnostic is withheld, because a prefix is never called clean

#### Scenario: The classifier raises with the sentinel in its message
- **WHEN** the classifier raises `ValueError` whose message contains the raw `FAKE` while it classifies a diagnostic
- **THEN** the returned and recorded text is `diagnostic withheld (command: <name>, exit: <code>)`, and the captured output, the logs, every formatted traceback, the `__cause__` and `__context__` of every public error, the result and the gate tail contain no `FAKE`, because the caught exception is never logged or chained

#### Scenario: The text cannot be decoded
- **WHEN** the output of a command is bytes that are not valid UTF-8 and contain `FAKE`
- **THEN** the whole output is withheld and no surface contains `FAKE`

#### Scenario: A pass-through without proof is refused
- **WHEN** a classifier double returns `build finished` unchanged with no proof, with an empty matched set but no `checked` marker, or with a marker that records fewer than all seven checks
- **THEN** the text is withheld and the returned text is the fixed text

#### Scenario: Clean text passes only with proof
- **WHEN** the real classifier scans `build finished` with instrumentation that observes completion of each check without supplying the result
- **THEN** all seven checks complete on the whole stream, the result carries `checked` and the empty matched set, and the text is returned unchanged

#### Scenario: A failing git command whose stderr contains the URL
Each row is its own command, its own double and its own expected reason; in each, stderr is `fatal: unable to access 'https://user:FAKE@github.com/me/proj/': 403`, the set is `{1, 2, 6}`, and no surface contains `FAKE`.
- **WHEN** it is the output of `git push` (exit 1) **THEN** delivery ends with `push_failed` and the diagnostic is the fixed text with `git push` and `exit: 1`
- **WHEN** it is the output of `git ls-remote` after the push **THEN** delivery ends with `push_failed` and the diagnostic is the fixed text with `git ls-remote`
- **WHEN** it is the output of `git remote get-url` during resolution from the push worktree **THEN** delivery ends with `origin_unresolved` (or `origin_credentials_in_url` when another successfully read URL is credential-bearing) with only a reason code and fixed text

#### Scenario: A failed listing with clean diagnostic passes through
- **WHEN** the post-push listing command fails with a runtime-generated trigger-neutral diagnostic that is complete, valid UTF-8 and within the capture limit
- **THEN** delivery ends with `push_failed`, the classifier is `checked` with an empty matched set, and the diagnostic is passed through unchanged; compare by digest and a precomputed boolean, not direct assertion text

#### Scenario: Each diagnostic-bearing reason is withheld on its own trigger
Each named suspect-input test asserts `checked`, the complete matched set and absence of the generated `FAKE` sentinel from every surface. Trigger-free pass-through cases are excluded and compare exact content by digest and a precomputed boolean.
- **WHEN** a push times out and its stderr is `Authorization: Basic FAKE` (set `{authorization}`)
- **THEN** delivery ends with `push_failed`, creates no PR and withholds that suspect stream using the fixed withheld text with the constant `timeout`
- **WHEN** the listing after a push fails with stderr `Bearer FAKE` (set `{bearer}`)
- **THEN** delivery ends with `push_failed` and withholds that suspect stream using the fixed withheld text
- **WHEN** the push succeeded and the listing then shows the branch absent, with a diagnostic `BUILD_ID=FAKE` (set `{5}`)
- **THEN** delivery ends with `push_failed`, creates no PR and withholds that suspect stream using the fixed withheld text
- **WHEN** the branch already exists at another commit before the push and the diagnostic is `PaSsWoRd is FAKE` (set `{password}`)
- **THEN** delivery ends with `branch_exists` and withholds that suspect stream using the fixed withheld text
- **WHEN** the pre-push gate exits with status 1 and prints `Authorization: Bearer FAKE` (set `{authorization, bearer}`)
- **THEN** delivery ends with `vgate_rejected` and the gate tail is the fixed withheld text
- **WHEN** `git remote get-url` fails during resolution with stderr `fatal: unable to access 'https://user:FAKE@github.com/a/b/'` (set `{1, 2, 6}`)
- **THEN** the refusal carries only its reason code and fixed text, and the classified text is never interpolated into the exception

#### Scenario: A wrong head found before the push and one found after it
- **WHEN** the branch exists at another commit before the push starts
- **THEN** delivery ends with `branch_exists` and pushes nothing
- **WHEN** the push exits zero, the listing then shows the branch at a commit other than the integration commit, and nothing existed before
- **THEN** delivery ends with `push_failed` (post-push verification), not `branch_exists`, and creates no PR

#### Scenario: Each stream is classified whole
- **WHEN** a trigger is in stderr only, or in stdout only
- **THEN** that stream is withheld whole, the other stream is judged on its own text, and no cross-stream correlation is promised or tested
- **WHEN** the only `://` is split across two reads of one stream, so that neither read alone contains a trigger
- **THEN** the stream is classified after it is whole, the set is `{1}` and it is withheld

#### Scenario: Text parsed from gh JSON is classified again
- **WHEN** delivery parses the `gh` JSON `{"message":"Autho\u0072ization: FAKE"}`, whose decoded field is `Authorization: FAKE`, and converts the field back into diagnostic text
- **THEN** that text is classified again after decoding, its set is `{authorization}`, it is withheld, and no surface contains `FAKE`
- **WHEN** only part of a triggered field would be extracted and used to rebuild text
- **THEN** that is refused: the field is copied whole and withheld, or it is not used

#### Scenario: A clean bare token is returned but never interpolated
- **WHEN** the entire diagnostic is one runtime-generated trigger-neutral sentinel
- **THEN** the classifier returns `checked` and the empty set; the test verifies exact equality of the separate diagnostic field to the same runtime-generated trigger-neutral sentinel by digest and independently verifies that each public resolver, git or classifier exception has only its expected reason and fixed text, never the diagnostic

#### Scenario: The label cannot be forged
- **WHEN** a command exits with status 7 and prints `command: abc, exit: 99` together with `Authorization: x`, and separately prints only `command: abc, exit: 99`
- **THEN** in the first case the withheld label is the constant command name with `exit: 7`, and in the second the text is a clean pass-through whose trusted label fields are still the constant name and `7`, and `abc` and `99` never appear in either label field

#### Scenario: A spawn failure has no status
- **WHEN** a command cannot be started, so there is no exit status, timeout or signal, and the diagnostic is `Bearer FAKE` (set `{bearer}`)
- **THEN** the withheld label is `diagnostic withheld (command: <name>, exit: unknown)`

#### Scenario: A failing assertion does not print the sentinel
- **WHEN** a test fixture forces a leak assertion to fail on a known sentinel-bearing input, and separately forces the pass-through digest comparison to fail
- **THEN** each full pytest failure report names the surface and contains no sentinel, including in captured logs, stdout, stderr, test ids, fixture values, locals and chained exceptions

#### Scenario: Tests do not read the user's configuration
- **WHEN** the tests for the resolver run on a machine whose own global Git configuration holds an `insteadOf` rule and a credential helper
- **THEN** results are unchanged, because `HOME`, `XDG_CONFIG_HOME`, `GIT_CONFIG_GLOBAL` and `GIT_CONFIG_SYSTEM` point at temporary or empty paths and no network is opened

#### Scenario: Inline configuration in the ambient environment
- **WHEN** the process running an isolated test has `GIT_CONFIG_COUNT=1`, `GIT_CONFIG_KEY_0=url.https://github.com/B/.insteadOf` and `GIT_CONFIG_VALUE_0=https://github.com/A/` (and, separately, `GIT_CONFIG_PARAMETERS` set to an equivalent rule) and the test's origin is `https://github.com/A/proj`
- **THEN** the result is `A/proj`, unchanged, because the child environment is built from an allowlist and carries none of the four inline-configuration variables, and a test that injects them itself still gets its own value and no other

#### Scenario: Isolation missing
- **WHEN** a test cannot clear the inherited configuration
- **THEN** it fails and is not skipped

### Requirement: Repair pushes are separate from create-only publish

The create-only publish of the integration commit SHALL remain the only push delivery performs. Any later push to the PR branch to repair a red or blocked PR belongs to the repair capability, which SHALL record its repair intent, the commit it is about to push and that commit's parent before it pushes, SHALL own and clean up its own worktrees outside delivery's directory, and SHALL leave a recorded lineage that delivery can verify link by link. Delivery SHALL accept a repair head only by verifying that recorded chain, never by trusting the branch or a pull request body.

#### Scenario: Delivery never force-pushes
- **WHEN** a PR branch has moved past the integration commit
- **THEN** delivery does not push, force-push or reset the branch and decides only by the verified chain

#### Scenario: Chain link missing
- **WHEN** a repair commit sits on the PR branch but its repair intent was not recorded before the push
- **THEN** the commit is not an accepted head
