## Why

Active documentation can be undiscoverable even when every existing link is valid. Detecting documents without inbound links makes discoverability reviewable without requiring contributors to resolve the entire existing backlog.

Risk tier: medium

## What Changes

- Extend the existing documentation checker with opt-in orphan reporting based on valid inbound links from other documents.
- Exclude declared roots, generated documentation, and ADR, proof, archive, and specification history from orphan candidates.
- Compare pull request orphan sets against the merge base of the head and target branch, distinguishing existing orphans from regressions.
- Fail the orphan regression gate only for newly orphaned active documents after a successful comparison. Treat comparison execution errors separately and preserve independent broken-link enforcement.
- Ensure CI obtains sufficient repository history for the comparison.

## Capabilities

### New Capabilities

- `documentation-orphan-detection`: Identify active Markdown documents without valid inbound links from other documents.
- `documentation-orphan-regression`: Compare revision-specific orphan sets and enforce discoverability regressions in pull requests.

## Acceptance Criteria

The following acceptance checklist is quoted verbatim. Its CI criterion applies specifically to orphan findings after a successful comparison, not to independent broken-link checks or execution errors.

- [ ] Report an active Markdown file as orphaned when no other document links to it. One or many links to itself, including links to its own headings, do not count. A valid link from a different document counts, including a link to a heading.
- [ ] Exclude declared roots, generated docs, and ADR/proof/archive/spec history.
- [ ] CI fails only on newly orphaned active docs.
- [ ] Existing link check still passes across the repository.

## Impact

KNOWN: The existing checker scans tracked Markdown and MDX documents by default, supports explicit inputs and prefix exclusions, ignores fenced examples, and validates local targets and anchors. Existing CI uses a shallow checkout.

INFERRED: Reusing link validation for inbound-edge collection should minimize behavioral drift. Comparing two complete revision snapshots increases CI processing and history requirements.

NOT AVAILABLE: The authoritative root declarations, exact repository classification conventions, current orphan inventory, and measured comparison runtime require confirmation during implementation.