"""Coordinator context forwarding: validated results, shared core, upstream units."""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from verdict.context_pack import ContextUnit, estimate_tokens
from verdict.orchestration.contracts import NodeKind, WorkNode
from verdict.security import redact_text

OUTPUT_CAP = 32_768
DIFF_CAP = 8_192
SHARED_CORE_TOKEN_CAP = 1_500


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _digest(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def _unit_id(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:24]


def _cap_bytes(text: str, limit: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    return encoded[:limit].decode("utf-8", errors="ignore")


def results_dir(run_dir: Path) -> Path:
    path = run_dir / "results"
    path.mkdir(parents=True, exist_ok=True)
    return path


def write_validated_results(
    run_dir: Path, node: WorkNode, *, output: str, git_head: str, repo: Path, base: str
) -> None:
    """Persist the redacted VALIDATED artifact and, for implement nodes, the diff."""
    directory = results_dir(run_dir)
    redacted_output = _cap_bytes(redact_text(output), OUTPUT_CAP)
    payload = {
        "output": redacted_output,
        "git_head": git_head,
        "node_id": node.node_id,
        "validated_at": _now_iso(),
        "kind": node.kind.value,
    }
    (directory / f"{node.node_id}.json").write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    if node.kind is NodeKind.IMPLEMENT and node.owned_files:
        diff = _owned_diff(repo, base, git_head, node.owned_files)
        (directory / f"{node.node_id}-diff.patch").write_text(
            _cap_bytes(redact_text(diff), DIFF_CAP), encoding="utf-8"
        )


def _owned_diff(repo: Path, base: str, head: str, owned_files: Sequence[str]) -> str:
    if not base or not head:
        return ""
    try:
        stat = subprocess.run(
            ["git", "-C", str(repo), "diff", "--stat", base, head, "--", *owned_files],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        patch = subprocess.run(
            ["git", "-C", str(repo), "diff", base, head, "--", *owned_files],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    parts = [part for part in ((stat.stdout or "").strip(), (patch.stdout or "").strip()) if part]
    return "\n\n".join(parts)


def load_result(run_dir: Path, node_id: str) -> dict[str, Any] | None:
    path = run_dir / "results" / f"{node_id}.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def load_diff(run_dir: Path, node_id: str) -> str | None:
    path = run_dir / "results" / f"{node_id}-diff.patch"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    return text


def build_shared_core_unit(
    *, run_id: str, goal: str, constraints: str, required_context: Sequence[str]
) -> tuple[ContextUnit | None, tuple[str, ...]]:
    omissions: list[str] = []
    if not goal.strip():
        omissions.append("shared_core:goal_missing")
        return None, tuple(omissions)
    lines = [f"GOAL: {goal.strip()}"]
    if constraints.strip():
        lines.append(f"CONSTRAINTS: {constraints.strip()}")
    else:
        digest = hashlib.sha256(constraints.encode()).hexdigest()
        lines.append(f"CONSTRAINTS_SHA256: {digest}")
        omissions.append("shared_core:constraints_absent")
    decisions = [item for item in required_context if item.strip()]
    if decisions:
        lines.append("DECISIONS: " + ", ".join(decisions))
    content = "\n".join(lines)
    while estimate_tokens(content) > SHARED_CORE_TOKEN_CAP and len(content) > 32:
        content = content[: max(32, int(len(content) * 0.9))]
    unit = ContextUnit(
        unit_id=_unit_id(f"required:shared-core:{run_id}"),
        slot_type="instructions",
        key="required:shared-core",
        content=content,
        source_uri=f"urn:verdict:run:{run_id}:goal",
        source_digest=_digest(content),
        revision=run_id,
        trust="verified",
        authority="coordinator",
        transform_lineage=("forwarding", "shared-core"),
    )
    return unit, tuple(omissions)


def build_upstream_units(
    *, run_dir: Path, run_id: str, node: WorkNode
) -> tuple[tuple[ContextUnit, ...], tuple[str, ...]]:
    units: list[ContextUnit] = []
    omissions: list[str] = []
    for pred_id in node.depends_on:
        payload = load_result(run_dir, pred_id)
        if payload is None:
            omissions.append(f"upstream:{pred_id}:results_absent")
            continue
        kind = str(payload.get("kind") or "")
        if kind == NodeKind.IMPLEMENT.value:
            diff = load_diff(run_dir, pred_id)
            content = diff if diff and diff.strip() else str(payload.get("output") or "")
        else:
            content = str(payload.get("output") or "")
        content = content.strip()
        if not content:
            omissions.append(f"upstream:{pred_id}:empty")
            continue
        units.append(
            ContextUnit(
                unit_id=_unit_id(f"upstream:{pred_id}:{run_id}"),
                slot_type="evidence",
                key=f"upstream:{pred_id}",
                content=content,
                source_uri=f"urn:verdict:run:{run_id}:{pred_id}:validated",
                source_digest=_digest(content),
                revision=str(payload.get("git_head") or "unknown"),
                trust="verified",
                authority="coordinator",
                transform_lineage=("forwarding", "upstream"),
            )
        )
    return tuple(units), tuple(omissions)


def forwarding_sort_key(unit: ContextUnit, order: Mapping[str, int]) -> tuple[int, int]:
    if unit.key.startswith("required:"):
        rank = 0
    elif unit.key.startswith("upstream:"):
        rank = 1
    else:
        rank = 2
    return (rank, order.get(unit.unit_id, 0))
