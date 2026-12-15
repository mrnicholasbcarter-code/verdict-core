from __future__ import annotations

from dataclasses import dataclass
from typing import Any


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
# Eight guard names (registry tuple) - correspond to the A5 guard families
# defined in design.md.  Each entry is a human-readable name; the actual
# guard callables are built in later stories.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Stub guard functions - each returns a refusal string because the real
# guard modules are built in later stories.  An unbuilt guard must refuse.
# ---------------------------------------------------------------------------


def _merge_origin_guard(evidence: dict[str, Any]) -> str:
    return "merge_origin: not built yet"


def _merge_trust_guard(evidence: dict[str, Any]) -> str:
    return "merge_trust: not built yet"


def _merge_binding_guard(evidence: dict[str, Any]) -> str:
    return "merge_binding: not built yet"


def _merge_checks_guard(evidence: dict[str, Any]) -> str:
    return "merge_checks: not built yet"


def _merge_review_guard(evidence: dict[str, Any]) -> str:
    return "merge_review: not built yet"


def _merge_scope_guard(evidence: dict[str, Any]) -> str:
    return "merge_scope: not built yet"


def _merge_submit_guard(evidence: dict[str, Any]) -> str:
    return "merge_submit: not built yet"


def _merge_isolation_guard(evidence: dict[str, Any]) -> str:
    return "merge_isolation: not built yet"


#: Registry tuple of the eight guard functions.  Order matters - evaluate()
# walks this tuple and collects every refusal.
GUARDS: tuple[Any, ...] = (
    _merge_origin_guard,
    _merge_trust_guard,
    _merge_binding_guard,
    _merge_checks_guard,
    _merge_review_guard,
    _merge_scope_guard,
    _merge_submit_guard,
    _merge_isolation_guard,
)


# ---------------------------------------------------------------------------
# Required evidence fields that the guard system recognises.  Extra/unknown
# fields, missing fields, None / empty values are all rejected (fail-closed).
# ---------------------------------------------------------------------------

_REQUIRED_FIELDS: frozenset[str] = frozenset({"head_sha", "base_sha"})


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
    # --- unknown fields (any key not in _REQUIRED_FIELDS) ---
    unknown = set(evidence.keys()) - _REQUIRED_FIELDS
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

    The eight guard functions are taken from the *GUARDS* registry; each
    returns a refusal string because the real guard modules are built in
    later stories.  An unbuilt guard therefore always refuses.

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

    return Decision(allowed=True, refusals=())
