## Context

The full reasoning is in [the design note](../../../docs/superpowers/specs/2026-12-27-model-preflight-design.md).

## Goals / Non-Goals

**Goals:** never charge a worker attempt to a route that has not just answered under the worker's contract; keep the evidence.

**Non-Goals:** no new admission authority, no change to route order or budgets, and no claim that a passing probe guarantees a coding task.

## Decisions

- **Probe the effective executor.** Wrappers are followed to the executor that sends, so the probe uses the same address, transport and response shape.
- **Sign the serve probe.** `verdict serve` picks its own route for a caller without an assignment, so the OpenCode and ACP probes carry a 60-second signed assignment. It names `verdict-preflight` as run and node, so serve's receipts never count it as worker evidence.
- **Trust the headers, not the body.** Served-identity headers name the model that ran; the body's display name is not compared. Tools are offered with `tool_choice: auto`, and the reply is capped at 512 tokens. This is stricter than the direct worker in one case: the worker accepts a reply whose served identity cannot be determined, and the probe does not.
- **Separate setup faults from route failures.** A missing signing key, an unreachable serve or a refused assignment blocks the node with `harness_configuration`. Trying another route cannot help.
- **Bind to a digest.** Executor, mode, route and response shape are hashed. A changed contract needs a new probe. Proof lasts five minutes.
- **One probe per contract and executor at a time.** Concurrent nodes share a probe in flight only when they use the same executor instance.
- **Fail closed at the send boundary.** The send never probes again; without fresh proof it refuses.
- **Wait out a busy gateway.** When the gateway sheds the probe itself, no provider saw it. The same route is asked again after a short wait, within the node's attempt bound.
- **Renew in place.** When proof has under a minute left as a node gets its slot, the same route is probed again. It is not excluded.
- **Stop on rate limits.** The selector already orders by policy; moving through many routes after a quota refusal spends shared quota without evidence.

## Risks / Trade-offs

- A gateway that omits served-identity headers makes every probe refuse. That is intended, but it stops all dispatch, so the first live run must check it.
- The serve and Prime probes declare a small `edit` tool, not the worker's own tool schema. A pass proves that the route returns valid tool calls, not that it can use every worker tool.
- Prime's probe uses the gateway key Verdict resolves. If Prime's own agent directory holds a different key, the probe can refuse a route Prime could use. Check this in the first live Prime run.
- One extra request per dispatch. It is bounded to 30 seconds and carries no repository content.

## Security / trust implications

Probe replies are untrusted data. They are checked for shape and never applied, and no prompt, reply text or credential is recorded. A probe carries a credential, so it obeys the same rule as a send: when a run is bound to a gateway, an executor on another or unknown address blocks the node with `dispatch_denied` before anything is sent.

## Routing / context / memory implications

Eligibility and rank order do not change. Preflight can only exclude a route the selector already admitted. The probe carries no repository context or memory.

## Migration / rollback

No stored state changes. The `preflight` event is additive, and older run logs still rebuild their receipts. Revert the pull request to remove the gate.

## ADR impact

No ADR change. This enforces the existing "tool proof before dispatch" rule in ETHOS.
