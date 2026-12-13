# Tasks

## 1. Build

- [x] 1.1 Failing tests for the row (stale, fresh, boundary, linked worktree, plain checkout, unknown installed main, live git process, report-only, wiring, verified stable replacement remeasurement, in-place mutation retry, and exhausted repeated-replacement retry)
- [x] 1.2 `installed_main_lock_rows` and `_lock_holders` (best-effort read-only `/proc/<pid>/task/<tid>/fd` scan) in `verdict/doctor_diagnostics.py`, wired into the "Installed services" section
- [x] 1.3 Focused tests, ruff check, ruff format --check, mypy --strict, doc links, reachability ratchet
- [x] 1.4 Full suite and `scripts/check_lint_gates.py`

## 2. Live checks

Verification method: run on the host and record the doctor output as proof.

- [ ] (post-merge) 2.1 On the host with installed main at merged main, `touch` an `index.lock` in the installed-main worktree's git directory, back-date it, run `verdict doctor` and record the failed row; remove the lock and record that the row is gone
