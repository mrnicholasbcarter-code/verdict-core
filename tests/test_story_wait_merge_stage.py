"""WAIT_MERGE and CLOSEOUT: observe an external merge and hold until evidence."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from tests.test_story_ready_repair_stage import _resume
from tests.test_story_wait_checks_stage import HEAD, _drive, _init_repo, _wait_deps
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.machine import StoryState
from verdict.story_run import (
    make_closeout_port,
    make_ready_port,
    make_wait_checks_port,
    make_wait_merge_port,
)

MERGE = "a" * 40
PR_URL = "https://github.com/acme/widgets/pull/99"


def _to_wait_merge(repo: Path, home: Path) -> Any:
    wait_port = make_wait_checks_port(root=repo, home=home, issue=42, deps=_wait_deps())
    ready_port = make_ready_port(
        root=repo,
        home=home,
        issue=42,
        deps=_wait_deps(readiness_checker=lambda _record, _checks: {"ready": True}),
    )
    first, _ledger = _drive(repo, home, wait_port=wait_port, stop_at=StoryState.READY)
    assert first.state is StoryState.READY
    result, _identity = _resume(repo, home, StoryState.READY, ready_port)
    assert result.state is StoryState.WAIT_MERGE
    return result


def _merge_deps(**overrides: Any) -> dict[str, Any]:
    deps = _wait_deps()
    deps["merge_reader"] = lambda _pr_url: {
        "state": "OPEN",
        "head_sha": HEAD,
        "base_branch": "main",
        "repository": "acme/widgets",
        "pr_number": 99,
        "merge_commit": "",
    }
    deps["base_checker"] = lambda _commit, _base: True
    deps.update(overrides)
    return deps


def test_wait_merge_open_pull_request_stays_waiting(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    _to_wait_merge(repo, home)
    port = make_wait_merge_port(root=repo, home=home, issue=42, deps=_merge_deps())
    result, identity = _resume(repo, home, StoryState.WAIT_MERGE, port)
    assert result.state is StoryState.WAIT_MERGE
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", result.story_id)
    assert not any(entry.kind == "merge_observed" for entry in ledger.fold())


def test_wait_merge_closed_unmerged_pull_request_blocks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    _to_wait_merge(repo, home)
    port = make_wait_merge_port(
        root=repo,
        home=home,
        issue=42,
        deps=_merge_deps(
            merge_reader=lambda _pr_url: {
                "state": "CLOSED",
                "head_sha": HEAD,
                "base_branch": "main",
                "repository": "acme/widgets",
                "pr_number": 99,
                "merge_commit": "",
            }
        ),
    )
    result, identity = _resume(repo, home, StoryState.WAIT_MERGE, port)
    assert result.state is StoryState.BLOCKED
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", result.story_id)
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "pr_closed_unmerged"


def test_wait_merge_other_head_blocks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    _to_wait_merge(repo, home)
    port = make_wait_merge_port(
        root=repo,
        home=home,
        issue=42,
        deps=_merge_deps(
            merge_reader=lambda _pr_url: {
                "state": "MERGED",
                "head_sha": "b" * 40,
                "base_branch": "main",
                "repository": "acme/widgets",
                "pr_number": 99,
                "merge_commit": MERGE,
            }
        ),
    )
    result, identity = _resume(repo, home, StoryState.WAIT_MERGE, port)
    assert result.state is StoryState.BLOCKED
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", result.story_id)
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "merged_head_mismatch"


def test_wait_merge_matching_head_reaches_closeout_without_merge_authority(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    _to_wait_merge(repo, home)
    port = make_wait_merge_port(
        root=repo,
        home=home,
        issue=42,
        deps=_merge_deps(
            merge_reader=lambda _pr_url: {
                "state": "MERGED",
                "head_sha": HEAD,
                "base_branch": "main",
                "repository": "acme/widgets",
                "pr_number": 99,
                "merge_commit": MERGE,
            }
        ),
    )
    result, identity = _resume(repo, home, StoryState.WAIT_MERGE, port)
    assert result.state is StoryState.CLOSEOUT
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", result.story_id)
    observed = next(entry for entry in ledger.fold() if entry.kind == "merge_observed")
    assert observed.fields["head"] == HEAD
    assert observed.fields["merge_commit"] == MERGE
    assert observed.fields["merge_commit_on_base"] is True


def _to_closeout(repo: Path, home: Path) -> None:
    _to_wait_merge(repo, home)
    port = make_wait_merge_port(
        root=repo,
        home=home,
        issue=42,
        deps=_merge_deps(
            merge_reader=lambda _pr_url: {
                "state": "MERGED",
                "head_sha": HEAD,
                "base_branch": "main",
                "repository": "acme/widgets",
                "pr_number": 99,
                "merge_commit": MERGE,
            }
        ),
    )
    result, _identity = _resume(repo, home, StoryState.WAIT_MERGE, port)
    assert result.state is StoryState.CLOSEOUT


def test_closeout_without_evidence_stays_open(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    _to_closeout(repo, home)
    port = make_closeout_port(
        root=repo,
        home=home,
        issue=42,
        deps=_wait_deps(closeout_reader=lambda _pr_url: {"status": "waiting_install"}),
    )
    result, _identity = _resume(repo, home, StoryState.CLOSEOUT, port)
    assert result.state is StoryState.CLOSEOUT


def test_closeout_accepted_evidence_reaches_done(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    _to_closeout(repo, home)
    evidence = tmp_path / "dod.json"
    evidence.write_text("{}\n", encoding="utf-8")
    port = make_closeout_port(
        root=repo,
        home=home,
        issue=42,
        deps=_wait_deps(
            closeout_reader=lambda _pr_url: {
                "status": "passed",
                "evidence": str(evidence),
                "dod_check": True,
            }
        ),
    )
    result, identity = _resume(repo, home, StoryState.CLOSEOUT, port)
    assert result.state is StoryState.DONE
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", result.story_id)
    done = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert done.fields["event"] == "closeout_passed"
    assert done.fields["evidence"]["evidence"] == str(evidence)
