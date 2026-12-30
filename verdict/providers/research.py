"""Research-result provider: predecessor artifacts already settled by the run."""

from __future__ import annotations

import json
from pathlib import Path

from verdict.providers.protocol import (
    ProviderHit,
    ProviderOutcome,
    ProviderQuery,
    contained_repo_path,
)
from verdict.providers.redact import redact_before_egress

_MAX_OUTPUT = 32_768


def _load_result(path: Path) -> dict[str, object] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


class ResearchProvider:
    provider_id = "research"

    def retrieve(self, query: ProviderQuery) -> ProviderOutcome:
        if query.run_dir is None:
            return ProviderOutcome(
                provider_id=self.provider_id,
                omission="research:run_dir_absent",
                source_sha=query.source_sha,
            )
        results = query.run_dir / "results"
        if not results.is_dir():
            return ProviderOutcome(
                provider_id=self.provider_id,
                omission="research:results_absent",
                source_sha=query.source_sha,
            )
        allowed = tuple(item for item in query.depends_on if item.strip())
        if not allowed:
            return ProviderOutcome(
                provider_id=self.provider_id,
                omission="research:no_predecessors",
                source_sha=query.source_sha,
            )
        hits: list[ProviderHit] = []
        for node_id in allowed:
            path = contained_repo_path(results, f"{node_id}.json")
            if path is None or not path.is_file():
                continue
            payload = _load_result(path)
            if payload is None:
                continue
            recorded = str(payload.get("node_id") or path.stem)
            if recorded != node_id:
                continue
            output = redact_before_egress(str(payload.get("output") or ""))[:_MAX_OUTPUT]
            if not output.strip():
                continue
            hits.append(
                ProviderHit(
                    provider_id=self.provider_id,
                    key=f"research:{node_id}",
                    content_l0=f"{node_id}: {output[:160]}",
                    content_l1=output[:800],
                    content_l2=output,
                    source_uri=f"urn:verdict:run:{query.run_dir.name}:{node_id}:validated",
                    source_sha=str(payload.get("git_head") or query.source_sha),
                    authority="research",
                    trust="verified",
                )
            )
        if not hits:
            return ProviderOutcome(
                provider_id=self.provider_id,
                omission="research:no_validated_output",
                source_sha=query.source_sha,
            )
        return ProviderOutcome(
            provider_id=self.provider_id, hits=tuple(hits), source_sha=query.source_sha
        )
