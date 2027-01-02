"""Durable intent/outcome gate for externally visible lifecycle effects.

The gate deliberately performs reconciliation through a caller-supplied read-only
function: it never guesses from local marker files whether a request was sent.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any, Literal

from verdict.story_lifecycle.lease import StoryLease

RetrySafety = Literal[
    "content-addressed",
    "state-set",
    "create-only-on-effect-id-name",
    "local-proven-by-death",
    "none",
]

# PR creation is deliberately not retry-safe. Publish is retried only on proof that the
# earlier delivery is gone: its push reuses the branch and pr-create.intent guards the
# create. Branch-push sub-effects can opt into create-only by name.
EFFECT_RETRY_SAFETY: dict[str, RetrySafety] = {
    "design_pr": "none",
    "run_start": "local-proven-by-death",
    "deliver_publish": "local-proven-by-death",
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


class NotPublishedError(Exception):
    """A dispatch that refused before publishing anything; ``result`` is what it answered."""

    def __init__(self, result: Any) -> None:
        super().__init__("not_published")
        self.result = result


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

    def outcome(
        self, effect: Effect, status: str | Enum, result: Mapping[str, Any] | None = None
    ) -> None:
        if not _is_valid_status(status):
            raise ValueError("invalid outcome status")
        if result is not None and not isinstance(result, Mapping):
            raise ValueError("invalid outcome result")
        self.record_outcome(
            effect, {"status": status, "result": dict(result) if result is not None else {}}
        )

    def record_outcome(self, effect: Effect, fields: Mapping[str, Any]) -> None:
        """Append a durable outcome entry carrying the effect's deterministic id."""
        if not isinstance(fields, Mapping):
            raise ValueError("invalid outcome fields")
        safe = {k: v for k, v in fields.items() if k != "effect_id"}
        if "status" in safe and not _is_valid_status(safe["status"]):
            raise ValueError("invalid outcome status")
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
        candidate = _singleton_observation(observed, expected_identity=identity)
        if candidate is None:
            return None
        if _flag_is_blocking(candidate, "truncated") or _flag_is_blocking(candidate, "unreadable"):
            return None
        actual = candidate.get("identity")
        if not isinstance(actual, Mapping) or not _identity_matches(actual, identity):
            return None
        adopted = dict(candidate)
        adopted["identity"] = dict(actual)
        return adopted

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
        # An intent whose dispatch refused before publishing spends no attempt.
        intent_count -= sum(
            1
            for entry in entries
            if entry.kind == "outcome"
            and entry.fields.get("effect_id") == effect_id
            and entry.fields.get("status") == "blocked"
            and (entry.fields.get("result") or {}).get("not_published") is True
        )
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
        try:
            result = dispatch(identity)
        except NotPublishedError as refusal:
            # Not "completed": that is replayed forever.
            self.outcome(effect, "blocked", {"not_published": True, "value": refusal.result})
            return refusal.result
        self.outcome(effect, "completed", {"value": result})
        return result


def _is_valid_status(status: Any) -> bool:
    if isinstance(status, Enum):
        return isinstance(status.value, str) and bool(status.value)
    return isinstance(status, str) and bool(status)


def _flag_is_blocking(record: Mapping[str, Any], key: str) -> bool:
    return key in record and record[key] not in (None, False)


def _identity_matches(actual: Any, expected: Mapping[str, Any]) -> bool:
    if not isinstance(actual, Mapping):
        return False
    for key, value in expected.items():
        if key not in actual:
            return False
        got = actual[key]
        if isinstance(value, bool) or isinstance(got, bool):
            if type(got) is not type(value) or got != value:
                return False
        elif got != value:
            return False
    return True


def _singleton_observation(
    observed: Any, *, expected_identity: Mapping[str, Any]
) -> Mapping[str, Any] | None:
    if observed is None:
        return None
    if isinstance(observed, (list, tuple)):
        if len(observed) != 1:
            return None
        observed = observed[0]
    if not isinstance(observed, Mapping):
        return None
    if _flag_is_blocking(observed, "truncated") or _flag_is_blocking(observed, "unreadable"):
        return None
    if "candidates" in observed:
        candidates = observed.get("candidates")
        if not isinstance(candidates, (list, tuple)) or len(candidates) != 1:
            return None
        candidate = candidates[0]
        if not isinstance(candidate, Mapping) or "candidates" in candidate:
            return None
        outer_identity = observed.get("identity")
        if outer_identity is not None and not _identity_matches(outer_identity, expected_identity):
            return None
        return candidate
    return observed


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
