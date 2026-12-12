# Tasks — durable story lifecycle (#1434, #1432)

Build starts only after the operator approves this design (slow lane) and after #1502, #1507, #1503 and #1500 have approved designs. The build is one controller (Main) with fresh reviewers; no task may add merge authority, which belongs to #1436. Groups 1 to 8 are build tasks and each has a Verify line. Group 9 holds live checks that run only on installed main after the build PR merges.

## 1. Repository identity and trusted home

- [ ] 1.1 Consume the shared origin resolver that delivery (#1503) owns and ships first; the lifecycle does not reimplement it and the resolver does not import the binding. Verify: a test that imports the resolver with the lifecycle package absent, and one that fails if the lifecycle defines its own `remote get-url` call.
- [ ] 1.2 State path builder under `<verdict_home()>/repos/<key>/lifecycle/` with `0700` directories and `0600` files, refusing an absolute path, `..` and any resolved path outside the home. Verify: tests run from a foreign working directory asserting nothing is written under the cwd or a checkout, and path-escape tests.
- [ ] 1.3 `repository_unresolved` before any write. Verify: tests for no origin, another host and a hostile name.

## 2. Stage ledger

- [ ] 2.1 Decide by measurement whether to parametrize `verdict/closeout/ledger.py` or extract its chain helper; closeout behaviour and tests stay unchanged. Verify: the existing closeout ledger tests pass unmodified, and a test that the new ledger uses the same chain rule.
- [ ] 2.2 `StageLedger` append, fold and verify with `schema_version`, `seq`, `prev`, fence and digest; output files written and flushed before the citing entry. Verify: tests for fold determinism, copy fold, edited entry, removed entry naming the first bad `seq`, and a higher major version refused with nothing written.
- [ ] 2.3 Lifecycle appends leave `events.jsonl` and the receipt digest unchanged. Verify: a test hashing both before and after appends.

## 3. Binding and writer authority

- [ ] 3.1 Binding as one self-verifying `binding.json` built as `.tmp-*`, flushed, published with `os.link`, directory flushed, read back; unbound means no published file; temporary files swept under the lock; never rewritten. Verify: tests for the first publish, a second publisher losing, read-back mismatch, attempted rewrite, and crash injection after the directory, after the temp write and after the link.
- [ ] 3.2 Consume intake through `verify_intake` once and then `recheck_eligibility(expected, authorize)` (#1502 D12, local `faa90907`) at every gate (before the binding, before every model-calling dispatch, effect and debit, and before delivery), with `authorize` local-only under the intake lock; map every other result to `BLOCKED` with its code. Verify: fake-intake tests for a same-content newer acceptance, an incomplete replacement between the live reads and the recheck, a revoked permission, a reopened dependency and an intake lock timeout, each asserting `authorize` did not run; and a grep-based test that no lifecycle module opens an intake file.
- [ ] 3.3 `read_run_binding` port constructed with the explicit root and per-repository home and called with the run id alone, returning a binding only for a verified core, matching normalized repository, issue and digest, and a sealed run with a verified chain. Verify: tests for match, unsealed, missing, malformed, sibling repository and chain failure, that it performs no write, that its call signature takes the run id only, and that a run id from another repository's home reads nothing.
- [ ] 3.4 `run_sealed` entry with integration commit, receipt digest and events digest at the end of verification. Verify: a test that sealing follows a `COMPLETE` run and never precedes it.
- [ ] 3.5 Crash recovery for the first invocation: after acceptance, after the directory, after the temp file, after the link, after `story_bound`, and after the run start intent. Verify: a parametrized crash test per point ending with one binding and one run, and a case where the recheck fails after the link and no run starts.
- [ ] 3.6 A `manual_unbound` delivery record, a missing binding or a failed chain never qualifies at the merge port. Verify: a test through the port for each.

## 4. Typed machine

- [ ] 4.1 `StoryState`, `StoryEvent` and the single transition table with guards over verified evidence only. Verify: a test iterating every pair that accepts exactly the listed pairs, refuses all others with `invalid_transition` and leaves the ledger unchanged.
- [ ] 4.2 Terminal and blocked rules: `DONE` only through a closeout pass with an evidence file accepted by `scripts/check_dod.py`; `BLOCKED` carries a typed reason and is left only by the clearing event. Verify: tests for each terminal entry and for a model-text claim producing no transition.
- [ ] 4.3 `stage_not_installed` only for a state whose port is the `NotInstalled` sentinel. Verify: a test that the sentinel blocks, and a production-wiring test that no port on the path to `DONE` is the sentinel.
- [ ] 4.4 Closeout status to lifecycle state mapping table. Verify: a test covering every closeout status in `verdict/closeout/status.py`.
- [ ] 4.6 `ResearchBasis`: deterministic `research_basis` entry from git reads of the base and source revisions through the injected runner, passed to the runtime that builds per-node packs with `create_research_pack` and `reuse_research_pack`; no model call, no gate bypass; `research_basis_unreadable` on failure. Verify: a test with a model executor that fails the test if called, a test that the recorded revisions equal what the runtime passes to `create_research_pack`, and an unreadable-repository case.
- [ ] 4.7 `WAIT_MERGE` accepts an external merge only after validating state `MERGED`, repository, base branch, consumed head equal to `H` and the merge commit on the base branch, records `merge_observed`, and moves to `CLOSEOUT`; `merged_head_mismatch` and `pr_closed_unmerged` block. Verify: tests for a merge of the recorded head reaching closeout, a merge of another head, a closed PR, and that no command contains `merge`.
- [ ] 4.5 `verdict story run N` starts or resumes through `advance`, registered in `verdict/actions/registry.py`; `verdict build-issue N` stays intake-only and writes no binding, ledger or run. Verify: a parser test, a resume-not-restart test, and a test that `build-issue` leaves no lifecycle state.

## 5. Lease and fencing

- [ ] 5.1 Non-blocking story lock as the only displacement, `lease` entry with owner identity, informational expiry and fence plus one, `holder_stale` reporting. Verify: a concurrent-invocation test ending `story_busy`, and a `SIGSTOP`ed holder past its expiry that a contender cannot displace and that proceeds after `SIGCONT`.
- [ ] 5.2 Fence check and lock-file identity check under the lock before every append and effect; `fenced_out` and `lock_lost` write nothing. Verify: tests with a restored older ledger and with a replaced lock file, each asserting no append and no effect.
- [ ] 5.3 Takeover after holder death enters `RECOVERING`, revokes workers through `cleanup_workers` and verifies `populated=0` before any dispatch. Verify: a `SIGKILL` test with live scripted workers asserting none remain before the replacement dispatch, kept separate from the `SIGSTOP` case.

## 6. Effect intent and reconciliation

- [ ] 6.1 `EffectGate` intent, outcome and read-only reconcile with a deterministic effect id embedded in the effect and the exact identity fields, plus a per-class retry-safety declaration (server-unique, content-addressed, state-set, local-proven-by-death, or none). Verify: tests for adopt, retry after absence only for a declared class, a class with none ending `effect_unconfirmed`, `effect_unconfirmed` on read failure, multiple candidates and a differing head or marker, and a delayed completion where the fake `gh` completes a first create after the restart's absence read and exactly one object results.
- [ ] 6.2 Wrap `design_pr`, `run_start`, `deliver_publish`, `ready_mark`, and `repair_push` around their owning services, keeping their finer intent files (`pr-create.intent`, delivery pending and ready evidence, repair intent). Verify: a test per class that the service's own record and the lifecycle intent agree on identity.
- [ ] 6.3 Mandatory checkpoint restoration of per-node failures, excluded routes and pools, escalation counters, salvage flags, processed control ids, supervisor restart count and deadline, through the smallest interface added to `run.py`; unrestorable means `checkpoint_unrestorable`. Verify: a resume test per field against an uninterrupted reference, and a test that an unrestorable field fails closed.
- [ ] 6.4 Durable pre-dispatch `debit` entries (budget, amount, ordinal, dispatch or effect id, route, pool, control id, fence) appended and flushed after the intake gate and before dispatch; remaining budget is the ceiling minus the fold; no refund; restored counters are the maximum of the checkpoint and the debit-derived counts; exhaustion ends `FAILED` naming the budget. Verify: tests for a crash after the debit and before the dispatch, a crash after the dispatch and before the checkpoint, repair attempts, effect retries, the wall deadline and supervisor restarts across a restart, none refunded.
- [ ] 6.5 A `FAILED` story is terminal for its digest and `story run` changes nothing for it; an interrupted nonterminal story resumes with its recorded budgets. Verify: tests for the failed digest, a new digest starting a new story, and a resume that keeps every budget.

## 7. Readiness, repair chain, labels and drift

- [ ] 7.1 `READY` only from one `ready_evidence` record whose links the guard recomputes: the sealed receipt and events digest equal to the `run_sealed` pair and delivery record, the repair lineage walked from the delivery head to `H`, green checks on `H`, and a review with equal start and end head, a recomputed diff digest and reviewer families disjoint from producer and fixer families; a head change returns to verification. Verify: tests for a pending record alone, a hand-readied PR after failed checks, receipt substitution (`receipt_mismatch`), a reviewer family that also repaired, a head that moves during review, a moved head and a missing review.
- [ ] 7.2 Repair chain acceptance by the repair loop's append-only `ci_repair.json` head lineage (#1272: head, parent, origin, tree digest, attempt, state), an `intended` record saved before the push and verified link by link from the delivery head, with a pipeline-autofix head not adopted until its output SHA is provable, never by author, subject, tip or body. Verify: tests for a lookalike commit, an interrupted push recovered from the recorded head, and a head off the chain.
- [ ] 7.3 Fixed GitHub write surface: only `wip` on the new design PR, no issue opened and `acceptance-red` never applied (reserved for #1499); missing label ends `label_missing`; never create or edit a label; never `merge:auto`. Verify: a fake-runner test recording every argument list and asserting the allowed set, and a missing-label case.
- [ ] 7.4 Record the merged design's declared risk and `risk_undeclared`. Verify: tests for declared, absent and unparseable.
- [ ] 7.5 Design drift: changed task wording, design digest or spec digest ends `design_changed`; checkbox-only edits do not. Verify: tests for each.
- [ ] 7.6 Merge port with one implementation denying `merge_authority_disabled`, and a static check that no command the lifecycle can build contains `merge`. Verify: the port test and the static check, which fails when a merge argument is injected.

## 8. Offline crash-replay harness

- [ ] 8.1 Fault-injection wrapper and fake `verify_intake`, built on `ScriptedExecutor`, the `_ScriptedExec` `die_on` pattern in `tests/test_orch_resume.py`, `FakeRunner` and `_make_run` in `tests/test_deliver_service.py`, and `tests/helpers/closeout_fixture.py`. Verify: the harness runs with network access disabled and no model, provider or paid route.
- [ ] 8.2 The 20-case matrix: five effect classes (`design_pr`, `run_start`, `deliver_publish`, `ready_mark`, `repair_push`) by four crash points, each compared with an uncrashed reference on ordered transitions, mutating-call counts (each at most once) and scripted worker invocations (completed nodes not repeated). Verify: `tests/test_story_lifecycle_replay.py` with one parametrized case per pair.
- [ ] 8.2a Production-wiring test: production `Ports` with fakes only at the `gh`, `git`, executor and intake-store boundary, asserting no sentinel port and one story reaching `DONE` through research, execution, an external merge and closeout evidence. Verify: `tests/test_story_lifecycle_replay.py::test_production_wiring_reaches_done`.
- [ ] 8.3 Three real-process SIGKILL cases: after intent, mid-effect, while holding the lease. Verify: subprocess tests that a new invocation takes over, revokes workers, reconciles and repeats nothing.
- [ ] 8.4 Remaining cases: binding crashes, concurrent invocations, a writer fenced out by a restored older ledger, a `SIGSTOP`ed holder versus a `SIGKILL`ed holder, intake replaced by a refusal, intake replacement in progress, same-content newer acceptance, manual-unbound at the merge port, hand-readied PR, off-chain head, lookalike repair commit, receipt substitution, reviewer and fixer overlap, head movement during review, tampered ledger, unsupported schema. Verify: one named test each, and every case asserts no `merge` argument and no label call outside `wip` and no issue opened.
- [ ] 8.5 Offline gate: strict validation of the repository validator and the pinned OpenSpec for this change, and `scripts/check_openspec_tasks.py`. Verify: `python -m verdict.openspec_vendor.validate_openspec_change openspec/changes/story-lifecycle`, `openspec validate story-lifecycle --strict`, `python scripts/check_openspec_tasks.py` exit 0.

## 9. Live checks, after the build PR merges and installs

Run on installed main with an operator-named sandbox story, a scripted or free-tier route and no paid quota. Each result is recorded as raw command output in the story's evidence file.

- [ ] 9.1 (post-merge) Verify: start a real story, `SIGKILL` the controller after an intent, resume; the ledger shows no repeated completed stage and exactly one draft PR exists.
- [ ] 9.2 (post-merge) Verify: start two invocations for one story; one proceeds and one ends `story_busy`.
- [ ] 9.3 (post-merge) Verify: with #1503 live, delivery of a bound run records `binding: bound`; remove the binding and confirm `run_binding_missing` with nothing pushed.
- [ ] 9.4 (post-merge) Verify: a hand-readied PR with failing checks is not adopted as `READY`, and no GitHub state changed.
- [ ] 9.5 (post-merge) Verify: through the ledger and the recorded `gh` argument lists, no merge call and no label call other than `wip` occurred and no issue was opened.
- [ ] 9.6 (post-merge) Verify: someone other than the author re-runs the restart proof, and the raw output and a verifying `scripts/check_dod.py <file>` pass are recorded before closeout.
