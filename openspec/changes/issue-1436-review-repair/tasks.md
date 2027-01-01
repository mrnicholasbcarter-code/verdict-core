# Tasks

- [ ] 1.1 Record blocking findings and the rejected commit on a failed review.
      Verify: a test reads them back after a restart, and a changed file fails the digest.
- [ ] 1.2 Add REVIEW_REPAIR, its transitions and its `repair_attempts` charge.
      Verify: old ledger fixtures replay unchanged, and an exhausted allowance blocks.
- [ ] 2.1 Decide repairability in the EXECUTE stage, off by default.
      Verify: one test per blocking condition, and one with the switch off.
- [ ] 2.2 Run one fixer from the rejected commit within the approved scope.
      Verify: unchanged output and an out-of-scope edit both block.
- [ ] 2.3 Verify and review the repaired commit with the stricter independence rule.
      Verify: same-family-only capacity blocks; FAIL then PASS reaches verification.
- [ ] 2.4 Restart behaviour.
      Verify: a crash after the charge leaves it spent and starts one fixer.
- [ ] 3.1 Document the switch and the block reasons.
      Verify: `scripts/check_doc_links.py` passes.
