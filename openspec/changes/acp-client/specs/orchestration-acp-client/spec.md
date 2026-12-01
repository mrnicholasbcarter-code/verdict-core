# Spec Delta

## ADDED Requirements

### Requirement: One ACP turn returns a typed result

The ACP client SHALL run one turn as one awaitable call. It SHALL start the agent process from the argv, environment and working directory the caller supplies (the agent gets that environment only, and the client advertises no file-system or terminal capability), call `initialize` (protocol version 1), `session/new` with the caller's working directory as `cwd`, and `session/prompt` with the caller's prompt, and SHALL return the agent's name, version and protocol version, the message text, the tool-call updates in the order they arrived, the stop reason, and the usage when the agent sent usage and `None` otherwise.

#### Scenario: a turn with tool calls

- **WHEN** the agent answers a prompt with a pending and a completed tool call, two message chunks and a stop reason with token counts
- **THEN** the result holds the tool calls in that order, the chunks joined in order, the stop reason, and the counts

#### Scenario: no usage in the response

- **WHEN** the prompt response has a stop reason and no usage
- **THEN** the result's usage is `None`, not zero

#### Scenario: usage under either spelling

- **WHEN** the agent reports usage as `input_tokens` and `output_tokens`
- **THEN** the result's usage holds those counts, and the missing total is `None`

#### Scenario: a turn that did nothing

- **WHEN** the turn ends `end_turn` with no message text and no tool call
- **THEN** the result is not a failure and its `empty` flag is true

#### Scenario: unknown fields and notifications

- **WHEN** the agent sends a notification or a `_meta` field the client does not understand
- **THEN** it appears in the recording and in the result's raw updates, and nothing else changes

### Requirement: Permission requests are answered by the caller's rule

The client SHALL answer each `session/request_permission` request by running the caller's rule (a function or a coroutine function) in its own task, so that the rule SHALL NOT delay the turn deadline or a cancel, and selecting the offered option of kind `allow_once` (rule allows) or `reject_once` (rule refuses). The default rule SHALL refuse. A request for which no suitable option is offered SHALL be answered `cancelled`. When the client sends `session/cancel`, it SHALL answer every pending permission request `cancelled`, stop its rule task without awaiting it, and answer every later permission request `cancelled` without calling the rule and without selecting an option. When the prompt result arrives while a permission request is still pending, the client SHALL answer that request `cancelled` and stop its rule task before returning. The answer SHALL be recorded and returned in the result, with the rule's own decision kept apart from the wire outcome: allowed or refused when the rule decided, and none when the client answered `cancelled` without asking the rule or before the rule finished. Any other request from the agent SHALL be answered with JSON-RPC method-not-found.

#### Scenario: the rule allows

- **WHEN** the rule allows a request that offers once, always and reject options
- **THEN** the client selects the once option and the result records the request, the decision and the option

#### Scenario: the prompt result arrives while a permission is pending

- **WHEN** the agent answers `session/prompt` while the rule for a permission request has not decided
- **THEN** the client answers that request `cancelled` without sending `session/cancel`, and the result records it with no rule decision, so it cannot be read as the rule refusing

#### Scenario: a rule returns as the turn is cancelled

- **WHEN** a permission rule has returned, but the client stops pending rules (for a cancel or a prompt result) before it handled that return
- **THEN** the request is still answered `cancelled`, and the record keeps the decision the rule returned

#### Scenario: no rule given

- **WHEN** the caller gives no rule
- **THEN** the client selects the reject option

#### Scenario: the rule is a coroutine function

- **WHEN** the rule is `async` and allows the request
- **THEN** the client awaits it and selects the once option

#### Scenario: a request after cancel

- **WHEN** the agent asks for permission, offering once, always and reject options, after the client sent `session/cancel`
- **THEN** the rule is not called and the answer is `cancelled`, not a selected option

#### Scenario: a rule that never answers

- **WHEN** the rule is still running when the turn timeout passes or the caller cancels
- **THEN** the client sends `session/cancel`, answers the pending request `cancelled`, and returns within the grace period even if the rule ignores being stopped

### Requirement: A turn is bounded and makes one safe attempt to end the agent's process group

The client SHALL end every turn in a result or a typed failure: `initialize` and `session/new` each within the caller's setup timeout, and `session/prompt` within the caller's turn timeout plus the cancel grace. On timeout, or when the caller's cancel event is set during the turn, it SHALL send `session/cancel` and wait the grace period for the stop reason. On every exit path (normal end, cancel, timeout, error, or an exception in a caller callback) it SHALL make one bounded attempt to end the agent's whole process group, including helpers the agent started, before returning: at most one `SIGKILL` to the group per turn, sent only by the client's shutdown task, and only while the agent itself is unreaped. The group id is the agent's PID, and it is provably this agent's group only while the agent is unreaped; once the agent has been reaped the id can name an unrelated group as soon as this one empties, so the client SHALL NOT signal it after that. Further cancellations of the awaiting task SHALL NOT send signals; they only ask the shutdown task to end its polite wait at once. When the agent left by itself (it exited or was reaped before shutdown), helpers that outlive it are not killed and their survival is not guaranteed; the client SHALL look for processes still in the group without signalling them (best effort, from `/proc`) and log a warning when it finds any. Only `ProcessLookupError` from the group kill means the group is gone; a `PermissionError` SHALL be logged as unverified cleanup.

#### Scenario: caller cancel

- **WHEN** the cancel event is set during the turn and the agent answers `cancelled`
- **THEN** the result is not a failure, its stop reason is `cancelled`, and it records that a cancel was sent

#### Scenario: the awaiting task is cancelled

- **WHEN** the task awaiting the turn is cancelled
- **THEN** `CancelledError` propagates and the agent process and its helper are gone before it does

#### Scenario: the awaiting task is cancelled again and again

- **WHEN** the task awaiting the turn is cancelled, and cancelled again repeatedly once the client has started ending the agent's process group
- **THEN** the shutdown runs in a shielded task the client owns and runs to its end before `CancelledError` propagates; exactly one `SIGKILL` reaches the group, sent by that task while the agent was alive, however many cancellations arrive; every process the agent recorded is gone, and every task of the turn has ended except a permission rule that ignores being stopped for longer than the bound below

#### Scenario: the agent was reaped before the cancellation

- **WHEN** the agent process has exited and been reaped while a helper in its group still runs, and the task awaiting the turn is then cancelled
- **THEN** the client sends no signal to the group id, because it is no longer provably the agent's; the helper is not killed, and the client logs a warning that a process may still be in the group

#### Scenario: a stopped permission rule is joined within a bound

- **WHEN** a permission rule is still running when the client cancels the turn or shuts down, and it stops within half a second of being told to
- **THEN** the rule has ended before the turn returns; a rule that ignores being stopped is not waited for beyond that half second, so it cannot hold the turn open

#### Scenario: the join bound runs from when the rule was told to stop

- **WHEN** the client cancels the turn while a permission rule runs, the rule ignores being stopped, and the agent ignores `session/cancel` for a grace longer than half a second
- **THEN** at shutdown the rule's half second has already passed, so the client starts no new wait for it after the exit and stderr waits; the rule is left behind and the turn returns

#### Scenario: the group kill is refused

- **WHEN** the group `SIGKILL` fails with `PermissionError`
- **THEN** the client logs the cleanup as unverified and does not treat the group as gone

#### Scenario: cancellation while the process handle is still being acquired

- **WHEN** the awaiting task is cancelled during spawn, including another cancellation while spawn cleanup is pending
- **THEN** the client waits for the spawn outcome, kills the new process group and reaps the process before `CancelledError` propagates; a failed spawn leaves no process and cancellation still propagates

#### Scenario: pipe EOF is unavailable during spawn cancellation

- **WHEN** the awaiting task is cancelled during spawn and a pipe remains open after the process group is killed
- **THEN** cleanup uses the existing bounded shutdown path rather than waiting indefinitely for pipe EOF

#### Scenario: a stream of notifications

- **WHEN** the agent sends notifications without pause and the caller sets the cancel event
- **THEN** the client sends `session/cancel` without waiting for the stream to pause

#### Scenario: the agent ignores the cancel

- **WHEN** the turn timeout passes, the client sends `session/cancel`, and the agent does not answer within the grace
- **THEN** the result is a timeout failure for `session/prompt` that keeps the text received so far, and the agent process and its helper are gone

#### Scenario: the agent ignores an idle-triggered cancel

- **WHEN** an idle bound is set, the agent is silent for longer than it during the turn, the client sends `session/cancel`, and the agent ignores it
- **THEN** the client sends `session/cancel` once, the idle bound after the prompt's last message; the grace starts once and is never restarted, so the response loop ends within the idle bound plus the grace, far inside the turn timeout. The caller gets the result, a timeout failure, after the bounded shutdown that follows (kill, then reaping bounded by the exit grace and the join bounds)

#### Scenario: setup slower than the idle bound

- **WHEN** an idle bound is set and `session/new` answers later than the idle bound but within the setup timeout
- **THEN** no `session/cancel` is sent before `session/prompt`, and the turn runs normally: the idle bound covers the turn only

#### Scenario: the agent stops reading

- **WHEN** the prompt is larger than the pipe and the agent never reads it
- **THEN** the turn still ends in a timeout failure at its deadline

### Requirement: Failures are typed

The client SHALL report each of these as a `Failure` with its kind, the request in flight and a message, keeping the partial state: a JSON-RPC error answer (with its code and data), a line that is not a JSON object, an agent that exits or closes its output before answering, no answer within the time, a protocol version other than the integer 1 (not `true`, `1.0` or `"1"`), a line longer than the client's line limit, an answer without the required field, a process that could not be started, and an exception raised by the caller's sink or permission rule. Every failure message and its data SHALL pass through the scrubber (the caller's literals and `scrub_secrets`), however the message was built.

#### Scenario: JSON-RPC error

- **WHEN** the prompt is answered with a JSON-RPC error containing a bearer token
- **THEN** the failure has kind `rpc_error`, the error code and data, and a message without the token

#### Scenario: early exit

- **WHEN** the agent exits with status 3 before answering the prompt, whether or not a helper still holds its pipes
- **THEN** the failure has kind `early_exit` and names status 3, and the prompt was sent once

#### Scenario: a long but valid line

- **WHEN** the agent sends one message of 300 000 characters
- **THEN** the turn completes

### Requirement: Every message is recorded with secrets removed

The client SHALL pass every message in both directions, and each line the agent writes to stderr until its pipe closes (for at most one second after the process is killed), to the caller's sink in order, each with a sequence number, a UTC timestamp with offset and its direction, after applying `scrub_secrets` and the caller's named literals to every string. A malformed line SHALL be recorded in its own direction, scrubbed whole and then cut at 2,000 characters; stderr lines likewise. Nesting deeper than 64 levels SHALL be replaced by a marker. Messages the agent sends after its prompt response are not read. A failing sink SHALL end the turn with a typed failure, including a sink that fails only while the agent's stderr is being read.

#### Scenario: secrets in both directions

- **WHEN** the prompt contains a named literal and the agent's reply contains an `sk-` key
- **THEN** neither string appears anywhere in the recording

### Requirement: A session option is set only from what the agent advertised

When the caller asks for a session option (for example a model), the client SHALL, after `session/new` and before the prompt, check that the agent's session result lists that option as a select with the value (groups flattened), send `session/set_config_option`, and check that the answer shows the value as current. Any other outcome SHALL be a typed failure and the prompt SHALL NOT be sent.

#### Scenario: a value the agent never offered

- **WHEN** the caller asks for a model the session result does not list
- **THEN** the failure has kind `protocol` for `session/new` and no `session/set_config_option` or `session/prompt` is sent

#### Scenario: the agent refuses or does not apply the switch

- **WHEN** the agent answers the switch with a JSON-RPC error, or answers without the new current value
- **THEN** the failure has kind `rpc_error` or `protocol` for `session/set_config_option` and no prompt is sent
