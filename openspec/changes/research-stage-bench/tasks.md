# Tasks

## 1. Harness and inputs

Owner: implementer. Verify: `uv run python -m pytest -q tests/test_research_pack_bench.py`

- [x] 1.1 Confirm FU1 never landed the factored harness; add `verdict/bench_harness.py` and import it from RS1.
- [x] 1.2 Commit the closed-story task set and selection criteria.
- [x] 1.3 Write the stop-rule file before any run.

## 2. Bench arms and command

Owner: implementer. Verify: `uv run python -m pytest -q tests/test_research_pack_bench.py`

- [x] 2.1 Arm B: read-only researchers, cited findings, uncited findings dropped.
- [x] 2.2 Arm B synthesis: read each cited source, drop failed citations, count errors.
- [x] 2.3 Arm C: pad arm A to arm B's size; mark `size_control_invalid` outside the rule.
- [x] 2.4 Add `verdict bench research-pack` with stop rule, consent and budget gates.

## 3. Report and tests

Owner: implementer. Verify: `uv run python -m pytest -q tests/test_research_pack_bench.py`

- [x] 3.1 Report the five metrics per arm, per-task detail, stop-rule hash and researcher caps.
- [x] 3.2 Fixture tests: arm isolation, citation dropping, size control, stop-rule refusal, read-only tools.

## 4. Live evidence

Owner: operator. Verify: post-merge live run.

- [ ] (post-merge) 4.1 Run the first ~6 tasks live; commit the report under `docs/proof/research-bench/`.
- [ ] (post-merge) 4.2 Record the operator decision: adopt, change or drop.
