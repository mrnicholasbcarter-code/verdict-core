"""``on_main`` attests the merge commit M from the required checks of ``main`` (D3, task 8.5)."""

from __future__ import annotations

import hashlib
import json
import re
import shlex
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.helpers import closeout_fixture
from tests.helpers.closeout_fixture import (  # noqa: F401
    PROTECTION,
    FakeGh,
    FakeInstalledMain,
    StoryHarness,
    check_runs_argv,
    protection_answer,
    run_line,
    runs_answer,
)
from verdict.closeout import ledger, onmain
from verdict.closeout.identity import Completed

HEAD_OF_PR = "b" * 40
WRITE_FLAGS = {"-X", "--method", "-f", "-F", "--field", "--raw-field", "--input"}
HOURS = 3600

fake_installed_main = closeout_fixture.fake_installed_main  # the shared pytest fixture


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "vh"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return tmp_path / "vh" / "closeout"


@pytest.fixture
def h(fake_installed_main: FakeInstalledMain) -> StoryHarness:
    return StoryHarness(fake_installed_main)


def _on_main(h: StoryHarness) -> ledger.Entry:
    return next(e for e in h.step_entries() if e.fields["step"] == "on_main")


def _on_main_entries(h: StoryHarness) -> list[ledger.Entry]:
    return [e for e in h.step_entries() if e.fields["step"] == "on_main"]


class TestOnMainArgv:
    def test_argument_lists_are_fixed_and_read_only(self) -> None:
        assert onmain.required_argv() == PROTECTION
        argv = onmain.check_runs_argv("a" * 40)
        assert argv[:3] == ("gh", "api", "--paginate")
        assert argv[3] == "repos/{owner}/{repo}/commits/" + "a" * 40 + "/check-runs?per_page=100"
        assert argv[4] == "--jq" and argv[5] == onmain.CHECK_RUNS_JQ
        for needed in ("id", "name", "status", "conclusion", "head_sha", "details_url", "app_id"):
            assert needed in onmain.CHECK_RUNS_JQ
        assert not WRITE_FLAGS & (set(argv) | set(onmain.required_argv()))

    @pytest.mark.parametrize(
        "bad",
        ["", "abc", "A" * 40, "g" * 40, "a" * 39, "a" * 41, "a" * 40 + "\n", "a/../b" + "a" * 34],
    )
    def test_merge_commit_must_be_40_hex_before_it_reaches_argv(
        self, h: StoryHarness, bad: str
    ) -> None:
        with pytest.raises(ValueError, match="40-hex"):
            onmain.check_runs_argv(bad)
        with pytest.raises(ValueError, match="40-hex"):
            onmain.run_on_main(h.gh, root=h.main.root, merge_sha=bad)
        assert h.gh.calls == []  # not even the protection read ran


class TestOnMain:
    @pytest.mark.parametrize(
        ("m_conclusion", "h_conclusion", "failed"),
        [("failure", "success", "on_main_not_green"), ("success", "failure", None)],
    )
    def test_pull_request_head_checks_never_decide_on_main(
        self, h: StoryHarness, m_conclusion: str, h_conclusion: str, failed: str | None
    ) -> None:
        merge = h.main.merge
        h.set_runs(run_line(5, "ci-ok", head_sha=merge, conclusion=m_conclusion))
        head_read = check_runs_argv(HEAD_OF_PR)
        h.gh.answer(
            head_read,
            runs_answer(run_line(9, "ci-ok", head_sha=HEAD_OF_PR, conclusion=h_conclusion)),
        )
        h.invoke()
        assert _on_main(h).fields["failed"] == failed
        calls = h.gh.gh_calls
        assert head_read not in calls
        assert not any(HEAD_OF_PR in word for call in calls for word in call)
        assert not any(call[:3] == ("gh", "pr", "checks") for call in calls)
        reads = [c for c in calls if c[:2] == ("gh", "api")]
        assert reads == [PROTECTION, check_runs_argv(merge)]
        assert any(merge in word for word in reads[1])
        assert "--paginate" in reads[1]
        assert not WRITE_FLAGS & {word for call in reads for word in call}

    def test_check_run_for_another_commit_or_app_does_not_count(self, h: StoryHarness) -> None:
        merge = h.main.merge
        h.set_protection(("ci-ok", 15368))
        h.set_runs(
            run_line(10, "ci-ok", head_sha="c" * 40),  # another commit
            run_line(11, "ci-ok", head_sha=merge, app_id=99),  # another app
            run_line(12, "not-required", head_sha=merge),  # not a required name
        )
        result = h.invoke()
        assert result.state == "waiting_checks" and result.failed_cycles == 0
        assert _on_main(h).fields["pending"] is True
        h.set_runs(run_line(13, "ci-ok", head_sha=merge))  # the right commit and app
        assert h.invoke().state == "waiting_window"
        assert _on_main_entries(h)[-1].fields["failed"] is None

    def test_greatest_id_among_the_counting_runs_decides(self, h: StoryHarness) -> None:
        merge = h.main.merge
        h.set_runs(
            run_line(20, "ci-ok", head_sha=merge, conclusion="failure"),
            run_line(22, "ci-ok", head_sha=merge),
            run_line(21, "ci-ok", head_sha=merge, conclusion="cancelled"),
        )
        h.invoke()
        assert _on_main(h).fields["failed"] is None

    def test_a_later_failing_run_of_the_same_check_wins(self, h: StoryHarness) -> None:
        merge = h.main.merge
        h.set_runs(
            run_line(30, "ci-ok", head_sha=merge),
            run_line(31, "ci-ok", head_sha=merge, conclusion="failure"),
        )
        h.invoke()
        assert _on_main(h).fields["failed"] == "on_main_not_green"

    def test_required_checks_are_read_from_branch_protection(self, h: StoryHarness) -> None:
        merge = h.main.merge
        h.set_protection(("custom-check", None))
        h.set_runs(run_line(1, "custom-check", head_sha=merge))  # no ci-ok run at all
        h.invoke()
        entry = _on_main(h)
        assert entry.fields["failed"] is None and entry.fields["required"] == ["custom-check"]

    def test_every_required_name_must_report(self, h: StoryHarness) -> None:
        merge = h.main.merge
        h.set_protection(("custom-check", None), ("another-check", None))
        h.set_runs(run_line(1, "custom-check", head_sha=merge))
        h.invoke()
        last = _on_main(h)
        assert last.fields["pending"] is True
        assert last.fields["required"] == ["custom-check", "another-check"]
        assert h.status().state == "waiting_checks"

    def test_passing_on_main_records_the_merge_commit_and_the_run_url(
        self, h: StoryHarness
    ) -> None:
        merge = h.main.merge
        h.invoke()
        entry = _on_main(h)
        assert entry.fields["sha"] == merge and entry.fields["exit_code"] == 0
        assert entry.fields["command"] == "gh " + shlex.join(check_runs_argv(merge)[1:])
        assert merge in entry.fields["command"]
        stored = (ledger.closeout_home() / h.decl.story / entry.fields["output"]).read_bytes()
        assert b"https://github.example/runs/1" in stored
        required = entry.fields["required_output"]
        text = (ledger.closeout_home() / h.decl.story / required["path"]).read_bytes()
        assert required["sha256"] == hashlib.sha256(text).hexdigest()
        assert json.loads(text)["checks"][0]["context"] == "ci-ok"
        assert entry.fields["required"] == ["ci-ok"]

    @pytest.mark.parametrize(
        "answer",
        [
            Completed(1, ""),
            Completed(0, "not json"),
            Completed(0, json.dumps({"strict": True})),
            Completed(0, json.dumps({"checks": []})),
            Completed(0, json.dumps({"checks": [{"context": 5}]})),
            Completed(1, json.dumps({"checks": [{"context": "ci-ok"}]})),
        ],
    )
    def test_unreadable_required_checks_fail_the_step(
        self, h: StoryHarness, answer: Completed
    ) -> None:
        h.gh.answer(PROTECTION, answer)
        result = h.invoke()
        entry = _on_main(h)
        assert entry.fields["failed"] == "required_checks_unknown"
        assert [c for c in h.gh.gh_calls if c[:3] == ("gh", "api", "--paginate")] == []
        assert result.failed_cycles == 1 and result.state == "needs_first"
        assert h.steps()[:3] == ["item-1", "item-2", "doctor"]  # the other steps still ran

    def test_a_marker_that_the_stored_text_does_not_hold_fails_the_cycle(
        self, h: StoryHarness
    ) -> None:
        merge = h.main.merge
        line = run_line(10, "ci-ok", head_sha=merge)
        line["details_url"] = "https://github.example/runs/caf\u00e9"  # the raw text keeps \\u00e9
        h.set_runs(line)

        result = h.invoke()

        entry = _on_main(h)
        assert entry.fields["failed"] == "marker_missing"
        assert result.failed_cycles == 1 and result.state == "needs_first"
        assert len(ledger.replay(h.decl.story)) == len(h.entries())  # the ledger still replays

    @pytest.mark.parametrize(
        "conclusion",
        ["failure", "cancelled", "timed_out", "skipped", "neutral", "action_required", "stale"],
    )
    def test_failed_required_check_fails_the_cycle(self, h: StoryHarness, conclusion: str) -> None:
        merge = h.main.merge
        h.set_protection(("ci-ok", None), ("osv-security / osv-scan", None))
        h.set_runs(
            run_line(1, "ci-ok", head_sha=merge, conclusion=conclusion),
            run_line(
                2, "osv-security / osv-scan", head_sha=merge, status="in_progress", conclusion=None
            ),
        )
        result = h.invoke()
        entry = _on_main(h)
        assert entry.fields["failed"] == "on_main_not_green"
        assert (
            "ci-ok" in entry.fields["detail"]
            and "https://github.example/runs/1" in entry.fields["detail"]
        )
        assert result.failed_cycles == 1 and result.exit_code == 1

    @pytest.mark.parametrize("status", ["queued", "in_progress"])
    def test_running_required_check_waits_without_failing_the_cycle(
        self, h: StoryHarness, status: str
    ) -> None:
        merge = h.main.merge
        h.set_runs(
            run_line(1, "ci-ok", head_sha=merge, status=status, conclusion=None),
            then=runs_answer(run_line(1, "ci-ok", head_sha=merge)),
        )
        result = h.invoke()
        assert (result.state, result.failed_cycles, result.exit_code) == ("waiting_checks", 0, 0)
        assert result.until == h.clock() + __import__("datetime").timedelta(hours=24)
        status_now = h.status()
        assert status_now.state == "waiting_checks" and status_now.until == result.until
        assert _on_main(h).fields["failed"] is None and _on_main(h).fields["pending"] is True
        again = h.invoke()
        assert again.state == "waiting_window" and again.failed_cycles == 0

    def test_unreported_required_check_waits_and_then_needs_a_person(self, h: StoryHarness) -> None:
        h.set_runs()  # a required name with no run for M, ever
        start = h.clock()
        outcomes = []
        for hours in (0, 23, 1):  # the start, 23 hours, 24 hours
            h.clock.advance(hours=hours)
            outcomes.append(h.invoke())
        h.clock.advance(minutes=5)
        outcomes.append(h.invoke())
        h.clock.advance(minutes=5)
        outcomes.append(h.invoke())
        entries = _on_main_entries(h)
        assert [e.fields["pending"] for e in entries] == [True, True, False, False, False]
        assert [e.fields["failed"] for e in entries] == [
            None,
            None,
            "on_main_wait_exceeded",
            "on_main_wait_exceeded",
            "on_main_wait_exceeded",
        ]
        assert [r.failed_cycles for r in outcomes] == [0, 0, 1, 2, 3]
        assert [r.state for r in outcomes] == [
            "waiting_checks",
            "waiting_checks",
            "needs_first",
            "needs_first",
            "needs_person",
        ]
        assert outcomes[1].until == start + __import__("datetime").timedelta(hours=24)
        assert h.status().state == "needs_person"
        assert not [e for e in h.entries() if e.kind == "draft"]
        mark = h.mark()
        assert h.invoke().state == "needs_person" and h.spawned_since(mark) == (0, 0)


def _push_filter_problems(name: str, workflow: dict[Any, Any]) -> list[str]:
    triggers = workflow.get("on", workflow.get(True))
    problems: list[str] = []
    if not isinstance(triggers, dict) or "push" not in triggers:
        return [f"{name}: no push trigger"]
    push = triggers["push"] or {}
    if "main" not in (push.get("branches") or []):
        problems.append(f"{name}: push does not run on main")
    for key in ("paths", "paths-ignore", "tags", "tags-ignore", "branches-ignore"):
        if key in push:
            problems.append(f"{name}: push has {key}")
    return problems


_REQUIRED_JOBS = ("changes", "test", "test-shard", "shard-union", "lint", "security", "type-check")
_SKIPPABLE_JOBS = ("install-smoke", "build", "typescript-contract-parity", "client-package-smoke")
_CODE_ONLY = "needs.changes.outputs.code == 'true'"


_CODE_OUTPUT = re.compile(
    r'if \[ "\$\{\{ github\.event_name \}\}" = "pull_request" \]; then\s+'
    r'echo "code=\$\{\{ steps\.filter\.outputs\.code \}\}" >> "\$GITHUB_OUTPUT"\s+'
    r'else\s+echo "code=true" >> "\$GITHUB_OUTPUT"\s+fi'
)


def _sets_code_outside_pull_requests(job: object) -> bool:
    """Only a pull request may be filtered by paths: every other event (a push) has code=true."""
    steps = job.get("steps") if isinstance(job, dict) else None
    return any(
        isinstance(step, dict)
        and step.get("id") == "set"
        and _CODE_OUTPUT.search(str(step.get("run", ""))) is not None
        for step in steps or []
    )


def _job_problems(workflow: dict[Any, Any]) -> list[str]:
    """What would let ``ci-ok`` pass, or go missing, without the required jobs having run.

    The 24-hour wait assumes a green ``ci-ok`` on main means the required jobs succeeded:
    ``ci-ok`` must always run and need every job, the required jobs (``changes`` and
    ``security`` included) must never be skipped by a job-level condition, and only the four
    skippable jobs may be skipped, and only for a push that touched no code.
    """
    jobs = workflow.get("jobs") or {}
    problems: list[str] = []
    gate = jobs.get("ci-ok")
    if not isinstance(gate, dict):
        return ["no ci-ok job"]
    if str(gate.get("if", "")).replace(" ", "") != "always()":
        problems.append("ci-ok does not run with if: always()")
    needs = gate.get("needs") or []
    for name in (*_REQUIRED_JOBS, "coverage", *_SKIPPABLE_JOBS):
        if name not in jobs:
            problems.append(f"{name} job is missing")
        elif name not in needs:
            problems.append(f"ci-ok does not need {name}")
    if not _sets_code_outside_pull_requests(jobs.get("changes")):
        problems.append("changes does not set code=true for events other than pull_request")
    for name in _REQUIRED_JOBS:
        if isinstance(jobs.get(name), dict) and "if" in jobs[name]:
            problems.append(f"required job {name} has a job-level if")
    for name in _SKIPPABLE_JOBS:
        condition = jobs.get(name, {}).get("if") if isinstance(jobs.get(name), dict) else None
        if condition is not None and condition != _CODE_ONLY:
            problems.append(f"skippable job {name} has an unexpected if: {condition}")
    return problems


def _security_problems(workflow: dict[Any, Any]) -> list[str]:
    """The required ``osv-security / osv-scan`` check comes from this job; it must exist."""
    jobs = workflow.get("jobs") or {}
    return (
        []
        if isinstance(jobs.get("osv-security"), dict)
        else ["security.yml does not define osv-security"]
    )


class TestWorkflowAssumption:
    def test_both_required_workflows_run_on_every_push_to_main(self) -> None:
        root = Path(__file__).resolve().parents[1] / ".github" / "workflows"
        for name in ("ci.yml", "security.yml"):
            workflow = yaml.safe_load((root / name).read_text(encoding="utf-8"))
            assert _push_filter_problems(name, workflow) == []

    @pytest.mark.parametrize("key", ["paths", "paths-ignore"])
    def test_a_path_filter_on_push_is_caught(self, key: str) -> None:
        workflow = {True: {"push": {"branches": ["main"], key: ["src/**"]}}}
        assert _push_filter_problems("x.yml", workflow) == [f"x.yml: push has {key}"]
        assert _push_filter_problems("x.yml", {True: {"push": {"branches": ["dev"]}}})
        assert _push_filter_problems("x.yml", {True: {"pull_request": None}})

    def test_ci_gate_and_required_jobs_cannot_be_skipped(self) -> None:
        root = Path(__file__).resolve().parents[1] / ".github" / "workflows"
        workflow = yaml.safe_load((root / "ci.yml").read_text(encoding="utf-8"))
        assert _job_problems(workflow) == []

    @staticmethod
    def _real() -> dict[Any, Any]:
        root = Path(__file__).resolve().parents[1] / ".github" / "workflows"
        loaded = yaml.safe_load((root / "ci.yml").read_text(encoding="utf-8"))
        assert isinstance(loaded, dict)
        return loaded

    def test_ci_ok_losing_always_is_caught(self) -> None:
        workflow = self._real()
        del workflow["jobs"]["ci-ok"]["if"]
        assert _job_problems(workflow) == ["ci-ok does not run with if: always()"]

    @pytest.mark.parametrize("name", ["changes", "security", "lint"])
    def test_a_condition_on_a_required_job_is_caught(self, name: str) -> None:
        workflow = self._real()
        workflow["jobs"][name]["if"] = _CODE_ONLY
        assert _job_problems(workflow) == [f"required job {name} has a job-level if"]

    @pytest.mark.parametrize("name", ["changes", "security", "build"])
    def test_ci_ok_not_needing_a_job_is_caught(self, name: str) -> None:
        workflow = self._real()
        workflow["jobs"]["ci-ok"]["needs"].remove(name)
        assert _job_problems(workflow) == [f"ci-ok does not need {name}"]

    @staticmethod
    def _set_step(workflow: dict[Any, Any]) -> dict[str, Any]:
        steps = workflow["jobs"]["changes"]["steps"]
        return next(step for step in steps if step.get("id") == "set")

    def test_changes_not_setting_code_true_off_pull_requests_is_caught(self) -> None:
        workflow = self._real()
        step = self._set_step(workflow)
        step["run"] = step["run"].replace('echo "code=true"', 'echo "code=false"')
        assert _job_problems(workflow) == [
            "changes does not set code=true for events other than pull_request"
        ]

    def test_changes_gating_code_on_something_other_than_pull_request_is_caught(self) -> None:
        workflow = self._real()
        step = self._set_step(workflow)
        step["run"] = step["run"].replace("pull_request", "workflow_dispatch")
        assert _job_problems(workflow) == [
            "changes does not set code=true for events other than pull_request"
        ]

    def test_security_workflow_defines_osv_security(self) -> None:
        root = Path(__file__).resolve().parents[1] / ".github" / "workflows"
        workflow = yaml.safe_load((root / "security.yml").read_text(encoding="utf-8"))
        assert _security_problems(workflow) == []

    def test_security_workflow_without_osv_security_is_caught(self) -> None:
        root = Path(__file__).resolve().parents[1] / ".github" / "workflows"
        workflow = yaml.safe_load((root / "security.yml").read_text(encoding="utf-8"))
        del workflow["jobs"]["osv-security"]
        assert _security_problems(workflow) == ["security.yml does not define osv-security"]

    def test_a_skippable_job_with_another_condition_is_caught(self) -> None:
        workflow = self._real()
        workflow["jobs"]["build"]["if"] = "github.event_name == 'push'"
        assert _job_problems(workflow) == [
            "skippable job build has an unexpected if: github.event_name == 'push'"
        ]

    def test_a_missing_security_job_is_caught(self) -> None:
        workflow = self._real()
        del workflow["jobs"]["security"]
        assert "security job is missing" in _job_problems(workflow)
