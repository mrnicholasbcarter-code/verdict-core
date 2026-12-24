"""Publication preflight, create-only push and GitHub surface tests (#1271 tasks 4.1, 4.3 use, 4.4)."""

from __future__ import annotations

import ast
import inspect
import json
from pathlib import Path

import pytest

from verdict.orchestration import spec_draft as sd
from verdict.orchestration import spec_publish as sp
from verdict.orchestration.deliver import DeliverPlan
from verdict.orchestration.deliver_publish import CommandResult


def _base_plan() -> DeliverPlan:
    from dataclasses import replace

    from tests.test_deliver_publish import _plan as fixture_plan

    return replace(fixture_plan(), issue_number=42, head_branch="verdict/issue-42-x")


class PubRunner:
    def __init__(
        self, tag_ok: bool = True, remote_sha: str | None = None, create_rc: int = 0
    ) -> None:
        self.tag_ok = tag_ok
        self.remote_sha = remote_sha
        self.create_rc = create_rc
        self.calls: list[tuple[list[str], Path | None]] = []
        self.body_files: list[Path] = []

    def __call__(self, argv: list[str], cwd: Path | None) -> CommandResult:
        self.calls.append((list(argv), cwd))
        a = list(argv)
        if a[:2] == ["gh", "api"]:
            if not self.tag_ok:
                return CommandResult(1, "", "Not Found")
            return CommandResult(0, json.dumps({"name": "wip"}))
        if a[:3] == ["git", "remote", "get-url"]:
            return CommandResult(0, "https://github.com/acme/widgets.git\n")
        if a[:2] == ["git", "add"] or a[:2] == ["git", "commit"]:
            return CommandResult(0, "committed")
        if a[:2] == ["git", "rev-parse"]:
            return CommandResult(0, "d" * 40 + "\n")
        if a[:2] == ["git", "ls-remote"]:
            out = (
                f"{self.remote_sha}\trefs/heads/verdict/spec-issue-42-widget\n"
                if self.remote_sha
                else ""
            )
            return CommandResult(0, out)
        if a[:2] == ["git", "push"]:
            assert not any("--no-verify" in x for x in a)
            self.remote_sha = "d" * 40
            return CommandResult(0, "")
        if a[:3] == ["gh", "pr", "create"]:
            bf = Path(a[a.index("--body-file") + 1])
            self.body_files.append(bf)
            assert "Refs #42" in bf.read_text(encoding="utf-8")
            if self.create_rc != 0:
                return CommandResult(self.create_rc, "", "create failed")
            return CommandResult(0, "https://github.com/acme/widgets/pull/77\n")
        raise AssertionError(f"unexpected command {a[:3]}")


def test_branch_name_revision_scheme() -> None:
    assert sp._spec_branch_for(42, "Add Widget", 1) == "verdict/spec-issue-42-add-widget"
    assert sp._spec_branch_for(42, "Add Widget", 2) == "verdict/spec-issue-42-add-widget-r2"
    with pytest.raises(ValueError):
        sp._spec_branch_for(42, "Add Widget", 0)


def test_missing_wip_tag_stops_before_commit_and_push() -> None:
    r = PubRunner(tag_ok=False)
    out = sp.publish_spec_draft(
        base_plan=_base_plan(),
        worktree=Path("/tmp/wt"),
        change_id="issue-42-widget",
        branch="verdict/spec-issue-42-widget",
        title="Widget",
        body="Refs #42\nbody",
        repository="acme/widgets",
        runner=r,
    )
    assert out.status is sd._DraftStatus.LABEL_MISSING
    assert not any(c[:2] in (["git", "push"], ["git", "commit"]) for c, _ in r.calls)
    assert not any(c[:3] == ["gh", "pr", "create"] for c, _ in r.calls)


def test_label_preflight_argv_uses_read_only_api() -> None:
    r = PubRunner(tag_ok=False)
    sp.publish_spec_draft(
        base_plan=_base_plan(),
        worktree=Path("/tmp/wt"),
        change_id="issue-42-widget",
        branch="verdict/spec-issue-42-widget",
        title="Widget",
        body="Refs #42",
        repository="acme/widgets",
        runner=r,
    )
    assert r.calls[0][0][:2] == ["gh", "api"] and "-X" not in r.calls[0][0]


def test_happy_path_create_only_push_and_draft_pr_with_wip_label() -> None:
    r = PubRunner()
    body = "Refs #42\n\nDesign body\n"
    out = sp.publish_spec_draft(
        base_plan=_base_plan(),
        worktree=Path("/tmp/wt"),
        change_id="issue-42-widget",
        branch="verdict/spec-issue-42-widget",
        title="Fixes #999 Widget",
        body=body,
        repository="acme/widgets",
        runner=r,
    )
    assert out.status is sd._DraftStatus.AWAITING_APPROVAL
    assert out.pr_url == "https://github.com/acme/widgets/pull/77"
    pushes = [c for c, _ in r.calls if c[:2] == ["git", "push"]]
    assert (
        len(pushes) == 1
        and "--force-with-lease=refs/heads/verdict/spec-issue-42-widget:" in pushes[0]
    )
    creates = [c for c, _ in r.calls if c[:3] == ["gh", "pr", "create"]]
    assert len(creates) == 1
    create = creates[0]
    assert "--draft" in create and create[create.index("--label") + 1] == "wip"
    assert create[create.index("--title") + 1].startswith("spec: ")
    assert (
        "#999" not in create[create.index("--title") + 1]
        or "Fixes #" not in create[create.index("--title") + 1]
    )
    assert r.body_files and all(not p.exists() for p in r.body_files)


def test_existing_branch_at_other_commit_refuses_branch_exists() -> None:
    r = PubRunner(remote_sha="e" * 40)
    out = sp.publish_spec_draft(
        base_plan=_base_plan(),
        worktree=Path("/tmp/wt"),
        change_id="issue-42-widget",
        branch="verdict/spec-issue-42-widget",
        title="Widget",
        body="Refs #42",
        repository="acme/widgets",
        runner=r,
    )
    assert out.status is sd._DraftStatus.BRANCH_EXISTS
    assert not any(c[:3] == ["gh", "pr", "create"] for c, _ in r.calls)
    assert all(not p.exists() for p in r.body_files)


def test_pr_create_failure_reports_pr_create_failed_and_cleans_body_file() -> None:
    r = PubRunner(create_rc=1)
    out = sp.publish_spec_draft(
        base_plan=_base_plan(),
        worktree=Path("/tmp/wt"),
        change_id="issue-42-widget",
        branch="verdict/spec-issue-42-widget",
        title="Widget",
        body="Refs #42",
        repository="acme/widgets",
        runner=r,
    )
    assert out.status is sd._DraftStatus.PR_CREATE_FAILED
    assert r.body_files and all(not p.exists() for p in r.body_files)


def test_task_4_4_github_surface_has_no_forbidden_verbs() -> None:
    source = inspect.getsource(sp)
    forbidden_parts = ("merge", "approve", "close", "ready", "edit", "comment", "label")
    names = [
        node.name
        for node in ast.walk(ast.parse(source))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    ]
    for name in names:
        assert not any(part in name.lower() for part in forbidden_parts), name
    public = [
        n
        for n, obj in vars(sp).items()
        if not n.startswith("_")
        and (inspect.isfunction(obj) or inspect.isclass(obj))
        and getattr(obj, "__module__", "") == sp.__name__
    ]
    assert public == ["publish_spec_draft"]
    forbidden_literals = {
        "merge",
        "--approve",
        "approve",
        "close",
        "--close",
        "edit",
        "comment",
        "ready",
        "--add-label",
        "add-label",
    }
    consts = [
        n.value
        for n in ast.walk(ast.parse(source))
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    ]
    assert not (set(consts) & forbidden_literals)
    assert consts.count("--label") == 1  # creation flag only, inside gh pr create argv
