"""Story lifecycle repository identity and trusted-state tests."""

from __future__ import annotations

import importlib.abc
import json
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from verdict.repository_identity import RepositoryIdentity


def test_shared_resolver_imports_without_lifecycle_package() -> None:
    script = '''
import importlib.abc
import sys
class NoLifecycle(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.startswith("verdict.story_lifecycle"):
            raise AssertionError("resolver imported lifecycle")
sys.meta_path.insert(0, NoLifecycle())
from verdict.repository_identity import resolve_repository
assert callable(resolve_repository)
'''
    result = subprocess.run([sys.executable, "-c", script], check=False, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_lifecycle_consumes_shared_resolver_and_does_not_resolve_remote_itself() -> None:
    from verdict.story_lifecycle.repository import repository_state_dir

    source = Path(repository_state_dir.__code__.co_filename).read_text()
    assert "resolve_repository" in source
    assert "remote get-url" not in source
    assert '"remote", "get-url"' not in source


def test_state_directory_is_under_verdict_home_not_foreign_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.story_lifecycle.repository import repository_state_dir

    foreign_cwd = tmp_path / "foreign"
    checkout = tmp_path / "checkout"
    home = tmp_path / "home"
    foreign_cwd.mkdir()
    checkout.mkdir()
    home.mkdir()
    monkeypatch.chdir(foreign_cwd)
    monkeypatch.setenv("VERDICT_HOME", str(home))
    identity = RepositoryIdentity(checkout, "Acme", "Project")

    state = repository_state_dir(checkout, resolver=lambda *_args, **_kwargs: identity)

    assert state == home / "repos" / identity.key / "lifecycle"
    assert state.is_dir()
    assert stat.S_IMODE(state.stat().st_mode) == 0o700
    assert list(foreign_cwd.iterdir()) == []
    assert list(checkout.iterdir()) == []


@pytest.mark.parametrize("relative", ["/outside", "../outside", "nested/../../outside"])
def test_state_path_refuses_escape(
    tmp_path: Path, relative: str
) -> None:
    from verdict.story_lifecycle.repository import checked_state_path

    with pytest.raises(ValueError, match="state_path_unsafe"):
        checked_state_path(tmp_path / "home", relative)


def test_state_path_refuses_symlink_escape(tmp_path: Path) -> None:
    from verdict.story_lifecycle.repository import checked_state_path

    home = tmp_path / "home"
    outside = tmp_path / "outside"
    home.mkdir()
    outside.mkdir()
    (home / "linked").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError, match="state_path_unsafe"):
        checked_state_path(home, "linked/file.json")


@pytest.mark.parametrize(
    ("origin", "detail"),
    [
        (None, "origin_unresolved"),
        ("https://gitlab.com/owner/repo.git", "origin_ambiguous"),
        ("https://github.com/../repo.git", "origin_ambiguous"),
    ],
)
def test_unresolved_repository_fails_before_creating_state(
    tmp_path: Path, origin: str | None, detail: str
) -> None:
    from verdict.story_lifecycle.repository import RepositoryUnresolved, repository_state_dir

    home = tmp_path / "home"
    checkout = tmp_path / "checkout"
    checkout.mkdir()

    def resolver(*_args: object, **_kwargs: object) -> RepositoryIdentity:
        if origin is None:
            raise ValueError("origin_unresolved")
        raise ValueError(detail)

    with pytest.raises(RepositoryUnresolved) as exc:
        repository_state_dir(checkout, home=home, resolver=resolver)
    assert exc.value.code == "repository_unresolved"
    assert exc.value.detail == detail
    assert not home.exists()


def test_state_files_are_private(tmp_path: Path) -> None:
    from verdict.story_lifecycle.repository import write_state_file

    home = tmp_path / "home"
    file = write_state_file(home, "nested/state.json", json.dumps({"ok": True}).encode())

    assert file.read_text() == '{"ok": true}'
    assert stat.S_IMODE(file.stat().st_mode) == 0o600
    assert stat.S_IMODE(file.parent.stat().st_mode) == 0o700
