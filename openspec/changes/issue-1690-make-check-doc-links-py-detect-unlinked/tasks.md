# Tasks

## 1. Establish eligibility and compatibility rules

- [ ] 1.1 Inventory tracked Markdown and MDX documents, existing root declarations, generated documentation conventions, and ADR, proof, archive, and specification history classifications.
- [ ] 1.2 Define documented declarative eligibility rules and a compatibility policy for revisions predating the declaration mechanism.
- [ ] 1.3 Implement revision-local policy loading and validation, distinguishing absent legacy declarations from malformed or unsupported declarations.
- [ ] 1.4 Test and verify every exemption category, ordinary active documents, revision-specific declarations, and compatibility policy equivalence against the confirmed original inventory.

## 2. Implement orphan detection

- [ ] 2.1 Reuse existing Markdown parsing, local target resolution, and anchor validation to collect normalized document edges.
- [ ] 2.2 Exclude self-edges and invalid links while allowing exempt documents to supply qualifying inbound links.
- [ ] 2.3 Add deterministic report-only orphan output without changing the default link-check invocation or its existing input selection behavior.
- [ ] 2.4 Test zero inbound links, repeated self-links, self-heading links, distinct-document heading links, relative and root-relative references, invalid anchors, fenced examples, and MDX documents.
- [ ] 2.5 Verify existing broken-link diagnostics, explicit input handling, prefix exclusions, and clean and failing exit statuses through regression tests.

## 3. Implement revision comparison

- [ ] 3.1 Resolve the merge base of the actual pull request head and target revisions and obtain complete isolated document snapshots.
- [ ] 3.2 Apply the same scanning algorithm with independently resolved eligibility data to each revision and reject incomplete comparison selections.
- [ ] 3.3 Compute and separately report newly orphaned and existing documents in stable order.
- [ ] 3.4 Implement distinct execution-error diagnostics and nonzero status for unavailable history, invalid policy data, and incomplete or failed scans.
- [ ] 3.5 Test comparison against diverged branches, unchanged existing orphans, added unlinked documents, last-link removal, restored links, deletions, and renames.
- [ ] 3.6 Verify policy-only eligibility transitions and legacy-to-current policy comparisons using paired revision fixtures.
- [ ] 3.7 Test missing baselines, unavailable revisions, failed scans, and malformed policies to prove none can produce a clean comparison.

## 4. Integrate and validate CI

- [ ] 4.1 Configure pull request checkout and history retrieval to support merge-base resolution using the actual head and target revisions.
- [ ] 4.2 Run orphan comparison independently of the existing repository-wide broken-link check and preserve ordinary validation outside pull requests.
- [ ] 4.3 Verify the CI outcome matrix for existing orphans, new orphans, broken links, combined findings, and execution errors.
- [ ] 4.4 Run the repository-wide existing link check and a report-only orphan inventory; verify unchanged snapshots introduce no orphan regressions.
- [ ] 4.5 Document eligibility rules, compatibility behavior, comparison semantics, diagnostics, and rollback procedure.
- [ ] 4.6 (post-merge) Verify the first eligible pull request comparison resolves the intended merge base, reports inherited debt separately, and completes within acceptable CI runtime.