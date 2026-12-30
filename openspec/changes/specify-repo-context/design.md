# Pinned read-only repository grounding for SPECIFY

## Context

`openspec/changes/story-spec-drafting/design.md` states that SPECIFY should reuse layout grounding so the drafter sees real paths, whereas `openspec/changes/story-spec-drafting/specs/story-spec-drafting/spec.md` forbids model tool, shell, git, or disk access and requires models never to name output paths. Passing a Verdict-collected, read-only, nonce-fenced `git` snapshot at `base_sha` reconciles both requirements without giving models any new capability.

## Goals / Non-Goals

Goals:
- Ground drafter, builder-check, and independent-review prompts in one deterministic snapshot pinned to `base_sha` (24,000 bytes for the general snapshot, 96,000 in total with the code a story names).
- Prevent context crowding and silent doc loss via a strict allowlist, round-robin `tracked_inventory`, and water-filled `entry_point_docs` (10 KB cap with explicit truncation marker).
- Sanitize and redact full file contents before slicing/excerpting so multi-line secrets and hidden injection markers are eliminated prior to truncation.
- Match keywords across `title`, `goal`, `outcome`, and `acceptance_check` (up to 24 keywords) only under `verdict` and `openspec/specs`.

Non-Goals:
- Granting tools, shell, git, or disk access to any model call.
- Including Hindsight memory, other issues, prior drafts, dirty working-tree files, or excluded directories (`.internal/`, `.claude/`, `.prime/`, `docs/proof/`, `docs/plan/`, `tests/fixtures/`, `verdict/openspec_vendor/`, `openspec/changes/`).
- Changing callback signatures, validator gates, approval rules, or publish scope checks.

## Decisions

1. **Verdict-collected pinned snapshot**: `_collect_repo_grounding` verifies `base_sha` via `git rev-parse --verify` and reads only committed regular blobs (`100644`/`100755`, `<= 262_144` bytes, non-binary UTF-8) via `git ls-tree` and `git show`. Any failure or invalid ref returns `""` cleanly.
2. **Strict path allowlist**: Only `CLAUDE.md`, `ETHOS.md`, `AGENTS.md`, non-vendor `verdict/**/*.py`, and `openspec/specs/**/*.md` are permitted for general context. Non-fixture `tests/**/*.py` are permitted only for named-code evidence. Excluded prefixes (`.internal/`, `.claude/`, `.prime/`, `docs/proof/`, `docs/plan/`, `tests/fixtures/`, `verdict/openspec_vendor/`, `openspec/changes/`) are rejected before inventory, doc loading, and excerpting. The general-context `git grep` is scoped to `-- verdict openspec/specs`; named-code searches use `-- verdict tests ':(exclude)tests/fixtures/**'`.
3. **Sanitize and redact before slicing**: `_clean_repo_text` runs `_sanitize_draft_text` (HTML comments, zero-width, bidi, `Cf`, control chars) followed by `_redact_repo_text` (`verdict.security.redact_text` plus explicit `gh[opusr]_`/`github_pat_`/`sk-`/`Bearer ` patterns) on full file text before line selection or truncation, and again when fencing `REPO-CONTEXT`.
4. **Water-filled `entry_point_docs` with truncation marker**: Present entry-point docs receive up to `min(10_000, max(0, max_bytes - used))` bytes, sorted ascending by byte size so small docs fit completely and surplus bytes redistribute to larger docs. Clipped docs end with `\n[... truncated at N bytes ...]`.
5. **Round-robin `tracked_inventory` and distinct-keyword excerpts**: Inventory allocates round-robin across top-level entry docs, `verdict/story_lifecycle/`, `verdict/commands/`, `verdict/actions/`, `verdict/orchestration/`, other `verdict/*.py`, and `openspec/specs/`. Keywords include `data.outcome` (up to 24), omit ultra-generic repo stopwords (`verdict`, `none`, `parent`, `scope`, `related`), and score excerpts by distinct matched keywords with `def`/`class` and lifecycle/spec priority.

## Risks / Trade-offs

- Sanitizing Python source with `_sanitize_draft_text` truncates at any literal `<!--` token (such as comment-stripping regexes in `spec_draft.py` itself). This fails closed so raw comment tokens never enter model prompts while retaining the module docstring and core types above that line.
- Prose inside `AGENTS.md` may mention excluded directory names as documentation even though no file from excluded directories is read or included.

## Security / trust implications

No model gains tools, shell, git, or disk access, and no model names an output path; Verdict computes all output paths from its fixed table. The snapshot is fenced with a fresh random hex nonce excluding collisions with the issue block and snapshot text, explicitly marked as untrusted DATA. Hindsight, other issues, prior drafts, dirty files, symlinks, binary blobs, oversized blobs, and excluded directories never enter the snapshot.

## Routing / context / memory implications

Route selection, planner band rules, and family independence are unchanged. The 24 KB snapshot fits comfortably within the drafter prompt budget while preserving full `CLAUDE.md` and `ETHOS.md`, maximizing `AGENTS.md`, and surfacing every core directory in `tracked_inventory`. No Hindsight or cross-issue memory is read or written.

## Migration / rollback

No schema or state-file migration is required. `_build_fenced_prompt` keeps `repo_context=""` as the default, and `builder_call`/`reviewer_call` keep their existing 1-arg and 2-arg signatures. Rolling back reverts the single commit and restores ungrounded prompts with no stored-state impact.

## ADR impact

Reconciles the existing `story-spec-drafting` design and spec without adding new authority or altering ADR-051/ADR-052 trust boundaries.
