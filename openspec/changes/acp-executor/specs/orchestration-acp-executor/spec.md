# Spec Delta

## ADDED Requirements

### Requirement: One ACP worker run returns a WorkerTerminal

The ACP executor SHALL run one task on one exact route through one ACP agent, as one awaitable
`run(prompt, *, route_id, cwd, timeout_seconds, run_id, node_id)` call returning a `WorkerTerminal`.
It SHALL sign a per-attempt worker assignment bound to route, run and node; launch the agent in the
node's worktree with a per-attempt config directory whose `OPENCODE_CONFIG_DIR` points at it; drive
one `run_turn` through the ACP client with `config={"model": "verdict/<route_id>"}` (ADR-054
decision 3: the per-attempt config offers each model as `verdict/<route>`); map the result to a
`WorkerTerminal` per the decision-6 table; read serve's receipts under the assignment digest; and
reap the whole process group on every path. In that mapping the order SHALL be: Verdict's own deadline,
idle bound or caller cancel first; then a refusal the permission rule recorded; then what the agent
did (its exit, a malformed line, a JSON-RPC or protocol error, its stop reason). When
Verdict cancelled the turn for its idle bound or its caller, that local origin SHALL decide before
any failure the client reports afterwards (a cancel timeout, an exit, a malformed line). Only the
rule's own decision SHALL count as a refusal: a permission request the client answered `cancelled`
without a decision (Verdict cancelled, or the prompt result arrived first) SHALL NOT. The terminal's
stop reason SHALL be one ACP defines (`end_turn`, `max_tokens`, `max_turn_requests`, `refusal`,
`cancelled`), a Verdict label, or `unknown` for any other value the agent sent, the empty string
included; only an absent stop reason is not `unknown`. The child environment SHALL include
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

#### Scenario: the model is selected as verdict/<route>

- **WHEN** an attempt drives a turn for a route
- **THEN** the client sets the `model` config option to `verdict/<route>`, never the bare route id

#### Scenario: the agent echoes its assignment

- **WHEN** the agent's answer, or the path of a permission request the rule refused, contains the
  attempt's assignment or another value the attempt holds as a secret
- **THEN** the terminal's `output` and `error` contain `[REDACTED]` in its place and never the value

#### Scenario: the terminal uses the recording's scrubber

- **WHEN** the agent's answer, or the path of a permission request the rule refused, contains a
  credential the attempt never held as a literal (a provider key such as `sk-...`, a bearer
  token, an `api_key=` or `access_token=` value), and the agent reports a stop reason that looks
  like one
- **THEN** the terminal's `output` and `error` go through the same scrubber as the client's
  recording, so none of them appears, and the stop reason is recorded as `unknown`

#### Scenario: an agent that ignores the idle cancel

- **WHEN** the idle bound passes, the client sends `session/cancel`, and the agent ignores it until
  the cancel grace ends
- **THEN** the terminal is `stalled` (error starts `stalled:`, classifier `stalled`), not an attempt
  deadline: the local idle reason is checked before the client's failure

#### Scenario: a refusal the rule recorded outranks a later agent failure

- **WHEN** the rule refused a permission request, and the agent then exits or writes a malformed
  line
- **THEN** the terminal is `worker_blocked:`, not a worker error; Verdict's own deadline still comes
  before the refusal

#### Scenario: the caller cancels and the agent ignores the cancel

- **WHEN** the caller cancels the turn, the client sends `session/cancel`, and the agent ignores it
  until the cancel grace ends (or exits, or writes a malformed line)
- **THEN** the terminal is `cancelled` (error starts `cancelled:`), not an attempt deadline or a
  worker error: the local cancel reason is checked before the client's failure

#### Scenario: the prompt result arrives while a permission request is pending

- **WHEN** the agent answers the prompt while the rule has not decided a permission request, so the
  client answers it `cancelled` without sending `session/cancel`
- **THEN** the record carries no rule decision and the terminal is not `worker_blocked:`

#### Scenario: Verdict cancels while a permission request is pending

- **WHEN** Verdict cancels the turn (idle bound or caller) while a permission request is still
  pending, so the client answers it `cancelled` and records it as not allowed
- **THEN** the terminal is `stalled` (idle) or `cancelled` (caller), not `worker_blocked:`

#### Scenario: a stop reason ACP does not define

- **WHEN** the agent ends the turn with a stop reason outside ACP's list, for example one that
  names a Verdict label, holds the assignment, or is the empty string
- **THEN** the terminal's stop reason is `unknown`, and the agent's value appears nowhere in it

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

- **WHEN** the per-attempt directory cannot be created, or `opencode.json` or the task file cannot
  be written (also after a partial write)
- **THEN** the terminal is not ok, its error starts `config_write_failed:`, no agent is started,
  and the per-attempt directory the executor made is removed

### Requirement: The executor is registered but not the default

The harness registry SHALL hold an `ACPAdapter` under the name `acp` whose `worker_executor`
returns an `ACPExecutor`. `OpenCodeExecutor` SHALL remain `default=True`.

#### Scenario: selecting the ACP executor

- **WHEN** the registry is asked for the adapter named `acp`
- **THEN** it returns the `ACPAdapter`, and `DEFAULT_REGISTRY.default_name()` is still `opencode`

### Requirement: Permission requests are answered by tool kind

The executor's permission rule SHALL allow `execute` (shell) without a path rule, and SHALL allow
every other kind only when at least one path is named and every path, resolved with `realpath`, is
inside the node's worktree. A request with no path SHALL be rejected. A kind outside the ten ACP v1
`ToolKind` values (`read`, `edit`, `delete`, `move`, `search`, `execute`, `think`, `fetch`,
`switch_mode`, `other`) SHALL be rejected wherever its paths point, and a request that names no kind
SHALL be judged like `other`, the ACP default. The rule SHALL read the tool
details both at the top level of the request and under `toolCall`, where ACP sends them: the kind,
every `locations` entry and every `rawInput` path field (`path`, `paths`, `filePath`, `file_path`
and the like, down to a depth limit). The walk through `rawInput` SHALL be bounded and fail closed:
a value nested more than eight objects or lists below `rawInput` SHALL make the rule reject the
request, even when that branch holds no path; a path field's own value does not count as a level.
Each of `toolCall`, `kind`, `locations` and `rawInput` SHALL be checked
for presence, then type: an explicit `null` is a value of the wrong type, not an omitted field. A
request whose shape the rule does not recognise (a `toolCall` that is not an object, a kind that is
not a string, kinds that disagree, a malformed location or path field, any of them `null`) SHALL be
rejected. A path SHALL be a non-empty string that `os.fsencode` can encode (no lone surrogate)
and that holds no NUL byte; any other path value SHALL make the
rule reject the request rather than raise, so the client answers a refusal instead of failing the
turn with a callback error.

#### Scenario: a kind outside the ACP enum is rejected

- **WHEN** a request names a path inside the worktree and a kind the ACP v1 `ToolKind` enum does not
  define (for example `teleport`, `Edit` or a custom `_`-prefixed kind)
- **THEN** the rule rejects it

#### Scenario: a request without a kind is judged like other

- **WHEN** a request names no kind and a path inside the worktree, and another names no kind and a
  path outside it
- **THEN** the rule allows the first and rejects the second

#### Scenario: a nested path outside the worktree is rejected

- **WHEN** a request names a location inside the worktree and, under `toolCall.rawInput`, a path
  outside it
- **THEN** the rule rejects it

#### Scenario: rawInput nested past the depth limit is rejected

- **WHEN** a request's `rawInput` holds a value nested eight levels below it, and another request's
  holds one nested nine levels below it, with or without a path field there
- **THEN** the rule reads the first (allowing it when every path is inside the worktree) and
  rejects the second

#### Scenario: a path that cannot be encoded is rejected

- **WHEN** a request names a path with a lone surrogate, which the file system encoding cannot
  encode, in `locations` or under `rawInput`
- **THEN** the rule rejects it without raising

#### Scenario: a path with an embedded NUL is rejected

- **WHEN** a request names a path that contains a NUL byte, in `locations` or under `rawInput`
- **THEN** the rule rejects it without raising

#### Scenario: an unrecognised shape is rejected

- **WHEN** a request's `toolCall`, `kind`, `locations` or a `rawInput` path field has a shape the
  rule does not recognise (including an explicit `null`), or the top-level and nested kinds disagree,
  even when the rest of the request would be approved
- **THEN** the rule rejects it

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
