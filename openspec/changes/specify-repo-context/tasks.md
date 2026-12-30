# Tasks

## 1. Pinned allowlisted repository grounding

- [x] 1.1 Enforce the strict path allowlist (`CLAUDE.md`, `ETHOS.md`, `AGENTS.md`, non-vendor `verdict/**/*.py`, `openspec/specs/**/*.md`), exclude forbidden directories and non-regular/binary/oversized blobs, and scope `git grep` to `verdict` and `openspec/specs`.
- [x] 1.2 Sanitize and redact full file text before excerpting/slicing, water-fill `entry_point_docs` up to 10 KB with explicit truncation markers, round-robin `tracked_inventory`, and include `data.outcome` keywords up to 24.
- [x] 1.3 Add real-proportion TDD tests in `tests/test_spec_draft_repo_context.py` and verify with pytest, ruff, mypy, `check_lint_gates.py`, and offline checks against commit `961e1f40` for #1728 and #1722.
- [ ] (post-merge) 1.4 Verify live SPECIFY drafting runs on merged `main` ground generated proposals and designs in pinned repo paths without expanding model permissions.
