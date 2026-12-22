"""Repository identity must be available before a run and without network access."""

import hashlib
import json
import subprocess
from dataclasses import asdict
from pathlib import Path

import pytest

from verdict.repository_identity import resolve_repository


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
