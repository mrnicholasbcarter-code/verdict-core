# Tasks

## 1. Implementation
- [x] 1.1 Write the tests first (`tests/test_discovery_funnel.py::TestRetiredFreeSuffixEvidenceIsNotFree`); two fail on origin/main for the right reason (stored `free_suffix` counted FREE; recovering route held as FREE) and pass on the branch.
- [x] 1.2 Remove `free_suffix` from `_FREE_EVIDENCE_VALUES` in `verdict/discovery_funnel.py`.
- [x] 1.3 Correct the comments in `verdict/discovery_funnel.py` and `verdict/openrouter_free_set.py`.
- [x] 1.4 Record the `verdict/workers.py` `:free` fallback decision in this change's proposal and design and in the pull request (kept unchanged).

## 2. Verification
- [x] 2.1 Focused tests, `ruff check .`, `ruff format --check .` and `mypy verdict --strict` pass, including `tests/test_serve_capacity_order.py::test_route_name_never_makes_a_route_free` and `::test_route_name_never_makes_a_route_paid`.
- [x] 2.2 Full suite passes.
- [x] 2.3 Strict OpenSpec validation passes.
- [ ] (post-merge) 2.4 On merged main against the operator's real `~/.verdict`, `verdict discovery funnel --json` shows no `free_suffix` key in `stages.free_by_rule`, and `stages.free_by_fact.count` dropped by at most the number of stored `free_suffix` entries (`jq '[.routes[]|select(.capacity_evidence=="free_suffix")]|length' ~/.verdict/health-cache.json`).
