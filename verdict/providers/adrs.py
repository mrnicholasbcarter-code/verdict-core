"""Architecture decision record provider."""

from __future__ import annotations

from pathlib import Path

from verdict.providers.protocol import ProviderHit, ProviderOutcome, ProviderQuery
from verdict.providers.redact import redact_before_egress

_MAX_FILE_BYTES = 12_288
_MAX_HITS = 4


def _read(path: Path) -> str | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if len(data) > _MAX_FILE_BYTES:
        data = data[:_MAX_FILE_BYTES]
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


class AdrProvider:
    provider_id = "adrs"

    def retrieve(self, query: ProviderQuery) -> ProviderOutcome:
        adr_dir = query.repo / "docs" / "adr"
        if not adr_dir.is_dir():
            return ProviderOutcome(
                provider_id=self.provider_id,
                omission="adrs:directory_missing",
                source_sha=query.source_sha,
            )
        needles = [
            item.lower()
            for item in (*query.required_context, *query.query.split())
            if "adr" in item.lower() or item.lower().startswith("docs/adr/")
        ]
        terms = [part.lower() for part in query.query.split() if len(part) >= 4][:10]
        hits: list[ProviderHit] = []
        for path in sorted(adr_dir.glob("ADR-*.md")):
            rel = str(path.relative_to(query.repo)).replace("\\", "/")
            text = _read(path)
            if not text:
                continue
            haystack = f"{rel}\n{text}".lower()
            matched = False
            if (
                (needles and any(needle in haystack or needle in rel.lower() for needle in needles))
                or (terms and any(term in haystack for term in terms))
                or (not needles and not terms)
            ):
                matched = True
            if not matched:
                continue
            excerpt = redact_before_egress(text.strip())
            title = excerpt.splitlines()[0][:160] if excerpt else path.name
            hits.append(
                ProviderHit(
                    provider_id=self.provider_id,
                    key=f"adr:{path.stem}",
                    content_l0=f"{path.stem}: {title}",
                    content_l1=excerpt[:700],
                    content_l2=excerpt[:2400],
                    source_uri=rel,
                    source_sha=query.source_sha,
                    authority="adr",
                    trust="verified",
                )
            )
            if len(hits) >= _MAX_HITS:
                break
        if not hits:
            return ProviderOutcome(
                provider_id=self.provider_id,
                omission="adrs:no_matching_decision",
                source_sha=query.source_sha,
            )
        return ProviderOutcome(
            provider_id=self.provider_id, hits=tuple(hits), source_sha=query.source_sha
        )
