"""Typed contracts for context providers.

Providers retrieve advisory evidence only. They never admit a route, change
policy, or write durable memory. Every hit is tagged with the repository
``source_sha`` observed at retrieval time.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

PROVIDER_SCHEMA_VERSION = "verdict.providers/v1"
DEFAULT_TIMEOUT_SECONDS = 1.5
UNKNOWN_SHA = "unknown"


@dataclass(frozen=True)
class ProviderQuery:
    """One bounded retrieval request shared by every provider."""

    repo: Path
    query: str
    source_sha: str
    token_budget: int = 2048
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    node_id: str = ""
    owned_files: tuple[str, ...] = ()
    required_context: tuple[str, ...] = ()
    run_dir: Path | None = None
    symbols: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()


def contained_repo_path(repo: Path, candidate: str | Path) -> Path | None:
    """Return a resolved path only when it stays inside ``repo``."""
    try:
        root = repo.resolve()
        raw = Path(candidate)
        resolved = raw.resolve() if raw.is_absolute() else (root / raw).resolve()
        resolved.relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return None
    return resolved


@dataclass(frozen=True)
class ProviderHit:
    """One cited fact at three disclosure levels."""

    provider_id: str
    key: str
    content_l0: str
    content_l1: str
    content_l2: str
    source_uri: str
    source_sha: str
    span: Mapping[str, int] | None = None
    authority: str = "provider"
    trust: str = "observed"


@dataclass(frozen=True)
class ProviderOutcome:
    """Result of one provider invocation, including named gaps."""

    provider_id: str
    hits: tuple[ProviderHit, ...] = ()
    omission: str | None = None
    timed_out: bool = False
    source_sha: str = UNKNOWN_SHA
    schema_version: str = PROVIDER_SCHEMA_VERSION
    extra: Mapping[str, Any] = field(default_factory=dict)


class ContextProvider(Protocol):
    """A fail-open, timeout-bounded context provider."""

    provider_id: str

    def retrieve(self, query: ProviderQuery) -> ProviderOutcome:
        """Return hits or a named omission. Must not raise to the caller."""


HttpTransport = Callable[[str, bytes, float, Mapping[str, str]], tuple[int, bytes]]
