# Spec Delta

## ADDED Requirements

### Requirement: Doctor flags a stale index.lock in the installed-main worktree

`verdict doctor` SHALL look for `index.lock` in the git directory of the checkout named by
`WorkingDirectory` of `verdict-acceptance.service`. For a linked worktree that is the
worktree's own admin directory; a lock beside the main repository SHALL NOT count. A lock
at least 600 s old, with no live `git` process in that checkout, SHALL be a failed row that
adds a doctor issue and names the lock path, its age and the command that removes it. A
younger lock, or an older one while a live `git` process runs in the checkout (working
directory inside it, or named by an absolute path argument such as `-C`), SHALL be a note
that names the process. An unreadable process table SHALL count as no live process. Doctor SHALL NOT
remove the lock. When the unit is not loaded, has no `WorkingDirectory`, the directory is
not a git checkout, or there is no lock, doctor SHALL add no row.

#### Scenario: Stale lock in a linked worktree
- **WHEN** the installed-main worktree has an `index.lock` 3 h old
- **THEN** the row is `failed`, its detail names the lock path, `3.0 h` and `rm <path>`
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
- **THEN** the row is a `note` naming the pid, not `failed`; unrelated processes, or an unreadable process table, leave the row `failed`
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_an_old_lock_with_a_live_git_process_in_the_worktree_is_a_note`,
  `::test_a_live_git_process_named_by_dash_c_counts`,
  `::test_unrelated_processes_do_not_hide_a_stale_lock`,
  `::test_an_unreadable_process_table_still_reports_the_stale_lock`,
  `::test_a_real_git_process_in_the_worktree_is_seen`

#### Scenario: Report only
- **WHEN** doctor finds a stale lock
- **THEN** the lock file still exists afterwards
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_the_check_never_removes_the_lock`

#### Scenario: Wired into doctor
- **WHEN** the row is failed
- **THEN** the full doctor collection lists it in its sections and its issues
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_a_stale_lock_makes_full_doctor_collection_report_an_issue`
