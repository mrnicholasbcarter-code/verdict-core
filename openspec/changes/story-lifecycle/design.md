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
| #1502 intake | `f1dbc2fd` | `acf38d6f` | Append-only decision log `<seq>/started.json` then `decision.json` and `decision.sha256`. The only consumer API is `verify_intake(repository, issue, home)`. It returns the newest entry only if it verifies and is `accepted`; otherwise `no_intake`, `intake_in_progress`, `intake_not_accepted`, `intake_digest_mismatch` or `intake_malformed`, and never an older acceptance. Intake holds no run id, stage or risk. No direct `intake.json` |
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

Controller decisions that bind this design (delegated, 2026-12-12): #1434 owns the durable `(repository, issue, content_digest)` to run binding, stages, reconciliation and closeout. Verdict home is per repository, never the working directory. The shared origin resolver is owned by delivery and is independent of the binding. Of the amendment's label allow-list (`wip` on a design PR Verdict opened itself, `acceptance-red` on an alert issue Verdict opened itself), this lifecycle uses only `wip`; labels are never created or edited and `merge:auto` is never applied. The merged design declares risk. READY needs green checks and an independent review on the exact head. A repair records intent before it pushes and is accepted only through a verified recorded chain. #1434 owns trusted persistence and writer authority of the binding. A `manual_unbound` run never qualifies for automatic merge.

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
  bindings/<issue>/<content_digest>/binding.json     # D3, exclusive create, never rewritten
  bindings/<issue>/<content_digest>/binding.sha256
  stories/<story_id>/ledger.jsonl                     # D4, append-only hash chain
  stories/<story_id>/outputs/<seq>-<kind>.txt         # cited bytes, written before the citing entry
  stories/<story_id>/lock                             # D6, flock target
```

`story_id` is `story-<issue>-<digest12>`: the first 12 hex characters of `content_digest`. It is also the run id, so the same key always names the same run.

### D2. Intake is consumed through one function

The controller never reads intake files. At the INTAKE stage, and again immediately before each model-calling stage and each external effect, it calls `verify_intake(repository, issue, home)` where `home` is the same per-repository home. Only an `accepted` result with a `content_digest` that matches the story's binding passes. The results map as follows:

| `verify_intake` returns | Controller result |
|---|---|
| accepted, digest equals the bound digest | proceed |
| accepted, digest differs | `BLOCKED` `intake_superseded` (the story is for older content; a new digest is a new story) |
| `intake_in_progress`, `intake_not_accepted`, `intake_digest_mismatch`, `intake_malformed`, `no_intake` | `BLOCKED` with that code as `intake_not_verified` detail; never the older acceptance |

Because intake's newest-entry rule already blocks stale acceptance after a failed or interrupted replacement, a new `build-issue` run in progress blocks the story at its next check with no extra mechanism. Intake stays ignorant of runs, stages and risk. The controller keeps the one thing intake cannot: which run the accepted digest belongs to.

### D3. The binding: immutable, recorded first, sealed later

A binding has an immutable core and a sealing entry:

- **Core** (`binding.json`): `schema_version`, `story_id`, `run_id` (equal to `story_id`), `repository` (normalized), `issue_number`, `content_digest`, `intake_seq`, `intake_decision_sha256`, `created_at`, `writer` (the lease owner and fence of D6). It is written atomically (temp file, fsync, rename), then `binding.sha256` over the exact bytes, then both are read back and verified. The directory `bindings/<issue>/<content_digest>/` is created with an exclusive `mkdir`: the first creator wins and a second invocation resumes the same story. A core is never rewritten, replaced or deleted.
- **Sealing**: when the run completes verification, a `run_sealed` ledger entry records `integration_commit`, `receipt_digest` and `events_digest`.

**The port.** Bindings are read only through one port, constructed once by the composition root with the trusted explicit repository root (resolved by the shared resolver, D1) and the per-repository Verdict home, and called with the run id alone: `RunBindingPort.read_run_binding(run_id) -> RunBinding | None`. A caller cannot pass a root, home or path per call, so a run id from another repository cannot be read through a port built for this one. It returns a `RunBinding` only if the core verifies, its repository equals the resolver's identity for the construction root, and a `run_sealed` entry exists with a verified chain. It returns `None` before sealing, for an unreadable or malformed store, and for any chain failure. Delivery then ends `run_binding_missing` (#1503, whose call site `read_run_binding(run id)` is unchanged); a differing repository, issue, digest or receipt ends `run_repository_mismatch`. It does not downgrade, and it cannot write.

**Order of the first invocation:**
1. Resolve the repository (D1). 2. `verify_intake` (D2). 3. Take the story lock (D6). 4. Create the binding core. 5. Append `story_bound`. 6. Only then append the intent to start the run and start it with `run_id = story_id`.

**Crash recovery for the binding.** Intake accepted but no binding: the next invocation redoes step 4. A core with no `story_bound` entry: the next invocation verifies the core and appends the entry. Bound but no run directory: the intent to start the run has no outcome and the run directory is absent, so the reconciliation of D7 finds the effect absent and starts it. Run directory present with no receipt: resume through the existing `--resume`. A core that disagrees with the repository, issue or digest it is filed under, or that fails its digest: `BLOCKED` `binding_conflict` with nothing started.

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

An invocation takes a non-blocking exclusive `flock` on `stories/<story_id>/lock` and holds it for the whole invocation. If it is held, the invocation ends `story_busy` having written nothing. On acquire it appends a `lease` entry with `owner` (pid and start identity from `process_identity`), `acquired_at`, a bounded `expires_at`, and `fence = previous fence + 1`. The fence is a monotonic integer stored in the ledger.

Rules:
- Every append and every `intent` carries the writer's fence. Before an append or an effect, under the lock, the writer re-reads the ledger tail; if the tail fence is greater than its own, it stops with `fenced_out` and writes nothing.
- A lease bounds waiting; it does not prove progress, which matches `controller_operations.py` ("Leases describe bounded waits, not progress").
- Takeover: the lock is free but the last `lease` entry has no release. The new writer enters `RECOVERING`, appends a takeover lease with `fence+1`, revokes the previous generation's workers through the existing `cleanup_workers` (kill containment, verify `populated=0`) before any replacement dispatch, and then reconciles (D7).
- Scope: one host. The `flock` is the primary exclusion; the fence is the second line for a lock that is lost or a pid that is reused. Multi-host is out of scope.

### D7. Intent before every effect, reconciliation before every retry

The controller does not perform GitHub or git effects itself. It calls the owning service and wraps the call:

1. **Intent.** Append and fsync an `intent` entry: a deterministic `effect_id = sha256(story_id, stage, effect_kind, target, ordinal)`, the effect kind, and the exact identity the effect will produce or touch: repository, issue, branch, base, expected head SHA, PR number if known, the correlation marker, and the fence.
2. **Effect.** Call the service (design PR, delivery, ready mark, repair push). The services keep their own finer-grained intent files (`pr-create.intent` from #1460, `delivery-pending.json` and the ready evidence from #1503, the repair intent from #1500). The lifecycle intent is the outer envelope and does not replace them.
3. **Outcome.** Append an `outcome` entry with the service's typed result and the receipt links.

A restart that finds an `intent` with no `outcome` enters `RECOVERING` and, before any retry, reads the exact identity read-only: repository, issue, branch, PR (by marker and expected branches), head SHA, and, where relevant, merge state. The result is one of:

| Reconciliation result | Next |
|---|---|
| effect present and matches the intent exactly | append `outcome` as adopted; continue; no second effect |
| effect proven absent by a definitive read, and the service's own intent allows retry | retry once under the same `effect_id`, within the budget of D10 |
| anything else: a read failed, the lookup is ambiguous, two candidates match, a candidate carries a different head or marker | `BLOCKED` `effect_unconfirmed`; nothing is repeated |

This is the rule #1460 already applies to PR creation, generalized: ambiguity is never resolved by repeating the effect. It also means a lookalike (same subject, same author, a different head or marker) is never adopted. Effects that cannot be looked up exactly are not offered as retryable at all.

Effect classes in this change: `design_pr`, `run_start`, `deliver_publish`, `ready_mark`, `repair_push`. Only `design_pr` creates a GitHub object that delivery does not create. No alert issue is an effect class (D11).

### D8. Dispatch: existing services only

| Stage | Dispatches to | Notes |
|---|---|---|
| INTAKE | `verify_intake` (#1502) | read only |
| RESEARCH | no service is installed today | in production a stage with no installed service ends `BLOCKED` `stage_not_installed`; it is never skipped silently. Stubs exist only in tests (#1434 dependency note) |
| SPECIFY, WAIT_APPROVAL | spec drafting (#1507): `DesignApproval`, design PR | approval is the operator's merge of the design PR and nothing else; edits after approval use #1507's classification (task wording changes versus checkbox-only changes) |
| PLAN, EXECUTE | the existing planner and `run_golden_path` with `run_id = story_id` | one dispatch; the lifecycle never sees nodes, so there is no second DAG |
| VERIFY | receipt verification and the run's outcome (`COMPLETE`) | on success appends `run_sealed` |
| DELIVER, WAIT_CHECKS | `deliver_run` (#1503) | delivery reads the binding through `read_run_binding` |
| CI_REPAIR | the repair loop (#1500, issue #1272) | bounded by its own two attempts; its stop (`EXIT_CI_STOPPED`, exit 5 in #1272) maps to `BLOCKED` `ci_stopped` |
| CLOSEOUT, WAIT_FRESHNESS, WAIT_CONFIRMATION | the existing closeout cycle (`verdict/closeout`) | its statuses (`waiting_install`, `needs_first`, `waiting_checks`, `waiting_window`, `needs_fresh`, `needs_draft`, `awaiting_confirmation`, `needs_person`) map onto these states by a table in the build |

Resume of EXECUTE additionally closes the source-check gap. At each checkpoint the controller records, in a `checkpoint` entry, a digest-linked snapshot of the state `--resume` drops today: per-node failures, `excluded_routes`, `excluded_pools`, escalation counters, salvage flags, processed control message ids, supervisor restart count and total deadline. On resume it supplies that snapshot back to the run. If a field cannot be restored by an existing interface, the build adds the smallest read or write interface to `run.py`; it does not add a parallel store. (Alternative recorded in task 6.3: state in the story why a field is not restored.)

The lifecycle never reuses `ExecutionSession`.

### D9. READY means exact head, recorded

A PR is `READY` for the controller only when the ledger holds, for one exact head SHA `H` (40 hex) and PR number `P`:
- an `evidence` record of required checks green on `H`, read from GitHub and recorded with the check names and conclusions;
- an independent cross-family review passed on `H`, with the reviewer route families recorded and none of them a fixer family from this story's repair chain, and the diff reviewed being exactly the diff of `H` against the base recorded;
- the delivery record (or the pending and ready-evidence records of #1503) naming the same `H`.

Rules:
- **Identity is not readiness.** `delivery-pending.json` and a creation marker establish which PR belongs to the run. They are never evidence of review or CI (Astra, #1503). A PR found ready on GitHub with no recorded evidence, or with failing checks on `H`, is not adopted as READY: the state is `CI_REPAIR` or `BLOCKED` `evidence_missing` or `checks_not_green`, and the controller records the observation without marking or unmarking anything.
- **A head change invalidates.** If the head read from GitHub differs from `H`, the review and the checks no longer apply. The controller re-enters verification for the new head. A new head that is not the next link of the recorded repair chain ends `BLOCKED` `head_moved_unrecorded`.
- **Repair chain.** A repair is one new fast-forward commit on the recorded head. Its intent (the commit it will push and that commit's parent) is recorded before the push (D7). The new head is recorded in the ledger so a crash after the push and before the outcome recovers it. The repair loop (#1272, local `7b765ce3`) owns the lineage in its append-only `ci_repair.json`: records of head, parent, origin (`delivery`, `loop_fix`, `pipeline_autofix`), tree digest, attempt and state (`intended`, `pushed`, `observed`), an `intended` record saved before any network write, `branch_moved` when the PR head is not the recorded parent at push time, and a `ci_repair.lock` writer lock taken under the story lock. The loop updates `delivery.json` by compare-and-swap and the lifecycle only reads it. The lifecycle keeps no second lineage: its intent and outcome (D7) carry the `intended` record's digest and the new head, and it accepts a repair head by verifying that chain link by link from the delivery head. Adoption of a `pipeline_autofix` head stays disabled until the workflow can prove its output SHA (#1272 D9). The branch tip, the author, the subject line and the PR body are never trusted. Provenance is the recorded intent plus the pipeline's own trailer. A lookalike commit with the same subject and author but no recorded intent is refused `repair_chain_unverified`.
- **Review exclusion.** The set of route families that produced the integration commit and every repair is excluded from review of `H`.
- **Merge is not here.** READY is the last progress state before an operator merge (D13). `WAIT_MERGE` observes, read-only, whether the PR has merged; the controller then continues to closeout only when a merge commit identity is recorded and the installed-main closeout conditions hold.

### D10. Waiting states, budgets, resumable invocation

Each waiting state names the awaited condition, the read-only observation, and a bound:

| State | Awaits | Observed by | Bound |
|---|---|---|---|
| `WAIT_APPROVAL` | operator merge of the design PR | `DesignApproval` detection (#1507) | none; reports age |
| `WAIT_CHECKS` | required checks on `H` | GitHub check read | the delivery CI deadline; on expiry `BLOCKED` `checks_timeout` |
| `WAIT_MERGE` | operator merge | PR state read | none; reports age |
| `WAIT_FRESHNESS`, `WAIT_CONFIRMATION` | closeout window and confirmation | closeout status | closeout's own windows |

An invocation does not block on a wait. It advances until it reaches a wait, a terminal state or a block, writes a `wait` or `transition` entry, and exits with a named status: 0 when it progressed or is waiting, 3 when blocked or refused, 4 when failed (the exit codes `verdict deliver` uses and #1502 adopts). A timer (the closeout timer, #1352) or the operator re-invokes it. This change adds no daemon.

Budgets are counted in the ledger so a restart does not reset them (the source check found supervisor restart count and deadline restart per invocation): attempts per stage (drafting rounds and repair attempts as their owning designs fix them, two repair attempts per ADR-052 decision 4), effect retries (one after proven absence), a story-level wall deadline, and supervisor restarts. An exhausted budget ends `FAILED` with `budget_exhausted` and the name of the budget. An interrupted nonterminal story resumes with its recorded budgets; nothing in the first slice resets them. The values are configuration with fixed ceilings and no model or provider appears in them.

### D11. The GitHub write surface

The controller and the services it dispatches write to GitHub only as follows:
- the design PR, created by #1507, carries the label `wip`, applied once at creation, only on that new PR. The label must already exist. This is the one use the controller's decisions allow, and it removes the conflict between #1507's automatic `wip` and the amendment's no-label rule: both are satisfied because the controller applies exactly this label to exactly this object (the amendment's other allowed label, `acceptance-red`, is not used here);
- delivery's draft PR, push and ready mark, as #1503 defines them.

It never creates, edits or removes a label, never applies `merge:auto`, never comments on, assigns, edits or closes an issue, and never approves a PR. A missing label ends the effect `BLOCKED` `label_missing` rather than creating it. The lifecycle opens no issue: `acceptance-red` is reserved for the #1499 acceptance alert and is never applied for a failed or blocked story, and alerting for stories is deferred. Such a story is reported by its exit status and its ledger. The merged design declares the risk; the controller records the declared value in the ledger at `design_approved` and never derives or changes it. A missing or unparseable declaration is recorded as `risk_undeclared`, which blocks any later authorization, not progress to READY.

### D12. Design drift

Between approval and build, the controller compares the live merged design against the digests in the `design_approved` entry, as #1507 classifies. A task-wording change (a changed `tasks_fingerprint`) or a design or spec change is `design_changed`: `BLOCKED` until the operator merges a new design PR. A checkbox-only or evidence-text-only change is allowed. The controller compares; it does not edit the design.

### D13. No merge authority

The lifecycle contains no merge call. `READY` has no outbound transition to a merge effect. The reserved `MERGE` state has no inbound transition. A single port, `MergeAuthority.authorize(binding, head, risk) -> Denied(reason)`, exists and its only implementation returns `Denied('merge_authority_disabled')`. #1436 replaces that implementation after the ADR-052 amendment is approved and its own guards are built; nothing in this change enables it. A static check over the lifecycle module and its tests fails if any argument list it can produce contains `merge`.

When #1436 does arrive, a run qualifies only if its binding is `bound`. A run recorded `binding: manual_unbound` in its delivery record, a run with no lifecycle binding, a binding whose chain fails verification, or one whose sealing entry is missing never qualifies. This is stated as an invariant now so #1436 cannot weaken it. Operator merge remains the only path until then.

### D14. Offline crash-replay plan

The proof is a small harness over the existing scripted workers. It needs no network, no model, no paid route and no real GitHub.

Components (all existing): `ScriptedExecutor` (`executors.py`, deterministic executor over a callable) and the `_ScriptedExec` pattern with `die_on` in `tests/test_orch_resume.py`; `FakeRunner` and `_make_run` in `tests/test_deliver_service.py` as the fake `git` and `gh` runner; the `tests/conftest.py` per-test `HOME`/`VERDICT_HOME`; `tests/helpers/closeout_fixture.py` for the closeout stage. New: one fault-injection wrapper that raises or kills at a named point, and a fake intake store implementing `verify_intake`.

Crash points, per effect class: (a) before the intent is appended, (b) after the intent and before the effect, (c) after the effect and before the outcome, (d) after the outcome. Five effect classes by four points is 20 cases, parametrized, in-process by an injected exception that unwinds as a crash. In addition, three cases use a real subprocess killed with `SIGKILL` (after intent; mid-effect; while holding the lease), so the `flock`, the lease and `cleanup_workers` are exercised for real.

Each case: run the story to the crash; assert the ledger verifies; start a new invocation; run to a wait or terminal; then compare with an uncrashed reference run:
- the ordered state transitions are equal;
- each mutating fake-`gh` or `git` call (create PR, push, ready mark) occurred at most once across both invocations;
- the scripted worker was invoked for each DAG node exactly as often as in the reference, so completed nodes are not repeated;
- no argument list contained `merge`, and no label call other than `wip` on the design PR and no issue opened.

Further cases: every `(state, event)` pair outside the table; two concurrent invocations (one `story_busy`); a paused writer fenced out after takeover; binding crashes at each step of D3; intake replaced by a refusal after acceptance (blocks); intake replacement interrupted at claim (blocks); a manual-unbound run denied at the merge port; a PR readied by hand after failed checks (not adopted); a head moved off the repair chain; a lookalike repair commit; tampered ledger (first bad `seq` named); ledger folded twice and folded from a copy (same state); a higher schema version (refused, nothing written).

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

- #1502: keep `verify_intake` as the only consumer path and the newest-entry rule. No change needed to this design if `content_digest` stays in the verified result.
- #1507: return `DesignApproval` with `design_digest`, `tasks_fingerprint`, `spec_revision_digest` and the declared risk; write no stage; keep `wip` as the one label, once, on its own new PR.
- #1503: keep `read_run_binding(run id)` as the call-site shape; the composition root constructs the port with the explicit root and home, so the verifier compares normalized identities; `delivery-pending.json` stays identity only; record `binding` in `delivery.json`; keep `--manual-unbound` out of launchers.
- #1500 / #1272 (local `7b765ce3`): the recorded `ci_repair.json` lineage already saves `intended` before the push and keeps pipeline-autofix adoption disabled; keep both, expose the `intended` record digest and the new head to the lifecycle, and exclude all fixer families from review.
- #1501 (local `c46f1f28`): it already carries the label allow-list and assigns the binding to #1434; keep failed gates out of READY and the operator opt-in after design approval, and keep `acceptance-red` for #1499 only.

## ADR Impact

No ADR is amended by this change. Amendment 1 (#1501, local `c46f1f28`) assigns #1434 the durable binding from (repository, issue, content digest) to a run, the run's stages, reconciliation and closeout after a merge, and has the merge component read that binding. Its label allow-list names `wip` and `acceptance-red`; this lifecycle uses only `wip` and opens no issue. ADR-052 decisions 2, 3, 4 and 12 stand: operator merge, draft PR then ready, two repair tries, and the pipeline builds itself. This change implements the lifecycle they presuppose and records, for #1501 and #1436, three constraints on any future merge authority: binding must be `bound`, evidence must be on the exact head, and the lifecycle's merge port is the single point to enable. If the operator wants the lifecycle's single-writer and effect-intent rules recorded as a standing invariant, that is a short ADR after the build proves them; it is not required to approve this design.

Resolved decisions (Main, 2026-12-12):
1. Entry point: `verdict story run N` starts or resumes; `verdict build-issue N` remains intake-only (D15).
2. No same-digest reset of a `FAILED` story in the first slice. An interrupted nonterminal story resumes and its budgets are never reset (D5, D10, D15).
3. Alerting is deferred and the lifecycle opens no issue. `acceptance-red` is reserved for the #1499 acceptance alert, not failed or blocked stories (D11).
