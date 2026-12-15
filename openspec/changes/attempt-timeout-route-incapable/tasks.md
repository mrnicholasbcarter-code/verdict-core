# Tasks: attempt timeouts and the route health cache

Each task is one PR. Tests live in `tests/` and are named in full. Both test files are new.

## 1. Attempt timeouts stay in the run
- [ ] 1.1 Route a `timeout` failure to `cool_for_run` for `failure.cooldown_seconds` and stop
      writing it to the shared health cache and the selector state file. Keep the `cooldown`
      run event. Every other failure category is unchanged.
      Tests (new `test_health_attempt_timeout.py`):
      `::test_timeout_writes_neither_shared_store` asserts both destinations,
      `::test_timeout_cools_route_for_this_run`, `::test_timeout_cooldown_expires`,
      `::test_two_runs_share_stores_without_cross_cooling`,
      `::test_provider_failure_keeps_machine_scope`,
      `::test_other_route_scope_failure_still_recorded`.
- [ ] 1.2 Make the pre-dispatch recheck read the run map, so a route cooled by 1.1 is not
      launched for another node of the same run.
      Tests: `test_health_attempt_timeout.py::test_predispatch_recheck_honours_run_cooldown`.

## 2. Concurrency regression guard
- [ ] 2.1 [independent] Tests only, no source change. Several spawned processes each record a
      different route through `merge_and_save`; every entry is present afterwards.
      Tests (new `test_health_cache_concurrency.py`):
      `::test_parallel_process_writers_do_not_lose_entries`.
