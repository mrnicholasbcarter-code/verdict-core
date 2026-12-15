"""Regression tests for the DEVX defects named in issue #1407 (hook, readiness, review, workflow, pack, ignore rules)."""

from __future__ import annotations

import importlib.util
import json
import os
import pwd
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from tests import test_claude_review_tools as _review_tools_module

# The shared fixture, bound here so pytest finds it for this module's tests.
review_tools = _review_tools_module.review_tools

REPO = Path(__file__).resolve().parents[1]
HOOK = REPO / ".claude" / "hooks" / "block-git-stash.sh"
PIPELINE = REPO / ".claude" / "workflows" / "story-pipeline.js"
BUILD_PACK = REPO / ".claude" / "skills" / "verdict-hydrate" / "scripts" / "build_pack.py"
SHA = "a" * 40


# --- hook -------------------------------------------------------------------------------------


def _hook_decision(command: str) -> str:
    """The permission the stash hook returns for a Bash command ("deny", or "" when allowed)."""
    result = subprocess.run(
        ["bash", str(HOOK)],
        input=json.dumps({"tool_input": {"command": command}}),
        capture_output=True,
        text=True,
        check=True,
    )
    if not result.stdout.strip():
        return ""
    return json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"]


@pytest.mark.parametrize(
    "command",
    ["git stash", "  git stash", "\tgit stash pop", "  git stash -u", "echo x; git stash"],
)
def test_stash_hook_denies_stash_with_leading_whitespace(command: str) -> None:
    """#1407 hook: a stash command with leading whitespace is blocked, like one without it."""
    assert _hook_decision(command) == "deny"


@pytest.mark.parametrize("command", ["git stash list", "  git stash show", "git status"])
def test_stash_hook_allows_read_only_stash_and_other_git(command: str) -> None:
    assert _hook_decision(command) == ""


# --- verify_ready.sh --------------------------------------------------------------------------


def _ready(setup, *, selected, completed, **env: str) -> subprocess.CompletedProcess[str]:
    tools, environment, _ = setup
    record = {
        "status": "complete",
        "llm": {"model": "cc/claude-sonnet-5-5"},
        "manifest": {"coverage": {"selected": selected, "completed": completed}},
    }
    (tools.parents[1] / "state" / "reviews" / f"{SHA}.independent.json").write_text(
        json.dumps(record)
    )
    return subprocess.run(
        ["bash", str(tools / "verify_ready.sh"), "1427"],
        env={**environment, **env},
        capture_output=True,
        text=True,
        check=False,
    )


def test_readiness_rejects_review_that_covered_other_files(review_tools):
    """#1407 readiness: same number of files completed, but a different file set, is NOT READY."""
    result = _ready(review_tools, selected=["a.py", "c.py"], completed=["a.py", "b.py"])
    assert result.returncode == 1, result.stdout
    assert result.stdout.startswith("NOT READY ")
    assert "covered" in result.stdout


def test_readiness_rejects_review_of_a_subset_of_the_changed_files(review_tools):
    """#1407 readiness: a complete part-review (REVIEW_INCLUDE_FILE) of 1 of 2 changed files is NOT READY."""
    part = [{"item_id": "1", "path": "a.py", "fingerprint": "f"}]
    result = _ready(
        review_tools, selected=part, completed=part, STUB_PR_FILES=json.dumps(["a.py", "b.py"])
    )
    assert result.returncode == 1, result.stdout
    assert "did not cover 1 changed file(s): b.py" in result.stdout


def test_readiness_accepts_full_path_coverage(review_tools):
    entries = [{"item_id": "1", "path": "changed.py", "fingerprint": "f"}]
    result = _ready(review_tools, selected=entries, completed=entries)
    assert result.returncode == 0, result.stdout
    assert result.stdout.startswith("READY ")


def test_readiness_reads_check_runs_past_the_first_page(review_tools):
    """#1407 readiness: a failed check on page 2 (runs 101+) makes the head NOT READY."""
    green = {"name": "lint", "status": "completed", "conclusion": "success"}
    pages = [
        {"check_runs": [{**green, "name": f"c{i}"} for i in range(100)]},
        {"check_runs": [{"name": "tests", "status": "completed", "conclusion": "failure"}]},
    ]
    result = _ready(
        review_tools,
        selected=["changed.py"],
        completed=["changed.py"],
        STUB_CHECK_PAGES=json.dumps(pages),
    )
    assert result.returncode == 1, result.stdout
    assert "tests" in result.stdout
    assert "of 101" in result.stdout


# --- review_pr.sh -----------------------------------------------------------------------------


def _review_pr(setup, **env: str) -> subprocess.CompletedProcess[str]:
    tools, environment, _ = setup
    git_calls = tools.parents[1] / "git-calls"
    return subprocess.run(
        ["bash", str(tools / "review_pr.sh"), "1427", "offline", "agy/gemini-3.8-flash-high"],
        env={
            **environment,
            "REVIEW_AUTHOR_FAMILY": "claude",
            "STUB_GIT_CALLS": str(git_calls),
            **env,
        },
        capture_output=True,
        text=True,
        check=False,
    )


def test_review_fetches_the_pull_request_head_ref(review_tools):
    """#1407 review: a fork's head is fetched as pull/<n>/head before the review worktree is made."""
    result = _review_pr(review_tools)
    assert result.returncode == 0, result.stdout + result.stderr
    calls = (review_tools[0].parents[1] / "git-calls").read_text()
    assert "fetch -q origin pull/1427/head" in calls


def test_review_says_plainly_when_the_head_cannot_be_fetched(review_tools):
    """#1407 review: an unreachable head exits 4 with a plain message, and no review runs."""
    result = _review_pr(review_tools, STUB_MISSING_HEAD="1")
    assert result.returncode == 4, result.stdout + result.stderr
    assert "cannot fetch this head" in result.stdout
    assert "NOT a pass" in result.stdout
    assert not review_tools[2].exists()


# --- .gitignore -------------------------------------------------------------------------------


def test_directory_named_like_a_tracked_file_does_not_unignore_its_contents():
    """#1407 ignore rules: .claude/hooks/x.sh/secret is ignored; .claude/hooks/y.sh is not."""
    cache = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".cache" / "verdict-tests"
    cache.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="gitignore-1407-", dir=cache))
    try:
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        shutil.copy(REPO / ".gitignore", root / ".gitignore")
        tracked = [
            ".claude/hooks/y.sh",
            ".claude/tools/y.py",
            ".claude/workflows/y.js",
            ".claude/agents/y.md",
            ".claude/skills/s/SKILL.md",
            ".claude/skills/s/scripts/y.py",
        ]
        hidden = [
            ".claude/hooks/x.sh/secret.txt",
            ".claude/tools/x.sh/secret.txt",
            ".claude/tools/x.py/secret.txt",
            ".claude/workflows/x.js/secret.txt",
            ".claude/agents/x.md/secret.txt",
            ".claude/skills/t/SKILL.md/secret.txt",
            ".claude/skills/t/scripts/x.py/secret.txt",
            ".claude/pipeline-lessons.md/secret.txt",
        ]
        for rel in tracked + hidden:
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text("x")
        status = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=all"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        shown = {line[3:] for line in status.splitlines()}
        assert set(tracked) <= shown, status
        assert not shown & set(hidden), status
    finally:
        shutil.rmtree(root)


# --- story-pipeline.js ------------------------------------------------------------------------


def test_spec_check_is_bound_to_the_reviewed_head():
    """#1407 workflow: head_sha is required of the spec check and compared with the review's head."""
    source = PIPELINE.read_text()
    required = re.search(r"^  required: \[([^\]]*)\],\n\}\nconst CI_RESULT", source, re.M)
    assert required and "'head_sha'" in required.group(1)
    assert "sc.head_sha !== rv0.head_sha" in source
    assert "sc.head_sha !== rv.head_sha" in source


def test_failed_validator_without_gaps_is_not_verified():
    """#1407 workflow: validators_pass !== true adds a gap; raw sc.gaps no longer decides alone."""
    source = PIPELINE.read_text()
    assert re.search(r"sc\.validators_pass === true\s*\?\s*sc\.gaps\s*:", source)
    assert "sc.gaps.length" not in source
    assert "sc.gaps.map" not in source


# --- build_pack.py ----------------------------------------------------------------------------


def _build_pack():
    spec = importlib.util.spec_from_file_location("build_pack_1407", BUILD_PACK)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_pack_says_when_the_issue_body_is_truncated(monkeypatch, tmp_path):
    """#1407 pack: an issue body over the limit ends with a visible truncation note."""
    pack = _build_pack()
    issue = {"title": "t", "state": "OPEN", "labels": [], "body": "x" * 7000}
    monkeypatch.setattr(pack, "sh", lambda args, cwd: json.dumps(issue))
    text, _ = pack.issue_section({"issue": 1}, tmp_path)
    assert "[truncated: 1000 of 7000 characters not shown]" in text


def test_pack_says_when_research_is_truncated(tmp_path):
    pack = _build_pack()
    research = tmp_path / "r.md"
    research.write_text("y" * 9000)
    assert "[truncated: 1000 of 9000" in pack.research_section({"research_file": str(research)})
    research.write_text("short")
    assert pack.research_section({"research_file": str(research)}) == "short"


def test_pack_says_when_evidence_lines_are_cut(monkeypatch, tmp_path):
    pack = _build_pack()
    (tmp_path / "a.md").write_text("")
    lines = "\n".join(f"a.md:{i}:hit" for i in range(pack.CAP + 5))
    monkeypatch.setattr(pack, "sh", lambda args, cwd: lines)
    hits = pack.grep_hits(["hit"], [tmp_path / "a.md"], tmp_path)
    assert hits[-1] == "[truncated: 5 more line(s) not shown]"
