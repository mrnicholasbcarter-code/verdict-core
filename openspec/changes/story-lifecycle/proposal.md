# Change: Durable story lifecycle (binding, stage ledger, fenced effects, crash recovery)

Refs #1434 (reopened), #1432. Design only: this change contains no production code, and approving it grants no merge authority.

## Why

Epic #1432 wants one operator invocation to carry a checked GitHub story through a durable, observable lifecycle. #1434 (S02) asked for that lifecycle controller. At `fc5bb0a4` its five acceptance criteria are still open. Only one slice of the fifth landed: #1460 (`b0811b11`) preserves PR-creation intent across an ambiguous create in `deliver_publish.py`. That fix is kept as it is.

What is missing is the layer that ties the pieces together:

- Nothing binds an accepted intake (repository, issue, content digest) to a run. Commit existence is the only link, and a fork or sibling repository shares history.
- There is no single state authority. `events.jsonl` is declared the source of truth, but resume also reads `graph.json`, `controller-operations.json`, `controls.jsonl`, caches, and git branches and worktrees. `run_golden_path --resume` loses exclusions, escalation counters, salvage flags, processed control ids, and the supervisor restart count and deadline (source check on #1434, 2026-12-01).
- No stage ledger, no waiting states, no story-level lease or fence, and no recovery intent written before each external effect. A crash between "push" and "record" can repeat or lose an effect.
- Four draft stage contracts (#1502 intake, #1507 spec drafting, #1503 delivery, #1500 CI repair) each point at #1434 for the binding and stage store. The Astra reviews of those drafts (below) repeat the same gaps.

## What Changes

- Add a lifecycle controller as a **composition layer**. It dispatches the existing intake, spec, plan and DAG, verification, delivery, repair and closeout services. It adds no second DAG, no model-driven transition, and no merge call.
- **Binding.** The controller reads the accepted intake through `verify_intake(repository, issue, home)` and rechecks it at every gate with `recheck_eligibility(expected, authorize)` (#1502 D12); a matching content digest alone authorizes nothing. It records an immutable `(repository, issue, content_digest) -> run_id` binding in a trusted per-repository Verdict home before any run, branch or PR exists. Delivery reads it through a `read_run_binding` port bound at construction to the trusted explicit repository root and the per-repository home, with the run id supplied only at the call site (#1503). A `manual_unbound` run never qualifies for automatic merge.
- **Stage ledger.** A per-story append-only, hash-chained ledger holds stage state, intents, outcomes, waits and receipt links. It is separate from the intake log, the binding and the run's `events.jsonl`. The current state is a replay of the ledger, with a schema version on every entry.
- **Entry point and failure.** `verdict story run N` starts or resumes a story; `verdict build-issue N` stays intake-only and starts no run. A `FAILED` story is terminal for its digest (no same-digest reset in the first slice); an interrupted nonterminal story resumes and its budgets are never reset.
- **Typed machine.** States, events, guards and a transition table. Anything not in the table is refused with a named reason. A guard reads verified evidence only, never model text.
- **Reachable end to end.** RESEARCH is a deterministic, model-free recorder that needs no design (it records only the base before SPECIFY; per-node revisions come after approval from each node's actual evidence sources) over code that already exists, so a production story can reach `DONE` through execution, an external merge validated by the ledger, and closeout. The lifecycle creates no merge authority.
- **Verified review.** READY needs a verified passing review with no unresolved findings or lost findings and verified complete coverage on the exact head, not merely a valid identity. The review result carries no coverage field today, so an explicit adapter must deliver it from supported raw review data, and its absence blocks.
- **Waiting and non-progress states.** `WAIT_APPROVAL`, `WAIT_CHECKS`, `WAIT_MERGE`, `WAIT_FRESHNESS`, `WAIT_CONFIRMATION`, plus `BLOCKED`, `RECOVERING`, `CANCELLED`, `FAILED`. Each wait names what it waits for, how it is observed read-only, and its bound.
- **Leases and fencing.** One writer per story. The kernel lock is the only way a writer is displaced (the holder died); a paused holder is never displaced. A monotonic fence on every append and effect intent guards what the lock cannot see, and workers of a dead writer are revoked on takeover through the existing controller-operations primitives.
- **Durable pre-dispatch debits.** Every budget is spent by a flushed ledger entry before the dispatch, never refunded by a crash, and mandatory restoration replaces the unrestored counters of today's resume.
- **Recovery intent before external effects.** Every external effect is preceded by a durable intent that names the exact repository, issue, branch, PR, expected head and marker. A restart reconciles that identity read-only before any retry, and an absence read alone never licenses a remote retry: only server-enforced uniqueness, content-addressed compare-and-swap or an idempotent state set does. An unconfirmed effect ends `BLOCKED`, never repeated, and neither an open pull request's uniqueness nor a search by marker is treated as durable idempotency or proof of non-execution: a create is adopted by a positive read across all states, retried only when positively proven never sent, and otherwise stays blocked.
- **Exact head.** `READY` needs green required checks and an independent review on the exact head SHA, recorded durably. Any head change invalidates both. A repair head is accepted only through a recorded, verified chain.
- **Narrow GitHub write surface.** No label is created, edited or removed. The only label this lifecycle applies is `wip`, on the controller's own new design PR. It opens no issue: `acceptance-red` is reserved for the #1499 acceptance alert and is never applied for a failed or blocked story, and alerting for stories is deferred. `merge:auto` is never applied.
- **No new merge authority.** `READY` is the last state the lifecycle advances itself. The merge guard is a constant refusal (`merge_authority_disabled`) that #1436 replaces. A merge made by someone else is validated against the ledger (same head, recorded base, merge commit) and then continues to closeout.
- **Offline crash-replay plan** against the existing scripted workers and fake `git`/`gh` runner, and **post-merge live checks** on installed main.

## Capabilities

### New Capabilities
- `story-lifecycle`: durable binding, stage ledger, typed transitions, leases and fencing, recovery intent and reconciliation, exact-head readiness, and the absence of merge authority.

### Modified Capabilities
- None in this change. The contracts it needs from `story-intake` (#1502), `story-spec-drafting` (#1507), `story-delivery` (#1503, plus `delivery-create-intent`) and `ci-repair-loop` (#1500, issue #1272) are consumed, not edited. Where a draft must change, this design names it in "Contract alignment".

## Impact

- New module family under `verdict/orchestration/` for the lifecycle service, ledger reader and writer, transition table and ports. A new action in `verdict/actions/registry.py`. No change to the DAG, to `run_golden_path` semantics, to the receipt format, or to the delivery create-only publish path.
- New trusted state under `<verdict home>/repos/<key>/lifecycle/`, outside every checkout. Removing the feature leaves stale state that is inert and safe to delete.
- Depends on the shared origin resolver, which delivery (#1503) owns and ships first; it does not depend on this change.
- Requires approval before build (slow lane: it touches an invariant, durability and authority boundary).

## Evidence boundary

KNOWN (read in source or on the issue at `fc5bb0a4`):
- #1434's five acceptance criteria and #1432's lifecycle line; #1460 covers ambiguous draft creation only.
- The state-authority gaps listed above; `ExecutionSession` (`verdict/execution_session.py`) is a second lifecycle abstraction used only by replay and failover-proof, frozen, and not a base for this change.
- Existing primitives: `controller_operations.py` (fixed leases, generation tokens, `register_worker`, `cleanup_workers`), `EventLog` in `receipt.py`, the closeout hash-chain ledger in `verdict/closeout/ledger.py`, `verdict_home()` in `verdict/paths.py` (never the working directory), `ScriptedExecutor` in `executors.py`, `_ScriptedExec` in `tests/test_orch_resume.py`, `FakeRunner` in `tests/test_deliver_service.py`.
- The Astra findings on #1502, #1507, #1503, #1500 and #1501 (model `omni/codex/gpt-6.3-astra`, 2026-12-12), each a REQUEST CHANGES.

INFERRED:
- The ledger can reuse the closeout chain primitives with a different root. This needs a refactor check (task 2.1), not an assumption.
- A single-host `flock` plus a fence is enough for one operator machine. Multi-host runners are out of scope.

NOT AVAILABLE:
- Merged #1502, #1507, #1503, #1500 and #1501. All are drafts. This design binds to their local heads (#1502 `f1dbc2fd`, #1507 `f995e6bf`, #1503 `750f3a44`, #1500 as issue #1272 `7b765ce3`, #1501 as the ADR-052 amendment `c46f1f28`) and flags where they must align.
- Any measurement of a real crash and resume on installed main, and installed-main acceptance of this change.
- Approval of ADR-052 Amendment 1 (#1501, local `c46f1f28`), which is a precondition of #1436.

## Acceptance criteria

1. Every item of #1434's acceptance check maps to a requirement and a verifying test in `specs/story-lifecycle/spec.md` and `tasks.md`.
2. The binding is published atomically as one self-verifying file only through the intake recheck, before any run, branch or PR, and `read_run_binding` returns it only when it matches run id, repository, issue, content digest and the sealed integration receipt.
3. For every external effect class, a crash at each of four points (before intent, after intent, after effect, after outcome) followed by a restart ends with the effect performed at most once and completed stages not repeated, including when a first remote request completes after the restart's absence read.
4. Two concurrent invocations for one story: one proceeds, the other ends `story_busy`. A paused holder is never displaced; a dead holder is taken over and its workers revoked.
5. Every state and event pair outside the transition table is refused.
6. No code path in the lifecycle can issue a merge, apply a label other than `wip` on the design PR, open an issue, or treat a `manual_unbound` run as eligible for automatic merge.
7. Closure of #1434 requires independent restart proof and installed-main evidence (post-merge tasks), not fixture results alone.
