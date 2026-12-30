# Tasks

## 1. Contract and probe

- [x] 1.1 Add `model_preflight.py` with the frozen contract, receipt binding, expiry and bounded probes. Verify: `tests/test_orchestration_model_preflight.py`.
- [x] 1.2 Add probe mechanisms for the OpenCode, ACP, Prime and direct gateway executors. Verify: `tests/test_orchestration_model_preflight_dispatch.py`.

## 2. Runtime

- [x] 2.1 Qualify before charging an attempt, exclude refused routes, stop on a rate limit and record both outcomes. Verify: `tests/test_orch_runtime.py`.
- [x] 2.2 Recheck after the slot wait and at the send boundary. Verify: `tests/test_orchestration_model_preflight_dispatch.py`.
- [x] 2.3 Share a probe in flight only within one executor instance. Verify: `test_concurrent_qualification_never_shares_proof_between_executors`.
- [x] 2.4 Sign the serve probes and report setup faults separately. Verify: `test_the_probe_reaches_the_selected_route_through_the_real_serve_app`, `test_a_missing_signing_key_is_a_setup_fault_not_a_route_failure`.
- [x] 2.5 Renew expired proof on the same route. Verify: `test_proof_that_expires_in_the_slot_queue_is_renewed_on_the_same_route`.
- [x] 2.6 Hold every probe to the gateway the run is bound to. Verify: `test_a_route_probe_never_reaches_a_gateway_the_run_is_not_bound_to`, `test_prime_never_probes_an_address_the_dispatch_check_did_not_approve`.

## 3. Story budget

- [x] 3.1 Void the EXECUTE charge when every route was refused before dispatch. Verify: `tests/test_story_model_preflight_boundary.py`.
- [x] 3.2 Keep the charge when any worker ran. Verify: `test_receipt_says_preflight_refused_only_when_no_worker_ran`.

## 4. Live check

- [ ] (post-merge) 4.1 On installed main, confirm the gateway returns served-identity headers and that one real dispatch records a passing `preflight` event. Verify: `events.jsonl` of that run.
