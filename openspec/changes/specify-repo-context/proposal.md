# Ground SPECIFY drafting in a pinned read-only repository snapshot

## Why

`story-spec-drafting/design.md` calls for grounding the SPECIFY drafter in the real repository layout, while `story-spec-drafting/spec.md` requires answer-only execution with no model tools, shell, git, or disk access. Without a Verdict-collected snapshot pinned to `base_sha`, drafter and gate calls lacked real module paths, entry-point docs, and active capability names, producing ungrounded specs on stories such as #1723, #1728, and #1722.

## Evidence boundary

- KNOWN: `spec_draft.py` now collects a bounded (24 KB), allowlisted, sanitized, secret-redacted, nonce-fenced `git` snapshot at `base_sha` and passes it to the drafter and live builder/reviewer gates while preserving answer-only execution and fixed callback signatures. Synthetic real-proportion tests and offline checks against commit `961e1f40` exercise allowlisting, water-filled docs, round-robin inventory, sanitization before slicing, and outcome-keyword matching.
- INFERRED: Reconciling the design-time layout grounding requirement with the answer-only trust boundary reduces invented paths and missing lifecycle references without expanding model capabilities.
- NOT AVAILABLE: Live end-to-end SPECIFY drafting runs against real provider routes on merged `main` (tracked as post-merge verification).

## What Changes

Define the pinned read-only repository snapshot boundary for SPECIFY drafting and its live builder/reviewer gates:

- Verdict (not any model) reads tracked files strictly via `git` at `base_sha` using a strict allowlist: `CLAUDE.md`, `ETHOS.md`, `AGENTS.md`, `verdict/**/*.py` (excluding `verdict/openspec_vendor/`), and `openspec/specs/**/*.md`.
- Explicitly exclude `.internal/`, `.claude/`, `.prime/`, `docs/proof/`, `docs/plan/`, `tests/fixtures/`, `verdict/openspec_vendor/`, `openspec/changes/`, non-regular/symlink/binary/oversized blobs, dirty working-tree files, Hindsight, other issues, and prior drafts.
- Sanitize hidden HTML comments, zero-width, bidi, and `Cf` control characters and redact secrets on the full file text before excerpting or slicing.
- Allocate `entry_point_docs` up to 10 KB using water-filling sorted ascending by byte size with an explicit truncation marker when any doc is clipped, and allocate `tracked_inventory` round-robin across top-level entry docs, `verdict/story_lifecycle/`, `verdict/commands/`, `verdict/actions/`, `verdict/orchestration/`, other `verdict/*.py`, and `openspec/specs/`.
- Include `data.outcome` in keyword extraction, grep up to 24 keywords only across `verdict` and `openspec/specs`, and rank excerpts by distinct matched keywords with lifecycle/spec priority.

## Capabilities

### Modified Capabilities

- `story-spec-drafting`: ground SPECIFY drafter and live gate prompts in a Verdict-collected, pinned, allowlisted, sanitized, redacted, nonce-fenced repository snapshot while preserving answer-only execution and excluding Hindsight, other issues, and prior drafts.

## Acceptance criteria

- Collect repository context solely from `git` at verified `base_sha` using the strict path allowlist, excluding all listed directories, non-regular/binary/oversized blobs, dirty files, Hindsight, other issues, and prior drafts.
- Sanitize HTML comments/bidi/zero-width/`Cf` characters and redact secrets on the full file text before excerpting or slicing, and fence the snapshot in a random-nonce `REPO-CONTEXT` data block.
- Water-fill `entry_point_docs` up to 10 KB with explicit truncation markers, round-robin `tracked_inventory` across all core directories, include `data.outcome` keywords (up to 24 grepped across `verdict` and `openspec/specs`), and keep total snapshot size `<= 24_000` bytes.
- Preserve `"No model call SHALL have tools, a shell, git or disk access, and no model SHALL name an output path"` and existing builder/reviewer callback signatures.

## Impact

Updates `verdict/orchestration/spec_draft.py` and `tests/test_spec_draft_repo_context.py`. No change to `verdict/openspec_vendor/`, live approval gates, publish paths, callback signatures, or model tool permissions.
