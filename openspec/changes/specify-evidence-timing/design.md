# Evidence timing boundary for tool-less SPECIFY drafting

## Context

SPECIFY drafting and its live buildability and independent-review gates run answer-only with no tools, shell, git, or disk access. Because they only see frozen untrusted issue data, the draft bundle, and an optional pinned `REPO-CONTEXT` snapshot, they cannot execute installed commands or inspect external service state at design time. Prompts must distinguish evidenced present facts from future verification without letting drafts defer design-blocking decisions or weaken gate rigor.

## Goals / Non-Goals

Goals:
- Reuse one concise `_EVIDENCE_TIMING_POLICY` instruction across drafter, live buildability gate, and live independent reviewer.
- Require unavailable volatile, installed, or external verification to be written as explicit pending acceptance tasks with owner, source, timing, pass criteria, and fail-closed stop.
- Keep design-blocking prerequisites and decisions blocking rather than deferred.
- Preserve every acceptance requirement across drafts and revisions and keep all negative gate verdicts intact.

Non-Goals:
- Importing external live data or granting tool access to any model call.
- Modifying intake records, issue digests, approvals, budgets, parsing, fencing, reviewer independence, status mappings, callback signatures, or output paths.
- Adding story- or pilot-specific rules or issue numbers.

## Decisions

1. **Shared generic instruction**: Define `_EVIDENCE_TIMING_POLICY` and `_EVIDENCE_TIMING_GATE_POLICY` next to `_INSTRUCTIONS` in `verdict/orchestration/spec_draft.py`, reusing them across `_INSTRUCTIONS`, `_builder_call`, and `_reviewer_call` so all three roles share the same boundary without duplicated gate prose.
2. **Concrete future-check contract**: Require pending acceptance tasks for unavailable volatile, installed, or external verification to specify owner, source, timing, pass criteria, and fail-closed stop, never invented or copied live values.
   Keep build work and prerequisites pre-merge; only live checks that depend on merged `main` may use `(post-merge)`.
3. **Preserve strict gate semantics**: Update only prompt text; keep `_evaluate_builder_payload`, `_evaluate_review_result`, `_run_revision_loop`, `_with_verbatim_acceptance`, and fencing helpers unchanged so every actual negative verdict still blocks.

## Risks / Trade-offs

- Slightly longer prompts add a small fixed token overhead to drafter, builder, and reviewer calls. Hypothesis: clearer timing guidance reduces false rejections caused by conflating future verification with present evidence; this remains unverified until live provider runs are evaluated.
- Prompt guidance alone cannot replace live validation on provider routes; post-merge verification tracks real-model behavior.

## Security / trust implications

Answer-only execution (`tools=False`), nonce-fenced untrusted data boundaries, fixed output paths, and reviewer family independence are unchanged. No external input policy or credential redaction behavior changes.

## Routing / context / memory implications

Route selection, planner band rules, and family independence are unchanged. No Hindsight or cross-issue state is read or written.

## Migration / rollback

No schema, state, or API migration is needed. Reverting the commit restores the previous prompt wording with no stored-state impact.

## ADR impact

Clarifies prompt guidance within existing `story-spec-drafting` and ADR-052 trust boundaries; introduces no new authority or invariant change.
