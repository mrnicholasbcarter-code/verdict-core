# Tool-ready admission before paid work — design

## Goal and scope

Do not spend a coding attempt on a route that has not just demonstrated it can respond under this attempt's schema and tool contract. An advertisement, a chat reply, cached evidence under an older contract, and rate-limit errors are not a qualification for this attempt. The executor checks before dispatch and on its own fallback path; the story's controller does not gain a new network policy or a new approval gate.

## Existing pieces and the gap

`model_passports`' deep probe checks a real tool call and `OpenCodeExecutor` uses the structured-edit path. Yet `eligibility_report.build_selector` supplies a different probe and eligibility state is not bound to the actual executor request. The first 1591 attempt dispatched a route whose response was rejected by the edit parser; three replacements had no validated final response or editor outcome (`pool_exhausted`). Passing those replies to the worker is too late and consumes worker attempts. A plain “OK” probe would also have admitted them.

## Approaches

1. **Universal qualification before every call.** Probe every request. Strongest coverage, but repeated latency and spend on routes that have proven identical behavior.
2. **Reuse advertised capability and existing receipts.** Cheapest, but explicitly proves only availability or an earlier request. Stale, route-swapped or executor-mismatched evidence can still dispatch.
3. **Use the existing tool/structured-output probe as an executor admission gate.** Reuse the probe/tool observation and eligibility ordering; qualify one route with the actual response contract and require an observed valid tool response while the receipt is fresh. Prefer the existing selector order, but if the next route is not qualified try its next eligible replacement before using a worker attempt. Reserve a worker attempt only for a qualified route. Refused probes are route failures, not proof the worker failed. If all routes fail this check, block before dispatch and preserve the story's worker budget.

Use (3). It addresses the observed fault while preserving the selector's order, quota rules, sandbox boundary and review gates.

## Invariants and acceptance

- The qualification contract is an immutable digest/description of the executor + mode + required tool/schema + relevant model identity; it cannot change without a new receipt. A receipt names the exact route, provider/served identity where exposed, observed response evidence and its expiry.
- Probe using a harmless, bounded request that exercises the actual edit/tool protocol. The implementation must not apply returned changes: probe output never becomes repository work, never acquires a permission to write, and accepts a tool call only if it conforms to the expected contract. Hard errors, timeouts, invalid/tool-less responses, routing mismatches, unknown usage limits and quota refusals are **not** passes. No raw prompts, secrets, response bodies or private reasoning are logged; retain only the sanitized reason and proof.
- Before dispatch, use the reservation/expiry rule for the request in flight, not a cached “healthy” flag. Re-enter the gate after a route error, model reroute, retry or hold expiry. A passing probe does not authorize retries of implementation work or raise any budget ceiling.
- Select candidates in the established policy order with the existing eligibility/provider rules. Skip an ineligible or failed probe without dispatching paid worker work. Stop on a rate-limit reset instead of zigzagging into many unproven routes; probe with the route's shared quota, not a free back channel.
- A successful response without a verified tool attempt stays inadmissible. Preserve any already-validated node checkpoint; don't wipe a completed node or discard an existing implementation merely to run this gate.
- Tests use a fake gateway/clock with strict boundary behavior: valid structured tool call passes; valid text-only reply fails; malformed tool args, mismatched top-level response shape, missing/mismatched route, unsupported model, 401/429, timeout, cancellation, forged/stale receipt and wrong executor contract all fail closed. Probe responses never enter a worktree. Verify recheck after a route error and at receipt expiry, happy-path one-call dispatch, no-worker dispatch when the pool fails, zero-worker-budget effect for pre-dispatch refusal, and unchanged existing eligible-order/budget rules.
- Exercise the real executor adapter against a fake gateway. Do not send a live model call in unit tests. Complete repository verification and the normal independent review/CI before install; no package or permission widening. An operator decision remains required for governance or design changes, not for the standard merge already authorized for this build.

## Out of scope

No global provider kill switch, no speculative model purchase, no change to the 1591 design or acceptance, no automatic replay of the earlier failed writes, and no claim that a minimal probe guarantees every future coding task.
