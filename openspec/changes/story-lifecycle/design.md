# Design: Durable story lifecycle

## Context

Epic #1432 defines the lifecycle: INTAKE, RESEARCH, SPECIFY or WAIT_APPROVAL, PLAN, EXECUTE (the existing DAG), VERIFY, DELIVER or CI_REPAIR, READY, MERGE (only when authorized), then CLOSEOUT, WAIT_FRESHNESS or WAIT_CONFIRMATION, DONE, with explicit BLOCKED, CANCELLED, FAILED and RECOVERING paths. ADR-052 currently requires operator approval of the design and operator merge. #1434 (S02, reopened) owns the controller. The operator ordered the work on #1432: delivery fixes, then intake, spec drafting and the red-CI loop with short approved designs, then the proof run, then #1436 (merge authority), closeout automation and #1438.

At `fc5bb0a4` the pieces exist but nothing binds them:

| Piece | State on main | What it lacks for the lifecycle |
|---|---|---|
| Run state | `events.jsonl` via `EventLog` (`receipt.py`, fsync per event), `graph.json`, `controller-operations.json`, `controls.jsonl`, caches, git | No single authority. `--resume` restores the graph, producer, node commits and highest attempt only. It drops per-node failures, `excluded_routes`, `excluded_pools`, escalation counters, salvage flags, processed control ids, and the supervisor restart count and deadline |
| Leases | `controller_operations.py`: fixed per-phase caps, generation tokens, `register_worker`, `cleanup_workers` (kills containment, checks `populated=0`) | Scoped to one run's workers, not to a story |
| Delivery | `deliver_service.py`, `deliver_publish.py`; #1460 added `pr-create.intent` and `creation_unconfirmed` | Binds nothing to an issue; `delivery.json` is per run |
| Closeout | `verdict/closeout/` with a hash-chained ledger and a status vocabulary | Per declared story, post-merge only |
| Replay | `execution_session.py::ExecutionSession` | A second lifecycle abstraction used only by `verdict replay` and `failover-proof`. Frozen. Not a base |

The four stage drafts and the lifecycle depend on each other. The draft contracts this design binds to, with the heads read:

| Draft | Local head | Remote PR head | Contract used here |
|---|---|---|---|
| #1502 intake | `f1dbc2fd` | `acf38d6f` | Append-only decision log `<seq>/started.json` then `decision.json` and `decision.sha256`. The initial read is `verify_intake(repository, issue, home)`; D12 `recheck_eligibility` gates actions. It returns the newest entry only if it verifies and is `accepted`; otherwise `no_intake`, `intake_in_progress`, `intake_not_accepted`, `intake_digest_mismatch` or `intake_malformed`, and never an older acceptance. Intake holds no run id, stage or risk. No direct `intake.json` |
| #1507 spec drafting | `f995e6bf` | `222029e1` | Returns a `DesignApproval`; writes no stage into any shared record; digests `spec_revision_digest`, `design_digest`, `tasks_fingerprint` (task wording included, checkbox state and evidence text ignored); applies `wip` once at design-PR creation; the merged design declares risk |
| #1503 delivery | `750f3a44` | `8cf33c34` | Reads the binding through `read_run_binding(run id)`; needs run id, normalized repository, issue, content digest and integration receipt to match; `run_binding_missing`, `run_repository_mismatch`; `--manual-unbound` records `binding: manual_unbound`; `delivery-pending.json` is identity only; `delivery-ready-evidence.json` holds exact-head gate evidence; the shared origin resolver is independent of the binding |
| #1500 red-CI loop (issue #1272) | `7b765ce3` | `86aadd63` | Append-only `ci_repair.json` head lineage of records `{head, parent, origin, tree_digest, attempt, state}` with origin `delivery`, `loop_fix` or `pipeline_autofix` and state `intended`, `pushed` or `observed`; an `intended` record is saved before any network write; `push_fix` is separate from the create-only `push_branch`; `branch_moved` when the PR head is not the parent; adoption of a pipeline autofix is disabled until its output SHA is provable; `ci_repair.lock` (`loop_locked`); `EXIT_CI_STOPPED = 5`; `delivery.json` updated by compare-and-swap; the loop finds its run only through the #1434 binding and applies no label and opens no alert.| A repair is one new fast-forward commit on the recorded head, pushed through the real hook; two attempts; the new head re-requires cross-family review |
| #1501 ADR-052 Amendment 1 | `c46f1f28` | `deef8076` | Narrow opt-in automatic merge (`merge:auto`, low or medium risk). Off until the amendment is approved and #1436 is built |

Astra findings, each REQUEST CHANGES (`omni/codex/gpt-6.3-astra`, 2026-12-12), and where this design answers them:

| Draft head | Finding | Answered by |
|---|---|---|
| #1502 `acf38d6f` | Check write access before reading issue text; define early failure records; a failed replacement must not leave a consumable stale acceptance; test interrupted replacement | D2: the controller consumes only `verify_intake`, so a started-but-unfinished or refused newest entry blocks; scenario "Interrupted intake replacement" |
| #1507 `222029e1` | Require accepted, digest-verified intake before model calls; agree fields; store stage changes separately; reconcile automatic `wip` with #1501; fingerprint task instructions; test same-number rewrites vs checkbox-only edits | D2, D3, D12: the model-calling stages are guarded by a verified binding; stage changes live only in the ledger; the label rule is fixed in D11; the fingerprint is consumed from `DesignApproval` |
| #1503 `8cf33c34` | A pending record or marker establishes identity, not review or CI; require durable exact-head gate evidence or revalidate before `adopted_ready`; test manually readying a PR after failed checks | D9: READY is entered only from recorded exact-head evidence; scenario "PR readied by hand after failed checks" |
| #1500 `86aadd63` | Repair pushes separate from create-only delivery; persist the new head for crash recovery; exclude all fixer families from review; verify pipeline provenance, not author or subject; test interrupted pushes and lookalike commits | D8, D9 |
| #1501 `deef8076` | Failed gates stay in draft or repair, never READY; reconcile A1 and A2 for raised risk; operator opt-in after design approval; reconcile the no-label rule with #1507; rerun the changes job | D9, D11, D13 |

Proposed lifecycle boundaries: #1434 owns the durable `(repository, issue, content_digest)` to run binding, stages, reconciliation and closeout. Verdict home is per repository, never the working directory. The shared origin resolver is owned by delivery and is independent of the binding. Only #1507 may apply `wip` after separate authorization; labels are never created or edited and `merge:auto` is never applied. The merged design declares risk. READY needs green checks and an independent review on the exact head. A repair records intent before it pushes and is accepted only through a verified recorded chain. #1434 owns trusted persistence and writer authority of the binding. A `manual_unbound` run never qualifies for automatic merge.

Final decisions (Main, 2026-12-12): `verdict story run N` starts or resumes a story and `verdict build-issue N` stays intake-only. There is no same-digest reset of a `FAILED` story in the first slice. An interrupted nonterminal story resumes and its recorded budgets are never reset. Alerting is deferred, and `acceptance-red` is reserved for the #1499 acceptance alert, not for failed stories, so the lifecycle has no alert side effect. The binding port is bound at construction to the trusted explicit root and the per-repository home, with the run id only at the call site, as delivery calls it.

## Goals / Non-Goals

Goals:
- bind an accepted intake to exactly one run, durably, before any effect;
- record stage state, intent and outcome in one separate, replayable, versioned ledger;
- make every external effect safe to interrupt: at most once, reconciled before retry;
- exclude a second or stale writer;
- make READY mean "exact head, green, independently reviewed", durably;
- keep merge entirely outside this change.

Non-Goals:
- merge authority, risk classification or `merge:auto` handling (#1436, #1501, the amendment); the lifecycle reads a declared risk and never computes one;
- selecting a backlog issue (the operator names it);
- a second DAG, a new executor, or model-based transitions;
- changing intake rules (#1502), the design gates (#1507), delivery's create-only publish (#1503) or the repair loop's rules (#1500);
- multi-host leasing, a daemon, or a new runtime dependency;
- opening, closing or commenting on issues, alerting on failed or blocked stories (deferred; `acceptance-red` belongs to #1499), and any label operation beyond `wip` on the design PR.

## Decisions

### D1. Trusted home, per repository, never the working directory

The repository is identified by the shared origin resolver that delivery owns (#1503 D1, D6): `git remote get-url origin` from an explicit repository root, `github.com` only, normalized to `owner/name`. The lifecycle consumes it and does not reimplement it. The resolver does not depend on the binding, so it ships first (task 1.1).

State lives under `<verdict home>/repos/<key>/lifecycle/`, where `<verdict home>` is `verdict_home()` (never the current directory, never a checkout) and `<key>` is the key the resolver defines (`<owner>-<repo>-<12 hex>` in #1503). Directories are created `0700`, files `0600`. All writes go through one module that refuses an absolute path, `..` and any resolved path outside the home, as `closeout/ledger.py` does. An unresolvable repository ends `BLOCKED` with `repository_unresolved` before any write.

Layout under that home:

```
lifecycle/
  bindings/<issue>/<content_digest>/binding.json     # D3, one self-verifying file, published atomically, never rewritten
  bindings/<issue>/<content_digest>/.tmp-*            # D3, unpublished staging, ignored and swept under the lock
  stories/<story_id>/ledger.jsonl                     # D4, append-only hash chain
  stories/<story_id>/outputs/<seq>-<kind>.txt         # cited bytes, written before the citing entry
  stories/<story_id>/lock                             # D6, flock target
```

`story_id` is `story-<issue>-<digest12>`: the first 12 hex characters of `content_digest`. It is also the run id, so the same key always names the same run.

### D2. Intake authority is rechecked at every gate, not read once

The controller never reads intake files. Matching `content_digest` is not enough: a newer accepted decision with the same content, a replacement claim still in progress, a revoked write permission or a reopened dependency would all keep the digest equal while the authority behind it is gone. The controller therefore uses the shared recheck of #1502 D12 (local `faa90907`), `recheck_eligibility(expected, authorize)`:

- `expected` is the `(seq, decision.sha256)` of the accepted decision the story is bound to, recorded in the binding core (D3). `verify_intake(repository, issue, home)` supplies it once, at the first invocation.
- `authorize` is a local-only callable that runs under the intake lock with no network call. Intake reads the newest entry, requires it to be that exact decision, re-verifies it, and only then runs `authorize`. The controller's `authorize` callables are the binding publish (D3) and the append of the next `intent` or `debit` (D7, D10); a gate does nothing else under the lock.
- Live GitHub reads the gate needs (permission, dependencies, issue state) happen before the recheck and are fed to it; the recheck then decides on the newest decision, so a replacement that starts between the reads and the recheck blocks the gate.

Gates: before the binding is published (#1271 uses the same function before the design PR), before every dispatch of a model-calling stage, before every external effect and every budget debit, and before delivery. A wait that only observes does not need one. A gate that does not run `authorize` authorizes nothing: the stage does not start and the story ends `BLOCKED` with the intake detail below.

| Recheck result | Controller result |
|---|---|
| newest decision is the bound `(seq, sha256)` and verifies; `authorize` ran | proceed |
| the newest entry is not exactly the bound `(seq, sha256)`, whatever it is: a newer accepted decision (same or another `content_digest`), a newer claim with no decision, a refused decision, a malformed one, or one that fails its digest | `BLOCKED` `intake_superseded`, carrying the raw detail of what the newest entry is (for example `intake_in_progress`, `intake_not_accepted`, `intake_malformed`, or a newer accepted decision with whether the content digest changed); never the older acceptance. This is how #1502 D12 (local `faa90907`) maps every failed expected `(seq, sha256)` check |
| the live eligibility reads or `authorize` fail on the bound decision itself: permission revoked, issue closed or retyped, a dependency reopened (as the intake rules define), or the intake lock not obtained within its timeout | `BLOCKED` with that genuine eligibility code or `intake_lock_timeout`; nothing is authorized. These are not supersession and keep their own codes |
| the initial `verify_intake` before any binding exists returns anything but accepted | that raw code (`no_intake`, `intake_in_progress`, `intake_not_accepted`, `intake_digest_mismatch`, `intake_malformed`); there is no bound decision yet, so nothing is superseded |

Intake stays ignorant of runs, stages and risk. The controller keeps the one thing intake cannot: which run the accepted decision belongs to. The effects already issued before a replacement started are not undone; D7 reconciles them and the next gate blocks everything after them.

### D3. The binding: immutable, recorded first, sealed later

A binding has an immutable core and a sealing entry:

- **Core** (`binding.json`): `schema_version`, `story_id`, `run_id` (equal to `story_id`), `repository` (normalized), `issue_number`, `content_digest`, `intake_seq`, `intake_decision_sha256`, `created_at`, `writer` (the lease owner and fence of D6), and `self_digest`, the SHA-256 of the canonical JSON of every other field. It is one file, so no state exists in which a core and its checksum disagree by an interrupted write. The writer builds it as `.tmp-<fence>-<random>` in the same directory, `fsync`s it, publishes it with `os.link` to `binding.json` (which fails if the name exists, so the first publisher wins and a second invocation resumes that story), `fsync`s the directory, unlinks the temp file, and reads the published file back to verify `self_digest`. A published core is never rewritten, replaced or deleted. The directory is created idempotently and an empty directory, or one holding only `.tmp-*` files, means **unbound**.

**The port.** Bindings are read only through one port, constructed once by the composition root with the trusted explicit repository root (resolved by the shared resolver, D1) and the per-repository Verdict home, and called with the run id alone: `RunBindingPort.read_run_binding(run_id) -> RunBinding | None`. A caller cannot pass a root, home or path per call, so a run id from another repository cannot be read through a port built for this one. It returns a `RunBinding` only if the core verifies, its repository equals the resolver's identity for the construction root, and a `run_sealed` entry exists with a verified chain. It returns `None` before sealing, for an unreadable or malformed store, and for any chain failure. Delivery then ends `run_binding_missing` (#1503, whose call site `read_run_binding(run id)` is unchanged); a differing repository, issue, digest or receipt ends `run_repository_mismatch`. It does not downgrade, and it cannot write.

**Order of the first invocation:** 1. Resolve the repository (D1). 2. `verify_intake` (D2) for `(seq, sha256)`. 3. Take the story lock (D6). 4. Run `recheck_eligibility(expected, authorize)` where `authorize` is the binding publish above, so the binding exists only if the accepted decision was still the newest at the moment it was written. 5. Append `story_bound` citing `self_digest`. 6. Only then append the run-start intent (D7) through another gate and start the run with `run_id = story_id`.

**Crash recovery for the binding.** Recovery looks only at what is on disk under the lock and has no partial state to repair. (a) Crash after the directory is created or after a temp file is written: no `binding.json`, so the story is unbound; the next invocation sweeps `.tmp-*` and redoes steps 4 to 5. (b) Crash after the link and before the directory `fsync` or the temp unlink: after a restart `binding.json` is either present and verifying, or absent (case a); a leftover temp is swept. (c) Core published, no `story_bound`: the next invocation verifies `self_digest` and runs the recheck against the bound `(seq, sha256)`, then appends `story_bound`. If the newest intake entry is not that exact decision (newer accepted, incomplete, refused or malformed), the core stays, no run starts, and the story is `BLOCKED` `intake_superseded` with the raw detail, per D2. If instead the live eligibility reads or the lock fail on the bound decision (revoked permission, closed issue, reopened dependency, `intake_lock_timeout`), the story is `BLOCKED` with that genuine code and not `intake_superseded`. (d) `story_bound` present, run start intent absent or without outcome: D7 reconciliation. (e) A core that fails `self_digest`, or disagrees with the repository, issue or digest it is filed under: `BLOCKED` `binding_conflict` with nothing started; a link-published file cannot be torn, so this means tampering or disk corruption and is never repaired in place.

**Writer authority.** Only the lifecycle controller, holding the story lock and a current fence, appends to the ledger or creates a core. Delivery, repair, workers and the CLI `--manual-unbound` route write nothing here. The store is outside every checkout and workers get no path to it (their environment is scrubbed as `scrub_fencing_env` already does for fencing variables). A same-UID process that edits files is outside the trust model, as `controller_operations.py` already says; the hash chain and digest make an edit detectable, and a detected edit ends `ledger_corrupt` rather than being repaired.

### D4. A separate stage ledger

Each story has one append-only hash-chained ledger, `ledger.jsonl`, in the shape `closeout/ledger.py` already uses: per entry `seq`, `prev` (the previous digest, `GENESIS` first), `kind`, fields, and `sha256` over the canonical JSON of the rest; an output file is written and flushed before the entry that cites it; the append is the commit point; replay verifies the chain and every cited digest and names the first bad `seq`. The build either parametrizes the closeout module's root and path checks or extracts the chain helper unchanged (task 2.1). Closeout's own behaviour and tests do not change.

Why separate from the other stores:
- not the intake log: intake is immutable evidence about an issue, with no stage;
- not the binding: the binding is write-once identity;
- not `events.jsonl`: that is the run's receipt-bound event log, and the receipt digest covers it. Lifecycle events must not change a receipt that delivery verifies;
- not `controller-operations.json`: that is run-scoped worker ownership.

Entry kinds: `story_bound`, `lease` (acquire, release, takeover), `transition`, `intent`, `outcome`, `wait`, `refusal`, `run_sealed`, `budget`, `checkpoint`. Every entry carries `schema_version`, the `fence` of its writer, and where relevant the receipt links: `receipt_digest`, `events_digest`, `delivery_digest`, PR URL, branch, head SHA, `design_digest`, `tasks_fingerprint`. A reader that meets a higher major `schema_version` ends `ledger_schema_unsupported` and writes nothing. State is never stored as authority: it is the fold of the ledger. A `state.json` cache, if added for display, is rebuilt from the ledger and ignored on any mismatch.

### D5. The typed machine, with no model authority

States (enum): `INTAKE`, `RESEARCH`, `SPECIFY`, `WAIT_APPROVAL`, `PLAN`, `EXECUTE`, `VERIFY`, `DELIVER`, `WAIT_CHECKS`, `CI_REPAIR`, `READY`, `WAIT_MERGE`, `CLOSEOUT`, `WAIT_FRESHNESS`, `WAIT_CONFIRMATION`, `DONE`, `BLOCKED`, `RECOVERING`, `CANCELLED`, `FAILED`. `MERGE` exists in the enum as a reserved name with no inbound transition in this change (D13).

A transition is `(state, event) -> (state', effects)` with a guard over verified evidence: a service return value, a read-only GitHub or git read, or a ledger fold. A model's text is never an event and never a guard input. Models run only inside the stages that already use them (drafting, the DAG's nodes, review), and what returns to the controller is those services' typed results. The table is one data structure; a test iterates every `(state, event)` pair and requires exactly the listed pairs to succeed and every other pair to produce `invalid_transition` with no ledger change.

Terminal states are `DONE`, `CANCELLED` and `FAILED`. `DONE` is entered only when the closeout status for the story passes with the evidence file accepted by `scripts/check_dod.py`; the controller never declares done itself. `CANCELLED` is entered by an operator action or by a superseded story with no outstanding intent. `FAILED` is entered when a budget (D10) is exhausted or the ledger or binding is corrupt. A `FAILED` story is terminal for its digest: the first slice has no reset under the same digest, and only an issue edit that produces a new digest starts a new story. `BLOCKED` is non-terminal and carries a typed reason; it is left only by an event that clears that reason.

### D6. One writer: lock, lease and fence

An invocation takes a non-blocking exclusive `flock` on `stories/<story_id>/lock` and holds it for its whole duration. The kernel releases the lock when the holder dies, and only then. If the lock is held, the invocation ends `story_busy` having written nothing, whatever the holder is doing, including when it is paused or stalled. On acquire the writer appends a `lease` entry with `owner` (pid and start identity from `process_identity`), `acquired_at`, an informational `expires_at`, and `fence = previous fence + 1`.

What each mechanism does, and does not:
- **The lock is the only displacement mechanism.** A lease expiry never displaces a live holder. A stopped (`SIGSTOP`) or stalled holder keeps the lock; contenders end `story_busy` and report `holder_stale: true` with the owner identity once `expires_at` has passed, so an operator can act. The controller itself never signals another invocation.
- **Takeover happens only when the lock is acquired**, which means the previous holder is dead (or the operator killed it). The new writer then finds a last `lease` with no release, enters `RECOVERING`, appends a takeover lease with `fence + 1`, revokes the previous generation's workers through the existing `cleanup_workers` (kill containment, verify `populated=0`) before any dispatch or retry, and reconciles (D7).
- **The fence guards what the lock cannot see.** Under the lock, before every append and every effect, the writer re-reads the ledger tail and stops with `fenced_out` if a greater fence exists (a ledger restored from an older copy, a second host on a shared directory). It also checks that the lock file it holds is still the file at the path (same device and inode) and stops with `lock_lost` otherwise. Neither check displaces anyone.
- A lease bounds waiting; it does not prove progress, as `controller_operations.py` says of its leases.
- Scope: one host. Multi-host is out of scope.

### D7. Intent before every effect, reconciliation and idempotency before every retry

The controller does not perform GitHub or git effects itself. It calls the owning service and wraps the call:

1. **Gate and intent.** Run the intake recheck (D2) with `authorize` appending and flushing an `intent` entry: a deterministic `effect_id = sha256(story_id, stage, effect_kind, target, ordinal)`, the effect kind, and the exact identity the effect will produce or touch (repository, issue, branch, base, expected head SHA, PR number if known, correlation marker, fence). The `effect_id` is also embedded in the effect itself (branch name, PR marker or commit trailer, as the owning service allows) so a late completion is recognizable by a read.
2. **Effect.** Call the service (design PR, delivery, ready mark, repair push). The services keep their own finer intent files (`pr-create.intent` from #1460, a 32-hex token file created exclusively and flushed before the create, whose token is embedded in the PR body as a `verdict-create` marker and is not a state record, `delivery-pending.json` and the ready evidence from #1503, and the repair loop's append-only `ci_repair.json` of #1272, whose `intended` record is saved before any network write). The lifecycle intent is the outer envelope and does not replace them.
3. **Outcome.** Append an `outcome` entry with the service's typed result and the receipt links.

A restart that finds an `intent` with no `outcome` enters `RECOVERING` and, before any retry, reads the exact identity read-only: repository, issue, branch, PR (by marker and expected branches, all states), head SHA and, where relevant, merge state.

| Reconciliation result | Next |
|---|---|
| effect present and matches the intent exactly | append `outcome` as adopted; continue; no second effect |
| absent on the read, and the effect class is retry-safe (below), or the effect is positively proven never sent | retry once under the same `effect_id`, within the budget of D10 |
| absent, but the class is not retry-safe | `BLOCKED` `effect_unconfirmed`; nothing is repeated |
| anything else: a read failed, the lookup is ambiguous, two candidates match, a candidate carries a different head or marker | `BLOCKED` `effect_unconfirmed`; nothing is repeated |

**An absence read is not proof of non-execution.** A request killed with the client may still be in flight and complete after the read (a delayed completion across the restart). So a remote retry is allowed only when a repeat cannot create a second effect, whatever the first request does. Each effect class declares one of these, and a class declaring none is never retried (it can only be adopted or ends `effect_unconfirmed`):

| Effect class | Retry-safety | Why a delayed first request cannot duplicate |
|---|---|---|
| `design_pr` (PR create) | none, for the PR create | GitHub's refusal of a second open PR for the same head and base is a property of the open state, not durable idempotency: the first PR can be closed or merged before a delayed first request completes, and a retry or the late request would then create another. Searching all states by marker is positive reconciliation only, never idempotency or proof of non-execution. The create is retried only when positively proven never sent (below), never on an absence read; an ambiguous create is adopted only by positive reconciliation and otherwise stays `BLOCKED` `effect_unconfirmed` |
| `deliver_publish` (branch push, draft PR) | local-proven-by-death | delivery is a local process, and its own `pr-create.intent` still stops a second PR create. One more intent is allowed only when every earlier intent declared this class, no `delivery.json` exists, the run lock is free and no record shows an earlier push that may be live; otherwise the run stays BLOCKED. An intent recorded as `none` is never retried. A dispatch refused before publishing is recorded `blocked` with `not_published`, is not replayed and spends no attempt |
| branch push inside `deliver_publish` | create-only on a name containing the `effect_id` | a late duplicate of the same push is refused or a no-op on the same object, so it may be retried after a read shows the ref absent |
| `repair_push` | content-addressed, compare-and-swap | the push moves the branch from the recorded parent to the recorded commit; a delayed duplicate is a no-op on the same object, and a branch that has moved fails the swap (`branch_moved`) |
| `ready_mark` | state set | marking ready is idempotent |
| `run_start` | local, proven by death | the run directory is created exclusively by run id; the previous generation's workers were revoked and `populated=0` verified (D6), which proves non-execution of the local effect |

**Terminal pre-dispatch failure.** Only the failure branch that irrevocably exits before handing off to any sender can record `not_dispatched`. It never invokes or queues `gh`. A successful preceding step, writer death, a missing outcome or an uncertain handoff cannot prove non-execution. A permitted retry requires a fresh fenced attempt and intent under the same effect id.

**Positive reconciliation for a PR create.** An intent with no outcome is adopted only by finding exactly one PR, in any state (open, closed, merged), whose body carries the intent's `effect_id` marker and whose head and base equal the intent's. A closed or merged match is adopted as that effect's outcome, not recreated, as #1460's own `_recover_create` reads `gh pr list --state all` by head and base and treats a truncated or unparseable list as unresolved. **A search of all states by marker is positive reconciliation only.** It can prove that a create happened. It is never durable idempotency and never evidence that the request did not execute: an empty result, even with a searchable marker, cannot exclude a request still in flight, one delayed past the search, or a PR later deleted or hidden. A PR create is retried or recreated only when it is positively proven never sent, which means a verified, flushed terminal `outcome` of `not_dispatched` for that attempt exists and the previous generation's writer is dead and revoked (D6). #1460's `pr-create.intent` does not qualify: its state names are the existence of the file and a 32-hex token, written before the create and never updated, so it cannot say that a request was not sent, and the lifecycle must not read it as such. Absent that proof, including every case of an absent marker, the story ends `BLOCKED` `effect_unconfirmed` until an operator or a later positive reconciliation resolves it. For every class that is retried the harness proves the claim (D14).

Effect classes in this change: `design_pr`, `run_start`, `deliver_publish`, `ready_mark`, `repair_push`. Only `design_pr` creates a GitHub object that delivery does not create. No alert issue is an effect class (D11).

### D8. Dispatch: existing services only

| Stage | Dispatches to | Notes |
|---|---|---|
| INTAKE | `verify_intake` (#1502) | read only |
| RESEARCH | a deterministic recorder, no model: `ResearchBasis` (below) | before SPECIFY it records only the base revision from the explicit repository root, read-only, in a `research_basis` ledger entry. Per-node source revisions are not a RESEARCH output: after approval, EXECUTE's existing per-node research packs derive them from each node's actual `evidence.sources` path and revision pairs (`runtime.py`, `source_revisions`, into `create_research_pack` and `reuse_research_pack` in `worker_context.py`). It calls no model and bypasses no design or review gate (#1507 and the DAG's own admission still apply) |
| SPECIFY, WAIT_APPROVAL | spec drafting (#1507): `DesignApproval`, design PR | approval is the operator's merge of the design PR and nothing else; edits after approval use #1507's classification (task wording changes versus checkbox-only changes) |
| PLAN, EXECUTE | the existing planner and `run_golden_path` with `run_id = story_id` | one dispatch; the lifecycle never sees nodes, so there is no second DAG |
| VERIFY | receipt verification and the run's outcome (`COMPLETE`) | on success appends `run_sealed` |
| DELIVER, WAIT_CHECKS | `deliver_run` (#1503) | delivery reads the binding through `read_run_binding` |
| CI_REPAIR | the repair loop (#1500, issue #1272) | bounded by its own two attempts; its stop (`EXIT_CI_STOPPED`, exit 5 in #1272) maps to `BLOCKED` `ci_stopped` |
| CLOSEOUT, WAIT_FRESHNESS, WAIT_CONFIRMATION | the existing closeout cycle (`verdict/closeout`) | its statuses (`waiting_install`, `needs_first`, `waiting_checks`, `waiting_window`, `needs_fresh`, `needs_draft`, `awaiting_confirmation`, `needs_person`) map onto these states by a table in the build |

**RESEARCH has a reachable production path.** The stage is installed, not a stub, and it needs nothing that exists only after approval. Before SPECIFY, `ResearchBasis` runs `git rev-parse` for the base commit of the explicit repository root through the injected argument-list runner and appends `research_basis` with `repo_revision` and the intake `(seq, sha256)`. It does not read the approved design, because a fresh story has none: it has not reached SPECIFY or WAIT_APPROVAL. After approval the base is pinned again, immediately before EXECUTE, as `execution_base` (a second `git rev-parse`; a changed base before execution is recorded and the story takes the design-drift check of D12 and its re-verification rather than silently using a stale base). EXECUTE then lets the runtime derive each node's `source_revisions` from that node's actual `evidence.sources` path and revision pairs, as `runtime.py` already does, and passes `execution_base` as the pack's `repo_revision`. The lifecycle never reads task names or paths from the design to build revisions, and it records no per-node revisions of its own. A source that the node's evidence names but that does not yet exist (a new file) is not an error: the pack records no revision for it, and the file is covered by the node's declared outputs and the review's coverage, not by RESEARCH. Nothing here needs an LLM, so no research step can be skipped or bypassed by policy, and an unreadable repository ends `BLOCKED` `research_basis_unreadable`, not `stage_not_installed`. `stage_not_installed` remains only for a state whose port is the `NotInstalled` sentinel, and a production-wiring test requires every state on the path to `DONE` to have a real port (D14).

Resume of EXECUTE additionally closes the source-check gap. Restoration is mandatory. At each checkpoint the controller records, in a `checkpoint` entry, a digest-linked snapshot of the state `--resume` drops today: per-node failures, `excluded_routes`, `excluded_pools`, escalation counters, salvage flags, processed control message ids, supervisor restart count and total deadline. On resume it supplies that snapshot back to the run and the run fails closed (`checkpoint_unrestorable`) if it cannot apply a field. Where `run.py` has no interface to restore a field, the build adds the smallest one; documenting a field as not restored is not an option, because an unrestored counter is a reset budget. A crash between a dispatch and its checkpoint is covered by the durable pre-dispatch debits of D10, which the restored counters never fall below.

The lifecycle never reuses `ExecutionSession`.

### D9. READY means exact head, with evidence bound to the receipt, the lineage and the review

A PR is `READY` for the controller only when the ledger holds one `ready_evidence` record for an exact head SHA `H` (40 hex) and PR number `P`, and the guard recomputes every link below from sources rather than trusting the record:

1. **Sealed integration receipt.** The record cites `receipt_digest` and `events_digest` from the story's `run_sealed` entry, and the delivery record names the same pair and the same `integration_commit`. The guard re-verifies the receipt against `events.jsonl` and requires the pair to equal the binding's sealed pair. A receipt, delivery record or `run_id` from any other story is refused `receipt_mismatch`.
2. **Accepted repair lineage.** `H` is either the integration commit's delivery head, or the last link of the repair loop's append-only `ci_repair.json` lineage (#1272, local `7b765ce3`: records of head, parent, origin, tree digest, attempt and state, with an `intended` record saved before any network write, and `branch_moved` when the PR head is not the recorded parent at push time). The guard walks the lineage link by link from the delivery head to `H`, requires every link `observed`, and records the lineage digest. Adoption of a `pipeline_autofix` head stays disabled until its output SHA is provable (#1272 D9). Author, subject, branch tip and PR body never establish provenance; a commit with the repair subject and author but no recorded `intended` link is refused `repair_chain_unverified`.
3. **Green required checks on `H`**, read from GitHub and recorded with the check names and conclusions.
4. **Independent review of `H`, with a verified PASS.** The review record carries the review gate's own result (`verdict/orchestration/review.py`: `status`, the findings, `findings_lost`, and coverage), and the guard requires all of: `status == "PASS"` and not `ERROR`, `SKIPPED` or any other value; a verified result, meaning the record's digest equals the digest the review gate persisted and the run's events contain the matching review completion; no unresolved finding of any severity; `findings_lost == 0`; and complete coverage, with the completed file set equal to the selected file set and not empty. **Coverage is not a field of `ReviewResult` today.** The contract on main (`verdict/orchestration/contracts.py`) carries `status`, `findings`, `findings_lost` and `raw_ref`, and no selected or completed file sets; the review gate derives its "files reviewed" and partial-budget vetoes inside `review.py` from the OCR payload's `manifest` and `summary`. The lifecycle therefore requires an explicit `ReviewCoverageAdapter` (build task 7.1a) that reads the raw OCR data the `raw_ref` points to, verifies that data against the review's persisted digest and the exact head, and returns `selected_files`, `completed_files` and the head it covered. The adapter supports only the OCR raw shapes it recognizes and returns nothing for any other. **The absence of verified exact-head coverage evidence blocks:** with no adapter result, an unsupported raw shape, an unreadable `raw_ref`, a head that differs from `H`, an empty selected set, or a completed set that is not equal to the selected set, the review is refused `review_coverage_unverified` even when its status is `PASS`. No code may assume a coverage field exists on `ReviewResult` until the contract adds one A review that is identity-valid but rejected, skipped, partial, lost findings, or covering fewer files than selected is refused `review_not_passed` and the story does not become `READY`. The review record also names `head_at_start`, `head_at_end`, the base, and a diff digest. The guard requires `head_at_start == head_at_end == H`, recomputes the digest of the diff of `H` against the base, and requires the reviewer route families to be disjoint from the set of families that produced the integration commit (from the receipt) and every repair (from the lineage). A review whose head moved while it ran is never promoted to a review of the new head.
5. **The delivery record** (or the pending and ready-evidence records of #1503) names the same `H`.

Rules:
- **Identity is not readiness.** `delivery-pending.json` and a creation marker establish which PR belongs to the run. They are never evidence of review or CI (Astra, #1503). A PR found ready on GitHub with no recorded evidence, or with failing checks on `H`, is not adopted as READY: the state is `CI_REPAIR` or `BLOCKED` `evidence_missing` or `checks_not_green`, and the controller records the observation without marking or unmarking anything.
- **A head change invalidates.** If the head read from GitHub differs from `H`, the review and the checks no longer apply and the story re-enters verification for the new head. A head that is not the next link of the recorded lineage ends `BLOCKED` `head_moved_unrecorded`.
- **Repair intent.** A repair is one new fast-forward commit on the recorded head. Its intent (the commit and its parent) is recorded before the push (D7), so a crash after the push recovers the new head from the record.
- **Merge is not here.** READY is the last state the lifecycle advances by itself. `WAIT_MERGE` observes, read-only, whether the PR has been merged by someone else (D13).

### D10. Waiting states, budgets, resumable invocation

Each waiting state names the awaited condition, the read-only observation, and a bound:

| State | Awaits | Observed by | Bound |
|---|---|---|---|
| `WAIT_APPROVAL` | operator merge of the design PR | `DesignApproval` detection (#1507) | none; reports age |
| `WAIT_CHECKS` | required checks on `H` | GitHub check read | the delivery CI deadline; on expiry `BLOCKED` `checks_timeout` |
| `WAIT_MERGE` | operator merge | PR state read | none; reports age |
| `WAIT_FRESHNESS`, `WAIT_CONFIRMATION` | closeout window and confirmation | closeout status | closeout's own windows |

An invocation does not block on a wait. It advances until it reaches a wait, a terminal state or a block, writes a `wait` or `transition` entry, and exits with a named status: 0 when it progressed or is waiting, 3 when blocked or refused, 4 when failed (the exit codes `verdict deliver` uses and #1502 adopts). A timer (the closeout timer, #1352) or the operator re-invokes it. This change adds no daemon.

**Budgets are durable debits, taken before dispatch.** Budgets are counted in the ledger, so a restart does not reset them (the source check found supervisor restart count and deadline restart per invocation): attempts per stage (drafting rounds and repair attempts as their owning designs fix them, two repair attempts per ADR-052 decision 4), effect retries, a story-level wall deadline, and supervisor restarts. Before any dispatch or retry that spends a budget, under the lock and after the intake gate (D2), the controller appends and flushes a `debit` entry: the budget name, the amount, the ordinal, the `dispatch_id` or `effect_id`, the route and pool chosen, the control message id when one applies, and the fence. Only after the append returns does it dispatch. The remaining budget is the ceiling minus the fold of the debits, never a counter held in memory or in the run's own files.

A crash never refunds. A debit with no matching outcome is spent: the dispatch might have run, so the attempt is counted, its route and pool join the exclusion sets conservatively, and its control id counts as processed. The restored counters are the maximum of the last checkpoint and the debit-derived counts, so a crash between a dispatch and its checkpoint cannot lower a counter. The wall deadline is `story_started_at + ceiling` from the first `story_bound`, and a resume never moves it. An exhausted budget ends `FAILED` with `budget_exhausted` and the name of the budget. An interrupted nonterminal story resumes with its recorded budgets; nothing in the first slice resets them.

### D11. The GitHub write surface

The controller and the services it dispatches write to GitHub only as follows:
- only #1507 may apply the existing `wip` label once at design PR creation, subject to separate operator approval and tests. Without that authority block before publication;
- delivery's draft PR, push and ready mark, as #1503 defines them.

It never creates, edits or removes a label, never applies `merge:auto`, never comments on, assigns, edits or closes an issue, and never approves a PR. A missing label ends the effect `BLOCKED` `label_missing` rather than creating it. The lifecycle opens no issue: `acceptance-red` is reserved for the #1499 acceptance alert and is never applied for a failed or blocked story, and alerting for stories is deferred. Such a story is reported by its exit status and its ledger. The merged design declares the risk; the controller records the declared value in the ledger at `design_approved` and never derives or changes it. A missing or unparseable declaration is recorded as `risk_undeclared`, which blocks any later authorization, not progress to READY.

### D12. Design drift

Between approval and build, the controller compares the live merged design against the digests in the `design_approved` entry, as #1507 classifies. A task-wording change (a changed `tasks_fingerprint`) or a design or spec change is `design_changed`: `BLOCKED` until the operator merges a new design PR. A checkbox-only or evidence-text-only change is allowed. The controller compares; it does not edit the design.

### D13. No new merge authority; an external merge is validated and continues to closeout

The lifecycle contains no merge call and creates no merge authority. `READY` has no outbound transition to a merge effect and the reserved `MERGE` state has no inbound transition. A single port, `MergeAuthority.authorize(binding, head, risk) -> Denied(reason)`, exists and its only implementation returns `Denied('merge_authority_disabled')`. #1436 replaces that implementation after the ADR-052 amendment is approved and its own guards are built. A static check over the lifecycle module and its tests fails if any argument list it can produce contains `merge`.

That does not stop a story whose pull request someone else merged. `WAIT_MERGE` observes the PR read-only and accepts a merge, by the operator or by the future #1436 component, only after it validates it against the ledger:
- the PR is `MERGED`, in the resolved repository, into the recorded base branch;
- the head the merge consumed equals the recorded `H` (a merge of any other head ends `BLOCKED` `merged_head_mismatch` and does not reach closeout);
- the merge commit SHA is read, recorded in a `merge_observed` entry with `H`, the PR number and the merge time, and exists on the base branch.

A validated `merge_observed` moves the story to `CLOSEOUT`, which runs the existing closeout cycle (`verdict/closeout`) and needs its own installed-main evidence before `DONE`. An unmerged, closed-unmerged or unvalidated PR does not advance the story, and a closed-unmerged PR is `BLOCKED` `pr_closed_unmerged`.

When #1436 does arrive, a run qualifies for automatic merge only if its binding is `bound`. A run recorded `binding: manual_unbound` in its delivery record, a run with no lifecycle binding, a binding whose chain fails verification, or one whose sealing entry is missing never qualifies. This is stated as an invariant now so #1436 cannot weaken it.

### D14. Offline crash-replay plan

The proof is a small harness over the existing scripted workers. It needs no network, no model, no paid route and no real GitHub.

Components (all existing): `ScriptedExecutor` (`executors.py`, deterministic executor over a callable) and the `_ScriptedExec` pattern with `die_on` in `tests/test_orch_resume.py`; `FakeRunner` and `_make_run` in `tests/test_deliver_service.py` as the fake `git` and `gh` runner; the `tests/conftest.py` per-test `HOME`/`VERDICT_HOME`; `tests/helpers/closeout_fixture.py` for the closeout stage. New: one fault-injection wrapper that raises or kills at a named point, and a fake intake store implementing `verify_intake`.

Crash points, per effect class: (a) before the intent is appended, (b) after the intent and before the effect, (c) after the effect and before the outcome, (d) after the outcome. Five effect classes by four points is 20 cases, parametrized, in-process by an injected exception that unwinds as a crash. In addition, three cases use a real subprocess killed with `SIGKILL` (after intent; mid-effect; while holding the lease), so the `flock`, the lease and `cleanup_workers` are exercised for real.

Each case: run the story to the crash; assert the ledger verifies; start a new invocation; run to a wait or terminal; then apply the appropriate oracle. For an ambiguous PR create (including a crash just after intent without a verified, flushed terminal `not_dispatched` outcome), assert `BLOCKED effect_unconfirmed` until positive reconciliation, zero create retries and no repeated completed nodes. Never force progress to match the reference. For recoverable cases compare with an uncrashed reference run, excluding recovery-only bookkeeping:
- the ordered state transitions are equal;
- each mutating fake-`gh` or `git` call (create PR, push, ready mark) occurred at most once across both invocations;
- the scripted worker was invoked for each DAG node exactly as often as in the reference, so completed nodes are not repeated;
- no argument list contained `merge`, and no label call other than `wip` on the design PR and no issue opened.

Production wiring: a fresh story with no design reaches SPECIFY from RESEARCH with only the base recorded; a test builds the production `Ports` with fakes only at the external boundary (the `gh` and `git` runner, the executor, and the intake store), asserts that no port is the `NotInstalled` sentinel, and runs one story to `DONE` through RESEARCH, EXECUTE, an external merge and closeout, with accepted closeout evidence. Further cases (each a named test): delayed completion, where the fake `gh` completes a first create after the restart's absence read and exactly one PR results, per retry-safe class; an intervening closure, where the first PR is closed (and separately merged) before the delayed request completes and the story adopts the closed PR or blocks `effect_unconfirmed` and creates no second PR; a searchable marker that finds nothing, which blocks and never recreates; an old `pr-create.intent` token file with no PR, which blocks; pre-dispatch debits, with a crash after the debit and before the dispatch and a crash after the dispatch and before the checkpoint, asserting no extra attempt and no counter below its debit count; `lock_lost` when the lock file is replaced, and a `SIGSTOP`ed holder against a contender (`story_busy`, then the holder resumes unharmed) kept separate from `SIGKILL` of a holder (takeover); readiness evidence with a substituted receipt, a reviewer family that also repaired, and a head that moves while the review runs; same-content newer acceptance, an incomplete replacement during live reads, revoked permission, a reopened dependency and an intake lock timeout, each authorizing nothing; two concurrent invocations (one `story_busy`); a writer fenced out by a restored older ledger; binding crashes after the directory, after the temp write and after the link (D3); intake replaced by a refusal after acceptance (blocks); a manual-unbound run denied at the merge port; a PR readied by hand after failed checks (not adopted); a head moved off the repair chain; a lookalike repair commit; tampered ledger (first bad `seq` named); ledger folded twice and folded from a copy (same state); a higher schema version (refused, nothing written).

Post-merge live checks (tasks 9.x) run on installed main with an operator-named sandbox story and the unchanged scripted or free-tier route policy: interrupt a real controller with `SIGKILL` at a named point, resume, and confirm no repeated completed work and exactly one draft PR; run two simultaneous invocations; confirm `bound` delivery and `run_binding_missing` after removing the binding (paired with #1503's check); confirm no merge call appeared; and have someone other than the author re-run the restart proof and record the raw output (AGENTS.md Definition of done, item 7).

### D15. Entry points and failure semantics

`verdict story run N` is the lifecycle entry: it resolves the repository from an explicit root, calls `verify_intake`, binds, and advances until a wait, a terminal state or a block, starting a new story or resuming the one for the accepted digest. It is one action in `verdict/actions/registry.py`. `verdict build-issue N` (#1502) stays intake-only: it writes the intake decision log and never a binding, ledger or run. `verdict deliver` keeps its own entry and its binding check.

A `FAILED` story is terminal for its digest. The first slice has no same-digest reset, so a failed story is restarted only by an issue edit that yields a new digest, which is a new story. An interrupted nonterminal story (a crash, a kill, a takeover) always resumes from its ledger with its recorded budgets: stage attempts, effect retries, wall deadline and supervisor restarts are never reset by a resume.

### Code structure

```python
class StoryState(str, Enum): ...            # D5
class StoryEvent(str, Enum): ...
@dataclass(frozen=True)
class Transition: source: StoryState; event: StoryEvent; target: StoryState; guard: Guard
TRANSITIONS: Mapping[tuple[StoryState, StoryEvent], Transition]   # single table

@dataclass(frozen=True)
class RunBinding: run_id: str; repository: str; issue_number: int
                  content_digest: str; integration_receipt_digest: str
class RunBindingPort(Protocol):              # D3: root and home fixed at construction
    def read_run_binding(self, run_id: str) -> RunBinding | None: ...
def open_binding_port(root: Path, *, home: Path) -> RunBindingPort: ...

class StageLedger:                           # D4: append(kind, fields, *, fence), fold(), verify()
class StoryLease:                            # D6: acquire() -> fence, takeover(), release()
class EffectGate:                            # D7: intent(), outcome(), reconcile()
class MergeAuthority(Protocol):              # D13: authorize(...) -> Denied
def advance(repository: Path, issue: int, *, ports: Ports, clock, runner) -> StoryResult: ...
```

`Ports` holds the stage ports of D8 so tests substitute fakes and production wires the real services.

## Risks / Trade-offs

- **A heavier surface than a bare status file.** A ledger, binding and lease are more moving parts. They are what the five criteria and the Astra findings ask for, and each reuses a primitive that already exists (chain ledger, fixed leases, `EventLog` fsync discipline).
- **Single-host assumption.** `flock` and pid identity do not cover two machines. Recorded as a non-goal; the fence limits the damage of a lost lock.
- **Same-UID tamper.** Detectable by the chain, not preventable. Matches the existing controller trust model.
- **Run id equals story id.** One run per digest keeps the binding simple and resume exact, but a fully failed run cannot be re-run under the same digest in the first slice. A failed story is terminal (`FAILED`); the operator changes the issue (new digest). The first slice has no same-digest reset (resolved decision 2).
- **Reconciliation can only block.** Where GitHub cannot prove absence, the story stops and waits for a person instead of guessing. That costs interventions in rare ambiguous cases and avoids duplicate effects, which is the stated priority of #1434.
- **Drafts may still change.** This design binds to local heads. The "Contract alignment" list is the cost of that; if a draft changes a named field, this change updates in the same slice.
- **Test stubs versus production.** A not-installed stage blocks in production but is stubbed in tests; a test must prove the production path blocks (task 5.2).

## Security / Trust Implications

- Issue text is untrusted data (ADR-052 decision 5). The controller handles only digests and typed codes from intake; it never places `sections` into a command, path, branch name or environment. All effect argument lists are lists of strings.
- The binding and ledger are the trust root for "this run is this story". They sit in a per-repository home outside every checkout, with restrictive modes, written only by the controller under the lock and fence. Workers have no path to them. The verifier checks the chain and the digests; any failure is `ledger_corrupt` or `binding_conflict`, never silently repaired.
- No credential, token or secret is written to the ledger; outputs go through `redact_text` as the delivery module does.
- GitHub writes are limited to D11. No label is created or edited. No merge, approval, comment, assignment or close.
- A `manual_unbound` run is never auto-merge eligible (D13), and delivery never selects manual mode itself.
- Fork and sibling repositories that share history cannot satisfy a binding, because the repository identity in the binding must equal the resolver's identity for the explicit root.

## Routing / Context / Memory Implications

- No routing change. The lifecycle selects no model or provider and adds no hardcoded model or provider scope. It spends no paid quota of its own: it calls services that already route through OmniRoute, under their existing budgets.
- Context: stages receive digests and typed results, not the ledger. The ledger is not injected into worker prompts. Issue sections reach a model only inside #1507's drafting, which already treats them as untrusted data.
- Memory: Hindsight and other advisory stores are not workflow state and are not read by transitions.
- The measurable claim (POSITIVE, subject to measurement) is fewer manual interventions and fewer repeated or wasted attempts after interruption. The measure is the count of repeated completed stages after a restart (target zero) and operator interventions per story, taken from the ledger.

## Migration / Rollback

Additive. New state appears only after the new action runs. Existing runs, receipts, delivery records, `verdict orchestrate`, `verdict deliver` and closeout behave as before. Delivery's `--manual-unbound` route is unchanged by this change. Rollback is to stop invoking the action and revert the change; the stored bindings and ledgers are inert and may be deleted. Because intake and delivery only read through ports, removing the lifecycle makes autonomous delivery end `run_binding_missing` (fail closed) and leaves the manual route.

Order of build: shared origin resolver (delivery) first and independent of the binding; then the ledger, machine and binding; then lease and effect gate; then the stage ports; then the replay harness. The lifecycle build starts only after #1502, #1507, #1503 and #1500 have approved designs, as the epic orders.

### Contract alignment (what the drafts must keep or change)

- #1502 (local `faa90907`): keep `verify_intake` for the first read and `recheck_eligibility(expected, authorize)` (D12) for every gate; the recheck must return the decision `(seq, sha256)` and run `authorize` under the intake lock with no network call. If #1502 renames either, this design follows.
- #1507: return `DesignApproval` with `design_digest`, `tasks_fingerprint`, `spec_revision_digest` and the declared risk; write no stage; keep `wip` as the one label, once, on its own new PR.
- #1503: keep `read_run_binding(run id)` as the call-site shape; the composition root constructs the port with the explicit root and home, so the verifier compares normalized identities; `delivery-pending.json` stays identity only; record `binding` in `delivery.json`; keep `--manual-unbound` out of launchers.
- #1500 / #1272 (local `7b765ce3`): the recorded `ci_repair.json` lineage already saves `intended` before the push and keeps pipeline-autofix adoption disabled; keep both, expose the `intended` record digest and the new head to the lifecycle, and exclude all fixer families from review.
- #1501: Amendment 1 grants no label writes. Keep failed gates out of READY and operator opt-in after design approval.

## ADR Impact

No ADR is amended by this change. #1434 owns the run binding and provides trusted evidence to the proposed merge component (#1501). Neither grants label permissions. ADR-052 decisions 2, 3, 4 and 12 stand: operator merge, draft PR then ready, two repair tries, and the pipeline builds itself. This change implements the lifecycle they presuppose and records, for #1501 and #1436, three constraints on any future merge authority: binding must be `bound`, evidence must be on the exact head, and the lifecycle's merge port is the single point to enable. If the operator wants the lifecycle's single-writer and effect-intent rules recorded as a standing invariant, that is a short ADR after the build proves them; it is not required to approve this design.

Resolved decisions (Main, 2026-12-12):
1. Entry point: `verdict story run N` starts or resumes; `verdict build-issue N` remains intake-only (D15).
2. No same-digest reset of a `FAILED` story in the first slice. An interrupted nonterminal story resumes and its budgets are never reset (D5, D10, D15).
3. Alerting is deferred and the lifecycle opens no issue. `acceptance-red` is reserved for the #1499 acceptance alert, not failed or blocked stories (D11).
