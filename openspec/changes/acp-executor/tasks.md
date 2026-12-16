# Tasks: the ACP worker executor

## 1. Executor module

Verification: `uv run python -m pytest -q tests/test_acp_executor.py` is green, `uv run --frozen
ruff check verdict/orchestration/acp_executor.py tests/test_acp_executor.py` exits 0,
`uv run --frozen mypy verdict/orchestration/acp_executor.py --strict` is clean, and
`uv run python scripts/check_reachability.py --ratchet-base origin/main` reports 0 NEW.

- [x] 1.1 `ACPExecutor` implements the `WorkerExecutor` protocol: `run` is an async coroutine
  with signature `(prompt, *, route_id, cwd, timeout_seconds, run_id, node_id)`. Verify:
  `test_acp_executor_implements_worker_executor_contract`.
- [x] 1.2 The executor is registered under the name `acp` beside the existing adapter; the
  default executor is unchanged (`opencode`). Verify:
  `test_acp_registered_under_own_name_default_unchanged`.
- [x] 1.3 The `ACPAdapter` builds an `ACPExecutor` and reports `gateway_origin` as the serve
  origin. Verify: `test_acp_adapter_produces_acp_executor`.
- [x] 1.4 Capabilities advertise `WORKER_LAUNCH` as `SUPPORTED`. Verify:
  `test_acp_capabilities_report_worker_launch`.
- [x] 1.5 `run()` routes through `verdict serve` (provider `verdict`, `VERDICT_WORKER_ROUTE` set,
  `OPENCODE_DISABLE_MODELS_FETCH=1`, `OPENCODE_DISABLE_FREE_MODELS=1`,
  `OPENCODE_DISABLE_AUTOUPDATE=1` in the child env). Verify:
  `test_run_passes_expected_args_to_run_turn`.
- [x] 1.6 Per-attempt config isolation: `OPENCODE_CONFIG_DIR` points at a per-attempt temp dir
  that is removed on every path. Verify: `test_run_uses_per_attempt_config_isolation`,
  `test_no_process_left_on_success`.
- [x] 1.7 Every terminal carries `harness="acp"`. Verify: `test_run_marks_harness_acp`.

## 2. Signed assignment

- [x] 2.1 No assignment without a run id and a node id; planner calls (no node) are refused.
  Verify: `test_sign_requires_run_id_and_node_id`.
- [x] 2.2 The injected `key_provider` is used; the assignment is a JWS naming route, run and node.
  Verify: `test_sign_uses_injected_key_provider`.
- [x] 2.3 A key-provider failure (`AssignmentError`) becomes `_UnsignableError` and nothing is
  launched. Verify: `test_sign_raises_when_key_unavailable`.

## 3. Permission rule (ADR-054 decision 5)

- [x] 3.1 `execute` (shell) is allowed without a path rule. Verify:
  `test_permission_rule_allows_execute_without_path_rule`.
- [x] 3.2 Non-execute kinds are allowed only when every path (from `locations` and `rawInput`)
  resolves inside the worktree; a request with no path is rejected. Verify:
  `test_permission_rule_by_tool_kind`.

## 4. Terminal mapping (ADR-054 decision 6)

- [x] 4.1 `end_turn` with text → ok, output is the text, usage from the agent. Verify:
  `test_terminal_end_turn_with_text_is_ok`.
- [x] 4.2 An empty `end_turn` is not a success (empty_output). Verify:
  `test_terminal_empty_output_is_not_success`.
- [x] 4.3 Verdict's own deadline → `timeout`, no status, no retry-after. Verify:
  `test_terminal_timeout_no_status_no_retry_after`.
- [x] 4.4 Cancelled → not ok, stop reason `cancelled`, no status. Verify:
  `test_terminal_cancelled`.
- [x] 4.5 SPAWN → `worker_error: acp kind=spawn_failed <message>`, no status. Verify:
  `test_terminal_spawn_failed`.
- [x] 4.6 JSON-RPC error → `worker_error: acp kind=rpc_error`. Verify:
  `test_terminal_rpc_error_with_status`.
- [x] 4.7 `agent_exited` → `worker_error: acp kind=early_exit exit_code=<int>`. Verify:
  `test_terminal_agent_exited`.
- [x] 4.8 Malformed result → `worker_error: acp kind=malformed`. Verify:
  `test_terminal_malformed_result`.
- [x] 4.9 Cancel sent with empty output → ok=True, stop_reason `cancelled`. Verify:
  `test_terminal_cancel_sent_but_empty`.
- [x] 4.10 Cancel sent with output → not ok, `cancelled: no final answer`. Verify:
  `test_terminal_cancel_sent_with_output`.

## 5. Classifier integration (decision 6 rows via `FailureIntelligence.classify`)

- [x] 5.1 Timeout row: category `timeout`, action `REROUTE`, scope `route`, cooldown 120s.
  Verify: `test_classifier_timeout_row`.
- [x] 5.2 Stalled row: category `stalled`, action `REROUTE`, scope `route`. Verify:
  `test_classifier_stalled_row`.
- [x] 5.3 Worker-blocked row: category `worker_blocked`, action `CORRECT_IMPLEMENTATION`,
  scope `none`, cooldown 0. Verify: `test_classifier_worker_blocked_row`.
- [x] 5.4 Harness-configuration row: category `harness_configuration`, action `BLOCK`, scope
  `none`, cooldown 0. Verify: `test_classifier_harness_configuration_row`.
- [x] 5.5 No-final-answer row: category `no_final_answer`, action `REROUTE`, scope `route`,
  cooldown 300s. Verify: `test_classifier_no_final_answer_row`.
- [x] 5.6 Empty-output row: category `empty_output`, action `REROUTE`, scope `route`,
  cooldown 300s. Verify: `test_classifier_empty_output_row`.

## 6. No leftover processes

- [x] 6.1 On success, failure, timeout or cancellation, the per-attempt directory is removed and
  no process is left. Verify: `test_no_process_left_on_success` (the client also asserts process
  reaping in `tests/test_acp_client.py`).

## 7. Gates

Verification: `uv run ruff check verdict/orchestration/acp_executor.py tests/test_acp_executor.py`
and `uv run ruff format --check verdict/orchestration/acp_executor.py tests/test_acp_executor.py`
pass; `uv run mypy verdict/orchestration/acp_executor.py --strict` is clean;
`uv run python scripts/check_reachability.py --ratchet-base origin/main` reports 0 NEW;
`uv run python scripts/check_lint_gates.py` passes.

- [x] 7.1 ruff check passes on the changed files.
- [x] 7.2 ruff format --check passes on the changed files.
- [x] 7.3 mypy --strict passes on `verdict/orchestration/acp_executor.py`.
- [x] 7.4 `scripts/check_lint_gates.py` passes (reachability ratchet, vendored validator,
  OpenSpec tasks).
- [x] 7.5 OpenSpec validate passes for this change.

## 8. Live check (post-merge)

Verification/test: operator runs `verdict orchestrate --executor acp` on installed main; raw output
shows an edit landing, the served model verified by serve, token counts in the receipt, and a
write outside the worktree refused.

- [ ] (post-merge) Run `verdict orchestrate` with `--executor acp` on installed main: an edit
  lands, the served model is verified by serve, token counts are in the receipt, a write outside
  the worktree is refused.

## 9. Per-attempt agent config (#1443)

Verification: `uv run --frozen python -m pytest -q tests/test_acp_executor.py
tests/test_acp_client.py tests/test_opencode_executor.py` is green; the fake agent's
`config-check` mode exits before `initialize` unless `OPENCODE_CONFIG_DIR` holds `opencode.json`
naming the assigned route and the task file it lists, and unless `VERDICT_WORKER_API_KEY` is set
and non-empty, so its check that no file holds the key value cannot be skipped.

- [x] 9.1 Before launch, `run()` writes `opencode.json` and the task file into the per-attempt
  config directory with the OpenCode executor's `_write_attempt_config` and `_write_task_file`
  (no second copy); the key is referenced as `{env:VERDICT_WORKER_API_KEY}` only, and
  `session/prompt` carries `TASK_PROMPT` so the task text reaches the model once. Verify:
  `test_run_writes_the_attempt_config_a_real_agent_needs`, and
  `test_fake_agent_config_check_fails_without_the_assignment` (the check fails with the key
  missing or empty).
- [x] 9.2 A directory, config or task file that cannot be written ends the attempt
  `config_write_failed: ...` before anything is launched, as in `OpenCodeExecutor._run`, and the
  per-attempt directory, partial files and all, is removed. Verify:
  `test_run_fails_closed_when_the_attempt_config_cannot_be_written`, one case per step: the
  directory cannot be created, `opencode.json` fails after a partial write, the task file cannot
  be encoded after `opencode.json` was written; each case checks the real directory the executor
  made is gone.
- [ ] (post-merge) Run `verdict orchestrate --executor acp` on installed main with `verdict serve`
  up: the agent reaches serve through the `verdict` provider, and serve's receipt for the
  attempt's assignment digest shows the assigned route.

## 10. Review findings (#1443)

Verification: `uv run --frozen python -m pytest -q tests/test_acp_executor.py
tests/test_acp_client.py tests/test_opencode_executor.py -n 2` is green.

- [x] 10.1 The permission rule reads the tool kind, every `locations` entry and every `rawInput`
  path field (`path`, `paths`, `filePath`, `file_path`, ... at any depth) both at the top level
  and under `toolCall`, approves only when every path is inside the worktree, and rejects a shape
  it does not recognise or kinds that disagree. Verify:
  `test_permission_rule_checks_nested_raw_input_paths`,
  `test_permission_rule_checks_top_level_and_nested_paths_together`,
  `test_permission_rule_checks_every_path_field_in_raw_input`,
  `test_permission_rule_fails_closed_on_unrecognised_shapes`,
  `test_permission_rule_rejects_conflicting_kinds`.
- [x] 10.2 The agent's output and the refused-permission diagnostic pass through the attempt's
  secret scrubber before they reach the terminal result. Verify:
  `test_run_scrubs_the_assignment_from_output_and_permission_diagnostics`.
- [x] 10.3 A turn whose cancel came from the idle bound is `stalled`, checked before the generic
  client failures, so an agent that ignores the idle cancel is not reported as an attempt
  deadline. Verify: `test_classifier_idle_cancel_the_agent_ignored_is_stalled_not_a_deadline`,
  `test_run_real_agent_silent_past_the_idle_bound_is_stalled`.
- [x] 10.4 The model is selected with the value `verdict/<route>` (ADR-054 decision 3); the fake
  agent advertises and accepts only that form. Verify: `test_run_real_agent_success`,
  `test_run_passes_expected_args_to_run_turn`.
- [x] 10.5 A stop reason outside ACP's list becomes `unknown` in the terminal, so agent text cannot
  carry a secret or claim a Verdict label there. Verify:
  `test_run_scrubs_the_assignment_from_output_and_permission_diagnostics`,
  `test_run_never_copies_an_agent_stop_reason_it_does_not_know`,
  `test_map_result_replaces_a_stop_reason_acp_does_not_define`,
  `test_map_result_keeps_the_acp_stop_reasons`.
- [x] 10.6 The permission rule checks `toolCall`, `kind`, `locations` and `rawInput` for presence,
  then type: an explicit `null` is rejected. Verify: `test_permission_rule_rejects_explicit_nulls`.
- [x] 10.7 Verdict's own cancel decides the result before a refusal: a permission request still
  pending when Verdict cancelled is not `worker_blocked`. Verify:
  `test_verdicts_own_cancel_comes_before_a_permission_it_cancelled`.

## 11. Review findings, second round (#1443)

- [x] 11.1 A caller cancel decides before the client's failure, as the idle cancel does: an agent
  that ignores `session/cancel`, exits or writes a malformed line after it gives `cancelled`, not an
  attempt deadline or a worker error. Verify:
  `test_caller_cancel_the_agent_ignored_is_cancelled_not_a_client_failure`.
- [x] 11.2 Only the rule's own decision is a refusal: a request answered `cancelled` because the
  prompt result arrived first has no decision and is not `worker_blocked`. Verify:
  `test_a_permission_cancelled_when_the_prompt_ended_is_not_a_refusal`,
  `test_a_rule_refusal_is_still_worker_blocked_without_a_cancel`.
- [x] 11.3 A path with an embedded NUL is rejected during collection instead of raising in
  `realpath`. Verify: `test_permission_rule_denies_a_path_with_an_embedded_nul`.
- [x] 11.4 Only an absent stop reason is not `unknown`; the empty string and any other value outside
  ACP's list become `unknown`. Verify:
  `test_a_stop_reason_outside_the_allowlist_is_unknown_even_when_empty`.

## 12. Review findings, third round (#1443)

- [x] 12.1 A refusal the rule recorded outranks a later agent exit, malformed line or protocol
  error; Verdict's own deadline still comes first. Verify:
  `test_a_recorded_refusal_outranks_a_later_agent_failure`,
  `test_the_attempt_deadline_outranks_a_recorded_refusal`.
- [x] 12.2 A path the file system encoding cannot encode (a lone surrogate) is rejected during
  collection instead of raising in `realpath`. Verify:
  `test_permission_rule_denies_a_path_that_cannot_be_encoded`.

## 13. Review findings on the re-cut without process shutdown (#1443)

Process shutdown and group signalling are #1452; these tasks do not change them.

- [x] 13.1 Verdict's own deadline outranks whatever the agent answers after its `session/cancel`
  (an invalid prompt result, a JSON-RPC error, an exit or a malformed line), with or without a
  refusal recorded before it: the client reports the deadline before it validates the prompt
  result, and the executor maps the turn to a timeout. Verify:
  `tests/test_acp_executor.py::test_the_attempt_deadline_outranks_whatever_the_agent_answered_after_it`,
  `tests/test_acp_client.py::test_timeout_cause_survives_cancel_teardown`.
- [x] 13.2 End to end through a real fake agent: a refused edit, then the deadline, then an
  invalid prompt result is a timeout, not `worker_blocked` or a protocol error. Verify:
  `tests/test_acp_executor.py::test_a_real_agent_refused_then_cut_at_the_deadline_is_a_deadline_result`.
- [x] 13.3 The `rawInput` depth limit is documented as fail-closed and tested at the boundary:
  eight levels are read, nine are refused, with or without a path there. Verify:
  `tests/test_acp_executor.py::test_permission_rule_raw_input_depth_limit_is_fail_closed_at_the_boundary`.
- [x] 13.4 The fake agent's config-check test signals the agent's group only while the agent is
  unreaped (when its bounded wait timed out), never after `communicate()` reaped it. Verify:
  `tests/test_acp_executor.py::test_fake_agent_config_check_fails_without_the_assignment`.
- [x] 13.5 The design says what "caller cancel" means: the `cancel` event passed to `run_turn`, not
  cancelling the task, which propagates `asyncio.CancelledError` with no `WorkerTerminal`.

## 14. Review findings on the re-cut, round 1 (#1443)

Process shutdown and group signalling are #1452; these tasks do not change them.

- [x] 14.1 The terminal output and every diagnostic go through the client's `scrub_text`, the
  recording's scrubber: one function, not two. Verify:
  `tests/test_acp_executor.py::test_terminal_output_and_diagnostics_use_the_transcript_scrubber`.
- [x] 14.2 After a deadline cancel, a prompt reply of any shape (`null`, a scalar, an array, an
  object without `stopReason`) is the deadline, not a protocol failure. Verify:
  `tests/test_acp_client.py::test_the_deadline_survives_any_result_shape_after_its_cancel`.
- [x] 14.3 Only messages from the agent restart the idle bound; a permission rule finishing does
  not. Verify: `tests/test_acp_client.py::test_a_rule_finishing_does_not_restart_the_idle_bound`.
- [x] 14.4 The end-to-end deadline test asserts its milestones (the rule's refusal and the agent's
  reply after the cancel), so it cannot pass by the cancel grace running out. Verify:
  `tests/test_acp_executor.py::test_a_real_agent_refused_then_cut_at_the_deadline_is_a_deadline_result`.
- [x] 14.5 The success test starts the fake agent on the other advertised model, so it passes
  only if `session/set_config_option` is sent. Verify:
  `tests/test_acp_executor.py::test_run_real_agent_success`.
- [x] 14.6 The setup idle test cancels and awaits its gate task in a `finally`. Verify:
  `tests/test_acp_client.py::test_the_idle_bound_does_not_run_during_setup`.
- [x] 14.7 The refusal-precedence test covers a protocol error after the refusal. Verify:
  `tests/test_acp_executor.py::test_a_recorded_refusal_outranks_a_later_agent_failure`.

## 15. Review follow-ups 13, 16, 19 and 21 (#1443)

Process shutdown and group signalling are #1452; these tasks do not change them.

- [x] 15.1 A spawn that fails with any error, not only `OSError`, after the caller cancelled leaves
  `CancelledError` to propagate (item 13). Verify:
  `tests/test_acp_client.py::test_a_non_oserror_from_spawn_during_cancel_keeps_the_cancellation`.
- [x] 15.2 No `FAKE_ACP_*` variable reaches the agent from the parent's environment or from the
  executor's base environment, and production code adds nothing past the allowlist: the fake
  agent's test hooks ride on its command line (item 16). Verify:
  `tests/test_acp_executor.py::test_ambient_fake_acp_variables_do_not_reach_the_child`,
  `tests/test_acp_executor.py::test_a_fake_acp_variable_in_the_base_env_is_stripped_by_the_allowlist`.
- [x] 15.3 A terminal reports the wall-clock time the attempt took, not 0.0 or the deadline
  (item 19). Verify: `tests/test_acp_executor.py::test_terminal_duration_is_real_elapsed_time`,
  `tests/test_acp_executor.py::test_duration_is_real_elapsed_time_on_cancel_and_error_terminals`.
- [x] 15.4 The permission rule rejects a kind outside the ten ACP v1 `ToolKind` values and judges a
  request without a kind like `other` (item 21). Verify:
  `tests/test_acp_executor.py::test_acp_tool_kinds_match_the_acp_v1_schema`,
  `tests/test_acp_executor.py::test_permission_rule_rejects_a_kind_outside_the_acp_enum`,
  `tests/test_acp_executor.py::test_permission_rule_without_a_kind_falls_through_to_the_path_check`.
- [x] 15.5 An ok terminal and a deadline terminal each report the attempt's wall-clock time: the
  ok-terminal test gives the fake agent its pid file (without it the agent exited before
  `initialize`) and asserts an ok `end_turn` terminal, and a `deaf` agent cut at a 0.5 s deadline
  reports more than the deadline (the cancel grace included). Verify:
  `tests/test_acp_executor.py::test_terminal_duration_is_real_elapsed_time`,
  `tests/test_acp_executor.py::test_a_deadline_terminal_reports_the_elapsed_time_not_the_deadline`.
- [x] 15.6 The ambient and base-env `FAKE_ACP_*` tests assert the agent was started and left early
  (`acp kind=early_exit`), so they cannot pass on a run that failed before the spawn. Verify:
  `tests/test_acp_executor.py::test_ambient_fake_acp_variables_do_not_reach_the_child`,
  `tests/test_acp_executor.py::test_a_fake_acp_variable_in_the_base_env_is_stripped_by_the_allowlist`.
- [x] 15.7 `_map_result` writes no placeholder duration; `run` sets every terminal's duration.
