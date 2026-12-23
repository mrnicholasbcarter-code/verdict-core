"""The read-only intake command has a narrow public CLI surface."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import pytest

from verdict.commands import parsers_build_issue


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser()
    sub = root.add_subparsers(dest="command")
    parsers_build_issue.register(sub)
    return root


def test_build_issue_parser_has_only_number_and_json_options() -> None:
    args = parser().parse_args(["build-issue", "42", "--json"])
    assert args.command == "build-issue"
    assert args.number == 42 and args.json is True


@pytest.mark.parametrize("args", [["build-issue"], ["build-issue", "oops"]])
def test_build_issue_requires_integer_number(args: list[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        parser().parse_args(args)
    assert exc.value.code == 2


@pytest.mark.parametrize(
    "option", ["--repo", "--force", "--skip-check", "--accept", "--intake-dir"]
)
def test_build_issue_rejects_unsafe_options(option: str) -> None:
    with pytest.raises(SystemExit) as exc:
        parser().parse_args(["build-issue", "42", option, "value"])
    assert exc.value.code == 2


def test_registry_marks_build_issue_action_read_only() -> None:
    from verdict.actions.registry import get_action

    entry = get_action("build-issue")
    assert entry is not None
    spec, _handler = entry
    assert spec.kind == "read"
    assert "read-only" in spec.summary.lower()


def test_dispatch_routes_build_issue_to_readonly_action(monkeypatch: pytest.MonkeyPatch) -> None:
    from verdict.actions import registry
    from verdict.actions.base import ActionResult
    from verdict.commands.dispatch import dispatch

    called: list[tuple[str, dict[str, Any]]] = []

    def fake_action(name: str, params: dict[str, Any]) -> ActionResult:
        called.append((name, params))
        return ActionResult(
            data={"status": "accepted", "reasons": [], "record_path": "/tmp/entry"},
            ok=True,
            exit_code=0,
        )

    monkeypatch.setattr(registry, "run_action", fake_action)
    args = parser().parse_args(["build-issue", "42", "--json"])
    # The standard CLI dispatch imports run_action lazily from the action registry.
    dispatch(parser(), args)
    assert called == [("build-issue", {"number": 42})]


@pytest.mark.parametrize(
    ("reason", "explanation"),
    [
        ("goal_missing", "no usable Goal section"),
        ("dependency_open", "dependency is still open"),
        ("issue_not_found", "has no issue with this number"),
    ],
)
def test_text_report_explains_refusal_and_stops(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    reason: str,
    explanation: str,
) -> None:
    from verdict.actions import registry
    from verdict.actions.base import ActionResult
    from verdict.commands.dispatch import dispatch

    monkeypatch.setattr(
        registry,
        "run_action",
        lambda *_: ActionResult(
            data={"status": "refused", "reason": reason, "reasons": [reason]}, ok=False, exit_code=3
        ),
    )
    with pytest.raises(SystemExit) as exc:
        dispatch(parser(), parser().parse_args(["build-issue", "42"]))
    assert exc.value.code == 3
    output = capsys.readouterr().out
    assert f"- {reason}:" in output and explanation in output
    assert "stopped here: intake refusal" in output


def test_handoff_docs_name_verified_api_and_untrusted_sections() -> None:
    design = (
        Path(__file__).parents[1] / "openspec/changes/build-issue-intake/design.md"
    ).read_text()
    cli_reference = (Path(__file__).parents[1] / "docs/CLI_REFERENCE.md").read_text()
    assert "verify_intake" in design and "recheck_eligibility" in design
    assert "untrusted data" in design
    assert "#1434 owns" in design
    assert "verdict build-issue" in cli_reference
