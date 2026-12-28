"""Model-free research base capture and source revision projection."""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from verdict.story_lifecycle.lease import StoryLease
from verdict.story_lifecycle.ledger import StageLedger

Runner = Callable[..., Any]


def record_design_approval(lease: StoryLease, evidence: Mapping[str, Any]) -> None:
    declared = evidence.get("risk_tier")
    risk = declared if declared in {"low", "medium", "high"} else "risk_undeclared"
    fingerprint = evidence.get("tasks_fingerprint") or []
    lease.append(
        "design_approved",
        {
            "design_digest": evidence.get("design_digest") or "",
            "spec_revision_digest": evidence.get("spec_revision_digest") or "",
            "tasks_fingerprint": [
                list(item) if isinstance(item, tuple) else item for item in fingerprint
            ],
            "risk": risk,
            "merge_sha": evidence.get("merge_sha") or "",
        },
    )


class ResearchBasis:
    def __init__(
        self,
        ledger: StageLedger,
        *,
        runner: Runner = subprocess.run,
        lease: StoryLease | None = None,
    ) -> None:
        self.ledger = ledger
        self.runner = runner
        self.lease = lease

    def record(self, repository: Path, *, fence: int) -> str:
        """Reuse recorded bases before rejecting late first-time capture."""
        entries = self.ledger.fold()
        for entry in entries:
            if entry.kind == "research_basis":
                return str(entry.fields["base_revision"])
        if any(
            entry.fields.get("to") == "SPECIFY" for entry in entries if entry.kind == "transition"
        ):
            raise ValueError("research_basis_too_late")
        revision = self._read_head(repository)
        self._append("research_basis", {"base_revision": revision}, fence=fence)
        return revision

    def pin_execution_base(self, repository: Path, *, approved: bool, fence: int) -> str:
        if not approved:
            raise ValueError("design_not_approved")
        entries = self.ledger.fold()
        if not any(
            entry.kind in {"design_approved", "approval_observed"}
            or (
                entry.kind == "transition"
                and entry.fields.get("event") == "design_approved"
                and entry.fields.get("to") == "PLAN"
            )
            for entry in entries
        ):
            raise ValueError("design_not_approved")
        if any(
            entry.fields.get("to") == "EXECUTE" for entry in entries if entry.kind == "transition"
        ):
            raise ValueError("execution_base_too_late")
        for entry in entries:
            if entry.kind == "execution_base":
                return str(entry.fields["base_revision"])
        revision = self._read_head(repository)
        self._append("execution_base", {"base_revision": revision}, fence=fence)
        return revision

    def pack_node(
        self,
        node: Any,
        evidence: Mapping[str, Any],
        *,
        execution_base: str,
        context: Any = None,
        existing: Any = None,
        create: Callable[..., Any],
        reuse: Callable[..., Any],
        deltas: tuple[Any, ...] = (),
    ) -> Any:
        """Create or reuse a node pack from its observed source evidence only."""
        revisions = source_revisions(evidence)
        if existing is None:
            if context is None:
                raise ValueError("research_context_required")
            return create(node, context, repo_revision=execution_base, source_revisions=revisions)
        return reuse(
            node, existing, repo_revision=execution_base, source_revisions=revisions, deltas=deltas
        )

    def record_context_consumption(
        self,
        pack: Any,
        *,
        expected_digest: str | None,
        consumer_role: str,
        run_id: str,
        story_id: str,
        fence: int,
    ) -> dict[str, Any]:
        """Validate a pack and append its consumption receipt to the story ledger."""
        receipt = pack.verify_for_consumption(expected_digest, consumer_role=consumer_role)
        if not isinstance(run_id, str) or not run_id.strip():
            raise ValueError("context_run_id_required")
        if not isinstance(story_id, str) or not story_id.strip():
            raise ValueError("context_story_id_required")
        fields = {**receipt, "run_id": run_id, "story_id": story_id, "produced_at": pack.created_at}
        self._append("context_consumed", fields, fence=fence)
        return fields

    def _read_head(self, repository: Path) -> str:
        try:
            result = self.runner(
                ["git", "-C", str(repository), "rev-parse", "HEAD"],
                capture_output=True,
                check=True,
                text=True,
                timeout=10,
            )
            if result.returncode != 0 or not isinstance(result.stdout, str):
                raise ValueError("invalid git result")
            revision = result.stdout.strip()
            if len(revision) not in (40, 64) or any(
                ch not in "0123456789abcdefABCDEF" for ch in revision
            ):
                raise ValueError("invalid git revision")
        except (AttributeError, OSError, ValueError, subprocess.SubprocessError) as exc:
            raise ValueError("research_basis_unreadable") from exc
        return revision

    def _append(self, kind: str, fields: dict[str, Any], *, fence: int) -> None:
        if self.lease is None:
            self.ledger.append(kind, fields, fence=fence)
        else:
            self.lease.append(kind, fields)


def source_revisions(evidence: Mapping[str, Any]) -> dict[str, str]:
    sources = evidence.get("sources", ())
    if not isinstance(sources, Sequence) or isinstance(sources, (str, bytes)):
        return {}
    result: dict[str, str] = {}
    for item in sources:
        if not isinstance(item, Mapping):
            continue
        path, revision = item.get("path"), item.get("revision")
        if (
            isinstance(path, str)
            and path.strip()
            and isinstance(revision, str)
            and revision.strip()
        ):
            result[path] = revision
    return result
