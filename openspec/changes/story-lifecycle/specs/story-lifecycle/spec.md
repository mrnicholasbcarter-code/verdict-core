# Spec Delta: Story lifecycle

## ADDED Requirements

### Requirement: Accepted intake binds to exactly one run before any effect

The lifecycle controller SHALL obtain the accepted intake only through the intake port and SHALL NOT read any intake file directly. Before any run, branch, pull request or other external effect exists, it SHALL publish an immutable binding of `(repository, issue, content_digest)` to one `run_id`, recording the bound `(seq, decision sha256)`, in the trusted per-repository Verdict home. The binding SHALL be one self-verifying file built in a temporary name, flushed, published with a link that fails if the name exists, and verified by read-back, so that no state exists in which a binding and its checksum disagree because of an interrupted write. A directory with no published file, or with only temporary files, SHALL mean unbound. A published binding SHALL never be rewritten, replaced or deleted. It SHALL be published as the `authorize` step of the intake recheck, only by the controller holding the story lock and a current fence.

#### Scenario: First invocation binds before starting
- **WHEN** intake is accepted and no binding exists
- **THEN** the binding and a `story_bound` ledger entry exist before the run start intent is appended, and the run id equals the story id derived from the issue and the first 12 hex characters of the digest

#### Scenario: Crash after the directory, before any file
- **WHEN** the controller stops after creating the binding directory
- **THEN** the story is unbound and the next invocation binds without error

#### Scenario: Crash after the temporary file
- **WHEN** the controller stops after writing the temporary file and before publishing
- **THEN** the temporary file is ignored and swept, the story is unbound, and the next invocation binds

#### Scenario: Crash after publishing, before the ledger entry
- **WHEN** a verified binding is published and no `story_bound` entry exists
- **THEN** the next invocation rechecks intake and appends the entry, and creates no second binding; if the recheck fails no run starts and the story is `BLOCKED` `intake_superseded` with the raw detail when the newest intake entry is not the bound decision, or with the genuine eligibility code or `intake_lock_timeout` when the live reads or lock fail on the bound decision

#### Scenario: Recovery recheck, newest entry is not the bound decision
- **WHEN** a published binding has no `story_bound` entry and the newest intake entry is a newer claim, a refusal or a malformed entry
- **THEN** the story ends `BLOCKED` `intake_superseded` with that raw detail and no run starts

#### Scenario: Recovery recheck, genuine eligibility failure or timeout
- **WHEN** a published binding has no `story_bound` entry, the newest decision is still the bound one, and permission is revoked, the issue is closed or `intake_lock_timeout` occurs
- **THEN** the story ends `BLOCKED` with that genuine code, not `intake_superseded`, and no run starts

#### Scenario: Corrupt or misfiled binding
- **WHEN** a published binding fails its digest or disagrees with the repository, issue or digest it is filed under
- **THEN** the story ends `BLOCKED` with `binding_conflict` and nothing is started or rewritten

#### Scenario: Same issue, new content
- **WHEN** a different accepted decision with a different digest exists
- **THEN** the story ends `BLOCKED` with `intake_superseded` and the earlier binding is untouched

### Requirement: Intake authority is rechecked at every gate

At the INTAKE stage and at every gate, the controller SHALL call `recheck_eligibility(expected, authorize)` of the intake contract, where `expected` is the `(seq, decision sha256)` of the accepted decision recorded in the binding and `authorize` is a local-only callable that runs under the intake lock with no network call. The gates are: before the binding is published, before every dispatch of a model-calling stage, before every external effect and every budget debit, and before delivery. The controller SHALL proceed only when the newest decision is exactly the bound decision and `authorize` ran. A matching `content_digest` alone SHALL NOT authorize. Every failure of the expected `(seq, sha256)` check, whether the newest entry is a newer accepted decision, a claim with no decision, a refusal or a malformed entry, SHALL end the story `BLOCKED` with `intake_superseded` carrying the raw detail. Genuine live eligibility failures on the bound decision (revoked permission, closed or retyped issue, reopened dependency) and `intake_lock_timeout` SHALL keep their own codes. Only the initial `verify_intake` before any binding exists SHALL return the raw intake code. The controller SHALL NOT fall back to an earlier acceptance.

#### Scenario: Newer acceptance with the same content
- **WHEN** a newer accepted decision exists with the same `content_digest` as the bound one
- **THEN** the gate ends `BLOCKED` with `intake_superseded` and `authorize` does not run

#### Scenario: Incomplete replacement during live reads
- **WHEN** a replacement claim starts after the gate's GitHub reads and before the recheck
- **THEN** the recheck ends `BLOCKED` with `intake_superseded` whose detail is `intake_in_progress`, and nothing is authorized

#### Scenario: Revoked permission or reopened dependency
- **WHEN** write permission is revoked or a dependency is reopened after acceptance, and the newest decision is still the bound one
- **THEN** the next gate ends `BLOCKED` with the genuine eligibility code, not `intake_superseded`, and no model call or effect is made

#### Scenario: Refused replacement
- **WHEN** the newest intake decision is a refusal after an earlier acceptance
- **THEN** the gate ends `BLOCKED` with `intake_superseded` whose detail is `intake_not_accepted`, and the earlier acceptance is not used

#### Scenario: Intake lock timeout
- **WHEN** the intake lock is not obtained within its timeout
- **THEN** the story ends `BLOCKED` with `intake_lock_timeout` and nothing is authorized

#### Scenario: Initial read before any binding
- **WHEN** the first `verify_intake` returns `intake_in_progress`
- **THEN** the story ends `BLOCKED` with the raw `intake_in_progress`, and no binding is created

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
- **WHEN** a state's port is the not-installed sentinel
- **THEN** the story ends `BLOCKED` with `stage_not_installed` and the stage is not skipped

#### Scenario: Production wiring reaches done
- **WHEN** the production ports are built with fakes only at the external boundary
- **THEN** no port on the path is the not-installed sentinel and a story reaches `DONE` through research, execution, an external merge and closeout with accepted closeout evidence

### Requirement: One writer per story; only the lock displaces a writer

An invocation SHALL hold a non-blocking exclusive lock for the story for its whole duration and append a `lease` entry with owner identity, an informational expiry and a fence one greater than the previous. The lock SHALL be the only way a writer is displaced: the kernel releases it when the holder dies, and a lease expiry SHALL NOT displace a live holder, including a stopped or stalled one. A contender that cannot take the lock SHALL end `story_busy` having written nothing, and SHALL report the holder as stale when the expiry has passed. Every append and every effect intent SHALL carry the fence, and before each, under the lock, the writer SHALL re-read the ledger tail and stop with `fenced_out` if a greater fence exists, and SHALL stop with `lock_lost` if the lock file it holds is no longer the file at its path. On takeover after a holder's death the new writer SHALL enter `RECOVERING`, revoke the previous generation's workers and verify none remain before any dispatch or retry. A lease SHALL bound waiting and SHALL NOT be treated as proof of progress.

#### Scenario: Concurrent invocation
- **WHEN** a second invocation starts while the first holds the lock
- **THEN** it ends `story_busy` having written nothing

#### Scenario: Paused holder is not displaced
- **WHEN** the holder is stopped past its expiry and a contender starts
- **THEN** the contender ends `story_busy` with the holder reported stale, and the holder, once continued, proceeds with its fence unchanged

#### Scenario: Holder dies
- **WHEN** the holder is killed and a new invocation starts
- **THEN** it takes over with a greater fence, revokes the previous workers, verifies `populated=0` before any dispatch, and reconciles

#### Scenario: Restored older ledger
- **WHEN** the ledger tail carries a greater fence than the writer's own
- **THEN** the writer ends `fenced_out` and appends nothing and performs no effect

#### Scenario: Lock file replaced
- **WHEN** the lock file at the path is not the file the writer holds
- **THEN** the writer ends `lock_lost` and appends nothing

### Requirement: Durable recovery intent precedes every external effect, and absence never licenses an unsafe retry

Before any external effect, the controller SHALL pass the intake gate and append and flush an `intent` entry with a deterministic effect id, the effect kind, and the exact identity the effect will touch: repository, issue, branch, base, expected head, pull request when known, correlation marker, and fence. The effect id SHALL be embedded in the effect where the owning service allows, so a late completion is recognizable by a read. After the effect it SHALL append an `outcome`. On restart, an intent with no outcome SHALL put the story in `RECOVERING` and the controller SHALL read the exact identity read-only, across all pull request states, before any retry. A match SHALL be adopted without a second effect, including a match that has since been closed or merged. A search of all states by marker SHALL be positive reconciliation only: it SHALL NOT be treated as durable idempotency, and an empty result SHALL NOT be treated as evidence that an earlier request did not execute, even when the marker is searchable. GitHub's refusal of a second open pull request for the same head and base is a property of the open state and SHALL NOT be treated as durable idempotency. A pull request create SHALL be retried or recreated only when it is positively proven never sent, meaning a verified, flushed terminal `outcome` of `not_dispatched` for that attempt exists and the previous writer is dead and revoked; the owning service's token file (`pr-create.intent`) SHALL NOT be read as such proof. Other remote effects SHALL be retried only when their class declares that a repeat cannot create a second effect whatever the first request does (a content-addressed compare-and-swap, an idempotent state set, or a create-only name that embeds the effect id). A retry SHALL happen at most once under the same effect id. Any ambiguity, failed read, multiple candidates, candidate with a different head or marker, or absence without such proof SHALL end `BLOCKED` with `effect_unconfirmed` and repeat nothing.

The controller SHALL record `not_dispatched` only on a terminal failure path that cannot invoke or enqueue the create. A preceding step's success SHALL NOT authorize retry. A permitted retry SHALL use a new fenced attempt and intent for the same effect id.

#### Scenario: Transmission followed by a crash and delayed completion
- **WHEN** the preceding step succeeded, `gh` sent the create, the writer died before recording its outcome and recovery finds no match
- **THEN** recovery blocks with `effect_unconfirmed` and issues no second create
- **AND** after delayed completion and intervening closure the matching closed PR is reconciled with exactly one create command across both generations

#### Scenario: Crash before the create command
- **WHEN** the controller stops after the intent and a verified, flushed terminal `not_dispatched` outcome proves the create command could not have been issued, and the previous writer is dead and revoked
- **THEN** the create is performed once on restart

#### Scenario: Crash after effect, before outcome
- **WHEN** the controller stops after the effect and the read finds exactly the intended object
- **THEN** it is adopted, the outcome is recorded, and the effect was issued once across both invocations

#### Scenario: Delayed completion across restart
- **WHEN** a first create request completes after the restart's absence read
- **THEN** no second create is issued from the absence read, the object is adopted by a re-read, and exactly one object exists

#### Scenario: Intervening closure
- **WHEN** the first pull request is closed or merged before the delayed first request would complete, and the restart's read of open pull requests shows none
- **THEN** the story adopts the closed or merged match by marker, or ends `BLOCKED` with `effect_unconfirmed`, and no second pull request is created

#### Scenario: Searchable marker finds nothing
- **WHEN** an intent has no outcome and a search of all states by the marker returns no pull request
- **THEN** the story ends `BLOCKED` with `effect_unconfirmed` and no create is issued

#### Scenario: Token file with no pull request
- **WHEN** a `pr-create.intent` token file exists and no pull request carries its marker
- **THEN** the story ends `BLOCKED` with `effect_unconfirmed` and the token file is not read as proof of non-execution

#### Scenario: Class with no retry safety
- **WHEN** an intent of a class that declares no retry safety and has no proof of never being sent has no outcome and the read finds nothing
- **THEN** the story ends `BLOCKED` with `effect_unconfirmed` and no second effect is issued

#### Scenario: Ambiguous read
- **WHEN** the read fails, is truncated, or returns more than one candidate
- **THEN** the story ends `BLOCKED` with `effect_unconfirmed` and no second effect is issued

#### Scenario: Lookalike object
- **WHEN** a pull request has the same subject and author but a different head or marker
- **THEN** it is not adopted

#### Scenario: Crash before the intent
- **WHEN** the controller stops before the intent is appended
- **THEN** a later invocation performs the normal path with no adoption step

### Requirement: Readiness requires exact-head evidence bound to the receipt, the lineage and the review

The controller SHALL enter `READY` only when one recorded evidence record for an exact 40-hex head SHA and pull request is confirmed by recomputation from its sources: the sealed integration receipt and events digest equal to the story's `run_sealed` pair and to the delivery record; the head reached from the delivery head through the repair loop's append-only head lineage with every link recorded and observed; required checks green on that head; and an independent cross-family review that is a verified PASS (the review gate's passing status, a digest matching the persisted result and the run's events, no unresolved finding, no lost findings, and complete exact-head coverage delivered by an explicit adapter from supported review raw data, because the review result carries no coverage field) whose start head and end head equal that head, whose diff digest equals the recomputed diff of that head against the base, and whose route families are disjoint from every family that produced the integration commit or a repair. A receipt, delivery record or run id of another story SHALL be refused `receipt_mismatch`. A creation marker or pending record establishes identity only and SHALL NOT count as review or CI evidence. A head change SHALL invalidate the review and checks and SHALL return the story to verification, and a review that ran while the head moved SHALL NOT be promoted to the new head. A new head SHALL be accepted only as the next link of the recorded lineage, in which each repair is one fast-forward commit whose intent was recorded before its push and no pipeline-autofix head is adopted until its output SHA is provable; author, subject, branch tip and pull request body SHALL NOT establish provenance.

#### Scenario: Pull request readied by hand after failed checks
- **WHEN** a pull request is not draft on GitHub but the ledger holds no green evidence for its head
- **THEN** the story is not `READY`, the controller changes nothing on GitHub, and records `checks_not_green` or `evidence_missing`

#### Scenario: Receipt substitution
- **WHEN** the evidence cites a receipt or delivery record whose digests differ from the story's sealed pair, or from another run
- **THEN** the story ends `BLOCKED` with `receipt_mismatch` and is not `READY`

#### Scenario: PASS with missing coverage evidence
- **WHEN** a review has status PASS, the right head, diff digest and independent families, but no adapter result, an unsupported raw shape, an unreadable raw reference, a covered head other than the recorded head, or a completed set not equal to the selected set
- **THEN** the story ends `BLOCKED` with `review_coverage_unverified` and is not `READY`

#### Scenario: Valid-identity review that did not pass
- **WHEN** a review has the right head, diff digest and independent families but its status is not a passing one, or it has an unresolved finding, lost findings or incomplete coverage
- **THEN** the story ends `BLOCKED` with `review_not_passed` and is not `READY`

#### Scenario: Reviewer also repaired
- **WHEN** a reviewer route family also produced the integration commit or a repair
- **THEN** the review is refused and the story stays out of `READY`

#### Scenario: Head moves during review
- **WHEN** the head at the end of a review differs from the head at its start
- **THEN** the review is not promoted to the new head and the story re-enters verification

#### Scenario: Head moves
- **WHEN** the head read from GitHub differs from the recorded head
- **THEN** earlier review and checks no longer apply and the story re-enters verification

#### Scenario: Head moved off the recorded chain
- **WHEN** the new head is not the next link of the recorded lineage
- **THEN** the story ends `BLOCKED` with `head_moved_unrecorded`

#### Scenario: Lookalike repair commit
- **WHEN** a commit has the repair subject and author but no recorded intent
- **THEN** it is refused with `repair_chain_unverified`

#### Scenario: Crash after a repair push
- **WHEN** the controller stops after pushing a repair and before the outcome
- **THEN** the recorded intent identifies the new head, which is verified and adopted without a second push

### Requirement: Waiting is explicit and bounded, and budgets are durable debits taken before dispatch

Each waiting state SHALL name the awaited condition, how it is observed read-only, and its bound. An invocation SHALL NOT block on a wait: it SHALL record the wait and exit with a named status, and a later invocation SHALL continue. Before any dispatch or retry that spends a budget (stage attempts, effect retries, repair attempts, supervisor restarts), the controller SHALL pass the intake gate and append and flush a `debit` entry naming the budget, amount, ordinal, dispatch or effect id, route, pool, control id and fence, and SHALL dispatch only after the append returns. The remaining budget SHALL be the ceiling minus the fold of the debits. A crash SHALL NOT refund a debit: a debit without an outcome is spent, its route and pool join the exclusion sets and its control id counts as processed. Restored counters SHALL be the maximum of the last checkpoint and the debit-derived counts. The wall deadline SHALL be fixed at the first binding and never moved by a resume. An exhausted budget SHALL end `FAILED` naming the budget. Resume SHALL restore per-node failures, excluded routes and pools, escalation counters, salvage flags, processed control ids, supervisor restart count and deadline from the checkpoint, and SHALL fail closed with `checkpoint_unrestorable` if a field cannot be applied; a field SHALL NOT be documented as not restored.

#### Scenario: Waiting for approval
- **WHEN** the design pull request is open and not merged
- **THEN** the story is `WAIT_APPROVAL`, the invocation exits waiting, and nothing is polled in a loop

#### Scenario: Crash between debit and dispatch
- **WHEN** the controller stops after the debit and before the dispatch
- **THEN** the budget is still debited after restart and no refund occurs

#### Scenario: Crash between dispatch and checkpoint
- **WHEN** the controller stops after the dispatch and before the checkpoint
- **THEN** the restored counters are at least the debit-derived counts, the dispatched route joins the exclusion set, and no extra attempt is taken

#### Scenario: Budget survives restart
- **WHEN** a restart follows two used repair attempts
- **THEN** the ledger shows two used and no third attempt starts

#### Scenario: Execution state survives resume
- **WHEN** a story resumes the execution stage
- **THEN** every listed field is restored from the checkpoint and the debit-derived counts, or the story ends `checkpoint_unrestorable`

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

Without separate operator authorization and tests for the #1507 creation-time label, design publication SHALL block before push. Amendment 1 grants no label writes. The lifecycle and the services it dispatches SHALL write to GitHub only through: the design pull request, carrying the label `wip` applied once at creation to that new pull request; delivery's draft pull request, push and ready mark; and the repair push through the owning repair loop. It SHALL open no issue and SHALL NOT apply `acceptance-red`, which is reserved for the #1499 acceptance alert. It SHALL NOT create, edit or remove any label, apply `merge:auto`, comment on, assign, edit or close an issue, or approve a pull request. A missing label SHALL end `BLOCKED` with `label_missing`. The risk declared in the merged design SHALL be recorded and never derived or changed.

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

### Requirement: No new merge authority; an externally validated merge continues to closeout

The lifecycle SHALL contain no merge call and SHALL have no transition to a merge effect. `READY` SHALL be the last state the lifecycle advances by itself. A single merge-authority port SHALL exist whose only implementation denies with `merge_authority_disabled`. `WAIT_MERGE` SHALL observe merge state read-only and SHALL accept a merge made by anyone only after validating that the pull request is merged in the resolved repository into the recorded base branch, that the head it consumed equals the recorded head, and that the merge commit exists on the base branch; it SHALL record a `merge_observed` entry with that commit. A validated merge SHALL move the story to `CLOSEOUT`. A static check SHALL fail if any command the lifecycle can build contains `merge`.

#### Scenario: Ready run asks for merge
- **WHEN** a bound, ready run reaches the merge port
- **THEN** it is denied with `merge_authority_disabled` and no merge command is issued

#### Scenario: Operator merges the recorded head
- **WHEN** the operator merges the pull request and the consumed head equals the recorded head
- **THEN** `WAIT_MERGE` records `merge_observed` read-only and the story continues to closeout

#### Scenario: Merge of a different head
- **WHEN** the pull request is merged with a head other than the recorded head
- **THEN** the story ends `BLOCKED` with `merged_head_mismatch` and does not reach closeout

#### Scenario: Closed without merge
- **WHEN** the pull request is closed unmerged
- **THEN** the story ends `BLOCKED` with `pr_closed_unmerged`

### Requirement: Crash replay proves at-most-once effects offline

A deterministic offline suite SHALL, for each effect class `design_pr`, `run_start`, `deliver_publish`, `ready_mark` and `repair_push`, crash at four points: before the intent, after the intent, after the effect, and after the outcome. For recoverable cases, a following invocation SHALL match the ordered business transitions of an uncrashed reference run (excluding recovery-only bookkeeping). For ambiguous PR creates, including intent without a verified terminal `not_dispatched` outcome or a confirmed matching PR, the invocation SHALL block with `effect_unconfirmed` and SHALL NOT retry creation. For every case, each mutating `git` or `gh` call issued at most once, and every completed scripted worker node not repeated. The suite SHALL use the existing scripted executors and fake command runner and SHALL need no network, model or paid route.

#### Scenario: Matrix against reference
- **WHEN** each of the 20 crash cases is replayed
- **THEN** recoverable cases match their reference on business transitions, mutating-call counts and worker invocations
- **AND** ambiguous PR creates block with `effect_unconfirmed` until positive reconciliation, issue zero create retries and repeat no completed worker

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

### Requirement: Research is deterministic, installed, and independent of the approved design

The RESEARCH stage SHALL be installed in production as a deterministic recorder that calls no model. Before SPECIFY it SHALL record only the base revision read from the explicit repository root, in a `research_basis` ledger entry with the bound intake decision, and it SHALL NOT require an approved design. After approval and before execution it SHALL pin the base again as `execution_base`. The execution stage SHALL let the runtime derive each node's source revisions from that node's actual `evidence.sources` path and revision pairs and SHALL pass `execution_base` as the research pack's repository revision; the lifecycle SHALL NOT derive revisions from task names or paths of the design. A named source that does not yet exist SHALL NOT be an error. The stage SHALL NOT bypass a design or review gate. An unreadable repository SHALL end `BLOCKED` with `research_basis_unreadable`.

#### Scenario: Fresh story with no design
- **WHEN** a story with no design reaches RESEARCH
- **THEN** `research_basis` holds the base revision only, from git reads alone, no model route is called, and the story proceeds to SPECIFY

#### Scenario: Per-node revisions from evidence
- **WHEN** a node starts after approval
- **THEN** its source revisions are exactly the path and revision pairs of its `evidence.sources` and its pack's repository revision is `execution_base`

#### Scenario: New file in a node's sources
- **WHEN** a node's evidence names a source file that does not exist yet
- **THEN** the pack records no revision for it and no error occurs

#### Scenario: Base moves before execution
- **WHEN** the base read before execution differs from the base recorded before SPECIFY
- **THEN** the change is recorded and the story is re-verified under the design-drift rule rather than using the stale base

#### Scenario: Unreadable repository
- **WHEN** the base revision cannot be read
- **THEN** the story ends `BLOCKED` with `research_basis_unreadable`
