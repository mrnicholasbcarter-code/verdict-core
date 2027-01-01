# Spec Delta: setup-host-prerequisites

## MODIFIED Requirements

### Requirement: Doctor reports each host prerequisite with its exact repair

`verdict doctor` MUST report a missing ocr, version or digest mismatch, missing or inactive serve unit, unreachable or raising `/health` probe, and failures of the acceptance, metadata and identify timers. When Prime is installed it MUST report a missing registry, missing `providers.omniroute` or empty model list. Every failed prerequisite row MUST be an issue, end with `repair: <command>` and print that command in text mode. Doctor MUST NOT query or report `verdict-prime-sync.service` or `verdict-prime-sync.timer`, regardless of Prime installation or unit state.

#### Scenario: Host rows name their repair
- **WHEN** a host prerequisite is missing or broken
- **THEN** its row fails and `repair_command` returns the exact command
- **TEST** `tests/test_doctor_host_prerequisites.py::test_missing_ocr_fails_with_the_setup_repair`, `::test_wrong_ocr_version_and_digest_mismatch_fail`, `::test_missing_serve_unit_fails_without_probing_health`, `::test_inactive_serve_unit_names_enable_now`, `::test_unreachable_health_names_restart`, `::test_prime_registry_rows_name_each_repair`

#### Scenario: Timer rows name their installer
- **WHEN** the acceptance, metadata or identify timer is missing or failing
- **THEN** the row names `verdict acceptance install-service`, `verdict metadata install-service` or `verdict metadata refresh`, or `verdict identify install-service`
- **TEST** `tests/test_doctor_host_prerequisites.py::test_acceptance_timer_row_names_its_installer`, `::test_metadata_rows_name_the_exact_repair`, `::test_identify_timer_row_names_its_repair`

#### Scenario: Sync is not a prerequisite
- **WHEN** doctor collects host and timer rows
- **THEN** it requests neither the service result nor the timer state and emits no sync rows, even for failed units
- **TEST** `tests/test_doctor_host_prerequisites.py::test_prime_sync_service_row_is_absent`, `::test_missing_prime_sync_timer_is_not_a_doctor_row`, `tests/test_doctor_installed_state.py::test_installed_service_rows_omits_prime_sync_timer_when_it_failed`

#### Scenario: The prime-sync timer names the documented install
- **WHEN** the missing-timer repair helper is called directly outside a checkout
- **THEN** the repair names `verdict harness prime install-service`; the installed package provides it without doctor checking the timer
- **TEST** `tests/test_prime_sync_service.py::test_missing_timer_repair_names_the_package_installer`, `::test_installed_wheel_repair_and_installer_work_without_a_checkout`

#### Scenario: Prime is absent
- **WHEN** the Prime binary is absent
- **THEN** the registry row is `not-installed`, not a failure, and no harness or sync row is emitted
- **TEST** `tests/test_doctor_host_prerequisites.py::test_prime_rows_without_prime_are_not_installed_never_ok_or_failed`, `tests/test_cli_inprocess.py::test_cli_doctor_optional_prime_not_installed_is_not_an_issue`

#### Scenario: Unknown serve health is never healthy
- **WHEN** `verdict-serve.service` is active but `/health` does not answer or the probe raises
- **THEN** doctor fails the health row with `systemctl --user restart verdict-serve.service`, setup plans `host.serve`, and APPLY restarts the unit and fails with its logs if it stays unhealthy
- **TEST** `tests/test_doctor_host_prerequisites.py::test_a_health_probe_exception_is_a_failed_row`, `tests/test_setup_host.py::test_active_but_unhealthy_serve_is_planned_and_restarted`, `::test_a_health_probe_exception_is_never_healthy`, `::test_serve_still_unhealthy_after_restart_fails_with_its_logs`

#### Scenario: Failed rows fail doctor in both modes
- **WHEN** a host-prerequisite row fails
- **THEN** `verdict doctor --json` and text mode exit 1, and text mode prints `Repair: <command>`
- **TEST** `tests/test_cli_inprocess.py::test_cli_doctor_failed_host_prerequisite_names_its_repair_both_modes`
