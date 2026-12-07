# Bounded worker reroute design (#1461)

## Context

An installed run (`20261205T131837Z`, `b7944873`) denied a worker's route with
`provider_unhealthy`; the replacement selection spent its confirmation cap, deferred a
candidate, and selected nothing, yet the runtime reported `pool_exhausted`. The default
attempt ceiling also read a `selector.routes()` the production ladder does not provide, so it
fell back to 4 despite a catalog of more than 500 rows.

## Goals / Non-Goals

- **Goal:** let an ordinary worker reroute confirm cap-deferred candidates in one opt-in,
  durable, run-scoped batch without widening admission.
- **Goal:** report a cap-limited miss as `probe_budget_exhausted`, distinct from a genuinely
  empty pool.
- **Goal:** size the default attempt ceiling from the discovered inventory count.
- **Non-goal:** applying the extra batch to initial dispatch, planner, reviewer, or escalation
  selection.
- **Non-goal:** enabling extra live probes by default or changing admission, identity, or
  reviewer policy.

## Decisions

Keep the additional confirmation pass inside `EligibilityLadder`. The runtime can authorize one batch on an ordinary worker reroute, but cannot nominate new candidates or treat an inconclusive probe as proof. This preserves a single eligibility and confirmation path and leaves planner, reviewer, initial worker selection, and escalation selection unchanged.

A runtime-driven second selection would reassess, rerank, and refresh the entire pool; avoiding repeated or newly introduced probes would require carrying selection state between calls. Raising the shared probe cap would change unrelated callers' behavior and spend. Fixing diagnostics and worker-attempt sizing alone would report the blocker but leave eligible deferred routes unchecked.

## Risks / Trade-offs

The extra batch can spend up to eight confirmations, 1 MiB, and `min(120 s, remaining run
deadline)` on an opted-in reroute; the durable reservation and per-send rechecks bound that
spend. A cap-limited stop is reported explicitly so an unexamined route is never treated as
safe to dispatch. The attempt ceiling is bounded by the discovered count so a broad pool
cannot turn one node into an unbounded retry loop.

## Security / trust implications

The batch is opt-in, per run, and durable; a crash, supervisor restart, or `--resume` cannot
refill it. Exact-route served identity is still required, redirects and retries are refused,
and metered or unknown-cost routes are never probed. A confirmation is not tool proof or a
worker permit, and admission only narrows.

## Routing / context / memory implications

Selection stays inside `EligibilityLadder`; the runtime only authorizes one batch on an
ordinary worker reroute. The probe runs on the selector's worker thread with its own
wall-clock bound. Cancellation drains accounting before the run audit closes when cleanup
settles within one second; otherwise the controller fences further batch audit writes and
records cleanup as unknown. No change to
context packing, memory, or reviewer routing.

## Migration / rollback

The behavior is off by default and additive. Rollback is removing the `--allow-reroute-confirmations`
flag and the continuation branch; no data migration is needed and the durable claim is
inert without the flag.

## ADR impact

Implements [ADR-012](../../../docs/adr/ADR-012-consented-budgeted-probes.md) (consent and
budgets) and [ADR-036](../../../docs/adr/ADR-036-goal-to-receipt-orchestration.md) (bounded
recovery). No new ADR is required; the governing route-selection contract is unchanged.

## Worker reroute

1. In `verdict/orchestration/cli.py`, add `--allow-reroute-confirmations` to `orchestrate`, default off. Require explicit opt-in on the invocation that can send the extra probes, including manual `--resume`. A supervised restart of an opted-in invocation remains subject to the original limits. The flag is consent for this batch, not permission to spend on a metered or unknown-cost route, ignore provider restrictions, or broaden the task's admission.
2. In `verdict/orchestration/runtime.py`, opt into continuation only on the ordinary replacement path after an actual worker dispatch classified `REROUTE`. Do not infer authority from a positive attempt counter on resume. Pass selection the current requirements, a cancellable deadline, and the run's non-renewable batch reservation. Keep ordinary selector callers on the existing `select` contract.
3. In `verdict/orchestration/eligibility.py`, keep the first pass at eight and collect the exact IDs skipped solely because its positive confirmation cap was reached. If no route was selected, consider only those IDs in their original probe order, once each, without rerunning the refresh hook. Recheck current admission, eligibility, route and provider cooldowns, load, lease, provider and cost authority, and deadline. Existing proof that becomes invalid cannot authorize a send; an unavailable, unqualified, or revoked route cannot be re-admitted. Use the existing exact-route confirmation semantics, including negative evidence taking precedence. The first launchable choice still needs the normal worker permit and serve checks.
4. Reserve the entire extra batch before the first extra send. The limit is **one batch per run**, across all nodes and controller generations, not one batch per call. Use a process-safe, run-local claim that can be created only once, made durable before any send, and cannot be reopened after cancellation, timeout, or crash. A missing or conflicting audit record after a claim fails closed; a partial batch is not refundable. Use the existing digest-bound `EventLog` to record the reservation and sanitized outcome. A lock scoped only to one controller instance is insufficient.
5. Enforce [ADR-012](../../../docs/adr/ADR-012-consented-budgeted-probes.md) limits on the extra pass: at most eight requests, one output token per request, at most 1 MiB aggregate response bytes, and at most 120 seconds or the remaining run deadline, whichever is shorter. Name the provider in each send's accounting. Enforce remaining byte and time limits at the transport and check the cancellation signal before each send; cancelling a task waiting on `asyncio.to_thread` is not enough. Do not reuse a probe transport for continuation if it cannot enforce these bounds. No extra background refresh, provider fallback, or health retry is charged outside this batch.

## Attempt ceiling

In `verdict/orchestration/eligibility_report.py`, retain `len(rows)` from the existing successful `fetch_inventory` call before scope, capacity, or other filtering. Carry that scalar to `_orchestrate` without refetching or changing the meaning of `inventory_route_ids()`. Change the pure CLI helper to `_attempts_for_pool(discovered_count: int, explicit: int | None) -> int`: respect an explicit value; otherwise return 4 below 50, 8 from 50 through 499, and 12 from 500 upward. Update the parser test to distinguish `None` (derive at startup) from an explicit override. Discovery failure keeps its existing fail-closed path. The count sizes dispatch attempts only; it never enters the selection or probe-authority calculation.

## Accounting and validation

Keep confirmation sends separate from worker dispatch attempts. Record the reservation, per-pass counts, deferred count, and named stop reason without prompts, responses, or credentials. If an exact cap deferral leaves unexamined supply and no route is chosen, use `probe_budget_exhausted` rather than `pool_exhausted`; also explain why continuation did not run or finish. Keep existing handling for a genuinely empty pool, an unrelated gate failure, and cooldown-only supply. Do not infer any of these outcomes from summary eligibility counts.

Offline regressions exercise the real selector behind a fake transport and a scripted `provider_unhealthy` denial. The ninth confirmation succeeds in the positive case. Cover an empty pool, default-off behavior, exhausted time/bytes, unavailable authority, lease and cooldown changes, newer negative evidence, no duplicate probe sends, stale controller generations, and concurrent reservations. Use exact worker-dispatch assertions to catch phantom attempts. The installed-main check is separate: verify a witnessed continuation and a digest-verified receipt, then demonstrate #1460 delivery under separate live authorization.
