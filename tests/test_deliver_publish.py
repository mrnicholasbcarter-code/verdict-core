"""Tests for the deliver_publish git/gh adapter, using a fake recording runner."""

from __future__ import annotations

import inspect
import json
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from verdict.orchestration import deliver_publish
from verdict.orchestration.deliver import DeliverPlan, ReviewEvidence
from verdict.orchestration.deliver_publish import (
    CommandResult,
    PublishError,
    PublishReason,
    PublishResult,
    find_open_pr,
    publish_branch_and_pr,
    push_branch,
)

SHA = "a" * 40
OTHER_SHA = "b" * 40
BRANCH = "verdict/issue-7-add-thing"
# The only force-like flag the publisher may send: create-only (the remote ref must not exist).
CREATE_ONLY_LEASE = f"--force-with-lease=refs/heads/{BRANCH}:"
PUSH_ARGV = ["git", "push", CREATE_ONLY_LEASE, "origin", f"{SHA}:refs/heads/{BRANCH}"]
PR_URL = "https://github.com/acme/repo/pull/42"
TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3"


def _plan(head: str = "verdict/issue-7-add-thing", base: str = "main") -> DeliverPlan:
    return DeliverPlan(
        run_id="run-1",
        goal="goal",
        issue_number=7,
        base_branch=base,
        head_branch=head,
        integration_commit=SHA,
        receipt_path=Path("receipt.json"),
        receipt_digest="sha256:r",
        events_digest="sha256:e",
        openspec_change=None,
        nodes=(),
        review=ReviewEvidence(
            status="PASS",
            reviewer="ocr",
            route_id="r",
            blocking=0,
            level="family",
            implementer_families=(),
            reviewer_family="x",
        ),
    )


class FakeRunner:
    def __init__(self, *, handlers: dict[tuple[str, ...], CommandResult] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.handlers = handlers or {}
        self._remote_refs: dict[str, str] = {}

    def __call__(self, argv: Sequence[str], cwd: Path | None) -> CommandResult:
        self.calls.append(list(argv))
        for prefix, result in self.handlers.items():
            if tuple(argv[: len(prefix)]) == prefix:
                return result
        if argv[:3] == ["gh", "pr", "list"]:
            return CommandResult(0, "[]")
        if argv[:3] == ["gh", "pr", "create"]:
            return CommandResult(0, PR_URL + "\n")
        if argv[:2] == ["git", "push"]:
            spec = argv[-1]
            if ":" in spec:
                local, remote_ref = spec.split(":", 1)
                self._remote_refs[remote_ref] = local.lstrip("+")
            return CommandResult(0, "")
        if argv and argv[0] == "git" and "ls-remote" in argv[:5]:
            ref_arg = next((a for a in reversed(argv) if a.startswith("refs/heads/")), "")
            sha = self._remote_refs.get(ref_arg, "")
            return CommandResult(0, f"{sha}\t{ref_arg}\n" if sha else "")
        return CommandResult(0, "")


def _publish(runner: Callable[..., CommandResult], plan: DeliverPlan | None = None):
    return publish_branch_and_pr(plan or _plan(), "Title", "Refs #7", runner=runner)


def test_happy_path_argv_sequence_and_url() -> None:
    runner = FakeRunner(
        handlers={("git", "remote", "get-url"): CommandResult(0, "git@github.com:acme/repo.git\n")}
    )
    result = _publish(runner)
    assert result == PublishResult(pr_url=PR_URL, branch="verdict/issue-7-add-thing", created=True)
    assert not result.reused
    assert runner.calls[0] == ["git", "--version"]
    assert runner.calls[1] == ["gh", "--version"]
    assert runner.calls[2] == ["gh", "auth", "status"]
    assert PUSH_ARGV in runner.calls
    create = next(c for c in runner.calls if c[:3] == ["gh", "pr", "create"])
    assert "--draft" in create
    assert create[create.index("--repo") + 1] == "acme/repo"
    assert create[create.index("--base") + 1] == "main"
    assert create[create.index("--head") + 1] == "verdict/issue-7-add-thing"
    assert "--body-file" in create


def _open_pr(**fields: object) -> CommandResult:
    row: dict[str, object] = {"number": 3, "url": PR_URL, "isDraft": True}
    row.update(fields)
    return CommandResult(0, json.dumps([row]))


def test_read_pr_snapshot_uses_supported_cli_json_and_url_identity() -> None:
    response = {
        "number": 42,
        "url": PR_URL,
        "state": "OPEN",
        "isDraft": True,
        "headRefOid": SHA,
        "baseRefName": "main",
        "headRefName": BRANCH,
        "headRepository": {"name": "repo", "owner": {"login": "acme"}},
        "headRepositoryOwner": {"login": "acme"},
        "body": "body",
    }
    runner = FakeRunner(handlers={("gh", "pr", "view"): CommandResult(0, json.dumps(response))})

    snapshot = deliver_publish.read_pr_snapshot(runner, PR_URL, repository="acme/repo")

    assert snapshot is not None
    assert snapshot.number == 42
    assert snapshot.base_repo == "acme/repo"
    assert snapshot.head_repo == "acme/repo"
    command = runner.calls[0]
    assert "baseRepository" not in command[command.index("--json") + 1].split(",")
    assert command[command.index("--repo") + 1] == "acme/repo"


@pytest.mark.parametrize("pr_ref", [PR_URL, "42"])
def test_read_pr_snapshot_marks_response_number_mismatch_untrusted(pr_ref: str) -> None:
    response = {
        "number": 43,
        "url": PR_URL,
        "state": "OPEN",
        "isDraft": False,
        "headRefOid": SHA,
        "baseRefName": "main",
        "headRefName": BRANCH,
        "headRepository": {"name": "repo", "owner": {"login": "acme"}},
    }
    runner = FakeRunner(handlers={("gh", "pr", "view"): CommandResult(0, json.dumps(response))})
    snapshot = deliver_publish.read_pr_snapshot(runner, pr_ref, repository="acme/repo")

    assert snapshot is not None
    assert snapshot.state == "OPEN"
    assert snapshot.is_draft is False
    assert snapshot.base_repo == ""


@pytest.mark.parametrize(
    ("response", "untrusted_field"),
    [
        (
            {
                "number": 42,
                "url": "https://github.com/other/repo/pull/42",
                "baseRefName": "main",
                "headRefName": BRANCH,
                "headRefOid": SHA,
                "headRepository": {"name": "repo", "owner": {"login": "acme"}},
            },
            "base_repo",
        ),
        (
            {
                "number": 43,
                "url": PR_URL,
                "baseRefName": "main",
                "headRefName": BRANCH,
                "headRefOid": SHA,
                "headRepository": {"name": "repo", "owner": {"login": "acme"}},
            },
            "base_repo",
        ),
        (
            {
                "number": 42,
                "url": PR_URL,
                "baseRefName": "main",
                "headRefName": BRANCH,
                "headRefOid": SHA,
                "headRepository": None,
            },
            "head_repo",
        ),
    ],
)
def test_read_pr_snapshot_rejects_unverifiable_or_foreign_identity(
    response: dict[str, object], untrusted_field: str
) -> None:
    runner = FakeRunner(handlers={("gh", "pr", "view"): CommandResult(0, json.dumps(response))})
    snapshot = deliver_publish.read_pr_snapshot(runner, PR_URL, repository="acme/repo")
    assert snapshot is not None
    assert snapshot.state == response.get("state", "")
    assert getattr(snapshot, untrusted_field) == ""
    assert snapshot.is_draft is response.get("isDraft")


def test_existing_open_draft_pr_is_reused_without_second_create() -> None:
    runner = FakeRunner(handlers={("gh", "pr", "list"): _open_pr()})
    result = _publish(runner)
    assert isinstance(result, PublishResult)
    assert result.reused and result.pr_url == PR_URL
    assert not any(c[:3] == ["gh", "pr", "create"] for c in runner.calls)
    listing = next(c for c in runner.calls if c[:3] == ["gh", "pr", "list"])
    assert "number,url,isDraft" in listing[listing.index("--json") + 1]


def test_existing_open_pr_that_is_already_ready_is_refused_not_reused() -> None:
    """A ready PR must never be recorded as a draft the gate may leave unchanged."""
    runner = FakeRunner(handlers={("gh", "pr", "list"): _open_pr(isDraft=False)})
    result = _publish(runner)
    assert isinstance(result, PublishError)
    assert result.reason is PublishReason.PR_NOT_DRAFT
    assert "already marked ready" in result.message
    assert not any(c[:3] == ["gh", "pr", "create"] for c in runner.calls)
    assert not any(c[:3] == ["gh", "pr", "ready"] for c in runner.calls)


@pytest.mark.parametrize("is_draft", [None, "true", "false", 1, 0, [], {}])
def test_open_pr_with_unreadable_draft_state_fails_closed(is_draft: object) -> None:
    runner = FakeRunner(handlers={("gh", "pr", "list"): _open_pr(isDraft=is_draft)})
    result = _publish(runner)
    assert isinstance(result, PublishError)
    assert result.reason is PublishReason.PR_LOOKUP_FAILED
    assert not any(c[:3] == ["gh", "pr", "create"] for c in runner.calls)


def test_open_pr_without_draft_field_fails_closed() -> None:
    row = json.dumps([{"number": 3, "url": PR_URL}])
    runner = FakeRunner(handlers={("gh", "pr", "list"): CommandResult(0, row)})
    result = _publish(runner)
    assert isinstance(result, PublishError)
    assert result.reason is PublishReason.PR_LOOKUP_FAILED


def test_remote_branch_at_same_commit_is_not_repushed() -> None:
    line = f"{SHA}\trefs/heads/verdict/issue-7-add-thing\n"
    runner = FakeRunner(handlers={("git", "ls-remote"): CommandResult(0, line)})
    result = _publish(runner)
    assert isinstance(result, PublishResult)
    assert not any(c[:2] == ["git", "push"] for c in runner.calls)


def test_remote_branch_at_other_commit_is_refused() -> None:
    line = f"{OTHER_SHA}\trefs/heads/verdict/issue-7-add-thing\n"
    runner = FakeRunner(handlers={("git", "ls-remote"): CommandResult(0, line)})
    result = _publish(runner)
    assert isinstance(result, PublishError)
    assert result.reason is PublishReason.BRANCH_EXISTS
    assert not any(c[:2] == ["git", "push"] for c in runner.calls)


def test_missing_git() -> None:
    runner = FakeRunner(handlers={("git", "--version"): CommandResult(127, "", "not found")})
    result = _publish(runner)
    assert isinstance(result, PublishError) and result.reason is PublishReason.GIT_MISSING


def test_missing_gh() -> None:
    runner = FakeRunner(handlers={("gh", "--version"): CommandResult(127, "", "not found")})
    result = _publish(runner)
    assert isinstance(result, PublishError) and result.reason is PublishReason.GH_MISSING
    assert not any(c[:2] == ["git", "push"] for c in runner.calls)


def test_unauthenticated_gh() -> None:
    runner = FakeRunner(
        handlers={("gh", "auth", "status"): CommandResult(1, "", f"not logged in token {TOKEN}")}
    )
    result = _publish(runner)
    assert isinstance(result, PublishError) and result.reason is PublishReason.GH_UNAUTHENTICATED
    assert TOKEN not in result.message
    assert not any(c[:2] == ["git", "push"] for c in runner.calls)


def test_push_failure_redacts_secrets() -> None:
    stderr = f"remote: denied https://user:{TOKEN}@github.com/acme/repo.git\ntoken={TOKEN}"
    runner = FakeRunner(handlers={("git", "push"): CommandResult(1, "", stderr)})
    result = _publish(runner)
    assert isinstance(result, PublishError) and result.reason is PublishReason.PUSH_FAILED
    assert TOKEN not in result.message
    assert not any(c[:3] == ["gh", "pr", "create"] for c in runner.calls)


def test_pr_create_failure_redacts_secrets() -> None:
    runner = FakeRunner(
        handlers={("gh", "pr", "create"): CommandResult(1, "", f"GH_TOKEN={TOKEN} boom")}
    )
    result = _publish(runner)
    assert isinstance(result, PublishError) and result.reason is PublishReason.PR_CREATE_FAILED
    assert TOKEN not in result.message


def test_pr_create_without_url_is_an_error() -> None:
    runner = FakeRunner(handlers={("gh", "pr", "create"): CommandResult(0, "created\n")})
    result = _publish(runner)
    assert isinstance(result, PublishError) and result.reason is PublishReason.PR_CREATE_FAILED


def test_pr_lookup_failure_is_distinct() -> None:
    runner = FakeRunner(handlers={("gh", "pr", "list"): CommandResult(1, "", "api down")})
    result = _publish(runner)
    assert isinstance(result, PublishError) and result.reason is PublishReason.PR_LOOKUP_FAILED


def test_reasons_are_distinct() -> None:
    values = [r.value for r in PublishReason]
    assert len(values) == len(set(values))


@pytest.mark.parametrize("head", ["main", "master", "Main"])
def test_head_equal_base_refused_before_any_command(head: str) -> None:
    runner = FakeRunner()
    result = _publish(runner, _plan(head=head, base="main"))
    assert isinstance(result, PublishError) and result.reason is PublishReason.HEAD_IS_BASE
    assert runner.calls == []


def test_custom_base_equal_head_refused() -> None:
    runner = FakeRunner()
    result = _publish(runner, _plan(head="release", base="release"))
    assert isinstance(result, PublishError) and result.reason is PublishReason.HEAD_IS_BASE
    assert runner.calls == []


@pytest.mark.parametrize("head", ["", "-x", "a b", "a..b", "x;rm"])
def test_unsafe_branch_names_refused(head: str) -> None:
    runner = FakeRunner()
    result = _publish(runner, _plan(head=head))
    assert isinstance(result, PublishError)
    assert runner.calls == []


def test_no_force_flags_in_any_argv() -> None:
    runner = FakeRunner()
    _publish(runner)
    assert PUSH_ARGV in runner.calls
    for argv in runner.calls:
        assert "--force" not in argv and "-f" not in argv
        assert "--force-with-lease" not in argv  # never the bare, overwrite-capable form
        assert not any(a.startswith("--force") and a != CREATE_ONLY_LEASE for a in argv)
        assert not any(a.startswith("+") for a in argv)
        assert not any(a.endswith(":refs/heads/main") for a in argv)


def test_default_runner_never_uses_shell() -> None:
    source = inspect.getsource(deliver_publish)
    assert "shell=True" not in source
    assert "os.system" not in source
    assert "timeout=timeout" in source


def test_default_runner_maps_missing_executable() -> None:
    result = deliver_publish.run_command(["verdict-no-such-binary-xyz"])
    assert result.returncode == 127


def test_find_open_passes_repo_when_set() -> None:
    runner = FakeRunner(handlers={("gh", "pr", "list"): CommandResult(0, "[]")})
    assert find_open_pr(_plan(), runner, repository="acme/repo") == (None, None)
    listing = next(c for c in runner.calls if c[:3] == ["gh", "pr", "list"])
    assert listing[listing.index("--repo") + 1] == "acme/repo"


def test_publish_derives_repo_from_origin_when_plan_has_none() -> None:
    runner = FakeRunner(
        handlers={
            ("git", "remote", "get-url", "origin"): CommandResult(
                0, "git@github.com:acme/repo.git\n"
            ),
            ("gh", "pr", "list"): _open_pr(),
        }
    )
    result = publish_branch_and_pr(_plan(), "Title", "Refs #7", runner=runner)
    assert isinstance(result, PublishResult)
    listing = next(c for c in runner.calls if c[:3] == ["gh", "pr", "list"])
    assert listing[listing.index("--repo") + 1] == "acme/repo"


def test_delivery_client_has_no_label_or_merge_operation() -> None:
    import inspect

    from verdict.orchestration import deliver_publish

    source = inspect.getsource(deliver_publish)
    assert '"label"' not in source and "'label'" not in source
    assert '"--add-label"' not in source and "--remove-label" not in source
    assert '"merge:auto"' not in source
    for name in dir(deliver_publish):
        assert "label" not in name.lower()
    # Also check publisher argv from happy path contains no label or merge operations
    runner = FakeRunner()
    outcome = publish_branch_and_pr(_plan(), "Title", "Refs #7", runner=runner)
    assert isinstance(outcome, PublishResult), outcome
    for call in runner.calls:
        assert "label" not in call
        assert "merge" not in call
        assert "merge:auto" not in call


def test_expected_origin_change_blocks_before_push() -> None:
    from verdict.orchestration.deliver_publish import PublishReason, push_branch

    seen: list[list[str]] = []

    def runner(argv, cwd):
        seen.append(list(argv))
        if argv[:2] == ["git", "remote"]:
            # Both fetch and push URL now point to a different single clean repository.
            return CommandResult(0, "https://github.com/other/repo.git\n")
        if argv[:2] == ["git", "ls-remote"] or "ls-remote" in argv:
            return CommandResult(0, "")
        return CommandResult(0, "")

    result = push_branch(_plan(), runner, expected_origin="acme/repo")
    assert isinstance(result, PublishError)
    assert result.reason is PublishReason.ORIGIN_CHANGED
    assert result.message == "origin_changed"
    assert not any(call[:2] == ["git", "push"] for call in seen)


def test_push_failure_with_credential_url_withholds_stderr() -> None:
    from verdict.orchestration.deliver_publish import PublishError, push_branch

    fake_password = "fakepass9876543210abcdef"

    def runner(argv, cwd):
        if "ls-remote" in argv:
            return CommandResult(0, "")
        if "push" in argv:
            stderr = f"remote: fatal: unable to access 'https://user:{fake_password}@github.com/acme/repo.git': denied\n"
            return CommandResult(1, "", stderr)
        return CommandResult(0, "")

    result = push_branch(_plan(), runner)
    assert isinstance(result, PublishError)
    combined = f"{result.message} {result!r}"
    assert fake_password not in combined, "credential leaked into PublishError"
    assert "diagnostic withheld (command: git push, exit: 1)" in result.message


def test_origin_resolution_forms_and_refusal(tmp_path: Path) -> None:
    import subprocess

    from verdict.repository_identity import OriginResolutionError, resolve_origin

    for url in (
        "https://github.com/Acme/Proj.git",
        "git@github.com:Acme/Proj.git",
        "ssh://git@github.com/Acme/Proj.git",
    ):
        p = tmp_path / ("r" + str(len(url)))
        p.mkdir()
        subprocess.run(["git", "init", "-q", str(p)], check=True)
        subprocess.run(["git", "-C", str(p), "remote", "add", "origin", url], check=True)
        assert resolve_origin(p).repository == "Acme/Proj"
    bad = tmp_path / "cred"
    bad.mkdir()
    subprocess.run(["git", "init", "-q", str(bad)], check=True)
    subprocess.run(
        ["git", "-C", str(bad), "remote", "add", "origin", "https://u:FAKE@github.com/a/b"],
        check=True,
    )
    with pytest.raises(OriginResolutionError) as exc:
        resolve_origin(bad)
    assert exc.value.code == "origin_credentials_in_url"


def test_non_github_origin_is_ambiguous_and_absent_origin_is_unresolved(tmp_path: Path) -> None:
    import subprocess

    from verdict.repository_identity import OriginResolutionError, resolve_origin

    p = tmp_path / "non"
    p.mkdir()
    subprocess.run(["git", "init", "-q", str(p)], check=True)
    subprocess.run(
        ["git", "-C", str(p), "remote", "add", "origin", "https://example.com/a/b"], check=True
    )
    with pytest.raises(OriginResolutionError) as e1:
        resolve_origin(p)
    assert e1.value.code == "origin_ambiguous"
    q = tmp_path / "none"
    q.mkdir()
    subprocess.run(["git", "init", "-q", str(q)], check=True)
    with pytest.raises(OriginResolutionError) as e2:
        resolve_origin(q)
    assert e2.value.code == "origin_unresolved"


def test_every_gh_call_names_the_repository() -> None:
    runner = FakeRunner()
    result = publish_branch_and_pr(
        _plan(), "Title", "Refs #7", runner=runner, repository="acme/repo"
    )
    assert isinstance(result, PublishResult), result
    gh_calls = [
        c
        for c in runner.calls
        if c and c[0] == "gh" and c[:2] not in (["gh", "--version"], ["gh", "auth"])
    ]
    assert gh_calls
    for call in gh_calls:
        assert "--repo" in call, call
        assert call[call.index("--repo") + 1] == "acme/repo"


def test_fork_checkout_targets_origin_not_upstream(tmp_path: Path) -> None:
    import subprocess

    p = tmp_path / "fork"
    p.mkdir()
    subprocess.run(["git", "init", "-q", str(p)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(p),
            "remote",
            "add",
            "origin",
            "https://github.com/fork-owner/widgets.git",
        ],
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(p),
            "remote",
            "add",
            "upstream",
            "https://github.com/orig-owner/widgets.git",
        ],
        check=True,
    )
    runner = FakeRunner()
    result = publish_branch_and_pr(
        _plan(), "Title", "Refs #7", runner=runner, cwd=p, repository="fork-owner/widgets"
    )
    assert isinstance(result, PublishResult), result
    for call in runner.calls:
        joined = " ".join(call)
        assert "orig-owner" not in joined, joined
        if call[:2] in (["gh", "pr"],):
            assert (
                "fork-owner/widgets" in call
                or "--repo" not in call
                or call[call.index("--repo") + 1] == "fork-owner/widgets"
            )


def test_existing_wrong_head_before_push_is_branch_exists() -> None:
    runner = FakeRunner(
        handlers={
            ("git", "ls-remote"): CommandResult(
                0, "b" * 40 + "\trefs/heads/" + _plan().head_branch + "\n"
            )
        }
    )
    result = push_branch(_plan(), runner)
    assert isinstance(result, PublishError)
    assert result.reason is PublishReason.BRANCH_EXISTS
    assert not any(c[:2] == ["git", "push"] for c in runner.calls)


def test_push_timeout_is_push_failed() -> None:
    runner = FakeRunner(
        handlers={("git", "push"): CommandResult(124, "", "command timed out after 1800s")}
    )
    result = push_branch(_plan(), runner)
    assert isinstance(result, PublishError)
    assert result.reason is PublishReason.PUSH_FAILED
    assert "1800" in result.message


def test_both_urls_becoming_another_repository_is_changed() -> None:
    runner = FakeRunner(
        handlers={
            ("git", "remote", "get-url"): CommandResult(
                0, "https://github.com/new-owner/new-repo.git\n"
            )
        }
    )
    result = push_branch(_plan(), runner, expected_origin="acme/repo")
    assert isinstance(result, PublishError)
    assert result.reason is PublishReason.ORIGIN_CHANGED
    assert not any(c[:2] == ["git", "push"] for c in runner.calls)


def test_wrong_head_after_successful_push_is_push_failed() -> None:
    # Remote readback returns a different commit after push despite push rc=0.
    ls_calls = []

    def runner(argv, cwd):
        if "ls-remote" in argv:
            ls_calls.append(1)
            if len(ls_calls) == 1:
                return CommandResult(0, "")
            return CommandResult(0, "c" * 40 + "\trefs/heads/" + _plan().head_branch + "\n")
        if argv[:2] == ["git", "push"]:
            return CommandResult(0, "")
        return CommandResult(0, "")

    result = push_branch(_plan(), runner)
    assert isinstance(result, PublishError), "wrong remote head after push was accepted"
    assert result.reason is PublishReason.PUSH_FAILED


def test_missing_branch_after_push_is_push_failed() -> None:
    calls: list[list[str]] = []

    def run(argv, cwd):
        calls.append(list(argv))
        if argv[:3] == ["gh", "pr", "create"]:
            return CommandResult(0, PR_URL + "\n")
        return CommandResult(0, "")  # branch never appears on ls-remote

    out = publish_branch_and_pr(_plan(), "Title", "Refs #7", runner=run)
    assert isinstance(out, PublishError), "absent branch after push was accepted"
    assert out.reason is PublishReason.PUSH_FAILED
    assert not any(c[:3] == ["gh", "pr", "create"] for c in calls)


def test_failed_listing_after_push_is_push_failed() -> None:
    calls = []

    def runner(argv, cwd):
        calls.append(list(argv))
        if "ls-remote" in argv and calls.count(argv) == 1:
            return CommandResult(0, "")
        if "ls-remote" in argv:
            return CommandResult(1, "", "fatal: could not read from remote repository")
        if argv[:2] == ["git", "push"]:
            return CommandResult(0, "")
        return CommandResult(0, "")

    result = push_branch(_plan(), runner)
    assert isinstance(result, PublishError), "failed listing after push did not fail delivery"
    assert result.reason is PublishReason.PUSH_FAILED
