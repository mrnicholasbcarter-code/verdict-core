# Tasks

## 1. Implementation and verification

- [x] Persist intent before invoking create; reconcile on retry without another create. Verify: `tests/test_deliver_service.py::test_lost_create_response_does_not_create_again`.
- [x] Recover a uniquely linked visible draft; leave unrelated drafts unconfirmed. Verify: `tests/test_deliver_service.py::test_resume_recovers_only_linked_draft`.
- [x] Preserve retry for failures before create. Verify: `tests/test_deliver_service.py::test_failure_before_create_can_be_retried`.
- [ ] (post-merge) Independently confirm installed-main delivery acceptance and complete the story evidence before closeout.
