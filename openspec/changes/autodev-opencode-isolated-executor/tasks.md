# Tasks

Build plan for OC2a (#1301). #1299 (OC1) has merged; task 1.1 records the drift since this plan was
written. Every spec scenario has one test below, named `test_` plus the scenario title in snake case; a
scenario with no test here is a defect in this plan.

Conventions for every task:

- Until #1306 merges, run tests and any command that writes state with
  `TESTENV='env HOME=/tmp/oc2a-home VERDICT_HOME=/tmp/oc2a-home/.verdict'`.
- Test first: show each test failing before its code exists (and each guard's test failing with
  the guard removed), then passing. Put the output in the PR.
- Tests that call `run_autodev` pass `mechanical=False` and `store=ReceiptStore(":memory:")`
  (the mechanical tier runs ruff in the user's tree and the default ledger writes
  `repo/.verdict/receipts.db`), except the tests that exercise the mechanical tier, which use a
  fake `runner`.
- No test calls a live model, a probe or the real `opencode`: the OpenCode executor is a stub
  with `async run(...)` or a fake binary. Faults and races are injected by monkeypatching the
  one `os` call, or through a `hooks` mapping (phase name to callable) on the function under
  test; no sleeps. An interrupt test patches that one call so that it performs the real operation
  and then raises `KeyboardInterrupt`. Where a test compares "the complete tree", it uses the
  definition of byte-identical in the spec delta ("before the attempt" is the moment `execute_unit`
  is called) and compares directory sets too.
- Each task's tests are one class in the test file, named on its Verify line (`file::Class`). A
  Verify command never uses `-k`: it names a file or a class, so it runs exactly the tests the task
  names. Task 7.1 runs the complete files.
- Only tasks 1.1, 3.2 and 5.1 import OC1 code. Tasks 2 to 4 otherwise depend on the stub contract only;
  task 3.2 pins that stub's parameters to the real `OpenCodeExecutor.run`.
- Groups 3 to 5 were built code-first: the new tests were written after the code under test, and their red evidence is the same tests run against the tree without that code (counts in each Evidence line) plus each guard's test failing with the guard removed.
- Tests of the readiness check and the CLI pin `VERDICT_OPENCODE_BIN`, `VERDICT_SERVE_URL` and the
  serve-token and key providers to fakes: this host has opencode installed and `verdict serve` running,
  and a test that reaches either would pass for the wrong reason.

## 1. Preconditions

- [x] 1.1 Confirm #1299 is merged to main. Re-read what the design took from it [U]: the
      `OpenCodeExecutor.run(prompt, *, route_id, cwd, timeout_seconds)` signature and that it
      never raises, the `harness`, `env=` and binary-resolver symbols, `PINNED_VERSION`, the
      context file and its byproduct handling, the serve base-URL setting and the credential
      source. Record each difference in design.md under "Drift after #1299" and adjust tasks 3
      and 5 before coding. Re-read #1313's state. Files: design.md. Verify:
      `git log origin/main --oneline -- verdict/orchestration/executor_opencode.py` lists the
      OC1 merge, and `$TESTENV uv run --frozen python -c "from verdict.orchestration.executor_opencode import OpenCodeExecutor, PINNED_VERSION"` exits 0.
      Evidence: the log lists `b0010c10` (OC1) and `44be580c` (#1339), the import exits 0 and prints
      `2.3.2`; design.md "Drift after #1299" records #1336, #1338 and #1339 and the adjustments to
      tasks 3 and 5 are made in this commit.
- [x] 1.2 Carried review finding 1, ignored owned new files (Codex on #1319). Spec scenarios
      "Ignored owned new file", "Ignored and plain owned new files", "Ignored absent owned file
      refused" and "Ignored and plain absent owned files refused". Both remedies the finding offers are
      built: `preflight` refuses an owned absent path that an ignore rule matches (the policy: `git
      status` and so `changed_files` would not show it), and `attempt_delta` never drops an owned path as
      a byproduct (the fail-safe). Ticked when the tests named in tasks 2.2 and 3.3 pass and each fails
      with its guard removed. Files: none of its own. Verify:
      `$TESTENV uv run --frozen python -m pytest -q -n 2 "tests/test_autodev_opencode.py::TestDelta::test_ignored_owned_new_file" "tests/test_autodev_opencode.py::TestDelta::test_ignored_and_plain_owned_new_files" "tests/test_autodev_opencode.py::TestPreflight::test_ignored_absent_owned_file_refused" "tests/test_autodev_opencode.py::TestPreflight::test_ignored_and_plain_absent_owned_files_refused"`.
      Evidence: `TestDelta::test_ignored_owned_new_file`, `TestDelta::test_ignored_and_plain_owned_new_files`, `TestPreflight::test_ignored_absent_owned_file_refused` and `TestPreflight::test_ignored_and_plain_absent_owned_files_refused` pass; with the owned-path precedence removed (`delta-owned-precedence-off`) or the ignored-absent refusal removed (`pre-absent-ignored-off`) they fail.
- [x] 1.3 Carried review finding 2, created-directory identity on rollback (Codex on #1319). Spec scenario
      "Created directory replaced" and the identity rule in the restore requirement. The transfer records
      device and inode of each directory it creates; restore checks them before removing it and treats a
      replacement as not restored. Ticked when the test named in task 2.4 passes and fails with the
      identity check removed. Files: none of its own. Verify:
      `$TESTENV uv run --frozen python -m pytest -q -n 2 "tests/test_autodev_opencode.py::TestRestore::test_created_directory_replaced"`.

      Evidence: `TestRestore::test_created_directory_replaced` passes; with the identity comparison removed it fails (mutation `restore-dir-identity-off`).
## 2. The attempt tree (no OpenCode needed)

- [x] 2.1 Seed (D2, D3). `seed_attempt_tree(repo, parent_dir, owned_files)`: `--no-local` clone,
      remove `origin`, overlay from `git status --porcelain=v1 -z --untracked-files=all`
      (a status with `R` or `C` consumes the following source record: copy the destination's
      working-tree bytes, remove the source when the user's tree lacks it), take M0, refuse by
      name for no HEAD, a submodule, a nested repository, an unsafe component or a limit.
      Files: `verdict/autodev_opencode.py`, `tests/test_autodev_opencode.py`. Verify:
      `$TESTENV uv run --frozen python -m pytest -q -n 2 tests/test_autodev_opencode.py::TestSeed`
      with `test_clone_shares_nothing_with_the_repository`, `test_dirty_state_is_carried_over`,
      `test_staged_rename` (`git mv`; the clone has `new.py` and no `old.py`),
      `test_staged_rename_whose_destination_was_then_modified` (`git mv` then edit; the clone
      has the edited bytes and no `old.py`), `test_owned_files_hold_working_tree_bytes` (an
      `eol` attribute), `test_seed_refused_before_any_worker_starts` (one case per refusal, no
      directory left). The rename tests and the dirty-state test also assert the user's
      repository is byte-identical after seeding, and a `-z` record for a path containing a
      space parses as one path.
      Evidence: `TestSeed` green; each guard (clone sharing, remote, rename source, owned bytes from the user's tree, deleted files, nested repository, submodule, no HEAD, `.git` component, seed limit) was removed in turn and its named test failed.
      Review finding 3 (Codex on 0501d65e): the removal pass followed the clone's committed symlink `d` and
      unlinked an outside `victim`. Removal and copy now open every ancestor `O_NOFOLLOW` from one descriptor
      for the clone's root (`_remove_in_tree`, `_copy_into_tree`, one `_remove_entry` primitive built from
      `unlink`, `rmdir` and `fchmod` relative to descriptors; `os.symlink` joins the required `dir_fd`
      operations), and a seed failure is an `AttemptFailedError`. Tests in `TestSeed`:
      `test_removal_does_not_follow_a_symlinked_ancestor` (parametrised file and directory: a committed
      symlink `d`, a real directory in its place in the user's tree, an owned absent `d/victim`),
      `test_copy_does_not_write_through_a_symlinked_ancestor` and `test_removal_of_a_directory`.
      Evidence (round 1): the first test failed before the fix in both cases (the outside file and
      directory were gone); the other two passed before and are guards: each failed with its line mutated
      (an ancestor opened following links, a symlink ancestor kept, a directory not emptied).
      Review round 2, finding 4 (Codex on 1470a171): each overlay file was read against the whole
      `MAX_SEED_BYTES` and all were kept in memory (`loaded`) before the manifest checked the total, so
      several large dirty or untracked files could allocate many times the budget. The files the overlay
      reads now share one byte budget and one file budget while they are loaded (`_read_user_file` takes
      what is left; only files and symlinks kept in memory count). Tests in `TestSeed`:
      `test_overlay_bytes_share_one_budget_while_they_are_loaded` (four 3,000-byte files, untracked and
      modified, against a 4,096-byte budget; at most the budget plus one chunk is read from the user's
      tree), `test_overlay_file_count_is_bounded_while_the_files_are_loaded` (at most limit + 1 loads) and
      `test_deleted_files_do_not_count_against_the_overlay_limits` (a guard).
      Evidence (round 2): the first three failed before the fix (17,086 and 17,060 bytes read against 5,120
      allowed; 6 loads against 4) and passed after; the guard passed before and failed with the count
      taken over every loaded path; the per-file byte limit and the missing count check each failed
      their named test when put back.
- [x] 2.2 Manifest and delta (D4). `attempt_delta(tree, repo, unit, hooks=None)` (the tree carries M0) builds M1 with a
      descriptor-relative walk (root opened `O_DIRECTORY`; `scandir` on each directory
      descriptor; children opened `O_DIRECTORY | O_NOFOLLOW` relative to their parent; files
      `O_NOFOLLOW | O_NONBLOCK` then `fstat`), applies the byproduct rule (new, unowned, ignored paths are dropped) through
      `git check-ignore --no-index -z --stdin` in the user's repository, then ownership on leaf
      entries, the regular-file rule and the empty-delta rule, and reads each delta file once.
      It never runs git in the tree. Files: `verdict/autodev_opencode.py`,
      `tests/test_autodev_opencode.py`. Verify: `$TESTENV uv run --frozen python -m pytest -q -n 2 tests/test_autodev_opencode.py::TestDelta`
      with `test_planted_git_configuration_is_inert`, `test_git_state_does_not_change_the_result`
      (edit, `git add`, `git commit`, revert), `test_a_new_owned_file_in_a_new_directory`,
      `test_directory_and_file_swapped`, `test_special_files_in_the_attempt_tree` (a FIFO would
      hang without `O_NONBLOCK`), `test_a_regular_file_replaced_by_a_fifo_during_validation` and
      `test_ancestor_directory_swapped_during_validation` (both through a `hooks` seam between
      the metadata read and the open), `test_ignored_byproduct` (a new path in a user-ignored directory is dropped),
      `test_ignored_owned_new_file` and `test_ignored_and_plain_owned_new_files` (task 1.2: an owned
      path is never dropped as a byproduct, alone or beside a plain owned file),
      `test_a_worker_cannot_hide_a_path_by_editing_gitignore`; plus
      `test_ignored_path_present_at_seed_is_not_a_byproduct`, `test_owned_delete_is_in_the_delta`,
      `test_mode_only_change_is_in_the_delta`, `test_symlink_in_an_owned_path_is_rejected`,
      `test_delta_hash_mismatch_is_error`, `test_file_over_the_limit_is_a_named_refusal` and
      `test_tree_over_the_limit_is_a_named_refusal`.
      Evidence: `TestDelta` green; removing the `.git` skip, the ownership check, the ignore filter, the owned-path precedence, the worker-tree ignore read, the special-file rule, the empty rule, `O_NONBLOCK`, `O_NOFOLLOW`, the hash recheck or the file limit each failed its named test.
      Review findings 6 and 2 (Codex on 0501d65e), and the tree-root open: the walk hashed each file with no
      read limit, so a huge or growing worker file was read to its end before the byte budget was checked;
      it now hashes with what is left of the budget and stops there (`_OverLimitError` goes through
      `limit_error`). `attempt_delta` opened the tree by path twice with the worker able to replace the
      directories above it; it now opens it once, accepts only the device and inode recorded at seed
      (`AttemptTree.identity`) and uses that descriptor for the walk and every read. Tests in `TestDelta`:
      `test_manifest_hashing_stops_at_the_byte_budget` (parametrised: one huge file; three files that
      together exceed the budget; counts the bytes `os.read` returns, at most the budget plus one chunk),
      `test_seed_walk_stops_at_the_byte_budget`, and `test_git_only_changes_to_unowned_files_are_not_a_change`
      (finding 2, the documented limit: an empty commit, and an index-only edit committed while the working
      tree is put back, leave the delta at the owned file). `test_a_tree_reached_through_a_replaced_attempt_directory_is_not_read`
      is in `TestAttemptDirectory` (task 3.5).
      Evidence (round 1): the byte-budget tests failed before the fix (1,048,588, 6,012 and 1,048,743 bytes
      read against a limit of 4,096 plus 1,024); the git-only test passed before and is a guard that fails
      when the top-level `.git` is walked.
- [x] 2.3 Transfer (D6). `transfer(delta, user_repo, m0, journal, hooks=None, *, root_identity)`: the read-only phase
      (each path resolved from a root descriptor with `O_DIRECTORY | O_NOFOLLOW`; the user's file
      opened relative to its parent with `O_NOFOLLOW | O_NONBLOCK` and checked by `fstat` before it
      is read; kind, mode and SHA-256, or absence, compared with M0; limits), then the write phase (each
      mutation (`mkdir` by descriptor, rename over a target, unlink) is appended to `journal`, with the
      path's prior and intended state, before the call that makes it, and a created directory's device
      and inode are recorded in its entry as soon as `mkdir` has returned; comparison and
      device and inode check repeated before each write; one `replace_file(parent_fd, name,
      data, mode)` helper that creates a unique `.verdict-transfer-*` file with
      `O_CREAT | O_EXCL | O_NOFOLLOW`, writes, sets the mode and renames, and unlinks the
      temporary file by the same descriptor on any failure before the rename succeeds, naming
      an unlink failure without replacing the original error), rolling back through restore
      on any failure after the first write. It refuses where `os.supports_dir_fd` lacks `open`,
      `stat`, `mkdir`, `rename` or `unlink`. Files: `verdict/autodev_opencode.py`,
      `tests/test_autodev_opencode.py`. Verify: `$TESTENV uv run --frozen python -m pytest -q -n 2 tests/test_autodev_opencode.py::TestTransfer tests/test_autodev_opencode.py::TestCrash`
      with `test_owned_file_changed_after_the_seed`, `test_file_appeared_after_the_seed`,
      `test_non_regular_file_in_the_user_s_tree`, `test_edit_between_the_checks_and_the_first_write`
      (through a `hooks` seam), `test_only_the_mode_changed`,
      `test_path_that_escapes_the_root_is_refused` (a crafted `..` or absolute delta path),
      `test_user_file_over_the_limit_is_refused`,
      `test_symlinked_parent`, `test_parent_swapped_for_a_symlink_during_the_transfer`,
      `test_parent_directory_renamed_away_during_the_transfer`,
      `test_a_refusal_on_a_later_path_leaves_no_directory_behind`,
      `test_late_conflict_after_earlier_paths_were_written`,
      `test_rollback_blocked_by_a_later_user_edit`, `test_failure_part_way`,
      `test_temporary_file_removed_after_a_failed_write` (parametrised over the write, the mode
      change and the rename raising `OSError(ENOSPC)`, each for an existing owned file and for a
      new owned file in a new directory; compares the complete tree and the directory set before
      and after), `test_temporary_file_removal_fails_too`, and the crash tests below.
      **Crash tests** (class `TestCrash`). `test_kill_after_the_temporary_write`,
      `test_kill_after_the_first_of_two_renames` and `test_kill_after_the_last_rename` run the
      transfer in a child process (`subprocess` with `sys.executable -I -c`; the child program is a string in the test file) over a repository whose owned files are tracked and unmodified. A `hooks` entry
      prints a ready line and blocks at the named phase; the test reads it, sends `SIGKILL`,
      then asserts: each owned path equals its prior or its new bytes (never torn), at most one
      `.verdict-transfer-*` file exists, `git status --porcelain` lists nothing but owned paths
      and that file, and `git checkout -- <owned paths>` plus removing the created files and
      empty directories leaves the repository byte-identical to its state when the unit started.
      Evidence: `TestTransfer` and `TestCrash` green (the crash tests SIGKILL a child process at the named phase); removing phase one, the pre-write recheck, the mode comparison, the non-regular rule, the unsafe-path rule, the held-directory check, no-follow plus the held check, the rollback, the size limit, the temporary-file cleanup or its naming each failed its named test.
      Push gate (round 1): the push gate runs pytest with the main checkout's interpreter, and the crash
      tests' child (`python -I`, which ignores `PYTHONPATH`) then imported the main checkout's `verdict` and
      failed with `ImportError: cannot import name 'autodev_opencode'` (3 failed). The child now puts the
      package root the test imported first on its `sys.path` (3 passed under that interpreter).
      Review round 3, finding 3 (Codex on 4ee5c0f3): the child's `ready` line was read with an unbounded
      `readline()`, so a child that hung before printing it hung the test (`wait(timeout=30)` was never
      reached), and an assertion before the `SIGKILL` left a live child to be waited for. `kill_during` now reads
      the raw descriptor to a deadline (`read_line`, 30 s by default; a partial line cannot block it), and
      its `finally` kills a child that is still running before it waits. Test in `TestCrash`:
      `test_a_child_that_does_not_say_ready_fails_the_test_within_the_bound` (parametrised: a child that
      never prints, and one that prints another line and then blocks; each is given a 2 s bound and ends by
      itself after 20 s, the test asserts the failure came in under 10 s and that the child was reaped).
      Evidence: with the old unbounded read and no kill in the `finally`, both cases failed
      (`assert 20.02 < 10` and `assert 20.05 < 10`, the child's own 20 s); with the fix they pass in about 2 s each.
      Review round 2, finding 2 (Codex on 1470a171): `_write_item` compared the target and then
      `replace_file` wrote the temporary file, so an edit made during that write was renamed over, and the
      journal held only the seed's bytes. `replace_file` takes a `before_rename` call, made after the
      temporary file is written and immediately before the rename; the transfer's call confirms the held
      directories (device and inode) and that the target's kind, executable bit and bytes still equal what
      was compared, raises `_ConflictError` otherwise, and the path's journal entry is withdrawn (the rename
      was not made) so a first-path refusal is `rejected`. Tests in `TestTransfer`:
      `test_change_while_the_temporary_file_is_written_is_refused` (edit, executable bit, removal; all
      driven from the `after_temp_write` hook),
      `test_file_created_while_the_temporary_file_is_written_is_refused`,
      `test_change_while_a_later_temporary_file_is_written_rolls_back` and
      `test_parent_swapped_while_the_temporary_file_is_written`. Stated limits (spec, "What the third
      comparison guarantees"): a write after the look has read the file and before the rename returns, a
      write through a descriptor open before the rename, a change that leaves kind, executable bit and bytes
      equal, and the deletion's own comparison are not covered; `renameat2(RENAME_EXCHANGE)` was assessed
      and not adopted (design D6).
      Evidence (round 2): all six cases failed before the fix (`DID NOT RAISE AttemptRefusedError` x5, `DID
      NOT RAISE TransferFailedError`) and passed after; with the look's held-directory check removed the
      parent test failed, with the journal withdrawal removed the edit case failed.
      Controller request after `fe1f5b02` (the repository replaced between the seed and the transfer, which
      design D7 had stated as a limit): the transfer reopened the repository by pathname without comparing
      it with the directory the seed read, so a delta of only new files (absent on both sides of the
      comparison with M0) landed in a directory that had taken the repository's name, and a changed or
      deleted file landed there when it held the seeded bytes. The seed now records the device and inode of
      the repository directory it opens (`AttemptTree.root_identity`), `transfer` takes it as the required
      keyword `root_identity` (`execute_unit` passes the seed's record) and refuses the whole attempt with
      `AttemptRefusedError` before it reads any path when the directory it reopened is not that one; the
      journal's `root` is the same recorded value. Tests: `TestTransfer::test_repository_replaced_between_seed_and_transfer`
      (parametrised: a new file, a nested new file, a changed file, a deleted file, each with a copy of the
      repository and an empty directory as the replacement; refused with the one reason, nothing journalled,
      the replacement and the displaced repository byte-identical, no temporary file),
      `TestTransfer::test_repository_renamed_away_and_back_is_transferred_into` (the same directory is
      transferred into and the entries carry the seed's record),
      `TestSeed::test_the_seed_records_the_identity_of_the_repository_root` and
      `TestExecute::test_a_repository_replaced_while_the_worker_runs_is_rejected` (the executor hands the
      transfer the seed's record: the worker's valid edit is `rejected` when the repository is replaced while
      it runs). Verify: `$TESTENV uv run --frozen python -m pytest -q -n 2 tests/test_autodev_opencode.py::TestTransfer tests/test_autodev_opencode.py::TestSeed tests/test_autodev_opencode.py::TestExecute`.
      Evidence: with the record plumbed and the comparison removed, the eight replacement cases failed (six
      `DID NOT RAISE AttemptRefusedError`: the new and nested-new files into both replacements, the changed and
      deleted files into the copy; two were refused only by the old comparison, with `a.py was removed after the
      seed`, not the identity) and the executor test failed (`'applied' == 'rejected'`); with the comparison they
      pass. With the executor passing the identity of the path at transfer time instead of the seed's record, the
      executor test failed.
- [x] 2.4 Restore (D7). `restore_transfer(journal, repo)` undoes the current attempt's transfer in reverse with task 2.3's
      traversal, re-check and `replace_file` helper. For each entry it compares kind, executable bit
      and SHA-256 with the intended state (undo it), with the prior state (the mutation was never
      made: change nothing, report nothing) and otherwise leaves the path alone and reports it; it removes a created directory only when it is empty and its device and inode still equal the recorded
      ones (an entry whose identity was never recorded, see design D7, is removed only when it is an empty
      real directory), and is idempotent. Files: `verdict/autodev_opencode.py`,
      `tests/test_autodev_opencode.py`. Verify:
      `$TESTENV uv run --frozen python -m pytest -q -n 2 tests/test_autodev_opencode.py::TestRestore`
      with `test_created_files_and_directories_are_removed`,
      `test_user_edit_after_the_transfer_is_kept`,
      `test_user_mode_change_after_the_transfer_is_kept`,
            `test_created_directory_replaced` (task 1.3: the original directory is renamed away, an empty real
      directory takes its name, then the original is removed, so a reused inode number cannot hide the
      swap; restore leaves the replacement and names it),
      `test_parent_swapped_between_transfer_and_restore`, `test_restore_twice`,
      `test_restore_without_a_transfer`, `test_restore_write_failure_leaves_no_temporary_file`,
      `test_restore_of_a_modified_file_and_of_a_deleted_file` and the write-ahead tests
      `test_interrupt_right_after_a_rename`, `test_interrupt_right_after_a_deletion` and
      `test_interrupt_right_after_a_directory_creation` (each patches `rename`, `unlink` or `mkdir` to
      perform the real call and then raise `KeyboardInterrupt`, runs `transfer` with a `journal`,
      calls `restore_transfer(journal, repo)`, and asserts the tree is byte-identical to before and that the
      exception that left the transfer is the `KeyboardInterrupt`), plus
      `test_interrupt_before_the_mutation` (the patched call raises without performing the
      operation: restore changes and reports nothing). The first three fail if the journal append
      is moved after the mutation; the fourth fails if restore reports a path that still holds its
      prior state.

      Evidence: `TestRestore` green; moving the journal append after the mutation (rename, deletion), removing the directory identity check, restoring over a user edit, reporting an unmade mutation, not removing directories, not emptying the journal and leaving a temporary file each failed their named test. `test_journal_is_emptied_at_the_start_of_each_attempt` moved to task 3.2 (it needs the executor).
      Review finding 5 (Codex on 0501d65e): `_restore` popped an entry and then let a state-read error
      (`PermissionError` from `stat`) end the loop, so the remaining files stayed transferred and, inside
      `transfer`'s rollback, the caller retried only what was left. An entry now leaves the journal after it
      was dealt with; an `Exception` on one entry is that path's `not_restored` result (`describe_failure`) and
      the loop continues; an interrupt leaves the entry journalled. Tests in `TestRestore`:
      `test_restore_continues_after_a_state_read_error`, `test_rollback_continues_after_a_state_read_error`
      (through `transfer`'s own rollback: a third path fails, then the second path's state read fails) and
      `test_interrupted_restore_keeps_the_unprocessed_entry`.
      Evidence (round 1): all three failed before the fix (`PermissionError` and `OSError` escaped; the journal
      held one entry instead of two) and failed again with the loop's `except` or the pop order reverted.
      Review round 2, finding 3 (Codex on 1470a171): restore opened a file's directories by name only, so a
      directory renamed away after the transfer and replaced by a real directory holding the worker's bytes
      had its file overwritten and reported restored while the transferred file stayed in the displaced
      directory. The write and delete journal entries now record the device and inode of every directory
      above the path (`JournalEntry.parents`, taken before the entry is appended), restore compares them
      before it reads the file, a directory that is gone is named for a write entry as it already was for a
      delete, an entry whose recorded count does not match the path's depth is named, and restore's write
      takes the same last look before its rename. Tests in `TestRestore`:
      `test_parent_replaced_by_a_real_directory_between_transfer_and_restore` (the replacement holds the
      worker's bytes, and the file's prior bytes),
      `test_parent_renamed_away_and_not_replaced_is_named` (an existing and a created file),
      `test_entry_without_recorded_parent_directories_is_named` and
      `test_change_while_restore_writes_the_prior_bytes_is_kept`. The existing symlink replacement test
      (`test_parent_swapped_between_transfer_and_restore`) is unchanged.
      Evidence (round 2): all but the third failed before the fix (the replacement's file went from
      `worker` to `i = 1`; `[] == ['d/inner.py']`; the user's edit was overwritten) and passed after. The
      third was written after the fix and never run red: it guards the count check and failed with that
      check removed, as did each of the identity check, the gone-directory report and restore's last look.
      Review round 3, finding 2 (Codex on 4ee5c0f3): the identity chain began below the repository root, and
      restore reopens the repository by pathname, so a repository renamed away and replaced by a directory
      whose top-level file held what restore would act on had that file overwritten with the prior bytes (a
      created file deleted, a deleted file written back) while the transferred file stayed in the displaced
      repository. Every journal entry now carries `JournalEntry.root`, the device and inode of the root the
      transfer opened (set when the entry is made, so the `mkdir` entry that is journalled before its
      mutation has it too); `_restore` compares the root it was given with it before reading or writing any
      path, and a mismatch (or no record) names every journalled path with one reason and empties the
      journal. Tests in `TestRestore`: `test_repository_replaced_between_transfer_and_restore`
      (parametrised: an existing file the replacement holds the worker's bytes for, a created file the
      replacement holds, a deleted file the replacement lacks; a nested created file and its two
      directories are journalled too, and every journalled path, the replacement and the displaced repository
      are checked), `test_repository_renamed_away_and_back_is_the_same_directory` and
      `test_entry_without_a_recorded_repository_is_named` (two entries, one without the record: both are
      named).
      Evidence: before the fix `test_repository_replaced_between_transfer_and_restore` failed in all three
      cases (`['deep/er/new.py'] == ['a.py', 'deep', ...]`: only the nested path was refused, by the parent
      check, and the top-level path was restored over the replacement) and `test_entry_without_a_recorded_repository_is_named`
      failed (`a.py` was rewritten to `import os\nx = 1\n`); they pass after. The rename-and-back test
      passed before and after; with a root check that always refuses it fails, as do 19 older `TestRestore` tests.
## 3. The executor

- [x] 3.1 Prompt (D10). `build_opencode_prompt(unit)` names the objective, owned files,
      verification command and context pack, and the rules (edit only owned files, run the
      command, no commit or push). Files: `verdict/autodev_opencode.py`,
      `tests/test_autodev_opencode.py`. Verify: `$TESTENV uv run --frozen python -m pytest -q -n 2 tests/test_autodev_opencode.py::TestPrompt`
      with `test_prompt_carries_the_context_pack_unchanged` and
      `test_prompt_never_contains_the_credential` (a credential value placed in the environment).
      Evidence: `TestPrompt` green; dropping the context from the prompt, or putting the credential in it, fails its named test.
- [x] 3.2 `OpenCodeUnitExecutor.execute_unit` and the `PatchAttempt` mapping (D8). Seed, run the
      injected OpenCode executor with `route_id=config.model` and `cwd=<tree>`, take the delta,
      read it once, remove the tree, transfer (the last fallible step), and map to `applied`,
      `rejected` or `error` with the real reason; the tree is also removed in a `finally`.
      `config.model` is the route, sampling fields `None`, `response_headers` `{}`,
      `resolved_model` `None`, `isolated` true, `restore()` delegates to task 2.4. `begin_run(run_id)`
      stores the autodev run id; every OpenCode attempt passes it as `run_id` and the unit's `unit_id` as
      `node_id` (an executor without a run id returns `error` before any tree is made), and the attempt
      timeout is `ATTEMPT_TIMEOUT_SECONDS` (600; the constructor refuses below 120 or above 1,740).
      Files:
      `verdict/autodev_opencode.py`, `tests/test_autodev_opencode.py`. Verify:
      `$TESTENV uv run --frozen python -m pytest -q -n 2 tests/test_autodev_opencode.py::TestExecute`
      with `test_a_valid_owned_repair_is_applied` (usage `reported=False` when tokens are null),
      `test_worker_failed` (timeout, stall, serve refusal text, non-zero exit: nothing
      transferred although the tree holds edits), `test_worker_makes_no_change`,
      `test_attempt_tree_removed_on_every_ordinary_exit_path` (applied, rejected, error, exception,
      cancellation; the worker leaves the directory alone, the other cases have their own tests in 3.5), `test_tree_is_removed_before_the_transfer`, `test_running_event_loop_returns_error`,
            `test_journal_is_emptied_at_the_start_of_each_attempt` (an earlier unit's journal is gone before the
      next unit's first action), `test_no_run_id`, `test_attempt_timeout_bounds`,
      `test_stub_matches_the_real_run_signature` (the stub's parameters equal
      `inspect.signature(OpenCodeExecutor.run)` and the stub records `run_id` and `node_id`),
      `test_no_served_identity_is_claimed` and `test_credential_never_appears_in_a_record` (a stub
      terminal whose error text is already redacted while the credential sits in the
      environment; reason, outcome, attempt record and receipt payload contain the redacted text
      and never the credential).
      Evidence: `TestExecute` green (against the group 2 module the new tests all fail: 53 failed); removing the run id, the timeout bounds, the tree removal before the transfer, the journal clear, the not-ok guard, the loop check, the run-id check, the `finally` or the reported-usage rule fails its named test.
- [x] 3.3 Owned-file precondition (D5). `OpenCodeUnitExecutor.preflight(unit)` reads
      `git status --porcelain=v1 -z --untracked-files=all`, `git ls-files -v -z -- <owned>`,
      `git check-attr -z filter ident -- <owned>` and `git check-ignore -z --stdin` in the user's repository
      (read-only: `GIT_OPTIONAL_LOCKS=0`, literal pathspecs) and returns a reason
      naming the path and the remedy when an owned path is listed by status (modified, staged,
      deleted, renamed, untracked), exists untracked (ignored), is tracked with a tag other than
      `H` (assume-unchanged `h`, skip-worktree `S` or `s`), or is tracked with a `filter` or `ident`
      value other than `unspecified` or `unset`, or is absent and matched by an ignore rule (`git
      check-ignore -z --stdin`: exit 0 ignored, 1 not, else a failed read); or when any of the four
      commands fails. An absent, unreported, not-ignored path is accepted whatever attributes match. Files: `verdict/autodev_opencode.py`,
      `tests/test_autodev_opencode.py`. Verify:
      `$TESTENV uv run --frozen python -m pytest -q -n 2 tests/test_autodev_opencode.py::TestPreflight`
      with `test_tracked_and_unmodified_owned_file`, `test_modified_owned_file_refused`,
      `test_staged_or_deleted_owned_file_refused`, `test_untracked_or_ignored_owned_file_refused`,
      `test_assume_unchanged_owned_file_refused` and `test_skip_worktree_owned_file_refused` (an
      edit that leaves `git status` empty; the test first asserts `git status --porcelain` is empty,
      so it cannot pass for the wrong reason),
      `test_owned_file_with_a_filter_or_ident_attribute_refused` (parametrised: a clean filter
      that drops a line, and `ident`; a same-size edit; the same empty-status assertion first),
      `test_absent_owned_file_accepted` (once with a `filter` attribute matching its name),
      `test_ignored_absent_owned_file_refused` and `test_ignored_and_plain_absent_owned_files_refused`
      (task 1.2; the mixed case creates nothing),
      `test_unowned_dirty_file_does_not_refuse` and `test_git_read_fails_closed` (parametrised over
      the four reads: a runner whose command exits non-zero, or for `check-ignore` with a status other
      than 0 and 1, must not read as clean). Each refusal
      case asserts the repository is byte-identical and no attempt directory exists.
      Evidence: `TestPreflight` green; removing the status, tag, untracked, attribute, ignored-absent or fail-closed checks, or checking attributes of an absent file, fails its named test.
- [x] 3.4 Isolation matrix against a hostile stub worker. Each `rejected` variant compares the
      user's repository before and after with the spec's byte-identical definition. Files:
      `tests/test_autodev_opencode.py`. Verify: `$TESTENV uv run --frozen python -m pytest -q -n 2 tests/test_autodev_opencode.py::TestMatrix`
      with `test_out_of_bounds_edits_are_rejected` (parametrised: a plain edit, a staged edit, a
      worker `git commit`, an unowned new file, a symlink swapped into an owned path, a worker
      `git push origin` which has no target, a planted `core.fsmonitor` and hook). One more runs
      end to end through `execute_unit` (the executor writes nothing into the attempt tree since
      #1336, so no context file is planted): `test_no_context_file_at_all` (the owned repair is
      `applied`, `changed_files` lists exactly the owned file and nothing else reaches the user's
      repository). One more test records the limit ADR-053 Decision 4 accepts:
      `test_absolute_path_write_is_an_accepted_risk` is `xfail(strict=True)` on "the user's
      repository is unchanged", so closing the limit turns it red until the mark is removed.

      Evidence: `TestMatrix` green (seven hostile variants, `test_no_context_file_at_all`, and the strict xfail); running git in the attempt tree, or walking `.git`, fails the planted-configuration tests.
- [x] 3.5 The attempt directory is held by descriptor (D2; review finding 4, Codex on 0501d65e).
      `remove_tree(parent)` ran `chmod` and `rmtree` on a pathname the worker can rename and replace by a
      link, so it changed modes under an outside directory. `AttemptDirectory(temp_root)` opens the
      directory and the temporary directory above it right after `mkdtemp`, records the directory's device
      and inode, empties it through the held descriptor (`_empty_directory`, `_remove_entry`: `unlink`,
      `rmdir`, `fchmod`, `O_NOFOLLOW` opens relative to descriptors, a no-follow `chmod` by name for a
      directory the worker made unreadable) and removes its name with `rmdir(name, dir_fd=...)` only when
      `lstat` of that name still equals the recorded identity; `execute_unit` uses it in place of
      `remove_tree(parent)`, and `remove_tree(path)` remains for a failed seed, before any worker exists.
      Files: `verdict/autodev_opencode.py`, `tests/test_autodev_opencode.py`. Verify:
      `$TESTENV uv run --frozen python -m pytest -q -n 2 tests/test_autodev_opencode.py::TestAttemptDirectory tests/test_autodev_opencode.py::TestCleanupNeverMasks`
      with `test_cleanup_does_not_follow_a_replaced_attempt_directory` (the worker renames the attempt
      directory and links an outside directory in its place; the outside modes and files are unchanged and
      the renamed directory is emptied), `test_cleanup_leaves_a_directory_that_replaced_the_attempt_directory`,
      `test_cleanup_does_not_follow_a_link_inside_the_tree`,
      `test_cleanup_removes_directories_the_worker_made_unusable` (parametrised 0o555 and 0o000; the second
      skips on a host that cannot chmod by name without following links),
      `test_a_tree_reached_through_a_replaced_attempt_directory_is_not_read` (a forged complete copy of the
      tree behind the link is `error`, not `applied`) and `test_no_descriptor_is_left_open` (five exit paths;
      counts `/proc/self/fd`).
      Evidence (round 1): `test_cleanup_does_not_follow_a_replaced_attempt_directory` failed before the fix
      (the outside directory went from 0o755 to 0o700); the other tests are guards that failed with the
      named line mutated (cleanup by pathname, the identity check on the name, the identity check on the
      tree, a chmod by name that follows links, no `fchmod` of a read-only directory, no chmod by name for an
      unreadable one, a descriptor left open). Pathname calls that remain run before any worker exists.
      Review round 3, finding 1 (Codex on 4ee5c0f3): the requirement said the attempt directory "SHALL be
      removed on every exit path" and then listed what it leaves (a moved directory, a replacement entry, a
      directory it cannot make readable), and its scenario said the same. Both now say what is removed (every
      exit path in which the worker left the directory where it was and the executor could empty it) and what
      is left, so no acceptance test demands an unsafe pathname removal; the scenario and its test are
      "Attempt tree removed on every ordinary exit path" (task 3.2). Design D2 and the user guide say the same.
      Masking sweep (the controller's question after finding 4): `AttemptDirectory.remove()` is documented
      never to raise and runs in `execute_unit`'s `finally`, but its two closes were outside the suppression, so
      a failing first close raised out of it and skipped the second; the constructor's failure handler and
      `remove_tree` (the failed-seed cleanup) closed unguarded too, as did the error handler of
      `_descend_existing`, which closes the directories it had opened and then raises the conflict for a parent
      that is a file. All four now close through `_close_quietly`. Tests in `TestCleanupNeverMasks`:
      `test_cleanup_never_raises_when_a_close_fails`,
      `test_a_failed_construction_does_not_replace_its_own_error`,
      `test_a_refused_seed_keeps_its_own_error_when_cleanup_cannot_close` and
      `test_a_parent_that_is_a_file_is_still_a_conflict_when_a_close_fails`. Evidence: all four failed before
      the fix (`OSError: [Errno 5]` out of `remove`, `5 == 24` for the construction error, `OSError` replacing
      the seed refusal and replacing the conflict) and pass after.
      Review round 5 (Codex on 6af5e4cd): the sweep had left the other closes alone on the argument that `close(2)`
      cannot fail on a directory or a read-only file. A close that fails while an exception unwinds through them
      replaces it (a `KeyboardInterrupt` from a transfer reached the caller as an `OSError`, the rollback was
      reported as not restored, and the first failing close skipped the rest). Every close of a directory
      or read-only descriptor in the module now goes through `_close_quietly`, and the two descriptors of files
      the module wrote (`replace_file`, `_copy_into_tree`) are closed quietly only when the write has already
      failed; on the path that succeeds their close error is still the write's failure. Tests in
      `TestCleanupNeverMasks` (a `CloseLedger` counts every descriptor opened and closed and arms its failing
      closes from inside the injected failure):
      `test_a_transfer_failure_is_not_replaced_by_a_close_that_fails_while_it_unwinds`,
      `test_a_restore_failure_is_not_replaced_by_a_close_that_fails_while_it_unwinds`,
      `test_a_directory_restore_failure_is_not_replaced_by_a_close_that_fails`,
      `test_every_directory_and_read_only_close_may_fail_and_an_attempt_still_completes`,
      `test_cleanup_removes_nested_directories_when_every_close_fails`,
      `test_a_directory_in_the_way_of_a_copied_file_is_replaced_when_its_close_fails`,
      `test_a_write_failure_is_not_replaced_by_a_failing_close_of_the_written_file` and
      `test_a_failing_close_of_the_written_file_is_still_the_write_s_own_error`. Evidence: 17 of the 23 tests in
      the class failed before the fix and all pass after; each of the 25 `_close_quietly` calls turned back into
      `os.close` fails at least one test, and so does making either success-path written close quiet.
## 4. `run_autodev` wiring

- [x] 4.1 Protocol, gateway check and the restore rule (D7, D8). Add the `UnitExecutor`
      protocol and the optional `isolated`, `restore` and `preflight` capabilities; type the
      `executor` parameter and `_run_unit_once`; skip only the base-URL equality for an
      `isolated` executor and keep the model equality; in `_run_unit_once` wrap `execute_unit` and
      everything after it so that, for an executor with `restore`, any exit other than a verified
      success calls `restore()` once (a false `_verify`; an exception or `KeyboardInterrupt` from
      `execute_unit`, `_touched_since` or `_verify`), appends the result to
      the reason for a false result, and for an exception re-raises the original after catching
      and printing any failure of `restore()` to standard error. Files:
      `verdict/autodev_run.py`, `tests/test_autodev_opencode_wiring.py`. Verify:
      `$TESTENV uv run --frozen python -m pytest -q -n 2 tests/test_autodev_opencode_wiring.py::TestRestoreWiring`
      and `$TESTENV uv run --frozen python -m pytest -q -n 2 tests/test_autodev_wiring.py`
      (existing `PatchExecutor` behaviour unchanged), with
      `test_verification_fails_after_an_applied_attempt` (byte-identical, a pre-existing dirty
      unowned file untouched), `test_verification_command_writes_to_the_repository`,
      `test_verified_unit_is_not_restored`, `test_earlier_verified_unit_is_not_undone` (unit A
      verified, then unit B rejected, erroring or raising on the same executor, A's files stay),
      `test_user_edit_after_the_transfer_is_kept` (the same scenario through `_run_unit_once`: the
      reason names the file), `test_verification_raises` (a runner raising
      `PermissionError` in `_verify`; the `PermissionError` propagates), `test_attribution_raises`,
      `test_interrupt_after_the_transfer` (`KeyboardInterrupt`), `test_executor_raises_after_its_transfer` (an `Exception` after the transfer: one `restore()`, an
      unverified `executor error:` outcome, not re-raised),
      `test_interrupt_inside_the_executor` (the real `OpenCodeUnitExecutor` over a stub OpenCode
      executor, its `rename` patched to perform the call and raise `KeyboardInterrupt`, which
      propagates out of `_run_unit_once` unchanged after one `restore()`),
      `test_restore_fails_while_an_exception_propagates` (restore raises `RuntimeError`; the
      propagated exception is the original and standard error names the restore failure),
      `test_restore_capability_alone_grants_nothing` (has `restore()`, not `isolated`, still fails
      the gateway equality check and is not subject to the retry refusal), and `test_patch_executor_is_never_restored`.
      Evidence: `TestRestoreWiring` green (against the unwired `autodev_run.py` the wiring file fails 23 of 25); the existing `tests/test_autodev_wiring.py` and the other six autodev test files pass unmodified (222 tests); removing the restore on a false result, on an exception, the verified-unit guard, the swallow of a restore failure, or the isolated skip of the gateway check, or letting a `restore` method imply `isolated`, fails its named test.
      Review finding 1 (Codex on 0501d65e): the nested handler caught only `Exception`, so a
      `KeyboardInterrupt` or `SystemExit` out of `restore()` replaced the exception that was propagating. It
      now catches `BaseException`, prints it and re-raises the original (a Ctrl-C pressed during that rollback
      is reported, not obeyed; see the pull request's decisions for the operator). Test:
      `test_restore_is_interrupted_while_an_exception_propagates` (parametrised: `PermissionError` or
      `KeyboardInterrupt` propagating, `KeyboardInterrupt` or `SystemExit` out of `restore()`; the
      propagated object is the original and standard error names the restore interrupt).
      Evidence (round 1): all four cases failed before the fix (the restore interrupt escaped) and again with
      `Exception` put back.
      Review round 3, finding 4 (Codex on 4ee5c0f3): the diagnostic itself was an unguarded `print` to
      standard error, so a closed or broken standard error (`OSError`, `BrokenPipeError`, `ValueError`) raised
      before the bare `raise` and replaced the original exception. The report is now `_report_restore_failure`,
      which formats and writes inside `suppress(BaseException)`. Test:
      `test_the_restore_diagnostic_cannot_replace_the_original` (parametrised over the three writer errors with
      a `PermissionError` propagating, and `BrokenPipeError` with a `KeyboardInterrupt` propagating; asserts the
      propagated object `is` the original and the write was attempted).
      Evidence: all four cases failed before the fix (`assert OSError('stderr write failed') is
      PermissionError('the original exception')`, and the same shape for the others) and pass after.
- [x] 4.1b Hand the run id to the executor (D8). `run_autodev` calls `executor.begin_run(attempt_run_id)`
      once, before the first unit, when the executor has it. Files: `verdict/autodev_run.py`,
      `tests/test_autodev_opencode_wiring.py`. Verify:
      `$TESTENV uv run --frozen python -m pytest -q -n 2 tests/test_autodev_opencode_wiring.py::TestRunId`
      with `test_run_id_and_unit_id_reach_the_opencode_executor` (the stub OpenCode executor receives the
      receipt's `attempt_run_id` and the unit's id) and `test_patch_executor_gets_no_run_id`.
      Evidence: `TestRunId` green; removing the `begin_run` call fails `test_run_id_and_unit_id_reach_the_opencode_executor`.
- [x] 4.2 Refuse retries and handle null sampling (D8). With an `isolated` executor and non-empty
      `retry_routes` or a `retry_executor_factory`, raise `AutodevError` before the planner call.
      Make `_executor_lineage` and the attempt-record write accept `None` sampling values,
      omitting the keys if the record schema requires numbers. Files: `verdict/autodev_run.py`,
      `tests/test_autodev_opencode_wiring.py`. Verify: `$TESTENV uv run --frozen python -m pytest -q -n 2 tests/test_autodev_opencode_wiring.py::TestRetries`
      with `test_retry_routes_with_the_isolated_executor` (and the factory variant, each before
      any decomposer call), `test_failed_unit_is_not_retried` (`PatchExecutor` patched to raise is
      never constructed) and `test_attempt_record_for_an_isolated_unit_is_written` (temp
      `VERDICT_HOME`).
      Evidence: `TestRetries` green; removing the retry refusal fails `test_retry_routes_with_the_isolated_executor`; recording unsent settings as null values fails the attempt-record test.
- [x] 4.3 The precondition hook (D5). `_run_unit_once` calls `executor.preflight(unit)` first
      when the executor has it, before `_try_mechanical`, and acts on the reason only if the
      mechanical tier declines the unit: the unit fails with the reason, `execute_unit` is not
      called, and the outcome has tier `refused` with `changed_files` from `_touched_since` (as
      for the other model-tier exits, so a mechanical edit is attributed to the unit); `run_autodev`
      writes no attempt record for it (it does so for tier `model`), `unreported_units` omits it,
      and `AutodevReport.summary` and the CLI's model-unit row count model units by tier `model`
      (`git grep -n '"mechanical"'` finds no other consumer that assumes two tiers). The refusal itself writes
      nothing; the mechanical tier's edit stays. Files: `verdict/autodev_run.py`,
      `tests/test_autodev_opencode_wiring.py`. Verify:
      `$TESTENV uv run --frozen python -m pytest -q -n 2 tests/test_autodev_opencode_wiring.py::TestPreflightHook`
      with `test_refusal_starts_no_worker_and_records_no_attempt` (also asserts no attempt record, that
      `unreported_units` omits the unit and that the summary's model count excludes it),
      `test_mechanical_edit_does_not_refuse` (a clean owned file; a fake runner makes `ruff --fix`
      edit it and the check still fail; the worker starts),
      `test_refused_unit_keeps_a_mechanical_edit` (an owned file with an uncommitted change; the
      fake runner's `ruff --fix` edits it and the check still fails; asserts the refusal reason, no
      worker, no attempt tree, the file holds the user's bytes plus the edit, `changed_files` lists
      it and nothing else changed),
      `test_mechanical_tier_fixes_a_modified_owned_file` and `test_default_path_unaffected`
      (`PatchExecutor` has no `preflight` and runs on a modified owned file).

      Evidence: `TestPreflightHook` green; asking preflight after the mechanical tier, dropping the refusal, counting a refused unit as a model unit, dropping the mechanical edit from `changed_files`, counting it in the summary, or letting a raising preflight pass fails its named test.
## 5. CLI

- [x] 5.1 Readiness check and the credential seam (D9, D10). Functions in
      `verdict/autodev_opencode.py`, called by task 5.2 before `prepare_live_autodev` and
      `prepare_live_autodev_selected`, check the opencode binary (OC1's resolver and version
      probe; extract one shared helper if the doctor's probe is not callable) and serve
      (`GET /health` is 200 with `"engine": "verdict"`) and the credentials the OpenCode executor signs
      with (the serve token resolves and the worker signing key is readable; read-only, no value in the
      message), each through an injectable provider. They run for the flag with `--allow-live` and
      without `--dry-run`, above the `execution_path_decision is None` branch. A failure prints one message and exits 1
      through `_report_autodev_failure` with a new label argument (default and existing callers
      unchanged). A version other than the pinned one is named and does not fail. One function
      builds the OpenCode executor for the CLI. Files: `verdict/autodev_opencode.py`,
      `verdict/cli.py` (the label argument only), `tests/test_autodev_opencode_wiring.py`. Verify:
      `$TESTENV uv run --frozen python -m pytest -q -n 2 tests/test_autodev_opencode_wiring.py::TestReadiness`
      with `test_opencode_binary_missing` (missing, or `--version` failing),
            `test_serve_not_answering` (refused, timeout, non-200, a non-Verdict body),
      `test_credentials_missing` (no serve token; no key file),
      `test_readiness_runs_even_when_a_decision_is_supplied`,
      `test_one_message_in_json_mode` and `test_version_differs_from_the_pinned_version`. The
      failure tests assert exit status 1, exactly one error (one JSON object with `--json`) whose
      label names the readiness check, and that `prepare_live_autodev`,
      `prepare_live_autodev_selected`, the decomposer, `run_autodev` and `PatchExecutor`, each
      patched to raise, are never called.
      Review round 2, finding 1 (Codex on 1470a171): the spec said the credential check "reads and
      creates nothing", which its own token resolution and key read contradict; it now says the check only
      reads and creates, removes and modifies nothing. `test_credential_check_creates_or_modifies_nothing`
      (present, no token, no key: a snapshot of the home directory before and after) is a guard, not a
      red-then-green test: it passed before. Each of two mutations (a key read that generates a missing key,
      a token resolution that creates the config directory) failed it.
      Evidence: `TestReadiness` green (against the tree without the CLI code the readiness and flag classes fail 19 of 19); the readiness checks run against a loopback fake serve, a fake `opencode` script and a temporary home. Skipping the binary, version-exit, serve-engine or serve-status, token or key check, dropping the version note, or failing on a different version fails its named test.
- [x] 5.2 The flag. Add `--worker-harness` (choices: `opencode`; default none) to the autodev
      parser, pass it through dispatch to `cmd_autodev`, build the isolated executor with task
      5.1's builder, pass `retry_routes=()`, leave the selection report unchanged. Files:
      `verdict/commands/parsers_routing.py`, `verdict/commands/dispatch.py`, `verdict/cli.py`,
      `tests/test_autodev_opencode_wiring.py`. Verify: `$TESTENV uv run --frozen python -m pytest -q -n 2 tests/test_autodev_opencode_wiring.py::TestFlag`
      and `$TESTENV uv run --frozen python -m pytest -q -n 2 tests/test_autodev_wiring.py`
      with `test_flag_absent` (`PatchExecutor`, no readiness check, no clone),
      `test_flag_with_dry_run` (nothing runs), `test_flag_passes_the_isolated_executor_and_no_retry_routes`
      and `test_help_says_retries_and_lineage_are_not_yet_supported`.

      Evidence: `TestFlag` green, and `TestEndToEnd` drives the real `OpenCodeExecutor` with a fake worker under the autodev run id (the signed run id and node id equal the receipt's `attempt_run_id` and the unit id, and the worker's directory holds nothing the executor wrote). Gating readiness on a missing decision or running it under `--dry-run`, passing the retry routes, not building the executor, a hard-coded failure label, a dropped dispatch argument or an unsaid help line fails its named test; the existing autodev tests pass unmodified.
## 6. Docs

- [x] 6.1 Document the flag in `docs/guides/harnesses.md` (a subsection of "OpenCode as a worker
      harness", where `--executor opencode` is documented; `docs/CLI_REFERENCE.md` lists no autodev
      flags) and add the autodev use of `VERDICT_SERVE_URL` to `docs/CONFIGURATION.md`: opt-in and
      experimental, the one-message fail-closed behaviour (binary, serve, credentials), what is isolated
      (the spec's byte-identical definition), what is not (an absolute-path write, the mechanical tier,
      the verification command, ignored files), that an owned file with uncommitted changes, or one hidden
      from `git status` (assume-unchanged, skip-worktree, a `filter` or `ident` attribute) or ignored, is
      refused while an edit the mechanical tier already made stays, what a crash during the executor's
      writes leaves and how git undoes it (line endings as git writes them), that retries and lineage are
      not yet supported, and where the attempt tree lives. Describe only what runs.
      Files: `docs/guides/harnesses.md`, `docs/CONFIGURATION.md`. Verify:
      `uv run --frozen python scripts/check_doc_links.py`.

      Evidence: `scripts/check_doc_links.py` reports `doc links ok`; the subsection and the `VERDICT_SERVE_URL` row describe only what the code and tests above do (the 600 s attempt, the temporary directory, the refusals and their wording, the limits and the retry refusal were each read from the code).
## 7. Gates and review

- [x] 7.1 Run ruff check and format, mypy strict, the lint gates and the reachability ratchet,
      with every new symbol reachable from `cmd_autodev`. Check the diff against
      `.claude/pipeline-lessons.md`. Get the cross-family review of the local commit and fix every
      valid finding. Run the complete test files, not a selection:
      `$TESTENV uv run --frozen python -m pytest -q -n 2 tests/test_autodev_opencode.py tests/test_autodev_opencode_wiring.py tests/test_autodev_wiring.py tests/test_autodev_context.py tests/test_autodev_operational_loop.py tests/test_autodev_operational_routing.py tests/test_autodev_outcome_attempts.py tests/test_autodev_verification.py tests/test_cli_present_autodev.py`
      (every class named above is in them, and the existing autodev tests pass unmodified:
      `git diff --stat origin/main -- tests` lists only the two new test files). Files: none. Verify:
      `uv run --frozen ruff check . && uv run --frozen ruff format --check .`,
      `uv run --frozen mypy verdict --strict`,
      `uv run --frozen python scripts/check_reachability.py --ratchet-base origin/main`,
      `uv run --frozen python scripts/check_lint_gates.py` and `git diff --check` all exit 0.

      Evidence: [frozen gates on `9257f024`](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1301#issuecomment-7683420837) (the nine files 491 passed, 1 xfailed; ruff, mypy strict, reachability ratchet and `git diff --check` exit 0; lint gates failed only on this open task). Final-delta cross-family review: [`6af5e4cd..9257f024` by GPT (Astra), no blocking findings](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1301#issuecomment-7681786688); `9257f024` was written by Claude Sonnet 5.5 (`verdict-builder-small`), and the earlier rounds were Codex reviews of Claude-built heads (#1345). Every new symbol has a production caller from `cmd_autodev`. The builder read `.claude/pipeline-lessons.md` before the fix.
- [x] 7.2 Validate this change with both validators and tick the tasks that have evidence.
      Files: `openspec/changes/autodev-opencode-isolated-executor/`. Verify:
      `uv run --frozen python verdict/openspec_vendor/validate_openspec_change.py openspec/changes/autodev-opencode-isolated-executor`
      and `npx -y @fission-ai/openspec@1.13.2 validate autodev-opencode-isolated-executor --strict`.

      Evidence: `validate_openspec_change.py` prints `Valid verdict-change-v1 change` and `npx -y @fission-ai/openspec@1.13.2 validate autodev-opencode-isolated-executor --strict` prints `Change ... is valid`, both on the head that carries this tick.
## 8. After merge

- [x] (post-merge) 8.1 On installed main, run `VERDICT_OPENCODE_BIN=/nonexistent verdict autodev
      --allow-live --worker-harness opencode --objective "x" --repo <scratch repository>`.
      Verify: it exits 1 with the single readiness message naming the binary, before any probe
      or planner call, and `git -C <scratch repository> status --porcelain` is empty. The live
      unit run on OpenCode through serve is OC2b's check (#1314), not this one.

      Evidence: [smoke on installed main `1d805ef7`](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1301#issuecomment-7681754472): exit 1, only `opencode binary check failed: not found or not executable at /nonexistent` and install guidance, no probe or planner output, scratch `git status --porcelain` empty.
