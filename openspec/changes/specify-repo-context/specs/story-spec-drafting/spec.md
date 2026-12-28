# Spec Delta: Story spec drafting

## ADDED Requirements

### Requirement: SPECIFY grounding uses a Verdict-collected, pinned, allowlisted repository snapshot

Verdict MAY attach a bounded, read-only repository snapshot collected solely by Verdict via `git` at a verified `base_sha` to the SPECIFY drafter, builder-check, and independent-review prompts inside a random-nonce `REPO-CONTEXT` data fence. No model call SHALL have tools, a shell, git or disk access, and no model SHALL name an output path; Verdict computes all output paths from its fixed table. The snapshot SHALL remain strictly bounded (at most 24,000 UTF-8 bytes by default), SHALL exclude Hindsight, other issues, prior drafts, dirty working-tree files, symlinks, binary blobs, oversized blobs, and excluded directories (`.internal/`, `.claude/`, `.prime/`, `docs/proof/`, `docs/plan/`, `tests/fixtures/`, `verdict/openspec_vendor/`, `openspec/changes/`), and SHALL only include `CLAUDE.md`, `ETHOS.md`, `AGENTS.md`, non-vendor `verdict/**/*.py`, and `openspec/specs/**/*.md`.

Verdict SHALL sanitize HTML comments, zero-width, bidirectional-control, and other Unicode `Cf` characters and redact credentials on full file text before excerpting or slicing. `entry_point_docs` SHALL use water-filling up to 10,000 bytes (sorted ascending by byte size) with an explicit truncation marker when any document is clipped. `tracked_inventory` SHALL allocate paths round-robin across top-level entry docs, `verdict/story_lifecycle/`, `verdict/commands/`, `verdict/actions/`, `verdict/orchestration/`, other `verdict/*.py`, and `openspec/specs/`. Keyword extraction SHALL include `data.outcome` and grep up to 24 keywords only under `verdict` and `openspec/specs`.

#### Scenario: Small entry-point docs fit whole and large docs show truncation marker

- **WHEN** `CLAUDE.md` is small, `ETHOS.md` is ~2.2 KB, and `AGENTS.md` exceeds the remaining 10 KB entry-point budget
- **THEN** `CLAUDE.md` and `ETHOS.md` are included in full, surplus budget is redistributed to `AGENTS.md`, and `AGENTS.md` ends with `[... truncated at N bytes ...]`

#### Scenario: Round-robin inventory prevents directory starvation

- **WHEN** `verdict/orchestration/` contains 75+ Python modules alongside `verdict/commands/`, `verdict/actions/`, `verdict/story_lifecycle/`, and `openspec/specs/`
- **THEN** `tracked_inventory` includes files from every core directory group rather than starving `verdict/commands/` or `verdict/actions/`

#### Scenario: Excluded paths, hidden markers, and secrets never enter excerpts

- **WHEN** the repository contains files under `.claude/`, `.internal/`, `.prime/`, `docs/proof/`, `docs/plan/`, `tests/fixtures/`, `verdict/openspec_vendor/`, or `openspec/changes/`, or allowed files contain HTML comments, bidi/zero-width characters, or secrets
- **THEN** no excluded path is selected or excerpted, and hidden markers and credentials are removed from the full text before excerpting or slicing

#### Scenario: Answer-only boundary and fixed exclusions remain intact

- **WHEN** Verdict sends the fenced `REPO-CONTEXT` block to the drafter, builder check, or independent reviewer
- **THEN** the call remains answer-only with no tools, shell, git, or disk access, no model names an output path, and no Hindsight memory, other issue text, or prior draft is included
