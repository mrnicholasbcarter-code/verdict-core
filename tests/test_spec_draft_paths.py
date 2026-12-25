"""Path-table and scratch worktree tests (#1271 task 2.4)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from verdict.orchestration import spec_draft as sd


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    )
    return proc.stdout.strip()


def _repo(tmp_path: Path, name: str = "repo") -> Path:
    root = tmp_path / name
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Test User")
    _git(root, "config", "user.email", "test@example.com")
    (root / "README.md").write_text("base\n", encoding="utf-8")
    (root / "openspec" / "changes").mkdir(parents=True)
    (root / "openspec" / "changes" / ".keep").write_text("", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "base")
    return root


def _bundle(cap: str = "sample-cap") -> sd._DraftBundle:
    return sd._DraftBundle(
        proposal="# Proposal\n\ncontent\n",
        design="# Design\n\ncontent\n",
        tasks="# Tasks\n\n- [ ] 1.1 do\n",
        specs={cap: "# Spec Delta\n"},
    )


def _worktrees(repo: Path) -> list[str]:
    return [
        line.removeprefix("worktree ")
        for line in _git(repo, "worktree", "list", "--porcelain").splitlines()
        if line.startswith("worktree ")
    ]


def test_change_id_uses_slugify_title_and_fallback() -> None:
    assert sd._change_id_for(42, "Add Widget Reuse!") == "issue-42-add-widget-reuse"
    long_title = "A very long story title with many words and more words to exceed forty characters"
    cid = sd._change_id_for(7, long_title)
    assert cid.startswith("issue-7-") and len(cid.removeprefix("issue-7-")) <= 40
    assert sd._change_id_for(9, "!!!") == "issue-9-story"


def test_writes_fixed_table_in_detached_scratch_and_removes_it(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    home = tmp_path / "verdict-home"
    bundle = _bundle()
    observed: dict[str, Any] = {}

    def check(change_dir: Path, files: tuple[Path, ...]) -> sd._DraftOutcome:
        worktree = change_dir.parents[2]
        observed["worktree"] = worktree
        observed["branch"] = _git(worktree, "rev-parse", "--abbrev-ref", "HEAD")
        observed["status"] = _git(worktree, "status", "--porcelain")
        observed["registered"] = str(worktree) in _worktrees(repo)
        observed["written"] = sorted(
            str(p.relative_to(change_dir)) for p in change_dir.rglob("*") if p.is_file()
        )
        observed["content"] = (change_dir / "proposal.md").read_text(encoding="utf-8")
        return sd._DraftOutcome("builder_blocked", "gate-ran")

    out = sd._stage_draft_in_scratch(
        repo,
        issue=42,
        title="Sample Feature!",
        base_ref="main",
        home=home,
        bundle=bundle,
        check=check,
    )
    assert out.status is sd._DraftStatus.BUILDER_BLOCKED and out.detail == "gate-ran"
    assert not Path(observed["worktree"]).is_relative_to(home)
    assert observed["content"] == bundle.proposal
    assert observed["branch"] == "HEAD" and observed["registered"] is True
    assert observed["written"] == [
        "design.md",
        "proposal.md",
        "specs/sample-cap/spec.md",
        "tasks.md",
    ]
    assert not Path(observed["worktree"]).exists()
    assert _worktrees(repo) == [str(repo)]
    assert _git(repo, "status", "--porcelain") == ""


def test_change_exists_active_or_archived_on_base_never_runs_check(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    active = repo / "openspec" / "changes" / "issue-42-same-topic"
    active.mkdir()
    (active / "proposal.md").write_text("existing", encoding="utf-8")
    archived = repo / "openspec" / "changes" / "archive" / "2026-01-01-issue-43-old-topic"
    archived.mkdir(parents=True)
    (archived / "tasks.md").write_text("existing", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "existing changes")

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("change_exists must not run gates")

    for issue, title in ((42, "Same Topic"), (43, "Old Topic")):
        out = sd._stage_draft_in_scratch(
            repo,
            issue=issue,
            title=title,
            base_ref="main",
            home=tmp_path / "vh",
            bundle=_bundle(),
            check=forbidden,
        )
        assert out.status is sd._DraftStatus.CHANGE_EXISTS and issue is not None
    assert _worktrees(repo) == [str(repo)] and _git(repo, "status", "--porcelain") == ""


def test_worktree_removed_when_gate_raises_or_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    seen: list[Path] = []

    def boom(change_dir: Path, files: tuple[Path, ...]) -> sd._DraftOutcome:
        seen.append(change_dir.parents[2])
        raise RuntimeError("gate failure")

    with pytest.raises(RuntimeError, match="gate failure"):
        sd._stage_draft_in_scratch(
            repo,
            issue=50,
            title="Gate Failure",
            base_ref="main",
            home=tmp_path / "vh1",
            bundle=_bundle(),
            check=boom,
        )
    assert seen and all(not p.exists() for p in seen) and _worktrees(repo) == [str(repo)]

    def fail_write(*args: Any, **kwargs: Any) -> Any:
        raise OSError("disk full")

    monkeypatch.setattr(sd, "_write_bundle_files", fail_write)
    with pytest.raises(OSError, match="disk full"):
        sd._stage_draft_in_scratch(
            repo,
            issue=51,
            title="Write Failure",
            base_ref="main",
            home=tmp_path / "vh2",
            bundle=_bundle(),
            check=lambda c, f: sd._DraftOutcome("approved"),
        )
    assert _worktrees(repo) == [str(repo)] and _git(repo, "status", "--porcelain") == ""


def test_unsafe_capability_path_rejected_inside_scratch(tmp_path: Path) -> None:
    bad = sd._DraftBundle(proposal="p", design="d", tasks="t", specs={"../evil": "x"})
    with pytest.raises(ValueError):
        sd._write_bundle_files(tmp_path / "change", bad)
    assert not (tmp_path / "evil").exists()


def test_missing_base_ref_creates_no_leftover_worktree(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    with pytest.raises(RuntimeError):
        sd._stage_draft_in_scratch(
            repo,
            issue=52,
            title="No Base",
            base_ref="nonexistent-base-ref",
            home=tmp_path / "vh",
            bundle=_bundle(),
            check=lambda c, f: pytest.fail("must not run on missing base"),
        )
    assert _worktrees(repo) == [str(repo)]
