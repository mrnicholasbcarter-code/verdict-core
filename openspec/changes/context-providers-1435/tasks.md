# Tasks

## 1. Provider stack

- [x] 1.1 Add `verdict/providers/` contracts, SHA tagging, pre-egress redaction
  and L0/L1/L2 disclosure.
- [x] 1.2 Implement docs, ADR, Hindsight (local/GCP/Cloudflare), code
  intelligence and research providers with fail-open timeouts.
- [x] 1.3 Wire providers into `build_worker_context`.
  Verify: `uv run python -m pytest -q tests/test_context_providers.py`

## 2. ResearchBasis

- [x] 2.1 Add `ResearchBasis.node_pack()` compiling provider units.
- [ ] 2.2 Call `node_pack` and `record_context_consumption` from
  `hydrate_with_research_pack`.
  Open: `node_pack` is wired in tests only; the production caller is missing.
  Verify: `uv run python -m pytest -q tests/test_context_providers.py tests/test_context_provenance.py`

## 3. Tests

- [x] 3.1 Cover providers, disclosure, redaction, timeouts, `source_sha`,
  `node_pack` and consumption receipts.
  Verify: `uv run python -m pytest -q tests/test_context_providers.py`

## 4. Validation

- [x] 4.1 Run focused tests, ruff and strict mypy on the touched modules.
  Verify: `uv run python -m pytest -q tests/test_context_providers.py && uv run ruff check . && uv run mypy verdict --strict`
- [ ] (post-merge) 4.2 On installed main, confirm a live Hindsight recall is
  invoked and the consumed pack digest is recorded.
