from __future__ import annotations

import base64
import hashlib
import json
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
        "head_branch": "feature",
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


def test_refuses_shared_login_label_without_operator_proof() -> None:
    evidence = _trust()
    assert merge_guard._merge_trust_guard(evidence) is None

    evidence["shared_login"] = True
    assert "shared login lacks operator proof" in merge_guard._merge_trust_guard(evidence)


def test_refuses_replayed_confirmation() -> None:
    evidence = _trust()
    evidence["used_nonces"] = [evidence["nonce"]]

    assert "confirmation replayed" in merge_guard._merge_trust_guard(evidence)


def test_refuses_tampered_policy_file() -> None:
    evidence = _trust()
    evidence["policy"]["merge_enable"] = False

    assert "policy digest mismatch" in merge_guard._merge_trust_guard(evidence)


@pytest.mark.parametrize("case", ["missing", "revoked", "changed"])
def test_refuses_missing_revoked_or_changed_anchor(case: str) -> None:
    evidence = _trust()
    if case == "missing":
        del evidence["anchor_fingerprint"]
    elif case == "revoked":
        evidence["revoked_anchors"] = [evidence["anchor_fingerprint"]]
    else:
        evidence["pinned_anchor_fingerprint"] = "0" * 64

    assert merge_guard._merge_trust_guard(evidence) is not None


def test_refuses_unreadable_signature_store() -> None:
    evidence = _trust()
    evidence["signature"] = None

    assert "missing or unreadable signature" in merge_guard._merge_trust_guard(evidence)
