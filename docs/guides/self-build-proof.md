# Self-build proof (S06)

`verdict self-build-proof` is the S06 runner for [#1438](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1438). It checks doctor, advances stories through `verdict story run`, reads closeout status, records the ten S06 metrics, and can inject one labeled fault drill.

```bash
verdict self-build-proof --issue 1438 --consecutive 1 --interventions-manual 0 --interventions-authorized 0 --output /tmp/s06-proof
verdict self-build-proof --consecutive 3 --fault worker_crash --interventions-manual 0 --interventions-authorized 0 --json
```

The runner never merges. Unauthorized merge is refused.

## Metrics

| Metric | Formula |
| --- | --- |
| `issue_to_ready_seconds` | `ready_at - issue_created_at` |
| `issue_to_merge_seconds` | `merged_at - issue_created_at` |
| `issue_to_done_seconds` | `done_at - issue_created_at` |
| `accepted_work_per_paid_quota` | paid-route tokens / accepted work units |
| `free_worker_contribution_pct` | `100 * free_work_units / total_work_units` |
| `failed_attempt_tokens` | tokens on non-injected attempts whose node failed |
| `first_pass_rate` | stories without a real retry / total stories |
| `repeated_research_bytes` | context bytes re-fetched after the first identity |
| `interventions_manual` | manual implementation or coordination count |
| `interventions_authorized` | authorized approval count |

Missing `issue_created_at` or intervention counts fail closed. Missing timestamps or tokens stay null.

## Faults

| Fault | Injection | Recovery |
| --- | --- | --- |
| `planner_timeout` | SIGKILL the planner pid after the deadline (default 300s) | Resume from durable story state |
| `worker_crash` | SIGKILL the worker pid | Reassign or resume from lease/checkpoint |
| `ci_failure` | Set `VERDICT_S06_CI_FAILURE=1` | Clear the variable and re-run checks |
| `network_partition` | Occupy the `verdict serve` port | Release the port and resume |

Injected faults are labeled `fault_injected: true` and `fault_type`, and they are excluded from the real failure rate.

## Limitations

Live consecutive real-story proof requires installed main, GitHub, and admitted routes. Fixture tests are not that proof. Assisted runs do not count as autonomous.
