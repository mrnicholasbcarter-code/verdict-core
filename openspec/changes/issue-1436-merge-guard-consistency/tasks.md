# Tasks

## 1. Guards

- [x] 1.1 Accept every field the guards read, and compare the signed binding with them. Verify: `tests/test_merge_guard_compose.py`.
- [x] 1.2 Count only success as green and require proof of server-side enforcement. Verify: `tests/test_merge_guard_guards.py`, `tests/test_merge_submit.py`.
- [x] 1.3 Refuse an unknown family and an unproven login. Verify: the new cases in `tests/test_merge_guard_guards.py`.
- [x] 1.4 Remove the three-ready-runs condition. Verify: `tests/test_merge_binding.py::test_the_first_delivery_needs_no_earlier_ready_runs`.
