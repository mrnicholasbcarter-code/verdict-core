"""On-disk Core metadata store and refresh job."""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import cached_property, lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Any

from verdict.metadata.mapping import IdentityMap, load_identity_map
from verdict.metadata.records import (
    DROP_MAP_TARGET_MISSING,
    DROP_REQUIRED_UNKNOWN,
    DROP_STALE,
    DROP_UNMAPPED,
    METADATA_SCHEMA_VERSION,
    SOURCE_ARENA_ELO,
    SOURCE_ARTIFICIAL_ANALYSIS,
    SOURCE_BFCL,
    SOURCE_LITELLM,
    SOURCE_MODELS_DEV,
    SOURCE_MODELS_DEV_MODELS,
    SOURCE_OPEN_LLM,
    SOURCE_OPENROUTER_AA,
    FieldConflict,
    FieldProvenance,
    LeafJoin,
    MetadataDrop,
    MetadataLookup,
    ModelMetadataError,
    ModelMetadataRecord,
    SourceStatus,
    _iso,
    resolve_required_name,
)
from verdict.metadata.sources import (
    AA_FIELD_MAP,
    ARENA_FIELD_MAP,
    BFCL_FIELD_MAP,
    LITELLM_URL,
    MODELS_DEV_API_URL,
    MODELS_DEV_MODELS_URL,
    OPEN_LLM_FIELD_MAP,
    OPENROUTER_MODELS_URL,
    FetchedDocument,
    FixtureTransport,
    HttpxJsonTransport,
    JsonTransport,
    apply_openrouter_aa_scores,
    apply_soft_scores,
    fetch_openrouter_models_pages,
    merge_litellm_secondary,
    parse_litellm,
    parse_models_dev_api,
    parse_models_dev_models,
    parse_openrouter_aa_scores,
    parse_soft_score_table,
    skipped_p1,
)


def default_store_path() -> Path:
    from verdict.paths import verdict_home

    return verdict_home() / "model-metadata.json"


@dataclass(frozen=True)
class MetadataSnapshot:
    """Persisted store: records, source statuses, mapping summary, named drops."""

    schema_version: str
    refreshed_at: str
    sources: Mapping[str, SourceStatus]
    records: tuple[ModelMetadataRecord, ...]
    mapping: Mapping[str, Any] = field(default_factory=dict)
    drops: tuple[MetadataDrop, ...] = ()
    conflicts: tuple[FieldConflict, ...] = ()

    def __post_init__(self) -> None:
        if self.schema_version != METADATA_SCHEMA_VERSION:
            raise ModelMetadataError("schema_version must be '1'")
        by_id = [item.id for item in self.records]
        if len(by_id) != len(set(by_id)):
            raise ModelMetadataError("snapshot records must have unique ids")
        # Wrap mutable dicts in MappingProxyType so the frozen snapshot cannot
        # be mutated by callers, including those that share the lru_cache copy.
        # dict() copies the input so a live dict passed by the caller cannot
        # be mutated through the proxy after construction.
        object.__setattr__(self, "sources", MappingProxyType(dict(self.sources)))
        object.__setattr__(self, "mapping", MappingProxyType(dict(self.mapping)))

    def record_by_id(self, models_dev_id: str) -> ModelMetadataRecord | None:
        return self._records_by_id.get(models_dev_id)

    def index_omniroute(self) -> dict[str, ModelMetadataRecord]:
        index: dict[str, ModelMetadataRecord] = {}
        for item in self.records:
            index[item.id] = item
            for omni_id in item.omniroute_ids:
                index[omni_id] = item
        return index

    # Lookup indexes, built once per snapshot: records are an immutable tuple.
    @cached_property
    def _records_by_id(self) -> dict[str, ModelMetadataRecord]:
        index: dict[str, ModelMetadataRecord] = {}
        for item in self.records:
            index.setdefault(item.id, item)
        return index

    @cached_property
    def _omniroute_index(self) -> dict[str, ModelMetadataRecord]:
        return self.index_omniroute()

    @cached_property
    def _normalized_leaf_index(self) -> dict[str, ModelMetadataRecord | tuple[str, ...]]:
        return all_records_normalized_leaf_index(self)

    @cached_property
    def _ns_normalized_leaf_index(self) -> dict[tuple[str, str], tuple[ModelMetadataRecord, ...]]:
        grouped: dict[tuple[str, str], list[ModelMetadataRecord]] = {}
        for item in self.records:
            ns = _namespace_prefix(item.id)
            norm = _normalize_leaf_version(model_id_leaf(item.id))
            grouped.setdefault((ns, norm), []).append(item)
        return {key: tuple(sorted(items, key=lambda r: r.id)) for key, items in grouped.items()}

    def is_stale(self, now: datetime, max_age: timedelta) -> bool:
        refreshed = datetime.fromisoformat(self.refreshed_at.replace("Z", "+00:00"))
        return now - refreshed > max_age

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "refreshed_at": self.refreshed_at,
            "sources": {name: status.to_dict() for name, status in sorted(self.sources.items())},
            "records": [item.to_dict() for item in self.records],
        }
        if self.mapping:
            payload["mapping"] = dict(self.mapping)
        if self.drops:
            payload["drops"] = [item.to_dict() for item in self.drops]
        if self.conflicts:
            payload["conflicts"] = [item.to_dict() for item in self.conflicts]
        return payload

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> MetadataSnapshot:
        if not isinstance(value, Mapping):
            raise ModelMetadataError("snapshot must be an object")
        sources_raw = value.get("sources") or {}
        if not isinstance(sources_raw, Mapping):
            raise ModelMetadataError("sources must be an object")
        records_raw = value.get("records") or []
        if not isinstance(records_raw, list):
            raise ModelMetadataError("records must be an array")
        drops_raw = value.get("drops") or []
        conflicts_raw = value.get("conflicts") or []
        mapping_raw = value.get("mapping") or {}
        if not isinstance(mapping_raw, Mapping):
            raise ModelMetadataError("mapping must be an object")
        mapping = {str(key): mapping_raw[key] for key in mapping_raw}
        sources = {
            str(name): SourceStatus.from_dict(status) if isinstance(status, Mapping) else status
            for name, status in sources_raw.items()
        }
        return cls(
            schema_version=str(value.get("schema_version", "")),
            refreshed_at=str(value.get("refreshed_at", "")),
            sources=sources,
            records=tuple(ModelMetadataRecord.from_dict(item) for item in records_raw),
            mapping=dict(mapping),
            drops=tuple(MetadataDrop.from_dict(item) for item in drops_raw),
            conflicts=tuple(
                FieldConflict(
                    id=str(item["id"]),
                    field=str(item["field"]),
                    primary_source=str(item["primary_source"]),
                    secondary_source=str(item["secondary_source"]),
                    detail=item.get("detail"),
                )
                for item in conflicts_raw
                if isinstance(item, Mapping)
            ),
        )


@lru_cache(maxsize=4)
def _load_store_cached(resolved: Path, mtime_ns: int) -> MetadataSnapshot:
    """Deserialize a store snapshot; keyed on (path, mtime_ns) so a changed
    file is reloaded automatically while repeated calls to the same unmodified
    file skip the ~1.4s deserialization cost."""
    document = json.loads(resolved.read_text(encoding="utf-8"))
    return MetadataSnapshot.from_dict(document)


def load_store(path: Path | str | None = None) -> MetadataSnapshot:
    resolved = Path(path) if path is not None else default_store_path()
    mtime_ns = resolved.stat().st_mtime_ns  # raises OSError when missing
    return _load_store_cached(resolved, mtime_ns)


def save_store(
    snapshot: MetadataSnapshot, path: Path | str | None = None, *, _lock_held: bool = False
) -> Path:
    resolved = Path(path) if path is not None else default_store_path()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    if _lock_held:
        _save_store_unlocked(snapshot, resolved)
    else:
        with _store_lock(resolved):
            _save_store_unlocked(snapshot, resolved)
    return resolved


@contextmanager
def _store_lock(path: Path) -> Iterator[None]:
    """Serialize atomic read/merge/write transactions for one metadata file."""
    import fcntl

    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f".{path.name}.lock")
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def _save_store_unlocked(snapshot: MetadataSnapshot, resolved: Path) -> None:
    payload = json.dumps(snapshot.to_dict(), indent=2, sort_keys=True) + "\n"
    fd, temporary = tempfile.mkstemp(prefix=f".{resolved.name}.", dir=resolved.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, resolved)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def model_id_leaf(model_id: str) -> str:
    """Return the leaf segment after the last ``/``, or the full id if unscoped."""
    key = model_id.strip()
    if "/" not in key:
        return key
    return key.rsplit("/", 1)[-1]


def _record_from_models_json(record: ModelMetadataRecord) -> bool:
    """True when at least one cap cites models.dev models.json provenance."""
    for name in (
        "tools",
        "vision",
        "structured",
        "streaming",
        "reasoning",
        "attachment",
        "context",
        "max_input",
        "max_output",
        "input_cost_per_million",
        "output_cost_per_million",
    ):
        item = record.caps.field(name)
        if item is not None and item.provenance.source == SOURCE_MODELS_DEV_MODELS:
            return True
    return False


def _normalize_leaf_version(leaf: str) -> str:
    """Normalise version separators: replace digit-dash-digit with digit-dot-digit.

    ``claude-opus-5-5`` → ``claude-opus-5.5``.  A bare ``5`` at the end or
    alpha-dash-digit is left unchanged so ``claude-fable-5`` stays as-is.
    """
    return re.sub(r"(?<=\d)-(?=\d)", ".", leaf)


_PROVIDER_ALIAS_GROUPS: tuple[tuple[str, ...], ...] = (
    ("mistral/", "mistralai/"),
    ("alibaba/", "qwen/"),
    ("xai/", "x-ai/"),
    ("zhipuai/", "z-ai/"),
)
_PROVIDER_ALIASES: dict[str, tuple[str, ...]] = {
    ns: tuple(alias for alias in group if alias != ns)
    for group in _PROVIDER_ALIAS_GROUPS
    for ns in group
}


def _namespace_prefix(model_id: str) -> str:
    """Return the ``provider/`` prefix (including trailing ``/``), or ``""``."""
    slash = model_id.rfind("/")
    return model_id[: slash + 1] if slash >= 0 else ""


def _same_vendor_namespaces(provider_ns: str) -> tuple[str, ...]:
    """Return ``provider_ns`` followed by its exact vendor-alias namespaces."""
    return (provider_ns, *_PROVIDER_ALIASES.get(provider_ns, ()))


def _exact_score_twins(
    snapshot: MetadataSnapshot, record: ModelMetadataRecord
) -> list[ModelMetadataRecord]:
    """Return exact same-vendor normalized-leaf twins for a models.json base.

    Uses the per-snapshot ``(namespace_prefix, norm_leaf)`` index so dash→dot,
    dot→dash, and mixed-separator twins are found symmetrically in O(1) per
    vendor namespace with zero cross-vendor leakage.
    """
    if not _record_from_models_json(record):
        return []
    norm_leaf = _normalize_leaf_version(model_id_leaf(record.id))
    provider_ns = _namespace_prefix(record.id)
    ns_index = snapshot._ns_normalized_leaf_index
    twins: list[ModelMetadataRecord] = []
    seen = {record.id}
    for ns in _same_vendor_namespaces(provider_ns):
        for twin in ns_index.get((ns, norm_leaf), ()):
            if twin.id in seen:
                continue
            seen.add(twin.id)
            twins.append(twin)
    return twins


def _merge_twin_scores(
    record: ModelMetadataRecord, twins: Sequence[ModelMetadataRecord]
) -> ModelMetadataRecord:
    """Fill missing scores on ``record`` from exact twin records without touching caps.

    Uses ``is None`` so a real ``0.0`` score on ``record`` (or an earlier twin)
    is never overwritten by a later twin.
    """
    if not twins:
        return record
    from dataclasses import replace as _replace

    from verdict.metadata.records import SCORE_FIELDS

    updates: dict[str, Any] = {}
    for name in SCORE_FIELDS:
        if getattr(record.scores, name) is not None:
            continue
        for twin in twins:
            candidate = getattr(twin.scores, name)
            if candidate is not None:
                updates[name] = candidate
                break
    if not updates:
        return record
    return _replace(record, scores=_replace(record.scores, **updates))


def all_records_normalized_leaf_index(
    snapshot: MetadataSnapshot,
) -> dict[str, ModelMetadataRecord | tuple[str, ...]]:
    """Index models.json records by their normalised leaf.

    Only models.json records are indexed (via :func:`_record_from_models_json`).
    This prevents provider-mirror api.json rows from creating spurious ambiguity
    when several providers carry the same model.

    Normalised leaf = :func:`_normalize_leaf_version` applied to the raw leaf.

    Disambiguation algorithm:

    1. Group records by provider namespace (the ``{provider}/`` prefix).
    2. Within each provider: collapse dash/dot spelling twins to one record,
       preferring the dash form (raw leaf ≠ normalised leaf) so that
       ``lookup_omniroute_id``'s score-merge path fires and capability facts
       from the models.json record are never lost.  If the within-provider set
       cannot be reduced to one candidate it contributes all its records to the
       ambiguous pool.
    3. If exactly one provider yields a candidate → use it.
    4. Otherwise (multiple providers or an unresolvable within-provider conflict)
       the leaf is ambiguous: a sorted tuple of competing ids is stored and
       ``lookup_omniroute_id`` will produce a named drop.
    """
    by_norm: dict[str, dict[str, list[ModelMetadataRecord]]] = {}
    for item in snapshot.records:
        if not _record_from_models_json(item):
            continue
        norm = _normalize_leaf_version(model_id_leaf(item.id))
        slash = item.id.rfind("/")
        ns = item.id[: slash + 1] if slash >= 0 else ""
        by_norm.setdefault(norm, {}).setdefault(ns, []).append(item)

    index: dict[str, ModelMetadataRecord | tuple[str, ...]] = {}
    for norm_leaf, by_ns in by_norm.items():
        # Step 1-2: collapse within each provider to one candidate.
        candidates: list[ModelMetadataRecord] = []
        for ns_records in by_ns.values():
            if len(ns_records) == 1:
                candidates.append(ns_records[0])
            else:
                # Both dash and dot forms exist within this provider.
                # Prefer the dash form so that scores are merged from the dot
                # twin without overwriting capability facts.
                dash = [r for r in ns_records if model_id_leaf(r.id) != norm_leaf]
                if len(dash) == 1:
                    candidates.append(dash[0])
                else:
                    # Genuinely ambiguous within this provider.
                    candidates.extend(ns_records)

        # Step 3-4: unique provider → use its candidate; multiple → ambiguous.
        if len(candidates) == 1:
            index[norm_leaf] = candidates[0]
        else:
            index[norm_leaf] = tuple(sorted(r.id for r in candidates))
    return index


def lookup_omniroute_id(
    snapshot: MetadataSnapshot,
    omniroute_id: str,
    *,
    required: Sequence[str] = (),
    identity_map: IdentityMap | None = None,
    now: datetime | None = None,
    max_age: timedelta | None = None,
) -> MetadataLookup:
    """Resolve an OmniRoute inventory id against Core's store.

    Join order:

    1. Explicit identity map (``identity_map.models_dev_id_for``).
    2. Exact ``_omniroute_index`` hit (record carries this id as an
       ``omniroute_id``).

    For steps 1-2: if the resolved target has a models.json twin with the same
    normalised leaf in the same provider namespace or an exact vendor-alias
    namespace (``_PROVIDER_ALIASES``), the models.json record is used as the
    base and only scores from the twin are merged in.

    3. Normalised-leaf index (models.json records only): strip provider prefix,
       replace digit-dash-digit with digit-dot-digit, then match a unique
       models.json record.  If that record has a same-namespace dot twin or an
       exact vendor-alias twin, missing scores from the twin are merged in
       while capability facts are preserved from the models.json record.
       Ambiguous normalised leaves are named drops (never an arbitrary pick).

    Join provenance is recorded in ``MetadataLookup.join``: ``"explicit"`` for
    steps 1-2, ``"leaf"`` for step 3.

    Unmapped and required-unknown are named drops for the later capability
    gate.  This function does not admit work and does not consult OmniRoute
    metadata.
    """
    if not isinstance(omniroute_id, str) or not omniroute_id.strip():
        raise ModelMetadataError("omniroute_id must be non-empty")
    key = omniroute_id.strip()
    if max_age is not None:
        clock = now or datetime.now(timezone.utc)
        if snapshot.is_stale(clock, max_age):
            return MetadataLookup(
                omniroute_id=key,
                record=None,
                drop=MetadataDrop(
                    omniroute_id=key,
                    reason=DROP_STALE,
                    detail=f"store refreshed_at {snapshot.refreshed_at} exceeds max_age",
                ),
            )

    index = snapshot._omniroute_index
    join: LeafJoin | None = None
    models_dev_id = identity_map.models_dev_id_for(key) if identity_map is not None else None
    if models_dev_id is not None:
        join = "explicit"
    if models_dev_id is None and key in index:
        models_dev_id = index[key].id
        join = "explicit"
    swapped_twins: list[ModelMetadataRecord] = []
    # Explicit-path capability guard: if the explicit target is not itself a
    # models.json record and has a unique models.json twin with the same
    # normalised leaf in the same provider namespace or an exact vendor-alias
    # namespace, swap that models.json record in as the base so that capability
    # facts are never lost to the api.json twin.  Unrelated providers sharing
    # the normalised leaf never block this lookup (while leaf joins remain
    # fail-closed via _normalized_leaf_index).
    if join == "explicit" and models_dev_id is not None:
        _original_rec = snapshot.record_by_id(models_dev_id)
        if _original_rec is not None and not _record_from_models_json(_original_rec):
            _xnorm = _normalize_leaf_version(model_id_leaf(models_dev_id))
            _xns = _namespace_prefix(models_dev_id)
            _ns_index = snapshot._ns_normalized_leaf_index
            _same_vendor_mj = [
                cand
                for ns in _same_vendor_namespaces(_xns)
                for cand in _ns_index.get((ns, _xnorm), ())
                if cand.id != models_dev_id and _record_from_models_json(cand)
            ]
            if len(_same_vendor_mj) == 1:
                swapped_twins.append(_original_rec)
                models_dev_id = _same_vendor_mj[0].id
    if models_dev_id is None:
        # Step 3: normalised-leaf index (models.json records only).
        leaf = model_id_leaf(key)
        norm_leaf = _normalize_leaf_version(leaf)
        norm_hit = snapshot._normalized_leaf_index.get(norm_leaf)
        if isinstance(norm_hit, ModelMetadataRecord):
            # Unique models.json record found.  Capability facts stay with the
            # models.json record; scores from any same-namespace dot twin or
            # exact vendor-alias twin are merged below.
            models_dev_id = norm_hit.id
            join = "leaf"
        elif isinstance(norm_hit, tuple):
            return MetadataLookup(
                omniroute_id=key,
                record=None,
                drop=MetadataDrop(
                    omniroute_id=key,
                    reason=DROP_UNMAPPED,
                    detail=(
                        f"ambiguous normalised leaf {norm_leaf!r} across store records: "
                        + ", ".join(norm_hit)
                    ),
                ),
            )
        else:
            return MetadataLookup(
                omniroute_id=key,
                record=None,
                drop=MetadataDrop(
                    omniroute_id=key,
                    reason=DROP_UNMAPPED,
                    detail=(
                        "no explicit OmniRoute→models.dev map, no identity match, "
                        "and no unique normalised leaf in store"
                    ),
                ),
            )
    record = snapshot.record_by_id(models_dev_id)
    if record is None:
        return MetadataLookup(
            omniroute_id=key,
            record=None,
            drop=MetadataDrop(
                omniroute_id=key,
                reason=DROP_MAP_TARGET_MISSING,
                detail=f"mapped to {models_dev_id} which is absent from the Core store",
            ),
            join=join,
        )
    # Merge scores from exact same-vendor twins (same-namespace dot twin and
    # exact provider-alias twins) while preserving capability facts from the
    # models.json base record.
    twins: list[ModelMetadataRecord] = []
    seen_ids = {record.id}
    for twin in (*swapped_twins, *_exact_score_twins(snapshot, record)):
        if twin.id not in seen_ids:
            seen_ids.add(twin.id)
            twins.append(twin)
    record = _merge_twin_scores(record, twins)
    missing = []
    for name in required:
        field_name = resolve_required_name(name)
        if record.caps.field(field_name) is None:
            missing.append(field_name)
    if missing:
        return MetadataLookup(
            omniroute_id=key,
            record=record,
            drop=MetadataDrop(
                omniroute_id=key,
                reason=DROP_REQUIRED_UNKNOWN,
                detail="required capability field was not fetched",
                missing_fields=tuple(missing),
            ),
            join=join,
        )
    return MetadataLookup(omniroute_id=key, record=record, drop=None, join=join)


def _fetch(transport: JsonTransport, url: str) -> tuple[FetchedDocument | None, SourceStatus]:
    try:
        document = transport.get_json(url)
    except Exception as exc:
        return None, SourceStatus(
            source=url, status="error", url=url, reason=f"{type(exc).__name__}: {exc}"
        )
    return document, SourceStatus(
        source=url,
        status="ok",
        url=document.url,
        fetched_at=document.fetched_at,
        version=document.version,
    )


def refresh_metadata(
    *,
    transport: JsonTransport | None = None,
    identity_map: IdentityMap | None = None,
    mapping_path: Path | str | None = None,
    store_path: Path | str | None = None,
    models_dev_api_url: str = MODELS_DEV_API_URL,
    models_dev_models_url: str = MODELS_DEV_MODELS_URL,
    litellm_url: str = LITELLM_URL,
    p1_payloads: Mapping[str, Any] | None = None,
    include_p1: bool = False,
    now: datetime | None = None,
    persist: bool = True,
) -> MetadataSnapshot:
    """Fetch P0 sources, normalize, join the explicit map, and persist the store."""
    clock = now or datetime.now(timezone.utc)
    fetched_at = _iso(clock)
    transport = transport or HttpxJsonTransport(clock=lambda: clock)
    identity_map = identity_map or load_identity_map(mapping_path)
    sources: dict[str, SourceStatus] = {}
    records: dict[str, ModelMetadataRecord] = {}

    # Fetch api.json first, then models.json so models.json wins on id overlap
    # (models.json canonical join: models.json is the canonical capability join target).
    api_doc, api_status = _fetch(transport, models_dev_api_url)
    if api_doc is not None:
        parsed_api = parse_models_dev_api(
            api_doc.data,
            provenance=FieldProvenance(
                source=SOURCE_MODELS_DEV, fetched_at=api_doc.fetched_at, version=api_doc.version
            ),
        )
        records.update(parsed_api)
        sources[SOURCE_MODELS_DEV] = SourceStatus(
            source=SOURCE_MODELS_DEV,
            status="ok",
            url=api_doc.url,
            fetched_at=api_doc.fetched_at,
            version=api_doc.version,
            record_count=len(parsed_api),
        )
    else:
        sources[SOURCE_MODELS_DEV] = SourceStatus(
            source=SOURCE_MODELS_DEV,
            status=api_status.status,
            url=models_dev_api_url,
            reason=api_status.reason,
        )

    models_doc, models_status = _fetch(transport, models_dev_models_url)
    if models_doc is not None:
        parsed = parse_models_dev_models(
            models_doc.data,
            provenance=FieldProvenance(
                source=SOURCE_MODELS_DEV_MODELS,
                fetched_at=models_doc.fetched_at,
                version=models_doc.version,
            ),
        )
        records.update(parsed)
        sources[SOURCE_MODELS_DEV_MODELS] = SourceStatus(
            source=SOURCE_MODELS_DEV_MODELS,
            status="ok",
            url=models_doc.url,
            fetched_at=models_doc.fetched_at,
            version=models_doc.version,
            record_count=len(parsed),
        )
    else:
        sources[SOURCE_MODELS_DEV_MODELS] = SourceStatus(
            source=SOURCE_MODELS_DEV_MODELS,
            status=models_status.status,
            url=models_dev_models_url,
            reason=models_status.reason,
        )

    if (
        SOURCE_MODELS_DEV not in sources or sources[SOURCE_MODELS_DEV].status != "ok"
    ) and not records:
        raise ModelMetadataError("models.dev primary fetch failed and no records were produced")

    litellm_doc, litellm_status = _fetch(transport, litellm_url)
    conflicts: list[FieldConflict] = []
    if litellm_doc is not None:
        litellm_records = parse_litellm(
            litellm_doc.data,
            provenance=FieldProvenance(
                source=SOURCE_LITELLM,
                fetched_at=litellm_doc.fetched_at,
                version=litellm_doc.version,
            ),
        )
        raw_conflicts = merge_litellm_secondary(records, litellm_records)
        conflicts = [
            FieldConflict(
                id=model_id,
                field=field_name,
                primary_source=SOURCE_MODELS_DEV,
                secondary_source=SOURCE_LITELLM,
                detail="models.dev value kept; LiteLLM differed",
            )
            for model_id, field_name in raw_conflicts
        ]
        sources[SOURCE_LITELLM] = SourceStatus(
            source=SOURCE_LITELLM,
            status="ok",
            url=litellm_doc.url,
            fetched_at=litellm_doc.fetched_at,
            version=litellm_doc.version,
            record_count=len(litellm_records),
        )
    else:
        sources[SOURCE_LITELLM] = SourceStatus(
            source=SOURCE_LITELLM,
            status=litellm_status.status,
            url=litellm_url,
            reason=litellm_status.reason,
        )

    p1_payloads = dict(p1_payloads or {})
    p1_specs = (
        (SOURCE_ARTIFICIAL_ANALYSIS, AA_FIELD_MAP),
        (SOURCE_ARENA_ELO, ARENA_FIELD_MAP),
        (SOURCE_OPEN_LLM, OPEN_LLM_FIELD_MAP),
        (SOURCE_BFCL, BFCL_FIELD_MAP),
    )
    for source, field_map in p1_specs:
        payload = p1_payloads.get(source)
        if payload is None:
            sources[source] = skipped_p1(source)
            continue
        parsed_scores = parse_soft_score_table(
            payload,
            source=source,
            provenance=FieldProvenance(source=source, fetched_at=fetched_at, version="fixture"),
            field_map=field_map,
        )
        applied = apply_soft_scores(records, parsed_scores)
        sources[source] = SourceStatus(
            source=source,
            status="ok",
            fetched_at=fetched_at,
            version="fixture",
            record_count=applied,
            reason="stored only for ids that exactly match a models.dev record",
        )

    # Live OpenRouter /models AA mirror (unauthenticated). Opt-in via include_p1.
    # Fixture override: p1_payloads[SOURCE_OPENROUTER_AA] may supply a /models page
    # object or a list of model rows (tests). P1 failure must not undo P0 persist.
    if include_p1:
        or_fixture = p1_payloads.get(SOURCE_OPENROUTER_AA)
        try:
            if or_fixture is not None:
                if isinstance(or_fixture, Mapping) and isinstance(or_fixture.get("data"), list):
                    or_rows = list(or_fixture["data"])
                elif isinstance(or_fixture, list):
                    or_rows = list(or_fixture)
                else:
                    raise ModelMetadataError(
                        "openrouter fixture must be a /models object or a list of rows"
                    )
                or_status = SourceStatus(
                    source=SOURCE_OPENROUTER_AA,
                    status="ok",
                    url=OPENROUTER_MODELS_URL,
                    fetched_at=fetched_at,
                    version="fixture",
                    reason=("fixture: Artificial Analysis indices mirrored via OpenRouter /models"),
                )
            else:
                or_rows, or_status = fetch_openrouter_models_pages(transport)
            attachments = parse_openrouter_aa_scores(
                or_rows, fetched_at=or_status.fetched_at or fetched_at, version=or_status.version
            )
            applied = apply_openrouter_aa_scores(records, attachments)
            sources[SOURCE_OPENROUTER_AA] = SourceStatus(
                source=SOURCE_OPENROUTER_AA,
                status=or_status.status,
                url=or_status.url or OPENROUTER_MODELS_URL,
                fetched_at=or_status.fetched_at or fetched_at,
                version=or_status.version,
                reason=or_status.reason,
                record_count=applied,
            )
        except Exception as exc:
            sources[SOURCE_OPENROUTER_AA] = SourceStatus(
                source=SOURCE_OPENROUTER_AA,
                status="error",
                url=OPENROUTER_MODELS_URL,
                reason=f"{type(exc).__name__}: {exc}",
            )
    elif SOURCE_OPENROUTER_AA not in sources:
        sources[SOURCE_OPENROUTER_AA] = SourceStatus(
            source=SOURCE_OPENROUTER_AA,
            status="skipped",
            reason="pass --include-p1 to fetch OpenRouter /models AA mirror (unauthenticated)",
        )

    map_drops: list[MetadataDrop] = []
    for omni_id, models_dev_id in identity_map.omniroute_to_models_dev.items():
        target = records.get(models_dev_id)
        if target is None:
            map_drops.append(
                MetadataDrop(
                    omniroute_id=omni_id,
                    reason=DROP_MAP_TARGET_MISSING,
                    detail=f"map target {models_dev_id} was not present in fetched models.dev data",
                )
            )
            continue
        records[models_dev_id] = target.with_omniroute_ids((omni_id,))

    ordered = tuple(sorted(records.values(), key=lambda item: item.id))
    resolved_store = Path(store_path) if store_path is not None else default_store_path()
    with _store_lock(resolved_store) if persist else nullcontext():
        # Hold the same lock as manual save_store calls from the last-good read
        # through atomic replacement, so an in-flight refresh cannot win over a
        # newer manual write.
        prior: MetadataSnapshot | None = None
        if persist:
            try:
                prior = load_store(resolved_store)
            except (OSError, json.JSONDecodeError, ModelMetadataError):
                prior = None
        if prior is not None:
            ordered = _retain_failed_source_fields(ordered, prior, sources)
            ordered = _carry_forward_skipped_source_fields(ordered, prior, sources)
        snapshot = MetadataSnapshot(
            schema_version=METADATA_SCHEMA_VERSION,
            refreshed_at=fetched_at,
            sources=sources,
            records=ordered,
            mapping=identity_map.to_summary(),
            drops=tuple(map_drops),
            conflicts=tuple(conflicts),
        )
        if persist:
            save_store(snapshot, resolved_store, _lock_held=True)
    return snapshot


def _retain_failed_source_fields(
    current: tuple[ModelMetadataRecord, ...],
    previous: MetadataSnapshot,
    sources: Mapping[str, SourceStatus],
) -> tuple[ModelMetadataRecord, ...]:
    """Retain last-good fields after incomplete or out-of-order source results."""
    from dataclasses import replace

    from verdict.metadata.records import CAP_FIELDS, SCORE_FIELDS

    incomplete = {
        name
        for name, status in sources.items()
        if status.status == "error" or (status.reason or "").startswith("partial:")
    }
    if not incomplete:
        return current
    prior_by_id = {record.id: record for record in previous.records}
    merged: list[ModelMetadataRecord] = []
    for record in current:
        old = prior_by_id.get(record.id)
        if old is None:
            merged.append(record)
            continue
        caps: dict[str, Any] = {}
        scores: dict[str, Any] = {}
        for field_name in CAP_FIELDS:
            new_field = record.caps.field(field_name)
            old_field = old.caps.field(field_name)
            if old_field is not None and (
                (new_field is None and old_field.provenance.source in incomplete)
                or _field_is_newer(old_field, new_field)
            ):
                caps[field_name] = old_field
        for field_name in SCORE_FIELDS:
            new_field = getattr(record.scores, field_name)
            old_field = getattr(old.scores, field_name)
            if old_field is not None and (
                (new_field is None and old_field.provenance.source in incomplete)
                or _field_is_newer(old_field, new_field)
            ):
                scores[field_name] = old_field
        merged.append(
            replace(
                record,
                caps=replace(record.caps, **caps) if caps else record.caps,
                scores=replace(record.scores, **scores) if scores else record.scores,
            )
        )
    return tuple(merged)


def _carry_forward_skipped_source_fields(
    current: tuple[ModelMetadataRecord, ...],
    previous: MetadataSnapshot,
    sources: dict[str, SourceStatus],
) -> tuple[ModelMetadataRecord, ...]:
    """Keep the stored values of every source this refresh skipped (#1300).

    A skipped source (for example the OpenRouter AA mirror without
    ``--include-p1``) fetched nothing, so it is no evidence that its stored
    values are gone. Each value it wrote earlier is carried forward unchanged,
    with its original provenance and ``fetched_at``: the readers' freshness
    rules (ADR-051's 12 hours for planner ratings) still decide whether it
    counts. The skipped source's reason says how much was carried forward.
    """
    from dataclasses import replace

    from verdict.metadata.records import CAP_FIELDS, SCORE_FIELDS

    skipped = {name for name, status in sources.items() if status.status == "skipped"}
    if not skipped:
        return current
    prior_by_id = {record.id: record for record in previous.records}
    carried_values: dict[str, int] = {}
    carried_records: dict[str, set[str]] = {}

    def carry(new_field: Any, old_field: Any, record_id: str) -> bool:
        if new_field is not None or old_field is None:
            return False
        source = old_field.provenance.source
        if source not in skipped:
            return False
        carried_values[source] = carried_values.get(source, 0) + 1
        carried_records.setdefault(source, set()).add(record_id)
        return True

    merged: list[ModelMetadataRecord] = []
    for record in current:
        old = prior_by_id.get(record.id)
        if old is None:
            merged.append(record)
            continue
        caps = {
            name: old.caps.field(name)
            for name in CAP_FIELDS
            if carry(record.caps.field(name), old.caps.field(name), record.id)
        }
        scores = {
            name: getattr(old.scores, name)
            for name in SCORE_FIELDS
            if carry(getattr(record.scores, name), getattr(old.scores, name), record.id)
        }
        merged.append(
            replace(
                record,
                caps=replace(record.caps, **caps) if caps else record.caps,
                scores=replace(record.scores, **scores) if scores else record.scores,
            )
        )
    for source, count in carried_values.items():
        status = sources[source]
        note = (
            f"carried forward {count} value(s) on {len(carried_records[source])} record(s) "
            "from the previous store with their original fetched_at"
        )
        sources[source] = replace(
            status, reason=f"{status.reason}; {note}" if status.reason else note
        )
    return tuple(merged)


def _field_is_newer(previous: Any, current: Any) -> bool:
    if current is None:
        return False
    previous_at = previous.provenance.fetched_at
    current_at = current.provenance.fetched_at
    if not previous_at or not current_at:
        return False
    try:
        previous_time = datetime.fromisoformat(previous_at.replace("Z", "+00:00"))
        current_time = datetime.fromisoformat(current_at.replace("Z", "+00:00"))
        if previous_time.tzinfo is None or current_time.tzinfo is None:
            return False
        return previous_time > current_time
    except ValueError:
        return False


def file_transport(
    *,
    models_dev_api: Any | None = None,
    models_dev_models: Any | None = None,
    litellm: Any | None = None,
    fetched_at: str,
    models_dev_api_url: str = MODELS_DEV_API_URL,
    models_dev_models_url: str = MODELS_DEV_MODELS_URL,
    litellm_url: str = LITELLM_URL,
) -> FixtureTransport:
    payloads: dict[str, Any] = {}
    if models_dev_api is not None:
        payloads[models_dev_api_url] = models_dev_api
    if models_dev_models is not None:
        payloads[models_dev_models_url] = models_dev_models
    if litellm is not None:
        payloads[litellm_url] = litellm
    return FixtureTransport(payloads=payloads, fetched_at=fetched_at, version="fixture")
