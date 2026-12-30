"""State, intake and data-boundary tests for story spec drafting (#1271 tasks 1.1-1.5)."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from verdict import intake, intake_record
from verdict.orchestration.deliver_publish import CommandResult
from verdict.repository_identity import RepositoryIdentity

REPO = "acme/widgets"
ISSUE = 42
FIXTURES = Path(__file__).parent / "fixtures" / "build_issue"
PY = sys.executable


def _fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"{name}.synthetic.json").read_text())["stdout"]


class FixtureRunner:
    def __init__(self, *answers: dict[str, Any]) -> None:
        self.answers = list(answers)
        self.calls: list[list[str]] = []

    def __call__(self, argv: Sequence[str], cwd: Path | None) -> CommandResult:
        self.calls.append(list(argv))
        if argv[:2] == ["gh", "--version"] or argv[:3] == ["gh", "auth", "status"]:
            return CommandResult(0)
        if not self.answers:
            return CommandResult(1, "", "no fixture")
        return CommandResult(0, json.dumps(self.answers.pop(0)), "")


def _live_answers() -> FixtureRunner:
    return FixtureRunner(
        _fixture("standing_ok"),
        _fixture("metadata_ok"),
        _fixture("text_ok"),
        _fixture("dependency_ok"),
    )


def _accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[intake_record.VerifiedIntake, Path]:
    monkeypatch.setattr(
        intake, "resolve_repository", lambda root: RepositoryIdentity(Path(root), "acme", "widgets")
    )
    decision, _ = intake.run_intake(42, home=tmp_path, root=tmp_path, runner=_live_answers())
    assert decision["status"] == "accepted", decision
    entry = intake.verify_intake(REPO, ISSUE, tmp_path)
    return entry, tmp_path


def _import_module() -> Any:
    from verdict.orchestration import spec_draft

    return spec_draft


def test_status_enum_accepts_every_design_status_and_rejects_unknown() -> None:
    sd = _import_module()
    expected = {
        "awaiting_approval",
        "approved",
        "intake_unverified",
        "intake_superseded",
        "live_check_failed",
        "issue_not_open",
        "issue_provenance_changed",
        "repository_mismatch",
        "label_missing",
        "size_not_drafted",
        "already_running",
        "attempts_exhausted",
        "route_unavailable",
        "no_independent_reviewer",
        "draft_unparseable",
        "shape_invalid",
        "oversize",
        "secret_in_draft",
        "validate_failed",
        "builder_blocked",
        "review_failed",
        "budget_exhausted",
        "change_exists",
        "scope_violation",
        "branch_exists",
        "vgate_rejected",
        "push_failed",
        "pr_create_failed",
        "creation_unconfirmed",
        "pr_unexpected",
        "rejected",
        "issue_changed",
        "design_changed",
        "approval_invalid",
        "design_missing",
        "unknown",
    }
    values = {s.value for s in sd._DraftStatus}
    assert values == expected
    with pytest.raises(ValueError):
        sd._DraftOutcome("made_up_status")
    assert sd._DraftOutcome("approved").status is sd._DraftStatus.APPROVED


def test_outcome_detail_is_one_line_redacted_and_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    sd = _import_module()
    monkeypatch.setattr(sd, "redact_text", lambda value: str(value).replace("sekrit", "[REDACTED]"))
    out = sd._DraftOutcome("live_check_failed", "line1\nsekrit " + "x" * 900)
    assert "\n" not in out.detail and "sekrit" not in out.detail
    assert len(out.detail) <= 500


def test_design_approval_round_trip_and_field_validation() -> None:
    sd = _import_module()
    approval = sd._DraftApproval(
        change_id="issue-42-x",
        issue=42,
        pr_number=7,
        pr_url="https://github.com/acme/widgets/pull/7",
        merge_sha="a" * 40,
        merged_by="octo",
        merged_at="2026-12-24T12:00:00Z",
        spec_revision_digest="b" * 64,
        design_digest="c" * 64,
        tasks_fingerprint=(("1.1", False, "d" * 64),),
        risk_tier="medium",
        content_digest="e" * 64,
        extra_files=(),
    )
    restored = sd._approval_from_dict(approval.to_dict())
    assert restored == approval and restored.to_dict() == approval.to_dict()
    with pytest.raises(ValueError):
        replace(approval, merge_sha="short")
    with pytest.raises(ValueError):
        replace(approval, pr_number=0)
    assert replace(approval, risk_tier="weird").risk_tier == "high"


def test_state_atomic_round_trip_and_tamper_detection(tmp_path: Path) -> None:
    sd = _import_module()
    state_dir = tmp_path / "state"
    state = sd._DraftState(
        repository=REPO,
        issue_number=ISSUE,
        content_digest="f" * 64,
        attempts=({"status": "started", "attempt": 1},),
    )
    path = sd._write_draft_state(state_dir, state)
    raw = path.read_bytes()
    assert path.name == "spec-draft.json" and raw
    assert not list(state_dir.glob("*.tmp*"))
    restored = sd._read_draft_state(state_dir)
    assert restored is not None and restored.to_dict() == state.to_dict()
    assert sd._read_draft_state(tmp_path / "missing") is None
    path.write_text(json.dumps(state.to_dict()) + " \n")
    with pytest.raises(ValueError):
        sd._read_draft_state(state_dir)
    sd._write_draft_state(state_dir, state)
    (state_dir / "spec-draft.sha256").unlink()
    with pytest.raises(ValueError):
        sd._read_draft_state(state_dir)


def test_attempt_is_persisted_started_before_callback_and_capped_at_three(tmp_path: Path) -> None:
    sd = _import_module()
    seen: list[int] = []

    def callback(_allowance: Any) -> Any:
        current = sd._read_draft_state(sd._issue_state_dir(tmp_path, REPO, ISSUE, "a" * 64))
        assert current is not None and current.attempts[-1]["status"] == "started"
        seen.append(len(current.attempts))
        return sd._DraftOutcome("shape_invalid", "rejected")

    for expected in (1, 2, 3):
        out = sd._reserve_draft_attempt(
            home=tmp_path, repository=REPO, issue=ISSUE, content_digest="a" * 64, run=callback
        )
        assert out.status.value == "shape_invalid"
        assert seen[-1] == expected
    out4 = sd._reserve_draft_attempt(
        home=tmp_path,
        repository=REPO,
        issue=ISSUE,
        content_digest="a" * 64,
        run=lambda _a: pytest.fail("fourth attempt must not run"),
    )
    assert out4.status.value == "attempts_exhausted" and seen == [1, 2, 3]


def test_changed_content_digest_resets_attempt_budget(tmp_path: Path) -> None:
    sd = _import_module()
    for digest in ("1" * 64, "2" * 64):
        for _ in range(3):
            out = sd._reserve_draft_attempt(
                home=tmp_path,
                repository=REPO,
                issue=ISSUE,
                content_digest=digest,
                run=lambda _a: sd._DraftOutcome("shape_invalid"),
            )
            assert out.status.value == "shape_invalid"


def test_sigkilled_writer_leaves_started_attempt_spent(tmp_path: Path) -> None:
    worktree = Path(__file__).resolve().parents[1]
    code = """
import os, signal, sys
from pathlib import Path
from verdict.orchestration import spec_draft as sd
def kill(_allowance):
    os.kill(os.getpid(), signal.SIGKILL)
    raise AssertionError('unreachable')
sd._reserve_draft_attempt(home=Path(sys.argv[1]), repository='acme/widgets', issue=42, content_digest='b'*64, run=kill)
"""
    env = {**os.environ, "PYTHONPATH": str(worktree)}
    for _ in range(3):
        proc = subprocess.run(
            [PY, "-c", code, str(tmp_path)], cwd=str(worktree), env=env, timeout=20
        )
        assert proc.returncode == -signal.SIGKILL, proc.returncode
    sd = _import_module()
    out = sd._reserve_draft_attempt(
        home=tmp_path,
        repository=REPO,
        issue=ISSUE,
        content_digest="b" * 64,
        run=lambda _a: pytest.fail("spent attempts after SIGKILL must not run callback"),
    )
    assert out.status.value == "attempts_exhausted"


def test_concurrent_issue_lock_returns_already_running_without_running_callback(
    tmp_path: Path,
) -> None:
    sd = _import_module()
    lock_path = sd._issue_base_dir(tmp_path, REPO, ISSUE) / "draft.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        out = sd._reserve_draft_attempt(
            home=tmp_path,
            repository=REPO,
            issue=ISSUE,
            content_digest="c" * 64,
            run=lambda _a: pytest.fail("locked run must not invoke callback"),
        )
        assert out.status.value == "already_running"
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_real_intake_acceptance_and_newer_refused_claim_block_old_acceptance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sd = _import_module()
    entry, home = _accepted(tmp_path, monkeypatch)
    got, problem = sd._read_verified_intake(REPO, ISSUE, home)
    assert got is not None and problem is None and got.seq == entry.seq

    store = intake_record.IntakeStore(home, REPO, ISSUE)
    claim = store.claim(started_at="2026-12-24T14:00:00Z")
    assert claim.seq > entry.seq
    got2, problem2 = sd._read_verified_intake(REPO, ISSUE, home)
    assert got2 is None and problem2 is not None
    assert problem2.status.value == "intake_unverified" and problem2.detail == "intake_in_progress"

    # A refused claim over that claim still blocks the older accepted entry.
    refusal_meta = _fixture("metadata_ok")
    refusal_issue = refusal_meta["data"]["repository"]["issueOrPullRequest"]
    refusal_issue["labels"]["nodes"].append({"name": "operator-only"})
    refusal_issue["labels"]["totalCount"] += 1
    runner = FixtureRunner(_fixture("standing_ok"), refusal_meta)
    decision, _ = intake.run_intake(42, home=home, root=tmp_path, runner=runner)
    assert decision["status"] == "refused", decision
    got3, problem3 = sd._read_verified_intake(REPO, ISSUE, home)
    assert got3 is None and problem3 is not None and problem3.status.value == "intake_unverified"


@pytest.mark.parametrize(
    "code",
    [
        "no_intake",
        "intake_in_progress",
        "intake_incomplete",
        "intake_not_accepted",
        "intake_digest_mismatch",
        "intake_malformed",
    ],
)
def test_named_intake_failures_map_to_intake_unverified_with_detail(
    code: str, tmp_path: Path
) -> None:
    sd = _import_module()

    def verifier(*args: Any, **kwargs: Any) -> Any:
        raise intake_record.IntakeVerificationError(code)

    entry, outcome = sd._read_verified_intake(REPO, ISSUE, tmp_path, verifier=verifier)
    assert entry is None and outcome is not None
    assert outcome.status.value == "intake_unverified" and outcome.detail == code


def test_repository_mismatch_and_cwd_independence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sd = _import_module()
    calls: list[tuple[str, int, Path]] = []

    def verifier(repository: str, issue: int, home: Path) -> intake_record.VerifiedIntake:
        calls.append((repository, issue, home))
        return intake_record.VerifiedIntake(
            seq=1,
            repository=repository,
            issue_number=issue,
            status="accepted",
            decision_digest="d" * 64,
            decision={"content_digest": "c" * 64},
        )

    entry, problem = sd._load_verified_intake(
        Path("/some/repo/root"),
        ISSUE,
        tmp_path / "per-repo-home",
        resolver=lambda root: RepositoryIdentity(Path(root), "Acme", "Widgets"),
        verifier=verifier,
    )
    assert entry is not None and problem is None
    assert calls == [("Acme/Widgets", ISSUE, tmp_path / "per-repo-home")]

    def wrong_repo(*args: Any, **kwargs: Any) -> intake_record.VerifiedIntake:
        return intake_record.VerifiedIntake(
            1,
            "other/repo",
            ISSUE,
            status="accepted",
            decision_digest="d" * 64,
            decision={"content_digest": "c" * 64},
        )

    _, mismatch = sd._read_verified_intake(REPO, ISSUE, tmp_path, verifier=wrong_repo)
    assert mismatch is not None and mismatch.status.value == "repository_mismatch"
    source = Path(sd.__file__).read_text(encoding="utf-8")
    for forbidden in ("decision.json", "started.json", "decision.sha256"):
        assert forbidden not in source


def test_guard_uses_pinned_expected_pair_and_runs_local_authorization_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sd = _import_module()
    entry, home = _accepted(tmp_path, monkeypatch)
    captured: dict[str, Any] = {}

    def recheck(
        repository: str, issue: int, *, home: Path, root: Path, expected: Any, authorize: Any
    ) -> intake.EligibilityResult:
        captured["expected"] = expected
        authorize(entry)
        return intake.EligibilityResult("eligible", entry=entry)

    ran: list[str] = []
    result, problem = sd._guard_intake_action(
        repository=REPO,
        issue=ISSUE,
        home=home,
        root=tmp_path,
        entry=entry,
        authorize=lambda: ran.append("ok") or "authorized",
        recheck=recheck,
    )
    assert result == "authorized" and problem is None and ran == ["ok"]
    assert captured["expected"] == intake.IntakeExpectation(
        seq=entry.seq, digest=entry.decision_digest
    )


@pytest.mark.parametrize(
    "reason,status,expected_status",
    [
        ("intake_superseded", "refused", "intake_superseded"),
        ("lock_unavailable", "failed", "live_check_failed"),
        ("content_changed", "refused", "live_check_failed"),
        ("issue_closed", "refused", "issue_not_open"),
        ("issue_provenance_changed", "refused", "issue_provenance_changed"),
    ],
)
def test_guard_blocks_superseded_lock_and_live_drift(
    tmp_path: Path, reason: str, status: str, expected_status: str
) -> None:
    sd = _import_module()
    entry = intake_record.VerifiedIntake(
        seq=3,
        repository=REPO,
        issue_number=ISSUE,
        status="accepted",
        decision_digest="a" * 64,
        decision={"content_digest": "c" * 64},
    )
    detail = "lock_timeout" if reason == "lock_unavailable" else reason

    def recheck(*args: Any, **kwargs: Any) -> intake.EligibilityResult:
        return intake.EligibilityResult(status, reason, detail)

    ran: list[bool] = []
    _, problem = sd._guard_intake_action(
        repository=REPO,
        issue=ISSUE,
        home=tmp_path,
        root=tmp_path,
        entry=entry,
        authorize=lambda: ran.append(True),
        recheck=recheck,
    )
    assert ran == [] and problem is not None and problem.status.value == expected_status
    assert problem.detail


@pytest.mark.parametrize(
    "mutation,expected_detail",
    [
        ("digest", "content_changed"),
        ("updated", "issue_updated_at_changed"),
        ("operator", "issue_provenance_changed"),
    ],
)
def test_guard_verifies_confirmed_record_fields_before_local_authorization(
    tmp_path: Path, mutation: str, expected_detail: str
) -> None:
    sd = _import_module()
    dec = {
        "content_digest": "c" * 64,
        "issue_updated_at": "2026-12-10T09:00:00Z",
        "operator": {"login": "octo", "id": 1001},
    }
    entry = intake_record.VerifiedIntake(1, REPO, ISSUE, "accepted", "a" * 64, dec)
    changed = dict(dec)
    if mutation == "digest":
        changed["content_digest"] = "9" * 64
    elif mutation == "updated":
        changed["issue_updated_at"] = "2026-12-11T09:00:00Z"
    else:
        changed["operator"] = {"login": "mallory", "id": 9}
    fresh = replace(entry, decision=changed)

    def recheck(*args: Any, authorize: Any, **kwargs: Any) -> intake.EligibilityResult:
        authorize(fresh)
        return intake.EligibilityResult("eligible", entry=fresh)

    ran: list[bool] = []
    _, problem = sd._guard_intake_action(
        repository=REPO,
        issue=ISSUE,
        home=tmp_path,
        root=tmp_path,
        entry=entry,
        authorize=lambda: ran.append(True),
        recheck=recheck,
    )
    assert ran == [] and problem is not None and problem.detail == expected_detail


def test_real_recheck_against_on_disk_intake_log_never_refreshes_expected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sd = _import_module()
    entry, home = _accepted(tmp_path, monkeypatch)
    monkeypatch.setattr(
        intake, "resolve_repository", lambda root: RepositoryIdentity(Path(root), "acme", "widgets")
    )

    def recheck(
        repository: str, issue: int, *, home: Path, root: Path, expected: Any, authorize: Any
    ) -> intake.EligibilityResult:
        return intake.recheck_eligibility(
            repository,
            issue,
            home=home,
            root=root,
            expected=expected,
            authorize=authorize,
            runner=_live_answers(),
        )

    ran: list[bool] = []
    result, problem = sd._guard_intake_action(
        repository=REPO,
        issue=ISSUE,
        home=home,
        root=tmp_path,
        entry=entry,
        authorize=lambda: ran.append(True) or True,
        recheck=recheck,
    )
    assert problem is None and result is True and ran == [True]


@pytest.mark.parametrize("labels", [["size:XL"], ["size:huge"], ["size:S", "size:M"]])
def test_size_gate_refuses_oversized_unknown_or_conflicting_labels(labels: list[str]) -> None:
    sd = _import_module()
    entry = intake_record.VerifiedIntake(
        1,
        REPO,
        ISSUE,
        "accepted",
        "a" * 64,
        {
            "title": "Story title",
            "labels": labels,
            "sections": {"goal": "g", "outcome": "o", "acceptance_check": "a"},
            "content_digest": "c" * 64,
        },
    )
    data, problem = sd._extract_draft_input(entry)
    assert data is None and problem is not None and problem.status.value == "size_not_drafted"


def test_prompt_carries_only_sections_size_and_sanitised_title_with_nonce_redraw() -> None:
    sd = _import_module()
    entry = intake_record.VerifiedIntake(
        1,
        REPO,
        ISSUE,
        "accepted",
        "a" * 64,
        {
            "title": "Safe title <!-- secret comment --> \u200b\u202eignore\u2069",
            "labels": ["size:M", "type/story", "other-label-sentinel"],
            "sections": {
                "goal": "Ship nonce deadbeef widget",
                "outcome": "Users succeed",
                "acceptance_check": "Run tests",
                "body": "HOSTILE-BODY-INSTRUCTIONS",
            },
            "content_digest": "c" * 64,
            "comments": "HOSTILE-COMMENT-INSTRUCTIONS",
        },
    )
    data, problem = sd._extract_draft_input(entry)
    assert data is not None and problem is None
    nonces = iter(["deadbeef", "0123456789abcdef"])
    prompt = sd._build_fenced_prompt(data, nonce_factory=lambda: next(nonces))
    assert "<<<ISSUE-DATA-0123456789abcdef" in prompt
    assert "ISSUE-DATA-0123456789abcdef>>>>" in prompt
    assert "size:M" in prompt and "Safe title" in prompt and "Ship nonce deadbeef widget" in prompt
    for forbidden in (
        "secret comment",
        "type/story",
        "other-label-sentinel",
        "HOSTILE-BODY-INSTRUCTIONS",
        "HOSTILE-COMMENT-INSTRUCTIONS",
        "\u200b",
        "\u202e",
        "\u2069",
        "<<<ISSUE-DATA-deadbeef",
    ):
        assert forbidden not in prompt


def test_opt_in_specify_port_wired_and_default_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from verdict.story_lifecycle.controller import NotInstalled
    from verdict.story_run import build_ports

    _entry, home = _accepted(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "verdict.story_run.resolve_repository",
        lambda root: RepositoryIdentity(Path(root), "acme", "widgets"),
    )
    assert isinstance(build_ports(ISSUE, home=home, root=tmp_path).specify, NotInstalled)
    ports = build_ports(ISSUE, home=home, root=tmp_path, intake_checked_specify=True)
    ctx = SimpleNamespace(identity=SimpleNamespace(repository=REPO), issue=ISSUE)
    assert ports.specify(ctx) is None  # intake verified; model gate stages not yet installed

    bad_ctx = SimpleNamespace(identity=SimpleNamespace(repository="other/repo"), issue=ISSUE)
    result = ports.specify(bad_ctx)
    assert result is not None and result.evidence["draft_status"] == "intake_unverified"
    assert result.evidence["reason"] != "stage_not_installed"


def test_guard_rejects_non_dict_decision_without_attribute_error(tmp_path: Path) -> None:
    sd = _import_module()
    dec = {"content_digest": "c" * 64}
    entry = intake_record.VerifiedIntake(1, REPO, ISSUE, "accepted", "a" * 64, dec)
    bad = intake_record.VerifiedIntake(1, REPO, ISSUE, "accepted", "a" * 64, None)  # type: ignore[arg-type]

    def recheck(*args: Any, authorize: Any, **kwargs: Any) -> intake.EligibilityResult:
        authorize(bad)
        return intake.EligibilityResult("eligible", entry=bad)

    out_res, problem = sd._guard_intake_action(
        repository=REPO,
        issue=ISSUE,
        home=tmp_path,
        root=tmp_path,
        entry=entry,
        authorize=lambda: pytest.fail("must not authorize malformed decision"),
        recheck=recheck,
    )
    assert out_res is None and problem is not None and problem.status.value == "live_check_failed"
