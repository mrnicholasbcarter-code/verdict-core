# Shared planner admission implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Reject out-of-band live drafters before generation and use the planner’s actual admitted choice.

**Architecture:** Extract the existing planner admission steps, not the graph executor. Defer live dependency assembly to SPECIFY so no planner probe is required for approval polling or terminal replay. Keep builder and reviewer evaluation independent of planner exclusions.

**Tech Stack:** Python, pytest, Ruff, strict mypy, existing Verdict selector and metadata store.

**Spec:** `docs/superpowers/specs/2026-12-24-shared-planner-admission.md`, `openspec/changes/story-spec-drafting/design.md` Decision 2 and ADR-051.

## Global Constraints

- `arena_role="planner"`, `role_ordering="strongest_first"`, tools, coding, reasoning, frontier-worthy, minimum 100000 context. Compute once per planning operation using the real inventory and latest fresh ratings.
- No metered or unknown capacity, hardcoded route, fabricated proof, extra generation retry or changed planner threshold. No live issue run. Check concurrent #1434 changes before editing shared files.

## Review Focus

- Missing or stale ratings: stop before a model call.
- Higher-ranked out-of-band route: exclude it; preserve the existing fallback band and tie behavior.
- Metered or unconfirmed choice: refuse before generation.
- No qualified worker or independent reviewer: no publication.
- WAIT_APPROVAL and terminal replay: no draft selector creation.

### Task 1: Share planner policy without changing orchestration

**Files:** `verdict/orchestration/run.py`, `tests/test_orch_planner.py`, `tests/test_planner_confirmation_fallback.py`.

**Interfaces:** Extract `_prepare_planner_band(selector: ModelSelector, now: datetime) -> tuple[BandComputation, MetadataSnapshot, frozenset[str]]` using the current metadata store. Extract `_select_planner_candidate(selector: ModelSelector, *, task_family: str | None, exclude_routes: frozenset[str], exclude_pools: frozenset[str], now: datetime) -> tuple[RouteVerdict | None, tuple[RouteVerdict, ...]]`. Build the shared requirements inside this helper. Preserve `selector.select` choice and considered verdicts. Keep attempt counting, receipts, public signature and failover in `plan_with_failover`.

- [ ] Add tests for `test_planner_band_excludes_outsider_across_attempts` and `test_stale_planner_metadata_stops_before_selection`: assert an outsider never reaches execution, tried pools remain excluded and stale-only metadata causes zero calls.
- [ ] Run `python -m pytest -q tests/test_orch_planner.py tests/test_planner_confirmation_fallback.py`; verify new helper coverage fails before extraction. Preserve existing characterization tests.
- [ ] Extract policy from `plan_with_failover` and consume it there; retain metadata error handling, suffix normalization and band receipt inputs. Do not change worker dispatch.
- [ ] Rerun both suites plus `tests/test_planner_band.py`; require no failures.
- [ ] Commit only the shared admission change and its tests.

### Task 2: Use admission only during live SPECIFY

**Files:** `verdict/orchestration/spec_draft.py`, `verdict/story_run.py`, `tests/test_spec_draft_band_routes.py`, `tests/test_spec_draft_live_wire.py`.

**Interfaces:** Consume Task 1 in `_build_live_specify_draft_deps`; preserve `build_ports` override and `_make_specify_draft_port` result contracts. Use a non-metered selector before confirmation, the verified story task family, and a separate worker/reviewer evaluation without planner restrictions.

- [ ] Add `test_draft_uses_confirmed_planner_not_rank_zero`, `test_unqualified_draft_never_publishes` and `test_poll_does_not_select_drafter`. Assert selected route matches planner for the same rated fixture; missing, stale, out-of-band, metered, unknown or refused choices produce zero generation/publication calls. Preserve worker and reviewer negative tests. Check no selector calls when polling or replaying.
- [ ] Run `python -m pytest -q tests/test_spec_draft_band_routes.py tests/test_spec_draft_live_wire.py` and confirm the old preference-only path fails the regressions.
- [ ] Defer live selection until `_draft_spec` has verified intake and reserved the SPECIFY attempt, never during `build_ports` construction. Derive task family with `fingerprint_task` on the verified goal. Map missing planner qualification to bounded `route_unavailable` evidence rather than NotInstalled. Preserve existing intake, debit, lease, approval and publication gates. Reconcile #1660 first if merged: retain PLAN/EXECUTE registrations, dependency overrides and checkpoint parameters. Run its three new suites alongside local tests on the combined tree.
- [ ] Run `python -m pytest -q tests/test_spec_draft*.py tests/test_story_run*.py tests/test_orch_planner.py tests/test_planner*.py tests/test_merge_guard_surface.py`, `mypy verdict --strict`, Ruff and repository gates. Require green CI and independent review on final head. Confirm a non-editable install rejects an out-of-band fixture with zero model calls. This is not live delivery proof.
- [ ] Commit the adapter and tests; publish a WIP slice referencing #1271 and #1637. Keep both issues open until their live criteria are proven.
