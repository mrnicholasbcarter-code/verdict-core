"""Story lifecycle repository identity and trusted-state tests."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from verdict.repository_identity import RepositoryIdentity
from verdict.story_lifecycle.ledger import (
    LedgerCorruptError,
    SchemaVersionUnsupportedError,
    StageLedger,
)


def test_shared_resolver_imports_without_lifecycle_package() -> None:
    script = """
import importlib.abc
import sys
class NoLifecycle(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.startswith("verdict.story_lifecycle"):
            raise AssertionError("resolver imported lifecycle")
sys.meta_path.insert(0, NoLifecycle())
from verdict.repository_identity import resolve_repository
assert callable(resolve_repository)
"""
    result = subprocess.run(
        [sys.executable, "-c", script], check=False, capture_output=True, text=True
    )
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
    import stat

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
def test_state_path_refuses_escape(tmp_path: Path, relative: str) -> None:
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
    ("detail",), [("origin_unresolved",), ("origin_ambiguous",), ("origin_credentials_in_url",)]
)
def test_unresolved_repository_fails_before_creating_state(tmp_path: Path, detail: str) -> None:
    from verdict.story_lifecycle.repository import RepositoryUnresolvedError, repository_state_dir

    home = tmp_path / "home"
    checkout = tmp_path / "checkout"
    checkout.mkdir()

    def resolver(*_args: object, **_kwargs: object) -> RepositoryIdentity:
        raise ValueError(detail)

    with pytest.raises(RepositoryUnresolvedError) as exc:
        repository_state_dir(checkout, home=home, resolver=resolver)
    assert exc.value.code == "repository_unresolved"
    assert exc.value.detail == detail
    assert not home.exists()


def test_state_files_are_private(tmp_path: Path) -> None:
    import stat

    from verdict.story_lifecycle.repository import write_state_file

    home = tmp_path / "home"
    file = write_state_file(home, "nested/state.json", b'{"ok": true}')

    assert file.read_bytes() == b'{"ok": true}'
    assert stat.S_IMODE(file.stat().st_mode) == 0o600
    assert stat.S_IMODE(file.parent.stat().st_mode) == 0o700


def test_stage_ledger_directories_and_file_are_private(tmp_path: Path) -> None:
    import stat

    home = tmp_path / "home"
    ledger = StageLedger(home, "story-a")
    ledger.append("transition", {"to": "RESEARCH"}, fence=1)

    assert stat.S_IMODE((home / "stories").stat().st_mode) == 0o700
    assert stat.S_IMODE(ledger.directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(ledger.path.stat().st_mode) == 0o600


def test_stage_ledger_fold_is_deterministic_and_copy_verifies(tmp_path: Path) -> None:
    home = tmp_path / "home"
    ledger = StageLedger(home, "story-a")
    first = ledger.append("transition", {"from": "INTAKE", "to": "RESEARCH"}, fence=1)
    ledger.append("checkpoint", {"stage": "research"}, fence=1)

    folded = ledger.fold()
    copied = StageLedger(tmp_path / "copy", "story-a")
    copied.directory.mkdir(parents=True, mode=0o700)
    copied.path.write_bytes(ledger.path.read_bytes())

    assert ledger.fold() == folded
    assert copied.fold() == folded
    assert first.seq == 1
    assert folded[-1].seq == 2


def test_stage_ledger_detects_edited_entry_at_first_bad_seq(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path / "home", "story-a")
    ledger.append("transition", {"to": "RESEARCH"}, fence=1)
    ledger.append("transition", {"to": "SPECIFY"}, fence=1)
    lines = ledger.path.read_text().splitlines()
    lines[1] = lines[1].replace("SPECIFY", "EXECUTE")
    ledger.path.write_text("\n".join(lines) + "\n")

    with pytest.raises(LedgerCorruptError) as exc:
        ledger.fold()
    assert exc.value.seq == 2


def test_stage_ledger_detects_removed_entry_and_names_first_bad_seq(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path / "home", "story-a")
    ledger.append("transition", {"to": "RESEARCH"}, fence=1)
    ledger.append("transition", {"to": "SPECIFY"}, fence=1)
    ledger.append("transition", {"to": "PLAN"}, fence=1)
    lines = ledger.path.read_text().splitlines()
    del lines[1]
    ledger.path.write_text("\n".join(lines) + "\n")

    with pytest.raises(LedgerCorruptError) as exc:
        ledger.fold()
    assert exc.value.seq == 2


def test_stage_ledger_rejects_higher_major_before_writing(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path / "home", "story-a")
    ledger.append("transition", {"to": "RESEARCH"}, fence=1)
    original = ledger.path.read_bytes()
    lines = [json.loads(line) for line in original.splitlines()]
    lines[0]["schema_version"] = "99.0"
    body = {key: value for key, value in lines[0].items() if key != "sha256"}
    from verdict.closeout.ledger import _digest

    lines[0]["sha256"] = _digest(body)
    ledger.path.write_text(json.dumps(lines[0], sort_keys=True, separators=(",", ":")) + "\n")
    unsupported = ledger.path.read_bytes()

    with pytest.raises(SchemaVersionUnsupportedError):
        ledger.append("transition", {"to": "SPECIFY"}, fence=1)
    assert ledger.path.read_bytes() == unsupported
    assert unsupported != original


def test_stage_ledger_writes_output_before_citing_entry(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path / "home", "story-a")
    order: list[str] = []
    original_write = ledger._write_output
    original_append = ledger._append_entry_bytes

    def write_output(*args: object, **kwargs: object) -> Path:
        result = original_write(*args, **kwargs)
        order.append("output")
        return result

    def append_entry(data: bytes) -> None:
        order.append("entry")
        original_append(data)

    ledger._write_output = write_output  # type: ignore[method-assign]
    ledger._append_entry_bytes = append_entry  # type: ignore[method-assign]
    entry = ledger.append("checkpoint", {"stage": "verify"}, fence=1, output=b"verified")

    assert order == ["output", "entry"]
    assert ledger.fold()[0] == entry


def test_lifecycle_append_does_not_change_run_receipt_files(tmp_path: Path) -> None:
    run_dir = tmp_path / "runs" / "run-a"
    run_dir.mkdir(parents=True)
    (run_dir / "events.jsonl").write_bytes(b'{"type":"started"}\n')
    (run_dir / "receipt.json").write_bytes(b'{"events_digest":"abc"}\n')
    before = {
        name: hashlib.sha256((run_dir / name).read_bytes()).hexdigest()
        for name in ("events.jsonl", "receipt.json")
    }

    StageLedger(tmp_path / "home", "story-a").append("transition", {"to": "RESEARCH"}, fence=1)

    after = {
        name: hashlib.sha256((run_dir / name).read_bytes()).hexdigest()
        for name in ("events.jsonl", "receipt.json")
    }
    assert after == before
