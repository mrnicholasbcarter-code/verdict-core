# Spec Delta

## Purpose

`verdict doctor` reports an `index.lock` that blocks git in the installed-main worktree, so a
reinstall that silently does nothing has a visible cause.

## ADDED Requirements

### Requirement: Doctor flags a stale index.lock in the installed-main worktree

`verdict doctor` SHALL look for `index.lock` in the git directory of the checkout named by
`WorkingDirectory` of `verdict-acceptance.service`. For a linked worktree that is the
worktree's own admin directory; a lock beside the main repository SHALL NOT count.

A lock at least 600 s old, with no running `git` command on that git directory and a COMPLETE
process scan (below), SHALL be a failed row that adds a doctor issue, names the lock path and its age in
minutes, and ends with `; repair: rm -- <quoted absolute path>`. Only that row may carry repair or
removal text.

A process holds the lock when one of its open file descriptors is the lock file (same device and
inode), whatever it is called or runs; a descriptor that cannot be resolved does not stop the rest of
that process's table being read. A zombie, an exited process and a kernel thread hold nothing.

The scan is COMPLETE only when `/proc` passed its sanity checks and every process's open files were
read, or the process exited during the scan, or it is a kernel thread. It is INCOMPLETE when at least
one other process could not be read for any other reason (permission denied, another user's process,
any other read error), whatever its name or arguments are, or when a sanity check fails. Name and
argument heuristics MAY only raise a stale result to unknown; they SHALL NOT skip a process or lower
the result. Processes of other users that cannot be read are INCOMPLETE: there is no narrower rule.

`/proc` SHALL be tested before it is trusted, and the scan is INCOMPLETE unless: `/proc/self`
resolves to this process's pid; `/proc/mounts` lists that `/proc` as a proc mount with no `hidepid`
other than `0` or `off` (any other value is INCOMPLETE unless the user is root; an unreadable
`/proc/mounts` is INCOMPLETE); and this process, having opened the lock itself, can read its own
`/proc/<pid>/fd` and finds the lock there with the same device and inode.

An INCOMPLETE scan, and a lock changed again after being measured twice (identity: device, inode,
mtime, ctime, size), SHALL be an unknown note that says why (for example `2 processes could not be
inspected (...)` or `/proc cannot be trusted: ...`). An unknown output SHALL have no failed row, no
issue, no `repair_path`, no `repair:` text, no `rm` command, and no advice to remove or delete the
lock.

A younger lock, or an older one while a running `git` command holds it, SHALL be a note, naming the
process. Doctor SHALL NOT remove the lock. When the unit is not loaded,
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

#### Scenario: A hidden descriptor table is unknown, whatever the process is called
- **WHEN** a stale-looking lock is held by `writer -c filter.slow.clean=... add file` (a symlink to git) and reading that process's open files is refused
- **THEN** the row is a `note` ("1 process could not be inspected"), with no failed row, `repair_path`, `repair:` or `rm`
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_a_symlinked_writer_running_a_slow_filter_whose_fd_table_is_denied_is_unknown`,
  `::test_the_same_writer_with_readable_descriptors_is_still_found_by_its_descriptor`

#### Scenario: Unreadable processes are never skipped
- **WHEN** an unrelated process, a same-user process (any read error), or a process of another user cannot have its open files read
- **THEN** the scan is INCOMPLETE and the row is an unknown note naming the count, with no repair text; a kernel thread, an exited process and a zombie do not make it so
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_an_unreadable_unrelated_process_is_unknown_not_skipped`,
  `::test_an_unreadable_same_user_process_is_unknown_whatever_the_read_error`,
  `::test_every_unreadable_process_is_counted`,
  `::test_a_real_process_of_another_user_that_cannot_be_read_is_unknown`,
  `::test_an_unreadable_kernel_thread_does_not_make_the_scan_incomplete`,
  `::test_a_process_that_exited_during_the_scan_does_not_make_it_incomplete`

#### Scenario: /proc is not trusted blindly
- **WHEN** `/proc` is empty, its `self` is another pid, it does not show this process's own open lock, its mount is not a proc mount, or it is mounted `hidepid>=1` and the user is not root
- **THEN** the row is an unknown note ("/proc cannot be trusted"), with no repair text; `hidepid=0` and root are accepted
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_an_empty_proc_directory_is_not_a_complete_scan`,
  `::test_a_proc_whose_self_is_another_pid_is_not_trusted`,
  `::test_a_proc_that_does_not_show_our_own_open_lock_is_not_trusted`,
  `::test_a_proc_that_is_not_a_proc_mount_is_not_trusted`,
  `::test_a_hidepid_proc_is_incomplete_unless_root`, `::test_hidepid_zero_is_a_complete_view`,
  `::test_the_real_proc_passes_the_sanity_check`

#### Scenario: Unknown gives no removal advice
- **WHEN** the result is unknown for any reason
- **THEN** no output holds `repair`, `rm`, "remove" or "delete"
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_the_replaced_lock_unknown_output_has_no_removal_advice`,
  `::test_the_source_has_no_removal_advice_for_unknown`

#### Scenario: Report only
- **WHEN** doctor finds a stale lock
- **THEN** the lock file still exists afterwards
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_the_check_never_removes_the_lock`

#### Scenario: Wired into doctor
- **WHEN** the row is failed
- **THEN** the full doctor collection lists it in its sections and its issues
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_a_stale_lock_makes_full_doctor_collection_report_an_issue`
