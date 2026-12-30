# Tasks

## 1. Contract and probe

- [x] 1.1 Add `model_preflight.py` with the frozen contract, receipt binding, expiry and bounded probes. Verify: `tests/test_orchestration_model_preflight.py`.
- [x] 1.2 Add probe mechanisms for the OpenCode, ACP, Prime and direct gateway executors. Verify: `tests/test_orchestration_model_preflight_dispatch.py`.

## 2. Runtime

- [x] 2.1 Qualify before charging an attempt, exclude refused routes, stop on a rate limit and record both outcomes. Verify: `tests/test_orch_runtime.py`.
- [x] 2.2 Recheck after the slot wait and at the send boundary. Verify: `tests/test_orchestration_model_preflight_dispatch.py`.
- [x] 2.3 Share a probe in flight only within one executor instance. Verify: `test_concurrent_qualification_never_shares_proof_between_executors`.

## 3. Story budget

- [x] 3.1 Void the EXECUTE charge when every route was refused before dispatch. Verify: `tests/test_story_model_preflight_boundary.py`.

## 4. Live check

- [ ] (post-merge) 4.1 On installed main, confirm the gateway returns served-identity headers and that one real dispatch records a passing `preflight` event. Verify: `events.jsonl` of that run.
