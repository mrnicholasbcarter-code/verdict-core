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

- [ ] 3.1 Binding core with exclusive directory create, atomic write, checksum and read-back; never rewritten. Verify: tests for the first create, a second creator losing, read-back mismatch and attempted rewrite.
- [ ] 3.2 Consume intake only through `verify_intake(repository, issue, home)`; recheck before every model-calling stage and effect; map every non-accepted result to `BLOCKED` with its code, and a different accepted digest to `intake_superseded`. Verify: a fake `verify_intake` test per return code, a newer incomplete claim blocking an earlier acceptance, and a grep-based test that no lifecycle module opens an intake file.
- [ ] 3.3 `read_run_binding` port constructed with the explicit root and per-repository home and called with the run id alone, returning a binding only for a verified core, matching normalized repository, issue and digest, and a sealed run with a verified chain. Verify: tests for match, unsealed, missing, malformed, sibling repository and chain failure, that it performs no write, that its call signature takes the run id only, and that a run id from another repository's home reads nothing.
- [ ] 3.4 `run_sealed` entry with integration commit, receipt digest and events digest at the end of verification. Verify: a test that sealing follows a `COMPLETE` run and never precedes it.
- [ ] 3.5 Crash recovery at every step of the first invocation (after acceptance, after core, after `story_bound`, after run start intent). Verify: a parametrized crash test per step ending with one binding and one run.
- [ ] 3.6 A `manual_unbound` delivery record, a missing binding or a failed chain never qualifies at the merge port. Verify: a test through the port for each.

## 4. Typed machine

- [ ] 4.1 `StoryState`, `StoryEvent` and the single transition table with guards over verified evidence only. Verify: a test iterating every pair that accepts exactly the listed pairs, refuses all others with `invalid_transition` and leaves the ledger unchanged.
- [ ] 4.2 Terminal and blocked rules: `DONE` only through a closeout pass with an evidence file accepted by `scripts/check_dod.py`; `BLOCKED` carries a typed reason and is left only by the clearing event. Verify: tests for each terminal entry and for a model-text claim producing no transition.
- [ ] 4.3 `stage_not_installed` in production for a stage with no service, stubs only under test. Verify: a test on the production wiring that RESEARCH ends `BLOCKED`.
- [ ] 4.4 Closeout status to lifecycle state mapping table. Verify: a test covering every closeout status in `verdict/closeout/status.py`.
- [ ] 4.5 `verdict story run N` starts or resumes through `advance`, registered in `verdict/actions/registry.py`; `verdict build-issue N` stays intake-only and writes no binding, ledger or run. Verify: a parser test, a resume-not-restart test, and a test that `build-issue` leaves no lifecycle state.

## 5. Lease and fencing

- [ ] 5.1 Non-blocking story lock, `lease` entry with owner identity, bounded expiry and fence plus one. Verify: a concurrent-invocation test ending `story_busy` with nothing written.
- [ ] 5.2 Fence check under the lock before every append and effect; `fenced_out` writes nothing. Verify: a test that pauses a writer, takes over, resumes the first and asserts no append and no effect.
- [ ] 5.3 Takeover enters `RECOVERING`, revokes workers through `cleanup_workers` and verifies `populated=0` before any dispatch. Verify: a test with live scripted workers asserting none remain before the replacement dispatch.

## 6. Effect intent and reconciliation

- [ ] 6.1 `EffectGate` intent, outcome and read-only reconcile with a deterministic effect id and the exact identity fields. Verify: tests for adopt, retry after proven absence at most once, `effect_unconfirmed` on read failure, multiple candidates and a differing head or marker.
- [ ] 6.2 Wrap `design_pr`, `run_start`, `deliver_publish`, `ready_mark`, and `repair_push` around their owning services, keeping their finer intent files (`pr-create.intent`, delivery pending and ready evidence, repair intent). Verify: a test per class that the service's own record and the lifecycle intent agree on identity.
- [ ] 6.3 Checkpoint of execution state dropped by resume today (per-node failures, excluded routes and pools, escalation counters, salvage flags, processed control ids, supervisor restart count and deadline), restored on resume through the smallest interface added to `run.py`, or a written reason a field is not restored. Verify: a resume test per field against an uninterrupted reference.
- [ ] 6.4 Budgets counted in the ledger and surviving restart; exhaustion ends `FAILED` naming the budget. Verify: tests for repair attempts, effect retries, wall deadline and supervisor restarts across a restart.
- [ ] 6.5 A `FAILED` story is terminal for its digest and `story run` changes nothing for it; an interrupted nonterminal story resumes with its recorded budgets. Verify: tests for the failed digest, a new digest starting a new story, and a resume that keeps every budget.

## 7. Readiness, repair chain, labels and drift

- [ ] 7.1 `READY` only from recorded exact-head green checks, independent review excluding every producer and fixer family, and a delivery record naming that head; a head change returns to verification. Verify: tests for a pending record alone, a hand-readied PR after failed checks, a moved head and a missing review.
- [ ] 7.2 Repair chain acceptance by the repair loop's append-only `ci_repair.json` head lineage (#1272: head, parent, origin, tree digest, attempt, state), an `intended` record saved before the push and verified link by link from the delivery head, with a pipeline-autofix head not adopted until its output SHA is provable, never by author, subject, tip or body. Verify: tests for a lookalike commit, an interrupted push recovered from the recorded head, and a head off the chain.
- [ ] 7.3 Fixed GitHub write surface: only `wip` on the new design PR, no issue opened and `acceptance-red` never applied (reserved for #1499); missing label ends `label_missing`; never create or edit a label; never `merge:auto`. Verify: a fake-runner test recording every argument list and asserting the allowed set, and a missing-label case.
- [ ] 7.4 Record the merged design's declared risk and `risk_undeclared`. Verify: tests for declared, absent and unparseable.
- [ ] 7.5 Design drift: changed task wording, design digest or spec digest ends `design_changed`; checkbox-only edits do not. Verify: tests for each.
- [ ] 7.6 Merge port with one implementation denying `merge_authority_disabled`, and a static check that no command the lifecycle can build contains `merge`. Verify: the port test and the static check, which fails when a merge argument is injected.

## 8. Offline crash-replay harness

- [ ] 8.1 Fault-injection wrapper and fake `verify_intake`, built on `ScriptedExecutor`, the `_ScriptedExec` `die_on` pattern in `tests/test_orch_resume.py`, `FakeRunner` and `_make_run` in `tests/test_deliver_service.py`, and `tests/helpers/closeout_fixture.py`. Verify: the harness runs with network access disabled and no model, provider or paid route.
- [ ] 8.2 The 20-case matrix: five effect classes (`design_pr`, `run_start`, `deliver_publish`, `ready_mark`, `repair_push`) by four crash points, each compared with an uncrashed reference on ordered transitions, mutating-call counts (each at most once) and scripted worker invocations (completed nodes not repeated). Verify: `tests/test_story_lifecycle_replay.py` with one parametrized case per pair.
- [ ] 8.3 Three real-process SIGKILL cases: after intent, mid-effect, while holding the lease. Verify: subprocess tests that a new invocation takes over, revokes workers, reconciles and repeats nothing.
- [ ] 8.4 Remaining cases: binding crashes, concurrent invocations, fenced-out writer, intake replaced by a refusal, intake replacement interrupted at claim, manual-unbound at the merge port, hand-readied PR, off-chain head, lookalike repair commit, tampered ledger, unsupported schema. Verify: one named test each, and every case asserts no `merge` argument and no label call outside `wip` and no issue opened.
- [ ] 8.5 Offline gate: strict validation of the repository validator and the pinned OpenSpec for this change, and `scripts/check_openspec_tasks.py`. Verify: `python -m verdict.openspec_vendor.validate_openspec_change openspec/changes/story-lifecycle`, `openspec validate story-lifecycle --strict`, `python scripts/check_openspec_tasks.py` exit 0.

## 9. Live checks, after the build PR merges and installs

Run on installed main with an operator-named sandbox story, a scripted or free-tier route and no paid quota. Each result is recorded as raw command output in the story's evidence file.

- [ ] 9.1 (post-merge) Verify: start a real story, `SIGKILL` the controller after an intent, resume; the ledger shows no repeated completed stage and exactly one draft PR exists.
- [ ] 9.2 (post-merge) Verify: start two invocations for one story; one proceeds and one ends `story_busy`.
- [ ] 9.3 (post-merge) Verify: with #1503 live, delivery of a bound run records `binding: bound`; remove the binding and confirm `run_binding_missing` with nothing pushed.
- [ ] 9.4 (post-merge) Verify: a hand-readied PR with failing checks is not adopted as `READY`, and no GitHub state changed.
- [ ] 9.5 (post-merge) Verify: through the ledger and the recorded `gh` argument lists, no merge call and no label call other than `wip` occurred and no issue was opened.
- [ ] 9.6 (post-merge) Verify: someone other than the author re-runs the restart proof, and the raw output and a verifying `scripts/check_dod.py <file>` pass are recorded before closeout.
