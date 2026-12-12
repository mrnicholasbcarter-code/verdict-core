# Spec Delta

## Purpose

A leftover `index.lock` in the installed-main worktree silently blocks a reinstall. Doctor flags it and
never claims it is unused or offers to remove it.

## ADDED Requirements

### Requirement: Doctor flags an index.lock in the installed-main worktree

`verdict doctor` SHALL add an "Installed main index.lock" row when the `verdict-acceptance.service` unit
is loaded, has a `WorkingDirectory` that is a git checkout, and that checkout's git directory contains
`index.lock`. A linked worktree's lock lives in its own admin directory, not beside the main repository's.

The row SHALL state the lock path and its age in minutes. A lock at least 600 s old SHALL be `failed` and
add a doctor issue; a younger one SHALL be a `note`. The row SHALL list every thread found with the lock
open as `pid P tid T (command)` ("held by ..."), found by comparing device and inode of the descriptors in
`/proc/<pid>/task/<tid>/fd` for every thread, and SHALL otherwise say `no holder found`. A holder found
SHALL change the wording and never the severity.

The row SHALL say that Verdict cannot prove that no process holds the lock, SHALL name `fuser <path>` and
`lsof <path>` as the way to check, and SHALL say to remove the lock only after that check. Doctor SHALL NOT
claim that a lock is stale or unused, SHALL NOT emit a `repair_path`, a `repair:` text or a removal command
(`rm`), and SHALL NOT remove the lock. An unreadable, empty or filtered `/proc` SHALL NOT change this: the row
still flags the lock.

When the lock disappears between being measured and being reported, the row SHALL be a `note` saying it
vanished. When the unit is not loaded, has no `WorkingDirectory`, the directory is not a git checkout, or
there is no lock, doctor SHALL add no row.

#### Scenario: Old lock in a linked worktree
- **WHEN** the installed-main worktree has a 3 h old `index.lock`
- **THEN** one `failed` row names the path and `180 min`, names `fuser` and `lsof`, and contains no `rm`, `repair` or "stale"
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_an_old_lock_is_a_failed_row_that_names_the_checks`

#### Scenario: Young lock
- **WHEN** the lock is 30 s old
- **THEN** the row is a `note` with the same wording
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_a_young_lock_is_a_note`

#### Scenario: Holder found
- **WHEN** a process has the lock open
- **THEN** the row says "held by pid P tid T (command)" and keeps its severity
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_a_holder_is_named_with_pid_tid_and_command_and_severity_does_not_loosen`

#### Scenario: Holder with a private file table
- **WHEN** only a worker thread, whose files table was unshared, has the lock open and the leader shows none
- **THEN** the row reports that thread; with the thread scan disabled it still contains no removal text
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_a_thread_with_a_private_file_table_is_found_by_the_task_scan`,
  `::test_with_the_thread_scan_disabled_the_row_still_has_no_removal_text`

#### Scenario: Unreadable, empty or foreign /proc
- **WHEN** `/proc` is missing, empty, or lists a process whose descriptors are refused
- **THEN** the row still flags the lock, says `no holder found`, names the checks and has no removal text
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_an_unreadable_empty_or_foreign_proc_still_flags_the_lock`

#### Scenario: Never stale, never removal
- **WHEN** any scenario above runs, at any lock age
- **THEN** no row, field, log line or source text carries `repair_path`, `rm `, `rm --` or "stale"
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_no_row_field_or_log_line_ever_says_stale_or_offers_removal`,
  `::test_the_source_has_no_repair_or_staleness_vocabulary_for_the_lock`

#### Scenario: Lock vanishes
- **WHEN** the lock is removed after it was measured
- **THEN** the row is a `note` saying it vanished, with no crash
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_the_lock_vanishing_before_the_report_is_said_not_crashed_on`

#### Scenario: No lock, no unit
- **WHEN** there is no lock or the unit is not loaded
- **THEN** there is no row
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_no_lock_or_no_unit_gives_no_row`
