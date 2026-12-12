# Tasks

## 1. Implementation
- [x] 1.1 Write the tests first; they fail on origin/main for the right reason (hints kept past 24 hours) and pass on the branch.
- [x] 1.2 Drop expired, unreadable and far-future hints in `HealthCache._load`, and filter in `rescreen_requests()`.
- [x] 1.3 Add the optional `clock` argument to `HealthCache`.

## 2. Verification
- [x] 2.1 Focused tests, `ruff check .`, `ruff format --check .` and `mypy verdict --strict` pass.
- [x] 2.2 Full suite passes.
- [x] 2.3 Strict OpenSpec validation passes.
- [ ] (post-merge) 2.4 On the operator's real cache after the installed code runs: the hint count in `~/.verdict/health-cache.json` is at or below the number of hints younger than 24 hours, the oldest hint is under 24 hours old, and the cache file is smaller. `jq '.rescreen_requests|length' ~/.verdict/health-cache.json` and `jq '.rescreen_requests|to_entries|min_by(.value)' ~/.verdict/health-cache.json`.
