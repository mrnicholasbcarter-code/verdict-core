"""Merge-commit snapshot and fingerprint tests (#1271 task 5.2 building blocks)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from verdict.orchestration import spec_draft as sd

PROP = "# Proposal\n\nRisk tier: low\n\n## Acceptance Criteria\nPass.\n"
DESIGN = "# Design\n\n## Decisions\n1. Keep one owner.\n"
TASKS0 = "# Tasks\n\n## 1. Work\n- [ ] 1.1 Implement.\n"
SPEC = "# Spec Delta\n\n### Requirement: R\n\nText.\n"


def _git(repo: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return p.stdout.strip()


def _repo_with_change(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "T")
    _git(repo, "config", "user.email", "t@example.com")
    cid = "issue-42-snap"
    base = repo / "openspec" / "changes" / cid
    (base / "specs" / "cap-one").mkdir(parents=True)
    (base / "proposal.md").write_text(PROP)
    (base / "design.md").write_text(DESIGN)
    (base / "tasks.md").write_text(TASKS0)
    (base / "specs" / "cap-one" / "spec.md").write_text(SPEC)
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "approved design")
    sha = _git(repo, "rev-parse", "HEAD")
    return repo, sha


def test_reads_exact_commit_snapshot_and_digests(tmp_path: Path) -> None:
    repo, sha = _repo_with_change(tmp_path)
    fields, problem = sd._merge_snapshot_fields(repo, sha, "issue-42-snap", content_digest="c" * 64)
    assert fields is not None and problem is None
    assert fields["risk_tier"] == "low"
    assert len(fields["design_digest"]) == 64 and len(fields["content_digest"]) == 64
    assert len(fields["tasks_fingerprint"]) == 1
    # Verify tree content hash matches git blob at that commit, not working tree.
    (repo / "openspec" / "changes" / "issue-42-snap" / "proposal.md").write_text(
        "dirty working tree\n"
    )
    again, _ = sd._merge_snapshot_fields(repo, sha, "issue-42-snap", content_digest="c" * 64)
    assert again == fields


def test_missing_or_invalid_ref_or_change_returns_problem(tmp_path: Path) -> None:
    repo, sha = _repo_with_change(tmp_path)
    for ref, cid in (("0" * 40, "issue-42-snap"), (sha, "missing-change")):
        fields, problem = sd._merge_snapshot_fields(repo, ref, cid, content_digest="c" * 64)
        assert fields is None and problem is not None


def test_spec_files_and_order_are_deterministic(tmp_path: Path) -> None:
    repo, sha = _repo_with_change(tmp_path)
    d = repo / "openspec" / "changes" / "issue-42-snap" / "specs"
    (d / "cap-two").mkdir()
    (d / "cap-two" / "spec.md").write_text("# Spec Delta: two\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "add second spec")
    sha2 = _git(repo, "rev-parse", "HEAD")
    f1, _ = sd._merge_snapshot_fields(repo, sha2, "issue-42-snap", content_digest="c" * 64)
    assert (
        f1 is not None
        and f1["design_digest"]
        != sd._merge_snapshot_fields(repo, sha, "issue-42-snap", content_digest="c" * 64)[0][
            "design_digest"
        ]
    )
