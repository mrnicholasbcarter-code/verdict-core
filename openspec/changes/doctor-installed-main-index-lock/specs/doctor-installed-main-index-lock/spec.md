# Spec Delta

## Purpose

`verdict doctor` reports an `index.lock` that blocks git in the installed-main worktree, so a
reinstall that silently does nothing has a visible cause.

## ADDED Requirements

### Requirement: Doctor flags a stale index.lock in the installed-main worktree

`verdict doctor` SHALL look for `index.lock` in the git directory of the checkout named by
`WorkingDirectory` of `verdict-acceptance.service`. For a linked worktree that is the
worktree's own admin directory; a lock beside the main repository SHALL NOT count.

A lock at least 600 s old, with no running `git` command on that git directory, SHALL be a
failed row that adds a doctor issue, names the lock path and its age in minutes, and ends
with `; repair: rm -- <quoted absolute path>`. A running `git` command uses that git
directory when it runs in the checkout (or a subdirectory) or is pointed at the git
directory itself, by `--git-dir`/`--work-tree` or by `GIT_DIR`/`GIT_WORK_TREE`/`GIT_INDEX_FILE` in
its environment; a `git` in a separate checkout nested inside the installed-main one does
not.

A process holds the lock when one of its open file descriptors is the lock file (same device and
inode), whatever it is called or runs. A zombie or exited process holds nothing. A process whose
descriptors cannot be read is unknown only when its command line plausibly is git that may use this git
directory (a relative `GIT_DIR`, `GIT_INDEX_FILE`, `--git-dir` or work tree cannot be resolved, so it is
unknown); an unrelated unreadable process is ignored. The lock is re-checked after the scan: if its
identity (device, inode, mtime, ctime, size) changed, doctor measures again once, and a lock that changed
again is unknown with no repair text.

A younger lock, or an older one while a running `git` command uses that git directory,
SHALL be a note, naming the process. When the process table or a `git` process (its working directory, command line or
environment) cannot be inspected, the row SHALL be a note that says it could not check, with no issue: unknown is
never reported as stale. Doctor SHALL NOT remove the lock. When the unit is not loaded,
has no `WorkingDirectory`, the directory is not a git checkout, or there is no lock,
doctor SHALL add no row.

#### Scenario: Stale lock in a linked worktree
- **WHEN** the installed-main worktree has an `index.lock` 3 h old
- **THEN** the row is `failed`, its detail names the lock path, `180 min` and `repair: rm -- <path>`
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_stale_lock_in_a_linked_worktree_is_a_failed_row`

#### Scenario: Lock beside the main repository
- **WHEN** only the main repository has a stale `index.lock`
- **THEN** there is no row
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_the_lock_beside_the_main_repository_does_not_block_the_worktree`

#### Scenario: Plain checkout and age boundary
- **WHEN** the installed main is a plain checkout with a 48 h lock, or a lock exactly 600 s old
- **THEN** the row is `failed`
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_stale_lock_in_a_plain_checkout_is_a_failed_row`,
  `::test_a_lock_at_exactly_the_limit_is_stale`

#### Scenario: Fresh lock
- **WHEN** the lock is 20 s old
- **THEN** the row is a note that git may be running
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_a_fresh_lock_is_a_note_because_git_may_be_running`

#### Scenario: Nothing to check
- **WHEN** there is no lock, the unit is not loaded or unreadable, `WorkingDirectory` is missing or absent on disk, the directory is not a git checkout, or its `.git` pointer dangles
- **THEN** there is no row
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_no_lock_gives_no_row`,
  `::test_an_unknown_installed_main_gives_no_row`,
  `::test_a_directory_that_is_not_a_git_checkout_gives_no_row`,
  `::test_a_dangling_gitdir_pointer_gives_no_row`

#### Scenario: Old lock held by a live git process
- **WHEN** the lock is 3 h old and a `git` process runs in the installed-main worktree
- **THEN** the row is a `note` naming the pid, not `failed`; git in an unrelated or nested checkout leaves the row `failed`
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_an_old_lock_with_a_live_git_process_in_the_worktree_is_a_note`,
  `::test_a_git_in_a_subdirectory_of_the_worktree_counts`,
  `::test_dash_c_absolute_counts_even_when_the_cwd_is_unreadable`,
  `::test_a_git_pointed_at_the_lock_git_dir_counts_wherever_it_runs`,
  `::test_a_git_in_the_main_repository_does_not_count`,
  `::test_a_real_blocking_git_in_the_worktree_is_seen`

#### Scenario: Process table or a git process cannot be inspected
- **WHEN** the lock is 3 h old and `/proc` cannot be read, or a `git` process cannot be inspected
- **THEN** the row is a `note` that says it could not check, with no doctor issue
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_an_unreadable_process_table_is_could_not_check_not_stale`,
  `::test_a_git_process_that_cannot_be_inspected_is_could_not_check_not_stale`

#### Scenario: Git directory chosen through the environment
- **WHEN** the lock is 3 h old and a running `git` (here a real `git update-index --stdin`) holds it through `GIT_DIR` and `GIT_WORK_TREE` from an unrelated directory, or its environment cannot be read
- **THEN** the row is a `note` (naming the pid, or saying it could not check) with no `repair:` and no doctor issue, never `failed`
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_a_real_git_holding_the_lock_through_git_dir_env_is_seen`,
  `::test_git_dir_in_the_environment_counts_wherever_git_runs`,
  `::test_a_command_line_git_dir_overrides_the_environment`,
  `::test_work_tree_in_the_environment_selects_the_checkout`,
  `::test_index_file_in_the_environment_inside_the_git_dir_counts`,
  `::test_a_non_utf8_environment_is_read_not_fatal`,
  `::test_an_unreadable_environment_is_unknown_never_stale`

#### Scenario: Relative paths git resolved at startup
- **WHEN** the lock is 3 h old and a live `git` holds it through a relative `GIT_DIR` or `GIT_INDEX_FILE` and has since changed directory
- **THEN** the row is a `note` that says it could not check, naming the pid, with no `repair:` and no issue
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_a_real_git_with_a_relative_git_dir_that_changed_directory_is_unknown_not_stale`,
  `::test_a_real_git_with_a_relative_index_file_that_changed_directory_is_unknown_not_stale`,
  `::test_a_relative_git_dir_or_index_file_that_does_not_match_is_unknown_not_no`,
  `::test_absolute_paths_and_overridden_relative_ones_still_give_a_definite_no`

#### Scenario: A holder is found by its descriptor
- **WHEN** the lock is 3 h old and a live process has it open (a renamed git running `add` with a slow filter, or the git a renamed git's alias started)
- **THEN** the row is a `note` naming the pid, with no repair text; `cat` with `argv[0]=git` or `other fetch` is not a holder
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_a_renamed_git_running_add_with_a_slow_clean_filter_is_a_holder`,
  `::test_a_holder_that_is_a_child_of_a_renamed_git_running_an_alias_is_found`,
  `::test_cat_pretending_to_be_git_is_not_a_holder`,
  `::test_a_holder_is_found_by_its_open_descriptor_whatever_it_is_called`

#### Scenario: The lock is replaced during the check
- **WHEN** a stale lock is replaced right after the scan by a live git's new lock
- **THEN** the old age is not applied: the row is a `note`, and a lock replaced again is unknown
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_a_stale_lock_replaced_after_the_scan_by_a_live_holders_is_not_judged_by_the_old_age`,
  `::test_a_lock_replaced_again_is_unknown_with_no_repair`,
  `::test_a_lock_that_is_replaced_by_an_identical_inode_is_still_a_different_lock`

#### Scenario: A killed git that is not reaped
- **WHEN** the holder was killed and is a zombie, or already gone
- **THEN** it holds nothing and the lock is `failed` (stale)
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_a_killed_git_that_is_not_reaped_holds_nothing`

#### Scenario: Git in a nested checkout
- **WHEN** the only running `git` works in a checkout nested inside installed-main
- **THEN** the row stays `failed`
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_a_git_in_a_checkout_nested_inside_installed_main_does_not_count`

#### Scenario: Report only
- **WHEN** doctor finds a stale lock
- **THEN** the lock file still exists afterwards
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_the_check_never_removes_the_lock`

#### Scenario: Wired into doctor
- **WHEN** the row is failed
- **THEN** the full doctor collection lists it in its sections and its issues
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_a_stale_lock_makes_full_doctor_collection_report_an_issue`
