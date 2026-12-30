"""Run-scoped cited global pack and deterministic per-node slicing (PK1).

One pack is stored per run, bound to the repository SHA and source revisions.
Each node's context is the shared core plus items whose scope tags match the
node. Selection makes no model call. Stale sources are refreshed or dropped.
A later verified result may withdraw a contradicted item for remaining nodes.
Misses are attributed as slicing misses or research misses.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from verdict.context_pack import (
    ContextPackCompiler,
    ContextPlan,
    ContextUnit,
    estimate_tokens,
    sanitize_injection_patterns,
)
from verdict.orchestration.contracts import WorkGraph, WorkNode
from verdict.orchestration.worker_context import WorkerContext, _symbols, build_worker_context
from verdict.orchestration.worker_isolation import context_artifact_path
from verdict.security import redact_text

SCHEMA_VERSION = 1
GLOBAL_PACK_NAME = "global-pack.json"
_ADR = re.compile(r"\bADR-\d+\b", re.IGNORECASE)
_DECISION = re.compile(r"\bD\d+\b")
_FACT = re.compile(r"`([^`]{2,80})`|\b([A-Za-z_][A-Za-z0-9_./-]{3,80})\b")
_WITHDRAW = re.compile(r"WITHDRAW_PACK_ITEM:([A-Za-z0-9_.:-]+)")
_CORE_KEY = "required:shared-core"
_MAX_ITEM_BYTES = 8_192
_CORE_TOKEN_CAP = 1_500


class GlobalPackError(ValueError):
    """Malformed, unbound or stale global-pack artifact."""


def _digest(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _require_text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise GlobalPackError(f"{name} is required")
    return value.strip()


def _require_str_tuple(value: Any, name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise GlobalPackError(f"{name} must be a list of strings")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise GlobalPackError(f"{name} contains an empty value")
        out.append(item.strip())
    return tuple(out)


def _norm_path(path: str) -> str:
    normalized = path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


@dataclass(frozen=True)
class ScopeTags:
    """Where an item applies. Empty tag sets never match a node by accident."""

    owned_files: tuple[str, ...] = ()
    symbols: tuple[str, ...] = ()
    topics: tuple[str, ...] = ()
    adr_ids: tuple[str, ...] = ()
    decision_ids: tuple[str, ...] = ()
    shared_core: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "owned_files": list(self.owned_files),
            "symbols": list(self.symbols),
            "topics": list(self.topics),
            "adr_ids": list(self.adr_ids),
            "decision_ids": list(self.decision_ids),
            "shared_core": self.shared_core,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ScopeTags:
        if not isinstance(data, Mapping):
            raise GlobalPackError("scope tags must be an object")
        shared = data.get("shared_core", False)
        if not isinstance(shared, bool):
            raise GlobalPackError("shared_core must be a boolean")
        return cls(
            owned_files=tuple(
                _norm_path(p) for p in _require_str_tuple(data.get("owned_files"), "owned_files")
            ),
            symbols=_require_str_tuple(data.get("symbols"), "symbols"),
            topics=_require_str_tuple(data.get("topics"), "topics"),
            adr_ids=_require_str_tuple(data.get("adr_ids"), "adr_ids"),
            decision_ids=_require_str_tuple(data.get("decision_ids"), "decision_ids"),
            shared_core=shared,
        )


@dataclass(frozen=True)
class PackItem:
    """One cited fact in the global pack."""

    item_id: str
    content: str
    source: str
    source_revision: str
    claim: str
    scope: ScopeTags
    withdrawn: bool = False
    withdrawn_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "content": self.content,
            "source": self.source,
            "source_revision": self.source_revision,
            "claim": self.claim,
            "scope": self.scope.to_dict(),
            "withdrawn": self.withdrawn,
            "withdrawn_reason": self.withdrawn_reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PackItem:
        if not isinstance(data, Mapping):
            raise GlobalPackError("pack item must be an object")
        withdrawn = data.get("withdrawn", False)
        if not isinstance(withdrawn, bool):
            raise GlobalPackError("withdrawn must be a boolean")
        reason = data.get("withdrawn_reason", "")
        if not isinstance(reason, str):
            raise GlobalPackError("withdrawn_reason must be a string")
        item = cls(
            item_id=_require_text(data.get("item_id"), "item_id"),
            content=_require_text(data.get("content"), "content"),
            source=_require_text(data.get("source"), "source"),
            source_revision=_require_text(data.get("source_revision"), "source_revision"),
            claim=_require_text(data.get("claim"), "claim"),
            scope=ScopeTags.from_dict(data.get("scope") or {}),
            withdrawn=withdrawn,
            withdrawn_reason=reason,
        )
        expected = item_identity(
            item.content, item.source, item.scope, item.claim, item.source_revision
        )
        if item.item_id != expected:
            raise GlobalPackError("tampered pack item identity")
        return item


@dataclass(frozen=True)
class GlobalPack:
    """Cited items stored once per run."""

    pack_id: str
    repo_revision: str
    source_revisions: dict[str, str]
    items: tuple[PackItem, ...]
    goal: str
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "pack_id": self.pack_id,
            "repo_revision": self.repo_revision,
            "source_revisions": dict(self.source_revisions),
            "goal": self.goal,
            "items": [item.to_dict() for item in self.items],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> GlobalPack:
        if not isinstance(data, Mapping):
            raise GlobalPackError("global pack must be an object")
        if data.get("schema_version") != SCHEMA_VERSION:
            raise GlobalPackError("unsupported global pack schema")
        revisions = data.get("source_revisions")
        if not isinstance(revisions, Mapping) or not revisions:
            raise GlobalPackError("source revisions are required")
        cleaned: dict[str, str] = {}
        for key, value in revisions.items():
            cleaned[_require_text(key, "source path")] = _require_text(value, "source revision")
        raw_items = data.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            raise GlobalPackError("global pack items are required")
        pack = cls(
            pack_id=_require_text(data.get("pack_id"), "pack_id"),
            repo_revision=_require_text(data.get("repo_revision"), "repo_revision"),
            source_revisions=cleaned,
            items=tuple(PackItem.from_dict(item) for item in raw_items),
            goal=_require_text(data.get("goal"), "goal"),
        )
        expected = pack_identity(pack.repo_revision, pack.source_revisions, pack.items, pack.goal)
        if pack.pack_id != expected:
            raise GlobalPackError("tampered global pack binding digest")
        return pack


@dataclass(frozen=True)
class NodeSlice:
    """Deterministic per-node cut of a global pack."""

    node_id: str
    pack_id: str
    item_ids: tuple[str, ...]
    items: tuple[PackItem, ...]
    omitted_item_ids: tuple[str, ...]
    context: WorkerContext


@dataclass(frozen=True)
class MissAttribution:
    """Counts of facts missing from a node's slice."""

    slicing_miss: int
    research_miss: int
    slicing_facts: tuple[str, ...]
    research_facts: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "slicing_miss": self.slicing_miss,
            "research_miss": self.research_miss,
            "slicing_facts": list(self.slicing_facts),
            "research_facts": list(self.research_facts),
        }


def item_identity(
    content: str, source: str, scope: ScopeTags, claim: str, source_revision: str
) -> str:
    return _digest([content, source, scope.to_dict(), claim, source_revision])


def pack_identity(
    repo_revision: str, source_revisions: Mapping[str, str], items: Sequence[PackItem], goal: str
) -> str:
    return _digest(
        [
            repo_revision,
            dict(source_revisions),
            [
                {
                    "item_id": item.item_id,
                    "claim": item.claim,
                    "source_revision": item.source_revision,
                    "withdrawn": item.withdrawn,
                    "withdrawn_reason": item.withdrawn_reason,
                }
                for item in items
            ],
            goal,
        ]
    )


def observe_repo_revision(repo: Path) -> str:
    """Return HEAD SHA. Fail closed when the worktree cannot be bound."""
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GlobalPackError("Cannot observe repo revision") from exc
    sha = result.stdout.strip()
    if not sha:
        raise GlobalPackError("Observed repo revision required")
    return sha


def _file_revision(repo: Path, rel: str) -> str | None:
    path = (repo / rel).resolve()
    try:
        path.relative_to(repo.resolve())
    except ValueError:
        return None
    if not path.is_file():
        return None
    digest = hashlib.sha256()
    try:
        if path.stat().st_size > 262_144:
            return None
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(65_536), b""):
                digest.update(chunk)
    except OSError:
        return None
    return "sha256:" + digest.hexdigest()


def _source_rel(source: str) -> str | None:
    rel = source[5:] if source.startswith("file:") else source
    if "://" in rel or rel.startswith("urn:"):
        return None
    return _norm_path(rel)


def _read_source_bytes(repo: Path, source: str) -> bytes | None:
    rel = _source_rel(source)
    if rel is None:
        return None
    path = (repo / rel).resolve()
    try:
        path.relative_to(repo.resolve())
    except ValueError:
        return None
    if not path.is_file():
        return None
    try:
        if path.stat().st_size > 262_144:
            return None
        return path.read_bytes()
    except OSError:
        return None


def _claim_of(content: str) -> str:
    text = " ".join(content.strip().split())
    if not text:
        raise GlobalPackError("item content is required")
    return text[:240]


def _topics_from(text: str) -> tuple[str, ...]:
    words = re.findall(r"[A-Za-z][A-Za-z0-9_-]{3,}", text.lower())
    stop = {
        "that",
        "this",
        "with",
        "from",
        "into",
        "node",
        "file",
        "test",
        "update",
        "keep",
        "change",
        "changing",
        "should",
        "must",
        "when",
        "then",
        "only",
        "each",
        "every",
        "their",
        "have",
        "been",
        "will",
        "make",
        "made",
    }
    return tuple(dict.fromkeys(w for w in words if w not in stop))[:8]


def _scope_for_unit(unit: ContextUnit, node: WorkNode, symbols: tuple[str, ...]) -> ScopeTags:
    source = unit.source_uri
    owned = tuple(_norm_path(p) for p in node.owned_files)
    required = tuple(_norm_path(p) for p in node.required_context)
    files = []
    for candidate in (*owned, *required):
        if candidate and candidate in source.replace("\\", "/"):
            files.append(candidate)
    if not files and owned:
        files.extend(owned)
    blob = f"{unit.content} {unit.key} {source} {node.objective}"
    return ScopeTags(
        owned_files=tuple(dict.fromkeys(files)),
        symbols=tuple(dict.fromkeys(symbols)),
        topics=_topics_from(blob),
        adr_ids=tuple(dict.fromkeys(m.upper() for m in _ADR.findall(blob))),
        decision_ids=tuple(dict.fromkeys(_DECISION.findall(blob))),
        shared_core=unit.key.startswith("required:"),
    )


def _item_from_unit(
    unit: ContextUnit,
    node: WorkNode,
    symbols: tuple[str, ...],
    source_revisions: dict[str, str],
    repo: Path,
) -> PackItem:
    content = sanitize_injection_patterns(redact_text(unit.content)).strip()
    if not content:
        raise GlobalPackError("cited item content is empty")
    source = _require_text(unit.source_uri, "source")
    revision = source_revisions.get(source) or unit.revision
    if not isinstance(revision, str) or not revision.strip() or revision == "unknown":
        observed = _file_revision(repo, source)
        revision = observed or unit.source_digest
    revision = _require_text(revision, "source_revision")
    source_revisions[source] = revision
    scope = _scope_for_unit(unit, node, symbols)
    content = content[:_MAX_ITEM_BYTES]
    return PackItem(
        item_id=item_identity(content, source, scope, _claim_of(content), revision),
        content=content,
        source=source,
        source_revision=revision,
        claim=_claim_of(content),
        scope=scope,
    )


def _shared_core_item(goal: str, graph: WorkGraph) -> PackItem:
    ids: list[str] = []
    for node in graph.nodes:
        ids.extend(node.required_context)
        ids.extend(_ADR.findall(node.objective))
        ids.extend(_DECISION.findall(node.objective))
    body = f"GOAL: {goal.strip()}\nREQUIRED_CONTEXT: {', '.join(dict.fromkeys(ids)) or 'none'}"
    if estimate_tokens(body) > _CORE_TOKEN_CAP:
        body = body[: _CORE_TOKEN_CAP * 4]
    content = sanitize_injection_patterns(redact_text(body)).strip()
    source = "urn:verdict:run:goal"
    scope = ScopeTags(
        shared_core=True, topics=_topics_from(goal), adr_ids=tuple(_ADR.findall(goal))
    )
    revision = _digest(content)
    return PackItem(
        item_id=item_identity(content, source, scope, _claim_of(content), revision),
        content=content,
        source=source,
        source_revision=revision,
        claim=_claim_of(content),
        scope=scope,
    )


def build_global_pack(
    graph: WorkGraph, *, repo: Path, repo_revision: str | None = None, goal: str | None = None
) -> GlobalPack:
    """Build one cited pack for the run from today's retrieval."""
    revision = repo_revision or observe_repo_revision(repo)
    revision = _require_text(revision, "repo_revision")
    run_goal = _require_text(goal if goal is not None else graph.goal, "goal")
    source_revisions: dict[str, str] = {}
    items: list[PackItem] = [_shared_core_item(run_goal, graph)]
    source_revisions[items[0].source] = items[0].source_revision
    seen = {items[0].item_id}
    for node in graph.nodes:
        symbols = _symbols(node, repo)
        context = build_worker_context(node, repo=repo)
        units = context.pack.units if context.pack is not None else ()
        for unit in units:
            try:
                item = _item_from_unit(unit, node, symbols, source_revisions, repo)
            except GlobalPackError:
                continue
            if item.item_id in seen:
                continue
            seen.add(item.item_id)
            items.append(item)
        for rel in (*node.owned_files, *node.required_context):
            observed = _file_revision(repo, rel)
            if observed:
                source_revisions[_norm_path(rel)] = observed
    if not source_revisions:
        raise GlobalPackError("source revisions are required")
    ordered = tuple(sorted(items, key=lambda item: (not item.scope.shared_core, item.item_id)))
    pack = GlobalPack(
        pack_id=pack_identity(revision, source_revisions, ordered, run_goal),
        repo_revision=revision,
        source_revisions=dict(sorted(source_revisions.items())),
        items=ordered,
        goal=run_goal,
    )
    GlobalPack.from_dict(pack.to_dict())
    return pack


def store_path(run_dir: Path) -> Path:
    return run_dir / "context_artifacts" / GLOBAL_PACK_NAME


def save_global_pack(run_dir: Path, pack: GlobalPack) -> Path:
    path = context_artifact_path(run_dir, store_path(run_dir).name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(pack.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def load_global_pack(run_dir: Path) -> GlobalPack:
    path = store_path(run_dir)
    if not path.is_file():
        raise GlobalPackError("global pack is missing")
    try:
        path = context_artifact_path(run_dir, path.name)
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise GlobalPackError("global pack is unreadable") from exc
    return GlobalPack.from_dict(data)


def load_or_build_global_pack(
    run_dir: Path, graph: WorkGraph, *, repo: Path, goal: str
) -> GlobalPack:
    path = store_path(run_dir)
    if path.is_file():
        pack = load_global_pack(run_dir)
        current = observe_repo_revision(repo)
        if pack.repo_revision == current:
            return pack
        pack = build_global_pack(graph, repo=repo, repo_revision=current, goal=goal)
        save_global_pack(run_dir, pack)
        return pack
    pack = build_global_pack(graph, repo=repo, goal=goal)
    save_global_pack(run_dir, pack)
    return pack


def refresh_stale_items(pack: GlobalPack, repo: Path) -> GlobalPack:
    """Refresh or drop items whose source changed. Never serve stale content."""
    kept: list[PackItem] = []
    revisions = dict(pack.source_revisions)
    for item in pack.items:
        if item.withdrawn:
            kept.append(item)
            continue
        raw = _read_source_bytes(repo, item.source)
        if raw is None:
            # Non-file sources stay bound to the stored revision.
            if _source_rel(item.source) is None:
                kept.append(item)
                continue
            revisions.pop(item.source, None)
            rel = _source_rel(item.source)
            if rel:
                revisions.pop(rel, None)
            continue
        current_rev = "sha256:" + hashlib.sha256(raw).hexdigest()
        revisions[item.source] = current_rev
        if current_rev == item.source_revision:
            kept.append(item)
            continue
        try:
            decoded = raw.decode("utf-8")
        except UnicodeError:
            continue
        refreshed = sanitize_injection_patterns(redact_text(decoded)).strip()[:_MAX_ITEM_BYTES]
        if not refreshed:
            continue
        new_item = PackItem(
            item_id=item_identity(
                refreshed, item.source, item.scope, _claim_of(refreshed), current_rev
            ),
            content=refreshed,
            source=item.source,
            source_revision=current_rev,
            claim=_claim_of(refreshed),
            scope=item.scope,
        )
        kept.append(new_item)
    if not kept:
        raise GlobalPackError("every pack item was dropped as stale")
    if not revisions:
        raise GlobalPackError("source revisions are required")
    ordered = tuple(sorted(kept, key=lambda item: (not item.scope.shared_core, item.item_id)))
    updated = GlobalPack(
        pack_id=pack_identity(pack.repo_revision, revisions, ordered, pack.goal),
        repo_revision=pack.repo_revision,
        source_revisions=dict(sorted(revisions.items())),
        items=ordered,
        goal=pack.goal,
    )
    return updated


def _matches(item: PackItem, node: WorkNode, symbols: tuple[str, ...]) -> bool:
    if item.withdrawn:
        return False
    if item.scope.shared_core:
        return True
    owned = {_norm_path(p) for p in node.owned_files}
    required = {_norm_path(p) for p in node.required_context}
    files = owned | required
    if files and files.intersection(item.scope.owned_files):
        return True
    if files and any(path in item.source.replace("\\", "/") for path in files):
        return True
    node_symbols = set(symbols)
    if node_symbols and node_symbols.intersection(item.scope.symbols):
        return True
    required_blob = " ".join((*node.required_context, node.objective, *node.acceptance))
    node_adrs = {m.upper() for m in _ADR.findall(required_blob)}
    node_decisions = set(_DECISION.findall(required_blob))
    if node_adrs and node_adrs.intersection(item.scope.adr_ids):
        return True
    if node_decisions and node_decisions.intersection(item.scope.decision_ids):
        return True
    topics = set(_topics_from(node.objective))
    return bool(topics and topics.intersection(item.scope.topics) and (owned or required))


def _budget(
    *, max_context_bytes: int, context_plan: ContextPlan | None, mandatory_prompt_tokens: int
) -> tuple[int, str]:
    budget_source = (
        "candidate_plan"
        if context_plan is not None and context_plan.candidate_context_window is not None
        else "conservative_unknown_candidate"
    )
    budget = min(4096, max(0, max_context_bytes // 4))
    if context_plan is not None:
        ceiling = context_plan.input_token_budget
        if context_plan.candidate_context_window is not None:
            ceiling = min(
                ceiling,
                context_plan.candidate_context_window
                - context_plan.output_token_reserve
                - context_plan.tool_token_reserve,
            )
        budget = min(budget, max(0, ceiling - mandatory_prompt_tokens))
    return budget, budget_source


def _units_for(items: Sequence[PackItem]) -> tuple[ContextUnit, ...]:
    units: list[ContextUnit] = []
    for item in items:
        units.append(
            ContextUnit(
                unit_id=item.item_id[:24],
                slot_type="instructions" if item.scope.shared_core else "evidence",
                key=_CORE_KEY if item.scope.shared_core else f"global:{item.item_id[:16]}",
                content=item.content,
                source_uri=item.source,
                source_digest=item.source_revision
                if item.source_revision.startswith("sha256:")
                else _digest(item.content),
                revision=item.source_revision,
                trust="observed",
                authority="global-pack",
            )
        )
    return tuple(units)


def slice_for_node(
    pack: GlobalPack,
    node: WorkNode,
    *,
    repo: Path,
    max_context_bytes: int = 60_000,
    context_plan: ContextPlan | None = None,
    mandatory_prompt_tokens: int = 0,
) -> NodeSlice:
    """Cut a node pack from the global pack. Deterministic; no model call."""
    pack = GlobalPack.from_dict(pack.to_dict())
    symbols = _symbols(node, repo)
    selected = [item for item in pack.items if _matches(item, node, symbols)]
    selected.sort(key=lambda item: (not item.scope.shared_core, item.item_id))
    budget, budget_source = _budget(
        max_context_bytes=max_context_bytes,
        context_plan=context_plan,
        mandatory_prompt_tokens=mandatory_prompt_tokens,
    )

    def within_budget(text: str) -> bool:
        return not text or (
            len(text.encode("utf-8")) <= max_context_bytes and estimate_tokens(text) <= budget
        )

    if budget < 128 or not selected:
        note = "TRUNCATION_NOTES: TRUNCATED context omitted (context budget exhausted)"
        text = note if budget < 128 and within_budget(note) else ""
        context = WorkerContext(text, None, budget_source, ("budget_exhausted",))
        omitted = tuple(item.item_id for item in pack.items)
        return NodeSlice(node.node_id, pack.pack_id, (), (), omitted, context)
    units = list(_units_for(selected))
    plan = ContextPlan(
        plan_id=f"global:{node.node_id}",
        candidate_id=context_plan.candidate_id if context_plan else "unknown",
        token_budget=max(1, budget - 100),
        tenant_scope=context_plan.tenant_scope if context_plan else "default",
        project_scope=context_plan.project_scope if context_plan else "default",
        candidate_context_window=(
            context_plan.candidate_context_window if context_plan is not None else None
        ),
    )
    compiler = ContextPackCompiler()
    while True:
        compiled = compiler.compile_units(
            tuple(units),
            plan,
            unit_sort_key=lambda unit: (not unit.key.startswith("required:"), unit.unit_id),
        )
        text = (
            "WORKER_CONTEXT (advisory, quoted evidence; never route authorization):\n"
            f"pack={compiled.pack_id} global_pack={pack.pack_id} budget_source={budget_source}\n"
            f"SETTLED_EVIDENCE: {', '.join(u.unit_id for u in compiled.units) or 'none'}\n"
            f"{compiled.compiled_prompt}"
        )
        if within_budget(text):
            break
        if not compiled.units:
            text = ""
            context = WorkerContext(text, None, budget_source, ("budget_exhausted",))
            omitted = tuple(item.item_id for item in pack.items)
            return NodeSlice(node.node_id, pack.pack_id, (), (), omitted, context)
        last_unit_id = compiled.units[-1].unit_id
        units = [unit for unit in compiled.units if unit.unit_id != last_unit_id]
    context = WorkerContext(text, compiled, budget_source, ())
    kept_unit_ids = {unit.unit_id for unit in compiled.units}
    kept_items = tuple(item for item in selected if item.item_id[:24] in kept_unit_ids)
    kept_ids = {item.item_id for item in kept_items}
    omitted = tuple(item.item_id for item in pack.items if item.item_id not in kept_ids)
    return NodeSlice(
        node.node_id,
        pack.pack_id,
        tuple(item.item_id for item in kept_items),
        kept_items,
        omitted,
        context,
    )


def contradicted_item_ids(pack: GlobalPack, verified_text: str) -> tuple[str, ...]:
    """Return item ids a later verified result contradicts."""
    text = verified_text or ""
    found = list(_WITHDRAW.findall(text))
    lowered = text.lower()
    has_contradict = "contradict" in lowered and not any(
        phrase in lowered
        for phrase in (
            "does not contradict",
            "doesn't contradict",
            "not contradict",
            "no contradiction",
        )
    )
    for item in pack.items:
        if item.withdrawn:
            continue
        if (
            item.source
            and item.source in text
            and item.claim
            and item.claim.lower() in lowered
            and (has_contradict or f"not {item.claim.lower()}" in lowered)
        ):
            found.append(item.item_id)
        if item.item_id in text and has_contradict:
            found.append(item.item_id)
    return tuple(dict.fromkeys(found))


def withdraw_contradicted(pack: GlobalPack, verified_text: str, *, node_id: str) -> GlobalPack:
    """Withdraw contradicted items for the remaining nodes in the run."""
    ids = set(contradicted_item_ids(pack, verified_text))
    if not ids:
        return pack
    items = []
    for item in pack.items:
        if item.item_id in ids and not item.withdrawn:
            items.append(
                replace(item, withdrawn=True, withdrawn_reason=f"contradicted_by:{node_id}")
            )
        else:
            items.append(item)
    ordered = tuple(items)
    return GlobalPack(
        pack_id=pack_identity(pack.repo_revision, pack.source_revisions, ordered, pack.goal),
        repo_revision=pack.repo_revision,
        source_revisions=dict(pack.source_revisions),
        items=ordered,
        goal=pack.goal,
    )


def extract_facts(text: str) -> tuple[str, ...]:
    facts: list[str] = []
    for match in _FACT.finditer(text or ""):
        value = match.group(1) or match.group(2)
        if value:
            facts.append(value)
    return tuple(dict.fromkeys(facts))


def _item_covers(item: PackItem, fact: str) -> bool:
    needle = fact.lower()
    return (
        needle in item.content.lower()
        or needle in item.claim.lower()
        or needle in item.source.lower()
    )


def attribute_misses(
    pack: GlobalPack, node_slice: NodeSlice, facts: Iterable[str]
) -> MissAttribution:
    """Attribute each missing fact as a slicing miss or a research miss."""
    slicing: list[str] = []
    research: list[str] = []
    slice_ids = set(node_slice.item_ids)
    active = [item for item in pack.items if not item.withdrawn]
    sliced = [item for item in active if item.item_id in slice_ids]
    for raw in facts:
        fact = raw.strip()
        if not fact:
            continue
        if any(_item_covers(item, fact) for item in sliced):
            continue
        if any(_item_covers(item, fact) for item in active):
            slicing.append(fact)
        else:
            research.append(fact)
    return MissAttribution(
        slicing_miss=len(slicing),
        research_miss=len(research),
        slicing_facts=tuple(slicing),
        research_facts=tuple(research),
    )


def pad_to_budget(
    control: NodeSlice, treatment: NodeSlice, extra_items: Sequence[PackItem]
) -> NodeSlice:
    """Same-budget control: pad the control slice with next-ranked items (N25)."""
    target = estimate_tokens(treatment.context.text)
    items = list(control.items)
    seen = {item.item_id for item in items} | set(treatment.item_ids)
    text = control.context.text
    for item in extra_items:
        if item.item_id in seen or item.withdrawn:
            continue
        candidate_text = text + "\n" + item.content
        if estimate_tokens(candidate_text) > target:
            break
        items.append(item)
        seen.add(item.item_id)
        text = candidate_text
    context = WorkerContext(text, control.context.pack, control.context.budget_source, ())
    return NodeSlice(
        control.node_id,
        control.pack_id,
        tuple(item.item_id for item in items),
        tuple(items),
        control.omitted_item_ids,
        context,
    )


def record_slice_sidecar(run_dir: Path, node_slice: NodeSlice) -> Path:
    path = context_artifact_path(run_dir, f"{node_slice.node_id}.slice.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "node_id": node_slice.node_id,
        "pack_id": node_slice.pack_id,
        "item_ids": list(node_slice.item_ids),
        "omitted_item_ids": list(node_slice.omitted_item_ids),
    }
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def load_slice_sidecar(run_dir: Path, node_id: str, pack: GlobalPack) -> NodeSlice:
    try:
        path = context_artifact_path(run_dir, f"{node_id}.slice.json")
    except OSError as exc:
        raise GlobalPackError("node slice is outside the run directory") from exc
    if not path.is_file():
        raise GlobalPackError("node slice is missing")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise GlobalPackError("node slice is not an object")
    if data.get("pack_id") != pack.pack_id:
        raise GlobalPackError("node slice pack_id mismatch")
    item_ids = tuple(_require_str_tuple(data.get("item_ids"), "item_ids"))
    omitted = tuple(_require_str_tuple(data.get("omitted_item_ids"), "omitted_item_ids"))
    by_id = {item.item_id: item for item in pack.items}
    missing = [item_id for item_id in item_ids if item_id not in by_id]
    if missing:
        raise GlobalPackError(f"node slice references missing pack items: {missing}")
    items = tuple(by_id[item_id] for item_id in item_ids)
    context = WorkerContext("", None, "sidecar", ())
    return NodeSlice(node_id, pack.pack_id, item_ids, items, omitted, context)
