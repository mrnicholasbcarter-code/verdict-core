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
- **Binding.** The controller reads the accepted intake only through `verify_intake(repository, issue, home)` (#1502). It records an immutable `(repository, issue, content_digest) -> run_id` binding in a trusted per-repository Verdict home before any run, branch or PR exists. Delivery reads it through `read_run_binding(run_id)` (#1503). A `manual_unbound` run never qualifies for automatic merge.
- **Stage ledger.** A per-story append-only, hash-chained ledger holds stage state, intents, outcomes, waits and receipt links. It is separate from the intake log, the binding and the run's `events.jsonl`. The current state is a replay of the ledger, with a schema version on every entry.
- **Typed machine.** States, events, guards and a transition table. Anything not in the table is refused with a named reason. A guard reads verified evidence only, never model text.
- **Waiting and non-progress states.** `WAIT_APPROVAL`, `WAIT_CHECKS`, `WAIT_MERGE`, `WAIT_FRESHNESS`, `WAIT_CONFIRMATION`, plus `BLOCKED`, `RECOVERING`, `CANCELLED`, `FAILED`. Each wait names what it waits for, how it is observed read-only, and its bound.
- **Leases and fencing.** One writer per story, a monotonic fence on every append and every effect intent, and revocation of the previous writer's workers on takeover through the existing controller-operations primitives.
- **Recovery intent before external effects.** Every external effect is preceded by a durable intent that names the exact repository, issue, branch, PR, expected head and marker. A restart reconciles that identity read-only before any retry. An unconfirmed effect ends `BLOCKED`, never repeated.
- **Exact head.** `READY` needs green required checks and an independent review on the exact head SHA, recorded durably. Any head change invalidates both. A repair head is accepted only through a recorded, verified chain.
- **Narrow GitHub write surface.** No label is created, edited or removed. The only labels applied are `wip` on the controller's own new design PR and `acceptance-red` on its own new alert issue. `merge:auto` is never applied.
- **No merge authority until #1436.** `READY` is the last progress state. The merge guard is a constant refusal (`merge_authority_disabled`) that #1436 replaces.
- **Offline crash-replay plan** against the existing scripted workers and fake `git`/`gh` runner, and **post-merge live checks** on installed main.

## Capabilities

### New Capabilities
- `story-lifecycle`: durable binding, stage ledger, typed transitions, leases and fencing, recovery intent and reconciliation, exact-head readiness, and the absence of merge authority.

### Modified Capabilities
- None in this change. The contracts it needs from `story-intake` (#1502), `story-spec-drafting` (#1507), `story-delivery` (#1503, plus `delivery-create-intent`) and `ci-repair-loop` (#1500) are consumed, not edited. Where a draft must change, this design names it in "Contract alignment".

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
- Merged #1502, #1507, #1503, #1500 and #1501. All are drafts. This design binds to their local heads (`f1dbc2fd`, `f995e6bf`, `750f3a44`) and flags where they must align.
- Any measurement of a real crash and resume on installed main, and installed-main acceptance of this change.
- Ratification of Option B on #1436 by an approved ADR-052 amendment.

## Acceptance criteria

1. Every item of #1434's acceptance check maps to a requirement and a verifying test in `specs/story-lifecycle/spec.md` and `tasks.md`.
2. The binding is written only from a `verify_intake` acceptance, before any run, branch or PR, and `read_run_binding` returns it only when it matches run id, repository, issue, content digest and the sealed integration receipt.
3. For every external effect class, a crash at each of four points (before intent, after intent, after effect, after outcome) followed by a restart ends with the effect performed at most once and completed stages not repeated.
4. Two concurrent invocations for one story: one proceeds, the other ends `story_busy`. A paused stale writer is fenced out and appends nothing.
5. Every state and event pair outside the transition table is refused.
6. No code path in the lifecycle can issue a merge, apply a label other than the two fixed ones, or treat a `manual_unbound` run as eligible for automatic merge.
7. Closure of #1434 requires independent restart proof and installed-main evidence (post-merge tasks), not fixture results alone.
