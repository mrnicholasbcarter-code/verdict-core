"""Story-watch page composition using the shared cockpit section primitives."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from rich.console import Group, RenderableType
from rich.text import Text

from verdict.orchestration.tui import _section
from verdict.story_lifecycle.machine import StoryState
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


_TITLE_MASKS = {
    "A": (2, 5, 7, 5, 5),
    "C": (7, 4, 4, 4, 7),
    "E": (7, 4, 6, 4, 7),
    "I": (7, 2, 2, 2, 7),
    "M": (5, 7, 7, 5, 5),
    "N": (5, 7, 7, 7, 5),
    "O": (7, 5, 5, 5, 7),
    "R": (6, 5, 6, 5, 5),
    "S": (7, 4, 7, 1, 7),
    "T": (7, 2, 2, 2, 2),
    "V": (5, 5, 5, 5, 2),
    "W": (5, 5, 7, 7, 5),
}
_STAGES = (
    StoryState.INTAKE,
    StoryState.RESEARCH,
    StoryState.SPECIFY,
    StoryState.WAIT_APPROVAL,
    StoryState.PLAN,
    StoryState.EXECUTE,
    StoryState.VERIFY,
    StoryState.DELIVER,
    StoryState.WAIT_CHECKS,
    StoryState.READY,
    StoryState.WAIT_MERGE,
    StoryState.CLOSEOUT,
    StoryState.DONE,
)


def _title(page: str, *, plain: bool) -> tuple[Text, ...]:
    label = page.upper()
    if any(letter not in _TITLE_MASKS for letter in label):
        return (Text(label),)
    return tuple(
        Text(
            " ".join(
                "".join(
                    ("#" if plain else "█") if _TITLE_MASKS[letter][row] & (1 << (2 - col)) else " "
                    for col in range(3)
                )
                for letter in label
            )
        )
        for row in range(5)
    )


def _clip(value: str, width: int) -> str:
    if width < 1:
        return ""
    return (
        value if len(value) <= width else value[: max(0, width - 3)] + ("..." if width >= 4 else "")
    )


def _ladder(view: StoryView, frame: Frame, *, width: int, plain: bool, motion: bool) -> Text:
    stages = list(_STAGES)
    stages.extend(
        state
        for state in (
            StoryState.CI_REPAIR,
            StoryState.WAIT_FRESHNESS,
            StoryState.WAIT_CONFIRMATION,
            StoryState.RECOVERING,
        )
        if state in view.visited
    )
    cols = max(1, min(3, max(1, width - 4) // 21))
    rows = [""] * ((len(stages) + cols - 1) // cols)
    source = next((stage for stage in stages if stage.value == view.blocked_from), None)
    if view.state in {StoryState.FAILED, StoryState.CANCELLED} and view.blocked_from:
        source = next((stage for stage in stages if stage.value == view.blocked_from), None)
    for index, state in enumerate(stages):
        if state == source and view.state == StoryState.BLOCKED:
            glyph = "#"
        elif state == source and view.state in {StoryState.FAILED, StoryState.CANCELLED}:
            glyph = "!"
        elif (
            state == view.state
            and motion
            and not plain
            and view.state not in {StoryState.DONE, StoryState.FAILED, StoryState.CANCELLED}
        ):
            glyph = ("●", "●", "◉", "◉", "○", "○", "◉", "◉")[frame.index % 8]
        elif state == view.state:
            glyph = ">"
        elif state in view.visited:
            glyph = "+"
        else:
            glyph = "o"
        cell = f"{glyph} {state.value}"
        row, col = divmod(index, cols)
        rows[row] += ("   " if col else "") + cell
    return Text("\n".join(row.rstrip() for row in rows))


def _overview(
    view: StoryView, frame: Frame, *, width: int, plain: bool, motion: bool
) -> list[RenderableType]:
    main = _ladder(view, frame, width=width, plain=plain, motion=motion)
    budgets = Text()
    for name, used, limit in view.budgets:
        budgets.append(f"{name} {used}/{limit}\n")
    return [
        _section("Stages", main, plain=plain, width=width),
        _section("Budgets used/limit", budgets, plain=plain, width=width),
    ]


def render_story(
    view: StoryView, frame: Frame, *, width: int, height: int, plain: bool, motion: bool
) -> RenderableType:
    compact = width < 48 or height < 22
    body: list[RenderableType] = (
        [Text(frame.page.upper())] if compact else list(_title(frame.page, plain=plain))
    )
    identity = Text(f"#{view.story_id} | {view.state.value}")
    if view.blocked_from and view.state in {
        StoryState.BLOCKED,
        StoryState.FAILED,
        StoryState.CANCELLED,
    }:
        identity.append(f" from {view.blocked_from}")
    identity.append(f" | L{view.ledger_rows[-1][0] if view.ledger_rows else 0}")
    body.append(Text(_clip(identity.plain, width)))
    if view.state == StoryState.BLOCKED:
        body.append(Text(_clip(f"Reason: {view.reason}", width)))
    remaining = max(0, int(view.deadline - frame.now + 0.999999))
    deadline = datetime.fromtimestamp(view.deadline, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    body.append(
        Text(
            _clip(
                f"Wall {remaining // 3600:02d}:{remaining // 60 % 60:02d}:{remaining % 60:02d} left | deadline {deadline}",
                width,
            )
        )
    )
    if compact:
        body.extend(_overview(view, frame, width=width, plain=plain, motion=motion and not plain))
        return Group(*body)
    if frame.page == "Events":
        events = Text("\n".join(row for _, row in reversed(view.ledger_rows)) or "No ledger events")
        body.append(_section("Ledger / newest first", events, plain=plain, width=width))
    else:
        body.extend(_overview(view, frame, width=width, plain=plain, motion=motion and not plain))
    if not plain:
        pages = ("Overview", "Events", "Swarm", "Cost")
        visible = [page for page in pages if page in view.pages]
        labels = [
            f"[{index} {page}]" if page == frame.page else f"{index} {page}"
            for index, page in enumerate(pages, 1)
            if page in visible
        ]
        footer = "  ".join(labels) + "  | Left/Right  r refresh  q quit"
        if width < 64 or len(footer) > width:
            footer = (
                " ".join(
                    f"[{index}]" if page == frame.page else str(index)
                    for index, page in enumerate(pages, 1)
                    if page in visible
                )
                + " | < > r q"
            )
        body.append(Text(_clip(footer, width)))
    return Group(*body)


__all__ = ["Frame", "render_story"]
