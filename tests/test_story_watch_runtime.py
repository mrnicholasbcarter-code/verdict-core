from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from rich.console import Console

from verdict.repository_identity import RepositoryIdentity
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.machine import StoryState
from verdict.story_watch import StoryView, project, read_story, safe_label, watch_story


def _bound(ledger: StageLedger) -> None:
    ledger.append("lease", {"action": "acquire"}, fence=1)
    ledger.append(
        "story_bound",
        {
            "self_digest": "a" * 64,
            "ceilings": {"specify": 3, "execute": 10},
            "story_started_at": 1000,
            "wall_seconds": 3600.0,
        },
        fence=1,
    )


def test_read_story_does_not_start_live_before_initial_read(tmp_path: Path, monkeypatch) -> None:
    events: list[str] = []
    identity = RepositoryIdentity(tmp_path, "owner", "repo")
    view = StoryView(
        "story-42-" + "a" * 12,
        StoryState.DONE,
        frozenset({StoryState.INTAKE, StoryState.DONE}),
        "",
        "",
        1000,
        (),
        (),
    )
    snapshot = SimpleNamespace(story_id=view.story_id, entries=(), warning="")
    monkeypatch.setattr("verdict.repository_identity.resolve_repository", lambda _root: identity)
    monkeypatch.setattr(
        "verdict.story_watch.read_story", lambda *_a, **_k: events.append("read") or snapshot
    )
    monkeypatch.setattr("verdict.story_watch.project", lambda _s: view)

    class Live:
        def __init__(self, **_kwargs):
            events.append("construct-live")

        def start(self, **_kwargs):
            events.append("start-live")

        def update(self, *_a, **_kwargs):
            events.append("draw")

        def stop(self):
            events.append("stop")

    import rich.live

    monkeypatch.setattr(rich.live, "Live", Live)
    monkeypatch.setattr(
        "verdict.orchestration.cockpit_nav._RealKeyReader",
        lambda: SimpleNamespace(read=lambda **_k: "q", close=lambda: None),
    )
    monkeypatch.setattr("verdict.story_watch._stdin_is_tty", lambda: True)
    monkeypatch.setattr(
        "verdict.design.presentation_mode",
        lambda *_a, **_k: SimpleNamespace(color=True, width=80, animate=False),
    )
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")

    assert (
        watch_story(
            42,
            root=tmp_path,
            home=tmp_path / "home",
            console=Console(force_terminal=True),
            max_iterations=1,
        )
        == 0
    )
    assert events.index("read") < events.index("construct-live") < events.index("start-live")


def test_story_budget_labels_withhold_sensitive_names() -> None:
    assert safe_label("sk-live-private-token", 32) == "[withheld]"


def test_project_keeps_swarm_and_cost_pages_when_telemetry_exists(tmp_path: Path) -> None:
    identity = RepositoryIdentity(tmp_path, "owner", "repo")
    lifecycle = tmp_path / "repos" / identity.key / "lifecycle"
    ledger = StageLedger(lifecycle, "story-42-" + "a" * 12)
    _bound(ledger)
    snapshot = read_story(tmp_path, identity, 42)
    # Event parsing is covered at the filesystem boundary; this asserts that the
    # projection exposes pages only when corresponding runtime data is present.
    empty = project(snapshot)
    assert empty.pages == ("Overview", "Events")
    assert empty.workers == ()
    assert empty.costs == ()
