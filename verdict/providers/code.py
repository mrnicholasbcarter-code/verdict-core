"""Code intelligence provider: native symbols plus optional graph tools."""

from __future__ import annotations

import ast
import shutil
import subprocess
from pathlib import Path

from verdict.providers.protocol import (
    ProviderHit,
    ProviderOutcome,
    ProviderQuery,
    contained_repo_path,
)
from verdict.providers.redact import redact_before_egress

_MAX_FILE_BYTES = 65_536
_GRAPH_DIR_NAMES = (".code-review-graph", ".code-review-graph.db")


def _read_python(path: Path) -> str | None:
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


def _symbol_hits(query: ProviderQuery) -> list[ProviderHit]:
    hits: list[ProviderHit] = []
    files = query.owned_files or query.symbols
    paths: list[Path] = []
    for rel in query.owned_files:
        path = contained_repo_path(query.repo, rel)
        if path is not None and path.suffix == ".py" and path.is_file():
            paths.append(path)
    root = query.repo.resolve()
    if not paths:
        for symbol in query.symbols:
            for path in query.repo.rglob("*.py"):
                contained = contained_repo_path(query.repo, path)
                if contained is None:
                    continue
                try:
                    relative = contained.relative_to(root)
                except ValueError:
                    continue
                if any(part.startswith(".") for part in relative.parts):
                    continue
                text = _read_python(contained)
                if text and symbol in text:
                    paths.append(contained)
                    break
    seen: set[str] = set()
    wanted = {item.lower() for item in (*query.symbols, *files) if item}
    for path in paths[:8]:
        contained = contained_repo_path(query.repo, path)
        if contained is None:
            continue
        try:
            rel = str(contained.relative_to(root)).replace("\\", "/")
        except ValueError:
            continue
        path = contained
        if rel in seen:
            continue
        seen.add(rel)
        text = _read_python(path)
        if not text:
            continue
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            name = node.name.lower()
            if (
                wanted
                and name not in wanted
                and not any(token in name for token in wanted if len(token) >= 4)
                and query.symbols
            ):
                continue
            start = getattr(node, "lineno", 1)
            end = getattr(node, "end_lineno", start)
            lines = text.splitlines()
            body = "\n".join(lines[start - 1 : end])
            excerpt = redact_before_egress(body)
            hits.append(
                ProviderHit(
                    provider_id="code",
                    key=f"code:{rel}:{node.name}",
                    content_l0=f"{rel}:{start} {node.name}",
                    content_l1=excerpt[:500],
                    content_l2=excerpt[:2000],
                    source_uri=rel,
                    source_sha=query.source_sha,
                    span={"start_line": start, "end_line": end},
                    authority="code",
                    trust="observed",
                )
            )
            if len(hits) >= 6:
                return hits
    return hits


def _graph_available(repo: Path) -> bool:
    return any((repo / name).exists() for name in _GRAPH_DIR_NAMES)


def _run_graph(query: ProviderQuery) -> tuple[ProviderHit, ...]:
    binary = shutil.which("code-review-graph")
    if binary is None or not _graph_available(query.repo):
        return ()
    target = (
        query.symbols[0] if query.symbols else (query.owned_files[0] if query.owned_files else "")
    )
    if not target:
        return ()
    try:
        result = subprocess.run(
            [binary, "query", "callers_of", target, "--repo", str(query.repo)],
            capture_output=True,
            text=True,
            timeout=query.timeout_seconds,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ()
    text = redact_before_egress((result.stdout or "").strip())
    if result.returncode != 0 or not text:
        return ()
    return (
        ProviderHit(
            provider_id="code",
            key="code:review-graph",
            content_l0=text[:160],
            content_l1=text[:600],
            content_l2=text[:2000],
            source_uri="provider://code-review-graph",
            source_sha=query.source_sha,
            authority="code-review-graph",
            trust="external-provider",
        ),
    )


class CodeIntelligenceProvider:
    provider_id = "code"

    def retrieve(self, query: ProviderQuery) -> ProviderOutcome:
        hits = _symbol_hits(query)
        hits.extend(_run_graph(query))
        if not hits:
            return ProviderOutcome(
                provider_id=self.provider_id,
                omission="code:no_symbol_facts",
                source_sha=query.source_sha,
            )
        return ProviderOutcome(
            provider_id=self.provider_id, hits=tuple(hits), source_sha=query.source_sha
        )
