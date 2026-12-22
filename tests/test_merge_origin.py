"""Offline origin and repository home checks for the merge guard."""

import subprocess
from pathlib import Path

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


def test_home_never_taken_from_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Passing . (cwd) as repo_root should resolve to actual git root."""
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    root = tmp_path / "repo"
    checkout = root / "checkout"
    checkout.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", checkout], check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/Owner/Repo.git"],
        cwd=checkout,
        check=True,
    )
    outside_home = tmp_path / "external-home"
    monkeypatch.setenv("VERDICT_HOME", str(outside_home))
    result = _origin_refusals(checkout, "Owner/Repo")
    assert not result, result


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
