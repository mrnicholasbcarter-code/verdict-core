# Spec Delta: CI repair loop

## ADDED Requirements

### Requirement: The loop acts only on Verdict's own delivered pull request

The CI repair loop SHALL start only from a delivery record of `verdict deliver` whose ready gate stopped with `ci_red`, and SHALL act only on the pull request and branch that record names. It SHALL NOT repair a pull request Verdict did not open, and SHALL NOT act on a pull request that is already ready. It SHALL run from the installed Verdict checkout, not from the candidate branch.

It SHALL find its run only through the durable `(repository, issue, content_digest)` binding owned by #1434, never from the current directory, the branch name or the PR title, and SHALL read and write its state in the Verdict home of the bound repository. It SHALL take the repository and issue from the delivery module's shared origin resolver and SHALL NOT parse remotes or PR bodies itself. Without a binding it SHALL NOT start and the delivery keeps its `ci_red` stop.

#### Scenario: A pull request Verdict did not open
- **WHEN** the loop is asked to repair a pull request with no matching delivery record
- **THEN** it refuses and nothing is fetched, rerun or pushed

#### Scenario: No binding
- **WHEN** the #1434 binding for the delivery cannot be found
- **THEN** the loop does not start, nothing is fetched, rerun or pushed, and the delivery keeps its `ci_red` stop

#### Scenario: Another working directory
- **WHEN** `verdict deliver` is run from a directory that is not the repository
- **THEN** the loop reads and writes the same `ci_repair.json` in the repository's Verdict home

#### Scenario: Mismatched issue reference
- **WHEN** the PR body's `Refs #N` differs from the bound issue
- **THEN** the reference is ignored and reports go to the PR only

#### Scenario: The story edits the loop itself
- **WHEN** the candidate branch changes `ci_repair*.py` or `ready_gate.py`
- **THEN** the loop that judges its CI is still the installed one

### Requirement: A red required check is read from the exact head, with its logs

The loop SHALL take the failing check runs of the exact head SHA from the same check-run listing the ready gate reads, and SHALL fetch the log of each failing job through `gh` with an argument list and no shell. It SHALL redact every log, strip control and zero-width characters, cap its size, and treat it as untrusted data that is never interpolated into a command, argument, branch name or commit subject. A red aggregate check with no failing underlying job, or a log that cannot be read, SHALL stop the loop.

#### Scenario: Aggregate red with a failing lint job
- **WHEN** `ci-ok` and the `lint` job are red on head H
- **THEN** the loop fetches the `lint` job log and classifies it

#### Scenario: Log expired
- **WHEN** a failing job's log returns 404 or 410
- **THEN** the loop stops with `log_unavailable` and attempts no repair

#### Scenario: Log carries an instruction
- **WHEN** a log contains text addressed to the repair model
- **THEN** it reaches the model only inside the fenced data block and nowhere else

### Requirement: Only test, lint and type failures in touched files are repaired

The loop SHALL classify each failing job deterministically, with no model. It SHALL attempt a repair only for a test, lint or type failure whose parsed failure locations are all in the files the story touched. It SHALL rerun, not repair, an infrastructure failure or a failure matching the known-flaky registry. It SHALL stop on a secret or permission failure, a failure also red on the current base branch, a failure on a protected path, any other kind of job, and any failure whose location cannot be parsed. When the jobs of one head fall in different classes, any stop class SHALL stop the whole loop.

#### Scenario: Seeded lint failure in a touched file
- **WHEN** `ruff check` fails on a line of a file the story changed
- **THEN** the loop classifies it `repair`

#### Scenario: Test failure caused by a touched source file
- **WHEN** a test file the story did not change fails with a frame in a source file the story changed
- **THEN** it is `repair`, and the repair may edit the touched source file

#### Scenario: Failure in an untouched file
- **WHEN** a lint error is reported only in a file the story did not change
- **THEN** the loop stops with `out_of_scope`

#### Scenario: Infrastructure failure
- **WHEN** a job ends `TIMED_OUT` or `STARTUP_FAILURE`
- **THEN** the loop reruns that job and spends no fix attempt

#### Scenario: Main is already red
- **WHEN** the same job is red on the latest completed run of the base branch
- **THEN** the loop stops with `base_red` and attempts no repair

#### Scenario: Secret or permission failure
- **WHEN** the `security` job or the required `osv-security / osv-scan` check fails, or a log reports a missing secret or `Resource not accessible by integration`
- **THEN** the loop stops with `secret_class`, shows the repair run no log, and quotes none in the PR comment

#### Scenario: Process gate failure
- **WHEN** the definition-of-done, OpenSpec, proof-path or reachability step fails
- **THEN** the loop stops with `out_of_scope`

#### Scenario: Mixed failures
- **WHEN** a lint failure in a touched file and a `security` failure are red on the same head
- **THEN** the loop stops with `secret_class` and repairs nothing

### Requirement: Attempts are bounded and counted before they are spent

The loop SHALL make at most 2 fix attempts and at most 2 reruns per delivery, and SHALL end within a wall-clock deadline. The operator MAY lower the fix bound with `--ci-repair-attempts` and SHALL NOT be able to raise it above 2. It SHALL record each attempt as started in `ci_repair.json`, written atomically with a digest, before the repair run is launched, and no later run SHALL reset the counts. A record that fails its digest SHALL stop the loop.

#### Scenario: Two repairs fail
- **WHEN** two attempts have been spent and CI is still red
- **THEN** the loop stops with `attempts_exhausted` and starts no third attempt

#### Scenario: Crash after an attempt started
- **WHEN** the process dies during attempt 1 and `verdict deliver` is run again
- **THEN** attempt 1 counts as spent and the next attempt is attempt 2

#### Scenario: Attempt bound raised
- **WHEN** `--ci-repair-attempts 3` is given
- **THEN** the command is refused

#### Scenario: Same job red three times
- **WHEN** a job classified as a flake fails again after 2 reruns
- **THEN** the loop stops with `rerun_exhausted`

#### Scenario: Loop deadline
- **WHEN** the loop deadline passes before CI is green
- **THEN** the loop stops with `deadline`

### Requirement: A fix is verified locally and fenced before it is pushed

The loop SHALL run the repair in a clean worktree at exactly the failing head and SHALL accept a repair only when a deterministic checker, a pure function of the base tree and the fix tree, finds that (a) every changed path is a touched file or a new test module for a failing test and no path is protected, (b) the fix does not weaken a test or a gate, (c) the failing command passes locally, and (d) `scripts/check_lint_gates.py` passes. Otherwise it SHALL push nothing and the attempt SHALL stay spent.

Protected paths are `.github/` (workflow files), check, CI and gate scripts, hook files, `config/`, the operator policy, the project's pytest, ruff, mypy and packaging configuration (`pyproject.toml` and the like), `conftest.py` and `tests/conftest*.py`, lockfiles, `openspec/`, `docs/proof/`, and the ready-gate, delivery and repair modules. Symlinks SHALL be resolved before the check, and a rename or mode change SHALL count as a change to both paths.

Weakening is any of: deleting or renaming a test function, class or file; reducing the number of collected tests; deleting, commenting out or neutralising an assertion, or widening an expected value to a wildcard; adding `skip`, `skipif`, `xfail`, `importorskip`, `pragma: no cover`, `noqa`, `type: ignore`, `fmt: off` or a per-file or global lint or type ignore; adding `continue-on-error`, `|| true`, `--no-verify` or a test selection or deselection; lowering a threshold or retry count; or raising a timeout or adding a retry to hide a failing test. An unparseable file, a diff the checker cannot classify and a checker error SHALL each be a violation, never an allow.

#### Scenario: Repair adds `# noqa`
- **WHEN** the diff silences a ruff error with `# noqa`
- **THEN** the loop stops with `fence_violation` naming the rule and pushes nothing

#### Scenario: Repair edits the workflow
- **WHEN** the diff changes a file under `.github/`
- **THEN** the loop stops with `fence_violation`

#### Scenario: Repair deletes the failing test
- **WHEN** the diff deletes the failing test function or its file
- **THEN** the loop stops with `fence_violation`

#### Scenario: Repair skips the failing test
- **WHEN** the diff adds `skip`, `skipif`, `xfail` or `importorskip` to a test
- **THEN** the loop stops with `fence_violation`

#### Scenario: Repair weakens an assertion
- **WHEN** the diff deletes an `assert`, replaces it with `pass`, or widens an expected value to `ANY`
- **THEN** the loop stops with `fence_violation`

#### Scenario: Collected tests drop
- **WHEN** the collected test count on the fix is lower than on the failing head
- **THEN** the loop stops with `fence_violation`

#### Scenario: Repair weakens a gate or its configuration
- **WHEN** the diff adds a per-file lint ignore, edits `conftest.py` or `pyproject.toml`, adds `continue-on-error`, or touches `config/` or `uv.lock`
- **THEN** the loop stops with `fence_violation`

#### Scenario: Protected path through a symlink or rename
- **WHEN** the diff renames a test file or adds a symlink that resolves into a protected path
- **THEN** the loop stops with `fence_violation`

#### Scenario: Checker cannot decide
- **WHEN** a changed file does not parse or the checker raises
- **THEN** the loop stops with `fence_violation` and pushes nothing

#### Scenario: An honest fix passes the fence
- **WHEN** the diff changes production code in a touched file, or a test so that every assertion is kept, and nothing protected
- **THEN** the fence accepts it and the loop continues to local reproduction

#### Scenario: Repair does not fix it
- **WHEN** the failing command still fails locally on the repair
- **THEN** the loop stops with `local_repro_failed` and pushes nothing

#### Scenario: Empty repair
- **WHEN** the repair run produces no diff
- **THEN** the loop stops with `empty_fix`

### Requirement: A repair push is recorded before it happens, asserts the exact old head at receive, and is recovered from the recorded chain

The loop SHALL push a fix with its own `push_fix`, never with `push_branch`, which stays create-only. A fix SHALL be one new commit that is a **direct child** of the current head `C`, built in a separate repair worktree. It SHALL be pushed through the real pre-push hook with unchanged vgate, with an explicit expected old value, `--force-with-lease=refs/heads/<branch>:<C>` and `<sha>:refs/heads/<branch>`, so the remote applies the update only when the branch is exactly `C` at receive time. The lease SHALL be the only force-like option: the loop SHALL NOT use `--force`, a `+` refspec, `--no-verify`, `--mirror` or `--delete`, SHALL refuse to start when `VERDICT_PREPUSH_SKIP` is set, SHALL NOT push the base or default branch, and SHALL NOT create an absent branch. If the lease is prohibited, or a test of the compare-and-set against a moved branch does not detect the move, the loop SHALL stop with `push_cas_unavailable` and push nothing; it SHALL NOT fall back to a plain push.

The trusted pre-push guard SHALL require exactly one update with the intended local SHA, destination ref and advertised nonzero remote OID `C`, in addition to the receive-time lease. If unavailable the loop SHALL stop with `push_cas_unavailable`.

The loop SHALL keep an append-only head lineage in `ci_repair.json`, each record `{head, parent, origin, tree_digest, attempt, state}` with origin `delivery`, `loop_fix` or `pipeline_autofix` and state `intended`, `pushed`, `observed`, `superseded` or `abandoned`. The **current head** is the one most recent `pushed` or `observed` record; at most one **intended head** exists and its parent is the current head; every other record is a **historic head**. It SHALL save the `intended` record durably before the push. It SHALL classify a remote head `R` with the single table of the design (Decision 7), first match wins, in which a historic head is never valid and a rollback to it SHALL stop the loop with `head_not_current`.

#### Scenario: Intent recorded first
- **WHEN** a fix is about to be pushed
- **THEN** its `intended` record is on disk before the push starts

#### Scenario: Advertisement differs from the recorded head
- **WHEN** the actual push advertises a deleted or rewound branch after the PR read, or the hook receives missing, malformed or extra ref updates
- **THEN** the hook rejects before transfer without changing the remote ref

#### Scenario: Lease names the current head
- **WHEN** the push is issued
- **THEN** its arguments contain `--force-with-lease=refs/heads/<branch>:<C>` with `C` the current head, no other force-like option, and the pre-push hook runs

#### Scenario: Branch moves between the read and the receive
- **WHEN** the branch is advanced after the loop read it and before the remote receives the push
- **THEN** the remote refuses, the loop re-reads the branch, stops with `branch_moved` because it exists at a changed tip, and nothing is overwritten

#### Scenario: Branch deleted after the read
- **WHEN** the branch is deleted after the loop read it and before the remote receives the push
- **THEN** the push is refused, nothing is created, and the loop stops with `branch_missing`, not `branch_moved`

#### Scenario: Fix is not a direct child
- **WHEN** the fix commit has two parents, or its parent is not the current head, or the current head is not its ancestor
- **THEN** the loop pushes nothing and stops

#### Scenario: Branch absent
- **WHEN** the remote branch does not exist at the read, at the receive, or when a refused push is reconciled
- **THEN** the loop stops with `branch_missing` and creates nothing

#### Scenario: Lease prohibited or ineffective
- **WHEN** policy or the host prohibits `--force-with-lease`, or the moved-branch test does not detect the move
- **THEN** the loop stops with `push_cas_unavailable` and does not push

#### Scenario: Killed before the push
- **WHEN** the process dies after the `intended` record and before the push, and the remote is still at the current head
- **THEN** the next run marks the record `abandoned`, counts the attempt as spent and does not push that commit blindly

#### Scenario: Killed after the push
- **WHEN** the process dies after the push and before it is recorded, and the remote is at the intended head
- **THEN** the next run marks it `pushed`, continues, and does not push again

#### Scenario: Rollback to a historic head
- **WHEN** the remote head equals a `superseded` or `abandoned` record
- **THEN** the loop stops with `head_not_current` and does not recover or adopt it

#### Scenario: Abandoned push lands late
- **WHEN** a record marked `abandoned` appears as the remote head
- **THEN** the loop stops with `head_not_current`

#### Scenario: Unrecorded remote head
- **WHEN** the remote head exists, is in no record, and is not a descendant of the current head or its ancestry cannot be determined
- **THEN** the loop stops with `head_unrecorded` and pushes nothing, whatever its author, subject or trailer

#### Scenario: Unrecorded descendant of the current head
- **WHEN** the remote head is in no record and descends from the current head, including a commit carrying the loop's author, subject and trailer
- **THEN** the loop stops with `head_moved` and pushes nothing

#### Scenario: Every remote head has exactly one result
- **WHEN** each combination of remote head, recorded chain and adoption setting in the design table is evaluated
- **THEN** each yields exactly one row's result, and none yields two different results

#### Scenario: Gate refuses the push
- **WHEN** the pre-push hook rejects the push
- **THEN** the loop stops with `vgate_rejected`, the remote is unchanged, and the attempt stays spent

#### Scenario: Bypass refused
- **WHEN** `VERDICT_PREPUSH_SKIP` is set
- **THEN** the loop refuses to start

#### Scenario: Delivery push unchanged
- **WHEN** `push_branch` is given a branch that already exists
- **THEN** it still refuses, as it does today

### Requirement: READY needs green checks and an independent review of the exact head, proved by reading the PR after `gh pr ready`

After a fix push the loop SHALL enter the ready gate for the new head with `review_required=True`, which runs the cross-family review whatever the in-run review level was. Verdict READY SHALL mean: every required check is green on that exact head, an independent review approved that exact head, and the PR was read back as ready on that exact head after the ready call. A green run or an approval of an earlier head SHALL NOT count.

GitHub's draft flag SHALL NOT be treated as Verdict READY. `gh pr ready` takes no expected head and is not a compare-and-set, so the loop SHALL: precheck that the PR head equals the evidenced head and that the PR is an open draft; persist the exact-head ready evidence before the call; call `gh pr ready`; re-read the PR head and draft flag immediately; and project READY only if the PR is ready and its head equals the evidenced head. If the head changed, cannot be read or the read fails, the result SHALL be `ready_unproven`, READY SHALL NOT be projected, and nothing SHALL authorize a merge. The loop SHALL NOT set the PR back to draft and SHALL NOT act on a newer head it did not push. It SHALL NOT claim the PR is always a draft or ready only on the evidenced head, because the GitHub toggle is not atomic and a person can change it at any time. A merge authority SHALL check the PR head itself at merge time, require it to equal the head of a confirmed ready evidence, and pin the merge to that SHA.

The loop SHALL save each repair route and its family to `ci_repair.json` **before** dispatching the repair to it, and each fallback route inside an attempt SHALL be saved before it is dispatched. The reviewer SHALL exclude the implementer families and the family of **every** route recorded as dispatched, including a fallback, a failed, a rejected and an abandoned one. A route whose family cannot be resolved SHALL NOT be given an invented family: it SHALL block readiness with `no_cross_family_reviewer` unless its family is independently established before the reviewer is chosen. If no allowed reviewer family is left the loop SHALL stop with `no_cross_family_reviewer`. A failing review SHALL stop the loop with `review_failed`, SHALL NOT be repaired by the loop, and SHALL leave the pull request a draft.

#### Scenario: Fix head is reviewed though the in-run review was family level
- **WHEN** the in-run review level was `family` and a fix is pushed
- **THEN** the cross-family review still runs for the fix head

#### Scenario: Both fixer families excluded
- **WHEN** attempt 1 used one family and attempt 2 another
- **THEN** the reviewer is from neither

#### Scenario: Fallback route is excluded too
- **WHEN** an attempt dispatched route A, fell back to route B and B produced the fix
- **THEN** the families of both A and B are excluded from the reviewer, and both were saved before their dispatch

#### Scenario: Crash during dispatch
- **WHEN** the process dies after a route is dispatched and before it returns
- **THEN** the route and its family are already in `ci_repair.json` and are excluded from the reviewer on resume

#### Scenario: Unresolvable family
- **WHEN** a dispatched route's family cannot be resolved
- **THEN** no family is invented for it, readiness is blocked with `no_cross_family_reviewer`, and a review is not started

#### Scenario: Family independently established
- **WHEN** an unresolved route's family is established from an operator-owned inventory entry or the route's own recorded model-family fact before the reviewer is chosen
- **THEN** that family is excluded and the review may proceed

#### Scenario: Only fixer families remain
- **WHEN** no family is left after the exclusions
- **THEN** the loop stops with `no_cross_family_reviewer`

#### Scenario: Review fails
- **WHEN** the review of the fix head fails
- **THEN** the loop stops with `review_failed`, does not call `gh pr ready`, and nothing else is pushed

#### Scenario: Stale approval
- **WHEN** a review approved an earlier head and the PR head has since changed
- **THEN** the PR is not marked ready

#### Scenario: Checks green but no review
- **WHEN** every required check is green on the head and no review of it exists
- **THEN** the PR is not marked ready

#### Scenario: Evidence saved before ready
- **WHEN** the green checks and the approval for the head are both read and the precheck passes
- **THEN** the exact-head ready evidence is on disk before `gh pr ready` is called

#### Scenario: Precheck fails
- **WHEN** the PR head differs from the evidenced head, or the PR is not an open draft
- **THEN** `gh pr ready` is not called

#### Scenario: READY only after the read-back
- **WHEN** `gh pr ready` returns success
- **THEN** READY is projected only after an immediate re-read shows the PR ready on the evidenced head

#### Scenario: Push lands between the check and the call
- **WHEN** a person pushes a new commit after the precheck and before the ready call takes effect
- **THEN** the re-read shows a different head, the result is `ready_unproven`, READY is not projected, and the loop neither sets the PR back to draft nor acts on the new head

#### Scenario: Push lands after the call
- **WHEN** a push lands between `gh pr ready` and the re-read
- **THEN** the result is `ready_unproven` and nothing authorizes a merge

#### Scenario: Head cannot be read back
- **WHEN** the re-read fails or returns an unknown head
- **THEN** the result is `ready_unproven`

#### Scenario: Not always draft
- **WHEN** the ready call was made and a race followed
- **THEN** the loop does not state that the PR is a draft or that it is ready on the evidenced head, and the evidence comment states the head Verdict last confirmed

#### Scenario: Merge guard is independent
- **WHEN** a merge is attempted on a PR whose evidence is `ready_unproven`, or whose head differs from the confirmed evidence
- **THEN** the merge authority refuses, and a permitted merge is pinned to the evidenced SHA

#### Scenario: Killed after ready and before the projection
- **WHEN** the process dies after `gh pr ready` and before `delivery.json` is updated, and the PR is ready on the evidenced head
- **THEN** the next run adopts it, projects READY, spends no attempt, runs no review and makes no second repair

#### Scenario: Ready on a different head
- **WHEN** the PR is ready but its head differs from the recorded evidence, or no evidence exists
- **THEN** the loop stops with `ready_unproven` and changes nothing

#### Scenario: Already-ready PR is not repaired
- **WHEN** a PR is ready when the loop starts
- **THEN** no repair, push or review is made

#### Scenario: Rerun on an unchanged head
- **WHEN** a rerun makes the checks green with no new commit
- **THEN** the existing review of that head is used and no review is repeated

### Requirement: A moved head is adopted only with trusted proof that the pipeline pushed that exact SHA

When the PR head moves without the loop, the loop SHALL stop with `head_moved`, except that it MAY adopt the new head `A` as a `pipeline_autofix` when **both** a trusted source and the content checks hold. A trusted source is a record whose author cannot be a person with push access and that names `A`: a check run created by the `github-actions` app for a `ci.yml` run of the parent head, whose output records `A` as the SHA it pushed. A commit status, comment, commit message, author, subject or trailer SHALL NOT qualify. The content checks are: `A` is a single commit whose parent is the current recorded head; the pinned autofix commands (`ruff check --fix-only --exit-zero .` then `ruff format .`, from the loop's own constants) reproduce `A`'s tree exactly in the separate worktree; and no changed path is protected. A tree that matches SHALL NOT substitute for the trusted source.

Adoption SHALL be disabled in this change, and SHALL stay disabled until a trusted source meeting this contract exists and is verified on a real run. While disabled, every moved head SHALL stop the loop with `head_moved`. An adopted head SHALL be recorded with origin `pipeline_autofix`, spend no attempt, re-enter the gate for `A`, and happen at most twice.

#### Scenario: Adoption is off
- **WHEN** the PR head moves to any commit, including a correct autofix
- **THEN** the loop stops with `head_moved`

#### Scenario: Same tree, different authority
- **WHEN** adoption is on and a person pushes a commit whose tree equals the autofix output while the autofix step for the parent was a no-op
- **THEN** the loop stops with `head_moved`

#### Scenario: Right tree, no trusted source
- **WHEN** adoption is on and the tree matches but no check run of the `github-actions` app names that SHA
- **THEN** the loop stops with `head_moved`

#### Scenario: Source from another app or kind
- **WHEN** the only record naming the SHA is a commit status, a comment, or a check run from another app
- **THEN** the loop stops with `head_moved`

#### Scenario: Source names a different commit
- **WHEN** a trusted check run names another SHA or another parent
- **THEN** the loop stops with `head_moved`

#### Scenario: Lookalike by name
- **WHEN** a commit has the autofix author and subject but its tree differs from the reproduction
- **THEN** the loop stops with `head_moved`

#### Scenario: Two commits or human commit
- **WHEN** the head moved by two commits, or a person pushed a commit that fails the content checks
- **THEN** the loop stops with `head_moved`

#### Scenario: Proven autofix, once enabled
- **WHEN** adoption is enabled, a trusted source names `A`, and every content check passes
- **THEN** `A` is recorded as `pipeline_autofix`, no attempt is spent and the gate is entered for it

#### Scenario: Re-entry bounded
- **WHEN** a third autofix commit arrives with adoption enabled
- **THEN** the loop stops with `head_moved`

### Requirement: A remote head is classified once, by graph position and the recorded chain, never by commit text

The loop SHALL classify a remote head `R` with one function, evaluating the design's table top to bottom with the first match winning: an absent branch is `branch_missing`; the current head continues (or abandons an unlanded intent); the intended head is recovered as pushed; any other recorded head is `head_not_current`; an existing head whose ancestry cannot be determined, or that is not a descendant of the current head and is in no record, is `head_unrecorded`; a descendant of the intended head first makes it current; an unrecorded **descendant** of the current head is `head_moved`, whatever its author, subject or trailer, including a copied loop trailer, and including when adoption is enabled but any adoption proof fails or cannot be obtained; only a descendant for which every adoption proof holds is adopted. Commit text SHALL NOT change the result. A branch found deleted, before the push or when a refused push is reconciled, SHALL be `branch_missing`; a branch that exists at a changed tip SHALL be `branch_moved`. Every classification SHALL yield exactly one result.

#### Scenario: Recorded intended head wins
- **WHEN** `R` equals the single intended head
- **THEN** it is recovered as `pushed` and neither `head_moved` nor `head_unrecorded` is reported

#### Scenario: Unrecorded descendant
- **WHEN** `R` descends from the current head, is in no record and is not adopted
- **THEN** the result is `head_moved`

#### Scenario: Descendant with a copied loop trailer
- **WHEN** `R` descends from the current head, carries the loop's author, subject and trailer, and is in no record
- **THEN** the result is `head_moved` and adoption is not granted by the text

#### Scenario: Adoption enabled but proof fails
- **WHEN** adoption is enabled, `R` descends from the current head, and the trusted source is missing or any content check fails
- **THEN** the result is `head_moved`

#### Scenario: Descendant of the intended head
- **WHEN** the intended push landed and the branch then advanced
- **THEN** the intended head is marked `pushed` and made current, and the result is `head_moved` (adoption off)

#### Scenario: Unrelated or rewritten history
- **WHEN** `R` exists, is in no record and is not a descendant of the current head
- **THEN** the result is `head_unrecorded`, whatever its author, subject or trailer

#### Scenario: Ancestry unknown
- **WHEN** the fetch or the ancestry check fails for an existing `R`
- **THEN** the result is `head_unrecorded`

#### Scenario: Deleted branch
- **WHEN** the branch is found absent before the push or when a refused push is reconciled
- **THEN** the result is `branch_missing` and not `branch_moved`

### Requirement: The delivery record is changed only by compare-and-set on `ready` and `ready_reason`

The loop SHALL change `delivery.json` only in its `ready` and `ready_reason` fields, under the run lock, and only when the record belongs to the bound run and still holds the values the loop saw at its start (`ready` false and the delivery's own `ci_red` reason). Otherwise it SHALL write nothing, record `delivery_record_conflict` in `ci_repair.json`, and report it. Every other field SHALL stay byte-identical, both callers SHALL use the story-delivery journaled final replacement protocol for reads, writes and interrupted recovery, and READY SHALL be projected only when `ci_repair.json` holds the exact-head green and review evidence.

#### Scenario: Stop projected
- **WHEN** the loop stops and the record still holds its original `ci_red` state
- **THEN** only `ready_reason` changes, every other field is unchanged and the digest matches

#### Scenario: Later READY is not overwritten
- **WHEN** the record already has `ready` true when a stale loop tries to record a stop
- **THEN** nothing is written and `delivery_record_conflict` is recorded

#### Scenario: Different reason
- **WHEN** the record's `ready_reason` is not the delivery's own `ci_red` stop
- **THEN** nothing is written and `delivery_record_conflict` is recorded

#### Scenario: Record of another run
- **WHEN** the record's run, issue, PR or branch does not match the binding
- **THEN** nothing is written and `delivery_record_conflict` is recorded

#### Scenario: READY without evidence
- **WHEN** `ci_repair.json` lacks green checks and a review for the PR's current head
- **THEN** `ready` is not set to true

### Requirement: The loop ends in READY or a stop the operator is told about

The loop SHALL end in exactly one of two states. It ends READY only when Verdict READY holds as the ready requirement defines it (green checks and an independent review on the exact head, read back as ready on that head). Otherwise the loop SHALL NOT mark the pull request ready, SHALL stop with a named stop code (the pull request stays a draft unless someone else changed that), and `verdict deliver` SHALL print the stop and exit with code 5 (`EXIT_CI_STOPPED`). No state SHALL wait without a deadline.

The loop SHALL NOT merge, approve, close or label a pull request or issue, create or edit a label, apply `merge:auto`, request reviewers, use `--admin`, or set a pull request back to draft. It SHALL change the draft state only through the gate's single `gh pr ready` call.

#### Scenario: Seeded lint failure is repaired
- **WHEN** a delivered PR has a seeded lint failure in a touched file and the repair, review and CI all pass
- **THEN** the PR is marked ready, READY is confirmed by the read-back, and `ci_repair.json` records the attempt, both heads and the reviewer route

#### Scenario: Seeded test failure that cannot be fixed
- **WHEN** a seeded test failure survives 2 attempts
- **THEN** the loop does not mark the PR ready, the stop is `attempts_exhausted`, and the command exits with 5 (`EXIT_CI_STOPPED`)

#### Scenario: Loop deadline
- **WHEN** the loop wall-clock deadline passes while it waits for CI or review
- **THEN** it stops with a named code and does not mark the PR ready

#### Scenario: No merge path
- **WHEN** the loop's modules are inspected
- **THEN** no call to merge, approve, close, label, create a label, apply `merge:auto`, request review, set a PR back to draft or `--admin` exists, and a test enforces this

### Requirement: The loop writes to GitHub only a bounded set of things

The loop SHALL write to GitHub in exactly three ways: at most 2 fix pushes through the pre-push gate, at most 2 job reruns on the same head, and one pull request comment per delivery, identified by a hidden marker keyed to the run, created once and edited in place when the loop reaches a terminal state. It SHALL post no comment per attempt, poll or rerun, and none on the issue.

The comment SHALL name the stop code or READY, attempts and reruns used, each failing job with a link, a redacted excerpt of at most 4 KiB per job, each fix commit with its review status, and the next step. For `secret_class` it SHALL name the job and conclusion only. It SHALL be built from escaped fields: no `@mention`, no closing keyword, issue references only as `Refs #N`.

#### Scenario: One comment however many attempts
- **WHEN** a delivery runs 2 fix attempts and 2 reruns and then stops
- **THEN** exactly one evidence comment exists on the PR and none on the issue

#### Scenario: Re-run after a stop
- **WHEN** `verdict deliver` is run again on a run whose loop stopped
- **THEN** the comment is edited in place, no attempt is added and no second comment appears

#### Scenario: Ready after a repair
- **WHEN** the loop spent at least one fix or rerun and the PR becomes ready
- **THEN** the same comment is edited to record what was done, and no second comment appears

#### Scenario: Ready with nothing spent
- **WHEN** the gate marks the PR ready and the loop spent no fix or rerun
- **THEN** the loop writes no comment

#### Scenario: Hostile text in a log
- **WHEN** a failing log contains `@owner`, `Closes #1` or a secret-shaped string
- **THEN** the comment contains none of them

#### Scenario: Comment cannot be written
- **WHEN** the comment write fails
- **THEN** the stop and its evidence are still recorded in `ci_repair.json`, the error is printed, and the exit code is unchanged

### Requirement: A failure is reproduced locally before any repair is spent

Before an attempt is recorded as started, the loop SHALL run the failing command at the unmodified head with no model call. A failure that fails locally SHALL proceed to repair. A failure that passes locally SHALL get one rerun of the failed job on the same head, from the rerun budget, and if it is red again the loop SHALL stop with `not_reproducible` without spending a fix attempt. A failure that cannot be run locally SHALL stop with `not_reproducible`.

#### Scenario: Real failure reproduces
- **WHEN** the failing test also fails locally at the head
- **THEN** the loop proceeds to record attempt 1 and run the repair

#### Scenario: Flake passes locally
- **WHEN** the failing test passes locally at the head
- **THEN** one rerun is requested, no model is called and no attempt is spent

#### Scenario: Flake stays red
- **WHEN** the rerun is red again and the failure still does not reproduce
- **THEN** the loop stops with `not_reproducible` and the attempt counter is still 0

#### Scenario: Cannot be run
- **WHEN** the failing test id cannot be parsed or a dependency is missing
- **THEN** the loop stops with `not_reproducible`

### Requirement: Only one loop runs per delivery

`run_ci_repair_loop` SHALL take an exclusive non-blocking lock in the run directory before reading `ci_repair.json` and hold it until the loop ends. A second loop on the same run SHALL exit with `loop_locked` and change nothing.

#### Scenario: Two deliveries race
- **WHEN** a second `verdict deliver` starts on a run whose loop holds the lock
- **THEN** it exits with `loop_locked` and no attempt, rerun, push or comment results from it

#### Scenario: Crash releases the lock
- **WHEN** the first process is killed
- **THEN** the next run acquires the lock and finds the spent attempts still counted

### Requirement: The loop is admitted through operator policy and the route budget

Each attempt SHALL be admitted through the operator policy action `ci.repair` and SHALL select its route through the existing selector and budget, with no hardcoded model. Policy that is unavailable or denies, or a spent budget or empty pool, SHALL stop the loop with `policy_unavailable`, `policy_denied` or `budget_exhausted`, never a hang.

#### Scenario: No rule authorizes the action
- **WHEN** the operator policy has no rule for `ci.repair`
- **THEN** admission is denied, the loop stops with `policy_denied` and runs no repair

#### Scenario: Policy denies
- **WHEN** the policy denies `ci.repair`
- **THEN** the loop stops with `policy_denied` and runs no repair

#### Scenario: No route admissible
- **WHEN** the selector has no admissible route for the repair
- **THEN** the loop stops with `budget_exhausted`
