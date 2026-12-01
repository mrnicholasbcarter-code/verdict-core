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

Focus (2026-12-01): epic #1432, Verdict builds Verdict: a GitHub issue through to a PR ready for the operator's merge ([ADR-052](docs/adr/ADR-052-github-issue-to-ready-pr.md), D37). `verdict orchestrate` plus `verdict deliver` produced ready pull requests by themselves on 2026-11-26 and 2026-11-27 (#1373, #1379); self-build runs still need a dictated node plan and `--scope cc/,cx/`. The ACP executor is on main (#1442, #1446) and opt-in; its review fixes are in #1448, and it must not become the default before they merge. Installed Verdict cannot run a story until #1444 (serve down, gateway key half rotated) is fixed. 19 stories await closeout and nothing closes them automatically (#1437). Next: #1444, then #1448, then one live ACP run on installed main.

## Decisions

Decisions: Linear BOD-342. Failures: BOD-348. Read both before changing prior
work. Memory = Hindsight (D33 / ADR-050; supersedes D1). ai-memory fully
decommissioned (D34 / MEM2 #1254).

## Parked

- Full gateway redesign (V3).
