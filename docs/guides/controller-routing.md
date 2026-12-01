# Controller routing

Verdict selects the exact Prime root/controller provider, model, reasoning contract,
and initial context **before** a fresh autonomous session launches. The supervisor
executes and verifies that decision. It never ranks, substitutes, or falls back.

This page covers the Prime controller launch. The executor defaults apply to the workers of
`verdict orchestrate` only: OpenCode is the default worker executor, ACP is opt-in, and Prime
Agent is supported as a worker harness but is not the default one; see
[harnesses.md](harnesses.md).

## Authority boundaries

| Authority | Role |
| --- | --- |
| Execution-path authority optimizer | Final automatic execution-path authority (`optimize_execution_path`) |
| Live task-fit candidate shortlist | Live hard eligibility before ranking |
| Pre-hydration ContextPlan | Candidate-specific ContextPlan before final selection |
| RoutingReceiptV1 schema and persistence | Append-only RoutingReceiptV1 evidence chain |
| Session economics | STAY/SWITCH continuity economics |
| Worker launch authority | Worker launch authority remains separate |

No ADR is required; these boundaries do not change.

## Library seams

### `verdict/controller_launch.py`

Immutable contracts and fail-closed assembly/validation/observed-identity helpers:

- `ControllerMission` — mission/story/attempt burden and durable context refs
- `OperatorOverride` — CLI-only provider+model (+ optional reasoning) with provenance
- `PrimeLaunchTarget` — trusted binding from upstream route → Prime CLI identity
- `ObservedControllerIdentity` — owned root roster observation
- `ControllerLaunchDecision` — versioned decision with digests and receipt ref
- `PersistedAuthoritativeDecision` — already-authoritative execution-path optimizer decision + receipt
- `ControllerLaunchError(reason_code, detail)` — named fail-closed refusal

Public helpers:

- `decide_controller_launch(...)` — assemble/validate a decision from persisted authority
- `validate_controller_decision(...)` — freshness, digest, mission/attempt binding
- `verify_observed_controller_identity(...)` — exact provider/model/thinking match
- `observe_owned_controller_identity(...)` — exactly one owned top-level `rlmDepth=0`
- `build_prime_argv(...)` — exact approved argv (no `auto/*`, no silent downgrade)

### `verdict/controller_selection.py`

Live generation of the decision (default automatic path):

- `select_controller_launch(mission, *, hooks, override=None, session_state=None, now=None)`
- `ControllerSelectionHooks` — injectable prepare/seed/optimize/session/receipt callables
- `InjectableControllerSelector` — thin `ControllerSelector` wrapper for the supervisor

Pipeline (authorities called, not reimplemented):

1. Build seed offers from live eligible identities (injected `seed_offers`).
2. `IntelligenceService.prepare_controller_execution_request` — strict live snapshot +
   metadata, live task-fit shortlist gates/confirmation, and a candidate-specific pre-hydration ContextPlan per candidate.
3. Optional `decide_session_route` when a durable current route exists:
   healthy → `STAY`, hard-ineligible/unhealthy → `SWITCH`, none → `BLOCKED`.
4. `optimize_execution_path` over the prepared offers.
5. Bind `PrimeLaunchTarget` (exact provider/model; optional thinking only when supported).
6. `build_routing_receipt` + `persist_routing_receipt` **before** returning a launchable
   `ControllerLaunchDecision` (stores EP digest, context plan/pack/receipt digests,
   selected identity, session decision).
7. If nothing qualifies → `ControllerLaunchError(reason_code="no_eligible_route")` and
   the supervisor launches nothing.

Missing snapshot, stale evidence, digest mismatch, and `auto/*` / `default` identities
fail closed.

## Automatic vs override

**Automatic** (`--provider`/`--model` omitted together):

1. Verdict generates the decision via `select_controller_launch` from live eligibility,
   ContextPlans, the execution-path authority optimizer, and session economics STAY/SWITCH (when a durable route exists).
2. A RoutingReceiptV1 is persisted before launch.
3. Launch uses the exact approved Prime provider/model and optional supported thinking.
4. Fail closed (write BLOCKED, launch nothing) if eligibility is missing, the decision
   is stale/invalid, or no route qualifies.
5. `--controller-decision` remains an optional explicit persisted input for tests or
   operators who already authored a decision; it is **not** required for automatic mode.

**Explicit override** (both `--provider` and `--model` required):

1. One-sided flags are rejected (`incomplete_override`).
2. `auto/*`, `default`, and opaque identities are rejected.
3. Override must still be in the live eligible set; ineligible overrides fail closed.
4. CLI provenance (`source=cli`, reason, timestamp) is recorded; mission/repo/child
   text cannot forge an override.
5. An eligible override need not win economic Top-K, but hard exclusions still apply.

## Observed identity

After launch the supervisor observes `prime-agent list --json`:

- Identify exactly one owned root whose `sessionFile` is under the attempt session dir
- Require `runtimeKind=top-level` and `rlmDepth=0`
- Exact-match roster `model.provider`, `model.id`, and selected `thinkingLevel`
- Mismatch / missing / ambiguous → fail closed, stop only the owned process group,
  confirm absence, fence the attempt. Never stop unrelated sessions.
- `models.json` and argv are not observed identity. Well-formed unrelated `draft`
  roster rows are ignored.

## Root controller failover (generations)

A root controller cannot replace its own model from inside its session, so
root failover belongs to the supervisor. Each supervisor restart is a new
**generation**:

1. The generation's Prime process exits or is stopped (stall/timeout).
2. The supervisor classifies the tail of `session-<token>.log` with the same
   `FailureIntelligence` policy used for workers (category, scope, cooldown;
   `Retry-After`/reset hints honored).
3. Route- or provider-scoped failures are written to the ladder state
   (`$VERDICT_HOME/orchestration-health.json`) **before** the next selection,
   together with `generation-failure-<token>.json` in the state dir.
4. The next generation re-runs live admission and selection. Admission reads
   those cooldowns, so a cooled route/provider cannot be reselected.
5. A request-scoped failure (for example HTTP 400 "Input is too long") writes
   no cooldown: the route is healthy and the next generation may reuse it
   after compaction.
6. `--max-restarts` (0..5) bounds generations; exhaustion writes `BLOCKED`
   and the supervisor exits 2 (fail closed).

A bare `prime-agent --model ...` launch is **root-pinned**: it has no
automatic root-model replacement. Use `scripts/prime_supervisor.py` for
failover.

## Continuity

On fresh-session recovery, compare the durable current route with the fresh qualified
route via `decide_session_route`:

- Healthy current route → `STAY` (keep durable route)
- Hard-ineligible / unhealthy current route → `SWITCH`
- No eligible route → `BLOCKED` (launch nothing)

No mid-session model mutation. Checkpoint/handoff before fencing an old owned root.

## Operator commands

```bash
# Automatic: Verdict generates the controller decision from live authorities
python3 scripts/prime_supervisor.py --repo "$PWD" \
  --idle-seconds 600 --timeout 3600 --max-restarts 2 --max-issues 5

# Explicit override (both provider and model required; CLI provenance recorded):
python3 scripts/prime_supervisor.py --repo "$PWD" \
  --provider omniroute --model gc/grok-4.5 \
  --override-reason "operator pin for proof" \
  --idle-seconds 600 --timeout 3600 --max-restarts 2 --max-issues 5

# Optional: explicit persisted decision file (tests / pre-authored input)
python3 scripts/prime_supervisor.py --repo "$PWD" \
  --controller-decision /path/to/controller_decision.json \
  --idle-seconds 600 --timeout 3600 --max-restarts 2 --max-issues 5
```

Do not assume any example identity remains eligible. Missing live eligibility blocks
launch; there is no default-model fallback.
