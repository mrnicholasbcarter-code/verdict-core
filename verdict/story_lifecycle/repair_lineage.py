"""Walk the repair loop's append-only head lineage. Author and subject never prove provenance."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from verdict.orchestration.ci_repair_store import RECORD_FILE, load_ci_repair_record


def walk_repair_lineage(run_dir: Path, *, delivery_head: str, target_head: str) -> str | None:
    """Return a lineage digest when every link from delivery_head to target_head is observed."""
    delivery = delivery_head.lower()
    target = target_head.lower()
    if len(delivery) != 40 or len(target) != 40:
        return None
    if delivery == target:
        return "delivery"
    path = Path(run_dir) / RECORD_FILE
    if not path.is_file():
        return None
    try:
        record = load_ci_repair_record(run_dir)
    except Exception:
        return None
    links = record.get("records")
    if not isinstance(links, list) or not links:
        return None
    current = delivery
    digest_parts: list[str] = []
    intended: dict[tuple[str, str], str] = {}
    for item in links:
        if not isinstance(item, Mapping):
            return None
        head = str(item.get("head") or "").lower()
        parent = str(item.get("parent") or "").lower()
        origin = str(item.get("origin") or "")
        state = str(item.get("state") or "")
        tree_digest = str(item.get("tree_digest") or "")
        if origin == "pipeline_autofix":
            return None
        if state == "intended":
            if len(head) != 40 or (parent and len(parent) != 40):
                return None
            intended[(parent, head)] = tree_digest
            continue
        if state != "observed":
            continue
        if not digest_parts and head == delivery and not parent:
            digest_parts.append(head)
            current = head
            if current == target:
                return "sha256:" + current
            continue
        if parent != current or len(head) != 40:
            return None
        if (parent, head) not in intended or intended[(parent, head)] != tree_digest:
            return None
        if not digest_parts:
            digest_parts.append(delivery)
        digest_parts.append(head)
        current = head
        if current == target:
            return "sha256:" + ":".join(digest_parts)
    return None


def lookalike_without_intent(run_dir: Path, *, delivery_head: str, target_head: str) -> bool:
    """True when target_head is not an observed lineage successor of delivery_head."""
    return (
        walk_repair_lineage(run_dir, delivery_head=delivery_head, target_head=target_head) is None
    )
