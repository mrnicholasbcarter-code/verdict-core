"""Pre-dispatch model refusal must not charge the story EXECUTE budget."""

from __future__ import annotations

from pathlib import Path

from verdict.orchestration.contracts import WorkGraph, WorkNode
from verdict.orchestration.run import GoldenRunResult
from verdict.story_lifecycle.machine import StoryState
from verdict.story_run import make_execute_port, make_plan_port


def test_preflight_refusal_does_not_charge_execute_budget(tmp_path: Path) -> None:
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/acme/widgets.git"],
        cwd=repo,
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "--allow-empty",
            "-qm",
            "base",
        ],
        cwd=repo,
        check=True,
    )
    home = tmp_path / "home"
    graph = WorkGraph(
        "goal", (WorkNode("a", "write a", owned_files=("a.py",), verification_command=("true",)),)
    )
    approval = type(
        "Approval",
        (),
        {
            "change_id": "issue-42-widget",
            "issue": 42,
            "pr_number": 7,
            "pr_url": "https://github.com/acme/widgets/pull/7",
            "merge_sha": "d" * 40,
            "design_digest": "e" * 64,
            "content_digest": "b" * 64,
            "tasks_fingerprint": (("1.1", False, "wire"),),
        },
    )()

    def runner(**kwargs):
        run_dir = Path(kwargs["runs_root"]) / str(kwargs["run_id"])
        run_dir.mkdir(parents=True, exist_ok=True)
        # Production completion_verdict maps a zero-attempt preflight refusal
        # to this reason; the old execute stage missed it.
        receipt = {
            "schema": "verdict.run-receipt/v1",
            "claimed_outcome": "BLOCKED",
            "nodes": [
                {
                    "node_id": "a",
                    "kind": "implement",
                    "final_state": "BLOCKED",
                    "preflight_refused": True,
                    "attempts": [],
                    "validated_by": [],
                }
            ],
        }
        from verdict.orchestration.receipt import completion_verdict

        _outcome, reason = completion_verdict(receipt)
        return GoldenRunResult(run_dir, "BLOCKED", reason, run_dir / "receipt.json")

    plan = make_plan_port(
        root=repo,
        home=home,
        issue=42,
        deps={
            "design_checker": lambda **_: (approval, None),
            "change_id": approval.change_id,
            "planner": lambda _ctx: graph,
        },
    )
    execute = make_execute_port(
        root=repo,
        home=home,
        issue=42,
        deps={
            "design_checker": lambda **_: (approval, None),
            "change_id": approval.change_id,
            "runner": runner,
        },
    )
    # Use the existing story-lifecycle harness and inspect the durable ledger.
    from tests.test_story_execute_stage import _drive

    result, ledger = _drive(
        repo, home, plan_port=plan, execute_port=execute, stop_at=StoryState.BLOCKED
    )
    assert result.state is StoryState.BLOCKED
    entries = ledger.fold()
    leaked = [
        e
        for e in entries
        if e.kind == "debit"
        and e.fields.get("budget") == "execute"
        and not any(
            v.kind == "debit_void" and v.fields.get("dispatch_id") == e.fields.get("dispatch_id")
            for v in entries
        )
    ]
    assert not leaked, "preflight refusal must void a pre-dispatch EXECUTE debit"
