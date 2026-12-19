"""Build-issue orchestration persists only the decision permitted by its tier."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from verdict import intake, intake_record
from verdict.orchestration.deliver_publish import CommandResult
from verdict.repository_identity import RepositoryIdentity

REPO = "acme/widgets"
FIXTURES = Path(__file__).parent / "fixtures" / "build_issue"


class FixtureRunner:
    def __init__(self, *answers: dict[str, Any], auth: bool = True, on_call=None) -> None:
        self.answers = list(answers)
        self.auth = auth
        self.calls: list[list[str]] = []
        self.on_call = on_call

    def __call__(self, argv: Sequence[str], cwd: Path | None) -> CommandResult:
        self.calls.append(list(argv))
        if self.on_call is not None:
            self.on_call(argv)
        if argv[:2] == ["gh", "--version"]:
            return CommandResult(0)
        if argv[:3] == ["gh", "auth", "status"]:
            return CommandResult(0 if self.auth else 1, "", "not logged in")
        assert argv[:3] == ["gh", "api", "graphql"]
        answer = self.answers.pop(0)
        return CommandResult(0, json.dumps(answer), "")


def fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"{name}.synthetic.json").read_text())["stdout"]


def install_fake_resolver(monkeypatch: pytest.MonkeyPatch, repository: str = REPO) -> None:
    owner, name = repository.split("/")
    monkeypatch.setattr(
        intake, "resolve_repository", lambda root: RepositoryIdentity(root, owner, name)
    )


def test_run_intake_claims_before_auth_and_writes_complete_failed_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_resolver(monkeypatch)
    store = intake_record.IntakeStore(tmp_path, REPO, 42)
    observed: list[bool] = []

    def on_call(argv: Sequence[str]) -> None:
        if argv[:2] == ["gh", "--version"]:
            observed.append((store.log_dir / "000001" / "started.json").is_file())

    runner = FixtureRunner(auth=False, on_call=on_call)
    decision, record_path = intake.run_intake(42, home=tmp_path, root=tmp_path, runner=runner)
    assert observed == [True]
    assert decision["status"] == "failed"
    assert decision["failure"]["code"] == "gh_unauthenticated"
    assert record_path == store.log_dir / "000001"
    assert store.entries()[-1].status == "failed"


def test_accepted_intake_records_only_sanitised_fields_and_verifies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_resolver(monkeypatch)
    runner = FixtureRunner(
        fixture("standing_ok"), fixture("metadata_ok"), fixture("text_ok"), fixture("dependency_ok")
    )
    decision, record_path = intake.run_intake(42, home=tmp_path, root=tmp_path, runner=runner)
    assert decision["status"] == "accepted"
    assert decision["untrusted"] is True
    assert decision["title"] == "Add the widget"
    assert decision["sections"]["goal"] == "Add the widget."
    assert decision["content_digest"] == intake_record.decision_digest(decision["sections"])
    assert len(runner.calls) == 6  # gh version, auth status, then four fixed reads
    persisted = json.loads((record_path / "decision.json").read_text())
    assert persisted == {k: v for k, v in decision.items() if k != "record_path"}
    verified = intake.verify_intake(REPO, 42, tmp_path)
    assert verified.status == "accepted"
    assert verified.decision["sections"] == decision["sections"]


def test_acceptance_readback_failure_warns_without_reversing_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_resolver(monkeypatch)
    runner = FixtureRunner(
        fixture("standing_ok"), fixture("metadata_ok"), fixture("text_ok"), fixture("dependency_ok")
    )

    def fail_readback(repository, issue, home, *, expected_seq):
        assert (repository, issue, home, expected_seq) == (REPO, 42, tmp_path, 1)
        raise intake_record.IntakeVerificationError("intake_incomplete")

    monkeypatch.setattr(intake, "verify_intake", fail_readback)
    with pytest.warns(RuntimeWarning, match="intake_incomplete"):
        decision, _ = intake.run_intake(42, home=tmp_path, root=tmp_path, runner=runner)
    assert decision["status"] == "accepted"
    assert intake_record.IntakeStore(tmp_path, REPO, 42).verify_intake().seq == 1


def test_recheck_proof_reports_only_status_and_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from scripts import recheck_intake

    install_fake_resolver(monkeypatch)
    monkeypatch.setattr(recheck_intake, "resolve_repository", intake.resolve_repository)
    monkeypatch.setattr(recheck_intake, "verdict_home", lambda: tmp_path)
    monkeypatch.chdir(tmp_path)
    runner = FixtureRunner(
        fixture("standing_ok"), fixture("metadata_ok"), fixture("text_ok"), fixture("dependency_ok")
    )
    intake.run_intake(42, home=tmp_path, root=tmp_path, runner=runner)
    entry = intake.verify_intake(REPO, 42, tmp_path)
    fresh = FixtureRunner(
        fixture("standing_ok"), fixture("metadata_ok"), fixture("text_ok"), fixture("dependency_ok")
    )
    monkeypatch.setattr(intake, "_run_command", fresh)
    assert recheck_intake.main(["42", "1", entry.decision_digest]) == 0
    assert json.loads(capsys.readouterr().out) == {"status": "eligible", "reason": None}
    assert recheck_intake.main(["42", "2", entry.decision_digest]) == 3
    assert json.loads(capsys.readouterr().out) == {
        "status": "refused",
        "reason": "intake_superseded",
    }
    assert len(fresh.calls) == 6
    assert len(intake_record.IntakeStore(tmp_path, REPO, 42).entries()) == 1


def test_refused_intake_never_persists_issue_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_resolver(monkeypatch)
    metadata = fixture("metadata_ok")
    issue = metadata["data"]["repository"]["issueOrPullRequest"]
    issue["labels"]["nodes"].append({"name": "operator-only"})
    issue["labels"]["totalCount"] += 1
    runner = FixtureRunner(fixture("standing_ok"), metadata)
    decision, record_path = intake.run_intake(42, home=tmp_path, root=tmp_path, runner=runner)
    assert decision["status"] == "refused"
    assert decision["reasons"] == ["operator_only"]
    assert "title" not in decision and "sections" not in decision
    assert len(runner.calls) == 4  # no text query after a tier-two refusal
    serialized = (record_path / "decision.json").read_text()
    assert "Add the widget" not in serialized
    assert "## Goal" not in serialized


def test_invalid_request_and_unknown_repository_write_no_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = FixtureRunner()
    decision, record_path = intake.run_intake(0, home=tmp_path, root=tmp_path, runner=runner)
    assert decision["status"] == "refused"
    assert decision["reasons"] == ["invalid_request"]
    assert record_path is None and runner.calls == []

    monkeypatch.setattr(
        intake, "resolve_repository", lambda _root: (_ for _ in ()).throw(ValueError())
    )
    decision, record_path = intake.run_intake(42, home=tmp_path, root=tmp_path, runner=runner)
    assert decision["reason"] == "repository_unknown"
    assert record_path is None and runner.calls == []


def test_same_intake_identity_from_subdirectory_and_linked_worktree(tmp_path: Path) -> None:
    repo = tmp_path / "checkout"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", f"https://github.com/{REPO}.git"], cwd=repo, check=True
    )
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True)
    (repo / "tracked").write_text("test\n")
    subprocess.run(["git", "add", "tracked"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=repo, check=True)
    linked = tmp_path / "linked"
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(linked), "HEAD"], cwd=repo, check=True
    )
    subdir = repo / "nested" / "src"
    subdir.mkdir(parents=True)
    home = tmp_path / "verdict-home"

    def invoke(root: Path) -> dict[str, Any]:
        runner = FixtureRunner(
            fixture("standing_ok"),
            fixture("metadata_ok"),
            fixture("text_ok"),
            fixture("dependency_ok"),
        )
        decision, _path = intake.run_intake(42, home=home, root=root, runner=runner)
        assert runner.calls
        return decision

    from_subdir = invoke(subdir)
    from_worktree = invoke(linked)
    assert from_subdir["repository"] == from_worktree["repository"] == REPO
    assert from_subdir["status"] == from_worktree["status"] == "accepted"
    assert from_subdir["seq"] == 1 and from_worktree["seq"] == 2
    assert (home / "intake" / REPO.replace("/", "__") / "issue-42" / "000002").is_dir()


def test_unauthorized_record_contains_operator_but_no_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_resolver(monkeypatch)
    standing = fixture("standing_ok")
    standing["data"]["repository"]["viewerPermission"] = "READ"
    runner = FixtureRunner(standing)
    decision, path = intake.run_intake(42, home=tmp_path, root=tmp_path, runner=runner)
    assert decision["status"] == "refused"
    assert decision["reason"] == "operator_not_authorised"
    assert decision["operator"] == {"login": "octo", "id": 1001}
    assert "labels" not in decision and "stripped" not in decision
    assert len(runner.calls) == 3
    assert json.loads((path / "decision.json").read_text()) == {
        key: value for key, value in decision.items() if key != "record_path"
    }


def test_metadata_refusal_records_metadata_without_requesting_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_resolver(monkeypatch)
    metadata = fixture("metadata_ok")
    issue = metadata["data"]["repository"]["issueOrPullRequest"]
    issue["labels"]["nodes"].append({"name": "operator-only"})
    issue["labels"]["totalCount"] += 1
    runner = FixtureRunner(fixture("standing_ok"), metadata)
    decision, _path = intake.run_intake(42, home=tmp_path, root=tmp_path, runner=runner)
    assert decision["status"] == "refused"
    assert decision["operator"] == {"login": "octo", "id": 1001}
    assert decision["labels"] == ["operator-only", "size:M", "type/story"]
    assert "issue_updated_at" in decision and "issue_url" in decision
    assert "stripped" not in decision and len(runner.calls) == 4


def test_dependency_prose_refusal_still_performs_dependency_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_resolver(monkeypatch)
    text = fixture("text_ok")
    issue = text["data"]["repository"]["issueOrPullRequest"]
    issue["body"] = issue["body"] + "\n## Depends on\nPrior story is ready.\n#7\n"
    runner = FixtureRunner(
        fixture("standing_ok"), fixture("metadata_ok"), text, fixture("dependency_ok")
    )
    decision, _path = intake.run_intake(42, home=tmp_path, root=tmp_path, runner=runner)
    assert decision["status"] == "refused"
    assert "dependency_unverifiable" in decision["reasons"]
    assert len(runner.calls) == 6
    assert "dependencies" not in decision


def test_recheck_verifies_expected_acceptance_before_any_network_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_resolver(monkeypatch)
    runner = FixtureRunner()
    authorized: list[bool] = []
    expected = intake.IntakeExpectation(seq=1, digest="a" * 64)
    result = intake.recheck_eligibility(
        REPO,
        42,
        home=tmp_path,
        root=tmp_path,
        expected=expected,
        runner=runner,
        authorize=lambda _: authorized.append(True),
    )
    assert result.status == "refused"
    assert result.reason == "intake_superseded"
    assert result.detail == "no_intake"
    assert runner.calls == []
    assert authorized == []


def test_recheck_runs_live_read_then_authorizes_under_issue_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_resolver(monkeypatch)
    runner = FixtureRunner(
        fixture("standing_ok"), fixture("metadata_ok"), fixture("text_ok"), fixture("dependency_ok")
    )
    decision, path = intake.run_intake(42, home=tmp_path, root=tmp_path, runner=runner)
    digest = (path / "decision.sha256").read_text().strip()
    authorized: list[tuple[str, int]] = []

    def authorize(entry) -> None:
        assert entry.status == "accepted"
        assert entry.seq == decision["seq"]
        authorized.append((entry.repository, entry.issue_number))

    fresh_runner = FixtureRunner(
        fixture("standing_ok"), fixture("metadata_ok"), fixture("text_ok"), fixture("dependency_ok")
    )
    result = intake.recheck_eligibility(
        REPO,
        42,
        home=tmp_path,
        root=tmp_path,
        expected=intake.IntakeExpectation(seq=decision["seq"], digest=digest),
        runner=fresh_runner,
        authorize=authorize,
    )
    assert result.status == "eligible"
    assert result.reason is None
    assert result.entry is not None
    assert authorized == [(REPO, 42)]
    assert len(fresh_runner.calls) == 6
    assert len(list(path.parent.iterdir())) == 2  # only the lock and one decision entry


def test_recheck_does_not_authorize_when_newer_claim_wins_before_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_resolver(monkeypatch)
    accepted_runner = FixtureRunner(
        fixture("standing_ok"), fixture("metadata_ok"), fixture("text_ok"), fixture("dependency_ok")
    )
    decision, path = intake.run_intake(42, home=tmp_path, root=tmp_path, runner=accepted_runner)
    digest = (path / "decision.sha256").read_text().strip()
    authorized: list[bool] = []
    real_lock = intake.IntakeStore.lock
    inserted = False

    def racing_lock(store):
        nonlocal inserted
        if store.issue_number == 42 and not inserted:
            inserted = True
            intake.IntakeStore(tmp_path, REPO, 42).claim(started_at="2026-12-18T12:00:00Z")
        return real_lock(store)

    monkeypatch.setattr(intake.IntakeStore, "lock", racing_lock)
    fresh_runner = FixtureRunner(
        fixture("standing_ok"), fixture("metadata_ok"), fixture("text_ok"), fixture("dependency_ok")
    )
    result = intake.recheck_eligibility(
        REPO,
        42,
        home=tmp_path,
        root=tmp_path,
        expected=intake.IntakeExpectation(decision["seq"], digest),
        runner=fresh_runner,
        authorize=lambda _entry: authorized.append(True),
    )
    assert result.status == "refused"
    assert result.reason == "intake_superseded"
    assert result.detail == "intake_superseded"
    assert authorized == []


def test_recheck_lock_timeout_is_failure_and_never_authorizes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_resolver(monkeypatch)
    initial = FixtureRunner(
        fixture("standing_ok"), fixture("metadata_ok"), fixture("text_ok"), fixture("dependency_ok")
    )
    decision, path = intake.run_intake(42, home=tmp_path, root=tmp_path, runner=initial)
    digest = (path / "decision.sha256").read_text().strip()
    monkeypatch.setattr(
        intake.IntakeStore,
        "lock",
        lambda _store: (_ for _ in ()).throw(
            intake_record.IntakeVerificationError("lock_unavailable")
        ),
    )
    fresh = FixtureRunner(
        fixture("standing_ok"), fixture("metadata_ok"), fixture("text_ok"), fixture("dependency_ok")
    )
    authorized: list[bool] = []
    result = intake.recheck_eligibility(
        REPO,
        42,
        home=tmp_path,
        root=tmp_path,
        expected=intake.IntakeExpectation(decision["seq"], digest),
        runner=fresh,
        authorize=lambda _entry: authorized.append(True),
    )
    assert result.status == "failed" and result.reason == "lock_unavailable"
    assert authorized == []
    assert len(fresh.calls) == 6


def test_recheck_refuses_changed_sections_without_authorizing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_resolver(monkeypatch)
    decision, path = intake.run_intake(
        42,
        home=tmp_path,
        root=tmp_path,
        runner=FixtureRunner(
            fixture("standing_ok"),
            fixture("metadata_ok"),
            fixture("text_ok"),
            fixture("dependency_ok"),
        ),
    )
    digest = (path / "decision.sha256").read_text().strip()
    fresh_text = fixture("text_ok")
    issue = fresh_text["data"]["repository"]["issueOrPullRequest"]
    issue["body"] = issue["body"].replace("Add the widget.", "Change the widget.")
    fresh = FixtureRunner(
        fixture("standing_ok"), fixture("metadata_ok"), fresh_text, fixture("dependency_ok")
    )
    authorized: list[bool] = []
    result = intake.recheck_eligibility(
        REPO,
        42,
        home=tmp_path,
        root=tmp_path,
        expected=intake.IntakeExpectation(decision["seq"], digest),
        runner=fresh,
        authorize=lambda _entry: authorized.append(True),
    )
    assert result.status == "refused" and result.reason == "content_changed"
    assert authorized == []
    assert len(intake.verify_intake(REPO, 42, tmp_path).decision) > 0
    assert len(list(path.parent.glob("[0-9]*"))) == 1


def test_recheck_refuses_reopened_dependency_without_authorizing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_resolver(monkeypatch)
    decision, path = intake.run_intake(
        42,
        home=tmp_path,
        root=tmp_path,
        runner=FixtureRunner(
            fixture("standing_ok"),
            fixture("metadata_ok"),
            fixture("text_ok"),
            fixture("dependency_ok"),
        ),
    )
    digest = (path / "decision.sha256").read_text().strip()
    dependency = fixture("dependency_ok")
    dependency["data"]["repository"]["d0"]["state"] = "OPEN"
    dependency["data"]["repository"]["d0"]["stateReason"] = None
    fresh = FixtureRunner(
        fixture("standing_ok"), fixture("metadata_ok"), fixture("text_ok"), dependency
    )
    authorized: list[bool] = []
    result = intake.recheck_eligibility(
        REPO,
        42,
        home=tmp_path,
        root=tmp_path,
        expected=intake.IntakeExpectation(decision["seq"], digest),
        runner=fresh,
        authorize=lambda _entry: authorized.append(True),
    )
    assert result.status == "refused" and result.reason == "dependency_open"
    assert authorized == []


@pytest.mark.parametrize("seq,digest", [(True, "a" * 64), (0, "a" * 64), (1, "x"), (-1, "0" * 64)])
def test_intake_expectation_rejects_malformed_values(seq: Any, digest: str) -> None:
    with pytest.raises(ValueError):
        intake.IntakeExpectation(seq, digest)


@pytest.mark.parametrize("number", [2**31, 2**40])
def test_out_of_range_request_does_not_claim_or_resolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, number: int
) -> None:
    called: list[bool] = []
    monkeypatch.setattr(intake, "resolve_repository", lambda _root: called.append(True))
    decision, path = intake.run_intake(number, home=tmp_path, root=tmp_path, runner=FixtureRunner())
    assert decision["status"] == "refused"
    assert decision["reason"] == "invalid_request"
    assert path is None and called == []
    assert not (tmp_path / "intake").exists()


def test_recheck_refuses_changed_sanitised_title_without_authorizing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_resolver(monkeypatch)
    decision, path = intake.run_intake(
        42,
        home=tmp_path,
        root=tmp_path,
        runner=FixtureRunner(
            fixture("standing_ok"),
            fixture("metadata_ok"),
            fixture("text_ok"),
            fixture("dependency_ok"),
        ),
    )
    digest = (path / "decision.sha256").read_text().strip()
    changed_text = fixture("text_ok")
    changed_text["data"]["repository"]["issueOrPullRequest"]["title"] = "New title"
    runner = FixtureRunner(
        fixture("standing_ok"), fixture("metadata_ok"), changed_text, fixture("dependency_ok")
    )
    authorized: list[bool] = []
    result = intake.recheck_eligibility(
        REPO,
        42,
        home=tmp_path,
        root=tmp_path,
        expected=intake.IntakeExpectation(decision["seq"], digest),
        runner=runner,
        authorize=lambda _entry: authorized.append(True),
    )
    assert result.status == "refused" and result.reason == "content_changed"
    assert authorized == []


def test_recheck_refuses_changed_dependency_identity_without_authorizing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_resolver(monkeypatch)
    original = FixtureRunner(
        fixture("standing_ok"), fixture("metadata_ok"), fixture("text_ok"), fixture("dependency_ok")
    )
    decision, path = intake.run_intake(42, home=tmp_path, root=tmp_path, runner=original)
    digest = (path / "decision.sha256").read_text().strip()
    meta = fixture("metadata_ok")
    text = fixture("text_ok")
    meta["data"]["repository"]["issueOrPullRequest"]["blockedBy"] = {
        "totalCount": 0,
        "pageInfo": {"hasNextPage": False},
        "nodes": [],
    }
    issue = text["data"]["repository"]["issueOrPullRequest"]
    issue["blockedBy"] = {"totalCount": 0, "pageInfo": {"hasNextPage": False}, "nodes": []}
    issue["body"] = issue["body"] + "\n## Depends on\nnone\n"
    fresh = FixtureRunner(fixture("standing_ok"), meta, text)
    authorized: list[bool] = []
    result = intake.recheck_eligibility(
        REPO,
        42,
        home=tmp_path,
        root=tmp_path,
        expected=intake.IntakeExpectation(decision["seq"], digest),
        runner=fresh,
        authorize=lambda _entry: authorized.append(True),
    )
    assert result.status == "refused" and result.reason == "content_changed"
    assert authorized == []
    assert len(fresh.calls) == 5  # no dependency query when no dependencies remain


def test_unexpected_github_runner_exception_writes_failed_not_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_resolver(monkeypatch)

    class CrashingRunner(FixtureRunner):
        def __call__(self, argv: Sequence[str], cwd: Path | None) -> CommandResult:
            self.calls.append(list(argv))
            if argv[:2] == ["gh", "--version"]:
                return CommandResult(0)
            if argv[:3] == ["gh", "auth", "status"]:
                return CommandResult(0)
            raise RuntimeError("unexpected transport failure")

    decision, path = intake.run_intake(42, home=tmp_path, root=tmp_path, runner=CrashingRunner())
    assert decision["status"] == "failed"
    assert decision["failure"]["code"] == "unexpected_exception"
    assert path is not None
    entries = intake.IntakeStore(tmp_path, REPO, 42).entries()
    assert entries[-1].status == "in_progress"
    assert not (path / "decision.json").exists()


def test_service_uses_same_explicit_home_for_issue_from_nested_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nested = tmp_path / "repo" / "subdir"
    nested.mkdir(parents=True)
    install_fake_resolver(monkeypatch, REPO)
    captured: list[Path] = []
    original = intake.IntakeStore

    class CapturingStore(original):
        def __init__(self, repository_home, repository, issue_number):
            captured.append(Path(repository_home))
            super().__init__(repository_home, repository, issue_number)

    monkeypatch.setattr(intake, "IntakeStore", CapturingStore)
    runner = FixtureRunner(auth=False)
    decision, _path = intake.run_intake(42, home=tmp_path, root=nested, runner=runner)
    assert captured == [tmp_path]
    assert decision["failure"]["code"] == "gh_unauthenticated"
