# Tasks: S04 merge guards

Each task is one PR. Tests live in `tests/` and are named in full.

## 1. Skeleton
- [ ] 1.1 Add `merge_guard.py` with `evaluate()` and the eight guard modules as refusing
      stubs. Read the enable switch from operator policy, default off.
      Tests: `test_merge_guard.py::test_refuses_with_switch_off_and_all_evidence_valid`,
      `::test_unbuilt_guard_refuses`, `::test_unknown_or_unreadable_field_refuses`.
- [ ] 1.2 [independent] Surface tests only, no source change.
      Tests: `test_merge_guard_surface.py::test_no_verdict_module_invokes_gh_pr_merge`;
      extend `test_deliver_github_surface.py` to fail on a merge, approve, close or label method.

## 2. Guards (each needs 1.1; write scopes are disjoint)
- [ ] 2.1 [independent] `merge_origin.py`: home is per repository and never from the
      working directory; origin comes from the shared resolver. Scope also covers locating
      that resolver in the delivery component, or adding it there if absent (not in the
      merge modules). Test: `::test_resolver_is_the_single_origin_source`.
      Tests: `test_merge_origin.py::test_refuses_unresolved_or_mismatched_origin`,
      `::test_home_never_taken_from_cwd`.
- [x] 2.2 [independent] `merge_trust.py`: validate the A1.1 signature against the pinned
      account ID and key held outside the checkout.
      Tests: `test_merge_trust.py::test_refuses_shared_login_label_without_operator_proof`,
      `::test_refuses_replayed_confirmation`, `::test_refuses_tampered_policy_file`,
      `::test_refuses_missing_revoked_or_changed_anchor`, `::test_refuses_unreadable_signature_store`.
- [x] 2.3 [blocked: #1434] `merge_binding.py`: read the run binding; keep no copy.
      Tests: `test_merge_binding.py::test_refuses_when_ledger_unavailable`,
      `::test_refuses_incomplete_event_history`, `::test_refuses_label_before_design_merge`,
      `::test_refuses_old_signature_after_pr_replaced_or_rebound`,
      `::test_refuses_without_three_consecutive_unscoped_ready_runs`.
- [x] 2.4 [independent] `merge_checks.py` and `ready_gate.py`: exact head, exact base,
      effective required checks.
      Tests: `test_merge_checks.py::test_refuses_changed_head`,
      `::test_refuses_base_advance_or_retarget`, `::test_refuses_stale_reviewed_base`,
      `::test_refuses_ruleset_only_check_missing`, `::test_refuses_wrong_check_source`,
      `::test_refuses_replayed_evidence_after_head_or_base_moved_back`.
- [x] 2.5 [blocked: #1434, #1455] `merge_review.py`: independent review of the full diff.
      Tests: `test_merge_review.py::test_refuses_unknown_authorship`,
      `::test_refuses_same_family_reviewer`, `::test_refuses_incomplete_diff_or_impact_coverage`.
- [x] 2.6 [blocked: #1434; after 2.2] `merge_scope.py`: risk tier and train membership.
      Tests: `test_merge_scope.py::test_refuses_medium_build_with_unrelated_edit`,
      `::test_refuses_low_raised_to_medium_before_and_after_opt_in`,
      `::test_requalifies_only_with_changed_design_fresh_label_and_fresh_signature`,
      `::test_refuses_second_ready_story_d28`, `::test_refuses_unknown_train_membership`,
      `::test_train_case_has_no_manual_standalone_fallback`.
- [x] 2.7 [blocked: #1434] `merge_submit.py`: at-most-once claim and reconcile, with an
      injected submitter. The production submitter refuses.
      Tests: `test_merge_submit.py::test_two_controllers_race_one_submission`,
      `::test_interrupt_before_and_after_submission_never_resubmits`,
      `::test_lost_server_reply_reconciles`, `::test_refuses_duplicate_or_ambiguous_merge`,
      `::test_refuses_interrupted_ci_repair`, `::test_refuses_missing_server_side_enforcement`,
      `::test_wrong_destination_blocks_closeout`, `::test_production_submitter_refuses`.
- [ ] 2.8 [blocked: #1452] Isolation test only.
      Test: `test_merge_isolation.py::test_candidate_code_cannot_reach_merge_identity_label_approve_or_vgate_push`.
- [ ] 2.9 [independent] `merge_binding.py`: remove the three-ready-run precondition
      (ADR-052 Amendment 2, accepted 2026-12-30). Every other binding refusal stays.
      Test: `test_merge_binding.py::test_first_delivery_needs_no_prior_ready_runs`.

## 3. Operator steps (not agent work)
- [ ] 3.1 Pin the merge account ID and public key in operator policy and verify the fingerprint.
- [ ] 3.2 Demonstrate with the real merge identity that a base advance, rewind, retarget,
      label removal or switch disablement before the commit point prevents the merge.
      Record the protections and the denied race cases.

## 4. Close
- [ ] 4.1 Run `openspec validate issue-1436-s04-merge-guards --strict` and the tests above.

Enablement (signed grant, A6) is a later change. No task here turns merge on.
