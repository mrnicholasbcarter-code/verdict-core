# Design — research-stage bench (RS1)

## Context

RS1 needs a task set format, an arm runner and a baseline comparison. FU1 never
factored those parts out of `verdict/fusion_plan_bench.py`. They live in
`verdict/bench_harness.py`. RS1 imports them and does not copy them.

## Goals / Non-Goals

**Goals:** three-arm bench, stop rule, citation checks, size control, report.

**Non-Goals:** putting a research stage into orchestrate; live run in this PR.

## Decisions

1. Arm A uses `build_worker_context`.
2. Arm B drops uncited findings, then drops citations the source does not support.
3. Arm C pads with next-ranked retrieval items and never truncates an item.
4. `--stop-rule` is required. Unparseable conditions fail closed.
5. Fixture mode is labelled. Live calls need consent and a budget.

## Security / trust implications

Researchers receive read tools only. Write tools are refused. Reports contain no
secrets. Tests make no live provider calls.

## Routing / context / memory implications

The bench does not change admission or orchestrate packs. RS1 itself adds no
research stage to the runtime.

## Migration / rollback

Revert the branch. Remove `$VERDICT_HOME/research-bench/`. No schema migration.

## ADR impact

No new ADR. N25, N41, N43 and N47 still apply.

## Risks / Trade-offs

Fixture workers prove isolation and report shape. They do not prove live lift.
The live run stays a post-merge task.
