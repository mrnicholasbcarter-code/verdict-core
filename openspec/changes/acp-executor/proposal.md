# An ACP worker executor selectable beside the existing one

## Why

Verdict drives its workers through one adapter per agent tool (ADR-053). The operator decided on
2026-11-28 to target the Agent Client Protocol (ACP) instead, with one executor and a profile per
agent (GitHub issue #1421, ADR-054). Slice 3 (#1425) delivered the asyncio ACP client. This change
is slice 4: the executor that calls the client, selectable by an option beside the existing
OpenCode executor. The existing executor stays the default until the ACP executor passes its live
check.

## What Changes

**`verdict/orchestration/acp_executor.py`** (new)

- `ACPExecutor.run(prompt, *, route_id, cwd, timeout_seconds, run_id, node_id)` implements the
  `WorkerExecutor` protocol. It signs a per-attempt worker assignment (`mint_assignment` bound to
  route, run and node), launches `opencode acp` in the node's worktree with a per-attempt config
  directory, drives one `run_turn` through the ACP client, maps the result to a `WorkerTerminal`
  per ADR-054 decision 6, reads back serve's receipts under the assignment digest, and reaps the
  whole process group on every path.
- The executor is not the default. `OpenCodeExecutor` remains `default=True` in the registry.

**`verdict/orchestration/harness.py`** (modified)

- Registers `ACPAdapter` under the name `"acp"` (executor label `"acp"`), not as the default.
- Imports `ACPExecutor` from `verdict.orchestration.acp_executor`.

## Capabilities

### New Capabilities

- `orchestration-acp-executor`: how Verdict runs a worker node through an ACP agent via `verdict
  serve`, selectable with `--executor acp`.

## Impact

`verdict/orchestration/acp_executor.py`, `verdict/orchestration/harness.py`,
`tests/test_acp_executor.py`. No CLI, schema, config or receipt change. Nothing in `verdict/`
routes through ACP by default; the adapter is registered but not default. No new dependency;
Python 3.10 compatible.

Invariants this touches (AGENTS.md): attempts are bounded (spend or empty pool ends BLOCKED /
FAIL_CLOSED, never a hang); review runs on a separate route; unknown is never healthy. Nothing
here authorises a route or admits a model.

## Evidence boundary

- **KNOWN:**
  - `ACPExecutor.run` matches the `WorkerExecutor` protocol signature (contracts.py:754); optional `run_id`/`node_id` are passed conditionally by `run_executor` exactly as the protocol describes.
  - `ACPAdapter.worker_executor(*, gateway, api_key, serve_url=None)` is accepted by `HarnessRegistry.executor_for` because it declares `serve_url` (harness.py:166-171), and all nine `HarnessCapability` facets are declared so `register` raises nothing (harness.py:114-119).
  - `gateway_origin` returns a `WorkerServeOrigin` because ACP workers send through `verdict serve`, not the gateway (contracts.py:806-906, serve-origin binding).
  - Every attempt is bounded: `run_turn` kills the process group on every path, matching the "never a hang" invariant (AGENTS.md, `test_orch_recovery.py::TestRecoveryBudget`).
  - All 31 unit tests pass against `tests/test_acp_executor.py` with `run_turn` mocked; no real agent, model, or network is involved.
- **INFERRED:**
  - The `worker_blocked:` error text format (`worker_blocked: <kind> <path>`) follows ADR-054 Decision 6 but the exact wording is chosen by this implementation, not specified in the ADR table.
  - The cancel-sent empty-turn stop reason is `"cancelled"` (Verdict's own cancel), matching the spec scenario in `openspec/changes/acp-executor/specs/orchestration-acp-executor/spec.md`.
- **NOT AVAILABLE:**
  - A live run through `verdict serve` with a real agent — that is the adapter's live check and runs post-merge (task 8).
  - Making ACP the default executor — a later change after the live check passes (ADR-054 Decision 10).

## Acceptance criteria

- `ACPExecutor` implements the `WorkerExecutor` protocol; registered under the name `acp`; default unchanged (`opencode`). Verified: `test_acp_registered_under_own_name_default_unchanged`, `test_acp_executor_implements_worker_executor_contract`.
- `run()` routes through `verdict serve` with `VERDICT_WORKER_ROUTE` and `VERDICT_WORKER_API_KEY` (the signed assignment) in the child env, plus `OPENCODE_DISABLE_MODELS_FETCH=1`, `OPENCODE_DISABLE_FREE_MODELS=1`, `OPENCODE_DISABLE_AUTOUPDATE=1`. Verified: `test_run_passes_expected_args_to_run_turn`.
- Per-attempt config isolation: `OPENCODE_CONFIG_DIR` points at a per-attempt temp dir removed on every path. Verified: `test_run_uses_per_attempt_config_isolation`, `test_no_process_left_on_success`.
- Permission rule follows ADR-054 Decision 5: `execute` allowed without a path rule; other kinds allowed only when every path resolves inside the worktree; no path rejected. Refused permission maps to `worker_blocked:`. Verified: `test_permission_rule_by_tool_kind`, `test_terminal_permission_refused`.
- Every row of ADR-054 Decision 6 mapped via the real `FailureIntelligence.classify`: timeout, stalled, worker_blocked, harness_configuration, no_final_answer, empty_output. Verified: `test_classifier_*_row` tests.
- Signed assignment, run id and node id reach the agent via `VERDICT_WORKER_API_KEY`. Verified: `test_sign_uses_injected_key_provider`, `test_run_passes_expected_args_to_run_turn`.
- No process left after success, failure, timeout or cancellation. Verified: `test_no_process_left_on_success`.
- Wiring: reachability gate passes with no baseline change. Gates: ruff, mypy strict, lint gates, OpenSpec validate all pass.
