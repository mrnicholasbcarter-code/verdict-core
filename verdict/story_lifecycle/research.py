"""Model-free research base capture and source revision projection."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from verdict.context_pack import ContextPack, ContextPackCompiler, ContextPlan
from verdict.providers.collect import collect_provider_units
from verdict.providers.sha import resolve_source_sha
from verdict.story_lifecycle.lease import StoryLease
from verdict.story_lifecycle.ledger import StageLedger

Runner = Callable[..., Any]

_HEX40_RE = re.compile(r"[0-9a-fA-F]{40}")
_HEX64_RE = re.compile(r"[0-9a-fA-F]{64}")
_RISK_TIERS = frozenset({"low", "medium", "high"})


def _optional_hex_field(evidence: Mapping[str, Any], key: str, pattern: re.Pattern[str]) -> str:
    """Absent or unparseable optional evidence records unproven; malformed types stay invalid."""
    value = evidence.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"design_approval_evidence_invalid:{key}")
    return value if pattern.fullmatch(value) else ""


def _declared_risk(evidence: Mapping[str, Any]) -> str:
    """Absent or unparseable risk records ``risk_undeclared`` and never authorizes."""
    declared = evidence.get("risk_tier")
    recorded = evidence.get("risk")
    if declared is not None and recorded is not None and declared != recorded:
        raise ValueError("design_approval_evidence_invalid:risk")
    value = declared if declared is not None else recorded
    if isinstance(value, str) and value in _RISK_TIERS:
        return value
    return "risk_undeclared"


def _optional_fingerprint(evidence: Mapping[str, Any]) -> list[list[Any]]:
    """Preserve an absent or empty fingerprint; malformed entries stay invalid."""
    value = evidence.get("tasks_fingerprint")
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise ValueError("design_approval_evidence_invalid:tasks_fingerprint")
    items: list[list[Any]] = []
    for item in value:
        if not isinstance(item, (list, tuple)) or len(item) != 3:
            raise ValueError("design_approval_evidence_invalid:tasks_fingerprint")
        number, flag, digest = item
        if not isinstance(number, str) or not isinstance(flag, bool) or not isinstance(digest, str):
            raise ValueError("design_approval_evidence_invalid:tasks_fingerprint")
        items.append([number, flag, digest])
    return items


def record_design_approval(lease: StoryLease, evidence: Mapping[str, Any]) -> None:
    """Record design approval; absent or unparseable optional evidence stays unproven."""
    if not isinstance(evidence, Mapping):
        raise ValueError("design_approval_evidence_invalid:evidence")
    design_digest = _optional_hex_field(evidence, "design_digest", _HEX64_RE)
    spec_revision_digest = _optional_hex_field(evidence, "spec_revision_digest", _HEX64_RE)
    merge_sha = _optional_hex_field(evidence, "merge_sha", _HEX40_RE)
    risk = _declared_risk(evidence)
    fingerprint = _optional_fingerprint(evidence)
    lease.append(
        "design_approved",
        {
            "design_digest": design_digest,
            "spec_revision_digest": spec_revision_digest,
            "tasks_fingerprint": fingerprint,
            "risk": risk,
            "merge_sha": merge_sha,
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

    def node_pack(
        self,
        node: Any,
        *,
        repo: Path,
        token_budget: int = 2048,
        run_dir: Path | None = None,
        query: str | None = None,
        source_sha: str | None = None,
        timeout_seconds: float = 1.5,
    ) -> ContextPack:
        """Compile a provenance-bound node pack from the provider stack."""
        objective = query or str(getattr(node, "objective", "") or "context")
        owned = tuple(getattr(node, "owned_files", ()) or ())
        required = tuple(getattr(node, "required_context", ()) or ())
        depends = tuple(getattr(node, "depends_on", ()) or ())
        node_id = str(getattr(node, "node_id", "") or "node")
        sha = source_sha or resolve_source_sha(repo)
        units, _omissions, _observed = collect_provider_units(
            repo=repo,
            query=objective,
            token_budget=token_budget,
            source_sha=sha,
            timeout_seconds=timeout_seconds,
            node_id=node_id,
            owned_files=owned,
            required_context=required,
            run_dir=run_dir,
            depends_on=depends,
        )
        plan = ContextPlan(
            plan_id=f"node-pack:{node_id}",
            candidate_id="research-basis",
            token_budget=token_budget if token_budget >= 1 else 1,
        )
        if token_budget < 1:
            units = ()
        return ContextPackCompiler().compile_units(units, plan)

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
