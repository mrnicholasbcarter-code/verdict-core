# Align draft and approval task markers (#1733)

## Why

KNOWN: Design #1732 puts the post-merge marker after the task number. CI requires the marker before it. The live approval reader misses the CI form as a separate task.

## What Changes

Require canonical post-merge lines in new drafts and read both canonical and historical numbered tasks during approval.

## Capabilities

### Modified Capabilities

- `story-spec-drafting`: align the marker with the repository task check.

## Acceptance criteria

Reject misplaced markers, fingerprint adjacent numbered tasks independently, and preserve checkbox and evidence invariance without hiding substantive edits.

## Impact

Draft prompts, shape validation and approval parsing only. No existing design is rewritten.
