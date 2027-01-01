# Autonomous development workflow

This guide describes an evidence-driven way to change Verdict. A change is not
complete until its code, documentation, validation, review, and pull-request
state agree.

For the [release-readiness milestone](https://github.com/mrnicholasbcarter-code/verdict-core/issues?q=is%3Aissue%20is%3Aopen%20label%3Arelease-readiness), track work in the existing GitHub project. Verdict must produce an independently reviewed PR with passing checks. The operator merges it unless guarded [automatic merge](../adr/ADR-052-github-issue-to-ready-pr.md#amendment-2-automatic-merge-from-the-first-delivery) is enabled; [it is off today](automatic-merge.md). Then [verify the installed result](dod-closeout.md). A successful worker run alone does not prove delivery.

> **Current orchestration:** For goal-to-receipt execution, use
> [ADR-036](../adr/ADR-036-goal-to-receipt-orchestration.md) and the
> [orchestration golden path](orchestration-golden-path.md).

## 1. Establish context before editing

1. Read `AGENTS.md`, the relevant ADRs, specifications, issue acceptance
   criteria, and the affected code and tests.
2. Check the repository and worktree state. Preserve changes that you do not
   own.
3. Verify unfamiliar APIs and commands from their source or first-party
   documentation. Do not rely on remembered command shapes.
4. Write down the assumptions, limitations, affected paths, and validation
   commands for the change.

A timeout or malformed response from an optional documentation or MCP service
is unknown evidence. It is not proof that the service or a worker is ready.
Record the limitation and use a bounded, documented retry only for a transient
transport failure.

## 2. Bound the work

Give each implementation slice an owner, an explicit file boundary, acceptance
criteria, checks, and a reviewer. Use separate worktrees or disjoint ownership
for concurrent changes. Do not revert another worker's changes.

For non-trivial changes, inspect the callers, callees, imports, and relevant
tests before editing. The repository graph tools can help find that surface,
but they do not replace source review or tests.

## 3. Use the current execution path

ADR-036 owns a run from a high-level goal to a durable receipt. `verdict
orchestrate` obtains live gateway inventory, applies its eligibility ladder,
plans a validated work graph, runs ready nodes up to `--max-parallel`, verifies
nodes and integration, performs review unless `--no-review` is supplied, and
writes run artifacts. `--no-review` deliberately leaves the run blocked.

The orchestration executor launches one exact, selected route: through OpenCode by default (an
edit-test-fix loop that calls `verdict serve`), through the built-in `direct-gateway` executor
(`--executor direct-gateway`), through the [opt-in ACP executor](harnesses.md)
(`--executor acp`), or through Prime (`--executor prime-headless`).
A worker cannot choose a replacement model.
`verdict.subagent_selection` and `verdict.worker_runtime` provide the
lower-level Prime/RLM dispatch boundary: they intersect OmniRoute inventory
with Prime-visible selectors, use cached bounded health probes, launch an
exact selector, validate the terminal result, and try another eligible
candidate within the runtime budget after a failure.

Use the live commands documented by their help text:

```bash
verdict eligibility --probe --frontier
verdict orchestrate "<goal>" --repo /path/to/repository --max-parallel 3
verdict watch <run-id-or-directory> --once
verdict run-receipt <run-id-or-directory>
```

Use `verdict supervise` when the controller itself needs bounded restart and
resume supervision. See [orchestration golden path](orchestration-golden-path.md) for
its required arguments and a complete example.

Real worker and planner availability failures feed the shared health cache;
see [worker-session failure feedback](worker-session-feedback.md). Task and
verification failures do not mark the provider unhealthy.

## 4. Treat model inventory as discovery, not proof

OmniRoute is the inventory and execution boundary. A catalog row does not prove
that a route is entitled, healthy, available, or allowed for the task. The
ADR-036 ladder checks those conditions before selecting a route. When the
optional Prime harness is selected, a route also has to be visible in
Prime's model registry before it can be launched.

Do not add static provider allowlists, credentials, or private gateway database
access to Verdict. See [OmniRoute workers](omniroute-workers.md) and the
[archived routing policy](../archive/routing-policy-legacy.md); current dispatch
authority is defined by [ADR-035](../adr/ADR-035-authorized-selected-route-dispatch.md).

## 5. Verify in layers

For Verdict Core, run the checks appropriate to the changed surface. The
repository baseline includes:

```bash
uv run pytest -q
uv run --extra dev --extra dashboard --extra server ruff check .
uv run --extra dev --extra dashboard --extra server ruff format --check .
uv run --extra dev --extra dashboard --extra server mypy verdict --strict
uv run python -m build
uv run python -m twine check dist/*
uv run bandit -q -r verdict
git diff --check
```

Also run any affected API, CLI, integration, security, benchmark, and
clean-install checks. If a check cannot run, record its exact failure rather
than calling the result green. Obtain independent review of the diff, impact,
security implications, and evidence before merging.

## 6. Finish the pull-request lifecycle

1. Commit an atomic, ticket-referenced slice with no secrets or local state.
2. Push the branch and open or update the pull request with acceptance
   criteria, validation commands, and limitations.
3. Watch checks for the exact head SHA. Repair failures and resolve review
   threads.
4. Merge only after required checks and independent review pass.
5. Verify the target branch contains the expected merge SHA. Update the issue
   or task ledger with the evidence and any remaining limitations.

The final handoff says what changed, what passed, what merged, and what
remains. Writing code alone is not completion.
