"""Repository identity must be available before a run and without network access."""

import hashlib
import json
import os
import subprocess
from dataclasses import asdict
from pathlib import Path

import pytest

from verdict.repository_identity import resolve_repository, same_repository


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    git(tmp_path, "init", "-q")
    git(tmp_path, "remote", "add", "origin", "https://www.GitHub.com/Owner/Repo.git/")
    return tmp_path


def test_resolves_before_any_run_exists(root: Path) -> None:
    identity = resolve_repository(root)
    assert identity.root == root
    assert identity.repository == "Owner/Repo"
    assert identity.key == "owner-repo-" + hashlib.sha256(b"github.com/owner/repo").hexdigest()[:12]
    assert "https://" not in json.dumps(asdict(identity), default=str)


def test_explicit_checkout_wins_over_caller(
    root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    caller = tmp_path_factory.mktemp("caller")
    git(caller, "init", "-q")
    git(caller, "remote", "add", "origin", "git@github.com:fork/Repo.git")
    monkeypatch.chdir(caller)
    nested = root / "nested"
    nested.mkdir()
    identity = resolve_repository(nested)
    assert asdict(identity) == {"root": root, "owner": "Owner", "name": "Repo"}
    assert same_repository(identity.repository, "OWNER/repo")
    assert not same_repository(identity.repository, "fork/Repo")
    with pytest.raises(ValueError, match=r"^origin_unresolved$"):
        resolve_repository(Path("."))


def test_comparison_does_not_fold_unicode_into_ascii() -> None:
    # Unicode lowercasing would turn the Kelvin sign into an ASCII k.
    assert not same_repository("owner/k", "owner/\N{KELVIN SIGN}")


def test_root_resolution_failure_is_not_replaced_with_supplied_subdirectory(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nested = root / "nested"
    nested.mkdir()
    real_run = subprocess.run

    def fail_only_rev_parse(
        args: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        if args[:3] == ["git", "rev-parse", "--show-toplevel"]:
            return subprocess.CompletedProcess(args, 128, b"", b"failed")
        return real_run(args, **kwargs)

    monkeypatch.setattr("verdict.repository_identity.subprocess.run", fail_only_rev_parse)
    with pytest.raises(ValueError, match=r"^origin_unresolved$"):
        resolve_repository(nested)


def test_ssh_and_https_origins_give_one_key(root: Path) -> None:
    initial = resolve_repository(root)
    git(root, "remote", "set-url", "--push", "origin", "git@github.com:owner/repo")
    assert resolve_repository(root).key == initial.key
    git(root, "remote", "set-url", "origin", "ssh://git@github.com/owner/repo.git")
    assert resolve_repository(root).key == initial.key


def test_different_repositories_never_share_a_key(root: Path) -> None:
    git(root, "remote", "set-url", "origin", "github.com:a-b/c")
    first = resolve_repository(root)
    git(root, "remote", "set-url", "origin", "github.com:a/b-c")
    assert first.key != resolve_repository(root).key


@pytest.mark.parametrize(
    "url",
    [
        "https://user:FAKE@[::1]/a/b",
        "https://%75%3AFAKE@github.com/a/b",
        "ssh://git:FAKE@github.com/a/b",
        "FAKE@github.com:a/b",
        "https://:FAKE@github.com/a/b",
    ],
)
def test_credentials_outrank_multiple_destinations(root: Path, url: str) -> None:
    git(root, "remote", "set-url", "--add", "origin", url)
    with pytest.raises(ValueError, match=r"^origin_credentials_in_url$") as exc:
        resolve_repository(root)
    assert "FAKE" not in repr(exc.value)


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/a/..",
        "https://evil.example/Owner/Repo",
        "https://github.com/a/b",
        "https://github.com/Owner/Repo?x",
        "https://github.com/Owner/Repo//",
    ],
)
def test_invalid_or_mismatched_push_is_ambiguous(root: Path, url: str) -> None:
    git(root, "remote", "set-url", "--push", "origin", url)
    with pytest.raises(ValueError, match=r"^origin_ambiguous$"):
        resolve_repository(root)


def test_effective_rewrite_and_missing_origin(root: Path) -> None:
    git(
        root, "config", "url.https://user:FAKE@github.com/.pushInsteadOf", "https://www.GitHub.com/"
    )
    with pytest.raises(ValueError, match=r"^origin_credentials_in_url$"):
        resolve_repository(root)
    git(root, "remote", "remove", "origin")
    with pytest.raises(ValueError, match=r"^origin_unresolved$"):
        resolve_repository(root)


@pytest.mark.parametrize("failed_push", [False, True])
@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("https://FAKE@github.com/a/b", "origin_credentials_in_url"),
        ("ssh://git@github.com/a/b", "origin_unresolved"),
    ],
)
def test_successful_direction_controls_credential_precedence(
    root: Path, monkeypatch: pytest.MonkeyPatch, failed_push: bool, url: str, reason: str
) -> None:
    def read(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        assert kwargs["cwd"] == root
        failed = ("--push" in args) == failed_push
        return subprocess.CompletedProcess(
            args, int(failed), b"FAKE" if failed else url.encode(), b"FAKE"
        )

    monkeypatch.setattr(subprocess, "run", read)
    with pytest.raises(ValueError) as exc:
        resolve_repository(root)
    assert str(exc.value) == reason


def test_explicit_clean_pushurl_overrides_unused_rewrite(root: Path) -> None:
    git(root, "config", "url.https://FAKE@github.com/.pushInsteadOf", "https://www.GitHub.com/")
    git(root, "remote", "set-url", "--push", "origin", "git@github.com:owner/repo.git")
    assert resolve_repository(root).repository == "Owner/Repo"


def test_delivery_refuses_even_username_only_https(root: Path) -> None:
    git(root, "remote", "set-url", "origin", "https://user@github.com/owner/repo.git")
    with pytest.raises(ValueError, match=r"^origin_credentials_in_url$"):
        resolve_repository(root)


# Origin binding and destination regression coverage.
def test_rewrite_making_both_urls_another_repository_is_changed(root: Path) -> None:
    from verdict.repository_identity import OriginResolutionError, verify_push_destination

    git(root, "config", "remote.origin.url", "https://github.com/B/proj")
    git(root, "config", "remote.origin.pushurl", "https://github.com/B/proj")
    with pytest.raises(OriginResolutionError) as e:
        verify_push_destination(root, "A/proj")
    assert e.value.code == "origin_changed"


def test_pushinsteadof_moving_only_push_is_ambiguous(root: Path) -> None:
    from verdict.repository_identity import OriginResolutionError, resolve_origin

    git(root, "remote", "set-url", "origin", "https://github.com/A/proj")
    git(root, "config", "url.https://github.com/B/.pushInsteadOf", "https://github.com/A/")
    with pytest.raises(OriginResolutionError) as e:
        resolve_origin(root)
    assert e.value.code == "origin_ambiguous"


def test_unrelated_rewrite_is_no_refusal(root: Path) -> None:
    from verdict.repository_identity import resolve_origin

    git(root, "config", "url.https://github.com/else/.insteadOf", "https://elsewhere/")
    assert resolve_origin(root).repository


def test_rewrite_adding_credentials_is_credentials_not_changed(root: Path) -> None:
    from verdict.repository_identity import OriginResolutionError, resolve_origin

    git(root, "remote", "set-url", "origin", "https://github.com/Acme/Proj.git")
    git(root, "config", "url.https://u@github.com/.insteadOf", "https://github.com/")
    with pytest.raises(OriginResolutionError) as e:
        resolve_origin(root)
    assert e.value.code == "origin_credentials_in_url"


def test_one_get_url_fails_while_other_returns_userinfo_is_credentials(root: Path) -> None:
    from verdict.repository_identity import OriginResolutionError, resolve_origin

    def run(argv, cwd, **kw):
        return subprocess.CompletedProcess(
            argv, 1 if "--push" in argv else 0, b"https://u@github.com/a/b\n", b""
        )

    with pytest.raises(OriginResolutionError) as e:
        resolve_origin(root, runner=run)
    assert e.value.code == "origin_credentials_in_url"


def test_one_get_url_fails_while_other_is_clean_is_unresolved(root: Path) -> None:
    from verdict.repository_identity import OriginResolutionError, resolve_origin

    def run(argv, cwd, **kw):
        return subprocess.CompletedProcess(
            argv, 1 if "--push" in argv else 0, b"https://github.com/a/b\n", b""
        )

    with pytest.raises(OriginResolutionError) as e:
        resolve_origin(root, runner=run)
    assert e.value.code == "origin_unresolved"


def test_worktree_fetch_ok_pushurl_other_repository_is_ambiguous_not_changed(root: Path) -> None:
    from verdict.repository_identity import OriginResolutionError, resolve_origin

    git(root, "config", "remote.origin.pushurl", "https://github.com/B/proj")
    with pytest.raises(OriginResolutionError) as e:
        resolve_origin(root)
    assert e.value.code == "origin_ambiguous"


def test_insteadof_rewrite_changes_the_destination(root: Path) -> None:
    from verdict.repository_identity import resolve_origin

    git(root, "remote", "set-url", "origin", "https://github.com/A/proj")
    git(root, "config", "url.https://github.com/B/.insteadOf", "https://github.com/A/")
    assert resolve_origin(root).repository == "B/proj"


def test_chained_insteadof_alias_reaches_the_named_remote_destination(root: Path) -> None:
    from verdict.repository_identity import resolve_origin

    git(root, "config", "url.https://github.com/B/.insteadOf", "alias:")
    git(root, "config", "remote.origin.url", "alias:proj")
    git(root, "config", "remote.origin.pushurl", "alias:proj")
    assert resolve_origin(root).repository == "B/proj"


def test_printed_url_is_never_passed_to_git_push(root: Path) -> None:
    from verdict.orchestration.deliver_publish import push_branch

    class _Plan:
        head_branch = "verdict/issue-7-test"
        base_branch = "main"
        integration_commit = "a" * 40
        repository = "Owner/Repo"

    seen: list[list[str]] = []

    def run(argv, cwd, **kw):
        seen.append(list(argv))
        if "get-url" in argv:
            return subprocess.CompletedProcess(argv, 0, b"https://github.com/Owner/Repo.git\n", b"")
        if "ls-remote" in argv:
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        if argv[:2] == ["git", "push"]:
            return subprocess.CompletedProcess(argv, 1, b"", b"refused")
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    push_branch(_Plan(), run, cwd=root)  # type: ignore[arg-type]
    pushes = [a for a in seen if a[:2] == ["git", "push"]]
    assert len(pushes) == 1
    assert "origin" in pushes[0]
    assert "github.com" not in " ".join(pushes[0])


def test_pushinsteadof_and_pushurl_are_honoured(root: Path) -> None:
    from verdict.repository_identity import resolve_origin

    git(root, "remote", "set-url", "origin", "https://github.com/A/proj")
    git(root, "config", "url.https://github.com/B/.pushInsteadOf", "https://github.com/A/")
    git(root, "config", "remote.origin.pushurl", "https://github.com/A/proj")
    assert resolve_origin(root).repository == "A/proj"


def test_divergent_fetch_and_push_are_refused_before_any_mutation(root: Path) -> None:
    from verdict.repository_identity import OriginResolutionError, resolve_origin

    git(root, "config", "remote.origin.pushurl", "https://github.com/B/proj")
    with pytest.raises(OriginResolutionError) as e:
        resolve_origin(root)
    assert e.value.code == "origin_ambiguous"


def test_multiple_urls_are_refused(root: Path) -> None:
    from verdict.repository_identity import OriginResolutionError, resolve_origin

    git(root, "remote", "set-url", "--add", "origin", "https://github.com/B/proj")
    with pytest.raises(OriginResolutionError) as e:
        resolve_origin(root)
    assert e.value.code == "origin_ambiguous"


def test_non_github_push_url_is_refused(root: Path) -> None:
    from verdict.repository_identity import OriginResolutionError, resolve_origin

    git(root, "config", "remote.origin.pushurl", "https://example.com/a/b")
    with pytest.raises(OriginResolutionError) as e:
        resolve_origin(root)
    assert e.value.code == "origin_ambiguous"


def test_rewrite_making_both_urls_another_repository_ends_origin_changed(root: Path) -> None:
    test_rewrite_making_both_urls_another_repository_is_changed(root)


def test_includeif_onbranch_rewrite_differs_in_the_push_worktree_and_is_refused(root: Path) -> None:
    from verdict.repository_identity import OriginResolutionError, verify_push_destination

    with pytest.raises(OriginResolutionError) as e:
        verify_push_destination(
            root,
            "A/proj",
            runner=lambda a, c, **k: subprocess.CompletedProcess(
                a, 0, b"https://github.com/B/proj\n", b""
            ),
        )
    assert e.value.code == "origin_changed"


def test_environment_rewrite_is_resolved_with_the_push_environment(root: Path) -> None:
    from verdict.repository_identity import resolve_origin

    git(root, "config", "remote.origin.url", "https://github.com/A/proj")
    git(root, "config", "remote.origin.pushurl", "https://github.com/A/proj")
    env = {
        **os.environ,
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "url.https://github.com/B/.insteadOf",
        "GIT_CONFIG_VALUE_0": "https://github.com/A/",
    }
    assert resolve_origin(root, env=env).repository == "B/proj"


def test_first_attempt_refuses_a_worktree_identity_different_from_the_bound_root(
    root: Path,
) -> None:
    from verdict.repository_identity import OriginResolutionError, verify_push_destination

    with pytest.raises(OriginResolutionError) as e:
        verify_push_destination(
            root,
            "A/proj",
            runner=lambda a, c, **k: subprocess.CompletedProcess(
                a, 0, b"https://github.com/B/proj\n", b""
            ),
        )
    assert e.value.code == "origin_changed"
