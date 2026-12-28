"""Collect provider hits, apply disclosure, and compile ContextUnits."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from pathlib import Path

from verdict.context_pack import ContextUnit
from verdict.providers.adrs import AdrProvider
from verdict.providers.code import CodeIntelligenceProvider
from verdict.providers.disclosure import disclose_hits
from verdict.providers.docs import DocsProvider
from verdict.providers.hindsight import HindsightProvider
from verdict.providers.protocol import ContextProvider, ProviderHit, ProviderOutcome, ProviderQuery
from verdict.providers.research import ResearchProvider
from verdict.providers.sha import resolve_source_sha, tag_source_sha


def default_providers() -> tuple[ContextProvider, ...]:
    return (
        DocsProvider(),
        AdrProvider(),
        HindsightProvider(),
        CodeIntelligenceProvider(),
        ResearchProvider(),
    )


def _digest(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def _unit_id(provider_id: str, key: str) -> str:
    return hashlib.sha256(f"{provider_id}:{key}".encode()).hexdigest()[:24]


def hits_to_units(disclosed: Sequence[tuple[ProviderHit, str, str]]) -> tuple[ContextUnit, ...]:
    units: list[ContextUnit] = []
    for hit, level, content in disclosed:
        tagged = tag_source_sha(content, hit.source_sha)
        units.append(
            ContextUnit(
                unit_id=_unit_id(hit.provider_id, hit.key),
                slot_type="evidence",
                key=hit.key,
                content=tagged,
                source_uri=hit.source_uri,
                source_digest=_digest(tagged),
                revision=hit.source_sha,
                span=hit.span,
                trust=hit.trust,
                authority=hit.authority,
                transform_lineage=("provider", hit.provider_id, level),
            )
        )
    return tuple(units)


def _invoke(provider: ContextProvider, query: ProviderQuery) -> ProviderOutcome:
    try:
        return provider.retrieve(query)
    except Exception:
        return ProviderOutcome(
            provider_id=provider.provider_id,
            omission=f"{provider.provider_id}:provider_error",
            source_sha=query.source_sha,
        )


def collect_provider_outcomes(
    query: ProviderQuery, *, providers: Sequence[ContextProvider] | None = None
) -> tuple[ProviderOutcome, ...]:
    """Invoke every provider with a fail-open timeout."""
    selected = tuple(providers) if providers is not None else default_providers()
    outcomes: list[ProviderOutcome] = []
    timeout = max(0.0, float(query.timeout_seconds))
    deadline = time.monotonic() + timeout
    pool = ThreadPoolExecutor(max_workers=max(1, len(selected)))
    try:
        futures = [(provider, pool.submit(_invoke, provider, query)) for provider in selected]
        for provider, future in futures:
            if future.done():
                try:
                    outcomes.append(future.result(timeout=0))
                except Exception:
                    outcomes.append(
                        ProviderOutcome(
                            provider_id=provider.provider_id,
                            omission=f"{provider.provider_id}:provider_error",
                            source_sha=query.source_sha,
                        )
                    )
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                outcomes.append(
                    ProviderOutcome(
                        provider_id=provider.provider_id,
                        omission=f"{provider.provider_id}:timeout",
                        timed_out=True,
                        source_sha=query.source_sha,
                    )
                )
                continue
            try:
                outcomes.append(future.result(timeout=remaining))
            except FuturesTimeout:
                outcomes.append(
                    ProviderOutcome(
                        provider_id=provider.provider_id,
                        omission=f"{provider.provider_id}:timeout",
                        timed_out=True,
                        source_sha=query.source_sha,
                    )
                )
            except Exception:
                outcomes.append(
                    ProviderOutcome(
                        provider_id=provider.provider_id,
                        omission=f"{provider.provider_id}:provider_error",
                        source_sha=query.source_sha,
                    )
                )
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return tuple(outcomes)


def collect_provider_units(
    *,
    repo: Path,
    query: str,
    token_budget: int,
    source_sha: str | None = None,
    timeout_seconds: float = 1.5,
    node_id: str = "",
    owned_files: tuple[str, ...] = (),
    required_context: tuple[str, ...] = (),
    run_dir: Path | None = None,
    symbols: tuple[str, ...] = (),
    depends_on: tuple[str, ...] = (),
    providers: Sequence[ContextProvider] | None = None,
) -> tuple[tuple[ContextUnit, ...], tuple[str, ...], str]:
    """Return disclosed units, named omissions, and the observed source SHA."""
    sha = source_sha or resolve_source_sha(repo)
    request = ProviderQuery(
        repo=repo,
        query=query,
        source_sha=sha,
        token_budget=token_budget,
        timeout_seconds=timeout_seconds,
        node_id=node_id,
        owned_files=owned_files,
        required_context=required_context,
        run_dir=run_dir,
        symbols=symbols,
        depends_on=depends_on,
    )
    outcomes = collect_provider_outcomes(request, providers=providers)
    hits: list[ProviderHit] = []
    omissions: list[str] = []
    for outcome in outcomes:
        hits.extend(outcome.hits)
        if outcome.omission:
            omissions.append(outcome.omission)
        elif not outcome.hits:
            omissions.append(f"{outcome.provider_id}:empty")
    disclosed = disclose_hits(hits, token_budget=token_budget)
    return hits_to_units(disclosed), tuple(dict.fromkeys(omissions)), sha
