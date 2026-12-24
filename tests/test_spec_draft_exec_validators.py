"""Drafter answer-only and validator gate tests (#1271 tasks 2.1 and 3.1)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.test_spec_draft_gates import _valid_texts
from verdict.orchestration import spec_draft as sd
from verdict.orchestration.contracts import WorkerTerminal


class AnswerOnlyFake:
    answer_only_supported = True

    def __init__(self, output: str, ok: bool = True) -> None:
        self.output = output
        self.ok = ok
        self.calls: list[dict[str, Any]] = []

    async def run(
        self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float, tools: bool = True
    ) -> WorkerTerminal:
        self.calls.append({"prompt": prompt, "route_id": route_id, "cwd": cwd, "tools": tools})
        return WorkerTerminal(ok=self.ok, output=self.output, model=route_id)


class ToolLoopFake:
    """Declares no answer_only_supported capability (like Prime headless)."""

    async def run(self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float) -> Any:
        raise AssertionError("tool-capable executor must never run for drafting")


def test_valid_drafter_output_parsed_with_tools_disabled(tmp_path: Path) -> None:
    fake = AnswerOnlyFake(json.dumps(_valid_texts()))
    bundle, problem = sd._run_drafter_call(
        executor=fake, selection="free/provider-model-x", prompt="prompt text", cwd=tmp_path
    )
    assert bundle is not None and problem is None
    assert len(fake.calls) == 1 and fake.calls[0]["tools"] is False
    assert fake.calls[0]["route_id"] == "free/provider-model-x"


@pytest.mark.parametrize("executor", [None, ToolLoopFake()])
def test_missing_or_tool_capable_executor_refused_route_unavailable(
    executor: Any, tmp_path: Path
) -> None:
    bundle, problem = sd._run_drafter_call(
        executor=executor, selection="some-route", prompt="p", cwd=tmp_path
    )
    assert (
        bundle is None
        and problem is not None
        and problem.status is sd._DraftStatus.ROUTE_UNAVAILABLE
    )


def test_empty_band_selection_refused_without_calling_executor(tmp_path: Path) -> None:
    fake = AnswerOnlyFake(json.dumps(_valid_texts()))
    bundle, problem = sd._run_drafter_call(executor=fake, selection=None, prompt="p", cwd=tmp_path)
    assert (
        bundle is None
        and problem is not None
        and problem.status is sd._DraftStatus.ROUTE_UNAVAILABLE
    )
    assert fake.calls == []


def test_non_ok_terminal_and_bad_json_do_not_produce_bundle(tmp_path: Path) -> None:
    failed = AnswerOnlyFake("", ok=False)
    b1, p1 = sd._run_drafter_call(executor=failed, selection="route-a", prompt="p", cwd=tmp_path)
    assert b1 is None and p1 is not None
    bad = AnswerOnlyFake("{not json")
    b2, p2 = sd._run_drafter_call(executor=bad, selection="route-a", prompt="p", cwd=tmp_path)
    assert b2 is None and p2 is not None and p2.status is sd._DraftStatus.DRAFT_UNPARSEABLE


def test_module_has_no_hardcoded_model_route_literals() -> None:
    src = Path(sd.__file__).read_text(encoding="utf-8")
    assert "opencode-go/" not in src and "claude-" not in src and "gemini/" not in src


def test_openspec_pin_matches_lint_gate_script() -> None:
    root = Path(__file__).resolve().parents[1]
    script = (root / "scripts" / "check_lint_gates.py").read_text(encoding="utf-8")
    assert f'"@fission-ai/openspec@{sd._OPENSPEC_PIN}"' in script


class CmdResult:
    def __init__(self, returncode: int, stdout: str = "", stderr: str = "") -> None:
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


class RecordingRunner:
    def __init__(self, codes: list[int]) -> None:
        self.codes = list(codes)
        self.calls: list[tuple[list[str], Path]] = []

    def __call__(self, argv: list[str], cwd: Path) -> CmdResult:
        self.calls.append((list(argv), Path(cwd)))
        rc = self.codes.pop(0) if self.codes else 0
        return CmdResult(rc, "", "synthetic stderr detail" if rc else "")


def test_validator_gate_runs_three_pinned_commands_in_order(tmp_path: Path) -> None:
    runner = RecordingRunner([0, 0, 0])
    out = sd._run_validator_gate(
        worktree=tmp_path,
        change_dir=tmp_path / "openspec" / "changes" / "issue-1-x",
        base_ref="origin/main",
        runner=runner,
    )
    assert out is None and len(runner.calls) == 3
    first = runner.calls[0][0]
    assert first[0] == "npx" and "--yes" in first
    assert f"@fission-ai/openspec@{sd._OPENSPEC_PIN}" in first and "--strict" in first
    assert any("validate_openspec_change.py" in a for a in runner.calls[1][0])
    third = runner.calls[2][0]
    assert "scripts/check_openspec_tasks.py" in " ".join(third) and "--wip" in third
    assert all(cwd == tmp_path for _, cwd in runner.calls)


@pytest.mark.parametrize("fail_index", [0, 1, 2])
def test_validator_gate_maps_each_failure_to_validate_failed_and_stops(
    tmp_path: Path, fail_index: int
) -> None:
    codes = [0] * 3
    codes[fail_index] = 1
    runner = RecordingRunner(codes)
    out = sd._run_validator_gate(worktree=tmp_path, change_dir=tmp_path / "change", runner=runner)
    assert out is not None and out.status is sd._DraftStatus.VALIDATE_FAILED
    assert len(runner.calls) == fail_index + 1
    assert out.detail
