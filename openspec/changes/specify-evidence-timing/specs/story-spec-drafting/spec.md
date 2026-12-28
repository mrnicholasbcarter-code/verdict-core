# Spec Delta: Story spec drafting

## ADDED Requirements

### Requirement: SPECIFY prompts separate evidenced present facts from pending future verification

The tool-less SPECIFY drafter, live buildability gate, and live independent-review gate SHALL share a generic evidence-timing instruction requiring present claims to be grounded strictly in the provided untrusted inputs and any pinned `REPO-CONTEXT` snapshot, forbidding invented, assumed, or copied live or external values as current evidence. Volatile, installed, or external verification unavailable during the tool-less design step SHALL be represented as explicit pending acceptance tasks (never claimed as already proven) naming owner, source, timing, pass criteria, and fail-closed stop. Build work and prerequisites SHALL remain pre-merge; only live checks that depend on merged `main` may use `(post-merge)`. Design-blocking prerequisites or decisions required to determine design or buildability SHALL remain blocking unknowns and SHALL NOT be deferred as future checks. Acceptance requirements SHALL be preserved across drafts and revisions.

The buildability and independent-review gates SHALL assess whether future verification plans are concrete rather than mistaking explicit pending acceptance tasks for claimed present proof or rejecting solely because unavailable external or installed verification has not run yet. They SHALL continue to block or fail unsupported positive claims, missing design-blocking prerequisites, deferred design decisions, build work or prerequisites marked `(post-merge)`, dropped acceptance requirements, unverifiable live proof, and vague or untestable verification plans lacking owner, source, timing, pass criteria, or fail-closed stop. All negative verdicts, fencing, parsing, budgets, callback signatures, approval rules, and answer-only execution SHALL remain unchanged.

#### Scenario: Concrete pending future verification is distinguished from claimed present proof

- **WHEN** a story requires installed or external verification unavailable during tool-less drafting and the draft records it as an explicit pending acceptance task with owner, source, timing, pass criteria, and fail-closed stop
- **THEN** the drafter, buildability-gate, and independent-review prompts instruct models not to treat that pending task as claimed present proof or reject solely because the future check has not run yet

#### Scenario: Mandatory blockers and negative verdicts remain strictly enforced

- **WHEN** a draft contains an unsupported positive claim, a missing design-blocking prerequisite, a deferred design decision, a dropped acceptance requirement, unverifiable live proof, or a vague check lacking owner, source, timing, pass criteria, or fail-closed stop, or a gate returns a negative verdict or malformed output
- **THEN** the prompts continue to require blocking/FAIL findings and the gate evaluators preserve `BUILDER_BLOCKED`, `SHAPE_INVALID`, or `REVIEW_FAILED` without bypass
