# Tasks

## 1. Doctor diagnostics

- [x] 1.1 Remove sync probes, not just output. Verify with `python -m pytest -q tests/test_doctor_host_prerequisites.py tests/test_doctor_installed_state.py tests/test_doctor_service_code_path.py`.
- [x] 1.2 Update CLI and harness documentation. Test the optional installer, setup and doctor exits with `python -m pytest -q tests/test_prime_sync_service.py tests/test_setup_host.py tests/test_cli_inprocess.py`.
- [ ] (post-merge) 1.3 On installed merged main, verify `verdict doctor --json` and `verdict doctor` have no Prime sync timer, service, code-path or runtime rows. Record the SHA and output, including unrelated failures.
