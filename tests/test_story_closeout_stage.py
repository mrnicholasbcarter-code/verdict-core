from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from verdict.closeout import declaration, execute, identity
from verdict.story_lifecycle import closeout_stage
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.machine import StoryEvent

STORY = "issue-1437-observer"
PR_URL = "https://github.com/acme/widgets/pull/1437"


def _declaration() -> Any:
    return SimpleNamespace(story=STORY, pr=1437)


def _setup_observer(
    monkeypatch: pytest.MonkeyPatch, root: Path, *, spawn_result: Any = None
) -> list[tuple[str, list[str], dict[str, Any]]]:
    evidence = root / "docs" / "proof" / "dod" / f"{STORY}.json"
    evidence.parent.mkdir(parents=True, exist_ok=True)
    evidence.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(
        declaration,
        "load_declarations",
        lambda _directory: [SimpleNamespace(declaration=_declaration())],
    )
    monkeypatch.setattr(identity, "check_installed_main", lambda *_args, **_kwargs: object())
    calls: list[tuple[str, list[str], dict[str, Any]]] = []

    def spawn(kind: str, argv: list[str], **kwargs: Any) -> Any:
        calls.append((kind, argv, kwargs))
        return spawn_result or SimpleNamespace(failure=None, exit_code=0, output="")

    monkeypatch.setattr(execute, "spawn", spawn)
    return calls


def _port(monkeypatch: pytest.MonkeyPatch, root: Path) -> Any:
    monkeypatch.setattr(
        closeout_stage, "_fresh_approval", lambda *_args, **_kwargs: (object(), None)
    )
    run_dir = root / "runs" / "story-id"
    monkeypatch.setattr(closeout_stage, "_reserved_run_dir", lambda *_args: run_dir)
    monkeypatch.setattr(
        closeout_stage,
        "read_delivery_record",
        lambda _path: SimpleNamespace(run_id="story-id", pr_url=PR_URL),
    )
    return closeout_stage.make_closeout_port(root=root, home=root / "home", issue=1437)


MERGE = {"head": "a" * 40, "merge_commit": "b" * 40}
OLD_MERGE = MERGE | {"repository": "Acme/widgets", "pr_number": 1437}


def _ctx(
    root: Path,
    *,
    waited_for: str = PR_URL,
    merged: dict[str, Any] | None = None,
    late: bool = True,
    accepted: bool = True,
    named: dict[str, Any] | None = None,
    ready_head: str = "a" * 40,
    superseded: dict[str, Any] | None = None,
    repository: str = "acme/widgets",
) -> Any:
    ledger = StageLedger(root / "lifecycle", "story-id")
    waited = {"event": "merge_wait_started", "evidence": {"pr_url": waited_for, "head": ready_head}}
    rows = [("transition", waited), ("merge_observed", merged or MERGE | {"pr_url": PR_URL})]
    if superseded:
        rows.insert(1, ("merge_observed", superseded))
    for kind, fields in rows if late else reversed(rows):
        ledger.append(kind, fields, fence=1)
    if accepted:
        merge = {key: value for key, value in rows[-1][1].items() if key != "pr_url"}
        merge = merge if named is None else named
        ledger.append("transition", {"event": "merge_observed", "merge": merge}, fence=1)
    story = SimpleNamespace(repository=repository)
    return SimpleNamespace(story_id="story-id", ledger=ledger, identity=story)


@pytest.mark.parametrize(
    "history",
    [
        {"waited_for": PR_URL + "0"},
        {"merged": MERGE | {"pr_url": PR_URL + "0"}},
        {"merged": OLD_MERGE | {"pr_number": 14370}},
        {"merged": OLD_MERGE | {"repository": "acme/other"}},
        {"merged": MERGE | {"repository": "acme/widgets"}},
        {"merged": OLD_MERGE, "repository": "acme/other"},
        {"merged": OLD_MERGE | {"repository": "acme/other"}, "repository": "acme/other"},
        {"late": False},
        {"accepted": False},
        {"named": {}},
        {"named": {"merge_commit": MERGE["merge_commit"]}},
        {"ready_head": "c" * 40},
        {"named": MERGE | {"head": "c" * 40}},
        {"named": MERGE | {"merge_commit": "c" * 40}},
        {"merged": OLD_MERGE, "named": OLD_MERGE | {"pr_number": 14370}},
    ],
)
def test_closeout_refuses_evidence_for_another_pull_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, history: dict[str, Any]
) -> None:
    """The accepted merge was of another pull request, or its identity cannot be shown."""
    root = tmp_path / "repo"
    root.mkdir()
    calls = _setup_observer(monkeypatch, root)
    result = _port(monkeypatch, root)(_ctx(root, **history))
    assert result is not None and result.event is StoryEvent.BLOCK
    assert result.evidence["reason"] == "evidence_missing"
    assert calls == []


def test_closeout_passed_emits_checked_evidence_and_does_not_mutate_closeout_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    calls = _setup_observer(monkeypatch, root)
    closeout_home = tmp_path / "verdict-home" / "closeout"
    ledger_file = closeout_home / STORY / "ledger.jsonl"
    ledger_file.parent.mkdir(parents=True)
    ledger_file.write_bytes(b"unchanged ledger\n")
    original_ledger = ledger_file.read_bytes()
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "verdict-home"))

    result = _port(monkeypatch, root)(_ctx(root))

    assert result is not None and result.event is StoryEvent.CLOSEOUT_PASSED
    assert result.evidence["status"] == "passed"
    assert result.evidence["evidence"] == str(root / "docs/proof/dod" / f"{STORY}.json")
    assert result.evidence["dod_check"] is True
    assert calls[0][0:2] == ("check_dod", [f"docs/proof/dod/{STORY}.json"])
    assert calls[0][2]["timeout"] == 120
    assert ledger_file.read_bytes() == original_ledger


@pytest.mark.parametrize(
    "history",
    [
        pytest.param({"merged": OLD_MERGE}, id="only-row"),
        # A takeover observed the merge again, and the transition accepted that row.
        pytest.param({"superseded": OLD_MERGE | {"merge_commit": "c" * 40}}, id="superseded"),
    ],
)
def test_closeout_accepts_a_merge_after_an_older_release_recorded_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, history: dict[str, Any]
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    _setup_observer(monkeypatch, root)
    result = _port(monkeypatch, root)(_ctx(root, **history))
    assert result is not None and result.event is StoryEvent.CLOSEOUT_PASSED


def test_nonzero_check_dod_stays_in_closeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    _setup_observer(
        monkeypatch,
        root,
        spawn_result=SimpleNamespace(failure=None, exit_code=1, output="NOT DONE: draft evidence"),
    )

    observed = closeout_stage._observe_closeout(PR_URL, root=root, deps={})

    assert observed == {"status": "awaiting_proof", "reason": "check_dod_failed"}


def test_missing_evidence_stays_in_closeout_without_spawning_checker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setattr(
        declaration,
        "load_declarations",
        lambda _directory: [SimpleNamespace(declaration=_declaration())],
    )
    monkeypatch.setattr(identity, "check_installed_main", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(execute, "spawn", lambda *_args, **_kwargs: pytest.fail("unexpected spawn"))

    observed = closeout_stage._observe_closeout(PR_URL, root=root, deps={})

    assert observed == {"status": "awaiting_proof", "reason": "evidence_missing"}


@pytest.mark.parametrize("reason", ["not_installed_main", "installed_main_dirty"])
def test_identity_refusal_stays_in_closeout_without_checking_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setattr(
        declaration,
        "load_declarations",
        lambda _directory: [SimpleNamespace(declaration=_declaration())],
    )

    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise identity.IdentityRefusalError(reason)

    monkeypatch.setattr(identity, "check_installed_main", refuse)
    monkeypatch.setattr(execute, "spawn", lambda *_args, **_kwargs: pytest.fail("unexpected spawn"))

    observed = closeout_stage._observe_closeout(PR_URL, root=root, deps={})

    assert observed == {"status": "waiting_install", "reason": reason}


def test_draft_evidence_is_rejected_by_non_draft_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    calls = _setup_observer(
        monkeypatch,
        root,
        spawn_result=SimpleNamespace(failure=None, exit_code=1, output="DRAFT OK"),
    )

    observed = closeout_stage._observe_closeout(PR_URL, root=root, deps={})

    assert observed == {"status": "awaiting_proof", "reason": "check_dod_failed"}
    assert calls[0][1] == [f"docs/proof/dod/{STORY}.json"]
    assert "--draft" not in calls[0][1]


def test_check_dod_spawn_failure_stays_in_closeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    _setup_observer(
        monkeypatch,
        root,
        spawn_result=SimpleNamespace(failure="timeout", exit_code=None, output=""),
    )

    observed = closeout_stage._observe_closeout(PR_URL, root=root, deps={})

    assert observed == {"status": "awaiting_proof", "reason": "check_dod_failed"}
