"""PK1 global pack, slicer, staleness, withdrawal and miss attribution."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from verdict.context_pack import ContextPlan, estimate_tokens
from verdict.orchestration.contracts import WorkGraph, WorkNode
from verdict.orchestration.global_pack import (
    GlobalPack,
    GlobalPackError,
    NodeSlice,
    PackItem,
    ScopeTags,
    attribute_misses,
    build_global_pack,
    contradicted_item_ids,
    item_identity,
    load_global_pack,
    load_or_build_global_pack,
    pack_identity,
    pad_to_budget,
    refresh_stale_items,
    save_global_pack,
    slice_for_node,
    withdraw_contradicted,
)
from verdict.orchestration.receipt import EventLog, build_run_receipt
from verdict.orchestration.runtime import DagRuntime
from verdict.orchestration.worker_context import WorkerContext


def _git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "alpha.py").write_text(
        "def alpha_token():\n    return 'ALPHA_FACT'\n", encoding="utf-8"
    )
    (repo / "beta.py").write_text("def beta_token():\n    return 'BETA_FACT'\n", encoding="utf-8")
    (repo / "shared.md").write_text(
        "ADR-001 decision D9 applies to both nodes.\n", encoding="utf-8"
    )
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@example.test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    return repo


def _graph() -> WorkGraph:
    return WorkGraph(
        goal="Keep alpha and beta contracts",
        nodes=(
            WorkNode(
                "alpha",
                "Update alpha_token",
                owned_files=("alpha.py",),
                required_context=("shared.md",),
                verification_command=("python", "-m", "pytest"),
            ),
            WorkNode(
                "beta",
                "Update beta_token",
                owned_files=("beta.py",),
                required_context=("shared.md",),
                verification_command=("python", "-m", "pytest"),
            ),
        ),
    )


def test_global_pack_binds_sha_revisions_and_scope_tags(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path)
    pack = build_global_pack(_graph(), repo=repo)
    assert pack.repo_revision
    assert pack.source_revisions
    assert pack.items
    assert any(item.scope.shared_core for item in pack.items)
    tagged = [item for item in pack.items if item.scope.owned_files or item.scope.shared_core]
    assert tagged
    restored = GlobalPack.from_dict(pack.to_dict())
    assert restored.pack_id == pack.pack_id


def test_empty_critical_fields_fail_closed() -> None:
    with pytest.raises(GlobalPackError):
        GlobalPack.from_dict(
            {
                "schema_version": 1,
                "pack_id": "x",
                "repo_revision": "",
                "source_revisions": {"a.py": "sha256:" + "a" * 64},
                "goal": "g",
                "items": [],
            }
        )
    with pytest.raises(GlobalPackError):
        PackItem.from_dict(
            {
                "item_id": "x",
                "content": "",
                "source": "a.py",
                "source_revision": "rev",
                "claim": "c",
                "scope": {},
            }
        )


def test_slicer_is_deterministic_and_scope_matched(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path)
    pack = build_global_pack(_graph(), repo=repo)
    alpha = _graph().nodes[0]
    first = slice_for_node(pack, alpha, repo=repo)
    second = slice_for_node(pack, alpha, repo=repo)
    assert first.item_ids == second.item_ids
    assert first.context.text == second.context.text
    assert any(item.scope.shared_core for item in first.items)
    beta_only = [
        item
        for item in pack.items
        if "beta.py" in item.scope.owned_files
        and "alpha.py" not in item.scope.owned_files
        and not item.scope.shared_core
    ]
    for item in beta_only:
        assert item.item_id not in first.item_ids


def test_slicer_honours_context_plan_budget(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path)
    pack = build_global_pack(_graph(), repo=repo)
    plan = ContextPlan(
        "plan",
        "cand",
        token_budget=512,
        candidate_context_window=2048,
        output_token_reserve=256,
        tool_token_reserve=128,
    )
    sliced = slice_for_node(pack, _graph().nodes[0], repo=repo, context_plan=plan)
    assert sliced.context.budget_source == "candidate_plan"


def test_stale_source_is_refreshed_or_dropped(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path)
    pack = build_global_pack(_graph(), repo=repo)
    target = next(
        item for item in pack.items if item.source.endswith("alpha.py") or "alpha.py" in item.source
    )
    (repo / "alpha.py").write_text(
        "def alpha_token():\n    return 'ALPHA_REFRESHED'\n", encoding="utf-8"
    )
    refreshed = refresh_stale_items(pack, repo)
    served = [item for item in refreshed.items if item.source == target.source]
    assert served
    assert all(
        "ALPHA_FACT" not in item.content or "ALPHA_REFRESHED" in item.content for item in served
    )
    assert all(
        item.source_revision != target.source_revision or "ALPHA_REFRESHED" in item.content
        for item in served
    )
    (repo / "alpha.py").unlink()
    dropped = refresh_stale_items(refreshed, repo)
    assert all("alpha.py" not in item.source for item in dropped.items)


def test_contradiction_withdraws_item_for_remaining_nodes(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path)
    pack = build_global_pack(_graph(), repo=repo)
    victim = next(item for item in pack.items if not item.scope.shared_core)
    withdrawn = withdraw_contradicted(pack, f"WITHDRAW_PACK_ITEM:{victim.item_id}", node_id="alpha")
    remaining = slice_for_node(withdrawn, _graph().nodes[1], repo=repo)
    assert victim.item_id not in remaining.item_ids
    assert contradicted_item_ids(pack, f"WITHDRAW_PACK_ITEM:{victim.item_id}") == (victim.item_id,)
    assert withdrawn.pack_id != pack.pack_id


def test_miss_attribution_slicing_vs_research(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path)
    pack = build_global_pack(_graph(), repo=repo)
    alpha_slice = slice_for_node(pack, _graph().nodes[0], repo=repo)
    beta_item = next(
        (
            item
            for item in pack.items
            if "BETA_FACT" in item.content or "beta_token" in item.content
        ),
        None,
    )
    slicing_fact = "beta_token" if beta_item is not None else pack.items[-1].claim[:12]
    misses = attribute_misses(pack, alpha_slice, (slicing_fact, "NOT_IN_PACK_FACT_XYZ"))
    assert misses.research_miss >= 1
    assert "NOT_IN_PACK_FACT_XYZ" in misses.research_facts
    if beta_item is not None and beta_item.item_id not in alpha_slice.item_ids:
        assert misses.slicing_miss >= 1


def test_receipt_projects_both_miss_counts(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    graph = _graph()
    (run_dir / "graph.json").write_text(json.dumps(graph.to_dict()), encoding="utf-8")
    log = EventLog(run_dir / "events.jsonl")
    log.emit("run_started", run_id="run-pk1", goal=graph.goal)
    log.emit("dispatch", node_id="alpha", attempt=1, route_id="free/a", capacity_class="free")
    log.emit("hydrate", node_id="alpha", attempt=1, context_bytes=100, prompt_tokens_estimated=20)
    log.emit("terminal", node_id="alpha", attempt=1, ok=True, duration_seconds=1.0)
    log.emit("verify", node_id="alpha", ok=False, command=["pytest"], exit_code=1)
    log.emit("pack_miss", node_id="alpha", slicing_miss=2, research_miss=3)
    log.emit("dispatch", node_id="beta", attempt=1, route_id="free/a", capacity_class="free")
    log.emit("terminal", node_id="beta", attempt=1, ok=True, duration_seconds=1.0)
    log.emit("verify", node_id="beta", ok=True, command=["pytest"], exit_code=0)
    log.emit("run_finished", outcome="BLOCKED", reason="verification_failed")
    receipt = build_run_receipt(run_dir)
    assert receipt["slicing_miss"] == 2
    assert receipt["research_miss"] == 3


def test_store_roundtrip_and_tamper_detection(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path)
    pack = build_global_pack(_graph(), repo=repo)
    run_dir = tmp_path / "run"
    save_global_pack(run_dir, pack)
    loaded = load_global_pack(run_dir)
    assert loaded.pack_id == pack.pack_id
    path = run_dir / "context_artifacts" / "global-pack.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["goal"] = "tampered"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(GlobalPackError):
        load_global_pack(run_dir)


def test_same_budget_control_pads_without_exceeding_treatment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "verdict.orchestration.worker_context.collect_provider_units",
        lambda **kwargs: ((), (), "a" * 40),
    )
    repo = _git_repo(tmp_path)
    graph = _graph()
    pack = build_global_pack(graph, repo=repo)
    treatment = slice_for_node(pack, graph.nodes[0], repo=repo)
    control = slice_for_node(pack, graph.nodes[0], repo=repo, max_context_bytes=200)
    padded = pad_to_budget(control, treatment, pack.items)
    assert estimate_tokens(padded.context.text) <= estimate_tokens(treatment.context.text)
    assert len(padded.context.text) >= len(control.context.text)


def test_item_identity_changes_when_content_changes() -> None:
    scope = ScopeTags(owned_files=("a.py",))
    assert item_identity("one", "a.py", scope, "claim", "rev") != item_identity(
        "two", "a.py", scope, "claim", "rev"
    )


def test_pack_identity_and_item_validation_bind_claim_and_source_revision(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path)
    pack = build_global_pack(_graph(), repo=repo)
    item = pack.items[0]

    for field in ("claim", "source_revision"):
        changed = dict(pack.to_dict())
        changed_items = [dict(value) for value in changed["items"]]
        changed_items[0][field] = str(changed_items[0][field]) + " edited"
        changed["items"] = changed_items
        with pytest.raises(GlobalPackError):
            PackItem.from_dict(changed_items[0])
        with pytest.raises(GlobalPackError):
            GlobalPack.from_dict(changed)

        altered = PackItem(
            item_id=item.item_id,
            content=item.content,
            source=item.source,
            source_revision=(item.source_revision + " edited")
            if field == "source_revision"
            else item.source_revision,
            claim=(item.claim + " edited") if field == "claim" else item.claim,
            scope=item.scope,
            withdrawn=item.withdrawn,
            withdrawn_reason=item.withdrawn_reason,
        )
        altered_items = (altered, *pack.items[1:])
        assert (
            pack_identity(pack.repo_revision, pack.source_revisions, altered_items, pack.goal)
            != pack.pack_id
        )


def test_slice_final_context_respects_byte_and_token_budgets(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path)
    base = build_global_pack(_graph(), repo=repo)
    scope = ScopeTags(owned_files=("alpha.py",))
    content = "界" * 400
    item = PackItem(
        item_id=item_identity(content, "alpha.py", scope, "unicode evidence", "revision-1"),
        content=content,
        source="alpha.py",
        source_revision="revision-1",
        claim="unicode evidence",
        scope=scope,
    )
    pack = GlobalPack(
        pack_id=pack_identity(base.repo_revision, {"alpha.py": "revision-1"}, (item,), base.goal),
        repo_revision=base.repo_revision,
        source_revisions={"alpha.py": "revision-1"},
        items=(item,),
        goal=base.goal,
    )
    max_context_bytes = 1_000

    sliced = slice_for_node(pack, _graph().nodes[0], repo=repo, max_context_bytes=max_context_bytes)

    assert not sliced.items
    assert item.item_id in sliced.omitted_item_ids
    assert len(sliced.context.text.encode("utf-8")) <= max_context_bytes
    assert estimate_tokens(sliced.context.text) <= max_context_bytes // 4


class _Events:
    def __init__(self) -> None:
        self.rows: list[dict[str, object]] = []

    def emit(self, type: str, node_id: str = "", **data: object) -> None:
        self.rows.append({"type": type, "node_id": node_id, **data})


def test_withdraw_persists_and_emits_pack_withdraw(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path)
    pack = build_global_pack(_graph(), repo=repo)
    run_dir = tmp_path / "run"
    save_global_pack(run_dir, pack)
    victim = next(item for item in pack.items if not item.scope.shared_core)
    events = _Events()
    runtime = DagRuntime(
        repo=repo,
        run_dir=run_dir,
        graph=_graph(),
        selector=object(),  # type: ignore[arg-type]
        executor=object(),  # type: ignore[arg-type]
        classifier=object(),  # type: ignore[arg-type]
        events=events,  # type: ignore[arg-type]
        prompt_for=lambda *_args, **_kwargs: "",
    )
    runtime._update_global_pack_after_validate(
        _graph().nodes[0], f"WITHDRAW_PACK_ITEM:{victim.item_id}", None, failed=False
    )
    loaded = load_global_pack(run_dir)
    withdrawn = next(item for item in loaded.items if item.item_id == victim.item_id)
    assert withdrawn.withdrawn is True
    assert withdrawn.withdrawn_reason == "contradicted_by:alpha"
    assert any(row["type"] == "pack_withdraw" for row in events.rows)


def test_failed_pack_save_does_not_undo_a_validated_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _git_repo(tmp_path)
    pack = build_global_pack(_graph(), repo=repo)
    run_dir = tmp_path / "run"
    save_global_pack(run_dir, pack)
    victim = next(item for item in pack.items if not item.scope.shared_core)
    events = _Events()
    runtime = DagRuntime(
        repo=repo,
        run_dir=run_dir,
        graph=_graph(),
        selector=object(),  # type: ignore[arg-type]
        executor=object(),  # type: ignore[arg-type]
        classifier=object(),  # type: ignore[arg-type]
        events=events,  # type: ignore[arg-type]
        prompt_for=lambda *_args, **_kwargs: "",
    )
    attempted: list[Path] = []

    def disk_full(target: Path, _pack: object) -> None:
        attempted.append(target)
        raise OSError("disk full")

    for module in ("runtime", "global_pack"):
        monkeypatch.setattr(
            f"verdict.orchestration.{module}.save_global_pack", disk_full, raising=False
        )
    runtime._update_global_pack_after_validate(
        _graph().nodes[0], f"WITHDRAW_PACK_ITEM:{victim.item_id}", None, failed=False
    )
    assert attempted == [run_dir]
    assert not any(row["type"] == "pack_withdraw" for row in events.rows)


def test_budget_dropped_item_is_slicing_miss(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path)
    pack = build_global_pack(_graph(), repo=repo)
    alpha = _graph().nodes[0]
    full = slice_for_node(pack, alpha, repo=repo, max_context_bytes=60_000)
    tight = slice_for_node(pack, alpha, repo=repo, max_context_bytes=600)
    dropped = [item_id for item_id in full.item_ids if item_id not in tight.item_ids]
    assert dropped, "tight budget must drop at least one selected item"
    dropped_item = next(item for item in pack.items if item.item_id == dropped[0])
    fact = dropped_item.claim.split()[0]
    misses = attribute_misses(pack, tight, (fact,))
    if fact.lower() not in " ".join(item.content.lower() for item in tight.items) and any(
        fact.lower() in item.content.lower() for item in pack.items
    ):
        assert misses.slicing_miss >= 1
        assert fact in misses.slicing_facts


def test_refresh_redacts_hashes_bytes_and_prunes_deleted_sources(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path)
    pack = build_global_pack(_graph(), repo=repo)
    secret = "api_key = 'sk-abcdefghijklmnopqrstuvwxyz123456'"
    (repo / "alpha.py").write_bytes(
        b"def alpha_token():\n    return 'ALPHA_REFRESHED'\n" + secret.encode() + b"\n"
    )
    refreshed = refresh_stale_items(pack, repo)
    served = [item for item in refreshed.items if "alpha.py" in item.source]
    assert served
    assert all("sk-abcdefghijklmnopqrstuvwxyz123456" not in item.content for item in served)
    raw = (repo / "alpha.py").read_bytes()
    expected = "sha256:" + __import__("hashlib").sha256(raw).hexdigest()
    assert any(item.source_revision == expected for item in served)
    (repo / "alpha.py").unlink()
    dropped = refresh_stale_items(refreshed, repo)
    assert all("alpha.py" not in key for key in dropped.source_revisions)


def test_head_advance_rebuilds_pack(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path)
    run_dir = tmp_path / "run"
    first = load_or_build_global_pack(run_dir, _graph(), repo=repo, goal=_graph().goal)
    (repo / "alpha.py").write_text("def alpha_token():\n    return 'NEXT'\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "advance"], cwd=repo, check=True, capture_output=True)
    rebuilt = load_or_build_global_pack(run_dir, _graph(), repo=repo, goal=_graph().goal)
    assert rebuilt.repo_revision != first.repo_revision


def test_pad_to_budget_uses_accumulated_text() -> None:
    scope = ScopeTags(owned_files=("a.py",))
    control_item = PackItem(
        item_id=item_identity("core", "a.py", scope, "core", "rev"),
        content="core",
        source="a.py",
        source_revision="rev",
        claim="core",
        scope=scope,
    )
    extra = PackItem(
        item_id=item_identity("extra-item-content-xxxx", "b.py", scope, "extra", "rev"),
        content="extra-item-content-xxxx",
        source="b.py",
        source_revision="rev",
        claim="extra",
        scope=scope,
    )
    control = NodeSlice(
        "n",
        "p",
        (control_item.item_id,),
        (control_item,),
        (),
        WorkerContext("core", None, "test", ()),
    )
    treatment = NodeSlice(
        "n",
        "p",
        (control_item.item_id,),
        (control_item,),
        (),
        WorkerContext("core plus enough room for extra-item-content-xxxx", None, "test", ()),
    )
    padded = pad_to_budget(control, treatment, (extra,))
    assert estimate_tokens(padded.context.text) <= estimate_tokens(treatment.context.text)


def test_norm_path_preserves_hidden_prefix() -> None:
    from verdict.orchestration.global_pack import _norm_path

    assert _norm_path("./.github/workflows/ci.yml") == ".github/workflows/ci.yml"
    assert _norm_path(".verdict/config.json") == ".verdict/config.json"


def test_pad_to_budget_excludes_treatment_items(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path)
    graph = _graph()
    pack = build_global_pack(graph, repo=repo)
    treatment = slice_for_node(pack, graph.nodes[0], repo=repo)
    control = NodeSlice(
        node_id="ctrl",
        pack_id=pack.pack_id,
        item_ids=(),
        items=(),
        omitted_item_ids=(),
        context=treatment.context.__class__("", None, "control", ()),
    )
    padded = pad_to_budget(control, treatment, pack.items)
    assert set(padded.item_ids).isdisjoint(set(treatment.item_ids))


def test_load_slice_sidecar_rejects_pack_id_and_missing_items(tmp_path: Path) -> None:
    from verdict.orchestration.global_pack import load_slice_sidecar

    repo = _git_repo(tmp_path)
    pack = build_global_pack(_graph(), repo=repo)
    run_dir = tmp_path / "run"
    sidecar = run_dir / "context_artifacts" / "alpha.slice.json"
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.write_text("[]", encoding="utf-8")
    with pytest.raises(GlobalPackError, match="not an object"):
        load_slice_sidecar(run_dir, "alpha", pack)
    sidecar.write_text(
        json.dumps(
            {"node_id": "alpha", "pack_id": "wrong-pack", "item_ids": [], "omitted_item_ids": []}
        ),
        encoding="utf-8",
    )
    with pytest.raises(GlobalPackError, match="pack_id"):
        load_slice_sidecar(run_dir, "alpha", pack)
    sidecar.write_text(
        json.dumps(
            {
                "node_id": "alpha",
                "pack_id": pack.pack_id,
                "item_ids": ["nonexistent"],
                "omitted_item_ids": [],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(GlobalPackError, match="missing pack items"):
        load_slice_sidecar(run_dir, "alpha", pack)


def test_contradicted_item_ids_ignores_negated_statement(tmp_path: Path) -> None:
    from verdict.orchestration.global_pack import contradicted_item_ids

    repo = _git_repo(tmp_path)
    pack = build_global_pack(_graph(), repo=repo)
    item = pack.items[0]
    text = f"{item.source} claim {item.claim} does not contradict the contract"
    assert contradicted_item_ids(pack, text) == ()


@pytest.mark.parametrize("name", ["global", "slice"])
def test_pack_reads_never_follow_a_symlink_out_of_the_run(tmp_path: Path, name: str) -> None:
    from verdict.orchestration.global_pack import load_global_pack, load_slice_sidecar, store_path

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (run_dir / "context_artifacts").symlink_to(outside, target_is_directory=True)
    (outside / store_path(run_dir).name).write_text("{}")
    (outside / "a.slice.json").write_text("{}")
    with pytest.raises((GlobalPackError, OSError), match=r"unreadable|outside"):
        if name == "global":
            load_global_pack(run_dir)
        else:
            load_slice_sidecar(run_dir, "a", None)  # type: ignore[arg-type]
