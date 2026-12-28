"""Project documentation provider."""

from __future__ import annotations

import hashlib
from pathlib import Path

from verdict.providers.protocol import (
    ProviderHit,
    ProviderOutcome,
    ProviderQuery,
    contained_repo_path,
)
from verdict.providers.redact import redact_before_egress

_DOC_NAMES = ("README.md", "AGENTS.md", "CONTRIBUTING.md", "ETHOS.md")
_MAX_FILE_BYTES = 16_384
_MAX_HITS = 4


def _terms(query: str) -> tuple[str, ...]:
    words = [part.strip(".,:;()[]{}").lower() for part in query.split()]
    return tuple(word for word in words if len(word) >= 4)[:12]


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


class DocsProvider:
    provider_id = "docs"

    def retrieve(self, query: ProviderQuery) -> ProviderOutcome:
        terms = _terms(query.query)
        candidates: list[Path] = []
        for name in _DOC_NAMES:
            path = contained_repo_path(query.repo, name)
            if path is not None and path.is_file():
                candidates.append(path)
        docs_dir = contained_repo_path(query.repo, "docs")
        if docs_dir is not None and docs_dir.is_dir():
            for path in sorted(docs_dir.glob("*.md"))[:20]:
                contained = contained_repo_path(query.repo, path)
                if contained is not None:
                    candidates.append(contained)
        for rel in query.required_context:
            path = contained_repo_path(query.repo, rel)
            if path is not None and path.is_file() and path.suffix.lower() in {".md", ".txt"}:
                candidates.append(path)
        hits: list[ProviderHit] = []
        seen: set[str] = set()
        root = query.repo.resolve()
        for path in candidates:
            try:
                rel = str(path.resolve().relative_to(root)).replace("\\", "/")
            except ValueError:
                continue
            if rel in seen:
                continue
            seen.add(rel)
            text = _read(path)
            if not text:
                continue
            lowered = text.lower()
            if (
                terms
                and not any(term in lowered or term in rel.lower() for term in terms)
                and rel not in query.required_context
            ):
                continue
            excerpt = redact_before_egress(text.strip())
            first = excerpt.splitlines()[0][:160] if excerpt else rel
            hits.append(
                ProviderHit(
                    provider_id=self.provider_id,
                    key=f"docs:{rel}",
                    content_l0=f"{rel}: {first}",
                    content_l1=excerpt[:600],
                    content_l2=excerpt[:2400],
                    source_uri=rel,
                    source_sha=query.source_sha,
                    authority="docs",
                    trust="observed",
                )
            )
            if len(hits) >= _MAX_HITS:
                break
        if not hits:
            return ProviderOutcome(
                provider_id=self.provider_id,
                omission="docs:no_matching_document",
                source_sha=query.source_sha,
            )
        digest = hashlib.sha256("".join(hit.content_l0 for hit in hits).encode()).hexdigest()[:12]
        return ProviderOutcome(
            provider_id=self.provider_id,
            hits=tuple(hits),
            source_sha=query.source_sha,
            extra={"digest": digest},
        )
