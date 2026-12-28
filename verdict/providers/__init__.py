"""Context providers for docs, ADRs, Hindsight, code intelligence and research."""

from verdict.providers.adrs import AdrProvider
from verdict.providers.code import CodeIntelligenceProvider
from verdict.providers.collect import collect_provider_units, default_providers
from verdict.providers.disclosure import disclose_hits
from verdict.providers.docs import DocsProvider
from verdict.providers.hindsight import HindsightProvider, resolve_hindsight_endpoint
from verdict.providers.protocol import ProviderHit, ProviderOutcome, ProviderQuery
from verdict.providers.research import ResearchProvider
from verdict.providers.sha import resolve_source_sha, tag_source_sha

__all__ = [
    "AdrProvider",
    "CodeIntelligenceProvider",
    "DocsProvider",
    "HindsightProvider",
    "ProviderHit",
    "ProviderOutcome",
    "ProviderQuery",
    "ResearchProvider",
    "collect_provider_units",
    "default_providers",
    "disclose_hits",
    "resolve_hindsight_endpoint",
    "resolve_source_sha",
    "tag_source_sha",
]
