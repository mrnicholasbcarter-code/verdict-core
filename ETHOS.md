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

The [release-readiness queue](https://github.com/mrnicholasbcarter-code/verdict-core/issues?q=is%3Aissue%20is%3Aopen%20label%3Arelease-readiness) tracks the first milestone of #1432. Prove that Verdict can turn an eligible GitHub issue into an independently reviewed, CI-green PR without a dictated plan or model list (#1602). The operator merges, except a `merge:auto` story that meets every [ADR-052](docs/adr/ADR-052-github-issue-to-ready-pr.md#amendment-2-automatic-merge-from-the-first-delivery) condition once merge authority is enabled. The installed result must then pass verification (#1603). The milestone does not wait for that merge authority.

- Before a live run, compare installed and target revisions (#1597). Check service and gateway health (#1444), documentation preflight (#1529) and `verdict acceptance status` (#1530) separately. A healthy service does not imply green acceptance.
- [Workers](docs/guides/harnesses.md): OpenCode by default. ACP stays opt-in; #1453 excluded process shutdown. Check ADR-056 before unattended use.
- [Closeout](docs/guides/dod-closeout.md): use `verdict closeout status` to inspect progress. Verify all seven conditions before closing a story.

## Decisions

Decisions: Linear BOD-342. Failures: BOD-348. Read both before changing prior
work. Memory = Hindsight (D33 / ADR-050; supersedes D1). ai-memory fully
decommissioned (D34 / MEM2 #1254).

## Parked

- Full gateway redesign (V3).
