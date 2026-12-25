"""The design-draft branch push uses the WIP-aware lint gate and its longer budget."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from verdict.orchestration import spec_publish
from verdict.orchestration.deliver_publish import CommandResult


def test_wip_push_runner_sets_only_scoped_gate_environment_and_timeout(monkeypatch: Any) -> None:
    seen: dict[str, Any] = {}

    def fake_run(
        argv: list[str],
        *,
        cwd: str,
        capture_output: bool,
        text: bool,
        timeout: float,
        env: dict[str, str],
    ) -> CommandResult:
        seen.update(
            argv=argv, cwd=cwd, capture_output=capture_output, text=text, timeout=timeout, env=env
        )
        return CommandResult(0)

    monkeypatch.setattr(spec_publish.subprocess, "run", fake_run)
    monkeypatch.setenv("EXISTING_VALUE", "preserved")
    monkeypatch.delenv("VGATE_LINT_WIP", raising=False)

    result = spec_publish._wip_push_runner(["git", "push", "origin", "HEAD"], Path("/tmp/wt"))

    assert result.returncode == 0
    assert seen["argv"] == ["git", "push", "origin", "HEAD"]
    assert seen["cwd"] == "/tmp/wt"
    assert seen["timeout"] == 900
    assert seen["env"]["VGATE_LINT_WIP"] == "1"
    assert seen["env"]["EXISTING_VALUE"] == "preserved"
    assert os.environ.get("VGATE_LINT_WIP") is None


def test_publish_uses_wip_runner_only_for_actual_push() -> None:
    from tests.test_spec_publish import PubRunner, _base_plan

    regular = PubRunner()
    pushed: list[tuple[list[str], Path | None]] = []

    def push_runner(argv: list[str], cwd: Path | None) -> CommandResult:
        pushed.append((argv, cwd))
        regular.remote_sha = "d" * 40
        return CommandResult(0)

    outcome = spec_publish.publish_spec_draft(
        base_plan=_base_plan(),
        worktree=Path("/tmp/wt"),
        change_id="issue-42-widget",
        branch="verdict/spec-issue-42-widget",
        title="Widget",
        body="Refs #42\n",
        repository="acme/widgets",
        runner=regular,
        push_runner=push_runner,
    )

    assert outcome.status.value == "awaiting_approval"
    assert len(pushed) == 1 and pushed[0][0][:2] == ["git", "push"]
    assert not any(argv[:2] == ["git", "push"] for argv, _ in regular.calls)
    assert any(argv[:3] == ["gh", "pr", "create"] for argv, _ in regular.calls)
