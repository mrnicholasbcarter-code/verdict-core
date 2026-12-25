"""Story-watch page composition using the shared cockpit section primitives."""

from __future__ import annotations

from dataclasses import dataclass

from rich.console import Group, RenderableType
from rich.text import Text

from verdict.orchestration.tui import _section
from verdict.story_watch import StoryView


@dataclass(frozen=True, slots=True)
class Frame:
    index: int
    now: float
    page: str
    switch_at: int | None = None
    arrival_at: int | None = None
    previous_seq: int = 0
    previous_move_seq: int = 0


def render_story(
    view: StoryView, frame: Frame, *, width: int, height: int, plain: bool, motion: bool
) -> RenderableType:
    identity = Text(f"#{view.story_id}")
    identity.append(f" | {view.state.value}")
    if view.state.value == "BLOCKED" and view.blocked_from:
        identity.append(f" from {view.blocked_from}")
    identity.append(f" | L{view.ledger_rows[-1][0] if view.ledger_rows else 0}")
    if frame.page == "Events":
        body = Text("\n".join(row for _, row in reversed(view.ledger_rows)) or "No ledger events")
        sections: list[RenderableType] = [
            _section("Ledger / newest first", body, plain=plain, width=width)
        ]
    else:
        body = Text()
        body.append(f"State: {view.state.value}\n")
        if view.state.value == "BLOCKED":
            body.append(f"Reason: {view.reason}\n")
        remaining = max(0, int(view.deadline - frame.now + 0.999999))
        body.append(
            f"Wall {remaining // 3600:02d}:{remaining // 60 % 60:02d}:{remaining % 60:02d} left\n"
        )
        for name, used, limit in view.budgets:
            body.append(f"{name} {used}/{limit}\n")
        sections = [_section("Stages", body, plain=plain, width=width)]
    return Group(Text(frame.page.upper()), identity, *sections)


__all__ = ["Frame", "render_story"]
