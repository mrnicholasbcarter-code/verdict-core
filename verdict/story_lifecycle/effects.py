"""Durable intent/outcome gate for externally visible lifecycle effects.

The gate deliberately performs reconciliation through a caller-supplied read-only
function: it never guesses from local marker files whether a request was sent.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from verdict.story_lifecycle.lease import StoryLease

RetrySafety = Literal[
    "content-addressed",
    "state-set",
    "create-only-on-effect-id-name",
    "local-proven-by-death",
    "none",
]

# PR creation and publish (which may create a PR) are deliberately not
# retry-safe. Branch-push sub-effects can opt into create-only by name.
EFFECT_RETRY_SAFETY: dict[str, RetrySafety] = {
    "design_pr": "none",
    "run_start": "local-proven-by-death",
    "deliver_publish": "none",
    "ready_mark": "state-set",
    "repair_push": "content-addressed",
}


@dataclass(frozen=True, slots=True)
class Effect:
    stage: str
    kind: str
    target: str
    ordinal: int
    identity: dict[str, Any]
    retry_safety: RetrySafety = "none"

    def __post_init__(self) -> None:
        if not self.stage or not self.kind or not self.target or self.ordinal < 0:
            raise ValueError("invalid effect identity")
        if self.retry_safety not in {
            "content-addressed",
            "state-set",
            "create-only-on-effect-id-name",
            "local-proven-by-death",
            "none",
        }:
            raise ValueError("invalid retry-safety declaration")


class EffectGate:
    """Append intent before dispatch and reconcile without performing writes."""

    def __init__(self, lease: StoryLease, repository: str, issue: int) -> None:
        self.lease = lease
        self.repository = repository
        self.issue = issue

    def effect_id(self, effect: Effect) -> str:
        material = json.dumps(
            [
                self.lease.ledger.directory.name,
                effect.stage,
                effect.kind,
                effect.target,
                effect.ordinal,
            ],
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode()
        return hashlib.sha256(material).hexdigest()

    def intent(self, effect: Effect) -> dict[str, Any]:
        effect_id = self.effect_id(effect)
        identity = {
            "repository": self.repository,
            "issue": self.issue,
            "target": effect.target,
            **effect.identity,
            "effect_id": effect_id,
        }
        self.lease.append(
            "intent",
            {
                "effect_id": effect_id,
                "stage": effect.stage,
                "effect_kind": effect.kind,
                "identity": identity,
                "retry_safety": effect.retry_safety,
            },
        )
        return identity

    def outcome(self, effect: Effect, status: str, result: dict[str, Any] | None = None) -> None:
        self.record_outcome(effect, {"status": status, "result": result or {}})

    def record_outcome(self, effect: Effect, fields: dict[str, Any]) -> None:
        """Append a durable outcome entry carrying the effect's deterministic id."""
        safe = {k: v for k, v in fields.items() if k != "effect_id"}
        self.lease.append("outcome", {"effect_id": self.effect_id(effect), **safe})

    def not_dispatched(
        self, effect: Effect, *, previous_writer_dead: bool, revoke_verified: bool
    ) -> None:
        """Record a terminal, durable proof that this attempt never reached a sender."""
        if not previous_writer_dead or not revoke_verified:
            raise ValueError("not_dispatched requires dead-writer and revocation proof")
        self.outcome(
            effect,
            "not_dispatched",
            {"terminal": True, "previous_writer_dead": True, "revoke_verified": True},
        )

    def reconcile(
        self, effect: Effect, read_only: Callable[[dict[str, Any]], dict[str, Any] | None]
    ) -> dict[str, Any] | None:
        """Return an exact observed match; ``None`` means absent or indeterminate.

        The reader must return ``{"identity": ..., "state": ...}``. A state is
        intentionally preserved as-is so callers can adopt closed/merged PRs.
        """
        identity = {
            "repository": self.repository,
            "issue": self.issue,
            "target": effect.target,
            **effect.identity,
            "effect_id": self.effect_id(effect),
        }
        observed = read_only(identity)
        if observed is None:
            return None
        if isinstance(observed, list):
            if len(observed) != 1 or not isinstance(observed[0], dict):
                return None
            observed = observed[0]
        if not isinstance(observed, dict):
            return None
        if observed.get("truncated") is True or observed.get("unreadable") is True:
            return None
        if "candidates" in observed:
            candidates = observed.get("candidates")
            if (
                not isinstance(candidates, list)
                or len(candidates) != 1
                or not isinstance(candidates[0], Mapping)
            ):
                return None
        actual = observed.get("identity")
        if not isinstance(actual, dict) or any(
            actual.get(key) != value for key, value in identity.items()
        ):
            return None
        return observed

    def run(
        self,
        effect: Effect,
        dispatch: Callable[[dict[str, Any]], Any],
        read_only: Callable[[dict[str, Any]], dict[str, Any] | None],
        *,
        retry_proof: bool = False,
    ) -> Any:
        """Dispatch a new intent once; reconcile interrupted intents before retries.

        ``retry_proof`` is reserved for a verified terminal not_dispatched outcome
        after the old writer has been proved dead and its generation revoked.
        Callers must never infer this proof from a missing marker.
        """
        effect_id = self.effect_id(effect)
        entries = self.lease.ledger.fold()
        completed = any(
            entry.kind == "outcome"
            and entry.fields.get("effect_id") == effect_id
            and entry.fields.get("status") in {"completed", "adopted"}
            for entry in entries
        )
        proven_not_dispatched = any(
            entry.kind == "outcome"
            and entry.fields.get("effect_id") == effect_id
            and entry.fields.get("status") == "not_dispatched"
            and entry.fields.get("result")
            == {"terminal": True, "previous_writer_dead": True, "revoke_verified": True}
            for entry in entries
        )
        identity = {
            "repository": self.repository,
            "issue": self.issue,
            "target": effect.target,
            **effect.identity,
            "effect_id": effect_id,
        }
        if completed:
            done = next(
                (
                    entry
                    for entry in reversed(entries)
                    if entry.kind == "outcome"
                    and entry.fields.get("effect_id") == effect_id
                    and entry.fields.get("status") in {"completed", "adopted"}
                ),
                None,
            )
            payload = done.fields.get("result", {}) if done is not None else {}
            if done is not None and done.fields.get("status") == "adopted":
                return payload if isinstance(payload, dict) else None
            return payload.get("value") if isinstance(payload, dict) else None
        intent_count = sum(
            1
            for entry in entries
            if entry.kind == "intent" and entry.fields.get("effect_id") == effect_id
        )
        identity = {
            "repository": self.repository,
            "issue": self.issue,
            "target": effect.target,
            **effect.identity,
            "effect_id": effect_id,
        }
        if intent_count == 0:
            self.lease.append(
                "intent",
                {
                    "effect_id": effect_id,
                    "stage": effect.stage,
                    "effect_kind": effect.kind,
                    "identity": identity,
                    "retry_safety": effect.retry_safety,
                },
            )
        else:
            try:
                observed = self.reconcile(effect, read_only)
            except Exception:
                self.outcome(effect, "blocked", {"reason": "effect_unconfirmed"})
                return None
            if observed is not None:
                self.outcome(
                    effect,
                    "adopted",
                    observed if isinstance(observed, dict) else {"value": observed},
                )
                return observed
            allowed = (
                proven_not_dispatched
                or (
                    effect.retry_safety
                    in {"content-addressed", "state-set", "create-only-on-effect-id-name"}
                )
                or (effect.retry_safety == "local-proven-by-death" and retry_proof)
            )
            if effect.retry_safety == "none":
                allowed = proven_not_dispatched
            if not allowed or intent_count >= 2:
                self.outcome(effect, "blocked", {"reason": "effect_unconfirmed"})
                return None
            # Permitted retry: fresh fenced intent under the same effect_id.
            self.lease.append(
                "intent",
                {
                    "effect_id": effect_id,
                    "stage": effect.stage,
                    "effect_kind": effect.kind,
                    "identity": identity,
                    "retry_safety": effect.retry_safety,
                },
            )
        result = dispatch(identity)
        self.outcome(effect, "completed", {"value": result})
        return result


def run_gated_effect(
    lease: Any,
    *,
    repository: str,
    issue: int,
    effect: Effect,
    dispatch: Callable[[dict[str, Any]], Any],
    read_only: Callable[[dict[str, Any]], dict[str, Any] | None],
    retry_proof: bool = False,
) -> Any:
    """Append intent, dispatch once, and reconcile interrupted attempts."""
    return EffectGate(lease, repository, issue).run(
        effect, dispatch, read_only, retry_proof=retry_proof
    )
