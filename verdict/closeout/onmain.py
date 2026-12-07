"""``on_main``: do the required checks of ``main`` hold for the merge commit M (D3, task 8.5).

Two read-only ``gh api`` GETs, each with a fixed argument list (``{owner}/{repo}`` is left for
``gh`` to fill from the installed root):

1. the required checks of ``main`` (branch protection), then
2. ``--paginate`` the check runs of M with a fixed ``--jq`` that prints one object per run.

Nothing here reads the pull request head or runs ``gh pr checks``: those describe the head H,
which is not what was merged. ``run`` is the injected process function (see
``execute.make_run``); a fake ``gh`` in tests is a table from these exact argument lists.
"""

from __future__ import annotations

import json
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from verdict.closeout.identity import Run, is_sha

GH_TIMEOUT_SECONDS = 60

REQUIRED_ENDPOINT = "repos/{owner}/{repo}/branches/main/protection/required_status_checks"
CHECK_RUNS_JQ = (
    ".check_runs[] | {id: .id, name: .name, status: .status, conclusion: .conclusion, "
    "head_sha: .head_sha, details_url: .details_url, app_id: .app.id}"
)

PASSED = "passed"
FAILED = "failed"
PENDING = "pending"
UNKNOWN = "unknown"

NOT_GREEN = "on_main_not_green"
ON_MAIN_PENDING = "on_main_pending"
REQUIRED_UNKNOWN = "required_checks_unknown"
READ_FAILED = "on_main_read_failed"


def required_argv() -> tuple[str, ...]:
    return ("gh", "api", REQUIRED_ENDPOINT)


def check_runs_argv(merge_sha: str) -> tuple[str, ...]:
    """The check-runs read of M. M is 40-hex before it reaches an argument list."""
    if not is_sha(merge_sha):
        raise ValueError(f"merge commit is not a 40-hex sha: {merge_sha!r}")
    return (
        "gh",
        "api",
        "--paginate",
        f"repos/{{owner}}/{{repo}}/commits/{merge_sha}/check-runs?per_page=100",
        "--jq",
        CHECK_RUNS_JQ,
    )


def canonical_gh_command(argv: tuple[str, ...]) -> str:
    """``gh`` plus the shell-joined arguments (names M for the check-runs read)."""
    return shlex.join(argv)


@dataclass(frozen=True)
class Required:
    name: str
    app_id: int | None


@dataclass(frozen=True)
class CheckRun:
    id: int
    name: str
    status: str
    conclusion: str | None
    head_sha: str
    details_url: str
    app_id: int | None


def parse_required(text: str) -> tuple[Required, ...] | None:
    """Required checks from the protection answer; ``None`` when it is unusable or names none."""
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    checks = data.get("checks")
    if not isinstance(checks, list) or not checks:
        return None
    found: list[Required] = []
    for check in checks:
        if not isinstance(check, dict):
            return None
        name = check.get("context")
        app_id = check.get("app_id")
        if not isinstance(name, str) or not name:
            return None
        if app_id is not None and (isinstance(app_id, bool) or not isinstance(app_id, int)):
            return None
        found.append(Required(name, app_id))
    return tuple(found)


def _int_or_none(value: Any) -> int | bool | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        return False
    return value


def parse_runs(text: str) -> tuple[CheckRun, ...] | None:
    """One JSON object per line, as the fixed ``--jq`` prints them; ``None`` when any is malformed."""
    runs: list[CheckRun] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except (ValueError, RecursionError):
            return None
        if not isinstance(item, dict):
            return None
        run_id = item.get("id")
        app_id = _int_or_none(item.get("app_id"))
        conclusion = item.get("conclusion")
        strings = (
            item.get("name"),
            item.get("status"),
            item.get("head_sha"),
            item.get("details_url"),
        )
        if isinstance(run_id, bool) or not isinstance(run_id, int) or app_id is False:
            return None
        if not all(isinstance(value, str) for value in strings):
            return None
        if conclusion is not None and not isinstance(conclusion, str):
            return None
        name, status, head_sha, details_url = (str(value) for value in strings)
        runs.append(CheckRun(run_id, name, status, conclusion, head_sha, details_url, app_id))
    return tuple(runs)


@dataclass(frozen=True)
class Verdict:
    outcome: str  # passed | failed | pending
    reason: str | None
    detail: str
    marker: str


def evaluate(required: tuple[Required, ...], runs: tuple[CheckRun, ...], merge_sha: str) -> Verdict:
    """Decide from the runs of M. A run counts only for its required name, ``head_sha`` == M and app id.

    Of the runs that count the greatest ``id`` is the current one. Any required run that is
    completed without ``success`` fails the step, even while another is still running.
    """
    selected: dict[str, CheckRun | None] = {}
    for need in required:
        counting = [
            run
            for run in runs
            if run.name == need.name
            and run.head_sha == merge_sha
            and (need.app_id is None or run.app_id == need.app_id)
        ]
        selected[need.name] = max(counting, key=lambda run: run.id) if counting else None
    first = selected[required[0].name]
    marker = first.details_url if first is not None else ""
    bad = [
        f"{name}: {run.conclusion} {run.details_url}"
        for name, run in selected.items()
        if run is not None and run.status == "completed" and run.conclusion != "success"
    ]
    if bad:
        return Verdict(FAILED, NOT_GREEN, "; ".join(bad), marker)
    waiting = [name for name, run in selected.items() if run is None or run.status != "completed"]
    if waiting:
        return Verdict(PENDING, ON_MAIN_PENDING, ", ".join(waiting), marker)
    return Verdict(PASSED, None, "", marker)


@dataclass(frozen=True)
class OnMainResult:
    outcome: str  # passed | failed | pending | unknown
    reason: str | None
    detail: str
    command: str
    exit_code: int | None
    stdout: str
    required: tuple[str, ...]
    required_text: str
    marker: str


def run_on_main(run: Run, *, root: Path, merge_sha: str) -> OnMainResult:
    """Read the required checks, then the check runs of M, and decide. At most two process calls."""
    check_runs = check_runs_argv(merge_sha)  # refuses a malformed M before any argv exists
    protection_argv = required_argv()
    protection = run("gh_api", protection_argv, cwd=root, timeout=GH_TIMEOUT_SECONDS)
    required = (
        parse_required(protection.stdout)
        if protection.exit_code == 0 and not protection.timed_out
        else None
    )
    if required is None:
        return OnMainResult(
            UNKNOWN,
            REQUIRED_UNKNOWN,
            "the required checks of main could not be read",
            canonical_gh_command(protection_argv),
            protection.exit_code,
            protection.stdout,
            (),
            protection.stdout,
            "",
        )
    names = tuple(need.name for need in required)
    command = canonical_gh_command(check_runs)
    done = run("gh_api", check_runs, cwd=root, timeout=GH_TIMEOUT_SECONDS)
    runs = parse_runs(done.stdout) if done.exit_code == 0 and not done.timed_out else None
    if runs is None:
        return OnMainResult(
            FAILED,
            READ_FAILED,
            "timeout" if done.timed_out else "the check runs of the merge commit could not be read",
            command,
            done.exit_code,
            done.stdout,
            names,
            protection.stdout,
            "",
        )
    verdict = evaluate(required, runs, merge_sha)
    return OnMainResult(
        verdict.outcome,
        verdict.reason,
        verdict.detail,
        command,
        done.exit_code,
        done.stdout,
        names,
        protection.stdout,
        verdict.marker,
    )
