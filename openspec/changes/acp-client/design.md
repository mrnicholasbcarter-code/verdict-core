# Design: the ACP client module

## Context

Slice 1 of #1421 (the spike) drove a real agent's ACP mode with a throwaway client and recorded the messages. This slice turns that client into a tested module. The next slice builds an executor on it; `WorkerExecutor.run` is a coroutine and the existing executor uses asyncio subprocesses, so the module is asyncio-native. It must be trustworthy on its own: bounded in time, clean on every exit path, and honest about what it did not understand.

## Goals / Non-Goals

Goals:

- One awaitable call per turn, standard library only, no knowledge of any particular agent.
- A typed result and typed failures; partial state kept; no hang.
- No process left behind on any path, including helpers the agent started and cancellation of the awaiting task.
- A complete, scrubbed recording of both directions.

Non-Goals:

- An executor, a failure-class mapping onto worker terminals, or any production caller (slice 4).
- Agent profiles, config isolation, pointing the agent's provider at `verdict serve` (per agent, not ACP).
- Session resume or load, `fs/*` and `terminal/*` (not advertised; an agent request for them gets JSON-RPC "method not found").
- Scrubbing by JSON key name.

## Decisions

1. **A coroutine, not a client object.** `run_turn` does start, initialize, session, optional config switch, prompt and shutdown in one `try`/`finally`, so no caller can forget the cleanup.
2. **One loop, no threads.** The agent is an asyncio subprocess started with an argv list (no shell), its own environment and its own session. One pending `readline` on stdout, a task that polls the process's return code and an optional cancel-event waiter are awaited together (a finished permission rule and a cancel are served before a ready line, so a stream of notifications cannot starve them); stderr is drained by its own task so the agent cannot block on it. Writes go to the transport's buffer, so a large prompt sent to an agent that has stopped reading cannot stop the loop from reaching its deadline. Streams get an 8 MiB line limit (asyncio's 64 KiB default is smaller than real tool output); a longer line is a typed `malformed` failure.
3. **Classify by method, then by id.** The agent's own requests carry ids from its own counter (the spike saw id 0). A message with a `method` is a request or notification; only a message without one can be the response, and only an integer id equal to ours counts. Notifications are handled in arrival order. Every agent request with an id is answered: permission requests by the rule (run as a task, see 6), anything else with -32601.
4. **Failures are values, scrubbed in one place.** `Failure(kind, stage, message, code, data)`; the kinds are spawn, rpc_error, malformed, protocol, early_exit, timeout, cancelled and callback_error. A bug in the caller's sink or permission rule is a typed failure after cleanup, not an exception. `asyncio.CancelledError` and other `BaseException` pass through the cleanup. After a timeout-triggered cancel, an error answer is reported as the timeout: the cancel is the cause. A non-JSON stdout line is recorded and ends the turn as `malformed`; the client does not skip it. Every failure's message and data pass the scrubber once, in `run_turn`, so a message built from a config value or an agent field cannot skip it; recorded raw lines are scrubbed whole before they are cut at 2,000 characters.
5. **Timeout is Verdict's, not ACP's.** On timeout the client sends `session/cancel`, waits `cancel_grace` (default 2 s) for the stop reason, and then fails closed. A timeout whose agent did honour the cancel is still a timeout failure, with the agent's stop reason kept. A caller cancel (an `asyncio.Event`) that is honoured is a normal result with `cancel_sent` true: a rejected permission can also end a turn `cancelled` on some agents, so the client records what it sent. Cancelling the awaiting task is the hard stop: nothing is sent, the process group is killed, and `CancelledError` propagates.
6. **Permissions answered by option kind, by a rule that runs in its own task.** The caller's rule takes the raw request and returns allow or refuse (directly or as an awaitable). It runs as a task beside the pump, so the pump keeps reading and still sees the deadline and the cancel event. The client picks the offered option of kind `allow_once` or `reject_once` (never `allow_always` or `reject_always`, which would leave a standing rule in the agent); an allow with no `allow_once` offered is a refusal, and a refusal with no `reject_once` offered is answered `cancelled`. When the client sends `session/cancel` (timeout or caller), each pending request is answered `cancelled` at once and its rule task is told to stop but never awaited, so a rule that ignores the stop cannot hold the call; a request that arrives after the cancel is answered `cancelled` without asking the rule. A synchronous rule or sink runs on the event loop and must return promptly.
7. **Whole-group shutdown.** The agent starts in its own session, so one `killpg` ends it and any helper. A turn that finished normally first closes stdin and gives the agent `exit_grace` to leave by itself; every other path kills at once. The group is killed on the normal path too, because a helper can outlive the agent. The kill sits in a `finally` ahead of every later await, so a second cancellation cannot skip it. Spawn runs in an owned, shielded task. Cancellation before its handle arrives waits for that task, kills the new group and reaps the process through the existing shutdown path before propagating `CancelledError`; pipe draining keeps that path's one-second bound rather than waiting indefinitely for EOF, and repeated cancellation cannot abandon that cleanup. A spawn failure during cancellation leaves no process and cancellation still propagates.
8. **A dead agent is noticed even when a helper holds its pipes.** A task polls the process's return code beside the pipe, so a leader that is gone is an early exit even if the pipe never reaches end-of-file. `Process.wait()` is not used for this: on Python 3.11 and 3.12 it does not return while a helper holds the pipes open, although the return code is set; the pipe gets a short moment to deliver what the agent wrote before it died. The prompt is never resent.
9. **Version and shape checks fail closed.** `initialize` must answer the integer 1 (not true, not 1.0, not "1"), `session/new` a session id, `session/prompt` a string stop reason. Usage is read from `inputTokens` or `input_tokens` (and the output and total counts alike) only when the counts are integers, and is `None` otherwise (the field is in the unstable part of the schema).
10. **Session options only from what the agent advertised.** `config` switches an option (a model or a mode) with `session/set_config_option`, after checking the value against the select options in the `session/new` result (groups flattened) and checking that the answer shows the new current value. The caller never has to know the protocol; the client never sends a value the agent did not offer.
11. **An empty turn is visible.** `AcpTurn.empty` is true for `end_turn` with no message text and no tool call. The client only exposes the fact; what to do about it is the executor's.
12. **The environment is the caller's.** `env` is required and is the agent's whole environment; nothing is inherited. The client advertises no file-system or terminal capability.

## Risks / Trade-offs

- `scrub_secrets` matches patterns (`sk-` keys, bearer tokens, `api_key=` pairs), not JSON key names; a secret in an arbitrary field survives unless the caller names the literal in `secrets`. The recording is only as clean as those two mechanisms; the executor must pass the signed worker key as a literal.
- `AcpTurn` fields hold the agent's raw output; only the recording and failure messages are scrubbed.
- A rule task that ignores its stop keeps running in the caller's loop after `run_turn` returns; that is the rule's own fault and is not awaited.
- The kill is by process group id, sent once per turn by the shutdown task and only while the agent itself is unreaped: until then its PID, which is the group id, cannot be reused, and a session leader cannot leave its group (#1443). The check reads the agent's state without reaping it (`waitid` with `WNOWAIT`). Under a child watcher that reaps on another thread (the default before Python 3.12) the agent can still be reaped between that check and the kill; the id is then reused only after the kernel's cyclic PID allocator has gone round the whole PID space, which is not proof but leaves only that window.
- An agent that leaves by itself (exits on EOF, crashes, or exits after `session/cancel`) is reaped before shutdown, so its group is never signalled: helpers that outlive it are not killed. The client only reports them, from a `/proc` scan that sends no signal (Linux only; elsewhere survival is not detected). Ending them is the agent's job.
- A hostile agent can make one line as large as the limit (8 MiB) and a recording as large as it likes. Valid messages are recorded whole except that nesting deeper than 64 levels is replaced by a marker, so hostile depth cannot raise.
- The client stops reading when the prompt response arrives. Notifications sent after it are not read; the agent's stderr is read until its pipe closes, for at most one second after the kill.

## Security / trust implications

The agent is untrusted: its messages are data. The client never executes anything it is told, answers its filesystem and terminal requests with "method not found", refuses permission requests by default, and passes the environment it is given, never its own.

## Routing / context / memory implications

None. The module chooses no route and reads no memory.

## Migration / rollback

New module, no stored state. Reverting removes it.

## ADR impact

None. It implements the client the ACP ADR (slice 2 of #1421) assumes.
