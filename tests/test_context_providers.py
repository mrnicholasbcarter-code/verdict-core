"""Provider stack: docs, ADRs, Hindsight, code, research, disclosure, SHA tags."""

from __future__ import annotations

import json
import time
from pathlib import Path

from verdict.providers.adrs import AdrProvider
from verdict.providers.code import CodeIntelligenceProvider
from verdict.providers.collect import collect_provider_units
from verdict.providers.disclosure import disclose_hits
from verdict.providers.docs import DocsProvider
from verdict.providers.hindsight import HindsightProvider, resolve_hindsight_endpoint
from verdict.providers.protocol import ProviderHit, ProviderQuery
from verdict.providers.redact import redact_before_egress
from verdict.providers.research import ResearchProvider
from verdict.providers.sha import resolve_source_sha, tag_source_sha
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.research import ResearchBasis


def _query(repo: Path, **kwargs: object) -> ProviderQuery:
    payload = {
        "repo": repo,
        "query": "compute_widget ADR-050 context",
        "source_sha": "a" * 40,
        "token_budget": 1024,
        "timeout_seconds": 0.5,
        "owned_files": ("pkg/widget.py",),
        "required_context": ("docs/design.md",),
        "symbols": ("compute_widget",),
    }
    payload.update(kwargs)
    return ProviderQuery(**payload)  # type: ignore[arg-type]


def _repo(tmp_path: Path) -> Path:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "docs" / "adr").mkdir(parents=True)
    (tmp_path / "pkg" / "widget.py").write_text(
        "def compute_widget(value: int) -> int:\n    return value + 1\n"
    )
    (tmp_path / "docs" / "design.md").write_text("compute_widget keeps its integer contract.\n")
    (tmp_path / "README.md").write_text("Verdict context providers for compute_widget.\n")
    (tmp_path / "docs" / "adr" / "ADR-050-hindsight-memory-of-record.md").write_text(
        "# ADR-050: Hindsight is the memory of record\n\nHindsight stores decisions.\n"
    )
    return tmp_path


def test_docs_provider_returns_cited_hits(tmp_path: Path) -> None:
    outcome = DocsProvider().retrieve(_query(_repo(tmp_path)))
    assert outcome.hits
    assert all(hit.source_sha == "a" * 40 for hit in outcome.hits)
    assert any("compute_widget" in hit.content_l2 for hit in outcome.hits)


def test_adr_provider_returns_matching_decision(tmp_path: Path) -> None:
    outcome = AdrProvider().retrieve(_query(_repo(tmp_path)))
    assert outcome.hits
    assert outcome.hits[0].source_uri.startswith("docs/adr/")
    assert outcome.hits[0].source_sha == "a" * 40


def test_code_provider_finds_owned_symbol(tmp_path: Path) -> None:
    outcome = CodeIntelligenceProvider().retrieve(_query(_repo(tmp_path)))
    assert outcome.hits
    assert any("compute_widget" in hit.content_l0 for hit in outcome.hits)


def test_research_provider_reads_validated_results(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    run_dir = tmp_path / "run-1"
    results = run_dir / "results"
    results.mkdir(parents=True)
    (results / "research.json").write_text(
        json.dumps(
            {
                "node_id": "research",
                "output": "SETTLED_VALUE alpha",
                "git_head": "b" * 40,
                "kind": "research",
            }
        )
    )
    outcome = ResearchProvider().retrieve(_query(repo, run_dir=run_dir, depends_on=("research",)))
    assert outcome.hits
    assert "SETTLED_VALUE alpha" in outcome.hits[0].content_l2
    assert outcome.hits[0].source_uri.startswith("urn:verdict:run:")


def test_hindsight_redacts_query_before_egress(tmp_path: Path) -> None:
    seen: dict[str, bytes] = {}

    def transport(
        url: str, body: bytes, timeout: float, headers: dict[str, str]
    ) -> tuple[int, bytes]:
        seen["body"] = body
        seen["url"] = url.encode()
        return 200, json.dumps({"results": [{"id": "m1", "text": "prior decision"}]}).encode()

    provider = HindsightProvider(
        transport=transport,
        backend="local",
        environ={"VERDICT_HINDSIGHT_URL": "http://127.0.0.1:8888"},
    )
    outcome = provider.retrieve(_query(_repo(tmp_path), query="recall api_key=supersecretvalue123"))
    assert outcome.hits
    assert b"supersecretvalue123" not in seen["body"]
    assert b"[redacted]" in seen["body"] or b"api_key" in seen["body"]
    assert outcome.hits[0].source_sha == "a" * 40


def test_hindsight_timeout_fails_open(tmp_path: Path) -> None:
    def transport(
        url: str, body: bytes, timeout: float, headers: dict[str, str]
    ) -> tuple[int, bytes]:
        raise TimeoutError("slow")

    outcome = HindsightProvider(transport=transport, backend="local").retrieve(
        _query(_repo(tmp_path))
    )
    assert outcome.timed_out
    assert outcome.omission == "hindsight:timeout"
    assert outcome.hits == ()


def test_hindsight_gcp_and_cloudflare_require_urls() -> None:
    _backend, _url, omission = resolve_hindsight_endpoint(backend="gcp", environ={})
    assert omission == "hindsight:gcp_unconfigured"
    _backend, url, omission = resolve_hindsight_endpoint(
        backend="cloudflare",
        environ={"VERDICT_HINDSIGHT_CLOUDFLARE_URL": "https://hindsight.example"},
    )
    assert omission is None
    assert url == "https://hindsight.example"


def test_collect_fail_open_timeout_does_not_raise(tmp_path: Path) -> None:
    class Slow:
        provider_id = "slow"

        def retrieve(self, query: ProviderQuery) -> object:
            time.sleep(1.0)
            raise AssertionError("should have timed out")

    started = time.monotonic()
    units, omissions, sha = collect_provider_units(
        repo=_repo(tmp_path),
        query="compute_widget",
        token_budget=512,
        source_sha="c" * 40,
        timeout_seconds=0.05,
        providers=(Slow(),),  # type: ignore[arg-type]
    )
    elapsed = time.monotonic() - started
    assert units == ()
    assert "slow:timeout" in omissions
    assert sha == "c" * 40
    assert elapsed < 0.5


def test_disclosure_stays_inside_token_budget() -> None:
    hits = (
        ProviderHit(
            provider_id="docs",
            key="docs:a",
            content_l0="L0-A",
            content_l1="L1-A " * 40,
            content_l2="L2-A " * 200,
            source_uri="README.md",
            source_sha="d" * 40,
        ),
        ProviderHit(
            provider_id="docs",
            key="docs:b",
            content_l0="L0-B",
            content_l1="L1-B " * 40,
            content_l2="L2-B " * 200,
            source_uri="AGENTS.md",
            source_sha="d" * 40,
        ),
    )
    disclosed = disclose_hits(hits, token_budget=40)
    assert disclosed
    total = sum(max(1, (len(content) + 3) // 4) for _hit, _level, content in disclosed)
    assert total <= 40
    assert all("source_sha=" + "d" * 40 in content for _hit, _level, content in disclosed)
    tight = disclose_hits(hits, token_budget=12)
    assert all(level in {"L0", "L1", "L2"} for _hit, level, _content in tight)
    assert disclose_hits(hits, token_budget=0) == ()
    assert disclose_hits(hits, token_budget=-3) == ()
    huge = (
        ProviderHit(
            provider_id="docs",
            key="docs:huge",
            content_l0="H" * 400,
            content_l1="H" * 400,
            content_l2="H" * 400,
            source_uri="README.md",
            source_sha="d" * 40,
        ),
    )
    assert disclose_hits(huge, token_budget=8) == ()


def test_source_sha_tag_and_resolve(tmp_path: Path) -> None:
    tagged = tag_source_sha("fact", "e" * 40)
    assert tagged.startswith("source_sha=" + "e" * 40)
    assert resolve_source_sha(tmp_path) == "unknown"


def test_pre_egress_redaction_strips_bearer() -> None:
    redacted = redact_before_egress("Authorization: Bearer abcdefghijklmnopqrstuvwxyz")
    assert "abcdefghijklmnopqrstuvwxyz" not in redacted


def test_research_basis_node_pack_and_consumption(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    ledger = StageLedger(tmp_path / "home", "story-pack")
    basis = ResearchBasis(ledger)
    node = type(
        "Node",
        (),
        {
            "node_id": "widget",
            "objective": "compute_widget ADR-050",
            "owned_files": ("pkg/widget.py",),
            "required_context": ("docs/design.md",),
        },
    )()
    pack = basis.node_pack(node, repo=repo, token_budget=1024, query="compute_widget ADR-050")
    assert pack.units
    assert all(unit.revision for unit in pack.units)
    receipt = basis.record_context_consumption(
        pack,
        expected_digest=pack.digest,
        consumer_role="worker",
        run_id="run-1",
        story_id="story-pack",
        fence=1,
    )
    assert receipt["pack_digest"] == pack.digest
    assert ledger.fold()[-1].kind == "context_consumed"


def test_collect_includes_all_local_providers(tmp_path: Path) -> None:
    units, omissions, sha = collect_provider_units(
        repo=_repo(tmp_path),
        query="compute_widget ADR-050 context",
        token_budget=2048,
        source_sha="f" * 40,
        owned_files=("pkg/widget.py",),
        required_context=("docs/design.md",),
        symbols=("compute_widget",),
        timeout_seconds=0.3,
    )
    keys = {unit.key for unit in units}
    assert any(key.startswith("docs:") for key in keys)
    assert any(key.startswith("adr:") for key in keys)
    assert any(key.startswith("code:") for key in keys)
    assert all(unit.revision == "f" * 40 or unit.revision for unit in units)
    assert sha == "f" * 40
    assert isinstance(omissions, tuple)


def test_research_provider_does_not_leak_sibling_results(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    run_dir = tmp_path / "run-sib"
    results = run_dir / "results"
    results.mkdir(parents=True)
    (results / "research.json").write_text(
        json.dumps({"node_id": "research", "output": "PRED_ONLY", "git_head": "b" * 40})
    )
    (results / "sibling.json").write_text(
        json.dumps({"node_id": "sibling", "output": "SIBLING_LEAK", "git_head": "b" * 40})
    )
    outcome = ResearchProvider().retrieve(_query(repo, run_dir=run_dir, depends_on=("research",)))
    texts = " ".join(hit.content_l2 for hit in outcome.hits)
    assert "PRED_ONLY" in texts
    assert "SIBLING_LEAK" not in texts


def test_docs_and_code_reject_path_traversal(tmp_path: Path) -> None:
    (tmp_path / "repo").mkdir()
    repo = _repo(tmp_path / "repo")
    outsider = tmp_path / "secret.md"
    outsider.write_text("TRAVERSAL_SECRET compute_widget\n")
    py_out = tmp_path / "escape.py"
    py_out.write_text("def compute_widget(value: int) -> int:\n    return 0\n")
    docs = DocsProvider().retrieve(_query(repo, required_context=("../secret.md", str(outsider))))
    code = CodeIntelligenceProvider().retrieve(
        _query(repo, owned_files=("../escape.py", str(py_out)), symbols=("compute_widget",))
    )
    joined = " ".join(hit.content_l2 for hit in (*docs.hits, *code.hits))
    assert "TRAVERSAL_SECRET" not in joined
    assert all(not hit.source_uri.startswith("..") for hit in (*docs.hits, *code.hits))
    assert all(not Path(hit.source_uri).is_absolute() for hit in (*docs.hits, *code.hits))


def test_code_provider_reads_worktree_relative_python(tmp_path: Path) -> None:
    repo = tmp_path / ".worktrees" / "node"
    repo.mkdir(parents=True)
    (repo / "pkg").mkdir()
    (repo / "pkg" / "widget.py").write_text(
        "def compute_widget(value: int) -> int:\n    return value + 1\n"
    )
    outcome = CodeIntelligenceProvider().retrieve(
        _query(repo, owned_files=(), symbols=("compute_widget",))
    )
    assert outcome.hits
    assert any("compute_widget" in hit.content_l0 for hit in outcome.hits)


def test_collect_preserves_finished_provider_behind_slow_first(tmp_path: Path) -> None:
    import threading
    from verdict.providers.collect import collect_provider_outcomes
    from verdict.providers.protocol import ProviderOutcome

    release_slow = threading.Event()
    fast_done = threading.Event()

    class SlowFirst:
        provider_id = "slow"

        def retrieve(self, query: ProviderQuery) -> ProviderOutcome:
            release_slow.wait(timeout=2.0)
            return ProviderOutcome(provider_id=self.provider_id, source_sha=query.source_sha)

    class FastSecond:
        provider_id = "fast"

        def retrieve(self, query: ProviderQuery) -> ProviderOutcome:
            hit = ProviderHit(
                provider_id=self.provider_id,
                key="fast:1",
                source_uri="fast://1",
                source_sha=query.source_sha,
                content_l0="fast hit",
                content_l1="fast hit",
                content_l2="fast hit",
                trust="trusted",
                authority="repo",
            )
            fast_done.set()
            return ProviderOutcome(
                provider_id=self.provider_id,
                hits=(hit,),
                source_sha=query.source_sha,
            )

    try:
        outcomes = collect_provider_outcomes(
            _query(tmp_path, timeout_seconds=0.05),
            providers=(SlowFirst(), FastSecond()),
        )
    finally:
        release_slow.set()

    assert fast_done.is_set()
    by_id = {outcome.provider_id: outcome for outcome in outcomes}
    assert by_id["slow"].timed_out is True
    assert by_id["slow"].omission == "slow:timeout"
    assert by_id["fast"].timed_out is False
    assert by_id["fast"].omission is None
    assert len(by_id["fast"].hits) == 1
