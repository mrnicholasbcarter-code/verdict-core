# Spec Delta

## Purpose

A leftover `index.lock` in the installed-main worktree silently blocks a reinstall. Doctor flags it and
never claims it is unused or offers to remove it.

## ADDED Requirements

### Requirement: Doctor flags an index.lock in the installed-main worktree

`verdict doctor` SHALL add an "Installed main index.lock" row when the `verdict-acceptance.service` unit
is loaded, has a `WorkingDirectory` that is a git checkout, and that checkout's git directory contains
`index.lock`. A linked worktree's lock lives in its own admin directory, not beside the main repository's.

The row SHALL state the lock path. For an inspectable, unchanged regular file, it SHALL give the age
in minutes. A lock at least 600 s old SHALL be `failed` and add a doctor issue; a younger one SHALL be a
`note`. Doctor SHALL compare descriptors in `/proc/<pid>/task/<tid>/fd` for every visible thread against
that same lock's device and inode, name every matching thread as `pid P tid T ('command')`. With no
matches it SHALL say `no holder found`. Holders and unreadable,
empty or filtered `/proc` SHALL NOT change severity.

For this measured lock, every matching thread found SHALL be represented in the diagnostic evidence.
The row SHALL say Verdict cannot prove absence of holders, name `fuser` and `lsof` as checks, and advise
against removal. Doctor SHALL quote and escape paths and thread names as data, not
instructions. Neither the finding nor the summary SHALL infer a repair from them. The structured doctor report
SHALL retain report-only issue identity when a later surface reuses an issue string without its original
section label. Acceptance and startup SHALL preserve that identity: a report-only lock issue alone SHALL NOT
acquire inferred repair advice from acceptance failure summaries or automatic-repair confirmation. An
unrelated actionable issue SHALL retain normal repair behavior. Doctor SHALL NOT claim a lock is stale or
unused, offer a repair or removal command, emit `repair_path` or remove the lock.

If the entry is a symlink (including dangling), a non-regular object, either inspection fails, or the entry
vanishes or changes (device, inode, modification time or size) during the scan, doctor SHALL avoid attributing
the previous entry's age or holders to it. A non-regular object SHALL be reported as a `note` without an age,
holder claim or checks. A replacement inode SHALL be rescanned and, if stable, reported using its own age, holders
and severity. If replacement retries are exhausted, or the same inode changes in place, doctor SHALL instead
give a `note` requesting a retry without age, holders or check commands. Only a missing entry at recheck
SHALL be called vanished; other inspection errors SHALL be reported as cannot be inspected. When the unit is
not loaded, has no `WorkingDirectory`, the directory
is not a git checkout, or the entry is initially absent, doctor SHALL add no row.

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
- **THEN** the row says `held by pid P tid T ('command')` and keeps its severity
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_a_holder_is_named_with_pid_tid_and_command_and_severity_does_not_loosen`

#### Scenario: Nine matching threads
- **WHEN** nine threads have the lock open
- **THEN** all nine are named in the row and all nine holder records are in the diagnostic evidence
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_nine_holders_names_every_matching_thread`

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
- **THEN** doctor never declares the lock stale or offers removal, regardless of quoted data
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_no_row_field_or_log_line_ever_says_stale_or_offers_removal`,
  `::test_the_source_has_no_repair_or_staleness_vocabulary_for_the_lock`

#### Scenario: Report only in text mode
- **WHEN** CLI or home renders a lock issue, even with control characters or repair text in display fields
- **THEN** the finding and summary show escaped data without suggesting a repair
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_lock_is_report_only_in_finding_and_summary`

#### Scenario: Report-only acceptance and startup
- **WHEN** the lock finding is the only doctor issue and acceptance records a red doctor check
- **THEN** later doctor and startup views retain report-only identity, do not infer repair advice, and do not offer automatic repairs; mixed reports retain repair behavior for unrelated actionable issues
- **TEST** `tests/test_acceptance.py::test_report_only_doctor_issue_is_not_echoed_as_repairable_acceptance_reason`, `tests/test_acceptance.py::test_report_only_red_acceptance_result_keeps_identity_in_doctor_report`, `tests/test_home_startup_routing.py::test_lock_only_startup_does_not_offer_automatic_repairs`, `tests/test_home_startup_routing.py::test_mixed_startup_still_offers_automatic_repairs`

#### Scenario: Stable replacement lock
- **WHEN** the measured lock is replaced by a new inode during the holder scan and the replacement remains stable
- **THEN** doctor rescans the replacement and reports its own age, holders and severity without attributing the old lock's evidence
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_new_lock_is_remeasured_after_verified_identity_change`, `tests/test_doctor_installed_main_index_lock.py::test_final_lstat_stable_replacement_is_remeasured`

#### Scenario: Replacement after the first stability check
- **WHEN** the lock path is replaced immediately after a successful stability check, before doctor reports the measured result
- **THEN** the final path check detects and rescans the new inode, reporting only its fresh age and severity
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_replacement_between_stability_check_and_age_read_is_not_reported`

#### Scenario: In-place mutation
- **WHEN** the same inode changes during the scan
- **THEN** doctor requests a retry without age, holders or check commands
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_in_place_metadata_change_is_reported_for_retry`

#### Scenario: Exhausted replacement retries
- **WHEN** the lock path is replaced during all three holder scans before a stable replacement can be measured
- **THEN** doctor requests a retry without age, holders or check commands
- **TEST** `tests/test_repeated_lock_replacement_is_reported_for_retry`

#### Scenario: Cannot inspect
- **WHEN** the initial or final inspection is denied
- **THEN** a note reports the inspection error, not disappearance or a measured lock
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_cannot_inspect_is_not_absence_or_disappearance`

#### Scenario: Non-regular object at the lock path
- **WHEN** `index.lock` is a directory or another non-regular object
- **THEN** a note reports the blocking object without age, holder claims, or check commands
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_non_regular_lock_entry_is_not_reported_as_file_age_or_holder`

#### Scenario: Symlink at the lock path
- **WHEN** the entry is a symlink, even one without a target
- **THEN** a note reports the blocking entry without using the target's age or holders
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_lock_symlink_is_reported_without_borrowing_target_age_or_holders`

#### Scenario: Lock vanishes
- **WHEN** the lock is removed after it was measured
- **THEN** the row is a `note` saying it vanished, with no crash
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_the_lock_vanishing_before_the_report_is_said_not_crashed_on`

#### Scenario: No lock, no unit
- **WHEN** there is no lock or the unit is not loaded
- **THEN** there is no row
- **TEST** `tests/test_doctor_installed_main_index_lock.py::test_no_lock_or_no_unit_gives_no_row`
