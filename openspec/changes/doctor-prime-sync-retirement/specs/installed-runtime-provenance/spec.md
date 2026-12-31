# Spec Delta: installed-runtime-provenance

## MODIFIED Requirements

### Requirement: Doctor reports one row per loaded runtime unit

`installed_runtime_rows()` SHALL report the imported package, recorded build, gateway origin (`OMNIROUTE_BASE_URL` or default) and effective `VERDICT_HOME` for each loaded identify, identify-screen, acceptance, metadata-refresh and serve unit. Retired prove-at-rest and census units SHALL retain their timer-state checks. Neither runtime nor code-path diagnostics SHALL query or report `verdict-prime-sync.service` or `verdict-prime-sync.timer`.

#### Scenario: Doctor rows
- **WHEN** the serve unit imports a different checkout from its working directory
- **THEN** its row fails and identifies the imported package
- **TEST** `tests/test_doctor_installed_state.py::test_installed_runtime_provenance_and_shared_coordinator_cutover`

#### Scenario: Sync is not a tracked runtime
- **WHEN** doctor enumerates unit properties to check imports and runtime provenance
- **THEN** it queries serve but neither Prime sync unit
- **TEST** `tests/test_doctor_service_code_path.py::test_doctor_never_queries_retired_prime_sync`
