"""Live acceptance job: green only with eligible FREE routes, one alert per streak, doctor view."""

from __future__ import annotations

import json
import urllib.error
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from verdict import acceptance, acceptance_state, acceptance_toolcheck
from verdict.acceptance import Check

NOW = datetime(2026, 10, 13, 12, 0, tzinfo=timezone.utc)
NOTE = "verdict acceptance probe 7"


def test_source_sha_uses_installed_direct_url_full_commit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    package = tmp_path / "site-packages" / "verdict"
    dist = package.parent / "verdict_core-0.5.0.dist-info"
    dist.mkdir(parents=True)
    (dist / "direct_url.json").write_text(json.dumps({"vcs_info": {"commit_id": "a" * 40}}))
    monkeypatch.setattr(acceptance, "__file__", str(package / "acceptance.py"))
    assert acceptance._source_sha() == "a" * 40


def test_source_sha_is_unknown_for_non_git_installed_package(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    package = tmp_path / "site-packages" / "verdict"
    package.mkdir(parents=True)
    dist = package.parent / "verdict_core-0.5.0.dist-info"
    dist.mkdir()
    monkeypatch.setattr(acceptance, "__file__", str(package / "acceptance.py"))
    assert acceptance._source_sha() is None


def test_source_sha_ignores_malformed_direct_url_metadata(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    package = tmp_path / "site-packages" / "verdict"
    dist = package.parent / "verdict_core-0.5.0.dist-info"
    dist.mkdir(parents=True)
    (dist / "direct_url.json").write_text(json.dumps({"vcs_info": "malformed"}))
    monkeypatch.setattr(acceptance, "__file__", str(package / "acceptance.py"))
    assert acceptance._source_sha() is None


def test_package_build_preserves_legacy_stamp_string_by_default(tmp_path: Path) -> None:
    from verdict.census_passports_service import package_build

    package = tmp_path / "repo" / "verdict"
    package.mkdir(parents=True)
    (package.parent / "verdict-build.json").write_text(json.dumps({"build": "legacy-build"}))
    assert package_build(package) == "legacy-build"
    assert package_build(package, full_sha=True) == "unrecorded"


def test_source_sha_preserves_legacy_stamp_only_as_unknown_in_exact_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    package = tmp_path / "site-packages" / "verdict"
    package.mkdir(parents=True)
    (package.parent / "verdict-build.json").write_text(json.dumps({"build": "git abc123"}))
    monkeypatch.setattr(acceptance, "__file__", str(package / "acceptance.py"))
    assert acceptance._source_sha() is None


def _verdict(route: str, *, eligible: bool, proven: bool = True) -> dict[str, Any]:
    return {
        "route_id": route,
        "provider": route.split("/")[0],
        "capacity_class": "free",
        "reached": "TASK_ELIGIBLE" if eligible else "ENTITLED",
        "reason": "ranked" if eligible else "no_agentic_probe",
        "supports_tools": True,
        "agentic_capability": {"qualified": proven},
    }


def _good_tool_gateway(blocked: frozenset[str] = frozenset(), bad: frozenset[str] = frozenset()):
    """A fake /v1/chat/completions that passes the 2-turn check unless told otherwise."""

    def post(path: str, body: dict[str, Any]) -> tuple[int, Any]:
        route = body["model"]
        if route in blocked:
            return 403, None
        if route in bad:
            return 200, {"choices": [{"message": {"content": "no tools"}}]}
        turn2 = any(m["role"] == "tool" for m in body["messages"])
        name, args = (
            ("write_file", {"path": "out.txt", "content": NOTE.upper()})
            if turn2
            else ("read_file", {"path": "notes.txt"})
        )
        call = {"id": "c1", "function": {"name": name, "arguments": json.dumps(args)}}
        return 200, {"choices": [{"message": {"content": "", "tool_calls": [call]}}]}

    return post


# -- independent 2-turn check -------------------------------------------------


def test_two_turn_check_passes_fails_and_names_account_blocks() -> None:
    post = _good_tool_gateway(blocked=frozenset({"p/blocked"}), bad=frozenset({"p/bad"}))
    assert acceptance_toolcheck.check_route("p/good", post).outcome == "pass"
    assert acceptance_toolcheck.check_route("p/bad", post).outcome == "fail"
    assert acceptance_toolcheck.check_route("p/blocked", post).outcome == "account"


def _flaky_tool_gateway(
    fail_always: frozenset[str] = frozenset(), fail_once: frozenset[str] = frozenset()
):
    """Fake gateway that fails every attempt on fail_always and the first attempt on fail_once."""
    calls: dict[str, int] = {}

    def post(path: str, body: dict[str, Any]) -> tuple[int, Any]:
        route = body["model"]
        calls[route] = calls.get(route, 0) + 1
        if route in fail_always or (route in fail_once and calls[route] == 1):
            return 502, None
        turn2 = any(m["role"] == "tool" for m in body["messages"])
        name, args = (
            ("write_file", {"path": "out.txt", "content": NOTE.upper()})
            if turn2
            else ("read_file", {"path": "notes.txt"})
        )
        call = {"id": "c1", "function": {"name": name, "arguments": json.dumps(args)}}
        return 200, {"choices": [{"message": {"content": "", "tool_calls": [call]}}]}

    return post


def test_listed_route_fails_once_then_passes_retry_counts_as_pass() -> None:
    listed = [_verdict("p/a", eligible=True), _verdict("p/b", eligible=True)]
    synced = {"p": [{"id": "a"}, {"id": "b"}]}
    quality = acceptance_toolcheck.measure(
        listed,
        [*listed],
        synced=synced,
        cooling=set(),
        post=_flaky_tool_gateway(fail_once={"p/a"}),
        seed="s",
    )
    assert quality["precision"] == pytest.approx(1.0)
    pa = [c for c in quality["checks"] if c["route"] == "p/a"]
    assert [c["attempt"] for c in pa] == [1, 2]
    assert pa[0]["outcome"] == "fail" and pa[1]["outcome"] == "pass"
    assert [c["attempt"] for c in quality["checks"] if c["route"] == "p/b"] == [1]


def test_listed_route_failing_both_attempts_counts_once() -> None:
    listed = [_verdict("p/a", eligible=True), _verdict("p/b", eligible=True)]
    synced = {"p": [{"id": "a"}, {"id": "b"}]}
    quality = acceptance_toolcheck.measure(
        listed,
        [*listed],
        synced=synced,
        cooling=set(),
        post=_flaky_tool_gateway(fail_always={"p/a"}),
        seed="s",
    )
    assert quality["precision"] == pytest.approx(0.5)
    pa = [c for c in quality["checks"] if c["route"] == "p/a"]
    assert [c["attempt"] for c in pa] == [1, 2]
    assert all(c["outcome"] == "fail" for c in pa)


def test_account_blocked_listed_route_is_not_retried() -> None:
    listed = [_verdict("p/blocked", eligible=True)]
    synced = {"p": [{"id": "blocked"}]}
    quality = acceptance_toolcheck.measure(
        listed,
        [*listed],
        synced=synced,
        cooling=set(),
        post=_good_tool_gateway(blocked=frozenset({"p/blocked"})),
        seed="s",
    )
    assert quality["precision"] is None
    pb = [c for c in quality["checks"] if c["route"] == "p/blocked"]
    assert len(pb) == 1 and pb[0]["attempt"] == 1 and pb[0]["outcome"] == "account"


def test_measure_counts_unserved_listed_routes_against_precision() -> None:
    listed = [_verdict("p/a", eligible=True), _verdict("p/ghost", eligible=True)]
    synced = {"p": [{"id": "a"}, {"id": "b"}]}
    verdicts = [*listed, _verdict("p/b", eligible=False)]
    quality = acceptance_toolcheck.measure(
        listed, verdicts, synced=synced, cooling=set(), post=_good_tool_gateway(), seed="s"
    )
    assert quality["listed_unserved"] == ["p/ghost"]
    assert quality["precision"] == pytest.approx(0.5)
    # p/b passes the independent check but is not listed: 1 found of 2.
    assert quality["recall_estimate"] == pytest.approx(0.5)


def test_measure_treats_v1_models_routes_as_served_even_when_synced_omits_the_provider() -> None:
    # ollama-cloud is entirely absent from the synced payload (A39/BOD-439): the
    # gateway's /v1/models catalog is the second evidence source that must be
    # unioned in before a listed route is called "unserved".
    listed = [_verdict("p/a", eligible=True), _verdict("ollama-cloud/gemma4:31b", eligible=True)]
    synced = {"p": [{"id": "a"}]}
    catalog = {"data": [{"id": "ollama-cloud/gemma4:31b"}]}
    quality = acceptance_toolcheck.measure(
        listed,
        listed,
        synced=synced,
        catalog=catalog,
        cooling=set(),
        post=_good_tool_gateway(),
        seed="s",
    )
    assert quality["listed_unserved"] == []
    assert {c["route"] for c in quality["checks"]} == {"p/a", "ollama-cloud/gemma4:31b"}


def test_cooling_providers_need_every_connection_cooling() -> None:
    later = (NOW + timedelta(hours=1)).isoformat()
    rows = [
        {"provider": "a", "rateLimitedUntil": later},
        {"provider": "b", "rateLimitedUntil": later},
        {"provider": "b", "rateLimitedUntil": None},
    ]
    assert acceptance_toolcheck.cooling_providers(rows, NOW) == {"a"}


# -- the run ------------------------------------------------------------------


def _fake_cli(eligibility: dict[str, Any], *, choose_exit: int = 2):
    def run_cli(args: list[str], timeout: float, env: Any = None) -> tuple[int, str, str]:
        # Every check is pointed at the gateway the job measures.
        assert env is not None and env["OMNIROUTE_BASE_URL"] == "http://gw"
        name = args[0]
        if name == "doctor":
            return 0, json.dumps({"status": "ok", "issues": []}), ""
        if name == "eligibility":
            return 0, json.dumps(eligibility), ""
        if name == "choose":
            # main's choose CLI: --task-class is required; there is no --role.
            assert "--task-class" in args and "--role" not in args, args
            assert args[args.index("--capacity") + 1] == "free,subscription"
            return (
                choose_exit,
                "",
                (
                    "verdict choose requires --candidates-json until live catalog probing "
                    "is in a later story"
                ),
            )
        if name == "route":
            return 0, json.dumps({"model": "p/a"}), ""
        return 0, json.dumps({"enabled": True, "provider": "verdict"}), ""

    return run_cli


@pytest.fixture
def live(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    monkeypatch.setattr(
        acceptance, "serve_check", lambda gateway: Check("serve", [], True, "HTTP 200")
    )
    monkeypatch.setattr(
        acceptance,
        "gateway_get",
        lambda base, key, path, timeout=60: (
            {"p": [{"id": "a"}, {"id": "b"}]} if "synced" in path else {"connections": []}
        ),
    )
    monkeypatch.setattr(acceptance_toolcheck, "gateway_post", lambda *a, **k: _good_tool_gateway())
    return tmp_path


def test_v1_models_failure_falls_back_to_synced_only_served_set(
    live: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # synced and providers succeed; /v1/models raises -> measure() still runs
    # on the synced-only served set (the old behaviour), not skipped entirely.
    def gateway_get(base: str, key: str | None, path: str, timeout: float = 60) -> Any:
        if "synced" in path:
            return {"p": [{"id": "a"}]}
        if path == "/v1/models":
            raise urllib.error.URLError("boom")
        return {"connections": []}

    monkeypatch.setattr(acceptance, "gateway_get", gateway_get)
    payload = {"verdicts": [_verdict("p/a", eligible=True)]}
    monkeypatch.setattr(acceptance, "run_cli", _fake_cli(payload))
    result = acceptance.run_acceptance(gateway="http://gw")
    eligibility = next(c for c in result["checks"] if c["name"] == "eligibility")
    quality = eligibility["detail"]["independent_check"]
    assert quality["served_set_source"] == "synced_only"
    assert eligibility["detail"]["v1_models_error"] == "URLError"
    assert quality["listed_unserved"] == []


def test_run_is_never_green_while_no_free_route_is_eligible(
    live: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = {"summary": {"eligible": 0}, "verdicts": [_verdict("p/a", eligible=False)]}
    # Even with choose implemented, 0 eligible FREE routes is red.
    monkeypatch.setattr(acceptance, "run_cli", _fake_cli(payload, choose_exit=0))
    result = acceptance.run_acceptance(gateway="http://gw")
    eligibility = next(c for c in result["checks"] if c["name"] == "eligibility")
    assert result["status"] == "red"
    assert result["eligible_free"] == 0
    assert eligibility["passed"] is False
    assert eligibility["reason"].startswith("0 FREE tool-capable routes eligible")
    # The independent check still runs and shows what the empty list misses.
    assert eligibility["detail"]["independent_check"]["recall_estimate"] == 0.0
    assert Path(result["path"]).parent == live / "acceptance"
    assert json.loads(Path(result["path"]).read_text())["status"] == "red"


def test_is_green_requires_an_eligible_free_route_even_when_checks_pass() -> None:
    checks = [Check("eligibility", [], True, "", detail={"eligible_free": 0})]
    assert acceptance.is_green(checks) is False
    checks[0].detail["eligible_free"] = 3
    assert acceptance.is_green(checks) is True


def test_choose_without_role_support_is_a_failure_not_a_skip(
    live: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = {"verdicts": [_verdict("p/a", eligible=True), _verdict("p/b", eligible=True)]}
    monkeypatch.setattr(acceptance, "run_cli", _fake_cli(payload))
    result = acceptance.run_acceptance(gateway="http://gw")
    checks = {c["name"]: c for c in result["checks"]}
    assert checks["eligibility"]["passed"] is True, checks["eligibility"]["reason"]
    assert checks["choose"]["passed"] is False
    assert checks["choose"]["reason"].startswith("not implemented")
    assert result["status"] == "red"
    assert result["failed"] == ["choose"]
    assert all(c["stdout_sha256"].startswith("sha256:") for c in result["checks"][:4])


def test_listed_route_without_agentic_proof_fails_eligibility(
    live: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = {"verdicts": [_verdict("p/a", eligible=True, proven=False)]}
    monkeypatch.setattr(acceptance, "run_cli", _fake_cli(payload, choose_exit=0))
    result = acceptance.run_acceptance(gateway="http://gw")
    eligibility = next(c for c in result["checks"] if c["name"] == "eligibility")
    assert eligibility["passed"] is False
    assert "without agentic proof" in eligibility["reason"]


def test_doctor_judge_ignores_only_its_own_acceptance_issue() -> None:
    own = {"issues": ["Live acceptance is red (x.json): choose"]}
    assert acceptance.judge_doctor(1, json.dumps(own), "")[0] is True
    other = {"issues": ["verdict-prove-at-rest.timer is not installed"]}
    assert acceptance.judge_doctor(1, json.dumps(other), "")[0] is False


def test_report_only_doctor_issue_is_not_echoed_as_repairable_acceptance_reason() -> None:
    issue = "Installed main index.lock; held by 'repair: cp x y;'"
    payload = {
        "issues": [issue],
        "sections": [{"label": "Installed main index.lock", "state": "failed", "detail": issue}],
    }

    passed, reason, detail = acceptance.judge_doctor(1, json.dumps(payload), "")

    assert passed is False
    assert "repair: cp x y" not in reason
    assert detail.get("report_only_only") is True


def test_report_only_and_actionable_doctor_issues_preserve_only_the_actionable_excerpt() -> None:
    lock = "Installed main index.lock held by 'repair: cp x y;'"
    config = "Configuration needs review"
    payload = {
        "issues": [lock, config],
        "sections": [
            {"label": "Installed main index.lock", "state": "failed", "detail": lock},
            {"label": "Configuration", "state": "failed", "detail": config},
        ],
    }

    passed, reason, detail = acceptance.judge_doctor(1, json.dumps(payload), "")

    assert passed is False
    assert "Configuration needs review" in reason
    assert "repair: cp x y" not in reason
    assert detail["report_only_only"] is False


def test_judge_doctor_fails_closed_on_error_or_malformed_report() -> None:
    # Crashed doctor with error payload: regression from release review
    passed, reason, detail = acceptance.judge_doctor(1, '{"error":"doctor crashed"}', "")
    assert passed is False
    assert "doctor error (exit 1)" in reason
    assert detail.get("error") == "doctor crashed"

    # Missing issues list (malformed schema)
    passed, reason, _ = acceptance.judge_doctor(1, "{}", "")
    assert passed is False
    assert "malformed" in reason

    passed, reason, _ = acceptance.judge_doctor(0, '{"status": "ok"}', "")
    assert passed is False
    assert "malformed" in reason

    passed, reason, _ = acceptance.judge_doctor(0, '{"issues": "not-a-list"}', "")
    assert passed is False
    assert "malformed" in reason

    # Nonzero exit with empty issues list cannot pass implicitly
    passed, reason, _ = acceptance.judge_doctor(1, '{"issues": []}', "unexpected crash")
    assert passed is False
    assert "without reporting issues" in reason

    # Non-JSON / crash
    passed, reason, _ = acceptance.judge_doctor(1, "Internal Server Error", "")
    assert passed is False
    assert "printed no JSON" in reason

    # R3 regression: timeout 124 or signal 137 with own-only warning must still FAIL
    own_report = json.dumps(
        {"status": "failed", "issues": [acceptance.ISSUE_PREFIX + " (x.json): red"]}
    )
    passed, reason, detail = acceptance.judge_doctor(124, own_report, "timed out after 600s")
    assert passed is False
    assert "exit 124" in reason

    passed, reason, detail = acceptance.judge_doctor(137, own_report, "killed")
    assert passed is False
    assert "exit 137" in reason

    # Error payload detail must be redacted
    secret_err = "fatal: token sk-ant-live1234567890abcdef failed"
    passed, reason, detail = acceptance.judge_doctor(1, json.dumps({"error": secret_err}), "")
    assert passed is False
    assert "sk-ant-live1234567890abcdef" not in detail.get("error", "")


# -- alert state ----------------------------------------------------------------


def _record(directory: Path, status: str, n: int, **kw: Any) -> dict[str, Any]:
    result = {
        "status": status,
        "path": str(directory / f"2026101{n}T000000Z.json"),
        "finished_at": NOW.isoformat(),
        "failed": [] if status == "green" else ["choose"],
        "checks": [],
    }
    return acceptance_state.update_alert_state(directory, result, **kw)


def test_one_email_per_regression_streak_and_one_on_recovery(tmp_path: Path) -> None:
    kw = {"notify": "dry-run", "email": "ops@example.invalid"}
    # Red from the start is a known state: no email.
    assert _record(tmp_path, "red", 1, **kw)["event"] is None
    assert _record(tmp_path, "red", 2, **kw)["event"] is None
    assert _record(tmp_path, "green", 3, **kw)["event"] is None
    assert _record(tmp_path, "red", 4, **kw)["event"] is None
    second = _record(tmp_path, "red", 5, **kw)
    assert second["event"] == "regression"
    assert json.loads(Path(second["dry_run_file"]).read_text())["recipient_email"] == kw["email"]
    assert _record(tmp_path, "red", 6, **kw)["event"] is None
    assert _record(tmp_path, "green", 7, **kw)["event"] == "recovery"
    state = json.loads((tmp_path / "state.json").read_text())
    assert [entry["event"] for entry in state["sent"]] == ["regression", "recovery"]


def test_send_mode_records_the_message_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[Path] = []

    def fake_send(path: Path) -> dict[str, Any]:
        sent.append(path)
        return {"message_id": "m1", "thread_id": "t1"}

    monkeypatch.setattr(acceptance_state, "send_email", fake_send)
    kw = {"notify": "send", "email": "ops@example.invalid"}
    for n, status in enumerate(["green", "red", "red", "red"], start=1):
        _record(tmp_path, status, n, **kw)
    assert len(sent) == 1
    assert json.loads((tmp_path / "state.json").read_text())["sent"][0]["message_id"] == "m1"


def test_prune_keeps_the_newest_results(tmp_path: Path) -> None:
    for n in range(5):
        (tmp_path / f"2026101{n}T000000Z.json").write_text("{}")
    acceptance_state.prune(tmp_path, 2)
    assert [p.name for p in acceptance_state.result_files(tmp_path)] == [
        "20261013T000000Z.json",
        "20261014T000000Z.json",
    ]


# -- doctor view ----------------------------------------------------------------


def _write_result(home: Path, status: str, finished: datetime) -> None:
    directory = home / "acceptance"
    directory.mkdir(parents=True, exist_ok=True)
    checks = [{"name": "choose", "passed": status == "green", "reason": "not implemented"}]
    body = {"status": status, "finished_at": finished.isoformat(), "checks": checks}
    (directory / "20261013T110000Z.json").write_text(json.dumps(body))


def test_doctor_warns_without_result_and_fails_on_red_or_stale(tmp_path: Path) -> None:
    row, issues, warnings = acceptance_state.doctor_check(home=tmp_path, now=NOW)
    assert row["state"] == "none" and not issues and warnings
    _write_result(tmp_path, "green", NOW - timedelta(minutes=30))
    assert acceptance_state.doctor_check(home=tmp_path, now=NOW)[1] == []
    _write_result(tmp_path, "red", NOW - timedelta(minutes=30))
    issues = acceptance_state.doctor_check(home=tmp_path, now=NOW)[1]
    assert issues and "choose (not implemented)" in issues[0]
    _write_result(tmp_path, "green", NOW - timedelta(hours=3))
    issues = acceptance_state.doctor_check(home=tmp_path, now=NOW)[1]
    assert len(issues) == 1 and "stale" in issues[0]


def test_report_only_red_acceptance_result_keeps_identity_in_doctor_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io

    from rich.console import Console

    from verdict.doctor_diagnostics import DoctorDiagnostics, _doctor_acceptance
    from verdict.terminal_ui import TerminalUI

    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    directory = tmp_path / "acceptance"
    directory.mkdir()
    result = {
        "status": "red",
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "checks": [
            {
                "name": "doctor",
                "passed": False,
                "reason": "doctor reports only report-only findings",
                "detail": {"report_only_only": True},
            }
        ],
    }
    (directory / "20261213T000000Z.json").write_text(json.dumps(result))

    diag = DoctorDiagnostics()
    _doctor_acceptance(diag)

    assert len(diag.issues) == 1
    assert "report-only" in diag.issues[0]
    assert diag.report_only_issues == diag.issues
    from verdict import cli

    status = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=status, width=200))
    with pytest.raises(SystemExit) as exc:
        cli.cmd_acceptance_status()
    assert exc.value.code == 1
    output = io.StringIO()
    ui = TerminalUI(Console(file=output, width=200))
    ui._report_only_issues.update(diag.report_only_issues)
    ui.doctor_finding(*diag.sections[-1])
    ui.doctor_summary(diag.issues, [])
    assert "Repair:" not in status.getvalue() + output.getvalue()


def test_other_acceptance_failure_prevents_report_only_only_classification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.doctor_diagnostics import DoctorDiagnostics, _doctor_acceptance

    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    directory = tmp_path / "acceptance"
    directory.mkdir()
    result = {
        "status": "red",
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "checks": [
            {
                "name": "doctor",
                "passed": False,
                "reason": "doctor reports only report-only findings",
                "detail": {"report_only_only": True},
            },
            {"name": "choose", "passed": False, "reason": "choose failed", "detail": {}},
        ],
    }
    (directory / "20261213T000000Z.json").write_text(json.dumps(result))

    diag = DoctorDiagnostics()
    _doctor_acceptance(diag)

    assert diag.acceptance["report_only_only"] is False
    assert diag.report_only_issues == []
    assert "choose failed" in diag.issues[0]


def test_doctor_section_shows_the_newest_result_and_fails_on_red(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.doctor_diagnostics import DoctorDiagnostics, _doctor_acceptance
    from verdict.doctor_presentation import repair_command

    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    _write_result(tmp_path, "red", datetime.now(timezone.utc) - timedelta(minutes=5))
    diag = DoctorDiagnostics()
    _doctor_acceptance(diag)
    assert diag.acceptance["state"] == "red"
    assert diag.issues and diag.issues[0].startswith(acceptance_state.ISSUE_PREFIX)
    label, state, detail = diag.sections[-1]
    assert (label, state) == ("Live acceptance", "failed")
    assert detail.startswith("red: ") and "min old" in detail
    assert repair_command(diag.issues[0]) == "verdict acceptance status"


def test_serve_check_gives_authenticated_serve_a_receipts_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    seen: dict[str, Any] = {}

    class _Exited:
        returncode = 3

        def __init__(self, argv: list[str], **kw: Any) -> None:
            seen.update(kw["env"])
            kw["stderr"].write("boom")

        def poll(self) -> int:
            return 3

        def terminate(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            return 3

    monkeypatch.setattr(acceptance.subprocess, "Popen", _Exited)
    check = acceptance.serve_check("http://gw", startup_seconds=1)
    assert check.passed is False and check.reason == "serve exited 3"
    assert check.detail["stderr_tail"] == "boom"
    assert seen["VERDICT_RECEIPTS_DB"] == str(tmp_path / "acceptance" / "serve-receipts.db")
    assert seen["LLMGATE_AUTH_TOKEN"]


def test_serve_check_clears_stale_receipts_db_before_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    acc_dir = tmp_path / "acceptance"
    acc_dir.mkdir()
    db = acc_dir / "serve-receipts.db"
    sidecars = [db, Path(f"{db}-wal"), Path(f"{db}-shm")]
    for path in sidecars:
        path.write_bytes(b"stale")
    seen: dict[str, Any] = {}
    existed_at_launch: list[bool] = []

    class _Exited:
        returncode = 3

        def __init__(self, argv: list[str], **kw: Any) -> None:
            seen.update(kw["env"])
            existed_at_launch.extend(path.exists() for path in sidecars)
            kw["stderr"].write("boom")

        def poll(self) -> int:
            return 3

        def terminate(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            return 3

    monkeypatch.setattr(acceptance.subprocess, "Popen", _Exited)
    check = acceptance.serve_check("http://gw", startup_seconds=1)
    assert check.passed is False
    assert seen["VERDICT_RECEIPTS_DB"] == str(db)
    assert existed_at_launch == [False, False, False]


def test_acceptance_cli_does_not_infer_a_repair_from_report_only_doctor_evidence(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from verdict import cli

    monkeypatch.setattr(
        acceptance,
        "run_acceptance",
        lambda **_kwargs: {
            "status": "red",
            "path": "result.json",
            "checks": [
                {
                    "name": "doctor",
                    "passed": False,
                    "reason": "doctor reports only report-only findings",
                    "detail": {"report_only_only": True},
                }
            ],
        },
    )

    with pytest.raises(SystemExit) as exc:
        cli.cmd_acceptance_run()

    assert exc.value.code == acceptance.RED_EXIT
    output = capsys.readouterr().out
    assert "Repair:" not in output
    assert "verdict setup --recommended" not in output


def test_a_second_concurrent_run_exits_2_without_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import fcntl

    from verdict.cli import cmd_acceptance_run

    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    directory = tmp_path / "acceptance"
    directory.mkdir()
    with open(directory / ".lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with pytest.raises(SystemExit) as exc:
            cmd_acceptance_run()
    assert exc.value.code == 2
    assert "another acceptance run is active" in capsys.readouterr().err
    assert acceptance_state.result_files(directory) == []


def test_a_crashing_check_is_a_recorded_failure_not_a_lost_result(
    live: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = {"verdicts": [_verdict("p/a", eligible=True)]}
    monkeypatch.setattr(acceptance, "run_cli", _fake_cli(payload, choose_exit=0))

    def boom(gateway: str) -> Check:
        raise ConnectionResetError("serve went away")

    monkeypatch.setattr(acceptance, "serve_check", boom)
    result = acceptance.run_acceptance(gateway="http://gw")
    serve = next(c for c in result["checks"] if c["name"] == "serve")
    assert serve["passed"] is False and "ConnectionResetError" in serve["reason"]
    assert result["status"] == "red"
    assert Path(result["path"]).is_file()


def test_recall_estimate_drops_account_blocked_share_of_the_population() -> None:
    # 1 pass, 1 fail, 2 account-blocked among 4 unlisted samples; population 4.
    listed = [_verdict("p/a", eligible=True)]
    unlisted = ["q/1", "q/2", "q/3", "q/4"]
    synced = {"p": [{"id": "a"}], "q": [{"id": u.split("/")[1]} for u in unlisted]}
    verdicts = [*listed, *(_verdict(u, eligible=False) for u in unlisted)]
    post = _good_tool_gateway(blocked=frozenset({"q/3", "q/4"}), bad=frozenset({"q/2"}))
    quality = acceptance_toolcheck.measure(
        listed, verdicts, synced=synced, cooling=set(), post=post, seed="s"
    )
    # Unblocked population 2, pass rate 1/2 -> 1 route missed; 1 found -> recall 0.5.
    assert quality["estimated_missed"] == pytest.approx(1.0)
    assert quality["recall_estimate"] == pytest.approx(0.5)


def test_recall_is_unmeasured_when_every_unlisted_sample_is_account_blocked() -> None:
    listed = [_verdict("p/a", eligible=True)]
    synced = {"p": [{"id": "a"}], "q": [{"id": "1"}, {"id": "2"}]}
    verdicts = [*listed, _verdict("q/1", eligible=False), _verdict("q/2", eligible=False)]
    post = _good_tool_gateway(blocked=frozenset({"q/1", "q/2"}))
    quality = acceptance_toolcheck.measure(
        listed, verdicts, synced=synced, cooling=set(), post=post, seed="s"
    )
    assert quality["precision"] == 1.0
    assert quality["recall_estimate"] is None


# -- the hourly systemd unit --------------------------------------------------


def test_acceptance_unit_runs_from_the_installed_checkout_hourly(tmp_path: Path) -> None:
    from verdict import acceptance_service

    calls: list[list[str]] = []
    report = acceptance_service.manage_service(unit_dir=tmp_path, dry_run=True, run=calls.append)
    service = report["files"][acceptance_service.SERVICE]
    timer = report["files"][acceptance_service.TIMER]
    root = Path(acceptance_service.__file__).resolve().parent.parent
    assert f"WorkingDirectory={root}\n" in service
    assert "-m verdict acceptance run --notify dry-run\n" in service
    assert f"SuccessExitStatus={acceptance.RED_EXIT}\n" in service
    assert "OnCalendar=hourly\n" in timer and "Persistent=true\n" in timer
    # Dry-run never writes or calls systemctl.
    assert calls == [] and list(tmp_path.iterdir()) == []


def test_acceptance_unit_install_writes_enables_and_uninstall_removes(tmp_path: Path) -> None:
    from verdict import acceptance_service

    calls: list[list[str]] = []
    acceptance_service.manage_service(unit_dir=tmp_path, run=calls.append)
    assert (tmp_path / acceptance_service.SERVICE).is_file()
    assert ["systemctl", "--user", "enable", "--now", acceptance_service.TIMER] in calls
    # A long oneshot is started without blocking the install.
    assert ["systemctl", "--user", "start", "--no-block", acceptance_service.SERVICE] in calls
    calls.clear()
    acceptance_service.manage_service(unit_dir=tmp_path, uninstall=True, run=calls.append)
    assert not (tmp_path / acceptance_service.SERVICE).exists()
    assert calls[0][:4] == ["systemctl", "--user", "disable", "--now"]


def test_install_service_cli_dry_run_renders_the_units(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import sys

    from verdict import cli

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("VERDICT_SKIP_SETUP", "1")
    monkeypatch.setattr(sys, "argv", ["verdict", "acceptance", "install-service", "--dry-run"])
    cli.main()
    report = json.loads(capsys.readouterr().out)
    assert report["dry_run"] is True
    assert "verdict-acceptance.service" in report["files"]
    assert not (tmp_path / "systemd").exists()


def test_judge_route_accepts_bare_terse_output() -> None:
    passed, reason, detail = acceptance.judge_route(0, "mistral/codestral-latest\n", "")
    assert passed is True
    assert reason == "routed to mistral/codestral-latest"
    assert detail == {"model": "mistral/codestral-latest", "reason": None}

    passed, reason, detail = acceptance.judge_route(0, "nvidia/google/gemma-4-31b-it\n", "")
    assert passed is True
    assert detail["model"] == "nvidia/google/gemma-4-31b-it"


def test_judge_route_accepts_json_payload() -> None:
    passed, reason, detail = acceptance.judge_route(0, json.dumps({"model": "p/a"}), "")
    assert passed is True
    assert reason == "routed to p/a"
    assert detail == {"model": "p/a", "reason": None}

    passed, reason, detail = acceptance.judge_route(
        0, json.dumps({"model": "mistral/codestral-latest", "reason": "fastest"}), ""
    )
    assert passed is True
    assert detail == {"model": "mistral/codestral-latest", "reason": "fastest"}


def test_judge_route_refuses_blank_output() -> None:
    passed, reason, detail = acceptance.judge_route(0, "", "")
    assert passed is False
    assert "no route" in reason
    assert detail["model"] is None

    passed, reason, detail = acceptance.judge_route(0, "   \n\n  ", "")
    assert passed is False
    assert "no route" in reason


def test_judge_route_refuses_no_eligible_target_and_nulls() -> None:
    passed, reason, detail = acceptance.judge_route(0, "no_eligible_target\n", "")
    assert passed is False
    assert "no route" in reason

    passed, reason, detail = acceptance.judge_route(
        0, json.dumps({"model": "no_eligible_target", "reason": "all cooling"}), ""
    )
    assert passed is False
    assert "no route" in reason
    assert detail["reason"] == "all cooling"

    passed, reason, detail = acceptance.judge_route(0, "None\n", "")
    assert passed is False

    passed, reason, detail = acceptance.judge_route(0, json.dumps({"model": None}), "")
    assert passed is False


def test_judge_route_accepts_cloudflare_namespace_only_in_provider_path() -> None:
    model = "cloudflare-ai/@cf/google/gemma-4-26b-a4b-it"
    for output in (model, json.dumps({"model": model})):
        assert acceptance.judge_route(0, output, "")[0]
    for invalid in ("someone@example.com", "other/@cf/google/model", "cloudflare-ai/@cf/"):
        assert not acceptance.judge_route(0, invalid, "")[0]


def test_judge_route_refuses_nonzero_exit() -> None:
    passed, reason, detail = acceptance.judge_route(
        1, json.dumps({"model": "no_eligible_target", "reason": "OmniRoute rejected API key"}), ""
    )
    assert passed is False
    assert "exit 1" in reason
    assert detail["reason"] == "OmniRoute rejected API key"

    passed, reason, detail = acceptance.judge_route(1, "mistral/codestral-latest", "error")
    assert passed is False
    assert "exit 1" in reason


def test_judge_route_refuses_malformed_json() -> None:
    passed, reason, detail = acceptance.judge_route(0, '{"model": ', "")
    assert passed is False
    assert "no route" in reason
    assert detail["reason"] == "malformed JSON"

    passed, reason, detail = acceptance.judge_route(0, "{malformed json", "")
    assert passed is False
    assert "no route" in reason
    assert detail["reason"] == "malformed JSON"


def test_judge_route_refuses_logs_and_random_prose() -> None:
    passed, reason, detail = acceptance.judge_route(
        0, "I think the best route is gpt-4 for this task.", ""
    )
    assert passed is False
    assert "no route" in reason
    assert detail["reason"] == "invalid route name"

    passed, reason, detail = acceptance.judge_route(0, "[INFO] starting routing engine...", "")
    assert passed is False
    assert detail["reason"] == "invalid route name"

    passed, reason, detail = acceptance.judge_route(0, "warning: fallback route triggered", "")
    assert passed is False
    assert detail["reason"] == "invalid route name"

    passed, reason, detail = acceptance.judge_route(0, "error: gateway connection refused", "")
    assert passed is False
    assert detail["reason"] == "invalid route name"


# -- recall is a reported trend (BOD-342 2026-10-20) ----------------------------


def test_wilson_interval_matches_the_textbook_values() -> None:
    low, high = acceptance_toolcheck.wilson_interval(1, 12)
    assert low == pytest.approx(0.0149, abs=0.001)
    assert high == pytest.approx(0.3539, abs=0.001)


def test_unlisted_population_drops_non_chat_and_inactive_provider_routes() -> None:
    listed = [_verdict("p/a", eligible=True)]
    unlisted = [
        "af/wan2.7-image-pro",
        "api-airforce/text-to-dialogue",
        "off/chat-model",
        "q/coder",
        "agy/gemini-3.1-flash-image",
        "antigravity/gemini-3.1-flash-image",
        "nv/nv-embedqa-e5-v5",
    ]
    synced = {
        "p": [{"id": "a"}],
        **{u.split("/")[0]: [{"id": u.split("/", 1)[1]}] for u in unlisted},
    }
    text = {"output_modalities": ["text"], "capabilities": {"tool_calling": True}}
    catalog = {
        "data": [
            {"id": "af/wan2.7-image-pro", "type": "image", "output_modalities": ["image"]},
            {"id": "api-airforce/text-to-dialogue", "output_modalities": ["audio"]},
            {"id": "q/coder", **text},
            {"id": "agy/gemini-3.1-flash-image", "input_modalities": ["text", "image"], **text},
            {"id": "antigravity/gemini-3.1-flash-image", "type": "image"},
        ]
    }
    verdicts = [*listed, *(_verdict(u, eligible=False) for u in unlisted)]
    connections = [
        {"provider": "off", "isActive": False, "testStatus": "active"},
        {"provider": "q", "isActive": True, "testStatus": "active"},
        {"provider": "af", "isActive": True, "testStatus": "active"},
    ]
    inactive = acceptance_toolcheck.inactive_providers(connections)
    assert inactive == {"off"}
    quality = acceptance_toolcheck.measure(
        listed,
        verdicts,
        synced=synced,
        catalog=catalog,
        cooling=set(),
        inactive=inactive,
        post=_good_tool_gateway(),
        seed="s",
    )
    assert quality["population_before"] == 7
    assert quality["population_after"] == quality["unlisted_population"] == 2
    sampled = sorted(c["route"] for c in quality["checks"] if not c["listed"])
    assert sampled == ["agy/gemini-3.1-flash-image", "q/coder"]
    assert quality["population_excluded"] == {
        "inactive_provider": 1,
        "catalog_non_chat": 3,
        "id_non_chat": 1,
    }
    assert quality["unlisted_measured"] == 2 and quality["unlisted_passes"] == 2


def _eligibility_with_quality(
    live: Path, monkeypatch: pytest.MonkeyPatch, *, precision: float, recall: float
) -> dict[str, Any]:
    quality = {
        "precision": precision,
        "recall_estimate": recall,
        "precision_min": 0.95,
        "recall_min": 0.90,
        "unlisted_measured": 12,
        "unlisted_passes": 1,
        "unlisted_wilson": [0.0149, 0.3539],
        "population_before": 137,
        "population_after": 60,
        "population_excluded": {"catalog_non_chat": 70, "id_non_chat": 2, "inactive_provider": 5},
    }
    monkeypatch.setattr(acceptance_toolcheck, "measure", lambda *a, **k: dict(quality))
    monkeypatch.setattr(
        acceptance, "run_cli", _fake_cli({"verdicts": [_verdict("p/a", eligible=True)]})
    )
    result = acceptance.run_acceptance(gateway="http://gw")
    return next(c for c in result["checks"] if c["name"] == "eligibility")


def test_low_recall_is_reported_but_does_not_fail_eligibility(
    live: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    check = _eligibility_with_quality(live, monkeypatch, precision=1.0, recall=0.04)
    assert check["passed"] is True
    trend = check["detail"]["recall_trend"]
    assert trend == {
        "estimate": 0.04,
        "n": 12,
        "passes": 1,
        "wilson_low": 0.0149,
        "wilson_high": 0.3539,
        "population_before": 137,
        "population_after": 60,
        "excluded": {"catalog_non_chat": 70, "id_non_chat": 2, "inactive_provider": 5},
    }
    assert "recall 4%" in check["reason"]


def test_low_precision_still_fails_eligibility(live: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    check = _eligibility_with_quality(live, monkeypatch, precision=0.5, recall=0.95)
    assert check["passed"] is False
    assert "precision 50% < 95%" in check["reason"]
    assert "recall_trend" in check["detail"]


def test_serve_check_accepts_reasoning_content_when_content_is_null():
    from verdict.acceptance import _json

    raw_response = json.dumps(
        {
            "id": "chatcmpl-test",
            "object": "chat.completion",
            "model": "nvidia/nemotron-3.5-super-vl",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "reasoning_content": "The user wants OK so I respond OK.",
                    },
                    "finish_reason": "length",
                }
            ],
        }
    )
    reply = _json(raw_response)
    assert reply is not None
    msg = reply["choices"][0].get("message") or {}
    content = msg.get("content") or msg.get("reasoning_content") or msg.get("reasoning")
    assert content == "The user wants OK so I respond OK."


# -- transient gateway retry (BOD-345) ----------------------------------------


def test_cli_check_retries_once_on_transient_gateway_failure() -> None:
    """A CLI check that fails with a gateway timeout recovers on retry."""
    calls: list[int] = []

    def fake_cli(args: Sequence[str], timeout: float, env: Any = None) -> tuple[int, str, str]:
        calls.append(1)
        if len(calls) == 1:
            return (
                1,
                json.dumps(
                    {
                        "error": "gateway /v1/models failed (connection error); "
                        "check --gateway and gateway credentials"
                    }
                ),
                "",
            )
        return 0, json.dumps({"model": "p/a"}), ""

    check = acceptance._cli_check(
        "route",
        ["route", "--terse", "hello"],
        300,
        acceptance.judge_route,
        "http://gw",
        _run_cli=fake_cli,
    )
    assert check.passed is True
    assert "retry" in check.reason.lower()
    assert "attempts" in check.detail
    assert len(check.detail["attempts"]) == 2
    assert check.detail["attempts"][0]["attempt"] == 1
    assert check.detail["attempts"][1]["attempt"] == 2


def test_cli_check_does_not_retry_non_transient_failure() -> None:
    """A genuine 'no eligible target' is not retried."""
    calls: list[int] = []

    def fake_cli(args: Sequence[str], timeout: float, env: Any = None) -> tuple[int, str, str]:
        calls.append(1)
        return 1, json.dumps({"model": None, "reason": "no_eligible_route"}), ""

    check = acceptance._cli_check(
        "route",
        ["route", "--terse", "hello"],
        300,
        acceptance.judge_route,
        "http://gw",
        _run_cli=fake_cli,
    )
    assert check.passed is False
    assert len(calls) == 1  # no retry
    assert "attempts" not in check.detail


def test_cli_check_retry_both_fail_records_second_attempt() -> None:
    """When both attempts fail, the check records both and stays failed."""

    def fake_cli(args: Sequence[str], timeout: float, env: Any = None) -> tuple[int, str, str]:
        return (
            1,
            json.dumps(
                {
                    "model": None,
                    "reason": "gateway_discovery_failed",
                    "reasons": ["gateway /v1/models failed (connection error)"],
                }
            ),
            "",
        )

    check = acceptance._cli_check(
        "route",
        ["route", "--terse", "hello"],
        300,
        acceptance.judge_route,
        "http://gw",
        _run_cli=fake_cli,
    )
    assert check.passed is False
    assert "attempts" in check.detail
    assert len(check.detail["attempts"]) == 2


def test_eligibility_check_retries_on_transient_gateway_failure(live: Path) -> None:
    """The eligibility check retries its CLI call once when the gateway stalls."""
    calls: list[list[str]] = []

    def fake_cli(args: Sequence[str], timeout: float, env: Any = None) -> tuple[int, str, str]:
        calls.append(list(args))
        if len(calls) == 1:
            return (1, json.dumps({"error": "gateway /v1/models failed (connection error)"}), "")
        return 0, json.dumps({"verdicts": [_verdict("p/a", eligible=True)]}), ""

    check = acceptance.eligibility_check("http://gw", None, seed="s", _run_cli=fake_cli)
    # The retry re-runs the same eligibility command exactly once.
    assert len(calls) == 2
    assert calls[0][0] == calls[1][0] == "eligibility"
    assert check.passed is True
    # The retry is recorded in detail["attempts"]; the final reason is the
    # measurement outcome, which replaces the interim "retried" note.
    assert "attempts" in check.detail
    assert len(check.detail["attempts"]) == 2
    assert check.detail["attempts"][0]["attempt"] == 1
    assert check.detail["attempts"][1]["attempt"] == 2
    # The retried payload still feeds the independent measurement path.
    assert check.detail["eligible_free"] == 1


def test_judge_choose_skips_outcome_history_lines() -> None:
    """judge_choose extracts failure reason from stdout JSON first, then last non-'outcome history:' stderr line."""
    # Case 1: stdout JSON present with error
    ok, reason, _detail = acceptance.judge_choose(
        1, '{"error": "failed"}', "some error\noutcome history: line1\noutcome history: line2"
    )
    assert ok is False
    assert "failed" in reason

    # Case 2: stdout JSON absent, stderr has outcome history lines
    ok, reason, _detail = acceptance.judge_choose(
        1, "", "real error\noutcome history: line1\noutcome history: line2"
    )
    assert ok is False
    assert "real error" in reason

    # Case 3: stdout JSON absent, stderr only has outcome history lines
    ok, reason, _detail = acceptance.judge_choose(
        1, "", "outcome history: line1\noutcome history: line2"
    )
    assert ok is False
    # Falls back to last line
    assert "outcome history: line2" in reason

    # Case 4: stdout JSON absent, stderr empty
    ok, reason, _detail = acceptance.judge_choose(1, "", "")
    assert ok is False
    assert "not implemented: exit 1" in reason

    # Case 5: nonzero exit code with stdout selected - MUST fail (exit != 0 always fails)
    ok, reason, _detail = acceptance.judge_choose(1, '{"selected": "cc/claude-sonnet-5"}', "")
    assert ok is False, "nonzero exit must always fail even with selected in stdout"
    assert "no route selected" in reason or "not implemented" in reason


# -- optional Prime harness check ----------------------------------------------


def _prime_cli(code: int, payload: dict[str, Any]) -> Any:
    def run() -> Check:
        return acceptance._cli_check(
            "harness-prime",
            ["harness", "prime", "status", "--json"],
            60,
            acceptance.judge_prime,
            "http://gw",
            _run_cli=lambda args, timeout, env=None: (code, json.dumps(payload), ""),
        )

    return run


def _eligible() -> Check:
    return Check("eligibility", [], True, "ok", detail={"eligible_free": 1})


def test_prime_absent_is_skipped_never_passed_and_keeps_acceptance_green() -> None:
    """Fails if a host without the prime-agent binary turns live acceptance red,
    or if the skipped optional check is reported as passed."""
    calls: list[str] = []
    absent = acceptance.prime_absent_reason(which=lambda name: calls.append(name) or None)
    assert absent == "Prime Agent not installed (optional harness)" and calls
    check = acceptance.optional_prime_check(_prime_cli(1, {}), absent=lambda: absent)
    assert check.skipped is True and check.passed is False
    assert check.reason == "Prime Agent not installed (optional harness)"
    assert acceptance.is_green([_eligible(), check]) is True


def test_prime_installed_but_not_enabled_is_skipped() -> None:
    absent = acceptance.prime_absent_reason(
        which=lambda name: "/usr/bin/prime-agent", enabled=lambda: False
    )
    assert absent == acceptance.PRIME_NOT_ENABLED
    assert absent == "Prime Agent installed but not enabled (optional harness)"
    check = acceptance.optional_prime_check(_prime_cli(0, {}), absent=lambda: absent)
    assert check.skipped is True and check.passed is False and check.reason == absent


def test_not_installed_and_not_enabled_reasons_differ() -> None:
    """Fails if the two skip causes are merged into one (false "not installed")."""
    assert acceptance.PRIME_NOT_INSTALLED != acceptance.PRIME_NOT_ENABLED
    assert "not installed" not in acceptance.PRIME_NOT_ENABLED


def test_prime_installed_and_enabled_still_runs_and_can_fail() -> None:
    """Fails if the optional-harness skip hides a real Prime misconfiguration."""
    assert (
        acceptance.prime_absent_reason(
            which=lambda name: "/usr/bin/prime-agent", enabled=lambda: True
        )
        is None
    )
    failing = acceptance.optional_prime_check(
        _prime_cli(0, {"enabled": False}), absent=lambda: None
    )
    assert failing.skipped is False and failing.passed is False
    assert failing.reason == "Prime is not pointed at verdict serve"
    assert acceptance.is_green([_eligible(), failing]) is False
    passing = acceptance.optional_prime_check(_prime_cli(0, {"enabled": True}), absent=lambda: None)
    assert passing.passed is True and passing.skipped is False


def test_red_doctor_issue_never_names_a_skipped_optional_check(tmp_path: Path) -> None:
    """Fails if the doctor issue blames the skipped Prime check for a red run."""
    directory = tmp_path / "acceptance"
    directory.mkdir(parents=True)
    checks = [
        {"name": "harness-prime", "passed": False, "skipped": True, "reason": "absent"},
        {"name": "route", "passed": False, "reason": "no route"},
    ]
    body = {"status": "red", "finished_at": (NOW - timedelta(minutes=5)).isoformat()}
    (directory / "20261013T115500Z.json").write_text(json.dumps({**body, "checks": checks}))
    issues = acceptance_state.doctor_check(home=tmp_path, now=NOW)[1]
    assert issues and "route (no route)" in issues[0] and "harness-prime" not in issues[0]


def _raise_decode() -> bool:
    raise json.JSONDecodeError("truncated", "{", 1)


def test_unreadable_prime_status_runs_the_check_never_skips_or_crashes() -> None:
    """Fails if a damaged Prime config crashes acceptance or is treated as absent."""
    assert (
        acceptance.prime_absent_reason(
            which=lambda name: "/usr/bin/prime-agent", enabled=_raise_decode
        )
        is None
    )
    real = acceptance.optional_prime_check(_prime_cli(1, {}), absent=lambda: None)
    assert real.skipped is False and real.passed is False
    assert real.reason == "harness prime status failed (exit 1)"


def test_prime_absent_reason_with_damaged_config_on_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default status() path: binary present, models.json truncated."""
    agent = tmp_path / "prime" / "agent"
    agent.mkdir(parents=True)
    (agent / "models.json").write_text('{"providers": {"omniroute": ')
    monkeypatch.setenv("PRIME_AGENT_CODING_AGENT_DIR", str(agent))
    assert acceptance.prime_absent_reason(which=lambda name: "/usr/bin/prime-agent") is None


# -- serve check reply budget -------------------------------------------------


def test_serve_check_sends_enough_reply_budget_for_reasoning_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The serve probe must allow enough output tokens for a one-word reply.

    With max_tokens=16 and an ~18.5k-token context pack, reasoning models
    consume all 16 tokens on internal reasoning, leaving nothing for content.
    The live default route also exhausted 256 tokens with no content (#1466).

    This test captures the body the check sends via the open_no_redirect seam.
    """
    import urllib.request as _url_request

    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))

    captured_bodies: list[dict[str, Any]] = []

    class _Running:
        """Fake Popen: process starts and stays alive until terminate()."""

        returncode: int | None = None

        def __init__(self, argv: list[str], **kw: Any) -> None:
            pass

        def poll(self) -> None:
            return None

        def terminate(self) -> None:
            self.returncode = 0

        def wait(self, timeout: float | None = None) -> int:
            return 0

    class _FakeResponse:
        """Minimal HTTPResponse stand-in; works as a context manager."""

        def __init__(self, status: int, body: bytes) -> None:
            self.status = status
            self._body = body
            # headers.get(key) is called to read x-verdict-model
            self.headers = type("H", (), {"get": lambda self, k: None})()

        def read(self) -> bytes:
            return self._body

        def __enter__(self) -> _FakeResponse:
            return self

        def __exit__(self, *_: Any) -> None:
            pass

    answer = json.dumps(
        {
            "id": "chatcmpl-test",
            "model": "antigravity/gemini-3.5-flash-lite",
            "choices": [
                {"message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}
            ],
        }
    ).encode()

    def fake_open(req: _url_request.Request, *, timeout: float) -> _FakeResponse:
        if "/health" in req.full_url:
            return _FakeResponse(200, b"{}")
        if "/chat/completions" in req.full_url:
            captured_bodies.append(json.loads(req.data))
            return _FakeResponse(200, answer)
        raise OSError(f"unexpected URL: {req.full_url}")

    monkeypatch.setattr(acceptance.subprocess, "Popen", _Running)
    monkeypatch.setattr("verdict.acceptance.open_no_redirect", fake_open)

    check = acceptance.serve_check("http://127.0.0.1:20128", startup_seconds=5)

    assert len(captured_bodies) == 1, "serve check must send exactly one completion request"
    assert captured_bodies[0]["max_tokens"] == 1024, (
        f"serve probe must allow 1024 tokens; got {captured_bodies[0].get('max_tokens')}"
    )
    assert check.passed is True
