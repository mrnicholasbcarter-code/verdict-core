"""Model-free research base capture and source revision projection."""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from verdict.story_lifecycle.lease import StoryLease
from verdict.story_lifecycle.ledger import StageLedger

Runner = Callable[..., Any]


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
        if any(
            entry.fields.get("to") == "SPECIFY"
            for entry in self.ledger.fold()
            if entry.kind == "transition"
        ):
            raise ValueError("research_basis_too_late")
        try:
            result = self.runner(
                ["git", "-C", str(repository), "rev-parse", "HEAD"],
                capture_output=True,
                check=True,
                text=True,
                timeout=10,
            )
            revision = str(result.stdout).strip()
            if not revision or any(ch not in "0123456789abcdefABCDEF" for ch in revision):
                raise ValueError("invalid git revision")
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise ValueError("research_basis_unreadable") from exc
        existing = self.ledger.fold()
        for entry in existing:
            if entry.kind == "research_basis":
                if entry.fields != {"base_revision": revision}:
                    raise ValueError("research_basis_changed")
                return revision
        self._append("research_basis", {"base_revision": revision}, fence=fence)
        return revision

    def pin_execution_base(self, repository: Path, *, approved: bool, fence: int) -> str:
        if not approved:
            raise ValueError("design_not_approved")
        entries = self.ledger.fold()
        if not any(entry.kind in {"design_approved", "approval_observed"} for entry in entries):
            raise ValueError("design_not_approved")
        if any(
            entry.fields.get("to") == "EXECUTE" for entry in entries if entry.kind == "transition"
        ):
            raise ValueError("execution_base_too_late")
        for entry in entries:
            if entry.kind == "execution_base":
                return str(entry.fields["base_revision"])
        try:
            result = self.runner(
                ["git", "-C", str(repository), "rev-parse", "HEAD"],
                capture_output=True,
                check=True,
                text=True,
                timeout=10,
            )
            revision = str(result.stdout).strip()
            if not revision or any(ch not in "0123456789abcdefABCDEF" for ch in revision):
                raise ValueError("invalid git revision")
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise ValueError("research_basis_unreadable") from exc
        self._append("execution_base", {"base_revision": revision}, fence=fence)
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
