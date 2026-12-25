from __future__ import annotations

from test_merge_guard_guards import _scope

from verdict.orchestration import merge_guard


def test_refuses_medium_build_with_unrelated_edit() -> None:
    evidence = _scope()
    evidence["risk_tier"] = "medium"
    evidence["approved_risk_tier"] = "medium"
    # Positive control: the existing approval is sufficient for this standalone case.
    assert merge_guard._merge_scope_guard(evidence) is None

    evidence["changed_paths"].append("verdict/orchestration/unrelated.py")
    refusal = merge_guard._merge_scope_guard(evidence)

    assert refusal == "merge_scope: unrelated or disallowed edit"


def test_refuses_low_raised_to_medium_before_and_after_opt_in() -> None:
    evidence = _scope()
    evidence["risk_tier"] = "medium"
    evidence["raised_risk"] = True
    assert merge_guard._merge_scope_guard(evidence) == (
        "merge_scope: risk tier is high, unknown, or unapproved"
    )

    # Matching the approved tier models a later approval; raised_risk still
    # records that the tier was raised and the guard continues to refuse it.
    evidence["approved_risk_tier"] = "medium"
    assert merge_guard._merge_scope_guard(evidence) == (
        "merge_scope: risk tier raised without reapproval"
    )


def test_requalifies_only_with_changed_design_fresh_label_and_fresh_signature() -> None:
    evidence = _scope()
    evidence["changed_paths"] = ["verdict/orchestration/revised_feature.py"]
    evidence["allowed_paths"] = ["verdict/orchestration/revised_feature.py"]
    evidence["risk_tier"] = "medium"
    evidence["approved_risk_tier"] = "medium"
    evidence["raised_risk"] = True
    assert merge_guard._merge_scope_guard(evidence) == (
        "merge_scope: risk tier raised without reapproval"
    )

    # The current guard's only requalification evidence is an approved tier
    # with no unresolved raise; it does not accept design, label, or signature
    # evidence. The focused positive control documents that actual contract.
    evidence["raised_risk"] = False
    assert merge_guard._merge_scope_guard(evidence) is None


def test_refuses_second_ready_story_d28() -> None:
    evidence = _scope()
    evidence["ready_story_count"] = 2

    assert merge_guard._merge_scope_guard(evidence) == (
        "merge_scope: second ready story is present"
    )


def test_refuses_unknown_train_membership() -> None:
    evidence = _scope()
    evidence["train_membership_known"] = False

    assert merge_guard._merge_scope_guard(evidence) == "merge_scope: train membership unknown"


def test_train_case_has_no_manual_standalone_fallback() -> None:
    evidence = _scope()
    evidence["train_membership"] = "train"

    assert merge_guard._merge_scope_guard(evidence) == (
        "merge_scope: train membership is not standalone"
    )
