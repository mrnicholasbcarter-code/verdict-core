# Spec Delta: Orchestration review coverage
## ADDED Requirements

### Requirement: OCR scope SHALL add only exact changed ordinary tests and Markdown/text paths

Verdict SHALL supplement OCR selection only with exact, representable repo-relative paths from the reviewed `base_ref..head_ref` diff, deduplicated in first-seen order. It SHALL retain existing ordinary test naming and layout rules and additionally admit ordinary root or nested files with a nonempty stem and final case-sensitive `.md` or `.txt` suffix. A case-insensitive path component `fixtures`, `testdata`, `generated` or `__fixtures__` SHALL prevent either allowance. The additive rule SHALL contain only `include`, preserving OCR defaults, explicit excludes and independent and security review. Rule entries SHALL NOT count as coverage or relax any existing veto.

#### Scenario: README only requires real review
- **WHEN** only ordinary `README.md` changed
- **THEN** the rule is exactly `{"include":["README.md"]}` without a leading slash or glob
- **AND** the run cannot proceed past review without an independent PASS

#### Scenario: Nested text only
- **WHEN** only ordinary `docs/notes.txt` changed
- **THEN** the rule is exactly `{"include":["docs/notes.txt"]}`

#### Scenario: Mixed changes preserve default source selection
- **WHEN** the differ reports `sample.py`, `tests/test_calc.py`, `docs/notes.txt`, `docs/Generated/guide.md`, `docs/notes.txt`, `README.md`, `docs/README.md`, `fixtures/test_calc.py`, `guide.mdx`, `notes.txt.bak`, `README`, `NOTES.TXT` in order
- **THEN** the rule is exactly `{"include":["tests/test_calc.py","docs/notes.txt","README.md","docs/README.md"]}`
- **AND** `sample.py` remains subject to normal OCR selection

#### Scenario: Explicit exclusion or protected-only input leaves no selection
- **GIVEN** OCR explicitly excludes the sole changed `README.md` or only protected files changed
- **WHEN** OCR skips review or selects nothing
- **THEN** Verdict returns `ERROR` and blocks the run without overriding exclusions or broadening the rule

#### Scenario: A rule cannot override a coverage veto
- **GIVEN** the rule includes `README.md`
- **WHEN** OCR reports skipped status or terminal state, explicitly empty selection, or an invalid or nonpositive reviewed-file count
- **THEN** review remains `ERROR` even with another positive coverage signal
- **AND** absent positive evidence also remains `ERROR`; blocking findings on otherwise valid coverage remain `FAIL`

#### Scenario: Ambiguous target in a mixed diff
- **WHEN** an intended inclusion such as `docs/a[1].md` cannot be represented literally alongside `sample.py`
- **THEN** Verdict SHALL return review `ERROR` and block rather than emit a pattern, silently omit the target or accept sibling coverage
- **AND** Verdict SHALL NOT emit absolute, traversing or directory patterns, or reinterpret quoting, whitespace or separators as another path

#### Scenario: No diff names available
- **WHEN** the diff is empty or its lookup fails rather than returning a known unrepresentable target
- **THEN** the additive rule remains `{"include":[]}` and supplies no coverage evidence
