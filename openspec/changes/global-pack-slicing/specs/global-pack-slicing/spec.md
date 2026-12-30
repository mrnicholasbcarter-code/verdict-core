# Spec Delta

## Purpose

One cited pack per run, sliced per node without a frontier call.

## ADDED Requirements

### Requirement: Run pack is cited and bound

The run SHALL store one global pack of cited items with scope tags, bound to the
repo SHA and source revisions.

#### Scenario: Pack stored once

- **WHEN** the first node of a git-backed run is hydrated
- **THEN** `context_artifacts/global-pack.json` exists with repo revision, source revisions and cited items

### Requirement: Node slice is deterministic

A node's pack SHALL be the shared core plus items whose scope matches the node.
Selection SHALL make no frontier call.

#### Scenario: Two slices of the same node match

- **WHEN** the same node is sliced twice from the same pack
- **THEN** the item ids and pack text are identical

### Requirement: Stale items are refreshed or dropped

An item whose source changed SHALL be refreshed or dropped. Stale content SHALL
NOT be served.

#### Scenario: Source file changes

- **WHEN** a cited file's bytes change after the pack was built
- **THEN** the served item content matches the new file or the item is absent

### Requirement: Contradicted items are withdrawn

An item contradicted by a later verified result SHALL be withdrawn for remaining nodes.

#### Scenario: Later node does not see a withdrawn item

- **WHEN** a verified result withdraws an item
- **THEN** a later node's slice does not include that item

### Requirement: Misses are attributed on the receipt

Each miss SHALL be a slicing miss or a research miss. Both counts SHALL appear
on the receipt when any miss was recorded.

#### Scenario: Receipt shows both counts

- **WHEN** a run records `pack_miss` with both counts
- **THEN** the receipt includes `slicing_miss` and `research_miss`
