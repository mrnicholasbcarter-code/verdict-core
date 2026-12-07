# Tasks

**Goal:** Recover from a capped worker replacement selection without admitting new routes or authorizing implicit live probes.

**Architecture:** Selector-local continuation, one durable batch reservation per run, and an independent dispatch-attempt ceiling sourced from the startup snapshot. All code and tests follow [the design](design.md) and [the spec delta](specs/route-selection/spec.md). Implementation requires approval of this slow-lane change. Use the project's admitted execution path and an independent cross-family review; do not infer model eligibility from a harness alias.

## 1. Source the worker-attempt ceiling from discovery

- [x] 1.1 Add red tests in `tests/test_orchestration_capacity_bounds.py` for counts 0, 49, 50, 499, 500, and 4,339, expecting 4, 4, 8, 8, 12, and 12; assert an explicit 2 wins. Verify a startup fixture fetches 500 rows once, passes one scoped row to selection, and wires 12 to the runtime policy. Assert the omitted CLI argument remains `None` until policy construction.
- [x] 1.2 Carry the pre-filter `fetch_inventory` count from `verdict/orchestration/eligibility_report.py` to `verdict/orchestration/cli.py`. Implement `_attempts_for_pool(discovered_count: int, explicit: int | None) -> int` and wire it at policy construction; leave `inventory_route_ids()` unchanged. Run `uv run python -m pytest -q tests/test_orchestration_capacity_bounds.py` and verify the startup and boundary tests pass.

## 2. Enforce the extra-batch authority and budgets

- [x] 2.1 In `tests/test_orch_reroute_confirmations.py`, pin a single winner across competing claims, a lost audit write after claiming (no send), and a restart after reservation (no refill). In fake-transport tests pin default-off, expired authority, cancelled before send, response-byte exhaustion, and transport timeout bounded by remaining budget. Assert none increments worker attempts. Run the new tests red before implementing.
- [x] 2.2 Wire the default-off `--allow-reroute-confirmations` opt-in and a process-safe, durable claim per run. Bound the live confirmation transport under ADR-012 and fail closed if it cannot enforce the limits. Record sanitized reservation and outcome events in the existing digest chain. Verify the new tests pass with injected transports and isolated state.

## 3. Continue only over cap-deferred routes

- [x] 3.1 Add red tests in `tests/test_orch_serve_denial_runtime.py`, `tests/test_dagruntime_dispatch_permits.py` and `tests/test_orch_reroute_confirmations.py`: deny the initial worker with `provider_unhealthy`, fail eight replacement confirmations, confirm the ninth, and assert one permit-backed replacement dispatch with no repeated or cooled-route probes. Cover a newly revoked route, lease conflict, failed exact-route identity check, disabled probing, a genuine empty pool, and cap deferral without opt-in. Verify defaults, planner/reviewer/escalation, and a first-pass success do not send extra confirmations.
- [x] 3.2 Implement the selector-local continuation in `verdict/orchestration/eligibility.py` and pass authority only from the ordinary reroute branch in `verdict/orchestration/runtime.py`. Emit `probe_budget_exhausted` only for a cap-limited miss; preserve true pool exhaustion and existing cooldown handling. Run the focused tests from tasks 1–3 plus `tests/test_admission.py`, `tests/test_orch_eligibility.py`, `tests/test_orch_runtime.py`, and `tests/test_orch_recovery.py` offline.
- [x] 3.3 Document the operator flag, independent limits, and stop reason in `docs/CONFIGURATION.md` and this change. Strict OpenSpec validation, ruff, mypy --strict, doc-link, proof-path, reachability, and DoD gates pass; the offline full suite passes (17,422 passed, 0 failures). The round-two OpenCodeReview of `4a060b74` completed (13/13 files, 41 reviewer calls, 0 failures); its seven findings are fixed and verified in `d78edb15`. No third cross-family review was run, per the operator's pause on new cross-model reviews.

## 4. Verify installed main

- [ ] (post-merge) 4.1 With separate operator authorization and an explicit probe budget, verify a real installed-main reroute spends the first batch, confirms a distinct deferred route, and sends only a permit-backed worker attempt. Verify the receipt digest with `verdict run-receipt`; a run that never enters continuation is not evidence for this check.
- [ ] (post-merge) 4.2 With the approved delivery scope, run #1460 on installed main, verify `COMPLETE` and the receipt, and capture the `verdict deliver` acceptance evidence. Record the installed SHA, commands, output, and independent confirmation. Keep #1460 blocked if acceptance does not pass; do not bypass review or delivery gates.
