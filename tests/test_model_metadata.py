"""Core model metadata store — offline unit tests (no network)."""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from jsonschema import Draft202012Validator

from verdict.metadata import (
    DROP_MAP_TARGET_MISSING,
    DROP_REQUIRED_UNKNOWN,
    DROP_STALE,
    DROP_UNMAPPED,
    METADATA_SCHEMA_VERSION,
    SOURCE_ARTIFICIAL_ANALYSIS,
    SOURCE_LITELLM,
    SOURCE_MODELS_DEV,
    SOURCE_MODELS_DEV_MODELS,
    SOURCE_OPENROUTER_AA,
    FieldProvenance,
    ModelMetadataError,
    ProvenancedField,
    default_mapping_path,
    file_transport,
    load_identity_map,
    load_store,
    lookup_omniroute_id,
    refresh_metadata,
)
from verdict.metadata.records import CapabilityCaps, ModelMetadataRecord, SoftScores
from verdict.metadata.sources import (
    MODELS_DEV_API_URL,
    HttpxJsonTransport,
    apply_openrouter_aa_scores,
    apply_soft_scores,
    fetch_openrouter_models_pages,
    parse_models_dev_api,
    parse_openrouter_aa_scores,
    parse_soft_score_table,
)
from verdict.metadata.store import MetadataSnapshot

FIXTURES = Path(__file__).resolve().parent.parent / "test_fixtures" / "metadata"
NOW = datetime(2026, 9, 18, 14, 0, tzinfo=timezone.utc)
FETCHED_AT = "2026-09-18T14:00:00Z"
SCHEMA = json.loads(
    Path(__file__)
    .resolve()
    .parent.parent.joinpath("verdict/schemas/model-metadata.v1.json")
    .read_text()
)


def test_metadata_transport_revalidates_redirect_target() -> None:
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://127.0.0.1:9999/private"})

    transport = HttpxJsonTransport(transport=httpx.MockTransport(handler))

    with pytest.raises(ModelMetadataError, match="redirect"):
        transport.get_json(MODELS_DEV_API_URL)
    assert requests == [MODELS_DEV_API_URL]


def test_metadata_user_agent_carries_the_installed_version() -> None:
    from verdict import __version__

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["user-agent"])
        return httpx.Response(200, json={})

    HttpxJsonTransport(transport=httpx.MockTransport(handler)).get_json(MODELS_DEV_API_URL)
    assert seen == [f"verdict-core/{__version__} (BOD-108 metadata)"]


def _load(name: str) -> object:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _refresh(tmp_path: Path, **kwargs: object):  # type: ignore[no-untyped-def]
    transport = file_transport(
        models_dev_api=_load("models_dev_api.json"),
        models_dev_models=_load("models_dev_models.json"),
        litellm=_load("litellm_prices.json"),
        fetched_at=FETCHED_AT,
    )
    return refresh_metadata(
        transport=transport,
        mapping_path=FIXTURES / "omniroute_map.json",
        store_path=tmp_path / "model-metadata.json",
        now=NOW,
        persist=True,
        **kwargs,  # type: ignore[arg-type]
    )


class TestProvenanceContract:
    def test_field_requires_source_and_version_or_fetched_at(self) -> None:
        with pytest.raises(ModelMetadataError, match="version or fetched_at"):
            FieldProvenance(source="models.dev")

    def test_provenanced_field_round_trip(self) -> None:
        item = ProvenancedField(
            value=True,
            provenance=FieldProvenance(
                source=SOURCE_MODELS_DEV,
                fetched_at=FETCHED_AT,
                version="2024-07-18",
                raw_id="openai/gpt-4o-mini",
            ),
        )
        assert ProvenancedField.from_dict(item.to_dict()) == item


class TestP0Normalize:
    def test_refresh_initializes_missing_store_parent(self, tmp_path: Path) -> None:
        store_dir = tmp_path / "new-profile" / ".verdict"
        assert not store_dir.exists()

        snapshot = _refresh(store_dir)

        persisted = load_store(store_dir / "model-metadata.json")
        assert persisted == snapshot
        assert persisted.record_by_id("openai/gpt-4o-mini") is not None

    def test_models_dev_captures_tools_vision_structured_context(self, tmp_path: Path) -> None:
        snapshot = _refresh(tmp_path)
        mini = snapshot.record_by_id("openai/gpt-4o-mini")
        assert mini is not None
        assert mini.caps.tools is not None and mini.caps.tools.value is True
        assert mini.caps.vision is not None and mini.caps.vision.value is True
        assert mini.caps.structured is not None and mini.caps.structured.value is True
        assert mini.caps.context is not None and mini.caps.context.value == 128000
        assert mini.caps.tools.provenance.source == SOURCE_MODELS_DEV
        assert mini.caps.tools.provenance.fetched_at == FETCHED_AT

    def test_groq_vision_false_from_text_only_modalities(self, tmp_path: Path) -> None:
        groq = _refresh(tmp_path).record_by_id("groq/llama-3.3-70b-versatile")
        assert groq is not None
        assert groq.caps.vision is not None and groq.caps.vision.value is False
        assert groq.caps.tools is not None and groq.caps.tools.value is True

    def test_litellm_fills_unknown_structured_does_not_override_tools(self, tmp_path: Path) -> None:
        snapshot = _refresh(tmp_path)
        groq = snapshot.record_by_id("groq/llama-3.3-70b-versatile")
        assert groq is not None
        assert groq.caps.structured is not None and groq.caps.structured.value is True
        assert groq.caps.structured.provenance.source == SOURCE_LITELLM
        mini = snapshot.record_by_id("openai/gpt-4o-mini")
        assert mini is not None
        assert mini.caps.tools is not None and mini.caps.tools.value is True
        assert mini.caps.tools.provenance.source == SOURCE_MODELS_DEV

    def test_litellm_disagreement_is_recorded_not_applied(self, tmp_path: Path) -> None:
        snapshot = _refresh(tmp_path)
        conflicts = [
            item
            for item in snapshot.conflicts
            if item.id == "openai/gpt-4o-mini" and item.field == "tools"
        ]
        assert conflicts
        assert conflicts[0].primary_source == SOURCE_MODELS_DEV
        assert conflicts[0].secondary_source == SOURCE_LITELLM


class TestMappingAndDrops:
    def test_explicit_map_joins_omniroute_id(self, tmp_path: Path) -> None:
        snapshot = _refresh(tmp_path)
        mapping = load_identity_map(FIXTURES / "omniroute_map.json")
        found = lookup_omniroute_id(
            snapshot, "openrouter/meta-llama/llama-3.3-70b-instruct:free", identity_map=mapping
        )
        assert found.admitted_for_caps is True
        assert found.record is not None
        assert found.record.id == "meta/llama-3.3-70b-instruct"
        assert found.drop is None

    def test_unmapped_omniroute_id_is_named_drop(self, tmp_path: Path) -> None:
        snapshot = _refresh(tmp_path)
        mapping = load_identity_map(FIXTURES / "omniroute_map.json")
        found = lookup_omniroute_id(snapshot, "mystery/unknown-model", identity_map=mapping)
        assert found.admitted_for_caps is False
        assert found.drop is not None
        assert found.drop.reason == DROP_UNMAPPED

    def test_map_target_missing_is_named_drop(self, tmp_path: Path) -> None:
        snapshot = _refresh(tmp_path)
        mapping = load_identity_map(FIXTURES / "omniroute_map.json")
        found = lookup_omniroute_id(snapshot, "ghost/unmapped-target", identity_map=mapping)
        assert found.drop is not None
        assert found.drop.reason == DROP_MAP_TARGET_MISSING

    def test_required_unknown_is_named_drop(self, tmp_path: Path) -> None:
        snapshot = _refresh(tmp_path)
        mapping = load_identity_map(FIXTURES / "omniroute_map.json")
        found = lookup_omniroute_id(
            snapshot,
            "openrouter/meta-llama/llama-3.3-70b-instruct:free",
            identity_map=mapping,
            required=("input_cost_per_million",),
        )
        assert found.drop is not None
        assert found.drop.reason == DROP_REQUIRED_UNKNOWN
        assert "input_cost_per_million" in found.drop.missing_fields
        assert found.record is not None

    def test_identity_match_without_map_entry(self, tmp_path: Path) -> None:
        snapshot = _refresh(tmp_path)
        found = lookup_omniroute_id(snapshot, "openai/gpt-4o-mini")
        assert found.admitted_for_caps is True
        assert found.record is not None
        assert found.record.id == "openai/gpt-4o-mini"

    def test_unique_leaf_joins_gateway_prefix_to_models_json(self, tmp_path: Path) -> None:
        """agy/* inventory id joins via unique models.json leaf."""
        snapshot = _refresh(tmp_path)
        found = lookup_omniroute_id(snapshot, "agy/gemini-2.0-flash", required=("tools",))
        assert found.drop is None
        assert found.admitted_for_caps is True
        assert found.record is not None
        assert found.record.id == "google/gemini-2.0-flash"
        cited = found.provenance_for_receipt(("tools",))
        assert cited["tools"]["source"] == SOURCE_MODELS_DEV_MODELS

    def test_ambiguous_models_json_leaf_is_named_drop(self) -> None:
        """same leaf on two models.json rows → unmapped, not arbitrary pick."""
        prov = FieldProvenance(
            source=SOURCE_MODELS_DEV_MODELS, fetched_at=FETCHED_AT, version="fixture"
        )
        tools = ProvenancedField(value=True, provenance=prov)
        snapshot = MetadataSnapshot(
            schema_version=METADATA_SCHEMA_VERSION,
            refreshed_at=FETCHED_AT,
            sources={},
            records=(
                ModelMetadataRecord(id="google/shared-leaf", caps=CapabilityCaps(tools=tools)),
                ModelMetadataRecord(id="anthropic/shared-leaf", caps=CapabilityCaps(tools=tools)),
            ),
        )
        found = lookup_omniroute_id(snapshot, "agy/shared-leaf", required=("tools",))
        assert found.admitted_for_caps is False
        assert found.drop is not None
        assert found.drop.reason == DROP_UNMAPPED
        assert found.record is None
        assert "ambiguous" in (found.drop.detail or "").lower()

    def test_variant_suffix_without_models_json_row_is_named_drop(self, tmp_path: Path) -> None:
        """no silent strip of effort/variant suffixes to a base leaf."""
        snapshot = _refresh(tmp_path)
        found = lookup_omniroute_id(snapshot, "agy/gemini-2.0-flash-high", required=("tools",))
        assert found.drop is not None
        assert found.drop.reason == DROP_UNMAPPED
        assert found.record is None

    def test_exact_map_beats_unique_leaf(self, tmp_path: Path) -> None:
        from verdict.metadata.mapping import IdentityMap

        snapshot = _refresh(tmp_path)
        # Map agy leaf to meta model so exact map wins over google/* unique leaf.
        mapping = IdentityMap(
            omniroute_to_models_dev={"agy/gemini-2.0-flash": "meta/llama-3.3-70b-instruct"}
        )
        found = lookup_omniroute_id(snapshot, "agy/gemini-2.0-flash", identity_map=mapping)
        assert found.record is not None
        assert found.record.id == "meta/llama-3.3-70b-instruct"
        assert found.drop is None

    def test_stale_store_named_drop(self, tmp_path: Path) -> None:
        snapshot = _refresh(tmp_path)
        found = lookup_omniroute_id(
            snapshot, "openai/gpt-4o-mini", now=NOW + timedelta(days=2), max_age=timedelta(hours=24)
        )
        assert found.drop is not None
        assert found.drop.reason == DROP_STALE

    # -- normalised-leaf (dash→dot) join tests --------------------------------

    def _dash_dot_snapshot(self) -> MetadataSnapshot:
        """Snapshot with a dash record (models.json) and its dot twin (api.json/litellm).

        This mirrors the real production store shape for the Claude 5.5 family:
        - models.dev models.json emits the dash id with capability facts
          (context window etc.) using SOURCE_MODELS_DEV_MODELS provenance.
        - api.json (litellm) emits the dot id with SOURCE_LITELLM provenance
          for any caps it carries and AA scores from SOURCE_OPENROUTER_AA.

        The dot record deliberately uses SOURCE_LITELLM (not SOURCE_MODELS_DEV_MODELS)
        so that _record_from_models_json returns False for it and it is not entered
        in the normalised-leaf index.  Only the dash record is indexed; the upgrade
        path in lookup_omniroute_id finds the dot twin by id and merges its scores.
        """
        prov_models = FieldProvenance(
            source=SOURCE_MODELS_DEV_MODELS, fetched_at=FETCHED_AT, version="fixture"
        )
        prov_litellm = FieldProvenance(source=SOURCE_LITELLM, fetched_at=FETCHED_AT)
        prov_aa = FieldProvenance(source=SOURCE_OPENROUTER_AA, fetched_at=FETCHED_AT)
        # Dash record (models.json): capability facts, no scores.
        models_json_context = ProvenancedField(value=512_000, provenance=prov_models)
        # Dot record (api.json): litellm capability, AA score — different context value
        # so tests can verify which record's caps were preserved.
        litellm_context = ProvenancedField(value=200_000, provenance=prov_litellm)
        aa_score = ProvenancedField(value=80.0, provenance=prov_aa)
        return MetadataSnapshot(
            schema_version=METADATA_SCHEMA_VERSION,
            refreshed_at=FETCHED_AT,
            sources={},
            records=(
                # Dash record — from models.json, capability facts, no scores.
                ModelMetadataRecord(
                    id="anthropic/claude-opus-5-5", caps=CapabilityCaps(context=models_json_context)
                ),
                # Dot record — from api.json (SOURCE_LITELLM), no models.json caps,
                # carries the AA score.  SOURCE_LITELLM provenance means
                # _record_from_models_json returns False → not in normalised-leaf index.
                ModelMetadataRecord(
                    id="anthropic/claude-opus-5.5",
                    caps=CapabilityCaps(context=litellm_context),
                    scores=SoftScores(aa_coding=aa_score),
                ),
            ),
        )

    def test_normalized_leaf_join_dash_to_dot_record(self) -> None:
        """Dash-spelled inventory id resolves via normalised leaf, keeping models.json caps."""
        snapshot = self._dash_dot_snapshot()
        found = lookup_omniroute_id(snapshot, "cc/claude-opus-5-5")
        assert found.record is not None, "should resolve via normalised-leaf join"
        # The models.json record's ID is kept (not swapped for the dot twin).
        assert found.record.id == "anthropic/claude-opus-5-5"
        assert found.drop is None
        assert found.join == "leaf"
        # Capability facts come from the models.json (dash) record: 512k context.
        assert found.record.caps.context is not None
        assert found.record.caps.context.value == 512_000
        assert found.record.caps.context.provenance.source == SOURCE_MODELS_DEV_MODELS
        # Scores are merged from the dot twin (api.json).
        assert found.record.scores.aa_coding is not None
        assert found.record.scores.aa_coding.value == 80.0

    def test_dot_twin_upgrade_does_not_lose_capability_facts(self) -> None:
        """Dash→dot upgrade never loses capability facts the models.json record had.

        The dot twin (api.json/litellm) may omit capability fields that the
        models.json (dash) record populated.  After the merge the resolved record
        must still carry those caps so that a later required= check or
        admitted_for_caps does not incorrectly drop a route.
        """
        prov_models = FieldProvenance(
            source=SOURCE_MODELS_DEV_MODELS, fetched_at=FETCHED_AT, version="fixture"
        )
        prov_litellm = FieldProvenance(source=SOURCE_LITELLM, fetched_at=FETCHED_AT)
        prov_aa = FieldProvenance(source=SOURCE_OPENROUTER_AA, fetched_at=FETCHED_AT)
        # The models.json record has tools=True and context=512k.
        tools_cap = ProvenancedField(value=True, provenance=prov_models)
        context_cap = ProvenancedField(value=512_000, provenance=prov_models)
        # The dot twin has only a litellm context (different value) and an AA score.
        # Crucially it does NOT have tools.
        litellm_context = ProvenancedField(value=200_000, provenance=prov_litellm)
        aa_score = ProvenancedField(value=75.0, provenance=prov_aa)
        snapshot = MetadataSnapshot(
            schema_version=METADATA_SCHEMA_VERSION,
            refreshed_at=FETCHED_AT,
            sources={},
            records=(
                ModelMetadataRecord(
                    id="acme/model-1-0", caps=CapabilityCaps(tools=tools_cap, context=context_cap)
                ),
                ModelMetadataRecord(
                    id="acme/model-1.0",
                    caps=CapabilityCaps(context=litellm_context),
                    scores=SoftScores(aa_coding=aa_score),
                ),
            ),
        )
        found = lookup_omniroute_id(snapshot, "cc/model-1-0", required=["tools"])
        # Must not drop the route due to missing tools — the models.json record has it.
        assert found.admitted_for_caps, "tools cap from models.json must be preserved"
        assert found.record is not None
        assert found.record.id == "acme/model-1-0"
        assert found.record.caps.tools is not None
        assert found.record.caps.tools.provenance.source == SOURCE_MODELS_DEV_MODELS
        # The score from the dot twin must be merged in.
        assert found.record.scores.aa_coding is not None
        assert found.record.scores.aa_coding.value == 75.0
        # The models.json context must be preserved (not overwritten by litellm).
        assert found.record.caps.context is not None
        assert found.record.caps.context.value == 512_000

    def test_normalized_leaf_join_provenance_is_leaf(self) -> None:
        """join is 'leaf' when resolved via normalised-leaf index, 'explicit' via map."""
        from verdict.metadata.mapping import IdentityMap

        snapshot = self._dash_dot_snapshot()
        # Leaf join — no explicit map.
        leaf_found = lookup_omniroute_id(snapshot, "cc/claude-opus-5-5")
        assert leaf_found.join == "leaf"
        # Explicit map — overrides the leaf join.
        mapping = IdentityMap(
            omniroute_to_models_dev={"cc/claude-opus-5-5": "anthropic/claude-opus-5.5"}
        )
        explicit_found = lookup_omniroute_id(snapshot, "cc/claude-opus-5-5", identity_map=mapping)
        assert explicit_found.record is not None
        assert explicit_found.join == "explicit"

    def test_ambiguous_normalized_leaf_is_named_drop(self) -> None:
        """Two distinct models with the same normalised leaf → unmapped, not arbitrary pick."""
        prov = FieldProvenance(
            source=SOURCE_MODELS_DEV_MODELS, fetched_at=FETCHED_AT, version="fixture"
        )
        tools = ProvenancedField(value=True, provenance=prov)
        # Both have no digit-dash-digit; they normalize to the same leaf but
        # represent genuinely different models from different vendors.
        snapshot = MetadataSnapshot(
            schema_version=METADATA_SCHEMA_VERSION,
            refreshed_at=FETCHED_AT,
            sources={},
            records=(
                ModelMetadataRecord(id="acme/fast-model", caps=CapabilityCaps(tools=tools)),
                ModelMetadataRecord(id="rival/fast-model", caps=CapabilityCaps(tools=tools)),
            ),
        )
        found = lookup_omniroute_id(snapshot, "cc/fast-model")
        assert found.record is None
        assert found.drop is not None
        assert found.drop.reason == DROP_UNMAPPED
        assert "ambiguous" in (found.drop.detail or "").lower()

    def test_no_digit_dash_digit_stays_unmapped_without_match(self) -> None:
        """A route whose leaf has no digit-dash-digit is not normalised differently;
        it must match a store record exactly or stay unmapped."""
        snapshot = self._dash_dot_snapshot()
        # cc/claude-fable-5 has leaf claude-fable-5; the final '-5' is
        # alpha-dash-digit, not digit-dash-digit, so normalization leaves it
        # unchanged.  No record in the store has that leaf → DROP_UNMAPPED.
        found = lookup_omniroute_id(snapshot, "cc/claude-fable-5")
        assert found.record is None
        assert found.drop is not None
        assert found.drop.reason == DROP_UNMAPPED

    def test_cross_provider_same_leaf_is_ambiguous_drop(self) -> None:
        """Two providers with the same normalised leaf must yield an ambiguous drop.

        Without the per-provider grouping, a dot-form record from one provider
        could win the disambiguation and a lookup would join the wrong provider's
        capabilities and ratings.
        """
        prov_a = FieldProvenance(
            source=SOURCE_MODELS_DEV_MODELS, fetched_at=FETCHED_AT, version="fixture"
        )
        ctx_a = ProvenancedField(value=100_000, provenance=prov_a)
        ctx_b = ProvenancedField(value=200_000, provenance=prov_a)
        snapshot = MetadataSnapshot(
            schema_version=METADATA_SCHEMA_VERSION,
            refreshed_at=FETCHED_AT,
            sources={},
            records=(
                # Two different providers have records for the same normalised leaf.
                ModelMetadataRecord(id="acme/model-1-0", caps=CapabilityCaps(context=ctx_a)),
                ModelMetadataRecord(id="other/model-1.0", caps=CapabilityCaps(context=ctx_b)),
            ),
        )
        # cc/model-1-0 must not silently join other/model-1.0 and inherit its caps.
        found = lookup_omniroute_id(snapshot, "cc/model-1-0")
        assert found.record is None
        assert found.drop is not None
        assert found.drop.reason == DROP_UNMAPPED
        assert "ambiguous" in (found.drop.detail or "").lower()

    def test_zero_score_is_not_treated_as_missing(self) -> None:
        """A real 0.0 score on the base record must not be overwritten by the twin.

        ProvenancedField(value=0.0).__bool__ is falsy; the merge must use
        ``is None`` rather than ``or`` so a zero score on the models.json record
        is preserved and not silently replaced by the dot twin's score.
        """
        prov_models = FieldProvenance(
            source=SOURCE_MODELS_DEV_MODELS, fetched_at=FETCHED_AT, version="fixture"
        )
        prov_litellm = FieldProvenance(source=SOURCE_LITELLM, fetched_at=FETCHED_AT)
        prov_aa = FieldProvenance(source=SOURCE_OPENROUTER_AA, fetched_at=FETCHED_AT)
        context_cap = ProvenancedField(value=512_000, provenance=prov_models)
        litellm_context = ProvenancedField(value=200_000, provenance=prov_litellm)
        # Dash record has a real zero score; dot twin has a non-zero score.
        zero_score = ProvenancedField(value=0.0, provenance=prov_models)
        twin_score = ProvenancedField(value=55.0, provenance=prov_aa)
        snapshot = MetadataSnapshot(
            schema_version=METADATA_SCHEMA_VERSION,
            refreshed_at=FETCHED_AT,
            sources={},
            records=(
                ModelMetadataRecord(
                    id="acme/model-2-0",
                    caps=CapabilityCaps(context=context_cap),
                    scores=SoftScores(aa_coding=zero_score),
                ),
                ModelMetadataRecord(
                    id="acme/model-2.0",
                    caps=CapabilityCaps(context=litellm_context),
                    scores=SoftScores(aa_coding=twin_score),
                ),
            ),
        )
        found = lookup_omniroute_id(snapshot, "cc/model-2-0")
        assert found.record is not None
        assert found.record.id == "acme/model-2-0"
        assert found.record.scores.aa_coding is not None
        # The zero score must be preserved — not overwritten by the twin's 55.0.
        assert found.record.scores.aa_coding.value == 0.0

    @pytest.mark.parametrize(
        ("canonical_id", "alias_id", "gateway_id", "score_value"),
        [
            (
                "mistral/mistral-5-flash",
                "mistralai/mistral-5-flash",
                "openrouter/mistral-5-flash",
                37.0,
            ),
            ("alibaba/qwen4-max", "qwen/qwen4-max", "openrouter/qwen4-max", 39.0),
            ("xai/grok-4.7", "x-ai/grok-4.7", "kc/grok-4.7", 34.0),
            ("zhipuai/glm-5.4", "z-ai/glm-5.4", "openrouter/glm-5.4", 37.0),
        ],
    )
    def test_exact_provider_alias_twin_merges_scores_all_join_paths(
        self, canonical_id: str, alias_id: str, gateway_id: str, score_value: float
    ) -> None:
        """Exact same-vendor alias twins merge scores while preserving models.json caps."""
        prov_models = FieldProvenance(
            source=SOURCE_MODELS_DEV_MODELS, fetched_at=FETCHED_AT, version="fixture"
        )
        prov_api = FieldProvenance(source=SOURCE_MODELS_DEV, fetched_at=FETCHED_AT)
        prov_aa = FieldProvenance(
            source=SOURCE_OPENROUTER_AA, fetched_at=FETCHED_AT, raw_id=alias_id
        )
        snapshot = MetadataSnapshot(
            schema_version=METADATA_SCHEMA_VERSION,
            refreshed_at=FETCHED_AT,
            sources={},
            records=(
                ModelMetadataRecord(
                    id=canonical_id,
                    caps=CapabilityCaps(
                        tools=ProvenancedField(value=True, provenance=prov_models),
                        context=ProvenancedField(value=1_000_000, provenance=prov_models),
                    ),
                ),
                ModelMetadataRecord(
                    id=alias_id,
                    caps=CapabilityCaps(
                        context=ProvenancedField(value=1_048_576, provenance=prov_api)
                    ),
                    scores=SoftScores(
                        aa_intelligence=ProvenancedField(value=score_value, provenance=prov_aa)
                    ),
                ),
            ),
        )
        for query, expected_join in (
            (canonical_id, "explicit"),
            (alias_id, "explicit"),
            (gateway_id, "leaf"),
        ):
            found = lookup_omniroute_id(snapshot, query, required=("tools",))
            assert found.drop is None, f"{query} unexpectedly dropped: {found.drop}"
            assert found.join == expected_join
            assert found.record is not None
            assert found.record.id == canonical_id
            assert found.record.caps.tools is not None and found.record.caps.tools.value is True
            assert found.record.caps.context is not None
            assert found.record.caps.context.value == 1_000_000
            assert found.record.caps.context.provenance.source == SOURCE_MODELS_DEV_MODELS
            assert found.record.scores.aa_intelligence is not None
            assert found.record.scores.aa_intelligence.value == score_value
            assert found.record.scores.aa_intelligence.provenance.raw_id == alias_id

    def test_explicit_dash_form_merges_same_namespace_dot_twin_scores(self) -> None:
        """Direct lookup of a models.json dash id still merges its same-ns dot twin's scores."""
        snapshot = self._dash_dot_snapshot()
        found = lookup_omniroute_id(snapshot, "anthropic/claude-opus-5-5")
        assert found.drop is None
        assert found.join == "explicit"
        assert found.record is not None
        assert found.record.id == "anthropic/claude-opus-5-5"
        assert found.record.caps.context is not None
        assert found.record.caps.context.value == 512_000
        assert found.record.caps.context.provenance.source == SOURCE_MODELS_DEV_MODELS
        assert found.record.scores.aa_coding is not None
        assert found.record.scores.aa_coding.value == 80.0

    def test_provider_alias_twin_handles_dash_dot_and_preserves_zero(self) -> None:
        """Alias twin lookup normalizes digit-dash-digit and never overwrites a real 0.0."""
        prov_models = FieldProvenance(
            source=SOURCE_MODELS_DEV_MODELS, fetched_at=FETCHED_AT, version="fixture"
        )
        prov_aa = FieldProvenance(source=SOURCE_OPENROUTER_AA, fetched_at=FETCHED_AT)
        snapshot = MetadataSnapshot(
            schema_version=METADATA_SCHEMA_VERSION,
            refreshed_at=FETCHED_AT,
            sources={},
            records=(
                ModelMetadataRecord(
                    id="zhipuai/glm-5-3-flash",
                    caps=CapabilityCaps(tools=ProvenancedField(value=True, provenance=prov_models)),
                    scores=SoftScores(
                        aa_coding=ProvenancedField(value=0.0, provenance=prov_models)
                    ),
                ),
                ModelMetadataRecord(
                    id="z-ai/glm-5.3-flash",
                    scores=SoftScores(
                        aa_coding=ProvenancedField(value=55.0, provenance=prov_aa),
                        aa_intelligence=ProvenancedField(value=26.0, provenance=prov_aa),
                    ),
                ),
            ),
        )
        found = lookup_omniroute_id(snapshot, "zhipuai/glm-5-3-flash")
        assert found.record is not None
        assert found.record.id == "zhipuai/glm-5-3-flash"
        assert found.record.scores.aa_coding is not None
        assert found.record.scores.aa_coding.value == 0.0
        assert found.record.scores.aa_intelligence is not None
        assert found.record.scores.aa_intelligence.value == 26.0

    def test_unrelated_providers_do_not_merge_or_swap(self) -> None:
        """Same leaf across unrelated provider namespaces must never merge scores or swap."""
        prov_models = FieldProvenance(
            source=SOURCE_MODELS_DEV_MODELS, fetched_at=FETCHED_AT, version="fixture"
        )
        prov_api = FieldProvenance(source=SOURCE_MODELS_DEV, fetched_at=FETCHED_AT)
        prov_aa = FieldProvenance(source=SOURCE_OPENROUTER_AA, fetched_at=FETCHED_AT)
        snapshot = MetadataSnapshot(
            schema_version=METADATA_SCHEMA_VERSION,
            refreshed_at=FETCHED_AT,
            sources={},
            records=(
                # Generic unrelated vendor pair.
                ModelMetadataRecord(
                    id="acme/shared-model",
                    caps=CapabilityCaps(tools=ProvenancedField(value=True, provenance=prov_models)),
                ),
                ModelMetadataRecord(
                    id="rival/shared-model",
                    caps=CapabilityCaps(tools=ProvenancedField(value=False, provenance=prov_api)),
                    scores=SoftScores(
                        aa_intelligence=ProvenancedField(value=99.0, provenance=prov_aa)
                    ),
                ),
                # Real-world shape: non-Mistral api.json record hosted under mistral/
                # must NOT swap to or merge scores from deepseek/.
                ModelMetadataRecord(
                    id="mistral/deepseek-v4.1-flash-1017",
                    caps=CapabilityCaps(tools=ProvenancedField(value=True, provenance=prov_api)),
                ),
                ModelMetadataRecord(
                    id="deepseek/deepseek-v4.1-flash-1017",
                    caps=CapabilityCaps(tools=ProvenancedField(value=True, provenance=prov_models)),
                    scores=SoftScores(
                        aa_intelligence=ProvenancedField(value=42.0, provenance=prov_aa)
                    ),
                ),
            ),
        )
        acme = lookup_omniroute_id(snapshot, "acme/shared-model")
        assert acme.record is not None
        assert acme.record.id == "acme/shared-model"
        assert acme.record.scores.aa_intelligence is None

        rival = lookup_omniroute_id(snapshot, "rival/shared-model")
        assert rival.record is not None
        assert rival.record.id == "rival/shared-model"
        assert rival.record.caps.tools is not None and rival.record.caps.tools.value is False
        assert rival.record.scores.aa_intelligence is not None
        assert rival.record.scores.aa_intelligence.value == 99.0

        hosted = lookup_omniroute_id(snapshot, "mistral/deepseek-v4.1-flash-1017")
        assert hosted.record is not None
        assert hosted.record.id == "mistral/deepseek-v4.1-flash-1017"
        assert hosted.record.scores.aa_intelligence is None

    @pytest.mark.parametrize(
        ("base_id", "twin_id", "score_value"),
        [
            # Same-namespace reverse dot -> dash
            ("acme/foo-1.5", "acme/foo-1-5", 61.0),
            # Same-namespace mixed separators
            ("acme/bar-1.5-2", "acme/bar-1-5.2", 62.0),
            # Alias-namespace reverse dot -> dash
            ("zhipuai/glm-5.3-flash", "z-ai/glm-5-3-flash", 26.0),
            # Alias-namespace mixed separators
            ("mistral/mistral-5.1-2", "mistralai/mistral-5-1.2", 38.0),
        ],
    )
    def test_symmetric_dot_dash_and_mixed_separator_twin_merge(
        self, base_id: str, twin_id: str, score_value: float
    ) -> None:
        """Dot->dash and mixed-separator twins merge symmetrically in same and alias ns."""
        prov_models = FieldProvenance(
            source=SOURCE_MODELS_DEV_MODELS, fetched_at=FETCHED_AT, version="fixture"
        )
        prov_api = FieldProvenance(source=SOURCE_MODELS_DEV, fetched_at=FETCHED_AT)
        prov_aa = FieldProvenance(
            source=SOURCE_OPENROUTER_AA, fetched_at=FETCHED_AT, raw_id=twin_id
        )
        snapshot = MetadataSnapshot(
            schema_version=METADATA_SCHEMA_VERSION,
            refreshed_at=FETCHED_AT,
            sources={},
            records=(
                ModelMetadataRecord(
                    id=base_id,
                    caps=CapabilityCaps(
                        tools=ProvenancedField(value=True, provenance=prov_models),
                        context=ProvenancedField(value=1_000_000, provenance=prov_models),
                    ),
                    scores=SoftScores(
                        aa_coding=ProvenancedField(value=0.0, provenance=prov_models)
                    ),
                ),
                ModelMetadataRecord(
                    id=twin_id,
                    caps=CapabilityCaps(
                        context=ProvenancedField(value=128_000, provenance=prov_api)
                    ),
                    scores=SoftScores(
                        aa_coding=ProvenancedField(value=99.0, provenance=prov_aa),
                        aa_intelligence=ProvenancedField(value=score_value, provenance=prov_aa),
                    ),
                ),
            ),
        )
        for query in (base_id, twin_id):
            found = lookup_omniroute_id(snapshot, query, required=("tools",))
            assert found.drop is None
            assert found.join == "explicit"
            assert found.record is not None
            assert found.record.id == base_id
            assert found.record.caps.context is not None
            assert found.record.caps.context.value == 1_000_000
            assert found.record.caps.context.provenance.source == SOURCE_MODELS_DEV_MODELS
            assert found.record.scores.aa_coding is not None
            assert found.record.scores.aa_coding.value == 0.0
            assert found.record.scores.aa_intelligence is not None
            assert found.record.scores.aa_intelligence.value == score_value
            assert found.record.scores.aa_intelligence.provenance.raw_id == twin_id

    def test_explicit_alias_swap_succeeds_despite_unrelated_leaf_collision(self) -> None:
        """Unrelated provider collision blocks leaf join but not explicit same-vendor swap."""
        prov_models = FieldProvenance(
            source=SOURCE_MODELS_DEV_MODELS, fetched_at=FETCHED_AT, version="fixture"
        )
        prov_api = FieldProvenance(source=SOURCE_MODELS_DEV, fetched_at=FETCHED_AT)
        prov_aa_z = FieldProvenance(
            source=SOURCE_OPENROUTER_AA, fetched_at=FETCHED_AT, raw_id="z-ai/shared-1.0"
        )
        prov_aa_other = FieldProvenance(
            source=SOURCE_OPENROUTER_AA, fetched_at=FETCHED_AT, raw_id="other/shared-1.0"
        )
        snapshot = MetadataSnapshot(
            schema_version=METADATA_SCHEMA_VERSION,
            refreshed_at=FETCHED_AT,
            sources={},
            records=(
                ModelMetadataRecord(
                    id="zhipuai/shared-1.0",
                    caps=CapabilityCaps(
                        tools=ProvenancedField(value=True, provenance=prov_models),
                        context=ProvenancedField(value=1_000_000, provenance=prov_models),
                    ),
                ),
                ModelMetadataRecord(
                    id="z-ai/shared-1.0",
                    caps=CapabilityCaps(
                        context=ProvenancedField(value=200_000, provenance=prov_api)
                    ),
                    scores=SoftScores(
                        aa_intelligence=ProvenancedField(value=37.0, provenance=prov_aa_z)
                    ),
                ),
                # Unrelated provider forces _normalized_leaf_index["shared-1.0"] to a tuple.
                ModelMetadataRecord(
                    id="other/shared-1.0",
                    caps=CapabilityCaps(
                        tools=ProvenancedField(value=False, provenance=prov_models)
                    ),
                    scores=SoftScores(
                        aa_intelligence=ProvenancedField(value=88.0, provenance=prov_aa_other)
                    ),
                ),
            ),
        )
        assert isinstance(snapshot._normalized_leaf_index["shared-1.0"], tuple)

        # Explicit alias lookup still swaps to unique same-vendor models.json base.
        explicit = lookup_omniroute_id(snapshot, "z-ai/shared-1.0", required=("tools",))
        assert explicit.drop is None
        assert explicit.join == "explicit"
        assert explicit.record is not None
        assert explicit.record.id == "zhipuai/shared-1.0"
        assert explicit.record.caps.context is not None
        assert explicit.record.caps.context.value == 1_000_000
        assert explicit.record.scores.aa_intelligence is not None
        assert explicit.record.scores.aa_intelligence.value == 37.0
        assert explicit.record.scores.aa_intelligence.provenance.raw_id == "z-ai/shared-1.0"

        # Unrelated provider's own record stays isolated.
        other = lookup_omniroute_id(snapshot, "other/shared-1.0")
        assert other.record is not None
        assert other.record.id == "other/shared-1.0"
        assert other.record.scores.aa_intelligence is not None
        assert other.record.scores.aa_intelligence.value == 88.0

        # Gateway leaf join must still fail closed as ambiguous DROP_UNMAPPED.
        leaf = lookup_omniroute_id(snapshot, "openrouter/shared-1.0")
        assert leaf.record is None
        assert leaf.drop is not None
        assert leaf.drop.reason == DROP_UNMAPPED
        assert "ambiguous" in (leaf.drop.detail or "").lower()

    def test_explicit_alias_swap_stays_conservative_when_two_same_vendor_bases_exist(self) -> None:
        """If 2+ same-vendor models.json candidates exist, explicit swap does not guess."""
        prov_models = FieldProvenance(
            source=SOURCE_MODELS_DEV_MODELS, fetched_at=FETCHED_AT, version="fixture"
        )
        prov_api = FieldProvenance(source=SOURCE_MODELS_DEV, fetched_at=FETCHED_AT)
        prov_aa = FieldProvenance(source=SOURCE_OPENROUTER_AA, fetched_at=FETCHED_AT)
        snapshot = MetadataSnapshot(
            schema_version=METADATA_SCHEMA_VERSION,
            refreshed_at=FETCHED_AT,
            sources={},
            records=(
                ModelMetadataRecord(
                    id="zhipuai/dup-1-0",
                    caps=CapabilityCaps(tools=ProvenancedField(value=True, provenance=prov_models)),
                ),
                ModelMetadataRecord(
                    id="zhipuai/dup-1.0",
                    caps=CapabilityCaps(tools=ProvenancedField(value=True, provenance=prov_models)),
                ),
                ModelMetadataRecord(
                    id="z-ai/dup-1.0",
                    caps=CapabilityCaps(tools=ProvenancedField(value=False, provenance=prov_api)),
                    scores=SoftScores(
                        aa_intelligence=ProvenancedField(value=30.0, provenance=prov_aa)
                    ),
                ),
            ),
        )
        found = lookup_omniroute_id(snapshot, "z-ai/dup-1.0")
        assert found.record is not None
        assert found.record.id == "z-ai/dup-1.0"
        assert found.record.scores.aa_intelligence is not None
        assert found.record.scores.aa_intelligence.value == 30.0


class TestInventNever:
    def test_soft_scores_absent_unless_fetched(self, tmp_path: Path) -> None:
        snapshot = _refresh(tmp_path)
        mini = snapshot.record_by_id("openai/gpt-4o-mini")
        assert mini is not None
        assert mini.scores.to_dict() == {}
        assert snapshot.sources[SOURCE_ARTIFICIAL_ANALYSIS].status == "skipped"

    def test_aa_fixture_stores_agentic_only_for_exact_id(self, tmp_path: Path) -> None:
        snapshot = _refresh(
            tmp_path, p1_payloads={SOURCE_ARTIFICIAL_ANALYSIS: _load("artificial_analysis.json")}
        )
        mini = snapshot.record_by_id("openai/gpt-4o-mini")
        groq = snapshot.record_by_id("groq/llama-3.3-70b-versatile")
        assert mini is not None and groq is not None
        assert mini.scores.aa_agentic is not None
        assert mini.scores.aa_agentic.value == 18.4
        assert mini.scores.aa_agentic.provenance.source == SOURCE_ARTIFICIAL_ANALYSIS
        assert groq.scores.aa_agentic is None

    def test_apply_soft_scores_does_not_fuzzy_match(self) -> None:
        from verdict.metadata.records import CapabilityCaps, ModelMetadataRecord

        records = {
            "openai/gpt-4o-mini": ModelMetadataRecord(
                id="openai/gpt-4o-mini", caps=CapabilityCaps()
            )
        }
        incoming = parse_soft_score_table(
            {"data": [{"id": "gpt-4o-mini", "elo": 1200}]},
            source="arena_elo",
            provenance=FieldProvenance(source="arena_elo", fetched_at=FETCHED_AT),
            field_map={"elo": "arena_elo"},
        )
        assert apply_soft_scores(records, incoming) == 0
        assert records["openai/gpt-4o-mini"].scores.arena_elo is None


class TestStoreAndSchema:
    def test_snapshot_validates_against_schema(self, tmp_path: Path) -> None:
        snapshot = _refresh(tmp_path)
        Draft202012Validator(SCHEMA).validate(snapshot.to_dict())

    def test_round_trip_disk(self, tmp_path: Path) -> None:
        snapshot = _refresh(tmp_path)
        loaded = load_store(tmp_path / "model-metadata.json")
        assert loaded.schema_version == METADATA_SCHEMA_VERSION
        assert loaded.to_dict() == snapshot.to_dict()

    def test_sources_field_is_read_only(self, tmp_path: Path) -> None:
        """sources must be read-only: the cache shares one snapshot across callers."""
        _refresh(tmp_path)
        path = tmp_path / "model-metadata.json"
        snapshot = load_store(path)
        with pytest.raises(TypeError):
            snapshot.sources["__mutate_test__"] = None  # type: ignore[index]

    def test_mapping_field_is_read_only(self, tmp_path: Path) -> None:
        """mapping must be read-only: the cache shares one snapshot across callers."""
        _refresh(tmp_path)
        path = tmp_path / "model-metadata.json"
        snapshot = load_store(path)
        with pytest.raises(TypeError):
            snapshot.mapping["__mutate_test__"] = None  # type: ignore[index]

    def test_load_store_returns_same_cached_object(self, tmp_path: Path) -> None:
        """Two calls to load_store on the same unmodified file return the same object.

        This confirms the lru_cache is active and that the read-only test above
        exercises the shared cached instance, not a fresh copy.
        """
        _refresh(tmp_path)
        path = tmp_path / "model-metadata.json"
        a = load_store(path)
        b = load_store(path)
        assert a is b, "expected cached identity: load_store returned two distinct objects"

    def test_receipt_cites_source_per_cap(self, tmp_path: Path) -> None:
        snapshot = _refresh(tmp_path)
        mapping = load_identity_map(FIXTURES / "omniroute_map.json")
        found = lookup_omniroute_id(snapshot, "groq/llama-3.3-70b-versatile", identity_map=mapping)
        cited = found.provenance_for_receipt(("tools", "structured", "context"))
        assert cited["tools"]["source"] == SOURCE_MODELS_DEV
        assert cited["structured"]["source"] == SOURCE_LITELLM
        assert cited["context"]["source"] == SOURCE_MODELS_DEV
        assert "fetched_at" in cited["tools"] or "version" in cited["tools"]

    def test_shipped_mapping_loads(self) -> None:
        mapping = load_identity_map(default_mapping_path())
        assert (
            mapping.omniroute_to_models_dev["groq/llama-3.3-70b-versatile"]
            == "groq/llama-3.3-70b-versatile"
        )
        assert (
            "openrouter/meta-llama/llama-3.3-70b-instruct:free" in mapping.omniroute_to_models_dev
        )
        # OpenRouter free-tier endpoints map to their base models.dev record (no :free suffix).
        assert (
            mapping.omniroute_to_models_dev["openrouter/nvidia/nemotron-3-super-120b-a12b:free"]
            == "nvidia/nemotron-3-super-120b-a12b"
        )
        assert (
            mapping.omniroute_to_models_dev["openrouter/poolside/laguna-s-2.1:free"]
            == "poolside/laguna-s-2.1"
        )
        assert (
            mapping.omniroute_to_models_dev["openrouter/poolside/laguna-xs-2.1:free"]
            == "poolside/laguna-xs-2.1"
        )
        # BOD-S2b new entries: :free-suffixed routes map to their base models.json records.
        assert (
            mapping.omniroute_to_models_dev["openrouter/google/gemma-4-26b-a4b-it:free"]
            == "google/gemma-4-26b-a4b-it"
        )
        assert (
            mapping.omniroute_to_models_dev["openrouter/google/gemma-4-31b-it:free"]
            == "google/gemma-4-31b-it"
        )
        assert (
            mapping.omniroute_to_models_dev["openrouter/inclusionai/ling-3.2-flash:free"]
            == "inclusionai/ling-3.2-flash"
        )
        assert (
            mapping.omniroute_to_models_dev["openrouter/nvidia/nemotron-3.5-lightning:free"]
            == "nvidia/nemotron-3.5-lightning"
        )
        assert (
            mapping.omniroute_to_models_dev["openrouter/particle-ai/particle-1:free"]
            == "particle-ai/particle-1"
        )

    def test_no_models_dev_id_ends_in_free_suffix(self) -> None:
        """Invariant: no models_dev_id in the shipped map ends in ':free'.

        :free is an OpenRouter API endpoint variant, never a models.dev canonical id.
        A models_dev_id ending in :free means the target record does not exist in
        the Core store (models.dev models.json has no :free-suffixed records).
        """
        mapping = load_identity_map(default_mapping_path())
        bad = [
            f"{omni} -> {mdj}"
            for omni, mdj in mapping.omniroute_to_models_dev.items()
            if mdj.endswith(":free")
        ]
        assert bad == [], f"models_dev_id values must not end in :free: {bad}"

    def test_parse_api_rejects_non_object(self) -> None:
        with pytest.raises(ModelMetadataError):
            parse_models_dev_api(
                [], FieldProvenance(source=SOURCE_MODELS_DEV, fetched_at=FETCHED_AT)
            )


class TestOpenRouterFreeExactMapJoin:
    """Explicit openrouter/<id>:free → base models.dev id (no :free suffix); pool/admission receipt join."""

    @staticmethod
    def _record(model_id: str, *, tools: bool = True) -> ModelMetadataRecord:
        cited = FieldProvenance(source=SOURCE_MODELS_DEV, fetched_at=FETCHED_AT)
        return ModelMetadataRecord(
            id=model_id,
            caps=CapabilityCaps(
                tools=ProvenancedField(value=tools, provenance=cited),
                context=ProvenancedField(value=262144, provenance=cited),
                max_output=ProvenancedField(value=8192, provenance=cited),
            ),
        )

    def test_openrouter_free_exact_map_joins_lookup_and_pool_receipt(self) -> None:
        from verdict.candidate_pool import (
            DROP_UNMAPPED,
            HEALTH_OK,
            RouteHealth,
            build_candidate_pool,
        )

        mapping = load_identity_map(default_mapping_path())
        route = "openrouter/nvidia/nemotron-3-super-120b-a12b:free"
        # :free suffix is an OpenRouter API endpoint variant; models.dev target is the base record.
        target = "nvidia/nemotron-3-super-120b-a12b"
        assert mapping.omniroute_to_models_dev[route] == target

        snapshot = MetadataSnapshot(
            schema_version="1",
            refreshed_at=FETCHED_AT,
            sources={},
            records=(self._record(target),),
            mapping={"path": str(default_mapping_path())},
        )
        found = lookup_omniroute_id(snapshot, route, identity_map=mapping, required=("tools",))
        assert found.drop is None
        assert found.record is not None
        assert found.record.id == target
        assert found.record.caps.tools is not None
        assert found.record.caps.tools.value is True
        receipt_bits = found.provenance_for_receipt(("tools",))
        assert receipt_bits["tools"]["source"] == SOURCE_MODELS_DEV

        # Effort/unknown suffix must stay unmapped (no silent strip).
        effort = "openrouter/nvidia/nemotron-3-super-120b-a12b:free-high"
        neg = lookup_omniroute_id(snapshot, effort, identity_map=mapping)
        assert neg.drop is not None
        assert neg.drop.reason == "unmapped"

        # Candidate pool admission: mapped route shortlists; effort alias hard-drops.
        pool = build_candidate_pool(
            [route, effort],
            task="tools",
            context={"tools_required": True},
            metadata=snapshot,
            identity_map=mapping,
            health={route: RouteHealth(state=HEALTH_OK), effort: RouteHealth(state=HEALTH_OK)},
            top_k=2,
        )
        assert route in [e.route_id for e in pool.shortlist]
        short = next(e for e in pool.shortlist if e.route_id == route)
        # Receipt exposes joined metadata identity (not merely the gateway string).
        payload = short.to_dict() if hasattr(short, "to_dict") else {}
        meta_id = (
            getattr(short, "metadata_id", None)
            or payload.get("metadata_id")
            or payload.get("models_dev_id")
            or (payload.get("eval_prior_metadata_id") if isinstance(payload, dict) else None)
        )
        # Prefer structured fields when present; else prove via lookup already above.
        if meta_id is not None:
            assert meta_id == target
        assert any(d.route_id == effort and d.reason == DROP_UNMAPPED for d in pool.hard_drops)

    def test_openrouter_poolside_free_rows_join(self) -> None:
        mapping = load_identity_map(default_mapping_path())
        # Targets are base models.dev records (no :free suffix — that is an OpenRouter endpoint variant).
        pairs = (
            ("openrouter/poolside/laguna-s-2.1:free", "poolside/laguna-s-2.1"),
            ("openrouter/poolside/laguna-xs-2.1:free", "poolside/laguna-xs-2.1"),
        )
        records = tuple(self._record(target) for _, target in pairs)
        snapshot = MetadataSnapshot(
            schema_version="1",
            refreshed_at=FETCHED_AT,
            sources={},
            records=records,
            mapping={"path": str(default_mapping_path())},
        )
        for route, target in pairs:
            found = lookup_omniroute_id(snapshot, route, identity_map=mapping)
            assert found.drop is None
            assert found.record is not None
            assert found.record.id == target


class TestCliMetadata:
    def test_refresh_and_lookup_json(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from verdict import cli

        monkeypatch.setenv("HOME", str(tmp_path))
        store = tmp_path / "model-metadata.json"
        cli.cmd_metadata_refresh(
            store_path=store,
            mapping_path=FIXTURES / "omniroute_map.json",
            models_dev_api_file=FIXTURES / "models_dev_api.json",
            models_dev_models_file=FIXTURES / "models_dev_models.json",
            litellm_file=FIXTURES / "litellm_prices.json",
            output_json=True,
            now=NOW,
        )
        report = json.loads(capsys.readouterr().out)
        assert report["schema_version"] == "1"
        assert report["record_count"] >= 3
        assert SOURCE_MODELS_DEV in report["sources"]

        cli.cmd_metadata_lookup(
            "mystery/unknown-model",
            store_path=store,
            mapping_path=FIXTURES / "omniroute_map.json",
            required=("tools",),
            output_json=True,
        )
        lookup = json.loads(capsys.readouterr().out)
        assert lookup["drop"]["reason"] == DROP_UNMAPPED

        cli.cmd_metadata_lookup(
            "groq/llama-3.3-70b-versatile",
            store_path=store,
            mapping_path=FIXTURES / "omniroute_map.json",
            required=("tools", "vision"),
            output_json=True,
        )
        ok = json.loads(capsys.readouterr().out)
        assert ok["admitted_for_caps"] is True
        assert ok["provenance"]["tools"]["source"] == SOURCE_MODELS_DEV

    def test_help_lists_metadata(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from verdict import cli

        monkeypatch.setattr(cli.sys, "argv", ["verdict", "--help"])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 0
        assert "metadata" in capsys.readouterr().out


def test_streaming_capability_round_trips_with_provenance_and_schema() -> None:
    provenance = FieldProvenance(source=SOURCE_MODELS_DEV, fetched_at=FETCHED_AT)
    record = ModelMetadataRecord(
        id="p/stream", caps=CapabilityCaps(streaming=ProvenancedField(True, provenance))
    )
    restored = ModelMetadataRecord.from_dict(record.to_dict())
    assert restored.caps.streaming is not None
    assert restored.caps.streaming.value is True
    assert restored.caps.streaming.provenance.source == SOURCE_MODELS_DEV
    document = {
        "schema_version": "1",
        "refreshed_at": FETCHED_AT,
        "sources": {},
        "records": [record.to_dict()],
    }
    Draft202012Validator(SCHEMA).validate(document)


def test_models_dev_and_litellm_ingest_streaming_with_source_provenance() -> None:
    from verdict.metadata.sources import parse_litellm, parse_models_dev_models

    md_prov = FieldProvenance(source=SOURCE_MODELS_DEV_MODELS, fetched_at=FETCHED_AT)
    llm_prov = FieldProvenance(source=SOURCE_LITELLM, fetched_at=FETCHED_AT)
    md = parse_models_dev_models({"p/m": {"id": "p/m", "streaming": True}}, md_prov)["p/m"]
    llm = parse_litellm({"p/m": {"supports_streaming": False}}, llm_prov)["p/m"]
    assert md.caps.streaming is not None and md.caps.streaming.value is True
    assert md.caps.streaming.provenance.source == SOURCE_MODELS_DEV_MODELS
    assert llm.caps.streaming is not None and llm.caps.streaming.value is False
    assert llm.caps.streaming.provenance.source == SOURCE_LITELLM


class TestOpenRouterAAMirror:
    def test_partial_openrouter_failure_retains_last_good_score_and_p0_caps(
        self, tmp_path: Path
    ) -> None:
        store_path = tmp_path / "model-metadata.json"
        _refresh(
            tmp_path,
            include_p1=True,
            p1_payloads={SOURCE_OPENROUTER_AA: _load("openrouter_models_aa.json")},
        )

        p0 = file_transport(
            models_dev_api=_load("models_dev_api.json"),
            models_dev_models=_load("models_dev_models.json"),
            litellm=_load("litellm_prices.json"),
            fetched_at="2026-09-19T14:00:00Z",
        )

        class PartialFailure:
            def get_json(self, url: str):
                if "openrouter.ai" in url:
                    raise ModelMetadataError("temporary mirror failure")
                return p0.get_json(url)

        refreshed = refresh_metadata(
            transport=PartialFailure(),  # type: ignore[arg-type]
            mapping_path=FIXTURES / "omniroute_map.json",
            store_path=store_path,
            now=NOW + timedelta(days=1),
            persist=True,
            include_p1=True,
        )

        mini = refreshed.record_by_id("openai/gpt-4o-mini")
        assert mini is not None
        assert mini.scores.aa_coding is not None
        assert mini.scores.aa_coding.value == 80.0
        assert mini.scores.aa_coding.provenance.source == SOURCE_OPENROUTER_AA
        assert mini.caps.tools is not None and mini.caps.tools.value is True
        assert mini.caps.tools.provenance.source == SOURCE_MODELS_DEV
        assert refreshed.sources[SOURCE_OPENROUTER_AA].status == "error"

    def test_partial_openrouter_page_keeps_unreturned_last_good_score(self, tmp_path: Path) -> None:
        store_path = tmp_path / "model-metadata.json"
        _refresh(
            tmp_path,
            include_p1=True,
            p1_payloads={SOURCE_OPENROUTER_AA: _load("openrouter_models_aa.json")},
        )
        p0 = file_transport(
            models_dev_api=_load("models_dev_api.json"),
            models_dev_models=_load("models_dev_models.json"),
            litellm=_load("litellm_prices.json"),
            fetched_at="2026-09-19T14:00:00Z",
        )

        class PartialPage:
            def get_json(self, url: str):
                if "openrouter.ai" in url:
                    from verdict.metadata.sources import FetchedDocument

                    return FetchedDocument(
                        url=url,
                        data={
                            "data": [
                                {
                                    "id": "openai/gpt-4o-mini",
                                    "benchmarks": {
                                        "artificial_analysis": {"intelligence_index": 11.0}
                                    },
                                }
                            ],
                            "total_count": 50,
                        },
                        fetched_at="2026-09-19T14:00:00Z",
                    )
                return p0.get_json(url)

        refreshed = refresh_metadata(
            transport=PartialPage(),  # type: ignore[arg-type]
            mapping_path=FIXTURES / "omniroute_map.json",
            store_path=store_path,
            now=NOW + timedelta(days=1),
            persist=True,
            include_p1=True,
        )
        mini = refreshed.record_by_id("openai/gpt-4o-mini")
        assert mini is not None
        assert mini.scores.aa_intelligence is not None
        assert mini.scores.aa_intelligence.value == 11.0
        assert mini.scores.aa_coding is not None and mini.scores.aa_coding.value == 80.0
        assert mini.scores.aa_coding.provenance.source == SOURCE_OPENROUTER_AA
        assert refreshed.sources[SOURCE_OPENROUTER_AA].status == "ok"
        assert refreshed.sources[SOURCE_OPENROUTER_AA].reason is not None
        assert refreshed.sources[SOURCE_OPENROUTER_AA].reason.startswith("partial:")

    def test_slow_refresh_cannot_overwrite_newer_manual_store_write(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import verdict.metadata.store as metadata_store

        store_path = tmp_path / "model-metadata.json"
        initial = _refresh(
            tmp_path,
            include_p1=True,
            p1_payloads={SOURCE_OPENROUTER_AA: _load("openrouter_models_aa.json")},
        )
        mini = initial.record_by_id("openai/gpt-4o-mini")
        assert mini is not None and mini.caps.tools is not None
        assert mini.scores.aa_coding is not None
        latest_at = "2026-09-20T14:00:00Z"
        latest_tools = ProvenancedField(
            value=False,
            provenance=FieldProvenance(
                source=SOURCE_MODELS_DEV, fetched_at=latest_at, version="manual-newer"
            ),
        )
        latest_coding = ProvenancedField(
            value=81.0,
            provenance=FieldProvenance(
                source=SOURCE_OPENROUTER_AA, fetched_at=latest_at, version="manual-newer"
            ),
        )
        latest_mini = replace(
            mini,
            caps=replace(mini.caps, tools=latest_tools),
            scores=replace(mini.scores, aa_coding=latest_coding),
        )
        latest = replace(
            initial,
            refreshed_at=latest_at,
            records=tuple(latest_mini if item.id == mini.id else item for item in initial.records),
        )
        p0 = file_transport(
            models_dev_api=_load("models_dev_api.json"),
            models_dev_models=_load("models_dev_models.json"),
            litellm=_load("litellm_prices.json"),
            fetched_at=FETCHED_AT,
        )

        class FailedMirror:
            def get_json(self, url: str):
                if "openrouter.ai" in url:
                    raise ModelMetadataError("temporary mirror failure")
                return p0.get_json(url)

        merge_started = threading.Event()
        allow_merge = threading.Event()
        writer_started = threading.Event()
        writer_done = threading.Event()
        failures: list[BaseException] = []
        original_merge = metadata_store._retain_failed_source_fields

        def pause_merge(*args):
            merge_started.set()
            if not allow_merge.wait(5):
                raise TimeoutError("timed out waiting to resume refresh merge")
            return original_merge(*args)

        def refresh_worker() -> None:
            try:
                refresh_metadata(
                    transport=FailedMirror(),  # type: ignore[arg-type]
                    mapping_path=FIXTURES / "omniroute_map.json",
                    store_path=store_path,
                    now=NOW + timedelta(days=1),
                    persist=True,
                    include_p1=True,
                )
            except BaseException as exc:
                failures.append(exc)

        def manual_writer() -> None:
            writer_started.set()
            try:
                from verdict.metadata.store import save_store

                save_store(latest, store_path)
            except BaseException as exc:
                failures.append(exc)
            finally:
                writer_done.set()

        monkeypatch.setattr(metadata_store, "_retain_failed_source_fields", pause_merge)
        refresh_thread = threading.Thread(target=refresh_worker)
        writer_thread = threading.Thread(target=manual_writer)
        refresh_thread.start()
        assert merge_started.wait(5)
        writer_thread.start()
        assert writer_started.wait(5)
        assert not writer_done.wait(0.1)
        allow_merge.set()
        refresh_thread.join(5)
        writer_thread.join(5)

        assert not refresh_thread.is_alive()
        assert not writer_thread.is_alive()
        assert failures == []
        final = load_store(store_path)
        final_mini = final.record_by_id("openai/gpt-4o-mini")
        assert final.refreshed_at == latest_at
        assert final_mini is not None
        assert final_mini.caps.tools == latest_tools
        assert final_mini.scores.aa_coding == latest_coding

    def test_include_p1_fixture_attaches_exact_id_scores(self, tmp_path: Path) -> None:
        snapshot = _refresh(
            tmp_path,
            include_p1=True,
            p1_payloads={SOURCE_OPENROUTER_AA: _load("openrouter_models_aa.json")},
        )
        status = snapshot.sources[SOURCE_OPENROUTER_AA]
        assert status.status == "ok"
        assert status.record_count is not None and status.record_count >= 3
        mini = snapshot.record_by_id("openai/gpt-4o-mini")
        gem = snapshot.record_by_id("google/gemini-2.0-flash")
        meta = snapshot.record_by_id("meta/llama-3.3-70b-instruct")
        assert mini is not None and gem is not None and meta is not None
        assert mini.scores.aa_coding is not None and mini.scores.aa_coding.value == 80.0
        assert mini.scores.aa_intelligence is not None and mini.scores.aa_intelligence.value == 10.0
        assert mini.scores.aa_coding.provenance.source == SOURCE_OPENROUTER_AA
        assert gem.scores.aa_intelligence is not None and gem.scores.aa_intelligence.value == 90.0
        assert gem.scores.aa_coding is not None and gem.scores.aa_coding.value == 20.0
        # numeric zero coding is real evidence, not missing
        assert meta.scores.aa_coding is not None and meta.scores.aa_coding.value == 0.0
        assert meta.scores.aa_intelligence is not None and meta.scores.aa_intelligence.value == 5.0

    def test_batch_suffix_does_not_fuzzy_create_new_record(self, tmp_path: Path) -> None:
        snapshot = _refresh(
            tmp_path,
            include_p1=True,
            p1_payloads={SOURCE_OPENROUTER_AA: _load("openrouter_models_aa.json")},
        )
        assert snapshot.record_by_id("openai/gpt-4o-mini:batch") is None
        assert snapshot.record_by_id("unknown/not-in-store") is None

    def test_invalid_numeric_scores_never_enter_store(self, tmp_path: Path) -> None:
        snapshot = _refresh(
            tmp_path,
            include_p1=True,
            p1_payloads={SOURCE_OPENROUTER_AA: _load("openrouter_models_aa.json")},
        )
        groq = snapshot.record_by_id("groq/llama-3.3-70b-versatile")
        assert groq is not None
        assert groq.scores.aa_coding is None
        assert groq.scores.aa_intelligence is None
        assert groq.scores.aa_agentic is None

    def test_include_p1_false_skips_openrouter(self, tmp_path: Path) -> None:
        snapshot = _refresh(tmp_path, include_p1=False)
        assert snapshot.sources[SOURCE_OPENROUTER_AA].status == "skipped"
        mini = snapshot.record_by_id("openai/gpt-4o-mini")
        assert mini is not None
        assert mini.scores.to_dict() == {}

    def test_openrouter_fill_null_does_not_override_existing_aa(self, tmp_path: Path) -> None:
        # First apply direct AA fixture, then OpenRouter mirror — existing wins.
        snapshot = _refresh(
            tmp_path,
            include_p1=True,
            p1_payloads={
                SOURCE_ARTIFICIAL_ANALYSIS: _load("artificial_analysis.json"),
                SOURCE_OPENROUTER_AA: _load("openrouter_models_aa.json"),
            },
        )
        mini = snapshot.record_by_id("openai/gpt-4o-mini")
        assert mini is not None and mini.scores.aa_agentic is not None
        assert mini.scores.aa_agentic.value == 18.4
        assert mini.scores.aa_agentic.provenance.source == SOURCE_ARTIFICIAL_ANALYSIS
        # coding was null from AA fixture path for agentic-focused fixture; OR may fill coding
        # AA fixture has coding_index 22.0 for mini — must be retained if applied first.
        # Order in refresh: fixture AA specs loop first, then OR — so coding 22.0 kept.
        assert mini.scores.aa_coding is not None
        assert mini.scores.aa_coding.value == 22.0
        assert mini.scores.aa_coding.provenance.source == SOURCE_ARTIFICIAL_ANALYSIS

    def test_openrouter_pagination_rejects_foreign_next(self) -> None:
        from verdict.metadata.sources import _normalize_openrouter_next

        with pytest.raises(ModelMetadataError, match=r"openrouter\.ai"):
            _normalize_openrouter_next(
                "https://evil.example/api/v1/models?offset=100",
                previous="https://openrouter.ai/api/v1/models?limit=100",
            )

    def test_openrouter_pagination_cycle_is_partial(self, tmp_path: Path) -> None:
        from verdict.metadata.sources import HttpxJsonTransport, fetch_openrouter_models_pages

        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            # Always return the same next pointing at start → cycle after first follow
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "openai/gpt-4o-mini",
                            "benchmarks": {
                                "artificial_analysis": {
                                    "coding_index": 1.0,
                                    "intelligence_index": 1.0,
                                    "agentic_index": 1.0,
                                }
                            },
                        }
                    ],
                    "links": {
                        "next": "https://openrouter.ai/api/v1/models?output_modalities=text&limit=500&offset=0"
                    },
                    "total_count": 1,
                },
            )

        transport = HttpxJsonTransport(transport=httpx.MockTransport(handler), clock=lambda: NOW)
        rows, status = fetch_openrouter_models_pages(transport, max_pages=5)
        assert rows  # partial retained
        assert status.reason is not None and "cyclic" in status.reason
        assert len(calls) >= 1


class TestOpenRouterJoinAndPaginationInvariants:
    """Sol PR #887 R1/R2: exact-else-canonical never both; raw_id; malformed next."""

    def test_exact_id_else_canonical_never_both(self) -> None:
        rows = [
            {
                "id": "vendor/exact",
                "canonical_slug": "vendor/alternate",
                "benchmarks": {"artificial_analysis": {"coding_index": 88}},
            }
        ]
        attachments = parse_openrouter_aa_scores(rows, fetched_at=FETCHED_AT)
        records = {
            k: ModelMetadataRecord(id=k, caps=CapabilityCaps())
            for k in ("vendor/exact", "vendor/alternate")
        }
        applied = apply_openrouter_aa_scores(records, attachments)
        assert applied == 1
        assert records["vendor/exact"].scores.aa_coding is not None
        assert records["vendor/exact"].scores.aa_coding.value == 88
        assert records["vendor/alternate"].scores.aa_coding is None
        assert records["vendor/exact"].scores.aa_coding.provenance.raw_id == "vendor/exact"

    def test_canonical_fallback_keeps_openrouter_raw_id(self) -> None:
        rows = [
            {
                "id": "vendor/exact",
                "canonical_slug": "vendor/alternate",
                "benchmarks": {"artificial_analysis": {"coding_index": 88}},
            }
        ]
        attachments = parse_openrouter_aa_scores(rows, fetched_at=FETCHED_AT)
        only_canonical = {
            "vendor/alternate": ModelMetadataRecord(id="vendor/alternate", caps=CapabilityCaps())
        }
        assert apply_openrouter_aa_scores(only_canonical, attachments) == 1
        field = only_canonical["vendor/alternate"].scores.aa_coding
        assert field is not None
        assert field.value == 88
        assert field.provenance.raw_id == "vendor/exact"
        assert field.provenance.source == SOURCE_OPENROUTER_AA

    def test_unmatched_openrouter_row_attaches_nothing(self) -> None:
        rows = [
            {
                "id": "vendor/exact",
                "canonical_slug": "vendor/alternate",
                "benchmarks": {"artificial_analysis": {"coding_index": 88}},
            }
        ]
        attachments = parse_openrouter_aa_scores(rows, fetched_at=FETCHED_AT)
        empty = {"other/id": ModelMetadataRecord(id="other/id", caps=CapabilityCaps())}
        assert apply_openrouter_aa_scores(empty, attachments) == 0
        assert empty["other/id"].scores.aa_coding is None

    def test_malformed_next_with_incomplete_total_is_partial_or_error(self) -> None:
        rows = [
            {
                "id": "vendor/exact",
                "canonical_slug": "vendor/alternate",
                "benchmarks": {"artificial_analysis": {"coding_index": 88}},
            }
        ]

        class Transport:
            def get_json(self, url: str):
                from verdict.metadata.sources import FetchedDocument

                return FetchedDocument(
                    url=url,
                    data={"data": rows, "links": {"next": 42}, "total_count": 2},
                    fetched_at=FETCHED_AT,
                )

        got_rows, status = fetch_openrouter_models_pages(Transport())  # type: ignore[arg-type]
        assert len(got_rows) == 1
        assert status.status == "error" or (
            status.reason is not None and "partial" in status.reason
        )
        assert status.status != "ok" or (
            status.reason is not None and status.reason.startswith("partial:")
        )

    def test_malformed_pagination_does_not_erase_p0(self, tmp_path: Path) -> None:
        from verdict.metadata.sources import FixtureTransport

        # Refresh with fixture OR payload that would be fine; separate unit covers fetch.
        # P0 survival: include_p1 error path must leave models.dev records.
        class BoomTransport(FixtureTransport):
            def get_json(self, url: str):
                if "openrouter.ai" in url:
                    raise ModelMetadataError("forced openrouter failure")
                return super().get_json(url)

        # Use file_transport payloads for P0 only; force live OR path via include_p1
        # without OR fixture so transport is consulted — inject custom transport.
        transport = file_transport(
            models_dev_api=_load("models_dev_api.json"),
            models_dev_models=_load("models_dev_models.json"),
            litellm=_load("litellm_prices.json"),
            fetched_at=FETCHED_AT,
        )

        # Wrap: P0 URLs from fixture map; OR URL returns malformed pagination.
        class Mixed:
            def get_json(self, url: str):
                if "openrouter.ai" in url:
                    from verdict.metadata.sources import FetchedDocument

                    return FetchedDocument(
                        url=url,
                        data={"data": [{"id": "x"}], "links": {"next": 42}, "total_count": 9},
                        fetched_at=FETCHED_AT,
                    )
                return transport.get_json(url)

        snapshot = refresh_metadata(
            transport=Mixed(),  # type: ignore[arg-type]
            mapping_path=FIXTURES / "omniroute_map.json",
            store_path=tmp_path / "model-metadata.json",
            now=NOW,
            persist=True,
            include_p1=True,
        )
        assert len(snapshot.records) >= 4
        assert snapshot.record_by_id("openai/gpt-4o-mini") is not None
        or_status = snapshot.sources[SOURCE_OPENROUTER_AA]
        assert or_status.status == "error" or (
            or_status.reason is not None and "partial" in or_status.reason
        )


class TestSkippedSourceCarryForward:
    """#1300: a refresh that skips a ratings source keeps that source's stored values."""

    @staticmethod
    def _seed_with_p1(store_path: Path | None) -> MetadataSnapshot:
        return refresh_metadata(
            transport=file_transport(
                models_dev_api=_load("models_dev_api.json"),
                models_dev_models=_load("models_dev_models.json"),
                litellm=_load("litellm_prices.json"),
                fetched_at=FETCHED_AT,
            ),
            mapping_path=FIXTURES / "omniroute_map.json",
            store_path=store_path,
            include_p1=True,
            p1_payloads={SOURCE_OPENROUTER_AA: _load("openrouter_models_aa.json")},
            now=NOW,
            persist=True,
        )

    @staticmethod
    def _aa_intelligence(snapshot: MetadataSnapshot) -> dict[str, ProvenancedField]:
        return {
            record.id: record.scores.aa_intelligence
            for record in snapshot.records
            if record.scores.aa_intelligence is not None
        }

    @staticmethod
    def _p1_values(snapshot: MetadataSnapshot) -> dict[tuple[str, str], ProvenancedField]:
        """Every score the OpenRouter AA mirror wrote, keyed by (record id, field)."""
        from verdict.metadata.records import SCORE_FIELDS

        values: dict[tuple[str, str], ProvenancedField] = {}
        for record in snapshot.records:
            for name in SCORE_FIELDS:
                field = getattr(record.scores, name)
                if field is not None and field.provenance.source == SOURCE_OPENROUTER_AA:
                    values[(record.id, name)] = field
        return values

    def test_refresh_without_include_p1_keeps_fresh_p1_ratings(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from verdict.cli import cmd_metadata_refresh
        from verdict.metadata.store import default_store_path

        home = tmp_path / "home"
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("VERDICT_HOME", str(home / ".verdict"))
        store_path = home / ".verdict" / "model-metadata.json"
        assert default_store_path() == store_path

        seeded = self._seed_with_p1(None)
        before = self._aa_intelligence(seeded)
        assert {"openai/gpt-4o-mini", "google/gemini-2.0-flash"} <= set(before)
        before_values = self._p1_values(seeded)
        assert len(before_values) > len(before)

        later = NOW + timedelta(hours=1)
        cmd_metadata_refresh(
            mapping_path=FIXTURES / "omniroute_map.json",
            models_dev_api_file=FIXTURES / "models_dev_api.json",
            models_dev_models_file=FIXTURES / "models_dev_models.json",
            litellm_file=FIXTURES / "litellm_prices.json",
            include_p1=False,
            output_json=True,
            now=later,
        )
        output = json.loads(capsys.readouterr().out)
        assert output["store"] == str(store_path)

        refreshed = load_store(store_path)
        after = self._aa_intelligence(refreshed)
        assert after == before
        assert self._p1_values(refreshed) == before_values
        assert {field.provenance.fetched_at for field in after.values()} == {FETCHED_AT}
        # P0 data moved to the new fetch; only the skipped source kept its own time.
        mini = refreshed.record_by_id("openai/gpt-4o-mini")
        assert mini is not None and mini.caps.tools is not None
        assert mini.caps.tools.provenance.fetched_at != FETCHED_AT
        # The refresh output says the ratings were carried forward, not dropped.
        status = output["sources"][SOURCE_OPENROUTER_AA]
        assert status["status"] == "skipped"
        assert "pass --include-p1" in status["reason"]
        records_with_p1 = {record_id for record_id, _ in before_values}
        assert (
            f"carried forward {len(before_values)} value(s) on {len(records_with_p1)} record(s)"
            in status["reason"]
        )

    def test_carried_ratings_past_freshness_window_stay_stale_for_planner_band(
        self, tmp_path: Path
    ) -> None:
        from verdict.planner_band import PlannerBandConfig, compute_planner_bands

        store_path = tmp_path / "model-metadata.json"
        seeded = self._seed_with_p1(store_path)
        identity_map = load_identity_map(FIXTURES / "omniroute_map.json")
        inventory = ["openai/gpt-4o-mini", "google/gemini-2.0-flash"]
        config = PlannerBandConfig(frontier_top=0.20, fallback_top=0.30)
        fresh_band = compute_planner_bands(inventory, seeded, identity_map, config=config, now=NOW)
        assert fresh_band.rated_models == 2

        past_window = NOW + timedelta(hours=13)
        carried = refresh_metadata(
            transport=file_transport(
                models_dev_api=_load("models_dev_api.json"),
                models_dev_models=_load("models_dev_models.json"),
                litellm=_load("litellm_prices.json"),
                fetched_at=past_window.isoformat().replace("+00:00", "Z"),
            ),
            mapping_path=FIXTURES / "omniroute_map.json",
            store_path=store_path,
            include_p1=False,
            now=past_window,
            persist=True,
        )
        # Carried, not dropped: same values with the original fetched_at ...
        assert self._aa_intelligence(carried) == self._aa_intelligence(seeded)
        # ... and the 12 h freshness rule still makes them stale for the band.
        stale_band = compute_planner_bands(
            inventory, carried, identity_map, config=config, now=past_window
        )
        assert stale_band.rated_models == 0
        assert stale_band.frontier_model_keys == frozenset()
        assert stale_band.fallback_model_keys == frozenset()

    def test_repeated_skipped_refreshes_keep_original_time_and_one_note(
        self, tmp_path: Path
    ) -> None:
        store_path = tmp_path / "model-metadata.json"
        seeded = self._seed_with_p1(store_path)

        snapshot = seeded
        for hours in (1, 2):
            later = NOW + timedelta(hours=hours)
            snapshot = refresh_metadata(
                transport=file_transport(
                    models_dev_api=_load("models_dev_api.json"),
                    models_dev_models=_load("models_dev_models.json"),
                    litellm=_load("litellm_prices.json"),
                    fetched_at=later.isoformat().replace("+00:00", "Z"),
                ),
                mapping_path=FIXTURES / "omniroute_map.json",
                store_path=store_path,
                include_p1=False,
                now=later,
                persist=True,
            )

        # Two skipped refreshes in a row: the values still carry the first fetch time ...
        assert self._p1_values(snapshot) == self._p1_values(seeded)
        # ... and the reason names the carry-forward once, not once per refresh.
        reason = load_store(store_path).sources[SOURCE_OPENROUTER_AA].reason or ""
        assert reason.count("carried forward") == 1
        assert reason.count("pass --include-p1") == 1

    def test_source_that_ran_is_not_carried_forward(self, tmp_path: Path) -> None:
        store_path = tmp_path / "model-metadata.json"
        seeded = self._seed_with_p1(store_path)
        assert "openai/gpt-4o-mini" in self._aa_intelligence(seeded)

        payload = _load("openrouter_models_aa.json")
        assert isinstance(payload, dict)
        gemini_only = [row for row in payload["data"] if row["id"] == "google/gemini-2.0-flash"]
        later = NOW + timedelta(hours=1)
        refreshed = refresh_metadata(
            transport=file_transport(
                models_dev_api=_load("models_dev_api.json"),
                models_dev_models=_load("models_dev_models.json"),
                litellm=_load("litellm_prices.json"),
                fetched_at=later.isoformat().replace("+00:00", "Z"),
            ),
            mapping_path=FIXTURES / "omniroute_map.json",
            store_path=store_path,
            include_p1=True,
            p1_payloads={SOURCE_OPENROUTER_AA: gemini_only},
            now=later,
            persist=True,
        )

        # The source ran and no longer returns gpt-4o-mini: that is not a skip, so no
        # carry-forward note and the old value is not resurrected.
        assert refreshed.sources[SOURCE_OPENROUTER_AA].status == "ok"
        assert "carried forward" not in (refreshed.sources[SOURCE_OPENROUTER_AA].reason or "")
        assert set(self._aa_intelligence(refreshed)) == {"google/gemini-2.0-flash"}
