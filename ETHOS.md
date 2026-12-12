# ETHOS — read this first

What Verdict is for, what is in force, and what is being worked on now.
Agents and humans read this before AGENTS.md. Only the operator changes
Mission, Decisions and Parked; agents update NOW after each step.

## Mission

[BOD-342 D15](https://linear.app/bodanglin/issue/BOD-342): free tokens are a force
multiplier. Every task a free model does safely is extra work at no cost.
Verdict routes each prompt to the cheapest model proven capable of that task,
using live OmniRoute evidence. The headline metric is accepted work per paid
dollar, and per % of paid quota. Memory, context packs and outcome feedback all
exist to serve this. New work must say how it advances it.

## In force

- Cheapest qualified tier first, then strongest.
- Tool proof before dispatch.
- Planners: strongest admissible model in the frontier band; paid last.

## NOW

Epic #1432: take a GitHub issue to a ready PR ([ADR-052](docs/adr/ADR-052-github-issue-to-ready-pr.md), D37), then verify on installed main (#1437). Readiness is not merge permission for PRs Verdict produces this way. `verdict orchestrate` plus `verdict deliver` produced ready PRs by themselves on 2026-11-26 and 2026-11-27 (#1373, #1379), but self-build runs still need a dictated node plan and `--scope cc/,cx/`. The ACP executor is on main (#1442, #1446) and opt-in. Installed Verdict cannot run a story until #1444 is fixed (#1498 carries the fix).

- Before a live run, check #1444 and verify installed service health and gateway access. An open issue is not a health check.
- [Workers](docs/guides/harnesses.md): OpenCode by default. ACP stays opt-in; #1453 excluded process shutdown. Check ADR-056 before unattended use.
- [Closeout](docs/guides/dod-closeout.md): use `verdict closeout status` to inspect progress. Verify all seven conditions before closing a story.

## Decisions

Decisions: Linear BOD-342. Failures: BOD-348. Read both before changing prior
work. Memory = Hindsight (D33 / ADR-050; supersedes D1). ai-memory fully
decommissioned (D34 / MEM2 #1254).

## Parked

- Full gateway redesign (V3).
