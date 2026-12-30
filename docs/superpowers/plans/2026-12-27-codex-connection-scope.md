# Codex connection scope implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Keep a usable Codex subscription available without borrowing quota, authorization or price from a different connection.

**Architecture:** Resolve binding and applicable windows before the existing admission, quota and billing decisions. Reuse that resolution in the ladder and at the existing pre-dispatch check. OmniRoute selects the actual account; route-level proof is not account pinning.

**Tech Stack:** Python, pytest, existing Verdict and OmniRoute adapters. No new dependency.

**Spec:** [Approved design A](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1724#issuecomment-8127816923), `openspec/changes/codex-connection-scope/specs/verified-model-projection/spec.md`.

## Global Constraints

- Base `fef56380`, branch `fix/1724-codex-scope`. No edits to the pilot, vendor or unrelated fleet work.
- Preserve hard denials, real route/provider/pool limits, unknown evidence, the quota floor, proof requirements and tier order. No additional probes or paid permissions.
- Use sanitized fixtures, isolated `VERDICT_HOME` and project Python. Never use live calls in tests.

## Review Focus

1. Spark cooldown on an ordinary model, or the reverse: isolate the buckets.
2. Multiple windows: use the last applicable reset per connection, then first safe recovery across alternatives.
3. A 90% cooled account plus a 0% available account must not pass.
4. A binding, lockout or incompatible billing class cannot be rescued by another account.
5. Evidence lost while awaiting a slot must stop dispatch before a worker starts.

---

### Task 1: Resolve scopes before admission

**Files:** `verdict/admission.py`, `verdict/orchestration/connections_snapshot.py`, `tests/test_admission_subscription.py`, `tests/test_provider_quota_truth.py`.

**Interface:** `_connection_limit_until(connection: Mapping[str, Any], *, route_id: str, now: datetime) -> datetime | None` for scoped windows; reuse `_connection_is_viable` and the existing account-form conversion. Keep `QuotaEvidence` and runtime evidence distinct from this window lookup.

- [ ] Add sanitized parameterized tests `test_codex_scope_and_binding` and `test_codex_limit_recovery` in both connection orders. Assert `route in admitted` for a viable unbound sibling and for nonmatching buckets, `route not in admitted` for a bound cooled account, bad or anonymous rescue, a hard denial plus exhaustion, a provider block or an ambiguous scope. Assert the earlier of the per-account latest resets for all-cooled accounts, including expired, overlapping and malformed windows.
- [ ] Run `python -m pytest -q tests/test_admission_subscription.py tests/test_provider_quota_truth.py -k codex`. Confirm failure at the unconditional early veto or wrong recovery timestamp.
- [ ] In `_judge`, resolve concrete account, workspace and pool restrictions before suppressing only account-level cooldown/exhaustion. Match canonical full routes; for Codex use OmniRoute `1644dcc` bucket semantics (`spark`/`bengalfox` versus default `codex`). Preserve conservative handling of unknown keys. Never erase auth/payment observations. Preserve failed test statuses through sanitization.
- [ ] Rerun the two files plus `tests/test_admission.py` and `tests/test_connections_snapshot.py`. Require all passing. Commit `fix(admission): scope Codex windows to eligible connections` with its tests and OpenSpec delta.

### Task 2: Carry the same decision through selection and dispatch

**Files:** `verdict/orchestration/eligibility.py`, `verdict/orchestration/eligibility_report.py`, `tests/test_quota_per_connection.py`, `tests/test_orch_eligibility.py`, `tests/test_orch_runtime.py`.

**Interfaces:** Preserve `capacity_fact(route_id)`, `_assess(route_id, requirements, now)`, `provider_quota(connections, provider, route_id, *, floor)` and `dispatch_blocker(route_id, *, now) -> str | None`. Reuse the scoped helper from task 1 and the existing sanitized `fetch_connections(..., include_quota=True)` adapter for a read-only launch recheck on rescued paths.

- [ ] Add `test_codex_selection_uses_one_selectable_set` for both orderings: assert 90% cooling plus 0% clear is excluded, healthy subscription plus matching cooled subscription remains selectable, and no fallback changes a mixed/unknown pool into an authorized cheap route. Include a genuine provider denial and unknown quota. Add `test_codex_sibling_lost_before_launch`: change the injected snapshot or make it unavailable after selection; assert no executor call or permit consumption.
- [ ] Run `python -m pytest -q tests/test_quota_per_connection.py tests/test_orch_eligibility.py tests/test_orch_runtime.py -k codex`. Confirm failure on first-row billing/window selection, quota mixing or missing launch recheck.
- [ ] Replace first-row use for affected routes in capacity filtering, assessment and launch. Apply quota only to the eligible subset. Require compatibility of every account the gateway could actually choose, not just one preferred account. If bindings, billing or refreshed evidence are ambiguous, block or reselect; never widen a prior exclusion. Keep unrelated providers and existing cache rechecks intact.
- [ ] Run all task tests, then `python scripts/check_lint_gates.py --base origin/main` on the finished branch and `git diff --check`. Require zero failures. Commit `fix(eligibility): verify selectable Codex capacity before launch` with tests and completed tasks.

After clean-tree `vgate`, obtain independent cross-family review of the exact diff and verify PR checks. After authorized merge, verify installed acceptance and read-only `verdict eligibility --no-refresh --json`. Do not claim a live mixed-window recovery without a real mixed-window observation.
