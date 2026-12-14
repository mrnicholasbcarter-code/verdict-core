## ADDED Requirements

### Requirement: Concrete provider-prefixed models are not combos
The admission combo check SHALL classify only `combo/*` ids as combo identities. A `claude/<model>` id SHALL NOT be dropped as an opaque/combo route solely because of its `claude` prefix.

#### Scenario: claude model is not a combo
- **WHEN** `_is_combo_identity("claude/claude-fable-5-2")` is evaluated
- **THEN** it returns false

#### Scenario: combo prefix is still opaque
- **WHEN** `_is_combo_identity("combo/anything")` is evaluated
- **THEN** it returns true
