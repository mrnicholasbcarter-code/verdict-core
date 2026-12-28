# SPECIFY evidence ranking Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Surface source contracts hidden by common terms and boilerplate.

**Architecture:** Reuse pinned grep matches for document frequency and prefer relevant sanitized lines. Keep the existing prompt and limits.

**Tech Stack:** Python, Git, pytest; no new dependencies.

**Spec:** [Approved design](../specs/2026-12-28-specify-evidence-ranking-design.md)

## Global Constraints

24,000 bytes, pinned allowlist, redaction before clipping, no model or policy changes.

## Review Focus

- Common terms crowd out rare terms.
- Long headers hide matching lines.
- Ties reorder evidence.
- Dirty files replace pinned data.
- Clipping leaks hidden text or secrets.

---

### Task 1: Select and excerpt distinctive evidence

**Files:** `verdict/orchestration/spec_draft.py`, `tests/test_spec_draft_repo_context.py`.

**Interfaces:** Preserve `_collect_repo_grounding(repo_root, base_sha, data, *, max_bytes=24_000) -> str` and `_extract_module_excerpt`.

- [ ] Add `test_distinctive_contract_survives_common_modules`: use `_init_grounded_repo` and commit more than ten common-match decoys and a late rare contract. Dirty the contract after committing. Check the matched excerpts, not the inventory:

```python
assert 'return payload["quasar"]' in excerpts
assert 'dirty_only' not in snapshot and 'ghp_secretfixture' not in snapshot
assert len(snapshot.encode()) <= 24_000
assert snapshot == sd._collect_repo_grounding(repo, sha, data)
```

- [ ] Run `.venv/bin/python -m pytest -q tests/test_spec_draft_repo_context.py`; verify the contract assertion fails first.
- [ ] Weight distinctive matches using allowed-file frequency and select numbered matching lines before headers. Preserve deterministic fallback, exclusions and byte limits.
- [ ] Run the same tests and all spec-draft tests. Replay the pinned accepted input offline, verifying ranking, identity and connection evidence before any retry. Do not treat this as live proof.
- [ ] Commit the focused diff, run required lint and vgate before push and require exact-head independent review and green CI.
