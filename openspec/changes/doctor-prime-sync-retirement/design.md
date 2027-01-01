## Context

The host, timer, code-path and runtime checks query systemd independently. Hiding rows in the renderer would still query the units.

## Goals / Non-Goals

Remove the queries at their sources. Do not change the optional installer, registry setup or other services.

## Decisions

Drop the service result lookup from `verdict/setup_host.py` and the sync entries from the three checks in `verdict/doctor_diagnostics.py`. This supersedes only the doctor expectations for sync units in `prime-sync-unit-installed` and `default-executor-direct-gateway`. Test the historical checkout-shadowing failure with an injected unit, not a live dependency.

## Risks / Trade-offs

Doctor no longer detects sync failures for opt-in users. They can run `systemctl --user status verdict-prime-sync.timer verdict-prime-sync.service` directly.

## Security / trust implications

Doctor does not run the optional service's interpreter. Retain build and state-scope checks for the remaining tracked runtimes.

## Routing / context / memory implications

No changes to route selection, model refresh or stored state.

## Migration / rollback

No migration. Revert this change to restore the checks; neither direction modifies systemd configuration.

## ADR impact

No change to architecture or approval policy.
