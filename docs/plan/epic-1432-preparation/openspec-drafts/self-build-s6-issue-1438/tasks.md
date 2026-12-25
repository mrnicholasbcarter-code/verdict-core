# Tasks

## 1. Proof Orchestrator

- [ ] 1.1 Create `verdict/orchestration/self_build_proof.py` with `SelfBuildProof` class
- [ ] 1.2 Implement `run_proof(issue_number, consecutive, faults)` method
- [ ] 1.3 Integrate `verdict doctor` pre-check
- [ ] 1.4 Orchestrate `verdict orchestrate` with `--lifecycle --merge-authorized --proof-mode`
- [ ] 1.5 Orchestrate `verdict closeout run` (automatic via lifecycle)
- [ ] 1.6 Collect and aggregate all measurements

**Verification**: Orchestrator tested with mock orchestrate/closeout calls. Doctor pre-check verified. Measurement collection tested with known inputs.

## 2. CLI Command

- [ ] 2.1 Create `verdict/commands/self_build_proof.py` with `verdict self-build-proof` command
- [ ] 2.2 Accept `--issue`, `--consecutive`, `--fault`, `--output` arguments
- [ ] 2.3 Produce `SELF_BUILD_PROOF.md` report with measurements, limitations, recovery procedures

**Verification**: CLI command tested with all argument combinations. Report generation tested with sample data. Output format validated.

## 3. Proof Mode Integration

- [ ] 3.1 Add `--proof-mode` flag to `verdict orchestrate` (fault injection hooks, measurement emission)
- [ ] 3.2 Add `--fault` handling in lifecycle controller (S02)
- [ ] 3.3 Add `--measurement-output` to write measurements JSON
- [ ] 3.4 Add `--proof-mode` to `verdict closeout` (include measurements in evidence)

**Verification**: Proof mode flag tested end-to-end. Fault injection hooks triggered correctly. Measurement output written and parsed. Closeout proof mode includes measurements.

## 4. Fault Injection

- [ ] 4.1 Implement `planner_timeout` fault (kill at 300s)
- [ ] 4.2 Implement `worker_crash` fault (SIGKILL mid-execution)
- [ ] 4.3 Implement `ci_failure` fault (inject test failure via env)
- [ ] 4.4 Implement `network_partition` fault (block serve port temporarily)
- [ ] 4.5 Ensure all faults labeled in receipt: `fault_injected: true`, `fault_type`

**Verification**: Each fault type tested in isolation. Receipt labeling verified. Metrics exclude injected faults from real failure rate.

## 5. Measurement Collection

- [ ] 5.1 Implement measurement formulas for all 10 metrics
- [ ] 5.2 Record per-run measurements in receipt and proof report
- [ ] 5.3 Aggregate across consecutive runs
- [ ] 5.4 Document exact formulas in `SELF_BUILD_PROOF.md`

**Verification**: Each metric formula tested with known inputs. Receipt measurements match proof report. Aggregation verified for 3 consecutive runs.

## 6. Autonomous Claim Validation

- [ ] 6.1 Enforce `interventions_manual == 0` for autonomous label
- [ ] 6.2 Verify all authorized approvals pre-recorded
- [ ] 6.3 Verify no manual DAG/model scope/code/CI repair/delivery/merge on authorized path
- [ ] 6.4 Track and label `assisted` runs

**Verification**: Autonomous claim tested with manual intervention (should be labeled assisted). Authorized approvals checked before run. Assisted runs correctly labeled and excluded from autonomous metrics.

## 7. Proof Execution (Validation)

- [ ] 7.1 Identify smallest eligible real story (size:S, horizon:next, type:story)
- [ ] 7.2 Run `verdict self-build-proof --issue <smallest> --consecutive 1`
- [ ] 7.3 Verify autonomous completion, all measurements recorded
- [ ] 7.4 Run `verdict self-build-proof --issue <next> --consecutive 1` (multi-node)
- [ ] 7.5 Run fault injection tests for each fault type
- [ ] 7.6 Run `--consecutive 3` for repeatability
- [ ] 7.7 Independent review of proof report

**Verification**: Each execution step produces evidence. Smallest story identified from GitHub issues. Multi-node story runs successfully. All 4 fault types tested. 3 consecutive runs complete. Independent reviewer signs off.

## 8. OpenSpec Validation

- [ ] 8.1 Run `python -m verdict.openspec_vendor.validate_openspec_change docs/plan/epic-1432-preparation/openspec-drafts/self-build-s6-issue-1438` — passes
- [ ] 8.2 Run `ruff check . && ruff format --check . && mypy verdict --strict` — all pass
- [ ] 8.3 Run `python scripts/check_doc_links.py` — passes
- [ ] 8.4 Run `python scripts/check_reachability.py --ratchet-base origin/main` — no new findings

**Verification**: All four validation commands must pass with exit code 0. Output captured as evidence. **Verify** each validation command passes. **Test** reachability by confirming no new findings.