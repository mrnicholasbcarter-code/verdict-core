# Tasks

## 1. Own worktree (#1383)

- [ ] Add a worktree context manager that creates `<home>/repos/<key>/deliver/<run id>/push/worktree` (explicit repository root; home outside every checkout) with `git worktree add --detach <path> <integration commit>`, verifies HEAD and a clean tree, and on exit runs `git worktree remove --force` then `git worktree prune`. Verify: `tests/test_deliver_worktree.py::test_dirty_caller_checkout_at_another_commit_is_untouched`.
- [ ] Add `resolve_repository(root)` (shared module delivery owns; built and shipped independently of #1434): explicit root, normalized identity, key `<owner>-<repo>-<12 hex>`, no run, no cwd, no network; the doctor imports it. Verify: `tests/test_repository_identity.py::test_ssh_and_https_origins_give_one_key`, `::test_different_repositories_never_share_a_key`, `::test_resolves_before_any_run_exists`.
- [ ] Resolve the home as `<verdict_home()>/repos/<key>/deliver/` and refuse `home_inside_checkout` when it is inside the root or any worktree of the repository; write nothing inside a checkout. Verify: `tests/test_deliver_worktree.py::test_home_inside_a_checkout_is_refused` and `::test_delivery_writes_nothing_inside_any_checkout`.
- [ ] Add `--repo DIR` (default: git top-level of the working directory, resolved once). A run directory outside any checkout works. Verify: `tests/test_deliver_service.py::test_run_directory_outside_a_checkout_is_accepted`.
- [ ] Add the `read_run_binding(run id)` port and the verifier: autonomous delivery requires a binding matching run id, repository, issue, content digest and integration receipt before any push, PR or `gh` mutation; none or unreadable -> `run_binding_missing`; any difference, or commit absent, recorded repository differing, or origin mismatch -> `run_repository_mismatch`; never fall back. Test against a fake store (independent of #1434). Verify: `tests/test_deliver_binding.py::test_missing_binding_is_run_binding_missing`, `::test_unreadable_binding_is_not_downgraded`, `::test_shared_history_fork_is_refused_though_the_commit_exists`, `::test_each_binding_field_mismatch_is_refused`, `::test_matching_binding_proceeds_and_records_bound`, `::test_refusal_happens_before_any_push_or_gh_call`, `::test_run_from_another_repository_is_refused`.
- [ ] Add `--manual-unbound` as the only way to deliver a run without a binding: commit, recorded-repository and origin checks only; record `binding: manual_unbound`; never selected by delivery itself. Verify: `tests/test_deliver_binding.py::test_manual_unbound_runs_the_legacy_checks_and_is_recorded`, `::test_manual_mode_is_never_chosen_automatically`, and a CLI test that no launcher or controller path passes the flag.
- [ ] Take `<home>/repos/<key>/deliver/<run id>.lock` with a non-blocking exclusive `flock` for the whole delivery; end with `delivery_in_progress` when held. Verify: `tests/test_deliver_worktree.py::test_second_delivery_of_same_run_is_refused`.
- [ ] Sweep delivery worktrees (only under `<home>/repos/<key>/deliver/`) whose lock is free before creating a new one; never touch a held lock or a repair worktree. Add `test_sweep_ignores_repair_worktrees` and `test_delivery_from_an_unrelated_directory_uses_the_named_repository` to the same file. Verify: `tests/test_deliver_worktree.py::test_sweep_removes_orphan_and_spares_live_delivery`.
- [ ] Remove the worktree after the push and before the ready gate; on gate rejection, push timeout, `SIGINT` and `SIGTERM` too. Verify: `tests/test_deliver_worktree.py::test_worktree_removed_on_success_rejection_timeout_and_signals`.
- [ ] Add `--push-from DIR` to `parsers_deliver.py` and `dispatch.py`; with it, create no worktree and keep `worktree_not_at_integration_commit`. Verify: `tests/test_deliver_service.py::test_push_from_keeps_the_checkout_refusal`.
- [ ] Give the extra cross-family review its own lazy short-lived worktree at `<home>/repos/<key>/deliver/<run id>/review/worktree` instead of `Path.cwd()`. Verify: `tests/test_deliver_review.py::test_review_reads_integration_commit_not_caller_checkout`.
- [ ] Assert no `uv sync` or virtualenv is created in the delivery worktree. Verify: `tests/test_deliver_worktree.py::test_no_environment_is_built`.

## 2. Pending record and adoption (#1367 finding 1)

- [ ] Add `delivery-pending.json` (schema `verdict.delivery-pending/v1`), written atomically after publish and before the ready gate; remove it after the final record. Verify: `tests/test_deliver_service.py::test_pending_record_is_written_before_the_ready_gate`.
- [ ] End with `record_write_failed` before the gate when the pending write fails. Verify: `tests/test_deliver_service.py::test_pending_write_failure_leaves_a_draft_and_runs_no_gate`.
- [ ] Write `delivery-ready-evidence.json` atomically (repository, PR, exact head, review result, check conclusions) after the gate passes and before `gh pr ready`; failure ends `record_write_failed` with no `gh pr ready`. Verify: `tests/test_deliver_service.py::test_evidence_is_written_before_gh_pr_ready_and_failure_blocks_ready`.
- [ ] Resume from a pending record: no push or create, read the PR, `pr_not_open`, `head_moved`, or run the gate on a draft. Verify: `tests/test_deliver_service.py::test_resume_from_pending_record`.
- [ ] Add `adopted_ready`: identity plus recorded evidence for the exact head, or revalidation on the current head; keep `pr_not_draft` for unproven identity; never call `gh pr ready` while adopting. Verify: `tests/test_deliver_service.py::test_retry_after_failed_final_write_adopts_the_ready_pr`, `::test_foreign_ready_pr_stays_pr_not_draft`, `::test_pr_readied_by_hand_after_failed_checks_is_revalidated_not_adopted`, `::test_evidence_for_an_older_head_is_revalidated`.
- [ ] Accept a head only if it is the integration commit or the tip of a verified recorded repair chain; until repair records exist, the integration commit only. Verify: `tests/test_deliver_service.py::test_unrecorded_head_is_not_accepted`.
- [ ] Reject a pending record that differs from the plan with `delivery_record_mismatch`. Verify: `tests/test_deliver_service.py::test_pending_record_mismatch`.

## 3. Repository from origin (#1367 finding 3)

- [ ] Move `_GITHUB_REMOTE` from `verdict/doctor_diagnostics.py` into the single shared origin resolver that delivery owns, import it from the doctor, and resolve `OWNER/REPO` once from the run's repository; add `origin_unresolved`. Verify: `tests/test_deliver_publish.py::test_origin_resolution_forms_and_refusal`.
- [ ] Pass `--repo` on `gh pr list|create|view|ready` and `gh issue view`, and literal `repos/OWNER/REPO/...` on `gh api`. Verify: `tests/test_deliver_publish.py::test_every_gh_call_names_the_repository`.
- [ ] Fork-style origin plus a differing `upstream` remote: scan every recorded argv. Verify: `tests/test_deliver_publish.py::test_fork_checkout_targets_origin_not_upstream`.
- [ ] Record `repository` in the pending, evidence and final records and fail a changed origin with `delivery_record_mismatch`. Verify: `tests/test_deliver_service.py::test_repository_changed_between_attempts`.

## 4. Spec and docs

- [ ] Archive order: `verdict-deliver` first, then `deliver-hands-off`. Verify: `openspec archive verdict-deliver -y && openspec archive deliver-hands-off -y` in a scratch copy.
- [ ] Assert delivery performs no label operation and applies no merge label. Verify: `tests/test_deliver_publish.py::test_delivery_client_has_no_label_or_merge_operation`.
- [ ] Update `docs/` for `--push-from`, `adopted_ready`, `origin_unresolved`, `delivery_in_progress`, the pending record and the evidence record. Verify: `uv run python scripts/check_doc_links.py`.

## 5. Post-merge checks

Each check is run by hand on installed main after merge and its raw output is the proof.

- [ ] (post-merge) Launcher check from #1383: with the installed-main launcher, `orchestrate` then `deliver` with no git command between them ends with a draft PR on installed main, and `git worktree list` shows no delivery worktree afterwards.
- [ ] (post-merge) With a deliberately dirty checkout on another branch, run `verdict deliver` for a completed run on installed main and confirm `git status` and `git rev-parse HEAD` in that checkout are unchanged.
- [ ] (post-merge) Kill a live `verdict deliver` with `SIGKILL` during the push, run `verdict deliver` again, and confirm the orphan worktree is swept and `git worktree list` is clean.
- [ ] (post-merge) Run `verdict deliver --repo <the repository>` from a working directory in another repository and confirm the worktree, lock and push belong to the named repository; afterwards `git status` shows nothing new in any checkout of either repository and the delivery state is under `<verdict home>/repos/<key>/deliver/`.
- [ ] (post-merge) With #1434's binding store live, deliver a bound run on installed main and confirm `delivery.json` has `binding: bound`; remove the binding and confirm `run_binding_missing` with nothing pushed.
- [ ] (post-merge) Confirm `delivery.json` from a real delivery carries `repository` equal to `origin`'s `OWNER/REPO`.
- [ ] (post-merge) Time one real push gate through the delivery worktree and compare with `design.md`; if it exceeds the 1800 s push timeout, raise the default.
