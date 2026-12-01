# Spec Delta

## ADDED Requirements

### Requirement: One ACP worker run returns a WorkerTerminal

The ACP executor SHALL run one task on one exact route through one ACP agent, as one awaitable
`run(prompt, *, route_id, cwd, timeout_seconds, run_id, node_id)` call returning a `WorkerTerminal`.
It SHALL sign a per-attempt worker assignment bound to route, run and node; launch the agent in the
node's worktree with a per-attempt config directory whose `OPENCODE_CONFIG_DIR` points at it; drive
one `run_turn` through the ACP client with `config={"model": route_id}`; map the result to a
`WorkerTerminal` per the decision-6 table; read serve's receipts under the assignment digest; and
reap the whole process group on every path. The child environment SHALL include
`OPENCODE_DISABLE_MODELS_FETCH=1`, `OPENCODE_DISABLE_FREE_MODELS=1` and
`OPENCODE_DISABLE_AUTOUPDATE=1`, and SHALL NOT contain the serve token or any provider credential.

#### Scenario: a successful turn

- **WHEN** the agent answers `end_turn` with message text
- **THEN** the terminal is ok, `output` is the text, `stop_reason` is `end_turn`, `harness` is
  `acp`, and `worker_assignment` names the assignment digest and serve's receipts

#### Scenario: an empty turn

- **WHEN** the turn ends `end_turn` with no message text and no tool call
- **THEN** the terminal is ok with empty `output` (the empty_output rule fails it at recovery)

#### Scenario: the executor's own deadline passes

- **WHEN** no stop reason arrives within `timeout_seconds`
- **THEN** the terminal is not ok, `error` is `timeout: the attempt deadline passed`,
  `status_code` is `None`, `retry_after_seconds` is `None`, `stop_reason` is `timeout`

#### Scenario: a refused permission

- **WHEN** the permission rule rejects a tool-call request
- **THEN** the terminal's error begins with `worker_blocked:` and the classifier maps it to
  `worker_blocked` / `CORRECT_IMPLEMENTATION` with cooldown 0

#### Scenario: a refused assignment

- **WHEN** serve's receipts show no request under the assignment after a refusal-status failure
- **THEN** the terminal's error begins with `harness_configuration:` and the classifier maps it to
  `harness_configuration` / `BLOCK` with cooldown 0

### Requirement: The agent's config is written before it starts

Before it launches the agent, the ACP executor SHALL write the per-attempt config directory with
the OpenCode executor's own writers (`_write_attempt_config`, `_write_task_file`), not a copy of
them: `opencode.json` names the `verdict` provider at the serve origin, pins the assigned route
and refers to the key by its environment variable name only, and it lists the task file, which
holds the task text. `session/prompt` SHALL carry the OpenCode executor's `TASK_PROMPT`, so the
task text reaches the model once. A write that fails SHALL end the attempt as
`OpenCodeExecutor._run` ends it, with an error that starts `config_write_failed:`, and nothing
launched.

#### Scenario: the agent finds its config

- **WHEN** an attempt launches the agent for a route
- **THEN** `OPENCODE_CONFIG_DIR` holds `opencode.json` naming that route under the `verdict`
  provider with `apiKey` `{env:VERDICT_WORKER_API_KEY}`, and the task file it lists holds the
  task; no file in the directory holds the assignment value

#### Scenario: the config cannot be written

- **WHEN** the config or the task file cannot be written
- **THEN** the terminal is not ok, its error starts `config_write_failed:`, and no agent is
  started

### Requirement: The executor is registered but not the default

The harness registry SHALL hold an `ACPAdapter` under the name `acp` whose `worker_executor`
returns an `ACPExecutor`. `OpenCodeExecutor` SHALL remain `default=True`.

#### Scenario: selecting the ACP executor

- **WHEN** the registry is asked for the adapter named `acp`
- **THEN** it returns the `ACPAdapter`, and `DEFAULT_REGISTRY.default_name()` is still `opencode`

### Requirement: Permission requests are answered by tool kind

The executor's permission rule SHALL allow `execute` (shell) without a path rule, and SHALL allow
every other kind only when at least one path is named and every path, resolved with `realpath`, is
inside the node's worktree. A request with no path SHALL be rejected.

#### Scenario: shell is allowed

- **WHEN** a request has `kind == "execute"` and no locations
- **THEN** the rule allows it

#### Scenario: edit inside the worktree is allowed

- **WHEN** a request has `kind == "edit"` and a location inside the worktree
- **THEN** the rule allows it

#### Scenario: edit outside the worktree is rejected

- **WHEN** a request has `kind == "edit"` and a location outside the worktree
- **THEN** the rule rejects it

#### Scenario: no path is rejected

- **WHEN** a request has `kind == "edit"` and no locations
- **THEN** the rule rejects it
