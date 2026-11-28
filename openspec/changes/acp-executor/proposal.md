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

Nothing new is proven here: the live check through `verdict serve` (an edit lands, the served
model is verified, token counts are in the receipt, a write outside the worktree is refused) is
the adapter's live check and runs post-merge. Making ACP the default is a later change.
