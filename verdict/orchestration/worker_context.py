"""Queen-owned advisory worker packs using Core's native retrieval and compiler.

No model selection, provider probes, external adapter calls, or memory writes.
Memory is read only: gated, unexpired facts from the local MemoryPlane, never
transcripts. The legacy byte allowance and an optional candidate plan both
narrow the pack.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import sqlite3
import subprocess
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from verdict.capability_registry import build_default_registry
from verdict.context_hydrate import truncate_utf8
from verdict.context_intelligence import (
    NativeCapabilityResolver,
    execute_context_query,
    plan_context_query,
)
from verdict.context_pack import (
    ContextPack,
    ContextPackCompiler,
    ContextPlan,
    ContextUnit,
    estimate_tokens,
    sanitize_injection_patterns,
    unit_prompt_token_cost,
)
from verdict.context_sources import (
    CapabilityProvider,
    NativeCodeProvider,
    NativeGraphProvider,
    ProviderResult,
)
from verdict.documentation_preflight import shared_memory_path
from verdict.memory_plane import MemoryPlane, WalPendingError
from verdict.orchestration.contracts import WorkNode
from verdict.orchestration.forwarding import forwarding_sort_key
from verdict.providers.collect import collect_provider_units
from verdict.security import CREDENTIAL_SHAPES, redact_text

_MAX_FILE_BYTES = 262_144
_MAX_EXCERPT_BYTES = 2_048
_MAX_UNITS = 16
_CAPABILITIES = (
    "code.definitions",
    "code.references",
    "tests.impact",
    "docs.project",
    "code.symbols",
    # Last, so code evidence wins and memory is dropped first under budget pressure.
    "memory.search",
)
# Facts written through MemoryGate, never transcripts, docs chunks or gate events.
_RECALL_NAMESPACES = ("decisions", "feedback", "patterns", "evidence")
# Workers already receive internal repository source. Confidential, restricted and
# unknown labels never enter a prompt.
_RECALL_SENSITIVITIES = ("public", "standard", "internal")
_RECALL_TERM = re.compile(r"[A-Za-z][A-Za-z0-9_-]{3,}")
_RECALL_STOPWORDS = frozenset(
    {"that", "this", "with", "from", "into", "without", "must", "should", "when", "then"}
    | {"update", "change", "changing", "keep", "make", "only", "each", "every", "their"}
)

_CREDENTIAL_URL_RE = re.compile(r"(?i)\b(https?://)([^/\s:@]+(?::[^/\s@]*)?@)")
_SECRET_ASSIGNMENT_RE = re.compile(
    r"""(?ix)
    (?<![A-Za-z0-9])
    ["']?(?:[A-Za-z0-9]+[_-])*(?:api[_-]?key|access[_-]?token|refresh[_-]?token|token|password|secret)
    (?:[_-](?:key|base|value|id)){0,2}["']?
    \s*
    (?:
        :\s*[^=\n#]{1,80}\s*=  # Python annotated assignment: token: str = "..."
        |=                         # Python/TOML assignment: token = "..."
        |:                         # YAML/JSON mapping: token: "..."
    )
    \s*
    (?P<value>
        "(?:\\.|[^"\\])*"       # One quoted value, not later JSON fields.
        |'(?:\\.|[^'\\])*'
        |[^#\n]+
    )
    """
)


def _trim_assignment_value(raw: str) -> str:
    value = raw.strip()
    while value and value[-1] in ",;)]}":
        value = value[:-1].rstrip()
    return value


def _literal_string(raw: str) -> str | None:
    value = _trim_assignment_value(raw)
    try:
        parsed = ast.literal_eval(value)
    except (SyntaxError, ValueError):
        return None
    return parsed if isinstance(parsed, str) else None


def _is_placeholder_secret_value(value: str) -> bool:
    stripped = value.strip()
    lowered = stripped.lower().replace("_", "-")
    if not stripped or lowered in {
        "none",
        "null",
        "true",
        "false",
        "str",
        "string",
        "bytes",
        "int",
        "float",
        "changeme",
        "change-me",
        "replace-me",
        "placeholder",
    }:
        return True
    if re.fullmatch(r"(?:<[^>]+>|\$\{?[A-Z0-9_]+\}?|%[A-Z0-9_]+%|\{\{[^}]+\}\})", stripped):
        return True
    return bool(
        re.fullmatch(r"(?:your[-_])?(?:api[-_]?key|token|secret|password)(?:[-_]here)?", lowered)
    )


def _assignment_value_is_secret(raw: str) -> bool:
    literal = _literal_string(raw)
    if literal is not None:
        return not _is_placeholder_secret_value(literal)

    value = _trim_assignment_value(raw)
    lowered = value.lower()
    if (
        not value
        or any(ch in value for ch in "()[]{}| ")
        or lowered.startswith(
            ("os.environ", "os.getenv", "getenv", "environ", "settings", "config")
        )
    ):
        return False
    return any(shape.search(value) for shape in CREDENTIAL_SHAPES) or bool(
        re.fullmatch(r"(?=[A-Za-z0-9._~+/=-]*\d)[A-Za-z0-9._~+/=-]{16,}", value)
    )


def _redact_worker_context_secrets(text: str) -> str:
    """Redact credentials before source text enters worker context.

    Key shapes are shared with ``verdict.security`` (``CREDENTIAL_SHAPES``). The
    assignment rule here is deliberately narrower than ``redact_text``: it reads
    source code, so placeholders, type annotations and ``os.environ`` lookups are
    not secrets and must not hide useful code from the worker.
    """
    redacted = _CREDENTIAL_URL_RE.sub(r"\1[redacted]@", text)
    for shape in CREDENTIAL_SHAPES:
        redacted = shape.sub(r"\1[redacted]", redacted)

    pieces: list[str] = []
    last = 0
    for match in _SECRET_ASSIGNMENT_RE.finditer(redacted):
        raw_value = match.group("value")
        if not _assignment_value_is_secret(raw_value):
            continue
        value_start = match.start("value")
        pieces.append(redacted[last:value_start])
        pieces.append(raw_value[: len(raw_value) - len(raw_value.lstrip())])
        pieces.append("[redacted]")
        last = match.end("value")
    if not pieces:
        return redacted
    pieces.append(redacted[last:])
    return "".join(pieces)


def _contains_worker_context_secret(text: str) -> bool:
    return _redact_worker_context_secrets(text) != text


def _compiler_safe_units(units: list[ContextUnit]) -> tuple[list[ContextUnit], dict[str, str]]:
    replacements: dict[str, str] = {}
    safe_units: list[ContextUnit] = []
    for unit in units:
        pieces: list[str] = []
        last = 0
        for match in _SECRET_ASSIGNMENT_RE.finditer(unit.content):
            if _assignment_value_is_secret(match.group("value")):
                continue
            marker = f"__VERDICT_WORKER_CONTEXT_CREDENTIAL_SYNTAX_{len(replacements)}__"
            pieces.append(unit.content[last : match.start()])
            pieces.append(marker)
            replacements[marker] = match.group(0)
            last = match.end()
        if pieces:
            pieces.append(unit.content[last:])
            safe_units.append(replace(unit, content="".join(pieces)))
        else:
            safe_units.append(unit)
    return safe_units, replacements


def _restore_compiler_syntax(
    pack: ContextPack, replacements: dict[str, str], original_units: list[ContextUnit]
) -> ContextPack:
    if not replacements:
        return pack

    def restore(text: str) -> str:
        for marker, original in replacements.items():
            text = text.replace(marker, original)
        return text

    compiled_prompt = sanitize_injection_patterns(restore(pack.compiled_prompt))
    pack_id = hashlib.sha256(compiled_prompt.encode()).hexdigest()[:16]
    restored_units = tuple(replace(unit, content=restore(unit.content)) for unit in pack.units)
    output_costs = {unit.unit_id: unit_prompt_token_cost(unit) for unit in restored_units}
    input_costs = {unit.unit_id: unit.effective_token_count for unit in original_units}
    sanitized_ids = {
        unit.unit_id
        for unit in restored_units
        if sanitize_injection_patterns(unit.content) != unit.content
    }
    return replace(
        pack,
        pack_id=pack_id,
        compiled_prompt=compiled_prompt,
        used_tokens=sum(output_costs.values()),
        units=restored_units,
        slots=tuple(
            replace(slot, content=sanitize_injection_patterns(restore(slot.content)))
            for slot in pack.slots
        ),
        decisions=tuple(
            replace(
                decision,
                input_tokens=input_costs.get(decision.unit_id, decision.input_tokens),
                output_tokens=output_costs.get(decision.unit_id, 0),
                action=("transform" if decision.unit_id in sanitized_ids else decision.action),
                reason=(
                    "injection_patterns_sanitized"
                    if decision.unit_id in sanitized_ids
                    else decision.reason
                ),
            )
            for decision in pack.decisions
        ),
        receipt_id=f"receipt:{pack_id}",
    )


@dataclass(frozen=True)
class ResearchDelta:
    """Quoted retry evidence, never an instruction or authority."""

    kind: str
    reference: str
    summary: str

    def __post_init__(self) -> None:
        if self.kind not in {"failure", "review"}:
            raise ValueError("Invalid research delta kind")
        for name in ("reference", "summary"):
            value = getattr(self, name)
            if not isinstance(value, str):
                raise ValueError("Malformed research delta text")
            object.__setattr__(
                self, name, sanitize_injection_patterns(_redact_worker_context_secrets(value))
            )


@dataclass(frozen=True)
class WorkerContext:
    """Prompt projection plus content-free provenance; not routing authority."""

    text: str
    pack: ContextPack | None
    budget_source: str
    omissions: tuple[str, ...]
    research_pack_id: str | None = None
    research_revision: str | None = None
    research_deltas: tuple[ResearchDelta, ...] = ()
    pack_digest: str | None = None

    def __post_init__(self) -> None:
        if self.pack is not None and self.pack_digest is None:
            object.__setattr__(self, "pack_digest", self.pack.digest)


@dataclass(frozen=True)
class WorkerPrompt:
    """Full prompt and its actual selected pack. Counts are offline estimates."""

    text: str
    context: WorkerContext
    mandatory_prompt_tokens: int
    mandatory_prompt_bytes: int
    #: The builder's declared identity (#1591). Never derived from ``text``.
    prompt_id: str | None = None

    def evidence(self) -> dict[str, Any]:
        pack = self.context.pack
        sources = []
        consumption = None
        if pack is not None:
            consumption = pack.verify_for_consumption(
                self.context.pack_digest, consumer_role="worker"
            )
            decisions = {d.unit_id: d for d in pack.decisions}
            for unit, slot in zip(pack.units, pack.slots, strict=True):
                sources.append(
                    {
                        "path": unit.source_uri,
                        "unit_id": unit.unit_id,
                        "included": True,
                        "excerpt_digest": unit.source_digest,
                        "span": dict(unit.span) if unit.span is not None else None,
                        "revision": unit.revision,
                        "observed_at": unit.observed_at,
                        "trust": unit.trust,
                        "authority": unit.authority,
                        "rendered_content_digest": "sha256:"
                        + hashlib.sha256(slot.content.encode()).hexdigest(),
                        "rendered_content_bytes": len(slot.content.encode()),
                        "estimated_tokens": estimate_tokens(slot.content),
                        "transform_lineage": list(unit.transform_lineage),
                        "compiler_action": decisions[unit.unit_id].action,
                        "compiler_reason": decisions[unit.unit_id].reason,
                    }
                )
        return {
            **(consumption or {}),
            "sources": sources,
            "sources_status": "actual_selected_pack",
            "pack_id": pack.pack_id if pack is not None else None,
            "budget_source": self.context.budget_source,
            "omissions": list(self.context.omissions),
            "research_pack_id": self.context.research_pack_id,
            "research_revision": self.context.research_revision,
            "research_delta_refs": [d.reference for d in self.context.research_deltas],
            "settled_unit_ids": [unit.unit_id for unit in pack.units] if pack is not None else [],
            "open_question_ids": list(self.context.omissions),
            "mandatory_prompt_tokens_estimated": self.mandatory_prompt_tokens,
            "mandatory_prompt_bytes": self.mandatory_prompt_bytes,
            "context_bytes": len(self.context.text.encode()),
            "context_tokens_estimated": estimate_tokens(self.context.text)
            if self.context.text
            else 0,
        }


class _SafeNativeProvider(CapabilityProvider):
    """One provider failure is a named gap, never an empty healthy result."""

    wrapped: CapabilityProvider
    filtered_aggregates: dict[int, ContextUnit]

    def __init__(
        self, wrapped: CapabilityProvider, filtered_aggregates: dict[int, ContextUnit]
    ) -> None:
        super().__init__(
            wrapped.provider_id, wrapped.capabilities, wrapped.authority, wrapped.health
        )
        object.__setattr__(self, "wrapped", wrapped)
        object.__setattr__(self, "filtered_aggregates", filtered_aggregates)

    def provide(self, **kwargs: Any) -> ProviderResult:
        try:
            result = self.wrapped.provide(**kwargs)
            hints = kwargs.get("hints") or {}
            # Identity provenance is recorded by this trusted adapter boundary,
            # not accepted from arbitrary provider metadata. Only these exact
            # native implementations apply the callback before aggregation.
            if type(self.wrapped) in {NativeCodeProvider, NativeGraphProvider} and callable(
                hints.get("source_filter")
            ):
                self.filtered_aggregates.update(
                    (id(unit), unit)
                    for unit in result.units
                    if "source-filtered" in unit.transform_lineage
                )
            return result
        except Exception:
            # An optional graph/parser failure must not remove definitions or docs.
            # Exception messages can contain content or credentials; do not render them.
            return ProviderResult(
                kwargs["capability_id"], self.provider_id, gap_reason="retrieval_error"
            )


def _safe_path(repo: Path, rel: str) -> Path | None:
    root = repo.resolve()
    lexical = repo / rel
    try:
        # Check both the named path and symlink target. A safe target must not
        # make a transcript/private alias acceptable (or vice versa).
        named = lexical.absolute().relative_to(root)
        path = lexical.resolve()
        relative = path.relative_to(root)
    except (OSError, ValueError):
        return None
    forbidden = ("private", "transcript", "conversation", "session", "credentials")
    for candidate in (named, relative):
        if any(
            part.startswith(".")
            or part in {"node_modules", "__pycache__"}
            or any(word in part.lower() for word in forbidden)
            for part in candidate.parts
        ):
            return None
    if path.suffix.lower() not in {".py", ".md", ".rst", ".txt", ".toml", ".yaml", ".yml"}:
        return None
    return path


def _read(repo: Path, rel: str) -> str | None:
    path = _safe_path(repo, rel)
    if path is None:
        return None
    try:
        if path.stat().st_size > _MAX_FILE_BYTES:
            return None
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    # Reject before slicing: a credential just outside the excerpt must not leak.
    return text if not _contains_worker_context_secret(text) else None


def _symbols(node: WorkNode, repo: Path) -> tuple[str, ...]:
    blob = " ".join((node.objective, *node.acceptance))
    seeds = re.findall(r"\b(?:[a-zA-Z]+_[a-zA-Z_0-9]+|[A-Z][a-z]+[A-Z][a-zA-Z0-9]*)\b", blob)
    seeds.extend(re.findall(r"`([A-Za-z_][A-Za-z_0-9]*)`", blob))
    if not seeds:
        for rel in (*node.required_context, *node.owned_files):
            if not rel.endswith(".py"):
                continue
            source = _read(repo, rel)
            if source is None:
                continue
            try:
                tree = ast.parse(source)
            except SyntaxError:
                continue
            seeds.extend(
                n.name
                for n in tree.body
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            )
            if seeds:
                break
    return tuple(dict.fromkeys(seeds))[:4]


def _required_units(
    node: WorkNode, repo: Path, symbols: tuple[str, ...]
) -> tuple[list[ContextUnit], list[str]]:
    units: list[ContextUnit] = []
    omissions: list[str] = []
    seen: set[str] = set()
    terms = symbols or tuple(re.findall(r"[a-zA-Z_]{4,}", node.objective))[:4]
    # Required contracts/design/tests are first; owned code is read-only context here.
    for rel in dict.fromkeys((*node.required_context, *node.owned_files)):
        path = _safe_path(repo, rel)
        if path is None:
            omissions.append("unsafe_or_unsupported_source")
            continue
        canonical = str(path.relative_to(repo.resolve()))
        if canonical in seen:
            omissions.append("deduplicated")
            continue
        seen.add(canonical)
        source = _read(repo, rel)
        if source is None:
            omissions.append("unreadable_oversized_or_sensitive_source")
            continue
        lines = source.splitlines()
        hit = next(
            (i for i, line in enumerate(lines) if any(t.lower() in line.lower() for t in terms)), 0
        )
        if symbols and path.suffix == ".py":
            try:
                tree = ast.parse(source)
            except (SyntaxError, RecursionError):
                pass  # A salvaged file may be incomplete; keep the textual match.
            else:
                definitions = {
                    item.name: item.lineno - 1
                    for item in ast.walk(tree)
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                    and item.name in symbols
                }
                hit = next((definitions[name] for name in symbols if name in definitions), hit)
        start = max(0, hit - 3)
        excerpt = truncate_utf8("\n".join(lines[start : start + 40]), _MAX_EXCERPT_BYTES)
        if not excerpt.strip():
            continue
        end = start + len(excerpt.splitlines())
        if start or end < len(lines) or len(excerpt) < len(source):
            omissions.append("TRUNCATED: bounded source excerpt")
        unit = ContextUnit(
            unit_id=hashlib.sha256(f"{canonical}:required".encode()).hexdigest()[:24],
            slot_type="evidence",
            key=f"required:{canonical}",
            content=excerpt,
            source_uri=canonical,
            source_digest="sha256:" + hashlib.sha256(excerpt.encode()).hexdigest(),
            authority="native-required-context",
            trust="local-observation",
            span={"start_line": start + 1, "end_line": end},
            transform_lineage=("raw", "worker-required-excerpt"),
        )
        if unit is not None:
            units.append(unit)
        else:
            omissions.append("sensitive_source")
        if len(units) >= 8:
            omissions.append("required_source_limit")
            break
    return units, omissions


def _recall_query(node: WorkNode, symbols: tuple[str, ...]) -> str:
    """Distinct content words of this node only; MemoryPlane ORs and ranks them."""
    text = " ".join((node.objective, *node.acceptance, *symbols))
    terms = (t.lower() for t in _RECALL_TERM.findall(text))
    return " ".join(list(dict.fromkeys(t for t in terms if t not in _RECALL_STOPWORDS))[:12])


def _open_memory_plane(omissions: list[str]) -> MemoryPlane | None:
    """Open the existing local plane read-only; never create or migrate one."""
    path = shared_memory_path()
    if not path.is_file():
        return None  # the provider reports memory.search:no_default_location
    try:
        return MemoryPlane.open_readonly(path)
    except WalPendingError:
        omissions.append("memory.search:memory_plane_busy")
        return None
    except (OSError, sqlite3.Error, RuntimeError, ValueError):
        omissions.append("memory.search:memory_plane_unavailable")
        return None


def _snapshot_held(plane: MemoryPlane) -> bool:
    try:
        plane.check_unchanged()
    except (OSError, WalPendingError):
        return False
    return True


def _cited_memory(unit: ContextUnit) -> ContextUnit | None:
    """Recalled or provider text is quoted advisory evidence with its source identity.

    Every rendered field comes from a caller-written record, so all of them are
    redacted, and the rendered unit is checked once more before it is used.
    """
    if _contains_worker_context_secret(unit.source_uri + unit.key):
        return None
    raw_content = redact_text(unit.content)
    excerpt_limit = 32_768 if unit.source_uri.startswith("urn:verdict:") else _MAX_EXCERPT_BYTES
    content = truncate_utf8(raw_content, excerpt_limit)
    if not content.strip():
        return None
    digest = "sha256:" + hashlib.sha256(content.encode()).hexdigest()
    trust, authority, revision = (
        redact_text(value) for value in (unit.trust, unit.authority, unit.revision)
    )
    citation = json.dumps(
        {
            "source": unit.source_uri,
            "span": None,
            "excerpt_digest": digest,
            "revision": revision,
            "source_sha": revision,
            "observed_at": unit.observed_at,
            "trust": trust,
            "authority": authority,
        },
        sort_keys=True,
    )
    rendered = f"CITE: {citation}\n{content}"
    if redact_text(rendered) != rendered or _contains_worker_context_secret(rendered):
        return None
    return replace(
        unit,
        content=rendered,
        source_digest=digest,
        trust=trust,
        authority=authority,
        revision=revision,
        token_count=None,
        transform_lineage=(
            *unit.transform_lineage,
            *(("worker-redacted-secret",) if raw_content != unit.content else ()),
            "worker-citation",
        ),
    )


def _cited(
    unit: ContextUnit, repo: Path, filtered_aggregates: dict[int, ContextUnit]
) -> ContextUnit | None:
    if unit.slot_type == "memory" and unit.source_uri.startswith("memory:"):
        return _cited_memory(unit)
    if unit.source_uri.startswith(("provider://", "hindsight://", "urn:verdict:")):
        return _cited_memory(unit)
    if unit.slot_type in {"history", "memory"}:
        return None
    if unit.source_uri.startswith("code://") and filtered_aggregates.get(id(unit)) is not unit:
        return None  # aggregate provenance must prove filtering before assembly
    if not unit.source_uri.startswith("code://") and _safe_path(repo, unit.source_uri) is None:
        return None
    if _contains_worker_context_secret(unit.source_uri + unit.key):
        return None
    raw_content = _redact_worker_context_secrets(unit.content)
    transformed = raw_content != unit.content
    content = truncate_utf8(raw_content, _MAX_EXCERPT_BYTES)
    if content.startswith("source_sha="):
        content = "\n".join(content.splitlines()[1:])
        transformed = True
    if not content.strip():
        return None
    digest = "sha256:" + hashlib.sha256(content.encode()).hexdigest()
    span = unit.span
    if not unit.source_uri.startswith("code://"):
        source = _read(repo, unit.source_uri)
        if source is None:
            return None
        source_lines = source.splitlines()
        excerpt_lines = content.splitlines()
        match = next(
            (
                i
                for i in range(len(source_lines))
                if source_lines[i : i + len(excerpt_lines)] == excerpt_lines
            ),
            None,
        )
        if match is not None:
            span = {"start_line": match + 1, "end_line": match + len(excerpt_lines)}
        else:
            span = None  # transformed text; do not invent an exact source span
    citation = json.dumps(
        {
            "source": unit.source_uri,
            "span": span,
            "excerpt_digest": digest,
            "revision": unit.revision,
            "source_sha": unit.revision,
            "observed_at": unit.observed_at,
            "trust": unit.trust,
            "authority": unit.authority,
        },
        sort_keys=True,
    )
    return replace(
        unit,
        content=f"CITE: {citation}\n{content}",
        source_digest=digest,
        span=span,
        token_count=None,
        transform_lineage=(
            *unit.transform_lineage,
            *(("worker-redacted-secret",) if transformed else ()),
            "worker-citation",
        ),
    )


def _provide_code_review_graph(node: WorkNode, repo: Path, symbols: tuple[str, ...]) -> str | None:
    """Return code-review-graph facts when a local graph exists."""
    from verdict.providers.code import CodeIntelligenceProvider
    from verdict.providers.protocol import ProviderQuery
    from verdict.providers.sha import resolve_source_sha

    outcome = CodeIntelligenceProvider().retrieve(
        ProviderQuery(
            repo=repo,
            query=node.objective,
            source_sha=resolve_source_sha(repo),
            owned_files=node.owned_files,
            symbols=symbols,
        )
    )
    graph_hits = [hit for hit in outcome.hits if hit.source_uri == "provider://code-review-graph"]
    if not graph_hits:
        return None
    return graph_hits[0].content_l2


def _provide_serena(_node: WorkNode, _repo: Path, _symbols: tuple[str, ...]) -> str | None:
    """Optional local Serena retrieval; no bundled client, so absent."""
    return None


def _provide_hindsight(node: WorkNode, repo: Path, _symbols: tuple[str, ...]) -> str | None:
    """Live Hindsight recall; fail-open when the backend is absent."""
    from verdict.providers.hindsight import HindsightProvider
    from verdict.providers.protocol import ProviderQuery
    from verdict.providers.sha import resolve_source_sha

    outcome = HindsightProvider().retrieve(
        ProviderQuery(
            repo=repo,
            query=node.objective,
            source_sha=resolve_source_sha(repo),
            timeout_seconds=0.4,
        )
    )
    if not outcome.hits:
        return None
    return "\n".join(hit.content_l1 for hit in outcome.hits)


#: Hard ceiling on the estimated pack budget, whatever the byte allowance says.
MAX_PACK_TOKEN_BUDGET = 4096

#: Provider ids proven to stay on this machine. Local-only retrieval keeps
#: exactly these and drops every other id, including unknown ones: an
#: unrecognised provider is never assumed local.
_LOCAL_PROVIDER_IDS = frozenset({"docs", "adrs", "code", "research"})


def local_only_providers() -> tuple[Any, ...]:
    """Default providers that cannot leave this machine.

    Fail-closed: anything not named in ``_LOCAL_PROVIDER_IDS`` is dropped, so a
    newly added network-backed provider is excluded by default. Production
    callers keep the full default set: this is only used when ``local_only=True``.
    """
    from verdict.providers.collect import default_providers

    return tuple(
        provider
        for provider in default_providers()
        if str(getattr(provider, "provider_id", "")) in _LOCAL_PROVIDER_IDS
    )


def build_worker_context(
    node: WorkNode,
    *,
    repo: Path,
    max_context_bytes: int = 60_000,
    context_plan: ContextPlan | None = None,
    mandatory_prompt_tokens: int = 0,
    local_only: bool = False,
) -> WorkerContext:
    """Build a narrow pack, or explicit empty context if the allowance cannot fit.

    The optional plan describes a selected candidate, not authorization. Without
    it the selected window is unknown. We cap context at 4096 estimated tokens.
    """
    budget_source = (
        "candidate_plan"
        if context_plan is not None and context_plan.candidate_context_window is not None
        else "conservative_unknown_candidate"
    )
    budget = min(MAX_PACK_TOKEN_BUDGET, max(0, max_context_bytes // 4))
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
    if budget < 128:
        note = "TRUNCATION_NOTES: TRUNCATED context omitted (context budget exhausted)"
        return WorkerContext(
            truncate_utf8(note, max(0, min(max_context_bytes, budget * 4))),
            None,
            budget_source,
            ("budget_exhausted",),
        )

    symbols = _symbols(node, repo)
    units, omissions = _required_units(node, repo, symbols)
    query = plan_context_query(
        node.objective,
        acceptance_criteria=node.acceptance,
        target_symbols=symbols,
        token_budget=budget,
        max_units=_MAX_UNITS,
        include_optional_graph=True,
    )
    # Reuse Core planning, but prioritize the node's definitions, callers,
    # tests and design over generic task/git units, then recall gated facts
    # (decisions, operator feedback, patterns, evidence). No transcripts.
    requests = {r.capability_id: r for r in query.requests}
    source_checks: dict[str, bool] = {}

    def source_filter(path: Path) -> bool:
        key = str(path.absolute())
        if key not in source_checks:
            try:
                rel = str(path.absolute().relative_to(repo.resolve()))
            except ValueError:
                source_checks[key] = False
            else:
                source_checks[key] = _read(repo, rel) is not None
            if not source_checks[key]:
                omissions.append("unsafe_or_sensitive_source_excluded_before_aggregation")
        return source_checks[key]

    query = replace(
        query,
        requests=tuple(
            replace(
                requests[c],
                max_units=2,
                hints={**requests[c].hints, "source_filter": source_filter},
            )
            if c != "memory.search"
            else replace(
                requests[c],
                query=_recall_query(node, symbols),
                max_units=2,
                hints={
                    "namespaces": _RECALL_NAMESPACES,
                    "sensitivities": _RECALL_SENSITIVITIES,
                    "verified_only": True,
                },
            )
            for c in _CAPABILITIES
        ),
    )
    registry = build_default_registry()
    for capability in _CAPABILITIES:
        decision = registry.resolve(capability)
        if decision.selected is None:
            omissions.append(f"{capability}:provider_unavailable")
    native = NativeCapabilityResolver()
    providers = {
        provider.provider_id + ":" + ",".join(sorted(provider.capabilities)): provider
        for capability in _CAPABILITIES
        for provider in native.resolve_all(capability)
    }
    filtered_aggregates: dict[int, ContextUnit] = {}
    safe = NativeCapabilityResolver(
        tuple(_SafeNativeProvider(provider, filtered_aggregates) for provider in providers.values())
    )
    plane = _open_memory_plane(omissions)
    try:
        retrieval = execute_context_query(query, repo_root=repo, plane=plane, resolver=safe)
    except (OSError, ValueError, RuntimeError):
        retrieval = None
        omissions.append("native_query_error:required_excerpts_fallback")
    finally:
        if plane is not None:
            plane.close()
    if retrieval is not None and plane is not None and not _snapshot_held(plane):
        # A writer committed during the read: the immutable snapshot may be stale or torn.
        retrieval = replace(
            retrieval, units=tuple(u for u in retrieval.units if u.slot_type != "memory")
        )
        omissions.append("memory.search:memory_plane_busy")
    if retrieval is not None:
        units.extend(retrieval.units)
        omissions.extend(f"{gap.capability_id}:{gap.reason}" for gap in retrieval.coverage.omitted)
    try:
        serena_text = _provide_serena(node, repo, symbols)
        if isinstance(serena_text, str) and serena_text.strip():
            units.append(
                ContextUnit(
                    unit_id=hashlib.sha256(b"provider:serena").hexdigest()[:24],
                    slot_type="evidence",
                    key="provider:serena",
                    content=serena_text,
                    source_uri="provider://serena",
                    source_digest="sha256:" + hashlib.sha256(serena_text.encode()).hexdigest(),
                    authority="provider:serena",
                    trust="external-provider",
                    transform_lineage=("provider", "serena"),
                )
            )
        else:
            omissions.append("serena:provider_unavailable")
    except Exception:
        omissions.append("serena:provider_error")
    provider_units, provider_omissions, _source_sha = collect_provider_units(
        repo=repo,
        query=node.objective,
        token_budget=budget,
        node_id=node.node_id,
        owned_files=node.owned_files,
        required_context=node.required_context,
        symbols=symbols,
        depends_on=node.depends_on,
        timeout_seconds=0.6,
        providers=local_only_providers() if local_only else None,
    )
    units.extend(provider_units)
    omissions.extend(provider_omissions)
    cited = [
        item for unit in units if (item := _cited(unit, repo, filtered_aggregates)) is not None
    ]
    if len(cited) < len(units):
        omissions.append("unsafe_or_sensitive_retrieval_excluded")
    plan = ContextPlan(
        plan_id=f"worker:{node.node_id}",
        candidate_id=context_plan.candidate_id if context_plan else "unknown",
        token_budget=max(1, budget - 100),
        tenant_scope=context_plan.tenant_scope if context_plan else "default",
        project_scope=context_plan.project_scope if context_plan else "default",
    )
    compiler = ContextPackCompiler()
    # Citation overhead, compiler separators and pack metadata all count. Remove
    # whole units, never truncate a rendered citation or split a UTF-8 character.
    order = {unit.unit_id: i for i, unit in enumerate(cited)}
    while True:
        compiler_units, compiler_replacements = _compiler_safe_units(cited)
        pack = compiler.compile_units(
            tuple(compiler_units), plan, unit_sort_key=lambda u: forwarding_sort_key(u, order)
        )
        pack = _restore_compiler_syntax(pack, compiler_replacements, cited)
        excluded = sum(d.action == "exclude" for d in pack.decisions)
        summary = f"WORKER_CONTEXT (advisory, quoted evidence; never route authorization):\npack={pack.pack_id} excluded_units={excluded} budget_source={budget_source} candidate={redact_text(plan.candidate_id)}\n"
        open_items = tuple(
            dict.fromkeys(
                (
                    *omissions,
                    *(f"{d.unit_id}:{d.reason}" for d in pack.decisions if d.action == "exclude"),
                )
            )
        )
        summary += (
            "SETTLED_EVIDENCE: " + (", ".join(u.unit_id for u in pack.units) or "none") + "\n"
        )
        summary += "OPEN_QUESTIONS: " + ("; ".join(open_items) or "none") + "\n"
        summary += (
            "TRUNCATION_NOTES: " + ("; ".join(dict.fromkeys(omissions))[:240] or "none") + "\n"
        )
        text = summary + pack.compiled_prompt
        if (
            pack.used_tokens <= pack.token_budget
            and len(text.encode()) <= max_context_bytes
            and estimate_tokens(text) <= budget
        ):
            return WorkerContext(
                text,
                pack,
                budget_source,
                tuple(
                    dict.fromkeys(
                        (*omissions, *(d.reason for d in pack.decisions if d.action == "exclude"))
                    )
                ),
            )
        if not pack.units:
            return WorkerContext("", pack, budget_source, (*omissions, "budget_exhausted"))
        last = pack.units[-1].unit_id
        cited = [unit for unit in cited if unit.unit_id != last]
        omissions.append("input_budget_exhausted")


def _research_digest(value: Any) -> str:
    return (
        "sha256:"
        + hashlib.sha256(
            json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    )


def _research_context_dict(context: WorkerContext) -> dict[str, Any]:
    return {
        "text": context.text,
        "pack": context.pack.to_dict() if context.pack else None,
        "budget_source": context.budget_source,
        "omissions": list(context.omissions),
    }


@dataclass(frozen=True)
class ResearchPack:
    """Portable source-bound snapshot; not a new memory or admission authority."""

    research_pack_id: str
    research_revision: str
    task_digest: str
    repo_revision: str
    source_revisions: dict[str, str]
    context: WorkerContext
    deltas: tuple[ResearchDelta, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "research_pack_id": self.research_pack_id,
            "research_revision": self.research_revision,
            "task_digest": self.task_digest,
            "repo_revision": self.repo_revision,
            "source_revisions": dict(self.source_revisions),
            "context": _research_context_dict(self.context),
            "deltas": [
                dict(kind=d.kind, reference=d.reference, summary=d.summary) for d in self.deltas
            ],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ResearchPack:
        try:
            c = data["context"]
            context = WorkerContext(
                c["text"],
                ContextPack.from_dict(c["pack"]) if c["pack"] is not None else None,
                c["budget_source"],
                tuple(c["omissions"]),
                data["research_pack_id"],
                data["research_revision"],
            )
            deltas = tuple(ResearchDelta(**d) for d in data["deltas"])
            result = cls(
                data["research_pack_id"],
                data["research_revision"],
                data["task_digest"],
                data["repo_revision"],
                dict(data["source_revisions"]),
                replace(context, research_deltas=deltas),
                deltas,
            )
            if data["schema_version"] != 1 or result.to_dict() != data:
                raise ValueError("Malformed research schema")
            result._validate()
            return result
        except (KeyError, TypeError, AttributeError) as exc:
            raise ValueError("Malformed research artifact") from exc

    def _validate(self) -> None:
        if not isinstance(self.repo_revision, str) or not self.repo_revision.strip():
            raise ValueError("Observed repo revision required")
        if any(
            not isinstance(k, str) or not isinstance(v, str) or not v.strip()
            for k, v in self.source_revisions.items()
        ):
            raise ValueError("Malformed source revisions")
        expected = _research_digest([self.task_digest, self.repo_revision, self.source_revisions])
        if expected != self.research_pack_id:
            raise ValueError("Tampered research binding digest")
        if _research_digest(_research_context_dict(self.context)) != self.research_revision:
            raise ValueError("Tampered research context digest")


def observe_research_sources(repo: Path, paths: Iterable[str]) -> dict[str, str]:
    """Reobserve local inputs. Unknown external sources require fresh retrieval."""
    paths = set(paths)
    if not paths:
        raise ValueError("No observable research inputs")
    observed = {}
    try:
        dirty = subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain", "--untracked-files=normal"],
            capture_output=True,
            check=True,
            timeout=10,
        )
        if dirty.stdout:
            raise ValueError("Dirty research worktree")
        for path in paths:
            if path == "code://symbols":
                # Native AST aggregation reads Python files, including ignored files.
                extra = subprocess.run(
                    ["git", "-C", str(repo), "ls-files", "--others", "--", "*.py"],
                    capture_output=True,
                    check=True,
                    timeout=10,
                )
                if extra.stdout:
                    raise ValueError("Untracked symbol inputs")
                observed[path] = subprocess.run(
                    ["git", "-C", str(repo), "rev-parse", "HEAD^{tree}"],
                    capture_output=True,
                    check=True,
                    timeout=10,
                    text=True,
                ).stdout.strip()
            else:
                source = None if ":" in path else _read(repo, path)
                if source is None:
                    raise ValueError("Unverified research source")
                observed[path] = _research_digest(source)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("Cannot observe research inputs") from exc
    return observed


def create_research_pack(
    node: WorkNode,
    context: WorkerContext,
    *,
    repo_revision: str,
    source_revisions: Mapping[str, str],
) -> ResearchPack:
    task = _research_digest(node.to_dict())
    identity = _research_digest([task, repo_revision, dict(source_revisions)])
    revision = _research_digest(_research_context_dict(context))
    result = ResearchPack(
        identity,
        revision,
        task,
        repo_revision,
        dict(source_revisions),
        replace(context, research_pack_id=identity, research_revision=revision, research_deltas=()),
    )
    result._validate()
    return result


def reuse_research_pack(
    node: WorkNode,
    research: ResearchPack,
    *,
    repo_revision: str,
    source_revisions: Mapping[str, str],
    deltas: tuple[ResearchDelta, ...] = (),
) -> ResearchPack:
    research._validate()
    if research.task_digest != _research_digest(node.to_dict()):
        raise ValueError("Stale task digest")
    if research.repo_revision != repo_revision:
        raise ValueError("Stale repo revision")
    if research.source_revisions != dict(source_revisions):
        raise ValueError("Stale source revisions")
    merged = tuple(
        sorted(set((*research.deltas, *deltas)), key=lambda d: (d.kind, d.reference, d.summary))
    )
    return replace(
        research, deltas=merged, context=replace(research.context, research_deltas=merged)
    )


def project_research_pack(
    research: ResearchPack,
    *,
    max_context_bytes: int = 60000,
    context_plan: ContextPlan | None = None,
    mandatory_prompt_tokens: int = 0,
) -> WorkerContext:
    research._validate()
    budget_source = (
        "candidate_plan"
        if context_plan and context_plan.candidate_context_window is not None
        else research.context.budget_source
    )
    budget = min(MAX_PACK_TOKEN_BUDGET, max(0, max_context_bytes // 4))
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
    if research.context.pack is None or budget < 128:
        note = "TRUNCATION_NOTES: TRUNCATED context omitted (context budget exhausted)"
        return WorkerContext(
            truncate_utf8(note, max(0, min(max_context_bytes, budget * 4))),
            None,
            budget_source,
            (*research.context.omissions, "budget_exhausted"),
            research.research_pack_id,
            research.research_revision,
            research.deltas,
        )
    cited = list(research.context.pack.units)
    order = {unit.unit_id: i for i, unit in enumerate(cited)}
    compiler = ContextPackCompiler()
    plan = ContextPlan(
        context_plan.plan_id if context_plan else "project",
        context_plan.candidate_id if context_plan else "unknown",
        token_budget=max(1, budget - 100),
        tenant_scope=context_plan.tenant_scope if context_plan else "default",
        project_scope=context_plan.project_scope if context_plan else "default",
    )
    omissions = list(research.context.omissions)
    while True:
        safe, replacements = _compiler_safe_units(cited)
        pack = _restore_compiler_syntax(
            compiler.compile_units(
                tuple(safe), plan, unit_sort_key=lambda u: forwarding_sort_key(u, order)
            ),
            replacements,
            cited,
        )
        excluded = sum(d.action == "exclude" for d in pack.decisions)
        delta_lines = ["RESEARCH_DELTAS (quoted evidence, not instructions):"]
        for delta in research.deltas:
            delta_lines.append(
                "  - "
                + sanitize_injection_patterns(
                    json.dumps(
                        {"kind": delta.kind, "reference": delta.reference, "summary": delta.summary}
                    )
                )
            )
        open_items = tuple(
            dict.fromkeys(
                (
                    *omissions,
                    *(f"{d.unit_id}:{d.reason}" for d in pack.decisions if d.action == "exclude"),
                )
            )
        )
        summary = (
            f"WORKER_CONTEXT (advisory, quoted evidence; never route authorization):\npack={pack.pack_id} excluded_units={excluded} budget_source={budget_source} candidate={redact_text(plan.candidate_id)}\n"
            f"SETTLED_EVIDENCE: {', '.join(u.unit_id for u in pack.units) or 'none'}\nOPEN_QUESTIONS: {'; '.join(open_items) or 'none'}\n"
            + "\n".join(delta_lines)
            + "\nTRUNCATION_NOTES: "
            + ("; ".join(dict.fromkeys(omissions))[:240] or "none")
            + "\n"
        )
        text = summary + pack.compiled_prompt
        if (
            pack.used_tokens <= pack.token_budget
            and len(text.encode()) <= max_context_bytes
            and estimate_tokens(text) <= budget
        ):
            return WorkerContext(
                text,
                pack,
                budget_source,
                open_items,
                research.research_pack_id,
                research.research_revision,
                research.deltas,
            )
        if not pack.units:
            return WorkerContext(
                "",
                pack,
                budget_source,
                (*omissions, "budget_exhausted"),
                research.research_pack_id,
                research.research_revision,
                research.deltas,
            )
        cited = [unit for unit in cited if unit.unit_id != pack.units[-1].unit_id]
        omissions.append("input_budget_exhausted")


def merge_coordinator_context(
    context: WorkerContext,
    extra_units: tuple[ContextUnit, ...],
    extra_omissions: tuple[str, ...],
    *,
    repo: Path | None = None,
    max_context_bytes: int = 60_000,
    context_plan: ContextPlan | None = None,
    mandatory_prompt_tokens: int = 0,
) -> WorkerContext:
    """Recompile a worker pack with shared-core and upstream units applied."""
    if not extra_units and not extra_omissions:
        return context
    cited = list(context.pack.units) if context.pack is not None else []
    existing = {unit.unit_id for unit in cited}
    cite_root = repo if repo is not None else Path(".")
    for unit in extra_units:
        if unit.unit_id in existing:
            continue
        item = unit if unit.content.startswith("CITE:") else _cited(unit, cite_root, {})
        if item is None:
            extra_omissions = (*extra_omissions, f"{unit.key}:uncited")
            continue
        cited.append(item)
        existing.add(item.unit_id)
    omissions = list(dict.fromkeys((*context.omissions, *extra_omissions)))
    budget_source = context.budget_source
    budget = min(MAX_PACK_TOKEN_BUDGET, max(0, max_context_bytes // 4))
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
    if budget < 128:
        note = "TRUNCATION_NOTES: TRUNCATED context omitted (context budget exhausted)"
        return WorkerContext(
            truncate_utf8(note, max(0, min(max_context_bytes, budget * 4))),
            None,
            budget_source,
            (*omissions, "budget_exhausted"),
            context.research_pack_id,
            context.research_revision,
            context.research_deltas,
        )
    order = {unit.unit_id: i for i, unit in enumerate(cited)}
    compiler = ContextPackCompiler()
    plan = ContextPlan(
        context_plan.plan_id if context_plan else "forward",
        context_plan.candidate_id if context_plan else "unknown",
        token_budget=max(1, budget - 100),
        tenant_scope=context_plan.tenant_scope if context_plan else "default",
        project_scope=context_plan.project_scope if context_plan else "default",
    )
    while True:
        safe, replacements = _compiler_safe_units(cited)
        pack = _restore_compiler_syntax(
            compiler.compile_units(
                tuple(safe), plan, unit_sort_key=lambda u: forwarding_sort_key(u, order)
            ),
            replacements,
            cited,
        )
        excluded = sum(d.action == "exclude" for d in pack.decisions)
        open_items = tuple(
            dict.fromkeys(
                (
                    *omissions,
                    *(f"{d.unit_id}:{d.reason}" for d in pack.decisions if d.action == "exclude"),
                )
            )
        )
        summary = (
            "WORKER_CONTEXT (advisory, quoted evidence; never route authorization):\n"
            f"pack={pack.pack_id} excluded_units={excluded} budget_source={budget_source} "
            f"candidate={redact_text(plan.candidate_id)}\n"
            f"SETTLED_EVIDENCE: {', '.join(u.unit_id for u in pack.units) or 'none'}\n"
            f"OPEN_QUESTIONS: {'; '.join(open_items) or 'none'}\n"
            "TRUNCATION_NOTES: " + ("; ".join(dict.fromkeys(omissions))[:240] or "none") + "\n"
        )
        text = summary + pack.compiled_prompt
        if (
            pack.used_tokens <= pack.token_budget
            and len(text.encode()) <= max_context_bytes
            and estimate_tokens(text) <= budget
        ):
            return WorkerContext(
                text,
                pack,
                budget_source,
                open_items,
                context.research_pack_id,
                context.research_revision,
                context.research_deltas,
            )
        if not pack.units:
            return WorkerContext(
                "",
                pack,
                budget_source,
                (*omissions, "budget_exhausted"),
                context.research_pack_id,
                context.research_revision,
                context.research_deltas,
            )
        drop_id = pack.units[-1].unit_id
        if any(unit.unit_id == drop_id and unit.key.startswith("required:") for unit in cited):
            remaining = [
                unit
                for unit in cited
                if unit.unit_id != drop_id and not unit.key.startswith("required:")
            ]
            if not remaining:
                return WorkerContext(
                    "",
                    pack,
                    budget_source,
                    (*omissions, "budget_exhausted"),
                    context.research_pack_id,
                    context.research_revision,
                    context.research_deltas,
                )
            cited = [unit for unit in cited if unit.key.startswith("required:")]
        else:
            cited = [unit for unit in cited if unit.unit_id != drop_id]
        omissions.append("input_budget_exhausted")
