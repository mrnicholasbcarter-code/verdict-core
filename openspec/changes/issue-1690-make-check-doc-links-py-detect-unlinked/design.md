## Context

The current checker validates outgoing local references but does not establish whether a document can be discovered through another document. Existing broken links must remain independently actionable. The new orphan gate must distinguish inherited documentation debt from regressions introduced by a pull request.

## Goals / Non-Goals

Goals are deterministic inbound-link detection, explicit eligibility classification, revision-correct comparison, actionable diagnostics, and preservation of existing link-check behavior.

Non-goals are proving reachability from an entry point, detecting disconnected clusters, validating external references, automatically repairing documentation, and clearing the existing orphan backlog.

## Decisions

1. Preserve the existing checker invocation and introduce explicit orphan-report and orphan-comparison modes. A report lists findings without imposing a regression policy. Comparison mode requires a resolvable baseline and head.
2. Build each orphan graph from the complete tracked Markdown and MDX inventory of its revision. Preserve existing explicit input and prefix exclusion behavior for ordinary link checks. Reject incomplete scan selections in comparison mode rather than silently comparing partial graphs.
3. Reuse existing local-link parsing, fenced-example handling, target resolution, and anchor validation. Resolve relative references from the source document and repository-root-relative references from the repository root. Associate each valid Markdown destination with its normalized repository-relative document identity.
4. Count an inbound edge only when source and destination identities differ. Ignore self-links regardless of spelling, repetition, or fragment. An invalid destination or anchor never supplies an edge. All scanned documents, including documents exempt from orphan reporting, may supply valid inbound edges.
5. Define active candidates as tracked Markdown and MDX documents minus declared roots, generated documentation, and ADR, proof, archive, and specification history. Inventory existing repository conventions during implementation and encode the resulting category rules and explicit root declarations as documented, deterministic policy data. Do not infer exemptions from inbound counts or assume every index document is a root.
6. Apply the same checker implementation and classification algorithm to both revisions. Resolve policy data independently from each revision's tracked contents, including declarations and classification metadata. Use a documented built-in compatibility policy for revisions that predate the policy declaration mechanism; establish its rules from the confirmed pre-change repository conventions. An explicitly present but malformed policy, unreadable required metadata, or an unsupported policy version is an execution error, not a fallback opportunity. Test the compatibility policy against the original inventory before enabling enforcement.
7. Compute the pull request baseline as the merge base of the actual pull request head and target branch revisions, not the target tip or a synthetic merge revision. Obtain sufficient history and scan the exact baseline and head trees using the same trusted scanning implementation, without executing code from either scanned tree.
8. Identify documents by normalized repository-relative identity across revisions. Newly orphaned documents are head orphans absent from the baseline orphan set; existing orphans are their intersection. A newly eligible unlinked document is a regression. Deleted or newly exempt documents are not head findings. A rename is treated as removal and addition unless the resulting document has a qualifying inbound link.
9. Report new and existing orphans separately in stable identity order, with distinct diagnostics for execution errors. A successful comparison with only existing orphans exits zero; new orphans cause exit one. Reserve a distinct nonzero comparison status for execution errors. Never substitute an empty set for an unavailable or incomplete scan.
10. Keep broken-link validation and orphan comparison as independent CI checks. The orphan finding gate fails only for newly orphaned active documents after successful execution. Missing history and failed scans fail comparison execution separately. Existing broken-link findings retain their original diagnostics and failure behavior, regardless of orphan findings.
11. Configure pull request CI to obtain the actual head and target revisions and sufficient ancestry for merge-base resolution. Retain ordinary repository-wide broken-link validation outside pull request comparison contexts rather than inventing a baseline.

## Risks / Trade-offs

Revision-specific policy data means a classification change can introduce or remove findings without changing document links. This is intentional and must be visible in review. Compatibility rules reduce rollout noise but require explicit fixtures to prevent accidental differences between baseline and head classifications.

Full-history availability and two complete scans increase CI cost. Prefer correctness over partial comparisons and measure runtime after rollout. Identity-based comparison can flag renamed existing orphans; this avoids heuristic rename matching and makes the behavior predictable.

## Security / trust implications

Treat revision contents, document references, and policy declarations as untrusted data. Use bounded, declarative classification rules, validate their schema, and restrict document resolution to the scanned repository snapshot. Resolve revisions through validated version-control operations without shell interpolation. Do not execute scripts, configuration code, or document content from a scanned snapshot. Policy changes require normal review because exemptions affect enforcement.

## Routing / context / memory implications

The checker remains a local repository analysis operation. No application routing, external service, persistent memory, or cross-run orphan database is introduced. Maintain separate document inventories, policy contexts, and inbound-edge sets for each revision. Release snapshot-specific state after comparison to prevent cross-revision contamination.

## Migration / rollback

Confirm classification conventions and establish the compatibility policy before enabling enforcement. Run a report-only inventory and compare unchanged snapshots to verify that existing debt does not become a regression. Enable pull request comparison after history retrieval and error handling are tested. Roll back by disabling the orphan comparison invocation while retaining the original broken-link check. No stored baseline or data migration is required.

## ADR impact

No existing architectural decision is known to require replacement. Record the merge-base baseline, revision-local eligibility policy, compatibility fallback, and independent failure semantics in checker documentation. Reassess the need for an architectural decision record if classification becomes a shared repository-wide policy.