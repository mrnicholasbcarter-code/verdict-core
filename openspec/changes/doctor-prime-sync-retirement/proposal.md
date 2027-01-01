## Why

KNOWN: Prime sync is optional. Checking a disabled timer or an old service result makes `verdict doctor` report a problem even when the operator intentionally stopped using sync.

## What Changes

Stop querying the Prime sync timer and service. Do not offer to enable them. Keep Prime registry and harness checks and the explicit `verdict harness prime install-service` command.

## Capabilities

### Modified Capabilities

- `setup-host-prerequisites`: remove the timer and service from doctor, whether Prime is installed or not.
- `installed-runtime-provenance`: exclude the sync unit from build and code-path checks.

## Impact

Only diagnostics change. No unit is installed, disabled or removed. Operators who opt into sync must check its service status separately.

## Acceptance criteria

Doctor does not request either unit's state or properties or emit a row for it. A broken registry with Prime installed still fails, as does an active runtime importing the wrong build.
