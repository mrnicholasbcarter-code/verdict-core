# Tasks

## 1. Account and bucket scope

- [x] 1.1 Prove order-independent admission, bucket isolation, binding, overlapping resets and hard denials with sanitized fixtures.
- [x] 1.2 Resolve applicable windows per eligible connection without suppressing global limits.

Verify with `python -m pytest -q tests/test_admission_subscription.py tests/test_provider_quota_truth.py tests/test_admission.py tests/test_connections_snapshot.py`.

## 2. Selection and dispatch

- [x] 2.1 Verify quota, billing, authorization and launch revalidation use compatible selectable connections; prove revocation before worker start.
- [x] 2.2 Run focused tests and repository gates.
- [ ] (post-merge) 2.3 Verify installed acceptance and read-only eligibility; record actual mixed-window evidence separately when available.
