# Tasks: attempt timeouts and the route health cache

Each task is one PR. Tests live in `tests/` and are named in full.

## 1. Write side
- [ ] 1.0 Prove where a timeout cooldown lands: run-local ledger only, or the shared health cache.
      Tests: `test_health_attempt_timeout.py::test_timeout_cooldown_destination_is_asserted`.
- [ ] 1.1 Record an attempt timeout under category `attempt_timeout` with run-local scope and
      expiry, if task 1.0 shows it reaches the machine-wide cache.
      Tests: `test_health_attempt_timeout.py::test_timeout_is_not_machine_wide`,
      `::test_timeout_expires`, `::test_provider_failure_keeps_machine_scope`.
- [ ] 1.2 Route cooling ignores `attempt_timeout` entries from other runs.
      Tests: `::test_cooling_ignores_other_runs_timeouts`,
      `::test_cooling_still_honours_provider_failure`.

## 2. Concurrency
- [ ] 2.1 Verify every health cache writer uses the existing locked mutate callback, add one for any that does not, and make a corrupt file fail closed.
      Tests: `test_health_cache_concurrency.py::test_parallel_writers_do_not_lose_entries`,
      `::test_corrupt_file_is_unknown_not_healthy`.

## 3. Acceptance
- [ ] 3.1 Two parallel runs on a shared cache: a timeout in one does not cool the route in
      the other.
      Tests: `::test_two_runs_share_cache_without_cross_cooling`.
