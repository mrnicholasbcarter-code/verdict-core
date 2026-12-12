# Spec Delta: Story lifecycle

## ADDED Requirements

### Requirement: Accepted intake binds to exactly one run before any effect

The lifecycle controller SHALL obtain an accepted intake only through `verify_intake(repository, issue, home)` and SHALL NOT read any intake file directly. Before any run, branch, pull request or other external effect exists, it SHALL record an immutable binding of `(repository, issue, content_digest)` to one `run_id` in the trusted per-repository Verdict home, created exclusively and verified by read-back. A binding SHALL never be rewritten, replaced or deleted. Only the controller holding the story lock and a current fence SHALL create it.

#### Scenario: First invocation binds before starting
- **WHEN** `verify_intake` returns accepted for an issue and no binding exists
- **THEN** the binding and a `story_bound` ledger entry exist before the run start intent is appended, and the run id equals the story id derived from the issue and the first 12 hex characters of the digest

#### Scenario: Crash between acceptance and binding
- **WHEN** the controller stops after intake is accepted and before the binding exists
- **THEN** the next invocation creates the binding and no run, branch or pull request was created in between

#### Scenario: Crash after the binding core, before the ledger entry
- **WHEN** a verified core exists with no `story_bound` entry
- **THEN** the next invocation verifies the core, appends the entry, and creates no second binding

#### Scenario: Binding conflicts with where it is filed
- **WHEN** a core's repository, issue or digest differs from its path or its checksum fails
- **THEN** the story ends `BLOCKED` with `binding_conflict` and nothing is started or rewritten

#### Scenario: Same issue, new content
- **WHEN** `verify_intake` returns accepted with a digest different from the bound digest
- **THEN** the story ends `BLOCKED` with `intake_superseded` and the earlier binding is untouched

### Requirement: Intake that is newer, refused or incomplete blocks the prior acceptance

At the INTAKE stage and again immediately before every model-calling stage and every external effect, the controller SHALL call `verify_intake` and SHALL proceed only on an accepted result whose digest equals the bound digest. Any other result, including `intake_in_progress`, `intake_not_accepted`, `intake_digest_mismatch`, `intake_malformed` and `no_intake`, SHALL end the story `BLOCKED` with that code. The controller SHALL NOT fall back to an earlier acceptance.

#### Scenario: Interrupted intake replacement
- **WHEN** a newer intake claim exists with no decision
- **THEN** the next stage check ends `BLOCKED` with `intake_in_progress` and no model call or effect is made

#### Scenario: Refused replacement
- **WHEN** the newest intake decision is a refusal after an earlier acceptance
- **THEN** the story ends `BLOCKED` with `intake_not_accepted` and the earlier acceptance is not used

### Requirement: Repository identity comes from the shared origin resolver

The lifecycle SHALL identify the repository through the origin resolver delivery owns, from an explicit repository root, and SHALL place all state under a per-repository directory of the Verdict home, never under the working directory or a checkout. An unresolvable repository SHALL end `BLOCKED` with `repository_unresolved` before any write. The resolver SHALL NOT depend on the binding.

#### Scenario: Run from another working directory
- **WHEN** the controller is invoked from a directory other than the repository root
- **THEN** state is written under the home of the repository the explicit root resolves to and nothing is written under the working directory

#### Scenario: No usable origin
- **WHEN** the origin is missing, not `github.com`, or fails name validation
- **THEN** the story ends `BLOCKED` with `repository_unresolved` and nothing is written

### Requirement: The binding is readable by delivery only as a verified sealed binding

The lifecycle SHALL expose binding reads only through a `read_run_binding` port constructed with the trusted explicit repository root and the per-repository Verdict home and called with the run id alone; a caller SHALL NOT supply a root, home or path per call. The port SHALL return a binding only when the core verifies, its repository equals the resolver's identity for the explicit root, the issue and content digest match, and a `run_sealed` entry with a verified chain records the integration receipt. It SHALL return nothing for a missing, malformed, unsealed or chain-failing store. It SHALL perform no write. A run recorded `manual_unbound`, a run with no binding, and a run whose binding fails verification SHALL never qualify for automatic merge.

#### Scenario: Binding matches
- **WHEN** a sealed run is read with the same repository, issue, digest and receipt
- **THEN** the binding is returned

#### Scenario: Unsealed or missing
- **WHEN** the run completed no verification or has no binding
- **THEN** nothing is returned and delivery reports `run_binding_missing`

#### Scenario: Sibling repository
- **WHEN** the integration commit exists in a fork or sibling repository whose identity differs from the binding
- **THEN** the read does not match and delivery reports `run_repository_mismatch`

#### Scenario: Run id from another repository
- **WHEN** a port constructed for one repository is called with the run id of a story bound in another repository's home
- **THEN** nothing is returned and no other home is read

#### Scenario: Manual-unbound run
- **WHEN** a delivery record says `binding: manual_unbound`
- **THEN** the lifecycle merge port denies it and no later change may treat it as eligible

### Requirement: Stage state lives in a separate append-only hash-chained ledger

Each story SHALL have one ledger, separate from the intake log, the binding, the run's `events.jsonl` and `controller-operations.json`. Each entry SHALL carry `schema_version`, `seq`, the previous digest, a kind, the writer's fence and its own digest. Cited output files SHALL be written and flushed before the entry that cites them. Current state SHALL be a fold of the ledger and a cache SHALL never override it. Replay SHALL verify the chain and every cited digest, and SHALL name the first bad `seq`. A ledger with a higher major schema version SHALL be refused with nothing written.

#### Scenario: Ledger folds identically
- **WHEN** the same ledger is folded twice, or from a copy
- **THEN** the resulting state is identical

#### Scenario: Tampered ledger
- **WHEN** an entry is edited or removed
- **THEN** replay ends `ledger_corrupt` naming the first bad `seq`, and the controller repairs nothing

#### Scenario: Unsupported schema
- **WHEN** an entry has a higher major `schema_version`
- **THEN** the controller ends `ledger_schema_unsupported` and appends nothing

#### Scenario: Run events untouched
- **WHEN** lifecycle entries are appended
- **THEN** the run's `events.jsonl` and receipt digest are unchanged

### Requirement: Transitions are typed, guarded by evidence, and closed

State changes SHALL happen only through a single table of `(state, event)` pairs. A guard SHALL read verified evidence only: a service result, a read-only GitHub or git read, or a ledger fold. Model output SHALL NOT be an event or a guard input. Any pair not in the table SHALL be refused with `invalid_transition` and no ledger change. `DONE` SHALL be entered only when closeout for the story passes with an evidence file accepted by the repository's definition-of-done check.

#### Scenario: Unlisted pair
- **WHEN** an event is applied to a state that has no transition for it
- **THEN** it is refused with `invalid_transition` and the ledger is unchanged

#### Scenario: Model text asserts success
- **WHEN** a worker or reviewer text claims the story is done or approved
- **THEN** no transition occurs unless the owning service returns the typed result

#### Scenario: Stage with no installed service
- **WHEN** a stage has no installed service in production
- **THEN** the story ends `BLOCKED` with `stage_not_installed` and the stage is not skipped

### Requirement: One writer per story, with a lease and a monotonic fence

An invocation SHALL hold a non-blocking exclusive lock for the story for its whole duration and append a `lease` entry with owner identity, a bounded expiry and a fence one greater than the previous. Every append and every effect intent SHALL carry the fence, and before each, the writer SHALL re-read the ledger tail and stop with `fenced_out` if a greater fence exists. On takeover the new writer SHALL enter `RECOVERING`, revoke the previous generation's workers and verify none remain before any dispatch or retry. A lease SHALL bound waiting and SHALL NOT be treated as proof of progress.

#### Scenario: Concurrent invocation
- **WHEN** a second invocation starts while the first holds the lock
- **THEN** it ends `story_busy` having written nothing

#### Scenario: Stale writer resumes after takeover
- **WHEN** a paused writer resumes after another writer took over with a greater fence
- **THEN** it ends `fenced_out` and appends nothing and performs no effect

#### Scenario: Takeover with live workers
- **WHEN** the previous generation's workers are still running
- **THEN** they are killed and `populated=0` is verified before any replacement dispatch

### Requirement: Durable recovery intent precedes every external effect

Before any external effect, the controller SHALL append and flush an `intent` entry with a deterministic effect id, the effect kind, and the exact identity the effect will touch: repository, issue, branch, base, expected head, pull request when known, correlation marker, and fence. After the effect it SHALL append an `outcome`. On restart, an intent with no outcome SHALL put the story in `RECOVERING` and the controller SHALL read the exact identity read-only before any retry. A match SHALL be adopted without a second effect. An effect SHALL be retried only after a definitive read proves it absent and its service allows retry, and at most once under the same effect id. Any ambiguity, failed read, multiple candidates, or candidate with a different head or marker SHALL end `BLOCKED` with `effect_unconfirmed` and repeat nothing.

#### Scenario: Crash after intent, before effect
- **WHEN** the controller stops after the intent and the read shows the effect absent
- **THEN** the effect is performed once on restart

#### Scenario: Crash after effect, before outcome
- **WHEN** the controller stops after the effect and the read finds exactly the intended object
- **THEN** it is adopted, the outcome is recorded, and the effect was issued once across both invocations

#### Scenario: Ambiguous read
- **WHEN** the read fails or returns more than one candidate
- **THEN** the story ends `BLOCKED` with `effect_unconfirmed` and no second effect is issued

#### Scenario: Lookalike object
- **WHEN** a pull request has the same subject and author but a different head or marker
- **THEN** it is not adopted

#### Scenario: Crash before the intent
- **WHEN** the controller stops before the intent is appended
- **THEN** a later invocation performs the normal path with no adoption step

### Requirement: Readiness requires recorded exact-head evidence

The controller SHALL enter `READY` only when the ledger records, for one exact 40-hex head SHA and pull request: required checks green on that head, an independent cross-family review on that head whose route families exclude every family that produced the integration commit or a repair, and a delivery record naming the same head. A creation marker or pending record establishes identity only and SHALL NOT count as review or CI evidence. A head change SHALL invalidate the review and checks and SHALL return the story to verification. A new head SHALL be accepted only as the next link of the recorded repair chain (the repair loop's append-only head lineage, #1272), in which each repair is one fast-forward commit whose intent was recorded before its push and no pipeline-autofix head is adopted until its output SHA is provable; author, subject, branch tip and pull request body SHALL NOT establish provenance.

#### Scenario: Pull request readied by hand after failed checks
- **WHEN** a pull request is not draft on GitHub but the ledger holds no green evidence for its head
- **THEN** the story is not `READY`, the controller changes nothing on GitHub, and records `checks_not_green` or `evidence_missing`

#### Scenario: Head moves
- **WHEN** the head read from GitHub differs from the recorded head
- **THEN** earlier review and checks no longer apply and the story re-enters verification

#### Scenario: Head moved off the recorded chain
- **WHEN** the new head is not the next link of the recorded repair chain
- **THEN** the story ends `BLOCKED` with `head_moved_unrecorded`

#### Scenario: Lookalike repair commit
- **WHEN** a commit has the repair subject and author but no recorded intent
- **THEN** it is refused with `repair_chain_unverified`

#### Scenario: Crash after a repair push
- **WHEN** the controller stops after pushing a repair and before the outcome
- **THEN** the recorded intent identifies the new head, which is verified and adopted without a second push

### Requirement: Waiting is explicit, bounded, and resumable

Each waiting state SHALL name the awaited condition, how it is observed read-only, and its bound. An invocation SHALL NOT block on a wait: it SHALL record the wait and exit with a named status, and a later invocation SHALL continue. Budgets for stage attempts, effect retries, story wall time and supervisor restarts SHALL be recorded in the ledger so a restart does not reset them, and an exhausted budget SHALL end `FAILED` naming the budget.

#### Scenario: Waiting for approval
- **WHEN** the design pull request is open and not merged
- **THEN** the story is `WAIT_APPROVAL`, the invocation exits waiting, and nothing is polled in a loop

#### Scenario: Budget survives restart
- **WHEN** a restart follows two used repair attempts
- **THEN** the ledger shows two used and no third attempt starts

#### Scenario: Execution state survives resume
- **WHEN** a story resumes the execution stage
- **THEN** per-node failures, excluded routes and pools, escalation counters, salvage flags, processed control ids, supervisor restart count and deadline are restored from the recorded checkpoint, or the build records why a field cannot be restored

### Requirement: The story command starts or resumes; intake stays separate

`verdict story run N` SHALL start a story or resume the one for the accepted digest. `verdict build-issue N` SHALL remain intake-only and SHALL write no binding, ledger or run.

#### Scenario: Intake only
- **WHEN** `verdict build-issue N` accepts an issue
- **THEN** no binding, ledger or run exists until `verdict story run N` is invoked

#### Scenario: Resume
- **WHEN** `verdict story run N` finds a nonterminal story for the accepted digest
- **THEN** it resumes that story and starts no second one

### Requirement: A failed story is terminal for its digest and a resume never resets budgets

A `FAILED` story SHALL NOT be reset under the same digest in the first slice; only an issue edit that yields a new digest starts a new story. An interrupted nonterminal story SHALL resume from its ledger with its recorded budgets, and no resume SHALL reset a stage-attempt, effect-retry, wall-deadline or supervisor-restart budget.

#### Scenario: Retry of a failed story
- **WHEN** `verdict story run N` is invoked for a digest whose story is `FAILED`
- **THEN** it reports the failure and changes nothing

#### Scenario: Resume keeps budgets
- **WHEN** an interrupted story resumes after using one repair attempt and part of its wall deadline
- **THEN** the ledger still shows one attempt used and the original deadline

### Requirement: GitHub writes are limited to a fixed surface

The lifecycle and the services it dispatches SHALL write to GitHub only through: the design pull request, carrying the label `wip` applied once at creation to that new pull request; delivery's draft pull request, push and ready mark; and the repair push through the owning repair loop. It SHALL open no issue and SHALL NOT apply `acceptance-red`, which is reserved for the #1499 acceptance alert. It SHALL NOT create, edit or remove any label, apply `merge:auto`, comment on, assign, edit or close an issue, or approve a pull request. A missing label SHALL end `BLOCKED` with `label_missing`. The risk declared in the merged design SHALL be recorded and never derived or changed.

#### Scenario: Label does not exist
- **WHEN** `wip` is absent from the repository
- **THEN** the effect ends `BLOCKED` with `label_missing` and no label is created

#### Scenario: Failed or blocked story
- **WHEN** a story ends `FAILED` or stays `BLOCKED`
- **THEN** no issue is opened, no label is applied, and the story is reported by its exit status and its ledger

#### Scenario: Auto-merge label
- **WHEN** any lifecycle path could apply `merge:auto`
- **THEN** a test fails; no such path exists

#### Scenario: Risk not declared
- **WHEN** the merged design has no parseable risk declaration
- **THEN** the controller records `risk_undeclared`, which blocks any later authorization but not progress to `READY`

### Requirement: Design drift after approval blocks the build

The controller SHALL compare the merged design against the digests recorded at approval. A changed task-wording fingerprint, design digest or spec digest SHALL end `BLOCKED` with `design_changed` until a new design pull request is merged. A change confined to checkbox state or evidence text SHALL NOT.

#### Scenario: Task instruction edited
- **WHEN** a task's wording changes after approval
- **THEN** the story ends `BLOCKED` with `design_changed`

#### Scenario: Checkbox ticked
- **WHEN** only a checkbox or evidence text changes
- **THEN** the story continues

### Requirement: No merge authority until #1436

The lifecycle SHALL contain no merge call and SHALL have no transition to a merge effect. `READY` SHALL be the last progress state before an operator merge. A single merge-authority port SHALL exist whose only implementation denies with `merge_authority_disabled`. `WAIT_MERGE` SHALL observe merge state read-only. A static check SHALL fail if any command the lifecycle can build contains `merge`.

#### Scenario: Ready run asks for merge
- **WHEN** a bound, ready run reaches the merge port
- **THEN** it is denied with `merge_authority_disabled` and no merge command is issued

#### Scenario: Operator merges
- **WHEN** the operator merges the pull request
- **THEN** `WAIT_MERGE` observes it read-only and the story continues to closeout only with a recorded merge commit identity

### Requirement: Crash replay proves at-most-once effects offline

A deterministic offline suite SHALL, for each effect class `design_pr`, `run_start`, `deliver_publish`, `ready_mark` and `repair_push`, crash at four points: before the intent, after the intent, after the effect, and after the outcome. For each, a following invocation SHALL end with the same ordered transitions as an uncrashed reference run, each mutating `git` or `gh` call issued at most once, and every completed scripted worker node not repeated. The suite SHALL use the existing scripted executors and fake command runner and SHALL need no network, model or paid route.

#### Scenario: Matrix against reference
- **WHEN** each of the 20 crash cases is replayed
- **THEN** each equals its reference on transitions, mutating-call counts and worker invocations

#### Scenario: Real process kill
- **WHEN** a controller subprocess is killed with SIGKILL after the intent, mid-effect, and while holding the lease
- **THEN** a new invocation takes over, revokes workers, reconciles, and no effect is repeated

#### Scenario: No merge or stray label in any case
- **WHEN** any case in the suite runs
- **THEN** no command argument list contains `merge` and no label call other than `wip` on the design pull request is made and no issue is opened

### Requirement: Closure needs independent restart proof on installed main

The story SHALL NOT be reported done on fixture results alone. Post-merge tasks SHALL include a real interrupted run on installed main resumed without repeating completed work and creating exactly one draft pull request, two simultaneous invocations, a bound delivery and a `run_binding_missing` after the binding is removed, confirmation that no merge call occurred, and a re-run of the restart proof by someone other than the author with raw output recorded.

#### Scenario: Post-merge proof recorded
- **WHEN** the change is merged and installed
- **THEN** the `(post-merge)` tasks stay open until each live check has been run and its raw output recorded
