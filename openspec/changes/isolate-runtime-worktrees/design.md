# Design: Runtime checkout isolation

## Context

Story run directories hold durable evidence under protected state. A checkout nested there makes ordinary test writes indistinguishable from state writes.

## Goals / Non-Goals

Keep the existing test guard and run identity. Do not move evidence, edit generated work, or weaken verification.

## Decisions

1. For state-backed runs derive a private checkout directory under the user worktrees directory using a digest of the resolved run path. Preserve the worktrees parent name and node attempt naming used by executors.
2. Use the same directory for attempts, integration, baselines and deadline checkpoint lookup. Other runs retain the existing layout.

### Security / trust implications

Reject redirected checkout roots and roots inside configured state. Preserve quarantine markers, ownership checks and cleanup guards. Do not hide the real home from pytest.

### Routing / context / memory implications

No model or routing changes. Controls, receipts, event logs and context remain in the run directory.

### Migration / rollback

No in-place move. Before switching runtime versions ensure no active writers or outstanding quarantined checkouts. Reverting restores the original path selection.

### ADR impact

ADR-056 containment checks remain on actual checkout paths.

## Risks / Trade-offs

A redirected worktrees parent fails closed. Empty private parent directories can remain after cleanup; removing unrelated work is out of scope.
