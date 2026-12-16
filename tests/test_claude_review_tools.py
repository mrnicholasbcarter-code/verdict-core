"""Offline acceptance checks for the tracked story-review shell tools."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def review_tools(tmp_path: Path) -> tuple[Path, dict[str, str], Path]:
    tools = tmp_path / ".claude" / "tools"
    tools.mkdir(parents=True)
    state = tmp_path / "state"
    (state / "reviews").mkdir(parents=True)
    for name in ("review_pr.sh", "verify_ready.sh", "cross_review.sh"):
        source = (REPO / ".claude" / "tools" / name).read_text()
        (tools / name).write_text(source.replace("/tmp/claude-takeover", str(state)))
    # The /cross-review wrapper ran the review scripts from /tmp/claude-takeover before #1445.
    shutil.copy(tools / "review_pr.sh", state / "review_pr.sh")
    (state / "review_pr.sh").chmod(0o755)
    (state / "run_review.py").write_text("")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    stub = bin_dir / "stub"
    stub.write_text(
        f"#!{sys.executable}\n"
        + """import json, os, pathlib, shutil, sys
args = sys.argv[1:]
name = pathlib.Path(sys.argv[0]).name
if name == "git":
    if os.environ.get("STUB_GIT_CALLS"):
        with open(os.environ["STUB_GIT_CALLS"], "a") as stream:
            stream.write(" ".join(args) + "\\n")
    if "cat-file" in args:
        sys.exit(1 if os.environ.get("STUB_MISSING_HEAD") == "1" else 0)
    elif "rev-parse" in args:
        print("a" * 40)
    elif "diff" in args:
        print("changed.py")
    elif "worktree" in args:
        if "add" in args:
            pathlib.Path(args[-2]).mkdir(parents=True)
        elif "remove" in args:
            shutil.rmtree(args[-1])
elif name == "gh":
    files = json.loads(os.environ.get("STUB_PR_FILES") or '["changed.py"]')
    if "headRefOid" in args:
        print(os.environ.get("STUB_HEAD_SHA") or "a" * 40)
    elif "changedFiles" in args:
        print(len(files))
    elif "state" in args:
        print("OPEN")
    else:
        # The REST list endpoints, paged the way GitHub and gh 2.x page them (#1407; gh api --help):
        # per_page from the URL (default 30, at most 100); the PR files list stops at 3000 files;
        # without --paginate only page 1; --paginate alone joins array pages into one array but prints
        # object pages one after another (not one JSON document); --slurp wraps the pages in a list and
        # is refused without --paginate. STUB_PAGES_SERVED stops paging early, like a gh that loses pages.
        from urllib.parse import parse_qs, urlsplit
        url = next(a for a in args if a.startswith("repos/"))
        size = min(100, int(parse_qs(urlsplit(url).query).get("per_page", ["30"])[0]))
        if "/files" in url:
            items = [f if isinstance(f, dict) else {"filename": f, "status": "modified"} for f in files][:3000]
            wrap = lambda chunk: chunk
        else:
            green = {"name": "lint", "status": "completed", "conclusion": "success"}
            items = json.loads(os.environ.get("STUB_CHECK_RUNS") or "null") or [green]
            wrap = lambda chunk: {"total_count": len(items), "check_runs": chunk}
        pages = [wrap(items[i:i + size]) for i in range(0, max(len(items), 1), size)]
        pages = pages[:int(os.environ.get("STUB_PAGES_SERVED") or len(pages))]
        if "--slurp" in args and "--paginate" not in args:
            sys.exit("`--paginate` required when passing `--slurp`")
        if "--paginate" not in args:
            print(json.dumps(pages[0]))
        elif "--slurp" in args:
            print(json.dumps(pages))
        elif isinstance(pages[0], list):
            print(json.dumps([item for page in pages for item in page]))
        else:
            print("".join(json.dumps(page) for page in pages))
else:
    if args[:2] == ["-I", "-"]:
        sys.exit(0 if os.environ.get("STUB_EXHAUSTED") == "1" else 1)
    model, out = args[4:6]
    served = os.environ.get("STUB_SERVED") or model
    with open(os.environ["STUB_CALLS"], "a") as stream:
        stream.write(model + "\\n")
    coverage = json.loads(os.environ.get("STUB_COVERAGE") or "null") or {
        "selected": ["changed.py"], "completed": ["changed.py"]}
    pathlib.Path(out).write_text(json.dumps({
        "status": "complete", "llm": {"model": served}, "comments": [],
        "manifest": {"coverage": coverage},
        "tool_calls": {"total": 1, "failure": 0},
    }))
"""
    )
    stub.chmod(0o755)
    for name in ("git", "gh", "review-python"):
        (bin_dir / name).symlink_to(stub)
    environment = {
        "HOME": str(tmp_path),
        "VERDICT_HOME": str(tmp_path / ".verdict"),
        "PATH": f"{bin_dir}{os.pathsep}{os.defpath}",
        "VERDICT_PYTHON": str(bin_dir / "review-python"),
        "STUB_CALLS": str(calls),
    }
    # python3 in the shell script is real; only the review/probe interpreter is stubbed.
    python3 = shutil.which("python3")
    assert python3
    (bin_dir / "python3").symlink_to(python3)
    return tools, environment, calls


def run_review(
    setup: tuple[Path, dict[str, str], Path], *models: str, **settings: str
) -> subprocess.CompletedProcess[str]:
    tools, environment, _ = setup
    result = subprocess.run(
        ["bash", str(tools / "review_pr.sh"), str(tools.parents[1]), "offline acceptance", *models],
        env={**environment, **settings},
        capture_output=True,
        text=True,
        check=False,
    )
    print(result.stdout.strip())
    print(f"EXIT={result.returncode}")
    return result


@pytest.mark.parametrize(
    ("models", "settings", "expected"),
    [
        ((), {}, "cc/claude-sonnet-5-5"),
        ((), {"REVIEW_MODEL": "agy/gemini-custom"}, "agy/gemini-custom"),
        (("agy/gemini-explicit",), {"REVIEW_MODEL": "cc/ignored"}, "agy/gemini-explicit"),
    ],
    ids=["default", "environment", "explicit-wins"],
)
def test_reviewer_selection(review_tools, models, settings, expected):
    result = run_review(review_tools, *models, REVIEW_AUTHOR_FAMILY="codex", **settings)
    assert result.returncode == 0, result.stderr
    assert review_tools[2].read_text().splitlines() == [expected]
    assert f"model={expected}" in result.stdout
    assert "reviewer_family=" in result.stdout


@pytest.mark.parametrize(
    ("model", "author"),
    [
        ("cx/gpt-6.1-sol", "codex"),
        ("codex/other", "codex"),
        ("CX/gpt-6.1-sol", "Codex"),
        ("cc/claude-sonnet-5-5", "claude"),
        ("claude/other", "claude"),
        ("agy/gemini-other", "gemini"),
        ("antigravity/gemini-other", "gemini"),
    ],
)
def test_same_family_is_not_obtained(review_tools, model, author):
    result = run_review(review_tools, model, REVIEW_AUTHOR_FAMILY=author)
    assert result.returncode != 0
    assert "same family" in result.stdout
    assert "NOT a pass" in result.stdout
    assert not review_tools[2].exists()


def test_author_family_fallback_is_skipped(review_tools):
    result = run_review(
        review_tools,
        REVIEW_AUTHOR_FAMILY="codex",
        STUB_EXHAUSTED="1",
        REVIEW_FALLBACK_MODELS="cx/gpt-6.1-sol agy/gemini-safe",
    )
    assert result.returncode == 0, result.stderr
    assert review_tools[2].read_text().splitlines() == ["agy/gemini-safe"]
    assert "same family" in result.stdout
    assert "skipped" in result.stdout
    assert "model=agy/gemini-safe" in result.stdout


def test_no_allowed_fallback_is_not_obtained(review_tools):
    result = run_review(
        review_tools,
        REVIEW_AUTHOR_FAMILY="codex",
        STUB_EXHAUSTED="1",
        REVIEW_FALLBACK_MODELS="cx/gpt-6.1-sol codex/other",
    )
    assert result.returncode != 0
    assert "same family" in result.stdout
    assert "NOT a pass" in result.stdout
    assert not review_tools[2].exists()


def test_unknown_family_is_named_and_treated_as_different(review_tools):
    result = run_review(review_tools, "custom/model", REVIEW_AUTHOR_FAMILY="codex")
    assert result.returncode == 0, result.stderr
    assert "unknown:custom" in result.stdout
    assert "treated as different" in result.stdout


def test_cached_same_family_review_is_not_reused(review_tools):
    result = run_review(review_tools, "cx/gpt-6.1-sol", REVIEW_AUTHOR_FAMILY="claude")
    assert result.returncode == 0
    review_tools[2].unlink()
    result = run_review(review_tools, REVIEW_AUTHOR_FAMILY="codex")
    assert result.returncode == 0, result.stderr
    assert "(stored result for unchanged head)" not in result.stdout
    assert review_tools[2].read_text().splitlines() == ["cc/claude-sonnet-5-5"]


def test_invalid_author_family_is_not_obtained(review_tools):
    result = run_review(review_tools, REVIEW_AUTHOR_FAMILY="openai")
    assert result.returncode != 0
    assert "invalid REVIEW_AUTHOR_FAMILY" in result.stdout
    assert "NOT a pass" in result.stdout
    assert not review_tools[2].exists()


def test_malformed_record_is_not_ready(review_tools):
    tools, environment, _ = review_tools
    record = tools.parents[1] / "state" / "reviews" / ("a" * 40 + ".independent.json")
    record.write_text("{")
    result = subprocess.run(
        ["bash", str(tools / "verify_ready.sh"), "1427"],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert result.stdout.startswith("NOT READY ")
    assert "unreadable review record" in result.stdout
    assert "Traceback" not in result.stderr


def test_missing_reviewer_identity_is_not_a_cached_pass(review_tools):
    tools, _, _ = review_tools
    result = run_review(review_tools, REVIEW_AUTHOR_FAMILY="codex")
    assert result.returncode == 0
    record = tools.parents[1] / "state" / "reviews" / ("a" * 40 + ".cc-claude-sonnet-5-5.json")
    data = json.loads(record.read_text())
    data["llm"] = {}
    record.write_text(json.dumps(data))
    review_tools[2].unlink()
    result = run_review(review_tools, REVIEW_AUTHOR_FAMILY="codex")
    assert result.returncode == 0, result.stderr
    assert "(stored result for unchanged head)" not in result.stdout
    assert review_tools[2].read_text().splitlines() == ["cc/claude-sonnet-5-5"]


def test_readiness_accepts_new_default_not_old_default(review_tools):
    tools, environment, _ = review_tools
    for model, expected in [("cc/claude-sonnet-5-5", 0), ("cx/gpt-6.1-sol", 1)]:
        record = {
            "status": "complete",
            "llm": {"model": model},
            "manifest": {"coverage": {"selected": ["changed.py"], "completed": ["changed.py"]}},
        }
        path = tools.parents[1] / "state" / "reviews" / ("a" * 40 + ".independent.json")
        path.write_text(json.dumps(record))
        result = subprocess.run(
            ["bash", str(tools / "verify_ready.sh"), "1427"],
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == expected, result.stdout + result.stderr


BUILDER_AGENTS = ("verdict-builder.md", "verdict-builder-small.md")
PIPELINE = REPO / ".claude" / "workflows" / "story-pipeline.js"


def check_cross_family(reviewer: str, author: str) -> None:
    """The drift check for a named reviewer route: another family than the author's."""
    family = review_family(reviewer)
    assert not family.startswith("unknown:"), (
        f"reviewer route {reviewer!r} is in no recognised family ({family}): a mistyped route"
    )
    assert family != author, f"reviewer {reviewer} is the author's family {author}"


def review_family(route: str) -> str:
    """The family review_pr.sh assigns a route, from its own table (sourcing runs no review)."""
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1" && review_family "$2"',
            "_",
            str(REPO / ".claude" / "tools" / "review_pr.sh"),
            route,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def builder_text(name: str) -> str:
    return (REPO / ".claude" / "agents" / name).read_text()


def builder_model(text: str) -> str:
    frontmatter = text.split("---")[1]
    pins = re.findall(r"^model:\s*(\S+)\s*$", frontmatter, re.MULTILINE)
    assert len(pins) == 1, pins
    return pins[0]


def pipeline_constant(source: str, name: str) -> str:
    values = re.findall(rf"^const {name} = '([^']+)'", source, re.MULTILINE)
    assert len(values) == 1, f"{name}: {values}"
    return values[0]


def test_pipeline_author_family_matches_builder_pins_and_reviewer_differs():
    families = {review_family(builder_model(builder_text(name))) for name in BUILDER_AGENTS}
    assert len(families) == 1, f"builder agents are pinned to different families: {families}"
    (builder_family,) = families
    assert not builder_family.startswith("unknown:"), builder_family
    source = PIPELINE.read_text()
    author = pipeline_constant(source, "AUTHOR_FAMILY")
    assert author == builder_family, (
        f"pipeline AUTHOR_FAMILY={author!r}, builders are {builder_family!r}"
    )
    reviewer = pipeline_constant(source, "REVIEWER_ROUTE")
    check_cross_family(reviewer, author)
    reviews = re.findall(r"\$\{REVIEW\} ([^;]*);", source)
    assert reviews, "the pipeline never calls review_pr.sh"
    for args in reviews:
        assert args.split()[2:3] == ["${REVIEWER_ROUTE}"], (
            f"review_pr.sh call without the reviewer: {args}"
        )
    for line in source.splitlines():
        if "${REVIEW} " in line or "${VERIFY} " in line:
            assert "REVIEW_AUTHOR_FAMILY=${AUTHOR_FAMILY} " in line, line


@pytest.mark.parametrize("name", BUILDER_AGENTS)
def test_builder_review_recipe_names_an_other_family_reviewer(name):
    text = builder_text(name)
    family = review_family(builder_model(text))
    reviewers = re.findall(r'review_pr\.sh <your worktree path> "[^"]*" ([^\s`]+)`', text)
    assert reviewers, (
        f"{name}: the review recipe names no reviewer, so review_pr.sh uses its default"
    )
    for reviewer in reviewers:
        check_cross_family(reviewer, family)
    assert "Replace `<your family>`" in text
    assert "If no reviewer from another family is available, stop and report." in text


SHA = "a" * 40


def record_path(tools: Path, name: str) -> Path:
    return tools.parents[1] / "state" / "reviews" / f"{SHA}{name}.json"


def write_record(path: Path, model: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(
        {
            "status": "complete",
            "llm": {"model": model},
            "manifest": {"coverage": {"selected": ["x.py"], "completed": ["x.py"]}},
            "comments": [],
            "tool_calls": {"total": 1, "failure": 0},
        }
    )
    path.write_text(text)
    return text


def reviewed(calls: Path) -> list[str]:
    """The reviewer routes the stub review was asked to run, in order."""
    if not calls.exists():
        return []
    return calls.read_text().split()


def run_cross(
    setup: tuple[Path, dict[str, str], Path], *args: str, **settings: str
) -> subprocess.CompletedProcess[str]:
    tools, environment, _ = setup
    result = subprocess.run(
        ["bash", str(tools / "cross_review.sh"), str(tools.parents[1]), *args],
        env={**environment, **settings},
        capture_output=True,
        text=True,
        check=False,
    )
    print(result.stdout.strip())
    print(f"EXIT={result.returncode}")
    return result


def test_stored_record_from_another_model_is_never_reused(review_tools):
    """#1445 item 1: a stored record counts only when its recorded model is the requested one."""
    tools, _, calls = review_tools
    record = record_path(tools, ".independent")
    before = write_record(record, "cc/claude-sonnet-5-5")
    result = run_review(
        review_tools,
        "agy/gemini-3.8-flash-high",
        REVIEW_AUTHOR_FAMILY="codex",
        REVIEW_RECORD_SUFFIX=".independent",
    )
    assert result.returncode != 0, "a Claude record passed as a Gemini review"
    assert "NOT a pass" in result.stdout
    assert "(stored result" not in result.stdout
    assert record.read_text() == before, "the stored record is evidence and must not be rewritten"
    assert reviewed(calls) == []


def test_cross_review_does_not_pass_a_claude_record_as_sol(review_tools):
    """#1445 item 1, the 2026-12-01 case: a Claude record under the plain name is no Sol review."""
    tools, _, calls = review_tools
    legacy = record_path(tools, "")
    before = write_record(legacy, "cc/claude-opus-5-5")
    result = run_cross(review_tools)
    assert "(stored result" not in result.stdout
    assert "cc/claude-opus-5-5" not in result.stdout
    assert legacy.read_text() == before
    if result.returncode == 0:
        assert reviewed(calls)[-1:] == ["cx/gpt-6.2-sol"]


def test_served_model_must_equal_requested_route(review_tools):
    """#1445 item 2: a fresh review served by another model than requested is not a pass."""
    result = run_review(
        review_tools,
        "agy/gemini-3.8-flash-high",
        REVIEW_AUTHOR_FAMILY="codex",
        STUB_SERVED="agy/gemini-2.5-flash",
    )
    assert result.returncode != 0
    assert "NOT a pass" in result.stdout
    assert "agy/gemini-2.5-flash" in result.stdout


def test_cross_review_refuses_a_result_served_by_the_author_family(review_tools):
    """#1445 item 3: a Claude-served result is refused even when a Gemini route was requested."""
    result = run_cross(
        review_tools, "--model", "agy/gemini-3.8-flash-high", STUB_SERVED="cc/claude-sonnet-5-5"
    )
    assert result.returncode != 0, "/cross-review passed a review served by Claude"
    assert "same family" in result.stdout


def test_review_pr_refuses_a_result_served_by_the_author_family(review_tools):
    """#1445 item 3 on review_pr.sh: the served model's family decides, not the requested route."""
    result = run_review(
        review_tools,
        "agy/gemini-3.8-flash-high",
        REVIEW_AUTHOR_FAMILY="claude",
        STUB_SERVED="cc/claude-sonnet-5-5",
    )
    assert result.returncode != 0
    assert "same family" in result.stdout


def test_direct_call_without_author_family_is_refused(review_tools):
    """#1445 item 4: without the author's family no family refusal can apply, so no review."""
    _, _, calls = review_tools
    result = run_review(review_tools, "cx/gpt-6.2-sol")
    assert result.returncode != 0, "review_pr.sh reviewed without knowing the author's family"
    assert "REVIEW_AUTHOR_FAMILY" in result.stdout
    assert reviewed(calls) == []


@pytest.mark.parametrize(
    ("route", "name"),
    [
        ("cx/gpt-6.1-sol", ".cx-gpt-6.1-sol"),
        ("cx/gpt-6.2-sol", ".cx-gpt-6.2-sol"),
        ("agy/gemini-3.8-flash-high", ".agy-gemini-3.8-flash-high"),
    ],
)
def test_record_name_includes_the_reviewer(review_tools, route, name):
    """#1445 item 5: every record is named after its reviewer; the plain <sha>.json is not written."""
    tools, _, _ = review_tools
    result = run_review(review_tools, route, REVIEW_AUTHOR_FAMILY="claude")
    assert result.returncode == 0
    assert record_path(tools, name).exists()
    assert not record_path(tools, "").exists()


def test_cross_review_names_the_sol_record_after_the_reviewer(review_tools):
    """#1445 item 5 through /cross-review: cx/gpt-6.1-sol no longer gets the plain name."""
    tools, _, _ = review_tools
    result = run_cross(review_tools, "--model", "cx/gpt-6.1-sol")
    assert result.returncode == 0
    assert record_path(tools, ".cx-gpt-6.1-sol").exists()
    assert not record_path(tools, "").exists()


def test_cross_review_default_chain_starts_with_gpt_6_2_sol(review_tools):
    """#1445 item 6."""
    _, _, calls = review_tools
    result = run_cross(review_tools)
    assert result.returncode == 0
    assert reviewed(calls)[:1] == ["cx/gpt-6.2-sol"]


@pytest.mark.parametrize("route", ["cxx/gpt-6.2-sol", "gpt-6.2-sol", "sol/gpt-6.2"])
def test_drift_check_rejects_an_unrecognised_reviewer_route(route):
    """#1445 item 7: a mistyped reviewer route is in no known family, so the drift check fails."""
    with pytest.raises(AssertionError):
        check_cross_family(route, "claude")
