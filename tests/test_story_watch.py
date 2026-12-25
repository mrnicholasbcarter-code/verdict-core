from __future__ import annotations

from pathlib import Path

import pytest
from rich.console import Console

from verdict.repository_identity import RepositoryIdentity
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_watch import project, read_story


def _bound(ledger: StageLedger, *, started: float = 1000) -> None:
    ledger.append("lease", {"action": "acquire"}, fence=1)
    ledger.append(
        "story_bound",
        {
            "self_digest": "a" * 64,
            "ceilings": {"specify": 3, "execute": 10},
            "story_started_at": started,
            "wall_seconds": 3600.0,
        },
        fence=1,
    )


def test_read_story_selects_newest_binding_not_newest_mtime(tmp_path: Path) -> None:
    home = tmp_path / "home"
    identity = RepositoryIdentity(tmp_path, "owner", "repo")
    lifecycle = home / "repos" / identity.key / "lifecycle"
    old = StageLedger(lifecycle, "story-42-" + "1" * 12)
    new = StageLedger(lifecycle, "story-42-" + "2" * 12)
    _bound(old, started=1000)
    _bound(new, started=2000)
    old.path.touch()
    snapshot = read_story(home, identity, 42)
    assert snapshot.story_id == "story-42-" + "2" * 12


def test_project_replays_block_and_budget_without_mutating_ledger(tmp_path: Path) -> None:
    identity = RepositoryIdentity(tmp_path, "owner", "repo")
    home = tmp_path / "home"
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", "story-42-" + "a" * 12)
    _bound(ledger)
    ledger.append(
        "transition", {"from": "INTAKE", "to": "RESEARCH", "event": "intake_accepted"}, fence=1
    )
    ledger.append(
        "transition", {"from": "RESEARCH", "to": "SPECIFY", "event": "research_recorded"}, fence=1
    )
    ledger.append(
        "debit",
        {
            "budget": "specify",
            "amount": 1,
            "ordinal": 1,
            "dispatch_id": "dispatch-1",
            "effect_id": None,
            "route": None,
            "pool": None,
            "control_id": None,
            "node_id": None,
        },
        fence=1,
    )
    ledger.append("outcome", {"status": "returned"}, fence=1)
    ledger.append(
        "transition",
        {
            "from": "SPECIFY",
            "to": "BLOCKED",
            "event": "block",
            "reason": "review_failed:missing acceptance check",
        },
        fence=1,
    )
    before = ledger.path.read_bytes()
    view = project(read_story(home, identity, 42))
    assert view.state.value == "BLOCKED"
    assert view.reason == "review_failed:missing acceptance check"
    assert ("specify", 1, 3) in view.budgets
    assert ledger.path.read_bytes() == before


def test_safe_label_withholds_unsafe_text() -> None:
    from verdict.story_watch import safe_label

    assert safe_label("\x1b]0;secret\x07 sk-live-secret", 120) == "[withheld]"


def test_navigate_ignores_hidden_page_keys() -> None:
    from verdict.story_watch import navigate

    assert navigate("Overview", ("Overview", "Events"), "3") == "Overview"


def test_render_story_uses_height_and_motion(tmp_path: Path) -> None:
    from verdict.orchestration.story_pages import Frame, render_story

    identity = RepositoryIdentity(tmp_path, "owner", "repo")
    home = tmp_path / "home"
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", "story-42-" + "a" * 12)
    _bound(ledger)
    view = project(read_story(home, identity, 42))
    rendered = render_story(
        view, Frame(0, 1090, "Overview"), width=80, height=24, plain=True, motion=False
    )
    console = Console(width=80, height=24, force_terminal=False, record=True)
    console.print(rendered)
    assert "### # # ###" in console.export_text()


def test_render_overview_uses_stage_ladder_literal(tmp_path: Path) -> None:
    from verdict.orchestration.story_pages import Frame, render_story

    identity = RepositoryIdentity(tmp_path, "owner", "repo")
    home = tmp_path / "home"
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", "story-42-" + "a" * 12)
    _bound(ledger)
    view = project(read_story(home, identity, 42))
    output = Console(width=40, force_terminal=False, record=True)
    output.print(
        render_story(
            view, Frame(0, 1090, "Overview"), width=40, height=24, plain=True, motion=False
        )
    )
    assert output.export_text() == (
        "OVERVIEW\n"
        "#story-42-aaaaaaaaaaaa | INTAKE | L2\n"
        "Stages\n"
        "> INTAKE\n"
        "o RESEARCH\n"
        "o SPECIFY\n"
        "o WAIT_APPROVAL\n"
        "o PLAN\n"
        "o EXECUTE\n"
        "o VERIFY\n"
        "o DELIVER\n"
        "o WAIT_CHECKS\n"
        "o READY\n"
        "o WAIT_MERGE\n"
        "o CLOSEOUT\n"
        "o DONE\n"
        "\n"
        "Budgets used/limit\n"
        "execute 0/10\n"
        "specify 0/3\n"
        "\n\n"
    )


def test_render_height_compact_title_is_plain_ascii(tmp_path: Path) -> None:
    from verdict.orchestration.story_pages import Frame, render_story

    identity = RepositoryIdentity(tmp_path, "owner", "repo")
    home = tmp_path / "home"
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", "story-42-" + "a" * 12)
    _bound(ledger)
    view = project(read_story(home, identity, 42))
    output = Console(width=31, height=13, force_terminal=False, record=True)
    output.print(
        render_story(view, Frame(0, 1090, "Overview"), width=31, height=13, plain=True, motion=True)
    )
    compact = output.export_text()
    assert "OVERVIEW" in compact
    assert "#" in compact
    assert "█" not in compact


def test_active_stage_animation_is_local_and_static_when_disabled(tmp_path: Path) -> None:
    from verdict.orchestration.story_pages import Frame, render_story

    identity = RepositoryIdentity(tmp_path, "owner", "repo")
    home = tmp_path / "home"
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", "story-42-" + "a" * 12)
    _bound(ledger)
    view = project(read_story(home, identity, 42))

    def draw(index: int, motion: bool) -> str:
        output = Console(width=80, force_terminal=True, record=True)
        output.print(
            render_story(
                view,
                Frame(index, 1090, "Overview"),
                width=80,
                height=24,
                plain=False,
                motion=motion,
            )
        )
        return output.export_text()

    assert draw(0, True) != draw(1, True)
    assert draw(0, False) == draw(1, False)
    assert "█" in draw(0, False)


def test_interactive_page_indicator_is_present(tmp_path: Path) -> None:
    from verdict.orchestration.story_pages import Frame, render_story

    identity = RepositoryIdentity(tmp_path, "owner", "repo")
    home = tmp_path / "home"
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", "story-42-" + "a" * 12)
    _bound(ledger)
    view = project(read_story(home, identity, 42))
    output = Console(width=80, force_terminal=True, record=True)
    output.print(
        render_story(
            view, Frame(0, 1090, "Overview"), width=80, height=24, plain=False, motion=False
        )
    )
    assert "[1 Overview]  2 Events  | Left/Right  r refresh  q quit" in output.export_text()


def test_story_watch_parser_accepts_no_motion() -> None:
    import argparse

    from verdict.commands import parsers_story

    parser = argparse.ArgumentParser()
    parsers_story.register(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["story", "watch", "42", "--no-motion"])
    assert args.story_command == "watch"
    assert args.number == 42
    assert args.no_motion is True


def test_story_watch_dispatch_calls_read_only_watch(monkeypatch) -> None:
    import argparse
    import sys
    import types

    from verdict.commands import parsers_story
    from verdict.commands.dispatch import dispatch

    calls = []
    module = types.ModuleType("verdict.story_watch")
    module.watch_story = lambda number, no_motion=False: calls.append((number, no_motion)) or 7
    monkeypatch.setitem(sys.modules, "verdict.story_watch", module)
    parser = argparse.ArgumentParser()
    parsers_story.register(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["story", "watch", "42", "--no-motion"])
    with pytest.raises(SystemExit) as exc:
        dispatch(parser, args)
    assert exc.value.code == 7
    assert calls == [(42, True)]


@pytest.mark.parametrize("number", [0, -1])
def test_story_watch_dispatch_rejects_nonpositive_number(number: int, capsys) -> None:
    import argparse

    from verdict.commands import parsers_story
    from verdict.commands.dispatch import dispatch

    parser = argparse.ArgumentParser()
    parsers_story.register(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["story", "watch", str(number)])
    with pytest.raises(SystemExit) as exc:
        dispatch(parser, args)
    assert exc.value.code == 2
    assert "issue must be positive" in capsys.readouterr().err


def test_story_watch_plain_snapshot_reads_without_mutating_state(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    import io

    from rich.console import Console

    from verdict.story_watch import watch_story

    identity = RepositoryIdentity(tmp_path, "owner", "repo")
    home = tmp_path / "home"
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", "story-42-" + "a" * 12)
    _bound(ledger)
    before = ledger.path.read_bytes()
    monkeypatch.setenv("NO_COLOR", "")
    monkeypatch.setattr("verdict.repository_identity.resolve_repository", lambda _root: identity)
    console = Console(file=io.StringIO(), force_terminal=True, width=40, height=24)
    assert watch_story(42, root=tmp_path, home=home, console=console) == 0
    assert ledger.path.read_bytes() == before
    assert not any(path.name == "events.jsonl" for path in home.rglob("*"))
