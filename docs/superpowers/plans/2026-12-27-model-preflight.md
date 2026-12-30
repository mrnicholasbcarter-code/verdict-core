# Model Preflight Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to execute this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Qualify each coding route against the executor's actual structured tool contract before spending a worker attempt or applying a model response.

**Architecture:** Keep selection, budget and story controllers unchanged. Add an executor-local qualification boundary with a versioned receipt, reuse the tool-observation probe, and place it at the executor's single dispatch order point. Invalidate on the contract, route, readiness, or expiry; never turn the probe response into a repository change.

**Tech Stack:** Python 3.13, pytest, existing Verdict probe, selector, and executor injection seams.

**Spec:** `docs/superpowers/specs/2026-12-27-model-preflight-design.md`.

## Global Constraints

- Do not change repository governance, budgets, independent review, supplied merge permissions, production credentials or a story design.
- Probe latency/spend counts against the real route quota; no hidden free back channel or extra paid capacity.
- Never apply probe output, expose credentials, or persist raw prompts/responses.
- Do not bundle the 1591 feature nodes with this repair.

## Review Focus

- A probe can pass while the actual worker request cannot use it: require one comparable structured tool contract.
- A tool-less reply or input splitting can resemble success: require the tool call with valid arguments and match it to the schema/route.
- A worker reroute after a successful preflight can bypass the boundary: recheck at every route dispatch, not just node entry.
- A cache hit after a route or contract change can be stale: hash all contract inputs and enforce expiry under one single-flight sequence.
- A quality/validation failure is not a route-availability failure and must not become another charged worker retry.

---

### Task 1: Bound and prove a route's response contract

**Files:**
- Create: `verdict/orchestration/model_preflight.py`
- Test: `tests/test_orchestration_model_preflight.py`

**Interfaces:**
- Produces: `PreflightContract(operation: str, executor: str, mode: str, input_schema_digest: str, route_id: str, model_id: str)`, `PreflightResult(category, passed, evidence, route_id, observed_at, expires_at, retry_after)`, `PreflightReceipt` serialization bound to the full contract, and a `probe_route(contract, mechanism, clock) -> PreflightResult` helper.
- Reuses: existing probe input builders and safe error classes; the mechanism is injectable and no built-in mechanism makes a source write.

- [ ] **Step 1: Add failing strict-pass tests.** Given a successful fake probe that returns a paired tool call with valid arguments for the exact contract and route, `probe_route` returns passed with sanitized evidence and an expiry. Feed a well-typed three-field input `dependencies/attachments/return_schema`; assert these fields and the mode/route are bound in the digest. Change each independently and assert a different digest.
- [ ] **Step 2: Run the new tests and see missing behavior.** `pytest -q tests/test_orchestration_model_preflight.py`. It should fail because the module and contract do not exist.
- [ ] **Step 3: Implement the types, a versioned canonical digest (no identity/PII), internal single-flight and safe certification.** Build the real request via the mechanism from the contract (not merely a text instruction to return OK). Require the same response surface, tool name and valid arguments; fail closed on missing identity where that field is required, ambiguous identity, invalid schema, missing tool, cancelled/aborted response, exception/timeout, 429 or protocol errors. Keep quota backend errors fail-closed, map only bounded safe classification to the caller, and use the probe's retry hint without probing the next route inside a hard quota stop. Do not let result details/raw output reach logs.
- [ ] **Step 4: Add a table-driven failure suite and run targeted tests.** Cover tool-less success, malformed tool call, mismatched model, real 401/429, timeout/exceptions, expiry and concurrent checks of the same contract (one active probe, no cross-route cached pass); non-bool/floating clock cases and attempts to edit the receipt fail. `pytest -q tests/test_orchestration_model_preflight.py` must pass.
- [ ] **Step 5: Run the narrow static gate and commit only the new module, tests and plan/design doc.** Use the repository's pinned ruff invocation for these files; commit with `feat: qualify coding routes before dispatch`.

### Task 2: Put the gate in the live dispatch path, not the story controller

**Files:**
- Modify: `verdict/orchestration/executors.py` — `DirectGatewayExecutor.run/_run` and its fallback loop immediately before each real model request.
- Modify: `verdict/orchestration/executor_opencode.py` — `OpenCodeExecutor.run/_run` immediately before route/session dispatch, without changing permission policy or session allocation.
- Test: `tests/test_orchestration_model_preflight_dispatch.py`

**Interfaces:**
- Consumes: Task 1's qualification contract, receipt, probe and clock.
- Produces: an executor preflight seam receiving the exact selected route plus the normalized operation/mode/input schema, used by every executor dispatch path that can carry this structured coding contract. Planner/review are not silently broadened: any new preflight use there gets its own operation contract and corresponding test.

- [ ] **Step 1: Write a failing dispatch test through `DirectGatewayExecutor.run`.** A fake gateway rejects worker-shaped requests for the first route but accepts the probe; assert the work call occurs only after a matching pass, with one worker dispatch. In a second case the normalizer changes the input schema: assert the changed definition gets a new probe. A probe response does not alter the worktree. Inspect recorded dispatch order rather than raw requests.
- [ ] **Step 2: Run the test and observe `snapshot_before_any_probe`.** `pytest -q tests/test_orchestration_model_preflight_dispatch.py -k route_contract`. It must fail because the current worker request precedes all probes.
- [ ] **Step 3: Inject the seam at `run/_run` and the existing route fallback point, including `OpenCodeExecutor`'s own dispatch surface.** Account for the exact response mode, route and schema before each dispatch (not merely node entry). On a route error or a model reroute, invalidate and re-evaluate before choosing the next route; at cache expiry, requalify before issuing a new worker request. Route preflight refusals do not invoke or debit a worker attempt. If no route qualifies, finish before dispatch. Keep selector order, rate-limit behavior, cooldowns, sandbox and session policy.
- [ ] **Step 4: Test a hard 429 reset, a prior-pass reroute, in-flight expiry and a cancellation.** Waiting on a reset is not an eligible replacement; a verification failure must preserve the existing bounded implementation path. Exercise the real protocol adapter with a fake endpoint to ensure normalization changes the contract input hash. `pytest -q tests/test_orchestration_model_preflight_dispatch.py tests/test_orchestration_model_preflight.py tests/test_direct_gateway_executor.py tests/test_executor_opencode_sandbox_gate.py` must pass.
- [ ] **Step 5: Commit the executor integration:** `fix: gate coding dispatch on route usability`.

### Task 3: Prove fail-closed recovery and finish the delivery checks

**Files:**
- Test: `tests/test_story_model_preflight_boundary.py`
- Review: the final changed files, the full repository gates, and a fresh independent review.

**Interfaces:**
- Consumes: existing Execute/Block/ledger seams and Task 2's pre-dispatch refusal.
- Produces: evidence that no failed routed probe consumes a worker attempt or validates a node while prior successful work remains resumable.

- [ ] **Step 1: Write a failing boundary test.** Inject an executor preflight refusal for the selected route; run the same execute/controller seam used by production. Assert state becomes `BLOCKED`, `execute` has not increased, no worktree files change, and an existing validated checkpoint is unchanged. Use a real result from the Task 2 executor rather than duplicating its logic.
- [ ] **Step 2: Run the boundary test and observe the changed-budget or successful-transition legacy behavior.** `pytest -q tests/test_story_model_preflight_boundary.py`. It must fail before a Task-2 pre-dispatch path is present.
- [ ] **Step 3: Wire only the classification needed to preserve the charge boundary and error reason.** Preserve the rest of the lifecycle and all current ceilings. Do not add a new story event or approval. If the existing loop requires a production change, it is limited to recognizing the executor's typed pre-dispatch result and preserving the budget.
- [ ] **Step 4: Verify the boundary and repository suite.** Run `pytest tests/test_story_model_preflight_boundary.py tests/test_orchestration_model_preflight*.py` and the repository pytest gate. Report every unrelated failure separately, with no broader source changes. Run the repository's pinned compile/ruff/type/OpenSpec checks on the patch; inspect the diff for credential leakage, a direct write from a probe, or a changed merge/budget gate.
- [ ] **Step 5: Obtain and record one fresh independent review on the immutable patch, verify all required CI checks green, then follow existing authorized delivery controls and durable closeout.** Do not install until the installed-main head and package provenance are verified. The blocked #1591 stays untouched until this repair is delivered and separately eligible to resume.

## Self-review and handoff

One implementation unit, with a no-spend serial check on route qualification before a worker attempt. No occurrence of a reviewer, a planner, or a feature node in this repair scope. Each failure class in the five Review Focus lines has an owning test. No new implementation touchpoint is needed outside Task 2's dispatch boundary; lifecycle behavior remains a tested invariant in Task 3.
