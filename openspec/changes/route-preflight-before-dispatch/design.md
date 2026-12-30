## Context

The full reasoning is in [the design note](../../../docs/superpowers/specs/2026-12-27-model-preflight-design.md).

## Goals / Non-Goals

**Goals:** never charge a worker attempt to a route that has not just answered under the worker's contract; keep the evidence.

**Non-Goals:** no new admission authority, no change to route order or budgets, and no claim that a passing probe guarantees a coding task.

## Decisions

- **Probe the effective executor.** Wrappers are followed to the executor that sends, so the probe uses the same transport, credentials and response shape.
- **Bind to a digest.** Executor, mode, route and response shape are hashed. A changed contract needs a new probe. Proof lasts five minutes.
- **One probe per contract and executor at a time.** Concurrent nodes share a probe in flight only when they use the same executor instance.
- **Fail closed at the send boundary.** The send never probes again; without fresh proof it refuses.
- **Stop on rate limits.** The selector already orders by policy; moving through many routes after a quota refusal spends shared quota without evidence.

## Risks / Trade-offs

- A gateway that omits served-identity headers makes every probe refuse. That is intended, but it stops all dispatch, so the first live run must check it.
- One extra request per dispatch. It is bounded to 30 seconds and carries no repository content.

## Security / trust implications

Probe replies are untrusted data. They are checked for shape and never applied, and no prompt, reply text or credential is recorded. The probe uses the executor's own credentials and transport.

## Routing / context / memory implications

Eligibility and rank order do not change. Preflight can only exclude a route the selector already admitted. The probe carries no repository context or memory.

## Migration / rollback

No stored state changes. The `preflight` event is additive, and older run logs still rebuild their receipts. Revert the pull request to remove the gate.

## ADR impact

No ADR change. This enforces the existing "tool proof before dispatch" rule in ETHOS.
