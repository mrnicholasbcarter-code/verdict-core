# An asyncio ACP client module for driving worker agents

## Why

Verdict drives its workers through one adapter per agent tool: the worker executor is tied to one tool's command line and event format, and a same-day CLI upgrade put it past its pinned version. The operator decided on 2026-11-28 to target the Agent Client Protocol (ACP) instead, with one executor and a profile per agent (GitHub issue #1421). The spike (#1422) showed the protocol surface Verdict needs is a few requests, one notification and one agent-to-client request, and recommended a small standard-library client rather than a dependency. This change is slice 3 of #1421: the client, tested against a scripted fake agent, before any real agent is driven through it. Verdict's worker executors are coroutines on asyncio subprocesses, so the client is asyncio-native.

## What Changes

**`verdict/orchestration/acp_client.py`** (new)

- `await run_turn(argv, cwd=, env=, prompt=, turn_timeout=, sink=, ...)` starts the agent process the caller names, runs `initialize`, `session/new` and one `session/prompt`, and returns an `AcpTurn`: stop reason, usage when present, the collected message text, tool-call updates, permission answers, the agent's name and version, an `empty` flag for a turn that did nothing, and a `Failure` when the turn did not complete.
- Optionally, `config={"model": "<id>"}` switches a session option after `session/new`, only to a value the agent advertised; a refused or unapplied switch ends the turn before the prompt.
- Permission requests are answered by a caller-supplied rule (a function or a coroutine function) that runs in its own task, so a slow rule cannot hold up the turn's deadline or a cancel; the default refuses.
- The turn has the caller's timeout. On timeout, or when the caller's cancel event is set, the client sends `session/cancel`, waits a short grace for the stop reason, and on every path ends the agent's whole process group before returning, including when the task awaiting `run_turn` is cancelled.
- Failures (a JSON-RPC error, a malformed or over-long line, an early exit, no answer in time, a protocol version other than the integer 1, a start failure, a raising callback) are typed values with the request they happened in. Partial state is kept.
- Every message in both directions, and the agent's stderr, goes to the caller's sink after `scrub_secrets` and the caller's named literals. Unknown notifications and fields stay in that recording and in the turn's raw update list, and are otherwise ignored.

## Capabilities

### New Capabilities

- `orchestration-acp-client`: how Verdict talks to an agent over ACP for one turn.

## Impact

`verdict/orchestration/acp_client.py`, `tests/test_acp_client.py`, `tests/helpers/acp_fake_agent.py`. No CLI, schema, config or receipt change. Nothing in `verdict/` calls the module yet: the executor that does is slice 4 of #1421, so nothing that runs changes. No new dependency; Python 3.10 compatible.

Invariants this touches (AGENTS.md): attempts are bounded (a turn ends in a result or a typed failure, never a hang); secrets do not reach recordings beyond what `scrub_secrets` and the caller's literals catch. Nothing here authorises a route or admits a model.

## Evidence boundary

- **KNOWN:**
  - Method names and message shapes were checked against the spike's recorded sessions and the ACP specification pages for initialization, session setup, the prompt turn (version negotiation, absolute `cwd`, `session/cancel` and the rule that pending permission requests are answered `cancelled`) and session config options (`session/set_config_option` takes `sessionId`, `configId`, `value`; a select value must be one the option lists; the answer is the full option list).
  - The tests run a scripted fake agent as a real subprocess and assert that the agent and a helper it started in its process group are gone after every call, including when the awaiting task is cancelled.
- **INFERRED:** the grace period defaults are chosen from the spike's measurements (cancel answered in 0.04 s; agent exit on stdin close in 0.03 s).
- **NOT AVAILABLE:** a run against a real agent (slice 5 of #1421); the real agent's answer to `session/set_config_option` was seen only in the spike's notes, not in this module's tests; scrubbing by JSON key name (for example an `apiKey` field), which `scrub_secrets` does not do; messages the agent sends after its prompt response (the client stops reading when the response arrives).

## Acceptance criteria

- Against a scripted fake agent: initialize returns the protocol version and agent info; a session is opened in the given working directory; a prompt yields message and tool-call updates in order and a stop reason with usage when present.
- A permission request is answered by the caller's rule and the answer is recorded; the default refuses.
- Cancel ends the turn with the cancelled stop reason; a turn timeout cancels and then kills the process group; no process is left on any path. Cancellation during spawn waits for the process handle, kills its group and reaps the process before propagating, even if the caller cancels again.
- A JSON-RPC error, a malformed line, an early exit and an agent that never answers each give a typed failure, never a hang.
- The recording holds every message in both directions with secrets removed.
