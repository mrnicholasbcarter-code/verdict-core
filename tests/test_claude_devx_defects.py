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


GREEN = {"name": "lint", "status": "completed", "conclusion": "success"}


def _green_runs(count: int) -> list[dict[str, str]]:
    return [{**GREEN, "name": f"c{i}"} for i in range(count)]


def test_readiness_reads_check_runs_past_the_first_page(review_tools):
    """#1407 readiness: a failed check on page 2 (runs 101+) makes the head NOT READY."""
    runs = [*_green_runs(100), {"name": "tests", "status": "completed", "conclusion": "failure"}]
    result = _ready(
        review_tools,
        selected=["changed.py"],
        completed=["changed.py"],
        STUB_CHECK_RUNS=json.dumps(runs),
    )
    assert result.returncode == 1, result.stdout
    assert "1 check(s) not green: tests" in result.stdout
    assert "of 101" in result.stdout


def test_readiness_reads_changed_files_past_the_first_page(review_tools):
    """#1407 readiness: a changed file listed on page 2 (files 101+) that the review missed is NOT READY."""
    files = [f"f{i:03}.py" for i in range(101)]
    result = _ready(
        review_tools, selected=files[:100], completed=files[:100], STUB_PR_FILES=json.dumps(files)
    )
    assert result.returncode == 1, result.stdout
    assert "did not cover 1 changed file(s): f100.py" in result.stdout


def test_readiness_accepts_full_coverage_and_green_checks_over_several_pages(review_tools):
    files = [f"f{i:03}.py" for i in range(250)]
    result = _ready(
        review_tools,
        selected=files,
        completed=files,
        STUB_PR_FILES=json.dumps(files),
        STUB_CHECK_RUNS=json.dumps(_green_runs(230)),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "checks_not_green=0 of 230" in result.stdout


def test_readiness_fails_closed_when_paging_stops_early(review_tools):
    """#1407 readiness: pages that never arrive are not read as "no more checks" or "no more files"."""
    files = [f"f{i:03}.py" for i in range(101)]
    result = _ready(
        review_tools,
        selected=files,
        completed=files,
        STUB_PR_FILES=json.dumps(files),
        STUB_CHECK_RUNS=json.dumps(_green_runs(101)),
        STUB_PAGES_SERVED="1",
    )
    assert result.returncode == 1, result.stdout
    assert "read 100 of 101 check runs" in result.stdout
    assert "listed 100 of 101 changed files" in result.stdout


def test_readiness_fails_closed_past_githubs_3000_file_list_limit(review_tools):
    """#1407 readiness: GitHub lists at most 3000 files of a PR; a longer PR cannot be checked by path."""
    files = [f"f{i:04}.py" for i in range(3001)]
    result = _ready(review_tools, selected=files, completed=files, STUB_PR_FILES=json.dumps(files))
    assert result.returncode == 1, result.stdout
    assert "listed 3000 of 3001 changed files" in result.stdout


@pytest.mark.parametrize("entry", [{"item_id": "1"}, {"path": ""}, 7])
def test_readiness_rejects_coverage_entries_without_a_file_path(review_tools, entry):
    """#1407 readiness: an entry with no path is not a reviewed file, even when the sets agree."""
    entries = ["changed.py", entry]
    result = _ready(review_tools, selected=entries, completed=entries)
    assert result.returncode == 1, result.stdout
    assert "1 coverage entr" in result.stdout and "without a file path" in result.stdout


# --- the fake gh: it must page like the real one, or the pagination tests prove nothing ---------


def _fake_gh(setup, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    tools, environment, _ = setup
    return subprocess.run(
        [str(tools.parents[1] / "bin" / "gh"), *args],
        env={**environment, **env},
        cwd=tools,
        capture_output=True,
        text=True,
        check=False,
    )


def test_fake_gh_pages_check_runs_like_gh(review_tools):
    runs = json.dumps(_green_runs(101))
    endpoint = f"repos/{{owner}}/{{repo}}/commits/{SHA}/check-runs?per_page=100"
    first = _fake_gh(review_tools, "api", endpoint, STUB_CHECK_RUNS=runs)
    assert len(json.loads(first.stdout)["check_runs"]) == 100
    assert json.loads(first.stdout)["total_count"] == 101
    # Object pages are printed one after another: not one JSON document.
    joined = _fake_gh(review_tools, "api", "--paginate", endpoint, STUB_CHECK_RUNS=runs)
    with pytest.raises(json.JSONDecodeError):
        json.loads(joined.stdout)
    slurped = _fake_gh(review_tools, "api", "--paginate", "--slurp", endpoint, STUB_CHECK_RUNS=runs)
    assert [len(page["check_runs"]) for page in json.loads(slurped.stdout)] == [100, 1]
    refused = _fake_gh(review_tools, "api", "--slurp", endpoint, STUB_CHECK_RUNS=runs)
    assert refused.returncode != 0


def test_fake_gh_pages_pull_request_files_like_gh(review_tools):
    files = json.dumps([f"f{i}.py" for i in range(3001)])
    endpoint = "repos/{owner}/{repo}/pulls/1427/files"
    assert (
        len(json.loads(_fake_gh(review_tools, "api", endpoint, STUB_PR_FILES=files).stdout)) == 30
    )
    # Array pages are joined into one array, and GitHub stops listing at 3000 files.
    joined = _fake_gh(
        review_tools, "api", "--paginate", endpoint + "?per_page=100", STUB_PR_FILES=files
    )
    assert len(json.loads(joined.stdout)) == 3000
    slurped = _fake_gh(
        review_tools,
        "api",
        "--paginate",
        "--slurp",
        endpoint + "?per_page=100",
        STUB_PR_FILES=files,
    )
    assert len(json.loads(slurped.stdout)) == 30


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


def test_review_is_not_a_pass_when_it_completed_other_files_than_it_selected(review_tools):
    """#1407 review: equal counts are not coverage. The summary line counts selected files that were
    completed, so the workflow (which reads files=done/selected from it) sees the gap too."""
    coverage = {"selected": ["a.py", "c.py"], "completed": ["a.py", "b.py"]}
    result = _review_pr(review_tools, STUB_COVERAGE=json.dumps(coverage))
    assert result.returncode == 3, result.stdout + result.stderr
    assert "files=1/2" in result.stdout
    assert "NOT a pass: the review did not complete 1 selected file(s): c.py" in result.stdout


def test_review_is_not_a_pass_with_coverage_entries_without_a_file_path(review_tools):
    entries = ["changed.py", {"item_id": "2"}]
    result = _review_pr(
        review_tools, STUB_COVERAGE=json.dumps({"selected": entries, "completed": entries})
    )
    assert result.returncode == 3, result.stdout + result.stderr
    assert "without a file path" in result.stdout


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


FULL = "0123456789abcdef0123456789abcdef01234567"


def _pipeline_helper(name: str) -> str:
    """The source of one top-level helper of the workflow, from ``const <name> =`` to the next blank line."""
    found = re.findall(rf"^const {name} = .*?(?=\n\n)", PIPELINE.read_text(), re.M | re.S)
    assert len(found) == 1, f"{name}: {len(found)} definitions"
    return found[0]


def _js(expression: str, *helpers: str):
    """``expression`` evaluated by node against the workflow's own helpers, as JSON."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = "\n".join(_pipeline_helper(h) for h in helpers)
    script += f"\nprocess.stdout.write(JSON.stringify({expression}))\n"
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)
    return json.loads(result.stdout)


def test_spec_check_is_bound_to_the_reviewed_head():
    """#1407 workflow: head_sha is required of the spec check and compared with the review's head."""
    source = PIPELINE.read_text()
    required = re.search(r"^  required: \[([^\]]*)\],\n\}\nconst CI_RESULT", source, re.M)
    assert required and "'head_sha'" in required.group(1)
    # Both places that accept a spec check (the review loop and the CI repair) bind it through sameHead.
    assert "!sameHead(sc.head_sha, rv0.head_sha)" in source
    assert "!sameHead(sc.head_sha, rv.head_sha)" in source
    assert "sc.head_sha !==" not in source
    # Both read the review's head and completeness from the script's own line.
    assert "const rv0 = readReview(" in source
    assert "const rv = readReview(" in source


@pytest.mark.parametrize(
    ("a", "b", "same"),
    [
        (FULL, FULL, True),
        (FULL, FULL.upper(), True),
        (f" {FULL}\n", FULL, True),
        (FULL, FULL[:8], False),
        (FULL[:8], FULL[:8], False),
        (FULL, "f" * 40, False),
        ("g" * 40, "g" * 40, False),
        ("", "", False),
        (None, None, False),
    ],
)
def test_same_head_needs_one_full_sha_ignoring_case(a, b, same):
    """#1407 workflow: one commit means two full 40-character SHAs equal ignoring case; anything else fails closed."""
    assert _js(f"sameHead({json.dumps(a)}, {json.dumps(b)})", "FULL_SHA", "sameHead") is same


def _read_review(line: str, **fields) -> dict:
    review = {"raw_first_line": line, "complete": False, "exit_code": 0, "findings": [], **fields}
    return _js(f"readReview({json.dumps(review)})", "readReview")


def test_review_head_and_completeness_come_from_the_script_line():
    """#1407 workflow: the reviewed head is the one review_pr.sh printed, not the agent's copy of it."""
    line = (
        f"PR #7 head {FULL.upper()} review=complete model=cx/gpt-6.2-sol files=3/3 findings=0 "
        "tool_calls=4 tool_failures=0 reviewer_family=codex"
    )
    review = _read_review(line, head_sha="f" * 40)
    assert review["complete"] is True
    assert review["head_sha"] == FULL
    assert _read_review(line.replace("files=3/3", "files=2/3"), complete=True)["complete"] is False
    # A line without a full head SHA leaves no head, so the spec check cannot be bound to it.
    assert _read_review(line.replace(FULL.upper(), FULL[:8]), head_sha=FULL)["head_sha"] == ""


@pytest.mark.parametrize(
    ("validators_pass", "gaps", "count"),
    [(True, 0, 0), (False, 0, 1), (None, 0, 1), (True, 1, 1), (False, 1, 2)],
)
def test_failed_validator_without_gaps_is_not_verified(validators_pass, gaps, count):
    """#1407 workflow: validators_pass !== true adds a gap; raw sc.gaps no longer decides alone."""
    gap = {"kind": "scenario_without_test", "path": "a.py", "text": "t"}
    spec_check = {"validators_pass": validators_pass, "gaps": [gap] * gaps}
    assert _js(f"specGaps({json.dumps(spec_check)}).length", "specGaps") == count
    source = PIPELINE.read_text()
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


def test_pack_says_when_the_open_pr_list_is_cut(monkeypatch, tmp_path):
    """#1407 pack: gh pr list reads 30 PRs unless told; the pack asks for PR_LIMIT and says when it hit it."""
    pack = _build_pack()
    calls: list[list[str]] = []

    def fake_sh(args, cwd):
        calls.append(args)
        return "\n".join(f"#{n} b t :: other.py" for n in range(count))

    monkeypatch.setattr(pack, "sh", fake_sh)
    count = pack.PR_LIMIT
    assert pack.open_prs_touching(["a.py"], tmp_path) == [
        f"[truncated: only the {pack.PR_LIMIT} most recent open PRs were read]"
    ]
    assert calls[0][calls[0].index("--limit") + 1] == str(pack.PR_LIMIT)
    count = 3
    assert pack.open_prs_touching(["other.py"], tmp_path) == [
        f"#{n} b t :: other.py" for n in range(3)
    ]
