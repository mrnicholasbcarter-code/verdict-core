# Tasks

## 1. Worker isolation

- [x] 1.1 Add `worker_isolation.py` with real-path containment, role write bounds,
      GitHub mutation refusal and token stripping. Verify: `tests/test_worker_isolation.py`
      covers `..`, `.`, symlink escape, missing fields and mutation commands.
- [x] 1.2 Wire reviewers, research pack writes and OpenCode worker env through the
      isolation helpers. Verify: review and executor tests still pass.

## 2. CI triage

- [x] 2.1 Add `ci_triage.py` and call it from `diagnose_red_ci`. Verify:
      `tests/test_ci_triage.py` separates infra, flake, code and missing fields.

## 3. Exact-head merge readiness

- [x] 3.1 Add `merge_readiness.py` and call it from the ready gate before merge-guard
      recording. Verify: `tests/test_merge_readiness.py` and ready-gate tests; no merge.

## 4. Gates

- [x] 4.1 Run focused pytest, ruff, strict mypy, reachability and lint gates.
      Verify: the commands in the pull request.
- [ ] (post-merge) 4.2 Record live pool denial and exact-head readiness on installed main.
