# Tasks

## 1. Gateway authentication

Verification: focused redirect and client-header tests; ruff, mypy, lint gates and strict OpenSpec validation.

- [x] 1.1 Resolve the gateway API key lazily in the live-routing client and add a Bearer header only when present.
- [x] 1.2 Disable automatic redirect following for live-routing HTTP requests.
- [x] 1.3 Test authenticated initial requests, redirect refusal and no-key client behavior.
- [x] 1.4 Document the live-routing gateway authentication requirement and scenarios.
