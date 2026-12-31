from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from verdict.orchestration import merge_origin
from verdict.orchestration.contracts import MODEL_FAMILIES


@dataclass(frozen=True)
class Decision:
    """Result of evaluating merge guards.

    :param allowed: whether the merge is allowed.
    :param refusals: human-readable refusal strings; always non-empty when
                     ``allowed`` is ``False``.
    """

    allowed: bool
    refusals: tuple[str, ...]


# ---------------------------------------------------------------------------
# Guard registry: GUARDS below holds the eight A5 guard callables.
# Each guard consumes injected evidence only; no guard submits a merge.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Pure evidence guards. Missing, stale, malformed or mismatched evidence
# returns a refusal reason; complete evidence returns None.
# ---------------------------------------------------------------------------


def _missing(evidence: dict[str, Any], fields: tuple[str, ...], guard: str) -> str | None:
    for field in fields:
        if field not in evidence or evidence[field] is None:
            return f"{guard}: missing or unreadable {field}"
    return None


def _valid_sha(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 40
        and all(character in "0123456789abcdef" for character in value)
    )


_UNKNOWN_WORDS = frozenset({"", "?", "-", "unknown", "none", "null", "n/a", "na", "unresolved"})


def _known(value: Any) -> str:
    """The name in one spelling, or ``""`` when it names nobody: unknown is never independent."""
    name = value.strip().casefold() if isinstance(value, str) else ""
    return "" if name in _UNKNOWN_WORDS or name.startswith("unknown") else name


_IDENTITY = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*(?:\[bot\])?")


def _identity(value: Any) -> str:
    """A well-formed login, or ``""``: a malformed spelling is not a different person."""
    if not isinstance(value, str) or not value.isascii():
        return ""
    name = _known(value)
    return name if len(name) <= 39 and _IDENTITY.fullmatch(name) else ""


def _family(value: Any) -> str:
    """A canonical model family, or ``""``: an unrecognised name is not independence."""
    name = _known(value)
    return name if name in MODEL_FAMILIES else ""


def _canonical_json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


_TRUST_FIELDS = (
    "account_id",
    "pinned_account_id",
    "shared_login",
    "operator_proof_valid",
    "pinned_public_key",
    "anchor_fingerprint",
    "pinned_anchor_fingerprint",
    "revoked_anchors",
    "signature",
    "policy",
    "policy_sha256",
    "nonce",
    "used_nonces",
    "binding",
    "live_binding",
    "signed_payload",
)


def _merge_trust_guard(evidence: dict[str, Any]) -> str | None:
    guard = "merge_trust"
    if refusal := _missing(evidence, _TRUST_FIELDS, guard):
        return refusal
    if evidence["account_id"] != evidence["pinned_account_id"]:
        return f"{guard}: account does not match pinned trust"
    # Only a login known to be separate needs no operator proof: "unknown" is not separate.
    if evidence["shared_login"] is not False and evidence["operator_proof_valid"] is not True:
        return f"{guard}: shared login lacks operator proof"
    key_text, anchor = evidence["pinned_public_key"], evidence["anchor_fingerprint"]
    if not isinstance(key_text, str) or not key_text or not isinstance(anchor, str) or not anchor:
        return f"{guard}: missing trust anchor"
    try:
        expected_anchor = hashlib.sha256(
            _canonical_json({"account_id": evidence["pinned_account_id"], "public_key": key_text})
        ).hexdigest()
    except (TypeError, ValueError):
        return f"{guard}: trust anchor evidence unreadable"
    if anchor != evidence["pinned_anchor_fingerprint"] or anchor != expected_anchor:
        return f"{guard}: trust anchor changed"
    revoked = evidence["revoked_anchors"]
    if not isinstance(revoked, (list, tuple, set, frozenset)):
        return f"{guard}: revoked-anchor evidence unreadable"
    if anchor in revoked:
        return f"{guard}: trust anchor revoked"
    used_nonces = evidence["used_nonces"]
    if not isinstance(used_nonces, (list, tuple, set, frozenset)):
        return f"{guard}: nonce history unreadable"
    nonce = evidence["nonce"]
    if not isinstance(nonce, str) or not nonce:
        return f"{guard}: confirmation nonce missing"
    if nonce in used_nonces:
        return f"{guard}: confirmation replayed"
    policy = evidence["policy"]
    if not isinstance(policy, dict):
        return f"{guard}: policy evidence unreadable"
    policy_digest = evidence["policy_sha256"]
    try:
        actual_policy_digest = hashlib.sha256(_canonical_json(policy)).hexdigest()
    except (TypeError, ValueError):
        return f"{guard}: policy evidence unreadable"
    if not isinstance(policy_digest, str) or actual_policy_digest != policy_digest:
        return f"{guard}: policy digest mismatch"
    binding = evidence["binding"]
    binding_fields = (
        "repo",
        "pr",
        "run",
        "revision",
        "head_repository",
        "head_branch",
        "target_repository",
        "target_branch",
        "head_sha",
        "base_sha",
    )
    if not isinstance(binding, dict) or any(key not in binding for key in binding_fields):
        return f"{guard}: signed binding incomplete"
    if binding != evidence["live_binding"]:
        return f"{guard}: signed binding does not match live PR"
    if not _valid_sha(binding["head_sha"]) or not _valid_sha(binding["base_sha"]):
        return f"{guard}: signed head or base is malformed"
    payload = {
        "account_id": evidence["account_id"],
        "nonce": nonce,
        "policy_sha256": policy_digest,
        "binding": binding,
    }
    if evidence["signed_payload"] != payload:
        return f"{guard}: signed binding mismatch"
    try:
        signed_bytes = _canonical_json(payload)
        public_key = Ed25519PublicKey.from_public_bytes(base64.b64decode(key_text, validate=True))
        public_key.verify(base64.b64decode(evidence["signature"], validate=True), signed_bytes)
    except (InvalidSignature, ValueError, TypeError):
        return f"{guard}: signature invalid"
    return None


_BINDING_FIELDS = (
    "ledger_available",
    "event_history_complete",
    "repository",
    "ledger_repository",
    "pr",
    "ledger_pr",
    "run_id",
    "ledger_run_id",
    "revision",
    "ledger_revision",
    "head_sha",
    "bound_head_sha",
    "base_sha",
    "bound_base_sha",
)


def _merge_binding_guard(evidence: dict[str, Any]) -> str | None:
    guard = "merge_binding"
    if refusal := _missing(evidence, _BINDING_FIELDS, guard):
        return refusal
    if evidence["ledger_available"] is not True:
        return f"{guard}: trusted ledger unavailable"
    if evidence["event_history_complete"] is not True:
        return f"{guard}: event history incomplete"
    for field in ("repository", "pr", "run_id", "revision"):
        if evidence[field] != evidence[f"ledger_{field}"]:
            return f"{guard}: {field} binding mismatch"
    for live_field, bound_field in (("head_sha", "bound_head_sha"), ("base_sha", "bound_base_sha")):
        live, bound = evidence[live_field], evidence[bound_field]
        if not _valid_sha(live) or not _valid_sha(bound):
            return f"{guard}: malformed {live_field}"
        if live != bound:
            return f"{guard}: {live_field} changed"
    return None


_CHECKS_FIELDS = (
    "head_sha",
    "expected_head_sha",
    "base_sha",
    "expected_base_sha",
    "ruleset_readable",
    "required_checks",
    "checks",
)


def _merge_checks_guard(evidence: dict[str, Any]) -> str | None:
    guard = "merge_checks"
    if refusal := _missing(evidence, _CHECKS_FIELDS, guard):
        return refusal
    head, expected_head = evidence["head_sha"], evidence["expected_head_sha"]
    base, expected_base = evidence["base_sha"], evidence["expected_base_sha"]
    if not _valid_sha(head) or not _valid_sha(expected_head) or head != expected_head:
        return f"{guard}: head missing, malformed, or moved"
    if not _valid_sha(base) or not _valid_sha(expected_base) or base != expected_base:
        return f"{guard}: base missing, malformed, or moved"
    if evidence["ruleset_readable"] is not True:
        return f"{guard}: ruleset required checks unread"
    required_checks = evidence["required_checks"]
    checks = evidence["checks"]
    if not isinstance(required_checks, list) or not required_checks:
        return f"{guard}: effective required checks missing"
    if not isinstance(checks, list):
        return f"{guard}: check evidence unread"
    required_by_key: dict[tuple[str, str], None] = {}
    for item in required_checks:
        if not isinstance(item, dict):
            return f"{guard}: malformed required check"
        name, source = item.get("name"), item.get("source")
        if not isinstance(name, str) or not name or not isinstance(source, str) or not source:
            return f"{guard}: required check source missing"
        key = (name, source)
        if key in required_by_key:
            return f"{guard}: duplicate required check"
        required_by_key[key] = None
    check_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for item in checks:
        if not isinstance(item, dict):
            return f"{guard}: malformed check evidence"
        name, source = item.get("name"), item.get("source")
        if not isinstance(name, str) or not isinstance(source, str):
            return f"{guard}: check identity unread"
        key = (name, source)
        if key in check_by_key:
            return f"{guard}: duplicate check evidence"
        check_by_key[key] = item
    missing_checks = required_by_key.keys() - check_by_key.keys()
    if missing_checks:
        return f"{guard}: missing required check {sorted(missing_checks)[0][0]}"
    if check_by_key.keys() - required_by_key.keys():
        return f"{guard}: check set contains non-required checks"
    for (name, _), item in check_by_key.items():
        if item.get("head_sha") != head:
            return f"{guard}: check {name} is not on exact head"
        if item.get("status") != "completed":
            return f"{guard}: check {name} is not complete"
        if item.get("conclusion") != "success":  # ADR-052 A1.5: a skipped check is not green
            return f"{guard}: check {name} is not green"
    return None


_REVIEW_FIELDS = (
    "head_sha",
    "reviewed_head_sha",
    "status",
    "author_identities",
    "reviewer_identity",
    "author_families",
    "reviewer_family",
    "full_diff_covered",
    "impact_covered",
)


def _merge_review_guard(evidence: dict[str, Any]) -> str | None:
    guard = "merge_review"
    if refusal := _missing(evidence, _REVIEW_FIELDS, guard):
        return refusal
    if (
        not _valid_sha(evidence["head_sha"])
        or evidence["reviewed_head_sha"] != evidence["head_sha"]
    ):
        return f"{guard}: review is not for exact head"
    if evidence["status"] != "PASS":
        return f"{guard}: review did not PASS"
    authors, reviewer = evidence["author_identities"], _identity(evidence["reviewer_identity"])
    if not isinstance(authors, (list, tuple, set)) or not authors or not reviewer:
        return f"{guard}: reviewer or authorship unknown"
    identities = {_identity(author) for author in authors}
    if "" in identities or len(identities) != len(authors):
        return f"{guard}: authorship unknown"
    if reviewer in identities:
        return f"{guard}: reviewer is not independent of author"
    author_families = evidence["author_families"]
    reviewer_family = _family(evidence["reviewer_family"])
    if isinstance(author_families, dict):
        if (
            len(author_families) != len(identities)
            or {_identity(a) for a in author_families} != identities
        ):
            return f"{guard}: author family unknown"
        author_families = author_families.values()
    elif (
        len(identities) != 1
        or not isinstance(author_families, (list, tuple, set))
        or not author_families
    ):
        # A flat list cannot identify which families cover multiple authors.
        return f"{guard}: author family unknown"
    if not all(_family(family) for family in author_families):
        return f"{guard}: author family unknown"
    if not reviewer_family:
        return f"{guard}: reviewer family unknown"
    if reviewer_family in {_family(family) for family in author_families}:
        return f"{guard}: reviewer family is not independent"
    if evidence["full_diff_covered"] is not True:
        return f"{guard}: full diff coverage incomplete"
    if evidence["impact_covered"] is not True:
        return f"{guard}: impact coverage incomplete"
    return None


_SCOPE_FIELDS = (
    "risk_tier",
    "approved_risk_tier",
    "raised_risk",
    "changed_paths",
    "allowed_paths",
    "train_membership",
    "train_membership_known",
    "ready_story_count",
)


def _merge_scope_guard(evidence: dict[str, Any]) -> str | None:
    guard = "merge_scope"
    if refusal := _missing(evidence, _SCOPE_FIELDS, guard):
        return refusal
    tier = evidence["risk_tier"]
    if (
        not isinstance(tier, str)
        or tier not in {"low", "medium"}
        or tier != evidence["approved_risk_tier"]
    ):
        return f"{guard}: risk tier is high, unknown, or unapproved"
    if evidence["raised_risk"] is not False:
        return f"{guard}: risk tier raised without reapproval"
    changed, allowed = evidence["changed_paths"], evidence["allowed_paths"]
    if not isinstance(changed, (list, tuple, set)) or not changed:
        return f"{guard}: changed paths missing or unread"
    if not isinstance(allowed, (list, tuple, set, frozenset)):
        return f"{guard}: allowed path policy unread"
    if any(not isinstance(path, str) or path not in allowed for path in changed):
        return f"{guard}: unrelated or disallowed edit"
    if evidence["train_membership_known"] is not True:
        return f"{guard}: train membership unknown"
    if evidence["train_membership"] != "standalone":
        return f"{guard}: train membership is not standalone"
    if type(evidence["ready_story_count"]) is not int or evidence["ready_story_count"] != 1:
        return f"{guard}: second ready story is present"
    return None


_SUBMIT_FIELDS = (
    "repository",
    "pr",
    "head_sha",
    "submission_ledger",
    "server_enforcement_verified",
)


def _merge_submit_guard(evidence: dict[str, Any]) -> str | None:
    guard = "merge_submit"
    if refusal := _missing(evidence, _SUBMIT_FIELDS, guard):
        return refusal
    repository, pr, head = evidence["repository"], evidence["pr"], evidence["head_sha"]
    if not isinstance(repository, str) or not repository or type(pr) is not int or pr <= 0:
        return f"{guard}: malformed submission key"
    if not _valid_sha(head):
        return f"{guard}: malformed submission head"
    if evidence["server_enforcement_verified"] is not True:
        return f"{guard}: server-side enforcement not demonstrated"
    ledger = evidence["submission_ledger"]
    if not isinstance(ledger, dict):
        return f"{guard}: submission ledger unread"
    key = (repository, pr, head)
    for other in ledger:
        if not (
            isinstance(other, tuple)
            and len(other) == 3
            and isinstance(other[0], str)
            and type(other[1]) is int
            and _valid_sha(other[2])
        ):
            return f"{guard}: submission ledger key unread"
        same_pr = (other[0].casefold(), other[1]) == (repository.casefold(), pr)
        if same_pr and other != key:
            return f"{guard}: pull request already submitted at another head"
    if key not in ledger:
        return f"{guard}: submission ledger claim missing"
    entry = ledger[key]
    if not isinstance(entry, dict):
        return f"{guard}: submission ledger entry ambiguous"
    if entry.get("state") != "claimed":
        return f"{guard}: submission already attempted or ambiguous"
    if type(entry.get("submission_count")) is not int or entry["submission_count"] != 0:
        return f"{guard}: submission already attempted"
    return None


_ISOLATION_FIELDS = (
    "runtime_trusted",
    "runtime_identity",
    "candidate_identity",
    "candidate_can_read_merge_identity",
    "candidate_controls_runtime",
    "repository_binding_verified",
)


def _merge_isolation_guard(evidence: dict[str, Any]) -> str | None:
    guard = "merge_isolation"
    if refusal := _missing(evidence, _ISOLATION_FIELDS, guard):
        return refusal
    if evidence["runtime_trusted"] is not True:
        return f"{guard}: runtime is not trusted"
    runtime = _identity(evidence["runtime_identity"])
    candidate = _identity(evidence["candidate_identity"])
    if not runtime or not candidate:
        return f"{guard}: runtime or candidate identity unknown"
    if runtime == candidate:
        return f"{guard}: runtime identity shared with candidate"
    if evidence["candidate_can_read_merge_identity"] is not False:
        return f"{guard}: candidate can access merge identity"
    if evidence["candidate_controls_runtime"] is not False:
        return f"{guard}: candidate controls trusted runtime"
    if evidence["repository_binding_verified"] is not True:
        return f"{guard}: repository binding unverified"
    return None


#: Registry tuple of the eight guard functions.  Order matters - evaluate()
# walks this tuple and collects every refusal.
GUARDS: tuple[Any, ...] = (
    merge_origin.guard,
    _merge_trust_guard,
    _merge_binding_guard,
    _merge_checks_guard,
    _merge_review_guard,
    _merge_scope_guard,
    _merge_submit_guard,
    _merge_isolation_guard,
)


# ---------------------------------------------------------------------------
# The composer requires both SHAs. Each guard validates its own evidence.
# ---------------------------------------------------------------------------

_REQUIRED_FIELDS: frozenset[str] = frozenset({"head_sha", "base_sha"})
_KNOWN_FIELDS: frozenset[str] = _REQUIRED_FIELDS.union(
    {"repo_root", "bound_repository"},
    _TRUST_FIELDS,
    _BINDING_FIELDS,
    _CHECKS_FIELDS,
    _REVIEW_FIELDS,
    _SCOPE_FIELDS,
    _SUBMIT_FIELDS,
    _ISOLATION_FIELDS,
)
#: What the operator signed, and the evidence field every other guard reads for it.
_SIGNED_FIELDS = {
    "repo": "repository",
    "target_repository": "repository",
    "head_repository": "repository",
    "pr": "pr",
    "run": "run_id",
    "revision": "revision",
    "head_sha": "head_sha",
    "base_sha": "base_sha",
}
_TARGET_BRANCH = "main"
_DELIVERY_BRANCH = re.compile(r"verdict/issue-[1-9][0-9]*(?:-[a-z0-9-]+)?")


# ---------------------------------------------------------------------------
# Helper: read the enable switch from operator policy.  Defaults to OFF.
# ---------------------------------------------------------------------------


def _is_enable_switch_on(policy: dict[str, Any] | None) -> bool:
    """Return ``True`` when the merge-enable switch is on in *policy*.

    The policy dict is supplied by the caller (e.g. operator configuration).
    When *policy* is ``None`` or does not contain ``merge_enable`` the switch
    is considered OFF and the function returns ``False``.
    """
    if policy is None:
        return False
    return policy.get("merge_enable", False) is True


# ---------------------------------------------------------------------------
# Helper: validate evidence.  Returns a refusal string if the evidence is
# unknown, missing, malformed or unreadable; returns ``None`` when the evidence
# passes validation.
# ---------------------------------------------------------------------------


def _validate_evidence(evidence: dict[str, Any]) -> str | None:
    """Validate *evidence* and return a refusal string or ``None``.

    Fail-closed: any field that is unknown, missing, malformed, or
    unreadable causes a refusal.
    """
    unknown = set(evidence) - _KNOWN_FIELDS
    if unknown:
        extra = sorted(unknown)[0]
        return f"merge_guard: unknown evidence field: {extra}"

    # --- missing required fields ---
    missing = _REQUIRED_FIELDS - set(evidence.keys())
    if missing:
        missing_field = sorted(missing)[0]
        return f"merge_guard: missing required evidence field: {missing_field}"

    # --- malformed / unreadable values (None or empty string) ---
    for field in _REQUIRED_FIELDS:
        value = evidence[field]
        if value is None or value == "":
            return f"merge_guard: unreadable evidence field: {field}"

    return None


def _consistency_refusal(evidence: dict[str, Any], policy: dict[str, Any] | None) -> str | None:
    """Refuse guards that were each satisfied by evidence about different merges.

    Every guard checks only its own fields, so a signature for one pull request could
    otherwise stand beside the checks and review of another.
    """
    guard = "merge_guard"
    signed_policy = evidence.get("policy")
    if signed_policy != policy or not _is_enable_switch_on(signed_policy):
        return f"{guard}: signed policy is not the policy in force"
    binding = evidence.get("binding")
    if not isinstance(binding, dict):
        return f"{guard}: signed binding missing"
    for signed, field in _SIGNED_FIELDS.items():
        value = evidence.get(field)
        if value in (None, "") or type(value) is bool:
            return f"{guard}: {field} unread"
        if type(binding.get(signed)) is not type(value):
            return f"{guard}: signed {signed} unread"
        if binding[signed] != value:
            return f"{guard}: signed {signed} is not the {field} under evaluation"
    if evidence.get("bound_repository") != evidence["repository"]:
        return f"{guard}: bound repository is not the repository under evaluation"
    if not _known(evidence["run_id"]):
        return f"{guard}: run_id unread"
    if type(evidence["revision"]) is not int or evidence["revision"] < 0:
        return f"{guard}: revision is not a revision number"
    head_branch = binding.get("head_branch")
    if not isinstance(head_branch, str) or not _DELIVERY_BRANCH.fullmatch(head_branch):
        return f"{guard}: head branch is not a Verdict delivery branch"
    if binding.get("target_branch") != _TARGET_BRANCH:
        return f"{guard}: target branch is not {_TARGET_BRANCH}"
    return None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def evaluate(evidence: dict[str, Any], policy: dict[str, Any] | None = None) -> Decision:
    """Evaluate all eight A5 guards against *evidence* and *policy*.

    The enable switch is read from *policy*; it defaults to ``OFF``.  When the
    switch is off ``evaluate()`` must refuse even when every piece of evidence
    is valid.

    Any unknown, missing, malformed or unreadable evidence field causes the
    evaluation to fail closed (refuse).

    Each guard in *GUARDS* returns a refusal string or None. Missing, stale or mismatched evidence refuses.

    :param evidence: recorded evidence about a merge-candidate run.
    :param policy: operator policy dict (may contain ``merge_enable``).
    :returns: a :class:`Decision` named tuple.
    """
    # 1.  Enable-switch check - defaults to OFF
    if not _is_enable_switch_on(policy):
        return Decision(allowed=False, refusals=("merge_guard: switch off",))

    # 2.  Evidence validation - fail closed
    validation_refusal = _validate_evidence(evidence)
    if validation_refusal is not None:
        return Decision(allowed=False, refusals=(validation_refusal,))

    # 3.  Run all eight guards; collect refusals
    all_refusals: tuple[str, ...] = ()
    for guard in GUARDS:
        try:
            refusal = guard(evidence)
        except Exception as exc:  # a guard that cannot answer refuses; it never allows
            refusal = f"{getattr(guard, '__name__', 'guard')}: raised {type(exc).__name__}"
        if refusal is not None:
            all_refusals += (refusal,)

    if all_refusals or not GUARDS:
        return Decision(
            allowed=False, refusals=all_refusals or ("merge_guard: no guards registered",)
        )

    # 4.  Every guard passed on its own; now require that they judged the same merge
    inconsistent = _consistency_refusal(evidence, policy)
    if inconsistent is not None:
        return Decision(allowed=False, refusals=(inconsistent,))

    return Decision(allowed=True, refusals=())
