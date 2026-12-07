"""The executable definition of done (scripts/check_dod.py) rejects false "done"."""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
RUN_URL = "https://github.com/owner/repo/actions/runs/123"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_dod", ROOT / "scripts" / "check_dod.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


check_dod = _load()


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()


def _artifact(root: Path, name: str, text: str) -> dict[str, str]:
    path = root / "docs/proof/dod" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return {"path": f"docs/proof/dod/{name}", "sha256": hashlib.sha256(text.encode()).hexdigest()}


def _run(
    root: Path, sha: str, at: str, name: str, command: str = "gh run view 123"
) -> dict[str, Any]:
    return {
        "at": at,
        "sha": sha,
        "environment": "github-actions",
        "command": command,
        "real_state_marker": RUN_URL,
        "exit_code": 0,
        "raw_output": _artifact(
            root, name, f"{RUN_URL}\ndrill: orphan module FAILED as intended\n"
        ),
    }


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    root = tmp_path / "repo"
    archived = root / "openspec/changes/archive/2026-10-13-gate"
    archived.mkdir(parents=True)
    (archived / "tasks.md").write_text("# Tasks\n- [x] build it\n", encoding="utf-8")
    (root / "scripts").mkdir()
    (root / "scripts/tool.py").write_text("print(1)\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "add", "-A")
    _git(root, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-qm", "gate")
    sha = _git(root, "rev-parse", "HEAD")
    evidence = {
        "schema_version": 1,
        "story": "gate",
        "kind": "repo-tooling",
        "author": "worker-a",
        "merged_sha": sha,
        "pr": 1,
        "on_main": _run(root, sha, "2099-01-01T00:00:00Z", "main.txt", "gh pr checks 1 --required"),
        "acceptance": [
            {
                "criterion": "an orphan module fails CI",
                "expect": "FAILED as intended",
                "first_run": _run(root, sha, "2099-01-01T00:00:00Z", "first.txt"),
                "fresh_run": _run(root, sha, "2099-01-02T01:00:00Z", "fresh.txt"),
            }
        ],
        "freshness_window_hours": 24,
        "stays_true_job": "gate-drills.yml (daily)",
        "setup_doctor": {"status": "not_applicable", "reason": "repo tooling, no service"},
        "openspec": {"change": "gate"},
        "parent_confirmation": {
            "by": "parent",
            "at": "2099-01-02T02:00:00Z",
            "command": "gh run view 123",
            "raw_output": _artifact(
                root, "confirm.txt", "drill: orphan module FAILED as intended\n"
            ),
        },
    }
    return root, evidence


def _check(root: Path, evidence: dict[str, Any]) -> list[str]:
    path = root / "docs/proof/dod/gate.json"
    path.write_text(json.dumps(evidence), encoding="utf-8")
    return check_dod.check_evidence(root, path)


def test_complete_evidence_is_done(repo: tuple[Path, dict[str, Any]]) -> None:
    root, evidence = repo
    assert _check(root, evidence) == []


@pytest.mark.parametrize(
    "field", sorted(json.loads((ROOT / "proof/dod.schema.json").read_text())["required"])
)
def test_each_missing_field_fails(repo: tuple[Path, dict[str, Any]], field: str) -> None:
    root, evidence = repo
    del evidence[field]
    assert any(field in error for error in _check(root, evidence))


def _mutate(evidence: dict[str, Any], dotted: str, value: object) -> dict[str, Any]:
    changed = copy.deepcopy(evidence)
    node: Any = changed
    *parents, leaf = dotted.split(".")
    for part in parents:
        node = node[int(part)] if part.isdigit() else node[part]
    node[leaf] = value
    return changed


@pytest.mark.parametrize(
    ("dotted", "value", "reason"),
    [
        ("merged_sha", "0" * 40, "not a commit"),
        ("acceptance.0.first_run.sha", "1" * 40, "not the merged sha or a later commit"),
        ("acceptance.0.first_run.raw_output.sha256", "0" * 64, "does not match its sha256"),
        ("acceptance.0.first_run.real_state_marker", "https://example.invalid/x", "run URL"),
        ("acceptance.0.expect", "something else", "expected text"),
        ("acceptance.0.fresh_run.at", "2099-01-01T12:00:00Z", "freshness window"),
        ("acceptance.0.fresh_run.command", "gh run view 999", "command differs"),
        ("acceptance.0.first_run.exit_code", 1, "exit code 1"),
        ("acceptance.0.first_run.at", "2000-01-01T00:00:00Z", "before the merge"),
        ("on_main.exit_code", 1, "required checks not green"),
        ("parent_confirmation.by", "worker-a", "cannot confirm their own"),
        ("parent_confirmation.command", "echo ok", "not one of the acceptance commands"),
        ("openspec.change", "other", "not in openspec/changes/archive"),
        ("kind", "product", "operator host"),
        ("story", "other", "does not match the file name"),
        ("parent_confirmation.raw_output.path", "docs/proof/dod/../../../etc/passwd", "outside"),
    ],
)
def test_mismatched_field_fails(
    repo: tuple[Path, dict[str, Any]], dotted: str, value: object, reason: str
) -> None:
    root, evidence = repo
    errors = _check(root, _mutate(evidence, dotted, value))
    assert any(reason in error for error in errors), errors


def test_unticked_task_and_unarchived_change_fail(repo: tuple[Path, dict[str, Any]]) -> None:
    root, evidence = repo
    tasks = root / "openspec/changes/archive/2026-10-13-gate/tasks.md"
    tasks.write_text("# Tasks\n- [ ] not done\n", encoding="utf-8")
    assert any("unticked" in e for e in _check(root, evidence))
    (root / "openspec/changes/gate").mkdir(parents=True)
    assert any("not archived" in e for e in _check(root, evidence))


OPEN_POST_MERGE = "# Tasks\n- [x] build it\n- [ ] (post-merge) run the live check on merged main\n"


def test_open_post_merge_task_is_not_done(repo: tuple[Path, dict[str, Any]]) -> None:
    root, evidence = repo
    archived = root / "openspec/changes/archive/2026-10-13-gate"
    (archived / "tasks.md").write_text(OPEN_POST_MERGE, encoding="utf-8")
    errors = _check(root, evidence)
    assert "openspec change gate has unticked tasks" in errors, errors
    shutil.move(archived, root / "openspec/changes/gate")
    errors = _check(root, evidence)
    assert "openspec change gate is not archived" in errors, errors


@pytest.mark.parametrize("with_evidence", [True, False])
def test_archive_with_open_post_merge_task_fails_all(
    repo: tuple[Path, dict[str, Any]], capsys: pytest.CaptureFixture[str], with_evidence: bool
) -> None:
    root, evidence = repo
    tasks = root / "openspec/changes/archive/2026-10-13-gate/tasks.md"
    tasks.write_text(OPEN_POST_MERGE, encoding="utf-8")
    if with_evidence:
        (root / "docs/proof/dod/gate.json").write_text(json.dumps(evidence), encoding="utf-8")
    assert check_dod.main(["--all", "--root", str(root)]) == 1
    out = capsys.readouterr().out
    if with_evidence:
        assert "NOT DONE: " in out and "openspec change gate has unticked tasks" in out, out
    else:
        assert "openspec change gate was archived without DoD evidence" in out, out


def test_unredacted_secret_in_raw_output_fails(repo: tuple[Path, dict[str, Any]]) -> None:
    root, evidence = repo
    secret = "api_key=" + "x" * 24
    evidence["parent_confirmation"]["raw_output"] = _artifact(
        root, "confirm.txt", f"drill: orphan module FAILED as intended\n{secret}\n"
    )
    assert any("unredacted credential" in e for e in _check(root, evidence))


def test_verdicts_own_missing_credential_note_is_not_a_credential(
    repo: tuple[Path, dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gate log that holds Verdict's credential_env_missing note holds no secret."""
    from verdict.provider_bootstrap import resolve_provider_bootstrap

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("VERDICT_HOME", str(home / ".verdict"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    root, evidence = repo
    result = resolve_provider_bootstrap(
        env={"OMNIROUTE_BASE_URL": "http://127.0.0.1:20128"},
        config_path=tmp_path / "absent.yaml",
        credential_store_env={},
    )
    notes = "".join(f"verdict: {note.describe()}\n" for note in result.notes())
    assert "credential_env_missing" in notes
    evidence["parent_confirmation"]["raw_output"] = _artifact(
        root, "confirm.txt", f"{notes}drill: orphan module FAILED as intended\n"
    )
    assert _check(root, evidence) == []


def test_repo_tooling_story_must_not_change_product_code(repo: tuple[Path, dict[str, Any]]) -> None:
    root, evidence = repo
    (root / "verdict").mkdir()
    (root / "verdict/x.py").write_text("x = 1\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-qm", "x")
    sha = _git(root, "rev-parse", "HEAD")
    evidence = _mutate(evidence, "merged_sha", sha)
    errors = _check(root, evidence)
    assert any("changed product code: verdict/x.py" in e for e in errors), errors


def test_all_flags_an_archive_without_evidence(
    repo: tuple[Path, dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    root, evidence = repo
    (root / "openspec/changes/archive/2026-10-14-unproven").mkdir(parents=True)
    (root / "openspec/changes/archive/2026-10-01-backdated").mkdir(parents=True)
    (root / "openspec/changes/archive/2026-10-09-bod-198-codiv-candidate").mkdir(parents=True)
    (root / "docs/proof/dod/gate.json").write_text(json.dumps(evidence), encoding="utf-8")
    assert check_dod.main(["--all", "--root", str(root)]) == 1
    out = capsys.readouterr().out
    assert "DONE: " in out
    assert "openspec change unproven was archived without DoD evidence" in out
    assert "openspec change backdated was archived without DoD evidence" in out
    assert "bod-198-codiv-candidate" not in out


def test_repository_evidence_passes() -> None:
    assert check_dod.main(["--all"]) == 0


def test_root_without_a_schema_copy_is_checked_with_the_checker_schema(
    repo: tuple[Path, dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    root, evidence = repo
    assert not (root / "proof").exists()
    (root / "docs/proof/dod/gate.json").write_text(json.dumps(evidence), encoding="utf-8")
    assert check_dod.main(["--all", "--root", str(root)]) == 0
    assert "DONE: " in capsys.readouterr().out


NO_CHANGE = {"status": "not_applicable", "reason": "dead code removal, no behaviour change"}


def _no_change_story(
    root: Path, evidence: dict[str, Any], story: str = "cleanup", extra: str | None = None
) -> dict[str, Any]:
    """Evidence for ``story``, merged in a new commit, that names no OpenSpec change."""
    (root / "scripts/tool.py").write_text(f"print({story!r})\n", encoding="utf-8")
    if extra is not None:
        path = root / extra
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# touched\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-qm", story)
    sha = _git(root, "rev-parse", "HEAD")
    changed = copy.deepcopy(evidence)
    changed.update(story=story, merged_sha=sha, openspec=dict(NO_CHANGE))
    changed["on_main"]["sha"] = sha
    for item in changed["acceptance"]:
        item["first_run"]["sha"] = item["fresh_run"]["sha"] = sha
    return changed


def _check_story(root: Path, evidence: dict[str, Any]) -> list[str]:
    path = root / f"docs/proof/dod/{evidence['story']}.json"
    path.write_text(json.dumps(evidence), encoding="utf-8")
    return check_dod.check_evidence(root, path)


def test_story_with_no_openspec_change_is_done(repo: tuple[Path, dict[str, Any]]) -> None:
    root, evidence = repo
    assert _check_story(root, _no_change_story(root, evidence)) == []


@pytest.mark.parametrize(
    "touched", ["openspec/changes/other/tasks.md", "openspec/specs/other/spec.md"]
)
def test_no_change_claim_fails_when_the_merged_commit_changed_openspec(
    repo: tuple[Path, dict[str, Any]], touched: str
) -> None:
    root, evidence = repo
    errors = _check_story(root, _no_change_story(root, evidence, extra=touched))
    assert any("merged commit changed" in e and touched in e for e in errors), errors


@pytest.mark.parametrize(
    "change",
    [
        "openspec/changes/bod-7",
        "openspec/changes/bod-7-thing",
        "openspec/changes/bod7-thing",
        "openspec/changes/BOD-7-thing",
        "openspec/changes/archive/2026-10-20-bod-7-thing",
    ],
)
def test_no_change_claim_fails_when_a_change_is_named_after_the_story(
    repo: tuple[Path, dict[str, Any]], change: str
) -> None:
    root, evidence = repo
    story = _no_change_story(root, evidence, story="bod-7-cleanup")
    (root / change).mkdir(parents=True)
    errors = _check_story(root, story)
    assert any("named after this story" in e for e in errors), errors


def test_a_change_for_another_ticket_does_not_block_a_no_change_story(
    repo: tuple[Path, dict[str, Any]],
) -> None:
    root, evidence = repo
    story = _no_change_story(root, evidence, story="bod-7")
    (root / "openspec/changes/bod-70-thing").mkdir(parents=True)
    (root / "openspec/changes/bod70-thing").mkdir(parents=True)
    assert _check_story(root, story) == []


def test_a_story_without_a_ticket_is_matched_by_its_whole_name(
    repo: tuple[Path, dict[str, Any]],
) -> None:
    root, evidence = repo
    story = _no_change_story(root, evidence)
    (root / "openspec/changes/cleanup-later").mkdir(parents=True)
    errors = _check_story(root, story)
    assert any("named after this story" in e for e in errors), errors
    shutil.move(root / "openspec/changes/cleanup-later", root / "openspec/changes/cleanups")
    assert _check_story(root, story) == []


@pytest.mark.parametrize(
    "openspec",
    [
        {},
        {"status": "not_applicable"},
        {"status": "not_applicable", "reason": "short"},
        {"status": "skipped", "reason": NO_CHANGE["reason"]},
        {"change": "gate", **NO_CHANGE},
        {**NO_CHANGE, "extra": "x"},
    ],
)
def test_no_change_needs_the_exact_shape_and_a_reason(
    repo: tuple[Path, dict[str, Any]], openspec: dict[str, str]
) -> None:
    root, evidence = repo
    story = _no_change_story(root, evidence)
    story["openspec"] = openspec
    errors = _check_story(root, story)
    assert any(e.startswith("openspec") for e in errors), errors


def test_both_no_change_guards_report_together(repo: tuple[Path, dict[str, Any]]) -> None:
    root, evidence = repo
    story = _no_change_story(
        root, evidence, story="bod-7-cleanup", extra="openspec/changes/bod-7-thing/tasks.md"
    )
    errors = _check_story(root, story)
    assert any("merged commit changed" in e for e in errors), errors
    assert any("named after this story" in e for e in errors), errors


def test_the_other_checks_still_run_for_a_no_change_story(
    repo: tuple[Path, dict[str, Any]],
) -> None:
    root, evidence = repo
    story = _no_change_story(root, evidence, extra="verdict/thing.py")
    assert any("changed product code" in e for e in _check_story(root, story))
    story["parent_confirmation"]["by"] = story["author"]
    assert any("cannot confirm their own story" in e for e in _check_story(root, story))


def test_all_still_flags_an_unproven_archive_beside_a_no_change_story(
    repo: tuple[Path, dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    root, evidence = repo
    story = _no_change_story(root, evidence)
    (root / "docs/proof/dod/cleanup.json").write_text(json.dumps(story), encoding="utf-8")
    assert check_dod.main(["--all", "--root", str(root)]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert any(line.startswith("DONE: ") and "cleanup.json" in line for line in lines), lines
    assert "NOT DONE: openspec change gate was archived without DoD evidence" in lines, lines


def _structured_result(
    *,
    outcome="COMPLETE",
    review_status="PASS",
    run_id="run-1",
    started_at="2099-01-01T00:00:00Z",
    finished_at="2099-01-01T00:10:00Z",
):
    return json.dumps(
        {
            "outcome": outcome,
            "run_id": run_id,
            "started_at": started_at,
            "finished_at": finished_at,
            "events_digest": "a" * 64,
            "review": {"status": review_status},
            "marker": RUN_URL,
            "drill": "orphan module FAILED as intended",
        }
    )


def _structured_evidence(root, evidence, *, review_status="PASS"):
    item = evidence["acceptance"][0]
    for index, (run, name) in enumerate(
        ((item["first_run"], "structured-first.json"), (item["fresh_run"], "structured-fresh.json"))
    ):
        run["raw_output"] = _artifact(
            root,
            name,
            _structured_result(
                review_status=review_status,
                run_id=f"run-{index}",
                started_at="2099-01-02T00:00:00Z" if index else "2099-01-01T00:00:00Z",
                finished_at="2099-01-02T00:10:00Z" if index else "2099-01-01T00:10:00Z",
            ),
        )
        run["at"] = "2099-01-01T00:05:00Z" if index == 0 else "2099-01-02T00:05:00Z"
    evidence["parent_confirmation"]["raw_output"] = _artifact(
        root, "structured-confirm.json", _structured_result(run_id="run-confirm")
    )
    evidence["parent_confirmation"]["at"] = "2099-01-01T00:06:00Z"


def test_structured_result_exit_and_outcome_must_agree(repo):
    root, evidence = repo
    _structured_evidence(root, evidence)
    evidence["acceptance"][0]["first_run"]["exit_code"] = 1
    evidence["acceptance"][0]["expect_exit_code"] = 1
    evidence["acceptance"][0]["fresh_run"]["exit_code"] = 1
    errors = _check(root, evidence)
    assert any("exit_code 1" in e and "outcome COMPLETE" in e for e in errors), errors


def test_structured_result_exit_and_outcome_agreement_passes(repo):
    root, evidence = repo
    _structured_evidence(root, evidence)
    assert _check(root, evidence) == []


def test_structured_result_time_must_be_in_own_window(repo):
    root, evidence = repo
    _structured_evidence(root, evidence)
    evidence["acceptance"][0]["first_run"]["at"] = "2099-01-01T00:20:00Z"
    errors = _check(root, evidence)
    assert any("at" in e and "started_at" in e and "finished_at" in e for e in errors), errors


def test_structured_result_time_in_own_window_passes(repo):
    root, evidence = repo
    _structured_evidence(root, evidence)
    assert _check(root, evidence) == []


def test_structured_result_review_must_pass_for_zero_exit(repo):
    root, evidence = repo
    _structured_evidence(root, evidence, review_status="ERROR")
    errors = _check(root, evidence)
    assert any("review status ERROR" in e and "PASS" in e for e in errors), errors


def test_structured_result_review_passes_for_zero_exit(repo):
    root, evidence = repo
    _structured_evidence(root, evidence)
    assert _check(root, evidence) == []


def test_same_raw_output_cannot_serve_as_two_runs(repo):
    root, evidence = repo
    first = evidence["acceptance"][0]["first_run"]["raw_output"]
    evidence["acceptance"][0]["fresh_run"]["raw_output"] = first
    errors = _check(root, evidence)
    assert (
        "the same raw output cannot serve as two runs: "
        "acceptance[0].first_run and acceptance[0].fresh_run"
    ) in errors, errors


def test_distinct_raw_outputs_are_valid(repo):
    root, evidence = repo
    assert _check(root, evidence) == []


def test_non_structured_raw_output_is_unchanged(repo):
    root, evidence = repo
    assert _check(root, evidence) == []


ORCH_COMMAND = "verdict orchestrate --graph graph.json --repo /tmp/x --runs-dir /tmp/y --executor prime-headless --json"


def _orchestrate_evidence(root, evidence, output):
    for index, run in enumerate(
        (evidence["acceptance"][0]["first_run"], evidence["acceptance"][0]["fresh_run"])
    ):
        run["command"] = ORCH_COMMAND
        run["raw_output"] = _artifact(root, f"orchestrate-{index}.txt", output)
    confirmation = evidence["parent_confirmation"]
    confirmation["command"] = ORCH_COMMAND
    confirmation["raw_output"] = _artifact(root, "orchestrate-confirm.txt", output)


def test_orchestrate_command_rejects_hand_built_summary(repo):
    root, evidence = repo
    _orchestrate_evidence(root, evidence, '{"story": "x", "integrate": {}}')
    errors = _check(root, evidence)
    assert all("raw output is not the run" in e for e in errors if "orchestrate" in e), errors
    assert len([e for e in errors if "raw output is not the run" in e]) == 3


def test_orchestrate_command_rejects_empty_output(repo):
    root, evidence = repo
    _orchestrate_evidence(root, evidence, "")
    errors = _check(root, evidence)
    assert len([e for e in errors if "raw output is not the run" in e]) == 3


def test_orchestrate_command_rejects_leading_noise(repo):
    root, evidence = repo
    _orchestrate_evidence(root, evidence, "stderr warning\n" + _structured_result())
    errors = _check(root, evidence)
    assert len([e for e in errors if "stdout only" in e]) == 3


def test_orchestrate_command_accepts_result_json(repo):
    root, evidence = repo
    _orchestrate_evidence(root, evidence, _structured_result() + "\n")
    evidence["freshness_window_hours"] = 0.01
    evidence["acceptance"][0]["fresh_run"]["at"] = "2099-01-01T00:06:00Z"
    evidence["acceptance"][0]["fresh_run"]["raw_output"] = _artifact(
        root, "structured-fresh-2.txt", _structured_result(run_id="fresh-2") + "\n\n"
    )
    evidence["parent_confirmation"]["raw_output"] = _artifact(
        root, "structured-confirm-2.txt", _structured_result(run_id="confirm-2") + "\n"
    )
    evidence["parent_confirmation"]["at"] = "2099-01-01T00:06:00Z"
    assert _check(root, evidence) == []


def test_non_orchestrate_json_is_unaffected(repo):
    root, evidence = repo
    output = (
        '{"story": "x", "integrate": {}}\n'
        + RUN_URL
        + "\ndrill: orphan module FAILED as intended\n"
    )
    _orchestrate_evidence(root, evidence, output)
    for run in (evidence["acceptance"][0]["first_run"], evidence["acceptance"][0]["fresh_run"]):
        run["command"] = "verdict route --json"
    evidence["parent_confirmation"]["command"] = "verdict route --json"
    evidence["acceptance"][0]["first_run"]["raw_output"] = _artifact(
        root, "route-first.txt", output + " first"
    )
    evidence["acceptance"][0]["fresh_run"]["raw_output"] = _artifact(
        root, "route-fresh.txt", output + " fresh"
    )
    evidence["parent_confirmation"]["raw_output"] = _artifact(root, "route-confirm.txt", output)
    assert _check(root, evidence) == []


def test_blocked_structured_parent_confirmation_fails(repo):
    root, evidence = repo
    _orchestrate_evidence(root, evidence, _structured_result() + "\n")
    blocked = _structured_result(outcome="BLOCKED", review_status="ERROR", run_id="blocked")
    evidence["parent_confirmation"]["raw_output"] = _artifact(root, "blocked-confirm.txt", blocked)
    errors = _check(root, evidence)
    assert any("outcome BLOCKED" in e and "COMPLETE" in e for e in errors), errors


def test_structured_parent_confirmation_time_must_be_in_window(repo):
    root, evidence = repo
    _orchestrate_evidence(root, evidence, _structured_result() + "\n")
    evidence["parent_confirmation"]["at"] = "2099-01-01T00:20:00Z"
    errors = _check(root, evidence)
    assert any("parent_confirmation" in e and "outside result window" in e for e in errors), errors


def test_orchestrate_command_matcher(repo):
    assert check_dod._is_orchestrate_json_command(ORCH_COMMAND)
    assert check_dod._is_orchestrate_json_command("/path/to/.venv/bin/verdict orchestrate --json")
    assert check_dod._is_orchestrate_json_command("python -m verdict orchestrate --json")
    assert check_dod._is_orchestrate_json_command("env X=1 verdict orchestrate --json")
    assert check_dod._is_orchestrate_json_command("timeout 900 verdict orchestrate --json")
    assert not check_dod._is_orchestrate_json_command("verdict route --json")
    assert not check_dod._is_orchestrate_json_command("verdict orchestrate")


def test_orchestrate_regression_key_shapes_fail_closed(repo):
    root, evidence = repo
    shapes = [
        '{"story":"x","merged_sha":"x","installed_main_sha":"x","run_dir":"x","command":"x","note":"x","worker_terminals":[],"selections":[],"node_states":[],"integrate":{}}',
        '{"run_id":"x","events":[]}',
        '{"outcome":"BLOCKED","reason":"review status ERROR"}',
    ]
    for index, (run, output) in enumerate(
        zip(
            (
                evidence["acceptance"][0]["first_run"],
                evidence["acceptance"][0]["fresh_run"],
                evidence["parent_confirmation"],
            ),
            shapes,
            strict=True,
        )
    ):
        run["command"] = ORCH_COMMAND
        run["raw_output"] = _artifact(root, f"hand-built-{index}.json", output)
    errors = _check(root, evidence)
    assert len([e for e in errors if "raw output is not the run" in e]) == 3


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("started_at", "2026-11-16T18:10:41"),
        ("finished_at", "2026-11-16T18:10:41"),
        ("started_at", 12345),
        ("finished_at", None),
    ],
)
def test_structured_result_invalid_time_fails_without_crashing(repo, field, value):
    root, evidence = repo
    _structured_evidence(root, evidence)
    result = json.loads(_structured_result())
    result[field] = value
    evidence["acceptance"][0]["first_run"]["raw_output"] = _artifact(
        root, "invalid-time.json", json.dumps(result)
    )
    errors = _check(root, evidence)
    assert any("structured result time is invalid" in e for e in errors), errors


def test_structured_result_timezone_offsets_and_fraction_pass(repo):
    root, evidence = repo
    _structured_evidence(root, evidence)
    result = _structured_result(
        started_at="2026-11-16T18:10:41.123+00:00", finished_at="2026-11-16T18:10:41.456+00:00"
    )
    evidence["acceptance"][0]["first_run"]["raw_output"] = _artifact(
        root, "offset-time.json", result
    )
    evidence["acceptance"][0]["first_run"]["at"] = "2026-11-16T18:10:41.200+00:00"
    assert not any("structured result time is invalid" in e for e in _check(root, evidence))


def test_structured_result_inverted_interval_fails(repo):
    root, evidence = repo
    _structured_evidence(root, evidence)
    result = _structured_result(
        started_at="2026-11-16T18:14:00Z", finished_at="2026-11-16T18:10:00Z"
    )
    evidence["acceptance"][0]["first_run"]["raw_output"] = _artifact(root, "inverted.json", result)
    errors = _check(root, evidence)
    assert any("started_at" in e and "finished_at" in e and "later" in e for e in errors), errors


def test_structured_parent_confirmation_review_must_pass(repo):
    root, evidence = repo
    _orchestrate_evidence(root, evidence, _structured_result() + "\n")
    evidence["parent_confirmation"]["raw_output"] = _artifact(
        root, "error-review.json", _structured_result(review_status="ERROR")
    )
    errors = _check(root, evidence)
    assert any("parent_confirmation" in e and "review status ERROR" in e for e in errors), errors


def test_structured_parent_confirmation_complete_passes(repo):
    root, evidence = repo
    _orchestrate_evidence(root, evidence, _structured_result() + "\n")
    assert not any(
        "parent_confirmation" in e and "review status" in e for e in _check(root, evidence)
    )


@pytest.mark.parametrize(
    "command,expected",
    [
        ("verdict orchestrate -j", False),
        ("verdict orchestrate --json=true", False),
        ("v orchestrate --json", False),
        ("verdict  orchestrate --json", True),
        ("verdict orchestrate --graph 'my graph.json' --json", True),
    ],
)
def test_orchestrate_command_matcher_boundaries(command, expected):
    assert check_dod._is_orchestrate_json_command(command) is expected


def test_same_run_id_cannot_serve_as_two_structured_runs(repo):
    root, evidence = repo
    _structured_evidence(root, evidence)
    first = evidence["acceptance"][0]["first_run"]["raw_output"]
    data = (root / first["path"]).read_text() + "\n"
    evidence["acceptance"][0]["fresh_run"]["raw_output"] = _artifact(root, "same-run-id.json", data)
    errors = _check(root, evidence)
    assert (
        "the same run_id cannot serve as two runs: "
        "acceptance[0].first_run and acceptance[0].fresh_run"
    ) in errors, errors


def test_distinct_structured_run_ids_pass(repo):
    root, evidence = repo
    _structured_evidence(root, evidence)
    assert not any("cannot serve as two runs" in e for e in _check(root, evidence))


@pytest.mark.parametrize(
    "command,expected",
    [
        # argparse accepts any unambiguous prefix of --json; orchestrate sets json=True for each.
        ("verdict orchestrate goal --j", True),
        ("verdict orchestrate goal --js", True),
        ("verdict orchestrate goal --jso", True),
        ("verdict orchestrate goal --json", True),
        ("python -m verdict.cli orchestrate goal --json", True),
        (".venv/bin/python -m verdict.cli orchestrate goal --js", True),
        # shlex cannot parse these; the fallback split must keep the requirement.
        ('verdict orchestrate --graph "unterminated --json', True),
        ("verdict orchestrate fix the user's bug --json", True),
        # Shell punctuation glued to the flag or the command.
        ("verdict orchestrate goal --json>out.json", True),
        ("verdict orchestrate goal --json;", True),
        ("(verdict orchestrate goal --json)", True),
        ("verdict orchestrate -j", False),
        ("verdict orchestrate goal --", False),
        ("verdict orchestrate goal --jsonl", False),
        ("verdict orchestrate --json=true", False),
        ("verdict route --json", False),
        ("v orchestrate --json", False),
        ("verdict orchestrate", False),
        ("python -m verdict.client orchestrate --json", False),
        ('verdict orchestrate --graph "unterminated', False),
    ],
)
def test_orchestrate_command_matcher_forms(command, expected):
    assert check_dod._is_orchestrate_json_command(command) is expected


@pytest.mark.parametrize(
    "command",
    [
        "verdict orchestrate goal --js",
        "python -m verdict.cli orchestrate goal --json",
        'verdict orchestrate --graph "unterminated --json',
    ],
)
def test_hand_built_summary_fails_under_every_orchestrate_json_form(repo, command):
    root, evidence = repo
    summary = json.dumps(
        {"story": "x", "integrate": {}, "marker": RUN_URL, "drill": "FAILED as intended"}
    )
    _orchestrate_evidence(root, evidence, summary)
    item = evidence["acceptance"][0]
    for run in (item["first_run"], item["fresh_run"], evidence["parent_confirmation"]):
        run["command"] = command
    errors = _check(root, evidence)
    assert len([e for e in errors if "is not the run's result JSON" in e]) == 3, errors


def _result_with(**changes):
    result = json.loads(_structured_result())
    result.update(changes)
    return result


@pytest.mark.parametrize("run_id", [["a"], {"a": 1}, None, 7, True, ""])
def test_structured_run_id_must_be_a_non_empty_string(repo, run_id):
    root, evidence = repo
    _structured_evidence(root, evidence)
    evidence["acceptance"][0]["first_run"]["raw_output"] = _artifact(
        root, "bad-run-id.json", json.dumps(_result_with(run_id=run_id))
    )
    errors = _check(root, evidence)
    assert any("acceptance[0].first_run: run_id" in e and "string" in e for e in errors), errors


def _huge_integer_output() -> str:
    # json.loads raises plain ValueError (not JSONDecodeError) past the int digit limit.
    return json.dumps(_result_with())[:-1] + ', "n": ' + "1" * 5000 + "}"


def test_orchestrate_output_with_an_oversized_integer_is_not_a_result(repo):
    root, evidence = repo
    _orchestrate_evidence(root, evidence, _huge_integer_output())
    errors = _check(root, evidence)
    assert len([e for e in errors if "is not the run's result JSON" in e]) == 3, errors


def test_orchestrate_output_nested_too_deep_is_not_a_result(repo):
    root, evidence = repo
    _orchestrate_evidence(root, evidence, "[" * 200_000 + "]" * 200_000)
    errors = _check(root, evidence)
    assert len([e for e in errors if "is not the run's result JSON" in e]) == 3, errors


@pytest.mark.parametrize(
    "output",
    [_huge_integer_output(), '{"marker": "' + RUN_URL + '", "x": ' + "[" * 200_000],
    ids=["oversized-integer", "nested-too-deep"],
)
def test_unparseable_output_of_another_command_is_plain_text(repo, output):
    root, evidence = repo
    item = evidence["acceptance"][0]
    for index, run in enumerate((item["first_run"], item["fresh_run"])):
        assert run["command"] == "gh run view 123"
        run["raw_output"] = _artifact(
            root, f"plain-{index}.txt", f"{output}\nFAILED as intended {index}\n"
        )
    evidence["parent_confirmation"]["raw_output"] = _artifact(
        root, "plain-confirm.txt", f"{output}\nFAILED as intended confirm\n"
    )
    assert _check(root, evidence) == []


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("finished_at", "9999-12-31T23:59:59Z"),
        ("started_at", "0001-01-01T00:00:00Z"),
        ("finished_at", "9999-12-31T23:59:59-14:00"),
        ("started_at", "0001-01-01T00:00:00+14:00"),
    ],
)
def test_structured_result_time_arithmetic_overflow_is_an_invalid_time(repo, field, value):
    root, evidence = repo
    _structured_evidence(root, evidence)
    evidence["acceptance"][0]["first_run"]["raw_output"] = _artifact(
        root, "overflow-time.json", json.dumps(_result_with(**{field: value}))
    )
    errors = _check(root, evidence)
    assert any("structured result time is invalid" in e for e in errors), errors


def test_evidence_file_with_an_oversized_integer_is_reported_not_raised(repo):
    root, evidence = repo
    path = root / "docs/proof/dod/gate.json"
    path.write_text(json.dumps(evidence)[:-1] + ', "pr": ' + "1" * 5000 + "}", encoding="utf-8")
    errors = check_dod.check_evidence(root, path)
    assert len(errors) == 1 and errors[0].startswith("cannot read"), errors


def test_main_prints_a_lone_surrogate_from_raw_output_without_raising(repo, capsys):
    root, evidence = repo
    _structured_evidence(root, evidence)
    # "\ud800" is valid JSON text that decodes to a string UTF-8 cannot encode.
    text = json.dumps(_result_with(outcome="\ud800"))
    evidence["acceptance"][0]["first_run"]["raw_output"] = _artifact(root, "surrogate.json", text)
    path = root / "docs/proof/dod/gate.json"
    path.write_text(json.dumps(evidence), encoding="utf-8")
    assert check_dod.main(["--root", str(root), str(path)]) == 1
    assert "disagrees with outcome \\ud800" in capsys.readouterr().out


def _negative_orchestrate_story(root, evidence, outputs, *, expect_exit_code, expect):
    """An orchestrate story whose acceptance is a non-zero exit; one output per run."""
    item = evidence["acceptance"][0]
    item["expect_exit_code"] = expect_exit_code
    item["expect"] = expect
    confirmation = evidence["parent_confirmation"]
    times = ("2099-01-01T00:05:00Z", "2099-01-02T00:05:00Z", "2099-01-03T00:05:00Z")
    runs = (item["first_run"], item["fresh_run"], confirmation)
    for index, (run, output, at) in enumerate(zip(runs, outputs, times, strict=True)):
        run["command"] = ORCH_COMMAND
        run["at"] = at
        run["raw_output"] = _artifact(root, f"negative-{index}.txt", output)
        if run is not confirmation:
            run["exit_code"] = expect_exit_code


def _blocked_result(day: int, *, outcome="BLOCKED", review_status="MISSING") -> str:
    return _structured_result(
        outcome=outcome,
        review_status=review_status,
        run_id=f"blocked-{day}",
        started_at=f"2099-01-0{day}T00:00:00Z",
        finished_at=f"2099-01-0{day}T00:10:00Z",
    )


def test_honest_blocked_story_with_expected_exit_one_passes(repo):
    root, evidence = repo
    _negative_orchestrate_story(
        root,
        evidence,
        [_blocked_result(1), _blocked_result(2), _blocked_result(3)],
        expect_exit_code=1,
        expect="FAILED as intended",
    )
    assert _check(root, evidence) == []


def test_complete_confirmation_fails_a_story_that_expects_exit_one(repo):
    root, evidence = repo
    _negative_orchestrate_story(
        root,
        evidence,
        [
            _blocked_result(1),
            _blocked_result(2),
            _blocked_result(3, outcome="COMPLETE", review_status="PASS"),
        ],
        expect_exit_code=1,
        expect="FAILED as intended",
    )
    errors = _check(root, evidence)
    assert [e for e in errors if e.startswith("parent_confirmation")] == [
        "parent_confirmation: outcome COMPLETE, but the acceptance item expects exit code 1 "
        "(an outcome other than COMPLETE required)"
    ], errors


STARTUP_BLOCK = "BLOCKED: set VERDICT_OMNIROUTE_API_KEY for the OmniRoute gateway"


def test_expected_exit_two_is_checked_as_plain_text(repo):
    # orchestrate exits 2 before it prints a result: one stderr line, no JSON.
    root, evidence = repo
    _negative_orchestrate_story(
        root,
        evidence,
        [f"{RUN_URL}\n{STARTUP_BLOCK}\nrun {index}\n" for index in range(3)],
        expect_exit_code=2,
        expect=STARTUP_BLOCK,
    )
    assert _check(root, evidence) == []


def test_expected_exit_one_still_requires_the_result_json(repo):
    root, evidence = repo
    _negative_orchestrate_story(
        root,
        evidence,
        [f"{RUN_URL}\n{STARTUP_BLOCK}\nrun {index}\n" for index in range(3)],
        expect_exit_code=1,
        expect=STARTUP_BLOCK,
    )
    errors = _check(root, evidence)
    assert len([e for e in errors if "is not the run's result JSON" in e]) == 3, errors


def test_expected_exit_zero_confirmation_still_needs_complete_and_pass(repo):
    root, evidence = repo
    _orchestrate_evidence(root, evidence, _structured_result() + "\n")
    evidence["acceptance"][0]["expect_exit_code"] = 0
    evidence["parent_confirmation"]["raw_output"] = _artifact(
        root, "blocked-confirm-zero.json", _blocked_result(1)
    )
    errors = _check(root, evidence)
    assert "parent_confirmation: outcome BLOCKED is not COMPLETE (COMPLETE required)" in errors
    assert "parent_confirmation: review status MISSING is not PASS (PASS required)" in errors


def _second_criterion_citing_the_same_runs(evidence):
    item = copy.deepcopy(evidence["acceptance"][0])
    item["criterion"] = "the drill names the orphan module"
    item["expect"] = "orphan module"
    evidence["acceptance"].append(item)


def test_two_criteria_may_cite_the_same_plain_text_runs(repo):
    root, evidence = repo
    _second_criterion_citing_the_same_runs(evidence)
    assert _check(root, evidence) == []


def test_two_criteria_may_cite_the_same_structured_runs(repo):
    root, evidence = repo
    _structured_evidence(root, evidence)
    _second_criterion_citing_the_same_runs(evidence)
    assert _check(root, evidence) == []


def test_one_artifact_recorded_as_runs_at_two_times_is_still_reuse(repo):
    root, evidence = repo
    _second_criterion_citing_the_same_runs(evidence)
    evidence["acceptance"][1]["first_run"]["at"] = "2099-01-01T00:00:01Z"
    errors = _check(root, evidence)
    assert (
        "the same raw output cannot serve as two runs: "
        "acceptance[0].first_run and acceptance[1].first_run"
    ) in errors, errors


def test_reuse_messages_name_both_run_locations(repo):
    root, evidence = repo
    _structured_evidence(root, evidence)
    item = evidence["acceptance"][0]
    item["fresh_run"]["raw_output"] = item["first_run"]["raw_output"]
    errors = _check(root, evidence)
    assert (
        "the same raw output cannot serve as two runs: "
        "acceptance[0].first_run and acceptance[0].fresh_run"
    ) in errors, errors
    data = (root / item["first_run"]["raw_output"]["path"]).read_text() + "\n"
    item["fresh_run"]["raw_output"] = _artifact(root, "same-run-id-2.json", data)
    errors = _check(root, evidence)
    assert (
        "the same run_id cannot serve as two runs: "
        "acceptance[0].first_run and acceptance[0].fresh_run"
    ) in errors, errors


def test_plain_text_runs_with_identical_bytes_in_two_files_pass(repo):
    # A deterministic command prints the same bytes on every run.
    root, evidence = repo
    item = evidence["acceptance"][0]
    first, fresh = item["first_run"]["raw_output"], item["fresh_run"]["raw_output"]
    assert first["sha256"] == fresh["sha256"] and first["path"] != fresh["path"]
    evidence["parent_confirmation"]["raw_output"] = _artifact(
        root, "confirm-same-bytes.txt", (root / first["path"]).read_text()
    )
    assert evidence["parent_confirmation"]["raw_output"]["sha256"] == first["sha256"]
    assert _check(root, evidence) == []


def test_one_plain_text_file_under_two_path_spellings_is_still_reuse(repo):
    root, evidence = repo
    item = evidence["acceptance"][0]
    alias = dict(item["first_run"]["raw_output"], path="docs/proof/dod/./first.txt")
    item["fresh_run"]["raw_output"] = alias
    errors = _check(root, evidence)
    assert (
        "the same raw output cannot serve as two runs: "
        "acceptance[0].first_run and acceptance[0].fresh_run"
    ) in errors, errors


def test_plain_text_confirmation_cannot_reuse_an_acceptance_artifact(repo):
    root, evidence = repo
    evidence["parent_confirmation"]["raw_output"] = evidence["acceptance"][0]["fresh_run"][
        "raw_output"
    ]
    errors = _check(root, evidence)
    assert (
        "the same raw output cannot serve as two runs: "
        "acceptance[0].fresh_run and parent_confirmation"
    ) in errors, errors


def test_structured_results_with_identical_bytes_in_two_files_fail(repo):
    root, evidence = repo
    _structured_evidence(root, evidence)
    item = evidence["acceptance"][0]
    data = (root / item["first_run"]["raw_output"]["path"]).read_text()
    item["fresh_run"]["raw_output"] = _artifact(root, "copy-of-first.json", data)
    errors = _check(root, evidence)
    assert (
        "the same raw output cannot serve as two runs: "
        "acceptance[0].first_run and acceptance[0].fresh_run"
    ) in errors, errors


def test_zero_exit_with_a_blocked_outcome_fails_even_with_a_passing_review(repo):
    root, evidence = repo
    _structured_evidence(root, evidence)
    evidence["acceptance"][0]["first_run"]["raw_output"] = _artifact(
        root, "blocked-zero-exit.json", _structured_result(outcome="BLOCKED", run_id="run-0")
    )
    errors = _check(root, evidence)
    assert errors == ["acceptance[0].first_run: exit_code 0 disagrees with outcome BLOCKED"]


@pytest.mark.parametrize(
    ("at", "in_window"),
    [
        ("2098-12-31T23:54:59Z", False),
        ("2098-12-31T23:55:00Z", True),
        ("2099-01-01T00:15:00Z", True),
        ("2099-01-01T00:15:01Z", False),
    ],
    ids=["start-minus-5:01", "start-minus-5:00", "finish-plus-5:00", "finish-plus-5:01"],
)
def test_result_window_tolerance_is_exactly_five_minutes(repo, at, in_window):
    root, evidence = repo
    _structured_evidence(root, evidence)
    # Keep the fresh run (00:05 the next day) outside the freshness window at every "at".
    evidence["freshness_window_hours"] = 12
    evidence["acceptance"][0]["first_run"]["at"] = at
    errors = _check(root, evidence)
    expected = (
        []
        if in_window
        else [
            f"acceptance[0].first_run: at {at} is outside result window started_at "
            "2099-01-01T00:00:00Z to finished_at 2099-01-01T00:10:00Z (5 minute tolerance)"
        ]
    )
    assert errors == expected


def test_structured_confirmation_cannot_point_at_the_fresh_run_artifact(repo):
    root, evidence = repo
    _structured_evidence(root, evidence)
    fresh = evidence["acceptance"][0]["fresh_run"]
    evidence["parent_confirmation"]["raw_output"] = fresh["raw_output"]
    evidence["parent_confirmation"]["at"] = fresh["at"]
    errors = _check(root, evidence)
    assert errors == [
        "the same raw output cannot serve as two runs: "
        "acceptance[0].fresh_run and parent_confirmation",
        "the same run_id cannot serve as two runs: acceptance[0].fresh_run and parent_confirmation",
    ]


def test_structured_confirmation_cannot_carry_the_fresh_run_id_in_other_bytes(repo):
    root, evidence = repo
    _structured_evidence(root, evidence)
    fresh = evidence["acceptance"][0]["fresh_run"]
    data = (root / fresh["raw_output"]["path"]).read_text() + "\n"
    evidence["parent_confirmation"]["raw_output"] = _artifact(root, "confirm-reuse.json", data)
    evidence["parent_confirmation"]["at"] = fresh["at"]
    errors = _check(root, evidence)
    assert errors == [
        "the same run_id cannot serve as two runs: acceptance[0].fresh_run and parent_confirmation"
    ]


def test_orchestrate_command_rejects_leading_whitespace_before_the_result(repo):
    root, evidence = repo
    _orchestrate_evidence(root, evidence, _structured_result() + "\n")
    evidence["acceptance"][0]["first_run"]["raw_output"] = _artifact(
        root, "leading-space.json", " " + _structured_result(run_id="leading-space")
    )
    errors = _check(root, evidence)
    assert any(
        e.startswith("acceptance[0].first_run:") and "is not the run's result JSON" in e
        for e in errors
    ), errors


@pytest.mark.parametrize("status", ["pass", "Pass", "PASS ", "PASSED"])
def test_review_status_must_be_exactly_pass(repo, status):
    root, evidence = repo
    _structured_evidence(root, evidence)
    evidence["acceptance"][0]["first_run"]["raw_output"] = _artifact(
        root, "review-case.json", _structured_result(review_status=status, run_id="run-0")
    )
    evidence["parent_confirmation"]["raw_output"] = _artifact(
        root,
        "review-case-confirm.json",
        _structured_result(review_status=status, run_id="run-confirm"),
    )
    errors = _check(root, evidence)
    assert errors == [
        f"acceptance[0].first_run: review status {status} is not PASS (PASS required)",
        f"parent_confirmation: review status {status} is not PASS (PASS required)",
    ]


@pytest.mark.parametrize("key", ["outcome", "run_id", "started_at", "finished_at", "events_digest"])
def test_orchestrate_result_missing_one_key_names_that_key(repo, key):
    root, evidence = repo
    result = _result_with()
    del result[key]
    _orchestrate_evidence(root, evidence, json.dumps(result))
    errors = [e for e in _check(root, evidence) if "is not the run's result JSON" in e]
    assert len(errors) == 3 and all(f"(missing: {key}; stdout only)" in e for e in errors), errors


@pytest.mark.parametrize("which", ["acceptance.0.first_run", "parent_confirmation"])
def test_missing_artifact_is_reported_once(repo, which):
    root, evidence = repo
    changed = _mutate(evidence, f"{which}.raw_output.path", "docs/proof/dod/absent.txt")
    errors = _check(root, changed)
    assert len([e for e in errors if "is missing" in e]) == 1, errors


def test_each_run_citation_reads_its_artifact_once(repo, monkeypatch):
    root, evidence = repo
    _structured_evidence(root, evidence)
    _second_criterion_citing_the_same_runs(evidence)
    read: list[str] = []
    real = check_dod._artifact

    def counting(root_, artifact, where, errors):
        read.append(artifact["path"])
        return real(root_, artifact, where, errors)

    monkeypatch.setattr(check_dod, "_artifact", counting)
    assert _check(root, evidence) == []
    # on_main, then four acceptance citations of two runs, then the confirmation.
    assert len(read) == 6 and len(set(read)) == 4, read


def test_fresh_run_copied_from_first_run_is_reuse_not_one_run_cited_twice(repo):
    root, evidence = repo
    item = evidence["acceptance"][0]
    item["fresh_run"] = copy.deepcopy(item["first_run"])
    errors = _check(root, evidence)
    assert (
        "the same raw output cannot serve as two runs: "
        "acceptance[0].first_run and acceptance[0].fresh_run"
    ) in errors, errors


def test_fresh_run_of_one_criterion_may_be_the_first_run_of_another(repo):
    root, evidence = repo
    first = evidence["acceptance"][0]
    second = copy.deepcopy(first)
    second["criterion"] = "the drill still fails a day later"
    second["first_run"] = copy.deepcopy(first["fresh_run"])
    second["fresh_run"] = _run(root, first["first_run"]["sha"], "2099-01-03T02:00:00Z", "third.txt")
    evidence["acceptance"].append(second)
    assert _check(root, evidence) == []


def _draft_errors(
    root: Path, evidence: dict[str, Any], artifacts: Path, *, draft: bool = True
) -> list[str]:
    path = root / "docs/proof/dod/gate.json"
    path.write_text(json.dumps(evidence), encoding="utf-8")
    return check_dod.check_evidence(root, path, draft=draft, artifacts=artifacts)


def _copy_outputs(root: Path, artifacts: Path) -> None:
    shutil.copytree(root / "docs/proof/dod", artifacts / "docs/proof/dod", dirs_exist_ok=True)


class TestDraftMode:
    def test_draft_without_a_confirmation_passes_when_everything_else_holds(
        self, repo: tuple[Path, dict[str, Any]], tmp_path: Path
    ) -> None:
        root, evidence = repo
        del evidence["parent_confirmation"]
        artifacts = tmp_path / "draft"
        _copy_outputs(root, artifacts)
        assert _draft_errors(root, evidence, artifacts) == []

    def test_draft_never_prints_done(
        self, repo: tuple[Path, dict[str, Any]], tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root, evidence = repo
        artifacts = tmp_path / "draft"
        _copy_outputs(root, artifacts)
        path = root / "docs/proof/dod/gate.json"
        path.write_text(json.dumps(evidence), encoding="utf-8")
        code = check_dod.main(
            ["--draft", "--evidence-root", str(artifacts), "--root", str(root), str(path)]
        )
        out = capsys.readouterr().out
        assert code == 0
        assert "DRAFT OK (pending: parent_confirmation, openspec archive)" in out
        assert "DONE" not in out

    def test_draft_with_a_missing_confirmation_does_not_return_early(
        self, repo: tuple[Path, dict[str, Any]], tmp_path: Path
    ) -> None:
        root, evidence = repo
        del evidence["parent_confirmation"]
        evidence["acceptance"][0]["expect"] = "something else"
        artifacts = tmp_path / "draft"
        _copy_outputs(root, artifacts)
        errors = _draft_errors(root, evidence, artifacts)
        assert any("expected text is not in the raw output" in e for e in errors), errors
        assert not any("parent_confirmation" in e for e in errors), errors

    def test_draft_still_rejects_a_wrong_digest(
        self, repo: tuple[Path, dict[str, Any]], tmp_path: Path
    ) -> None:
        root, evidence = repo
        evidence["acceptance"][0]["first_run"]["raw_output"]["sha256"] = "0" * 64
        artifacts = tmp_path / "draft"
        _copy_outputs(root, artifacts)
        errors = _draft_errors(root, evidence, artifacts)
        assert any("does not match its sha256" in e for e in errors), errors

    def test_draft_still_rejects_an_ancestry_violation(
        self, repo: tuple[Path, dict[str, Any]], tmp_path: Path
    ) -> None:
        root, evidence = repo
        evidence["acceptance"][0]["first_run"]["sha"] = "1" * 40
        artifacts = tmp_path / "draft"
        _copy_outputs(root, artifacts)
        errors = _draft_errors(root, evidence, artifacts)
        assert any("not the merged sha or a later commit" in e for e in errors), errors

    def test_draft_still_rejects_a_fresh_run_inside_the_window(
        self, repo: tuple[Path, dict[str, Any]], tmp_path: Path
    ) -> None:
        root, evidence = repo
        evidence["acceptance"][0]["fresh_run"]["at"] = "2099-01-01T12:00:00Z"
        artifacts = tmp_path / "draft"
        _copy_outputs(root, artifacts)
        errors = _draft_errors(root, evidence, artifacts)
        assert any("freshness window" in e for e in errors), errors

    def test_draft_still_rejects_an_unredacted_output(
        self, repo: tuple[Path, dict[str, Any]], tmp_path: Path
    ) -> None:
        root, evidence = repo
        evidence["acceptance"][0]["first_run"]["raw_output"] = _artifact(
            root, "leak.txt", "sk-" + "a1b2c3d4e5f6g7h8i9j0" * 2 + "\n"
        )
        artifacts = tmp_path / "draft"
        _copy_outputs(root, artifacts)
        errors = _draft_errors(root, evidence, artifacts)
        assert any("unredacted credential" in e for e in errors), errors

    def test_draft_still_checks_a_confirmation_that_is_present(
        self, repo: tuple[Path, dict[str, Any]], tmp_path: Path
    ) -> None:
        root, evidence = repo
        evidence["parent_confirmation"]["by"] = evidence["author"]
        artifacts = tmp_path / "draft"
        _copy_outputs(root, artifacts)
        errors = _draft_errors(root, evidence, artifacts)
        assert any("cannot confirm their own" in e for e in errors), errors


class TestDraftRoots:
    def test_draft_reads_outputs_from_the_evidence_root_and_git_from_the_repository_root(
        self, repo: tuple[Path, dict[str, Any]], tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root, evidence = repo
        artifacts = tmp_path / "draft"
        _copy_outputs(root, artifacts)
        for text in (root / "docs/proof/dod").glob("*.txt"):
            text.unlink()
        path = root / "docs/proof/dod/gate.json"
        path.write_text(json.dumps(evidence), encoding="utf-8")
        code = check_dod.main(
            ["--draft", "--evidence-root", str(artifacts), "--root", str(root), str(path)]
        )
        assert code == 0
        assert "DRAFT OK" in capsys.readouterr().out

    def test_draft_is_refused_in_the_wrong_shapes(
        self, repo: tuple[Path, dict[str, Any]], tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root, evidence = repo
        artifacts = tmp_path / "draft"
        path = root / "docs/proof/dod/gate.json"
        path.write_text(json.dumps(evidence), encoding="utf-8")
        for argv in (
            ["--draft", "--all", "--evidence-root", str(artifacts)],
            ["--draft", str(path)],
            ["--draft", "--root", str(root), "--evidence-root", str(root / "nested"), str(path)],
            ["--evidence-root", str(artifacts), str(path)],
        ):
            with pytest.raises(SystemExit) as excinfo:
                check_dod.main(argv)
            assert excinfo.value.code == 2
        assert capsys.readouterr().err

    def test_ci_does_not_use_draft_mode(self) -> None:
        text = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        assert "--draft" not in text

    def test_strict_mode_is_unchanged(
        self, repo: tuple[Path, dict[str, Any]], tmp_path: Path
    ) -> None:
        root, evidence = repo
        artifacts = tmp_path / "draft"
        _copy_outputs(root, artifacts)
        del evidence["parent_confirmation"]
        errors = _draft_errors(root, evidence, artifacts, draft=False)
        assert any("parent_confirmation" in e for e in errors), errors
