"""Write-once lifecycle bindings and read-only binding ports."""

from __future__ import annotations

import json
import os
import re
import secrets
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol, cast

from verdict.closeout.ledger import _canonical, _digest
from verdict.story_lifecycle.effects import Effect, EffectGate
from verdict.story_lifecycle.lease import StoryLease
from verdict.story_lifecycle.ledger import LedgerCorruptError, StageLedger


class BindingError(ValueError):
    """Binding data is invalid or unsafe."""


class BindingExistsError(BindingError):
    """The immutable binding has already been published."""


class BindingConflictError(BindingError):
    """The binding failed identity or digest verification."""


class MergeDeniedError(ValueError):
    """Merge authority is disabled for this lifecycle."""


class IntakePort(Protocol):
    def verify_intake(self, repository: str, issue: int) -> Mapping[str, Any]: ...
    def recheck_eligibility(
        self, expected: object, authorize: Callable[[], Any]
    ) -> Mapping[str, Any]: ...


class IntakeGate:
    """Lifecycle adapter around the shared intake API; never reads intake files."""

    _superseded = frozenset(
        {"newer_acceptance", "intake_in_progress", "intake_not_accepted", "intake_malformed"}
    )

    def __init__(self, intake: IntakePort) -> None:
        self._intake = intake

    def accept(self, repository: str, issue: int) -> dict[str, Any]:
        result = dict(self._intake.verify_intake(repository, issue))
        if result.get("status") != "accepted":
            raise ValueError(str(result.get("status") or "intake_malformed"))
        if not all(k in result for k in ("seq", "decision_sha256", "content_digest")):
            raise ValueError("intake_malformed")
        return result

    def recheck(self, expected: Mapping[str, Any], authorize: Callable[[], Any]) -> Any:
        ran = False
        result_value: Any = None

        def checked_authorize() -> Any:
            nonlocal ran, result_value
            ran = True
            result_value = authorize()
            return result_value

        result = self._intake.recheck_eligibility(expected, checked_authorize)
        status = str(result.get("status", "intake_malformed"))
        detail = str(result.get("detail") or status)
        if status in self._superseded:
            raise ValueError(f"intake_superseded: {detail}")
        if status != "accepted":
            raise ValueError(detail)
        if not ran:
            raise ValueError("intake_not_authorized")
        return result_value


class BindingStore:
    """Atomically publish and verify one immutable binding."""

    def __init__(
        self,
        home: Path,
        repository: str,
        issue_number: int,
        content_digest: str,
        *,
        fault: Callable[[str, Path], None] | None = None,
    ) -> None:
        if (
            not _REPO.fullmatch(repository)
            or issue_number < 1
            or not _SHA.fullmatch(content_digest)
        ):
            raise BindingError("binding_identity_invalid")
        self.home = Path(home)
        self.repository = repository
        self.issue_number = issue_number
        self.content_digest = content_digest
        self.directory = self.home / "bindings" / str(issue_number) / content_digest
        self.path = self.directory / "binding.json"
        self.fault = fault or (lambda _stage, _path: None)

    def publish(self, fields: Mapping[str, Any]) -> dict[str, Any]:
        if self.path.exists():
            self.read()  # corrupt published data is a conflict, never replaced
            raise BindingExistsError("binding already published")
        body = dict(fields)
        if any(
            body.get(k) != v
            for k, v in (
                ("repository", self.repository),
                ("issue_number", self.issue_number),
                ("content_digest", self.content_digest),
            )
        ):
            raise BindingConflictError("binding identity mismatch")
        if not body.get("story_id") or body.get("story_id") != body.get("run_id"):
            raise BindingConflictError("binding run mismatch")
        supplied = body.pop("self_digest", None)
        digest = _digest(body)
        if supplied is not None and supplied != digest:
            raise BindingConflictError("binding self_digest mismatch")
        body["self_digest"] = digest
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._private_dirs()
        self.fault("after_directory", self.directory)
        temp = (
            self.directory / f".tmp-{body.get('writer', {}).get('fence', 0)}-{secrets.token_hex(8)}"
        )
        fd = os.open(
            temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600
        )
        try:
            os.fchmod(fd, 0o600)
            data = (_canonical(body) + "\n").encode()
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view) :]
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            self.fault("after_temp", temp)
            try:
                os.link(temp, self.path, follow_symlinks=False)
            except FileExistsError as exc:
                raise BindingExistsError("binding already published") from exc
            _fsync_dir(self.directory)
            self.fault("after_link", self.path)
            if self.read() != body:
                raise BindingConflictError("binding read-back mismatch")
            return body
        finally:
            try:
                temp.unlink()
                _fsync_dir(self.directory)
            except FileNotFoundError:
                pass

    def read(self) -> dict[str, Any] | None:
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise BindingConflictError("binding unreadable") from exc
        try:
            body = json.loads(raw, object_pairs_hook=_unique)
            if not isinstance(body, dict):
                raise ValueError("not an object")
            digest = body.get("self_digest")
            unsigned = {k: v for k, v in body.items() if k != "self_digest"}
            if not isinstance(digest, str) or digest != _digest(unsigned):
                raise ValueError("digest mismatch")
            if (
                body.get("repository") != self.repository
                or body.get("issue_number") != self.issue_number
                or body.get("content_digest") != self.content_digest
            ):
                raise ValueError("identity mismatch")
            if body.get("run_id") != body.get("story_id"):
                raise ValueError("run mismatch")
            return body
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            raise BindingConflictError(f"binding invalid: {exc}") from exc

    def publish_or_read(self, fields: Mapping[str, Any]) -> dict[str, Any]:
        try:
            return self.publish(fields)
        except BindingExistsError:
            value = self.read()
            if value is None:
                raise BindingConflictError("binding disappeared") from None
            return value

    def sweep_temporary(self) -> None:
        if not self.directory.is_dir():
            return
        for path in self.directory.iterdir():
            if path.name.startswith(".tmp-") and path.is_file() and not path.is_symlink():
                path.unlink()
        _fsync_dir(self.directory)

    def _private_dirs(self) -> None:
        path = self.directory
        while path != self.home.parent:
            if path.is_symlink() or not path.is_dir():
                raise BindingError("binding_path_unsafe")
            path.chmod(0o700)
            path = path.parent


class ReadRunBindingPort:
    """Read a sealed run binding; a caller can supply only the run id."""

    def __init__(self, repository: str, repository_home: Path) -> None:
        self.repository = repository
        self.home = Path(repository_home)

    def read_run_binding(self, run_id: str) -> dict[str, Any] | None:
        if not isinstance(run_id, str) or not _STORY.fullmatch(run_id):
            return None
        root = self.home / "bindings"
        if not root.is_dir():
            return None
        for path in root.glob("*/*/binding.json"):
            try:
                raw = json.loads(path.read_bytes())
                if not isinstance(raw, dict) or raw.get("run_id") != run_id:
                    continue
                if raw.get("repository") != self.repository:
                    return None
                store = BindingStore(
                    self.home,
                    str(raw["repository"]),
                    int(raw["issue_number"]),
                    str(raw["content_digest"]),
                )
                binding = store.read()
                entries = StageLedger(self.home, run_id).fold()
                if binding is None or not any(entry.kind == "story_bound" for entry in entries):
                    return None
                seal = next((e for e in reversed(entries) if e.kind == "run_sealed"), None)
                if seal is None or not all(
                    isinstance(seal.fields.get(k), str) and seal.fields[k]
                    for k in ("integration_commit", "receipt_digest", "events_digest")
                ):
                    return None
                return binding
            except (OSError, ValueError, TypeError, KeyError, LedgerCorruptError):
                return None
        return None


def seal_run(
    ledger: StageLedger,
    status: str,
    integration_commit: str,
    receipt_digest: str,
    events_digest: str,
    *,
    fence: int,
) -> Any:
    entries = ledger.fold()
    if status != "COMPLETE" or not any(
        e.kind == "run_completed" and e.fields.get("status") == "COMPLETE" for e in entries
    ):
        raise ValueError("run_not_complete")
    return ledger.append(
        "run_sealed",
        {
            "integration_commit": integration_commit,
            "receipt_digest": receipt_digest,
            "events_digest": events_digest,
        },
        fence=fence,
    )


class MergeAuthority:
    """Merge port intentionally denies all authority; #1436 owns merge."""

    def __init__(self, bindings: ReadRunBindingPort) -> None:
        self.bindings = bindings

    def authorize(self, run_id: str, delivery: Mapping[str, Any]) -> None:
        if (
            delivery.get("binding") == "manual_unbound"
            or self.bindings.read_run_binding(run_id) is None
        ):
            raise MergeDeniedError("run_binding_missing")
        raise MergeDeniedError("merge_authority_disabled")


def bind_first_run(
    intake: IntakeGate,
    store: BindingStore,
    ledger: StageLedger,
    *,
    repository: str,
    issue: int,
    fence: int,
    start_run: Callable[[str], Any],
    lease: StoryLease | None = None,
    reconcile_run: Callable[[], Mapping[str, Any] | None] | None = None,
    budget_ceilings: Mapping[str, int] | None = None,
    wall_seconds: float = 86400.0,
    draft_limits: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Recheck and bind an issue before recording or dispatching run start."""
    accepted = intake.accept(repository, issue)
    digest = str(accepted["content_digest"])
    story_id = f"story-{issue}-{digest[:12]}"
    current = store.read()
    if current is not None:
        if current.get("story_id") != story_id or current.get("content_digest") != digest:
            raise BindingConflictError("binding run mismatch")
        expected = {
            "seq": current["intake_seq"],
            "decision_sha256": current["intake_decision_sha256"],
        }
        intake.recheck(
            expected,
            lambda: _ensure_story_bound(
                ledger,
                current,
                fence=fence,
                lease=lease,
                budget_ceilings=budget_ceilings,
                wall_seconds=wall_seconds,
                draft_limits=draft_limits,
            ),
        )
        intake.recheck(
            expected,
            lambda: _ensure_run_started(
                ledger,
                story_id,
                fence=fence,
                start_run=start_run,
                lease=lease,
                reconcile_run=reconcile_run,
                repository=repository,
                issue=issue,
            ),
        )
        return current
    body = {
        "schema_version": "1.0",
        "story_id": story_id,
        "run_id": story_id,
        "repository": repository,
        "issue_number": issue,
        "content_digest": digest,
        "intake_seq": accepted["seq"],
        "intake_decision_sha256": accepted["decision_sha256"],
        "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "writer": {"owner": f"pid:{os.getpid()}", "fence": fence},
    }

    def publish() -> dict[str, Any]:
        if lease is None:
            return store.publish_or_read(body)
        return cast(dict[str, Any], lease.perform_effect(lambda: store.publish_or_read(body)))

    bound = intake.recheck(accepted, publish)
    if not isinstance(bound, dict):
        raise BindingConflictError("binding result invalid")
    if bound.get("run_id") != story_id:
        raise BindingConflictError("binding run mismatch")
    entries = ledger.fold()
    if not any(entry.kind == "story_bound" for entry in entries):
        _append(
            ledger,
            "story_bound",
            _story_bound_fields(bound, budget_ceilings, wall_seconds, draft_limits),
            fence=fence,
            lease=lease,
        )
    intake.recheck(
        accepted,
        lambda: _ensure_run_started(
            ledger,
            story_id,
            fence=fence,
            start_run=start_run,
            lease=lease,
            reconcile_run=reconcile_run,
            repository=repository,
            issue=issue,
        ),
    )
    return dict(bound)


def _story_bound_fields(
    binding: Mapping[str, Any],
    ceilings: Mapping[str, int] | None,
    wall_seconds: float,
    draft_limits: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    # Local absolute import avoids the budget -> binding IntakeGate import cycle.
    from verdict.story_lifecycle.budget import DEFAULT_BUDGET_CEILINGS, budget_fields

    raw_created = binding.get("created_at")
    if not isinstance(raw_created, str) or not raw_created:
        raise BindingConflictError("story_bound_timestamp_invalid")
    try:
        started_at = datetime.fromisoformat(raw_created.replace("Z", "+00:00")).timestamp()
    except ValueError as exc:
        raise BindingConflictError("story_bound_timestamp_invalid") from exc
    policy = budget_fields(
        dict(DEFAULT_BUDGET_CEILINGS if ceilings is None else ceilings),
        story_started_at=started_at,
        wall_seconds=wall_seconds,
    )
    if draft_limits is not None:
        policy["draft"] = dict(draft_limits)
    return {"self_digest": str(binding["self_digest"]), **policy}


def _ensure_story_bound(
    ledger: StageLedger,
    binding: Mapping[str, Any],
    *,
    fence: int,
    lease: StoryLease | None,
    budget_ceilings: Mapping[str, int] | None = None,
    wall_seconds: float = 86400.0,
    draft_limits: Mapping[str, Any] | None = None,
) -> None:
    entries = ledger.fold()
    bound_entries = [entry for entry in entries if entry.kind == "story_bound"]
    if bound_entries:
        if not any(
            entry.fields.get("self_digest") == binding.get("self_digest") for entry in bound_entries
        ):
            raise BindingConflictError("story binding ledger mismatch")
        return
    _append(
        ledger,
        "story_bound",
        _story_bound_fields(binding, budget_ceilings, wall_seconds, draft_limits),
        fence=fence,
        lease=lease,
    )


class _DirectLease:
    """Minimal lease interface when caller holds lock but passes no StoryLease."""

    def __init__(self, ledger: StageLedger, fence: int) -> None:
        self.ledger = ledger
        self.fence = fence

    def append(self, kind: str, fields: dict[str, Any]) -> Any:
        return self.ledger.append(kind, fields, fence=self.fence)

    def perform_effect(self, effect: Callable[[], Any]) -> Any:
        return effect()


def _ensure_run_started(
    ledger: StageLedger,
    story_id: str,
    *,
    fence: int,
    start_run: Callable[[str], Any],
    lease: StoryLease | None,
    reconcile_run: Callable[[], Mapping[str, Any] | None] | None = None,
    repository: str = "",
    issue: int = 0,
) -> None:
    """Start run reservation once through EffectGate, adopting proven reservations."""
    entries = ledger.fold()
    intents = [
        entry
        for entry in entries
        if entry.kind == "intent" and entry.fields.get("effect_kind") == "run_start"
    ]
    outcomes = {entry.fields.get("effect_id") for entry in entries if entry.kind == "outcome"}
    active_lease = lease if lease is not None else cast("StoryLease", _DirectLease(ledger, fence))
    gate = EffectGate(active_lease, repository, issue)
    effect = Effect(
        stage="INTAKE",
        kind="run_start",
        target=story_id,
        ordinal=0,
        identity={"story_id": story_id, "target": story_id},
        retry_safety="local-proven-by-death",
    )
    pending = [e for e in intents if e.fields.get("effect_id") not in outcomes]
    if pending:
        # Crash between intent and outcome: adopt only a reservation proven
        # read-only on disk; otherwise fail closed without calling start_run.
        data: Mapping[str, Any] | None = None
        if reconcile_run is not None:
            try:
                candidate = reconcile_run()
                if isinstance(candidate, Mapping):
                    data = candidate
            except Exception:
                data = None
        observed = (
            gate.reconcile(
                effect,
                lambda expected: {"identity": expected, **dict(data)} if data is not None else None,
            )
            if data is not None
            else None
        )
        if observed is None or data is None or data.get("status") != "reserved":
            raise ValueError("effect_unconfirmed")
        fields = {"status": "reserved", "reason": str(data.get("reason") or "adopted_reserved_run")}
        if pending[0].fields.get("effect_id") == gate.effect_id(effect):
            gate.record_outcome(effect, fields)
        else:
            _append(
                ledger,
                "outcome",
                {"effect_id": str(pending[0].fields["effect_id"]), **fields},
                fence=fence,
                lease=lease,
            )
        return
    if intents:
        return
    gate.intent(effect)
    result = active_lease.perform_effect(lambda: start_run(story_id))
    outcome = getattr(result, "outcome", None)
    fields = {}
    if outcome == "RESERVED":
        fields["status"] = "reserved"
        fields["reason"] = str(getattr(result, "reason", None) or "run_directory_reserved")
    elif outcome is None or outcome == "COMPLETE":
        fields["status"] = "succeeded"
    else:
        fields.update(
            {
                "status": "failed",
                "result": str(outcome),
                "reason": str(getattr(result, "reason", "run_failed")),
            }
        )
    gate.record_outcome(effect, fields)


def _append(
    ledger: StageLedger, kind: str, fields: dict[str, Any], *, fence: int, lease: StoryLease | None
) -> None:
    if lease is None:
        ledger.append(kind, fields, fence=fence)
    else:
        lease.append(kind, fields)


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate binding key")
        result[key] = value
    return result


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_STORY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SHA = re.compile(r"^[0-9a-f]{64}$")
