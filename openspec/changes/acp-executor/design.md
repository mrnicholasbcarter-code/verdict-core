# Design: ACP worker executor

## Context

ADR-053 drives OpenCode with `opencode run --standalone --auto` and parses its NDJSON output. That
code is tied to one tool's flags and to one version's output shape (pinned at OpenCode 2.3.2; the
installed CLI was 2.4.2). A second agent CLI is installed, also with an `acp` command speaking the
Agent Client Protocol. The operator decided on 2026-11-28 to target ACP instead of one adapter per
tool (#1421, ADR-054).

## Goals / Non-Goals

- **Goal:** one `ACPExecutor` drives any ACP-speaking agent through `verdict serve`, registered as
  harness `acp`, not the default.
- **Goal:** ADR-054 decisions 5, 6, 7, 8, 10 implemented faithfully.
- **Non-goal:** making ACP the default executor (a later change after the live check passes).
- **Non-goal:** per-agent profiles beyond OpenCode (the first profile; others follow in their own changes).

## ADR impact

Implements ADR-054 (Proposed): one ACP worker executor beside the existing OpenCode executor.
Decisions 1 (one executor), 5 (permission by tool kind), 6 (terminal mapping), 7 (Verdict's own
timeout, cancel then kill), 8 (env vars to stop model-list fetch and autoupdate), and 10 (not the
default until the live check passes) are implemented here. Decisions 2, 3, 4, and 9 are unchanged
from ADR-053. The existing OpenCode executor remains `default=True`.

## Decisions

- **One executor, no per-tool adapter.** One `ACPExecutor` drives every ACP-speaking agent; agents
  differ only by profile (the command and config shape). OpenCode is the first profile.
- **What stays exactly as ADR-053 has it.** The per-attempt config directory and environment are
  written by the same code as today (`_write_attempt_config`, `_write_task_file`, `_build_child_env`).
  The provider `verdict` is pointed at `verdict serve`; other providers are denied; the title agent
  is pinned to the same route; the signed per-attempt assignment is the worker's only credential.
  The `external_directory` deny applies. The served model is verified by `verdict serve` from its
  receipts, not from the protocol. As on the OpenCode path, the task text reaches the model once:
  it is in the task file the config lists in `instructions`, and `session/prompt` carries only
  the OpenCode executor's short `TASK_PROMPT`. The files are written before the agent starts; a
  write that fails ends the attempt `config_write_failed: ...` with nothing launched (#1443).
- **What the protocol carries, and what stays outside it.** The protocol carries initialize,
  session/new, session/set_config_option (model), session/prompt, session/update notifications,
  session/request_permission and session/cancel. Per-attempt config isolation, the serve provider,
  the signed assignment, HTTP status/retry-after, exit status and a timeout stay outside the
  protocol (they live in the executor's config, environment and own timer).
- **Permission requests are answered by tool kind** (ADR-054 Decision 5): `execute` (shell) is
  allowed without a path rule; every other kind is allowed only when at least one path is named and
  every path, resolved with `realpath`, is inside the node's worktree. A request with no path is
  rejected. A kind outside the ten ACP v1 `ToolKind` values is rejected; a request with no kind is
  judged like `other`, the ACP default (#1443 item 21). The client never picks `allow_always`.
- **Stop reason and JSON-RPC error map to Verdict's failure classes** (ADR-054 Decision 6). Verdict's
  own deadline, idle bound or caller cancel comes first; then a refusal the permission rule
  recorded; then what the agent did: its exit, a malformed line, a JSON-RPC or protocol error, and
  its stop reason (#1443). Once Verdict's own deadline has sent `session/cancel`, whatever the
  agent answers after it (an invalid prompt result, a JSON-RPC error, an exit or a malformed line)
  is still a deadline result. So a refusal followed by the agent exiting or writing a malformed
  line, with no cancel of Verdict's before it, is `worker_blocked:`. Only the rule's own decision
  is a refusal: a permission request answered `cancelled` without one (Verdict cancelled, or the
  prompt result arrived first) is not. The stop reason is kept only when it is one ACP defines
  (`end_turn`, `max_tokens`, `max_turn_requests`, `refusal`, `cancelled`); any other value is
  recorded as `unknown`.
- **"Caller cancel" means the explicit cancel signal passed to `run_turn`, not task
  cancellation.** `run_turn` takes a `cancel` event; when it is set, the client sends
  `session/cancel` with the reason `caller`, and the executor maps that turn to `cancelled`. The
  executor creates this event for each attempt and passes it to `run_turn`; `ACPExecutor.run`
  takes no cancel argument. Cancelling the asyncio task that awaits `ACPExecutor.run` or
  `run_turn` is a different thing: it is the hard stop, `asyncio.CancelledError` propagates to
  the caller, and no `WorkerTerminal` is produced.
  The executor records `timeout: the attempt deadline passed` (no status, no retry-after) for its own
  deadline; `stalled` for the idle bound; `worker_blocked:` for a refused permission; `no_final_answer`
  for other stop reasons; `worker_error: acp kind=<kind>` for client failures. `harness_configuration:`
  blocks with no retry.
- **Verdict keeps its own turn timeout: cancel, then kill.** The executor bounds the attempt with
  `timeout_seconds` and the idle bound (`VERDICT_WORKER_IDLE_SECONDS`). On timeout it sends
  `session/cancel` and waits a bounded time; if none comes, it closes stdin and kills the process
  group.
- **Environment variables that stop model-list fetching and auto-update** (ADR-054 Decision 8):
  `OPENCODE_DISABLE_MODELS_FETCH=1`, `OPENCODE_DISABLE_FREE_MODELS=1`, `OPENCODE_DISABLE_AUTOUPDATE=1`.
- **The existing executor stays the default.** The ACP executor is chosen by an option
  (`--executor acp`) and is not the default until its live check passes.

## Risks / Trade-offs

- The shell is not contained by the client's path rule. Containment stays with the agent's own
  permission config and the worktree; owned-files validation runs afterwards.
- A deny in the agent's config is not a permission request. The client sees only a failed tool
  update with free text; the turn goes on.
- Different stop reasons after a refused permission (OpenCode: `cancelled`, Kilo: `end_turn`). The
  executor keeps its own record of what it sent and refused; the stop reason alone is not evidence.

## Security / trust implications

The signed assignment is the worker's only credential for serve. The serve token never reaches the
worker. Secrets are scrubbed from recordings. No provider credential is written to disk.

## Routing / context / memory implications

Workers send through `verdict serve` (:8000), not OmniRoute (:20128). The executor reports the
serve origin it calls; the dispatch check compares it with the dispatch authority's worker serve
origin. No change to admission, ranking or receipts.

## Migration / rollback

The adapter is registered but not the default. Rollback is removing the registration and the
executor module; no data migration is needed.
