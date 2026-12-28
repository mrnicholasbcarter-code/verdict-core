# Clarify evidence timing boundary in SPECIFY drafting prompts

## Why

Tool-less SPECIFY drafting and its live buildability and independent-review gates operate without executing installed commands or querying external services. Without an explicit evidence-timing boundary in their prompts, gates can confuse planned future verification with missing present evidence while drafts risk presenting unverified live claims as fact or deferring design-blocking decisions.

## Evidence boundary

- KNOWN: `verdict/orchestration/spec_draft.py` defines a shared `_EVIDENCE_TIMING_POLICY` instruction and includes it in the drafter (`_INSTRUCTIONS`), live buildability gate (`_builder_call`), and independent-review gate (`_reviewer_call`). Existing fencing, parsing, budgets, callback signatures, approval rules, reviewer independence, and status mappings remain unchanged.
- INFERRED: Separating evidenced present facts from concrete pending acceptance tasks reduces false buildability blocks caused by unavailable future checks without weakening gate rejection of unsupported claims, deferred design decisions, or vague verification plans.
- NOT AVAILABLE: Live end-to-end SPECIFY drafting runs against real provider routes on merged `main` (tracked as post-merge verification).

## What Changes

Clarify the prompt boundary generically for all SPECIFY drafts:

- Add a single shared `_EVIDENCE_TIMING_POLICY` constant reused across drafter, buildability-gate, and independent-review prompts.
- Instruct the drafter to separate evidenced present facts from future verification, ground present claims strictly in the provided untrusted inputs and any `REPO-CONTEXT` snapshot, never invent/assume/copy live or external values as current evidence, represent unavailable volatile/installed/external verification as explicit pending acceptance tasks naming owner, source, timing, pass criteria, and fail-closed stop, never defer design-blocking prerequisites or decisions, and preserve every acceptance requirement across drafts and revisions.
- Instruct buildability and independent-review gates to assess whether future verification plans are concrete rather than mistaking explicit pending acceptance tasks for claimed present proof or rejecting solely because future external/installed verification has not run yet, while continuing to block/fail unsupported positive claims, missing design-blocking prerequisites, deferred design decisions, dropped acceptance requirements, unverifiable live proof, and vague or untestable plans.

## Capabilities

### Modified Capabilities

- `story-spec-drafting`: clarify the evidence-timing boundary in tool-less SPECIFY drafter, buildability-gate, and independent-review prompts while preserving strict gates, fencing, budgets, approval policy, and answer-only execution.

## Acceptance criteria

- Drafter, live buildability gate, and live independent-review gate all include the shared `_EVIDENCE_TIMING_POLICY` instruction while keeping `tools=False`, existing signatures, and untrusted data fencing.
- Volatile, installed, or external verification unavailable during tool-less drafting is modeled as explicit pending acceptance tasks with owner, source, timing, pass criteria, and fail-closed stop, never invented live values or claimed present proof.
- Design-blocking prerequisites and decisions remain blocking unknowns rather than deferred future checks, and acceptance requirements stay preserved across revisions.
- Negative gate verdicts (`BUILDER_BLOCKED`, `SHAPE_INVALID`, `REVIEW_FAILED`, `PASS` with findings, `findings_lost > 0`) remain strictly enforced.

## Impact

Updates `verdict/orchestration/spec_draft.py`, adds `tests/test_spec_draft_evidence_timing.py`, and records this OpenSpec delta under `openspec/changes/specify-evidence-timing/`. No change to approval, budgets, parsing, fencing, reviewer independence, status mapping, output paths, or external input policy.
