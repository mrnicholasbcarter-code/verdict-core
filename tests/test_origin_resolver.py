from __future__ import annotations

import dataclasses
import subprocess
from pathlib import Path
from typing import Any

import pytest

from verdict.repository_identity import (
    OriginResolutionError,
    resolve_origin,
    same_repository,
    verify_push_destination,
)


def repo(tmp_path: Path, url: str = "https://github.com/Acme/Proj.git") -> Path:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "remote", "remove", "origin"],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.run(["git", "-C", str(tmp_path), "remote", "add", "origin", url], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "remote.origin.pushurl", url], check=True)
    return tmp_path


def test_result_holds_no_url_in_any_surface(tmp_path: Path) -> None:
    result = resolve_origin(repo(tmp_path))
    assert dataclasses.asdict(result) == {
        "repository": "Acme/Proj",
        "owner": "Acme",
        "name": "Proj",
        "key": result.key,
    }
    assert all(
        "://" not in str(v) and "@" not in str(v) and "github.com/" not in str(v)
        for v in dataclasses.asdict(result).values()
    )


def test_owner_and_name_allowlist(tmp_path: Path) -> None:
    r = resolve_origin(repo(tmp_path, "https://github.com/a-._/B_2.git"))
    assert (r.owner, r.name) == ("a-._", "B_2")
    with pytest.raises(OriginResolutionError):
        resolve_origin(repo(tmp_path, "https://github.com/a/../b"))


def test_every_failure_carries_one_reason_code(tmp_path: Path) -> None:
    with pytest.raises(OriginResolutionError) as e:
        resolve_origin(repo(tmp_path, "https://user@github.com/a/b"))
    assert e.value.code == "origin_credentials_in_url" and str(e.value) == e.value.code


def _credential(name: str, url: str) -> None:
    with pytest.raises(OriginResolutionError) as e:
        resolve_origin(repo(Path(name), url))
    assert e.value.code == "origin_credentials_in_url"


def test_https_credentials_are_refused_not_stripped(tmp_path: Path) -> None:
    _credential(str(tmp_path / "r"), "https://u:pw@github.com/a/b")


def test_http_credentials_are_refused(tmp_path: Path) -> None:
    _credential(str(tmp_path / "r"), "http://u@github.com/a/b")


def test_rewrite_that_adds_credentials_is_refused(tmp_path: Path) -> None:
    p = repo(tmp_path)
    subprocess.run(
        [
            "git",
            "-C",
            str(p),
            "config",
            "url.https://u:pw@github.com/.insteadOf",
            "https://github.com/",
        ],
        check=True,
    )
    with pytest.raises(OriginResolutionError) as e:
        resolve_origin(p)
    assert e.value.code == "origin_credentials_in_url"


def test_insteadof_and_pushinsteadof_credential_base_are_refused(tmp_path: Path) -> None:
    from verdict.repository_identity import OriginResolutionError

    # pushInsteadOf applies when no explicit pushurl is configured; fetch stays clean.
    p1 = repo(tmp_path / "p1")
    subprocess.run(["git", "-C", str(p1), "config", "--unset", "remote.origin.pushurl"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(p1),
            "config",
            "url.https://x@github.com/.pushInsteadOf",
            "https://github.com/",
        ],
        check=True,
    )
    with pytest.raises(OriginResolutionError) as e1:
        resolve_origin(p1)
    assert e1.value.code == "origin_credentials_in_url"

    # insteadOf rewrites fetch and push URLs alike and must be refused as credentials.
    p2 = repo(tmp_path / "p2")
    subprocess.run(["git", "-C", str(p2), "config", "--unset", "remote.origin.pushurl"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(p2),
            "config",
            "url.https://u:pw@github.com/.insteadOf",
            "https://github.com/",
        ],
        check=True,
    )
    with pytest.raises(OriginResolutionError) as e2:
        resolve_origin(p2)
    assert e2.value.code == "origin_credentials_in_url"


def test_pushurl_with_percent_encoded_userinfo_is_refused(tmp_path: Path) -> None:
    _credential(str(tmp_path / "r"), "https://%75%3AFAKE@github.com/a/b")


def test_empty_username_with_password_is_refused(tmp_path: Path) -> None:
    _credential(str(tmp_path / "r"), "https://:pw@github.com/a/b")


def test_bracketed_ipv6_with_userinfo_is_credentials_and_without_is_ambiguous(
    tmp_path: Path,
) -> None:
    _credential(str(tmp_path / "r1"), "https://u@[::1]/a/b")
    with pytest.raises(OriginResolutionError) as e:
        resolve_origin(repo(tmp_path / "r2", "https://[::1]/a/b"))
    assert e.value.code == "origin_ambiguous"


def test_clean_pushurl_overrides_pushinsteadof(tmp_path: Path) -> None:
    p = repo(tmp_path)
    subprocess.run(
        [
            "git",
            "-C",
            str(p),
            "config",
            "url.https://github.com/B/.pushInsteadOf",
            "https://github.com/A/",
        ],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(p), "config", "remote.origin.pushurl", "https://github.com/Acme/Proj"],
        check=True,
    )
    assert resolve_origin(p).repository == "Acme/Proj"


def test_ssh_git_user_accepted_and_ssh_git_password_refused(tmp_path: Path) -> None:
    assert resolve_origin(repo(tmp_path, "ssh://git@github.com/a/b")).repository == "a/b"
    with pytest.raises(OriginResolutionError) as e:
        resolve_origin(repo(tmp_path / "r", "ssh://git:pw@github.com/a/b"))
    assert e.value.code == "origin_credentials_in_url"


def test_credential_only_in_push_worktree_is_refused(tmp_path: Path) -> None:
    p = repo(tmp_path)
    subprocess.run(
        ["git", "-C", str(p), "config", "remote.origin.pushurl", "https://u@github.com/a/b"],
        check=True,
    )
    with pytest.raises(OriginResolutionError) as e:
        resolve_origin(p)
    assert e.value.code == "origin_credentials_in_url"


def test_partial_read_with_clean_ssh_url_is_unresolved(tmp_path: Path) -> None:
    def run(argv: list[str], cwd: Path, **kw: Any) -> Any:
        return subprocess.CompletedProcess(
            argv, 1 if "--push" in argv else 0, b"ssh://git@github.com/a/b\n", b""
        )

    with pytest.raises(OriginResolutionError) as e:
        resolve_origin(repo(tmp_path), runner=run)
    assert e.value.code == "origin_unresolved"


def test_partial_read_with_credential_url_is_credentials(tmp_path: Path) -> None:
    def run(argv: list[str], cwd: Path, **kw: Any) -> Any:
        return subprocess.CompletedProcess(
            argv, 1 if "--push" in argv else 0, b"https://u@github.com/a/b\n", b""
        )

    with pytest.raises(OriginResolutionError) as e:
        resolve_origin(repo(tmp_path), runner=run)
    assert e.value.code == "origin_credentials_in_url"


def test_both_ssh_git_urls_resolve(tmp_path: Path) -> None:
    assert resolve_origin(repo(tmp_path, "ssh://git@github.com/O/R")).repository == "O/R"


def test_two_fetch_urls_one_credential_bearing_is_credentials_not_ambiguous(tmp_path: Path) -> None:
    p = repo(tmp_path)
    subprocess.run(
        ["git", "-C", str(p), "remote", "set-url", "--add", "origin", "https://u@github.com/x/y"],
        check=True,
    )
    with pytest.raises(OriginResolutionError) as e:
        resolve_origin(p)
    assert e.value.code == "origin_credentials_in_url"


def test_https_owner_repo_git_equals_ssh_owner_repo(tmp_path: Path) -> None:
    assert same_repository("Owner/Repo", "owner/repo")


def test_case_alone_is_not_origin_changed(tmp_path: Path) -> None:
    p = repo(tmp_path)
    assert verify_push_destination(p, "acme/proj") == "Acme/Proj"
