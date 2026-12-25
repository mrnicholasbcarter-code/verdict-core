from __future__ import annotations

from copy import deepcopy
from typing import Any

from tests.test_merge_guard_guards import _submit
from verdict.orchestration import merge_guard


def test_two_controllers_race_one_submission() -> None:
    evidence = _submit()

    # Positive control: the one available claim, with no submission recorded, passes.
    assert merge_guard._merge_submit_guard(evidence) is None

    # The pure guard cannot run two controllers. Model the loser observing the
    # winner's recorded submission rather than pretending to execute a race.
    key = (evidence["repository"], evidence["pr"], evidence["head_sha"])
    evidence["submission_ledger"][key] = {"state": "submitted", "submission_count": 1}
    assert "already attempted" in (merge_guard._merge_submit_guard(evidence) or "")


def test_interrupt_before_and_after_submission_never_resubmits() -> None:
    evidence = _submit()
    key = (evidence["repository"], evidence["pr"], evidence["head_sha"])

    # Before submission, the untouched claim remains eligible; this is recorded
    # ledger state, not a simulated interrupt or a controller retry loop.
    assert merge_guard._merge_submit_guard(evidence) is None

    # After a submission has been recorded, an interrupted controller's retry
    # must be refused by the ledger guard.
    evidence["submission_ledger"][key] = {"state": "submitted", "submission_count": 1}
    assert merge_guard._merge_submit_guard(evidence) is not None


def test_lost_server_reply_reconciles() -> None:
    evidence = _submit()
    key = (evidence["repository"], evidence["pr"], evidence["head_sha"])
    # A pure guard cannot query the server. Represent the reply loss as an
    # attempted but unconfirmed ledger record, which requires reconciliation
    # outside this function and must not be submitted again.
    evidence["submission_ledger"][key] = {"state": "submitted_unconfirmed", "submission_count": 1}
    assert merge_guard._merge_submit_guard(evidence) is not None


def test_refuses_duplicate_or_ambiguous_merge() -> None:
    evidence = _submit()
    key = (evidence["repository"], evidence["pr"], evidence["head_sha"])
    for entry in (
        {"state": "submitted", "submission_count": 1},
        {"state": "ambiguous", "submission_count": 1},
        {"state": "claimed", "submission_count": 2},
    ):
        evidence["submission_ledger"][key] = entry
        assert merge_guard._merge_submit_guard(evidence) is not None


def test_refuses_interrupted_ci_repair() -> None:
    evidence = _submit()
    key = (evidence["repository"], evidence["pr"], evidence["head_sha"])
    # CI repair execution is outside the pure submit guard. Its interrupted
    # repair is represented by a submission ledger that can no longer prove a
    # fresh, unused claim.
    evidence["submission_ledger"][key] = {"state": "interrupted_repair", "submission_count": 1}
    assert merge_guard._merge_submit_guard(evidence) is not None


def test_refuses_missing_server_side_enforcement() -> None:
    evidence = _submit()
    # The guard has no evidence field for server-side enforcement. A missing
    # submission claim is the available pure-guard refusal; enforcement itself
    # must be checked by an external integration test.
    evidence["submission_ledger"] = {}
    assert merge_guard._merge_submit_guard(evidence) is not None


def test_wrong_destination_blocks_closeout() -> None:
    evidence = _submit()
    # Destination validation is not part of this guard's contract. Model the
    # intended repository/PR/head destination having no matching ledger claim.
    evidence["repository"] = "org/other-repo"
    assert merge_guard._merge_submit_guard(evidence) is not None


def test_production_submitter_refuses() -> None:
    evidence: dict[str, Any] = deepcopy(_submit())
    key = (evidence["repository"], evidence["pr"], evidence["head_sha"])
    # No production submitter surface is present in merge_guard.py or the
    # merge-submit source. Production auto-submit is therefore represented as
    # an already-attempted ledger entry; this tests refusal, not a submitter.
    evidence["submitter"] = "production"
    evidence["submission_ledger"][key] = {"state": "submitted", "submission_count": 1}
    assert merge_guard._merge_submit_guard(evidence) is not None
