from __future__ import annotations

import base64
import hashlib
import json
from copy import deepcopy
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from verdict.orchestration import merge_guard

HEAD = "a" * 40
BASE = "b" * 40


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def _trust() -> dict[str, Any]:
    account_id = "42"
    private_key = Ed25519PrivateKey.from_private_bytes(b"\x01" * 32)
    public_key = base64.b64encode(
        private_key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
    ).decode()
    binding = {
        "repo": "org/repo",
        "pr": 17,
        "run": "run-1",
        "revision": 9,
        "head_repository": "org/repo",
        "head_branch": "verdict/issue-17-widget",
        "target_repository": "org/repo",
        "target_branch": "main",
        "head_sha": HEAD,
        "base_sha": BASE,
    }
    policy = {"merge_enable": True}
    policy_sha256 = hashlib.sha256(_canonical(policy)).hexdigest()
    anchor = hashlib.sha256(
        _canonical({"account_id": account_id, "public_key": public_key})
    ).hexdigest()
    payload = {
        "account_id": account_id,
        "nonce": "nonce-1",
        "policy_sha256": policy_sha256,
        "binding": binding,
    }
    return {
        "account_id": account_id,
        "pinned_account_id": account_id,
        "shared_login": False,
        "operator_proof_valid": False,
        "pinned_public_key": public_key,
        "anchor_fingerprint": anchor,
        "pinned_anchor_fingerprint": anchor,
        "revoked_anchors": [],
        "signature": base64.b64encode(private_key.sign(_canonical(payload))).decode(),
        "policy": policy,
        "policy_sha256": policy_sha256,
        "nonce": "nonce-1",
        "used_nonces": [],
        "binding": binding,
        "live_binding": binding.copy(),
        "signed_payload": payload,
    }


def _binding() -> dict[str, Any]:
    return {
        "ledger_available": True,
        "event_history_complete": True,
        "repository": "org/repo",
        "ledger_repository": "org/repo",
        "pr": 17,
        "ledger_pr": 17,
        "run_id": "run-1",
        "ledger_run_id": "run-1",
        "revision": 9,
        "ledger_revision": 9,
        "head_sha": HEAD,
        "bound_head_sha": HEAD,
        "base_sha": BASE,
        "bound_base_sha": BASE,
    }


def _checks() -> dict[str, Any]:
    return {
        "head_sha": HEAD,
        "expected_head_sha": HEAD,
        "base_sha": BASE,
        "expected_base_sha": BASE,
        "ruleset_readable": True,
        "required_checks": [{"name": "build", "source": "ci/app"}],
        "checks": [
            {
                "name": "build",
                "source": "ci/app",
                "head_sha": HEAD,
                "status": "completed",
                "conclusion": "success",
            }
        ],
    }


def _review() -> dict[str, Any]:
    return {
        "head_sha": HEAD,
        "reviewed_head_sha": HEAD,
        "status": "PASS",
        "author_identities": ["author-1"],
        "reviewer_identity": "reviewer-1",
        "author_families": ["claude"],
        "reviewer_family": "gpt",
        "full_diff_covered": True,
        "impact_covered": True,
    }


def _scope() -> dict[str, Any]:
    return {
        "risk_tier": "low",
        "approved_risk_tier": "low",
        "raised_risk": False,
        "changed_paths": ["verdict/orchestration/feature.py"],
        "allowed_paths": ["verdict/orchestration/feature.py"],
        "train_membership": "standalone",
        "train_membership_known": True,
        "ready_story_count": 1,
    }


def _submit() -> dict[str, Any]:
    return {
        "repository": "org/repo",
        "pr": 17,
        "head_sha": HEAD,
        "submission_ledger": {("org/repo", 17, HEAD): {"state": "claimed", "submission_count": 0}},
        "server_enforcement_verified": True,
    }


def _isolation() -> dict[str, Any]:
    return {
        "runtime_trusted": True,
        "runtime_identity": "verdict-control-plane",
        "candidate_identity": "candidate-worker",
        "candidate_can_read_merge_identity": False,
        "candidate_controls_runtime": False,
        "repository_binding_verified": True,
    }


@pytest.mark.parametrize(
    ("guard_name", "evidence_factory"),
    [
        ("_merge_trust_guard", _trust),
        ("_merge_binding_guard", _binding),
        ("_merge_checks_guard", _checks),
        ("_merge_review_guard", _review),
        ("_merge_scope_guard", _scope),
        ("_merge_submit_guard", _submit),
        ("_merge_isolation_guard", _isolation),
    ],
)
def test_guards_allow_complete_injected_evidence(guard_name: str, evidence_factory: Any) -> None:
    assert getattr(merge_guard, guard_name)(evidence_factory()) is None


def test_scope_allows_approved_medium_risk_standalone_story() -> None:
    evidence = _scope()
    evidence["risk_tier"] = "medium"
    evidence["approved_risk_tier"] = "medium"
    assert merge_guard._merge_scope_guard(evidence) is None


@pytest.mark.parametrize(
    ("author", "reviewer"),
    [
        ("ß", "reviewer-1"),
        ("ﬁ", "reviewer-1"),
        ("a" * 39 + "[bot]", "reviewer-1"),
        ("author-1", "ß"),
        ("author-1", "ﬁ"),
        ("author-1", "a" * 39 + "[bot]"),
    ],
)
def test_review_guard_rejects_invalid_login_identity(author: str, reviewer: str) -> None:
    evidence = _review()
    evidence["author_identities"] = [author]
    evidence["reviewer_identity"] = reviewer
    assert merge_guard._merge_review_guard(evidence) is not None


@pytest.mark.parametrize("login", ["a" * 39, "a" * 34 + "[bot]"])
def test_review_guard_allows_maximum_login_length(login: str) -> None:
    evidence = _review()
    evidence["author_identities"] = [login]
    evidence["reviewer_identity"] = "reviewer-1"
    assert merge_guard._merge_review_guard(evidence) is None


@pytest.mark.parametrize(
    ("guard_name", "evidence_factory", "field", "value", "reason"),
    [
        ("_merge_trust_guard", _trust, "account_id", "43", "account"),
        ("_merge_trust_guard", _trust, "shared_login", True, "operator"),
        ("_merge_trust_guard", _trust, "anchor_fingerprint", "changed", "anchor"),
        ("_merge_trust_guard", _trust, "revoked_anchors", ["unused"], "revoked"),
        ("_merge_trust_guard", _trust, "signature", "invalid", "signature"),
        ("_merge_trust_guard", _trust, "used_nonces", ["nonce-1"], "replay"),
        ("_merge_trust_guard", _trust, "policy", {"merge_enable": False}, "policy"),
        ("_merge_trust_guard", _trust, "binding", {}, "binding"),
        ("_merge_trust_guard", _trust, "live_binding", {}, "live"),
        ("_merge_binding_guard", _binding, "ledger_available", False, "ledger"),
        ("_merge_binding_guard", _binding, "event_history_complete", False, "history"),
        ("_merge_binding_guard", _binding, "ledger_repository", "other/repo", "repository"),
        ("_merge_binding_guard", _binding, "ledger_pr", 18, "pr"),
        ("_merge_binding_guard", _binding, "ledger_run_id", "replaced", "run"),
        ("_merge_binding_guard", _binding, "ledger_revision", 8, "revision"),
        ("_merge_binding_guard", _binding, "bound_head_sha", "c" * 40, "head"),
        ("_merge_binding_guard", _binding, "bound_base_sha", "c" * 40, "base"),
        ("_merge_checks_guard", _checks, "expected_head_sha", "c" * 40, "head"),
        ("_merge_checks_guard", _checks, "expected_base_sha", "c" * 40, "base"),
        ("_merge_checks_guard", _checks, "ruleset_readable", False, "ruleset"),
        ("_merge_checks_guard", _checks, "required_checks", [], "required"),
        (
            "_merge_checks_guard",
            _checks,
            "required_checks",
            [{"name": "build", "source": "different-ci"}],
            "missing",
        ),
        (
            "_merge_checks_guard",
            _checks,
            "checks",
            [{**_checks()["checks"][0], "head_sha": "c" * 40}],
            "exact head",
        ),
        (
            "_merge_checks_guard",
            _checks,
            "checks",
            [{**_checks()["checks"][0], "status": "queued"}],
            "complete",
        ),
        (
            "_merge_checks_guard",
            _checks,
            "checks",
            [{**_checks()["checks"][0], "conclusion": "failure"}],
            "green",
        ),
        *(
            (
                "_merge_checks_guard",
                _checks,
                "checks",
                [{**_checks()["checks"][0], "conclusion": conclusion}],
                "green",
            )
            for conclusion in ("skipped", "neutral", "cleared", "cancelled", "SUCCESS", None)
        ),
        *(
            ("_merge_submit_guard", _submit, "server_enforcement_verified", value, "enforcement")
            for value in (False, 1, "true")
        ),
        *(
            ("_merge_trust_guard", _trust, "shared_login", value, "operator")
            for value in (1, "true", "unknown", [], 0)
        ),
        *(
            ("_merge_review_guard", _review, "author_families", value, "author family")
            for value in (
                [""],
                [None],
                [1],
                ["unknown"],
                ["claude", " "],
                ["banana"],
                ["tbd"],
                ["(unknown)"],
                ["anthropic"],
                ["claude\u200b"],
            )
        ),
        ("_merge_review_guard", _review, "reviewer_family", "Unknown", "reviewer family"),
        ("_merge_review_guard", _review, "reviewer_family", "undetermined", "reviewer family"),
        ("_merge_review_guard", _review, "reviewer_family", "openai", "reviewer family"),
        ("_merge_review_guard", _review, "reviewer_family", "CLAUDE", "independent"),
        *(
            ("_merge_review_guard", _review, "author_identities", value, "authorship")
            for value in (
                ["  "],
                ["unknown"],
                ["author-1", None],
                ["author-1\u200b"],
                ["@author-1"],
                ["author.1"],
                ["author_1"],
                ["a" * 40],
            )
        ),
        *(
            ("_merge_review_guard", _review, "reviewer_identity", value, "unknown")
            for value in (" ", "unknown", "None", "n/a", 1)
        ),
        *(
            ("_merge_isolation_guard", _isolation, field, value, "identity unknown")
            for field in ("runtime_identity", "candidate_identity")
            for value in (" ", "unknown", "none")
        ),
        (
            "_merge_submit_guard",
            _submit,
            "submission_ledger",
            {
                ("org/repo", 17, HEAD): {"state": "claimed", "submission_count": 0},
                ("ORG/repo", 17, BASE): {"state": "submitted", "submission_count": 1},
            },
            "another head",
        ),
        (
            "_merge_submit_guard",
            _submit,
            "submission_ledger",
            {
                ("org/repo", 17, HEAD): {"state": "claimed", "submission_count": 0},
                ("org/repo", "17", BASE): {"state": "submitted", "submission_count": 1},
            },
            "key unread",
        ),
        (
            "_merge_submit_guard",
            _submit,
            "submission_ledger",
            {
                ("org/repo", 17, HEAD): {"state": "claimed", "submission_count": 0},
                ("org/repo", 17, BASE): {"state": "submitted", "submission_count": 1},
            },
            "another head",
        ),
        ("_merge_review_guard", _review, "reviewer_identity", "author-1", "independent"),
        ("_merge_review_guard", _review, "reviewer_family", "claude", "family"),
        ("_merge_review_guard", _review, "reviewed_head_sha", "c" * 40, "head"),
        ("_merge_review_guard", _review, "full_diff_covered", False, "diff"),
        ("_merge_review_guard", _review, "impact_covered", False, "impact"),
        ("_merge_review_guard", _review, "status", "FAIL", "pass"),
        ("_merge_scope_guard", _scope, "risk_tier", "high", "risk"),
        ("_merge_scope_guard", _scope, "train_membership", "integration/epic", "standalone"),
        ("_merge_scope_guard", _scope, "raised_risk", True, "raised"),
        ("_merge_scope_guard", _scope, "changed_paths", ["unrelated/file.py"], "unrelated"),
        ("_merge_scope_guard", _scope, "train_membership_known", False, "train"),
        ("_merge_scope_guard", _scope, "ready_story_count", 2, "second"),
        ("_merge_submit_guard", _submit, "submission_ledger", {}, "ledger"),
        (
            "_merge_submit_guard",
            _submit,
            "submission_ledger",
            {("org/repo", 17, HEAD): {"state": "submitted", "submission_count": 1}},
            "attempted",
        ),
        (
            "_merge_submit_guard",
            _submit,
            "submission_ledger",
            {("org/repo", 17, HEAD): {"state": "unknown", "submission_count": 0}},
            "ambiguous",
        ),
        ("_merge_isolation_guard", _isolation, "runtime_trusted", False, "runtime"),
        ("_merge_isolation_guard", _isolation, "runtime_identity", "candidate-worker", "shared"),
        (
            "_merge_isolation_guard",
            _isolation,
            "candidate_can_read_merge_identity",
            True,
            "identity",
        ),
        ("_merge_isolation_guard", _isolation, "candidate_controls_runtime", True, "control"),
        ("_merge_isolation_guard", _isolation, "repository_binding_verified", False, "repository"),
    ],
)
def test_guards_refuse_invalid_or_stale_evidence(
    guard_name: str, evidence_factory: Any, field: str, value: Any, reason: str
) -> None:
    evidence = deepcopy(evidence_factory())
    if field == "revoked_anchors":
        value = [evidence["anchor_fingerprint"]]
    evidence[field] = value
    refusal = getattr(merge_guard, guard_name)(evidence)
    assert refusal is not None
    assert reason in refusal.lower()


@pytest.mark.parametrize(
    ("guard_name", "evidence_factory", "field"),
    [
        ("_merge_trust_guard", _trust, "signature"),
        ("_merge_binding_guard", _binding, "ledger_available"),
        ("_merge_checks_guard", _checks, "checks"),
        ("_merge_review_guard", _review, "reviewer_identity"),
        ("_merge_scope_guard", _scope, "risk_tier"),
        ("_merge_submit_guard", _submit, "submission_ledger"),
        ("_merge_submit_guard", _submit, "server_enforcement_verified"),
        ("_merge_isolation_guard", _isolation, "runtime_trusted"),
    ],
)
def test_guards_refuse_missing_evidence(guard_name: str, evidence_factory: Any, field: str) -> None:
    evidence = deepcopy(evidence_factory())
    del evidence[field]
    assert getattr(merge_guard, guard_name)(evidence) is not None
