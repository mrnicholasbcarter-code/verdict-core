"""Offline origin and repository home checks for the merge guard."""

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from verdict.orchestration import merge_guard


def _origin_refusals(root: Path, bound: str) -> tuple[str, ...]:
    decision = merge_guard.evaluate(
        {"head_sha": "a" * 40, "base_sha": "b" * 40, "repo_root": root, "bound_repository": bound},
        {"merge_enable": True},
    )
    assert not decision.allowed  # Other guards are still unbuilt.
    assert all(
        "not built yet" in reason or reason.startswith("merge_origin:")
        for reason in decision.refusals
    )
    return tuple(reason for reason in decision.refusals if reason.startswith("merge_origin:"))


def test_home_never_taken_from_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The explicit repo root, not the process cwd, determines repository home."""
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    checkout = tmp_path / "explicit-checkout"
    checkout.mkdir()
    subprocess.run(["git", "init", "-q", checkout], check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/Owner/Repo.git"],
        cwd=checkout,
        check=True,
    )
    cwd_decoy = tmp_path / "cwd-decoy"
    cwd_decoy.mkdir()
    subprocess.run(["git", "init", "-q", cwd_decoy], check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/Other/Decoy.git"],
        cwd=cwd_decoy,
        check=True,
    )
    home_in_decoy = cwd_decoy / "verdict-home"
    monkeypatch.chdir(cwd_decoy)
    monkeypatch.setenv("VERDICT_HOME", str(home_in_decoy))

    # The actual home is in the CWD repo but outside the explicit checkout.
    # Using CWD to resolve identity would incorrectly refuse or mismatch it.
    assert not _origin_refusals(checkout, "Owner/Repo")


def test_refuses_unresolved_or_mismatched_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    root = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", root], check=True)
    assert _origin_refusals(root, "owner/repo") == ("merge_origin: unresolved origin",)

    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/Owner/Repo.git"],
        cwd=root,
        check=True,
    )
    assert _origin_refusals(root, "other/repo") == ("merge_origin: repository mismatch",)


def test_refuses_home_inside_sibling_registered_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    subprocess.run(["git", "init", "-q", checkout], check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=checkout, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"], cwd=checkout, check=True
    )
    (checkout / "README").write_text("worktree fixture\n")
    subprocess.run(["git", "add", "README"], cwd=checkout, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=checkout, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/Owner/Repo.git"],
        cwd=checkout,
        check=True,
    )
    sibling = tmp_path / "sibling"
    subprocess.run(["git", "worktree", "add", "--detach", str(sibling)], cwd=checkout, check=True)
    monkeypatch.setenv("VERDICT_HOME", str(sibling / "verdict-home"))

    result = _origin_refusals(checkout, "Owner/Repo")
    assert len(result) == 1
    assert result[0].startswith("merge_origin:")


def test_resolver_is_the_single_origin_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "external-home"))
    root = tmp_path / "explicit-checkout"
    root.mkdir()
    subprocess.run(["git", "init", "-q", root], check=True)
    from verdict import repository_identity

    identity = repository_identity.RepositoryIdentity(root, "Owner", "Repo")
    seen: list[Path] = []

    def resolver(explicit_root: Path) -> repository_identity.RepositoryIdentity:
        seen.append(explicit_root)
        return identity

    monkeypatch.setattr(repository_identity, "resolve_repository", resolver)
    decision = merge_guard.evaluate(
        {
            "head_sha": "a" * 40,
            "base_sha": "b" * 40,
            "repo_root": root,
            "bound_repository": "Owner/Repo",
        },
        {"merge_enable": True},
    )
    assert not decision.allowed
    assert all(not reason.startswith("merge_origin:") for reason in decision.refusals)
    assert seen == [root]


def test_allows_home_outside_every_registered_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    subprocess.run(["git", "init", "-q", checkout], check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/Owner/Repo.git"],
        cwd=checkout,
        check=True,
    )
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "external-home"))
    assert not _origin_refusals(checkout, "Owner/Repo")


def test_refuses_home_inside_actual_checkout_when_root_is_subdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Red: when repo_root is a subdirectory, guard should resolve to actual git root.

    Without this fix, identity.root stays as the subdirectory path, so
    repository_home's containment check compares against the wrong base and
    may incorrectly allow or refuse.
    """
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    subprocess.run(["git", "init", "-q", checkout], check=True)
    # An external-looking home under the checkout must still be refused when
    # the evidence root is only a nested work directory.
    subdir = checkout / "subdir"
    subdir.mkdir()
    home_inside_checkout = checkout / "parent-of-subdir"
    home_inside_checkout.mkdir()
    monkeypatch.setenv("VERDICT_HOME", str(home_inside_checkout))
    # Set up a remote origin from the checkout root
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/Owner/Repo.git"],
        cwd=checkout,
        check=True,
    )
    # Supplying only a subdirectory must not make an in-checkout home appear external.
    result = _origin_refusals(subdir, "Owner/Repo")
    assert len(result) == 1
    assert result[0].startswith("merge_origin:")


def test_refuses_home_under_symlink_alias_of_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    subprocess.run(["git", "init", "-q", checkout], check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/Owner/Repo.git"],
        cwd=checkout,
        check=True,
    )
    alias = tmp_path / "checkout-alias"
    alias.symlink_to(checkout, target_is_directory=True)
    home = alias / "home"
    home.mkdir()
    monkeypatch.setenv("VERDICT_HOME", str(home))
    original_run = subprocess.run

    def run(args, **kwargs):
        result = original_run(args, **kwargs)
        if args[:4] == ["git", "worktree", "list", "--porcelain"]:
            result.stdout = result.stdout.replace(os.fsencode(checkout), os.fsencode(alias))
        return result

    monkeypatch.setattr("verdict.orchestration.merge_origin.subprocess.run", run)
    assert _origin_refusals(checkout, "Owner/Repo")


def test_refuses_malformed_or_incomplete_worktree_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    subprocess.run(["git", "init", "-q", checkout], check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/Owner/Repo.git"],
        cwd=checkout,
        check=True,
    )
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "external-home"))
    original_run = subprocess.run

    def run(args, **kwargs):
        result = original_run(args, **kwargs)
        if args[:4] == ["git", "worktree", "list", "--porcelain"]:
            result.stdout = b"worktree " + os.fsencode(tmp_path / "elsewhere") + b"\0broken\0"
        return result

    monkeypatch.setattr("verdict.orchestration.merge_origin.subprocess.run", run)
    assert _origin_refusals(checkout, "Owner/Repo")
    for malformed in (
        b"worktree " + os.fsencode(checkout) + b"\x00HEAD " + b"a" * 40 + b"\x00",
        b"worktree " + os.fsencode(checkout) + b"\x00HEAD " + b"a" * 40 + b"\x00\x00\x00",
        b"worktree " + os.fsencode(tmp_path / "elsewhere") + b"\x00HEAD " + b"a" * 40 + b"\x00\x00",
    ):
        monkeypatch.setattr(
            "verdict.orchestration.merge_origin.subprocess.run",
            lambda args, malformed=malformed, **kwargs: (
                SimpleNamespace(returncode=0, stdout=malformed)
                if args[:4] == ["git", "worktree", "list", "--porcelain"]
                else original_run(args, **kwargs)
            ),
        )
        assert _origin_refusals(checkout, "Owner/Repo")


def test_resolver_preserves_trailing_whitespace_in_checkout_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git's newline is stripped; valid path whitespace is preserved."""
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    checkout = tmp_path / "checkout "
    checkout.mkdir()
    subprocess.run(["git", "init", "-q", checkout], check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/Owner/Repo.git"],
        cwd=checkout,
        check=True,
    )
    home_inside = checkout / "home"
    home_inside.mkdir()
    monkeypatch.setenv("VERDICT_HOME", str(home_inside))
    result = _origin_refusals(checkout, "Owner/Repo")
    assert len(result) == 1
    assert result[0].startswith("merge_origin:")


def test_refuses_symlink_loops_in_worktree_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    subprocess.run(["git", "init", "-q", checkout], check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/Owner/Repo.git"],
        cwd=checkout,
        check=True,
    )
    loop = tmp_path / "loop"
    loop.mkdir()
    (loop / "a").symlink_to("b", target_is_directory=False)
    (loop / "b").symlink_to("a", target_is_directory=False)
    original_run = subprocess.run

    def run(args, **kwargs):
        result = original_run(args, **kwargs)
        if args[:4] == ["git", "worktree", "list", "--porcelain"]:
            result.stdout = b"worktree " + os.fsencode(loop) + b"\0"
        return result

    monkeypatch.setattr("verdict.orchestration.merge_origin.subprocess.run", run)
    assert _origin_refusals(checkout, "Owner/Repo")
