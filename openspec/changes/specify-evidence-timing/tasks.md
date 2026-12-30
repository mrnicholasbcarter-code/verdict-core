# Tasks

## 1. Evidence timing prompt boundary

- [x] 1.1 Add shared `_EVIDENCE_TIMING_POLICY` in `verdict/orchestration/spec_draft.py` and include it in `_INSTRUCTIONS`, live `_builder_call`, and live `_reviewer_call` prompts with gate-specific criteria for concrete pending checks versus blocking defects.
- [x] 1.2 Add focused TDD tests in `tests/test_spec_draft_evidence_timing.py` covering drafter, builder, and reviewer prompt boundaries, mandatory blockers, preserved negative verdicts, and verbatim acceptance retention across revisions.
- [x] 1.3 Verify focused `tests/test_spec_draft*.py` tests, formatting, diff check, and OpenSpec change validation.
- [ ] (post-merge) 1.4 Verify live SPECIFY drafting and gate runs on merged `main` accept concrete pending acceptance tasks without accepting unsupported present claims, deferred design decisions, or vague checks.
