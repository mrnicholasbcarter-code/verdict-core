"""Regression tests for ``verdict story run`` CLI, action wiring, and isolation."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from verdict.actions.registry import run_action
from verdict.commands.dispatch import dispatch
from verdict.repository_identity import resolve_repository
from verdict.story_lifecycle.ledger import StageLedger


def test_story_run_cli_returns_blocked_story_json(
    accepted_issue: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    from verdict.commands import parsers_story

    parser = argparse.ArgumentParser()
    parsers_story.register(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["story", "run", "42", "--json"])
    with pytest.raises(SystemExit) as exc:
        dispatch(parser, args)
    assert exc.value.code == 2
    data = json.loads(capsys.readouterr().out)
    assert data["state"] == "blocked"
    assert data["story_id"] == accepted_issue[1]


@pytest.mark.parametrize("bad_number", ["abc", True, False, None, 0, -1])
def test_story_run_action_refuses_non_int_number(bad_number: Any) -> None:
    res = run_action("story-run", {"number": bad_number})
    assert not res.ok
    assert res.exit_code == 3
    assert res.data["status"] == "refused"
    assert res.data["reason"] == "invalid_request"


def test_unresolved_origin_blocks_before_any_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("VERDICT_HOME", str(home))
    monkeypatch.chdir(tmp_path)
    result = run_action("story-run", {"number": 42})
    assert result.exit_code == 2
    assert result.data["reason"] == "repository_unresolved"
    assert not home.exists()


def test_cli_and_registry_import_without_jsonschema() -> None:
    script = """
import sys
sys.modules["jsonschema"] = None
import verdict.actions.registry as reg
assert reg.get_action("story-run") is not None
import verdict.story_lifecycle.controller
import verdict.story_lifecycle.machine as machine
from verdict.story_run import build_ports
assert len(machine.CLOSEOUT_STATE) >= 13
sys.argv = ["verdict", "-h"]
try:
    from verdict.cli import main
    main()
except SystemExit as exc:
    assert exc.code == 0
"""
    proc = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, proc.stderr


@pytest.fixture
def accepted_issue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    from test_build_issue_intake import FixtureRunner, fixture

    home = tmp_path / "home"
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("VERDICT_HOME", str(home))
    monkeypatch.chdir(repo)
    for args in (
        ["init", "-q"],
        ["remote", "add", "origin", "https://github.com/acme/widgets.git"],
        [
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "--allow-empty",
            "-qm",
            "base",
        ],
    ):
        subprocess.run(["git", *args], check=True)
    answers = [fixture(f"{name}_ok") for name in ("standing", "metadata", "text", "dependency")]
    monkeypatch.setattr("verdict.intake._run_command", FixtureRunner(*(answers * 12)))
    result = run_action("build-issue", {"number": 42})
    assert result.ok, result.data
    assert not (home / "repos").exists()
    assert not (home / "stories").exists()
    return home / "repos" / resolve_repository(repo).key, "story-42-" + result.data[
        "content_digest"
    ][:12]


def test_story_run_advances_and_resumes_without_repeating_stages(
    accepted_issue: tuple[Path, str],
) -> None:
    state, story = accepted_issue
    for _ in range(2):
        result = run_action("story-run", {"number": 42})
        assert result.exit_code == 2, result.data
        assert result.data.get("state") == "blocked", result.data
        assert result.data["story_id"] == story
        assert (state / "runs" / story).is_dir()
        entries = StageLedger(state / "lifecycle", story).fold()
        assert [e.fields["to"] for e in entries if e.kind == "transition"] == [
            "RESEARCH",
            "SPECIFY",
            "BLOCKED",
        ]
        assert (
            sum(e.kind == "intent" and e.fields["effect_kind"] == "run_start" for e in entries) == 1
        )


def test_story_run_rejects_changed_origin_between_port_setup_and_advance(
    accepted_issue: tuple[Path, str],
) -> None:
    from verdict.story_lifecycle.controller import advance
    from verdict.story_run import build_ports

    state, _ = accepted_issue
    ports = build_ports(42, home=state.parent.parent, root=Path.cwd())
    subprocess.run(
        ["git", "remote", "set-url", "origin", "https://github.com/acme/elsewhere.git"], check=True
    )
    with pytest.raises(ValueError, match="origin_changed"):
        advance(Path.cwd(), 42, ports=ports)
    assert not state.exists()


def test_story_run_reservation_is_not_recorded_as_started_execution(
    accepted_issue: tuple[Path, str],
) -> None:
    state, story = accepted_issue
    result = run_action("story-run", {"number": 42})
    assert result.exit_code == 2 and result.data["state"] == "blocked"
    entries = StageLedger(state / "lifecycle", story).fold()
    run_intents = {
        e.fields["effect_id"]
        for e in entries
        if e.kind == "intent" and e.fields.get("effect_kind") == "run_start"
    }
    # Stage dispatch outcomes carry dispatch_id; only effects have effect_id.
    outcomes = [
        e for e in entries if e.kind == "outcome" and e.fields.get("effect_id") in run_intents
    ]
    assert len(outcomes) == 1
    assert outcomes[0].fields["status"] == "reserved"
    assert not any(e.kind == "outcome" and e.fields.get("status") == "succeeded" for e in entries)
    run_record = json.loads((state / "runs" / story / "run.json").read_text())
    assert run_record["state"] == "reserved"
    assert run_record["populated"] == 0
    assert run_record["run_id"] == story


def test_story_run_does_not_adopt_an_existing_directory(accepted_issue: tuple[Path, str]) -> None:
    state, story = accepted_issue
    run = state / "runs" / story
    run.mkdir(parents=True)
    result = run_action("story-run", {"number": 42})
    assert result.exit_code == 2
    entries = StageLedger(state / "lifecycle", story).fold()
    assert any(e.kind == "outcome" and e.fields["status"] == "failed" for e in entries)
    assert not any(e.kind == "transition" and e.fields["to"] == "RESEARCH" for e in entries)
