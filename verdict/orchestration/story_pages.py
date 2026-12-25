"""Story-watch page composition using the shared cockpit section primitives."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone

from rich.cells import cell_len, set_cell_size
from rich.console import Group, RenderableType
from rich.text import Text

from verdict.orchestration.tui import _section
from verdict.story_lifecycle.machine import StoryState
from verdict.story_watch import StoryView
from verdict.terminal_ui import TOKENS


@dataclass(frozen=True, slots=True)
class Frame:
    index: int
    now: float
    page: str
    switch_at: int | None = None
    arrival_at: int | None = None
    previous_seq: int = 0
    previous_move_seq: int = 0
    worker_flashes: tuple[tuple[str, int], ...] = ()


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
_PAGES = ("Overview", "Events", "Swarm", "Cost")
_TERMINAL = frozenset({StoryState.DONE, StoryState.FAILED, StoryState.CANCELLED})


def _style(token: str, plain: bool) -> str:
    return "" if plain else TOKENS[token]


def _clip(value: str, width: int) -> str:
    if width < 1:
        return ""
    if cell_len(value) <= width:
        return value
    if width < 4:
        return set_cell_size(value, width)
    return set_cell_size(value, width - 3) + "..."


def _clip_text(value: Text, width: int) -> Text:
    if not value.plain or width <= 0:
        return Text("")
    if cell_len(value.plain) <= width:
        return value
    if width < 4:
        return Text(set_cell_size(value.plain, width), style=value.style or "")
    result = value.copy()
    result.truncate(width - 3, overflow="crop", pad=False)
    result.append("...", style=value.style or "")
    return result


def _title_text(
    page: str, *, width: int, height: int, frame: Frame, plain: bool, motion: bool
) -> list[Text]:
    label = page.upper()
    compact = width < 48 or height < 15
    if compact or any(letter not in _TITLE_MASKS for letter in label):
        return [Text(label, style=_style("PRIMARY", plain))]
    pad = 0
    age = -1
    if motion and frame.switch_at is not None:
        age = frame.index - frame.switch_at
        if 0 <= age <= 3:
            pad = 3 - age
    token = "PRIMARY"
    if motion and 0 <= age <= 3:
        token = ("MUTED", "SECONDARY", "PRIMARY", "PRIMARY")[age]
    lines = []
    for row in range(5):
        built = Text(" " * pad, style=_style(token, plain))
        built.append(
            " ".join(
                "".join(
                    ("█" if not plain else "#")
                    if _TITLE_MASKS[letter][row] & (1 << (2 - col))
                    else " "
                    for col in range(3)
                )
                for letter in label
            ),
            style=_style(token, plain),
        )
        lines.append(built)
    return lines


def _identity(view: StoryView, *, width: int, plain: bool) -> Text:
    ledger_seq = max((row[0] for row in view.ledger_rows), default=0)
    source = ""
    if view.blocked_from and view.state in {
        StoryState.BLOCKED,
        StoryState.FAILED,
        StoryState.CANCELLED,
    }:
        source = f" from {view.blocked_from}"
    display_id = view.story_id
    short_id = display_id
    if view.story_id.startswith("story-"):
        parts = view.story_id[len("story-") :].split("-", 1)
        if len(parts) == 2:
            short_id = f"#{parts[0]}"
            display_id = f"#{parts[0]} {parts[1]}"
        else:
            display_id = f"#{parts[0]}"
            short_id = display_id
    else:
        display_id = f"#{display_id}"
        short_id = display_id
    full = f"{display_id} | {view.state.value}{source} | L{ledger_seq}"
    if not plain and cell_len(full) > width:
        full = f"{short_id} {view.state.value}{source} | L{ledger_seq}"
    return _clip_text(Text(full), width)


def _wall(view: StoryView, frame: Frame, *, width: int, plain: bool) -> Text:
    try:
        if not math.isfinite(view.deadline):
            raise ValueError
        deadline = datetime.fromtimestamp(view.deadline, timezone.utc).strftime(
            "%Y-%m-%d %H:%M:%S UTC"
        )
    except (ValueError, OverflowError, OSError):
        return Text(_clip("Wall ? | deadline ?", width))
    remaining_raw = view.deadline - frame.now
    if remaining_raw <= 0:
        text = f"Wall 00:00:00 expired | deadline {deadline}"
    else:
        remaining = max(0, math.ceil(remaining_raw))
        text = (
            f"Wall {remaining // 3600:02d}:{remaining // 60 % 60:02d}:"
            f"{remaining % 60:02d} left | deadline {deadline}"
        )
    return Text(_clip(text, width))


def _columns(width: int) -> int:
    return max(1, min(3, max(1, width) // 21))


def _grid_lines(
    cells: list[tuple[str, str, str]],
    *,
    width: int,
    plain: bool,
    max_rows: int | None = None,
    focus: int | None = None,
) -> list[Text]:
    cols = _columns(width)
    pad = max(1, (width if plain else width + 2) // cols)
    rows = [Text() for _ in range((len(cells) + cols - 1) // cols)]
    for index, (glyph, label, token) in enumerate(cells):
        row, col = divmod(index, cols)
        cell = Text()
        style = _style(token, plain) if token else ""
        if glyph:
            cell.append(glyph, style=style)
            cell.append(f" {label}", style=style)
        else:
            cell.append(label, style=style)
        line = rows[row]
        line.append_text(cell)
        if col < cols - 1:
            line.append(" " * max(0, pad - cell_len(cell.plain)))
    if max_rows is not None and len(rows) > max_rows:
        focus_row = 0 if focus is None else focus // cols
        rows_all = len(rows)
        window = max(1, max_rows)
        start = max(0, min(rows_all - window, focus_row - window // 2))
        rows = rows[start : start + window]
    return rows


def _ladder(
    view: StoryView,
    frame: Frame,
    *,
    width: int,
    plain: bool,
    motion: bool,
    max_rows: int | None = None,
) -> Text:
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
    source = next((stage for stage in stages if stage.value == view.blocked_from), None)
    active_index = frame.index % 8
    cells: list[tuple[str, str, str]] = []
    for state in stages:
        if state == source and view.state == StoryState.BLOCKED:
            glyph, token = "#", "WARNING"
        elif state == source and view.state in {StoryState.FAILED, StoryState.CANCELLED}:
            glyph, token = "!", "ERROR"
        elif state == view.state and motion and view.state not in _TERMINAL:
            glyph = ("●", "●", "◉", "◉", "○", "○", "◉", "◉")[active_index]
            token = "MUTED" if active_index in {4, 5} else "PRIMARY"
        elif state == view.state:
            glyph, token = ">", "PRIMARY"
        elif state in view.visited:
            glyph, token = "+", "PRIMARY"
        else:
            glyph, token = "o", "MUTED"
        cells.append((glyph, state.value, token))
    focus_state = (
        source
        if source is not None
        and view.state in {StoryState.BLOCKED, StoryState.FAILED, StoryState.CANCELLED}
        else view.state
    )
    focus = stages.index(focus_state) if focus_state in stages else 0
    rows = _grid_lines(cells, width=width, plain=plain, max_rows=max_rows, focus=focus)
    return Text("\n").join(rows)


def _budget_cells(view: StoryView) -> list[tuple[str, str, str]]:
    return [("", f"{name} {used}/{limit}", "") for name, used, limit in view.budgets]


def _budgets(
    view: StoryView, *, width: int, plain: bool = False, max_rows: int | None = None
) -> Text:
    rows = _grid_lines(_budget_cells(view), width=width, plain=plain, max_rows=max_rows)
    return Text("\n").join(rows)


def _cap16(value: str) -> str:
    return value if cell_len(value) <= 16 else _clip(value, 16)


def _events(view: StoryView, frame: Frame, *, width: int, plain: bool, motion: bool) -> Text:
    if not view.ledger_rows:
        return Text("No ledger events")
    text = Text()
    for index, (seq, label) in enumerate(view.ledger_rows):
        if index:
            text.append("\n")
        if motion:
            if seq > frame.previous_seq and frame.arrival_at is not None:
                age = frame.index - frame.arrival_at
                if 0 <= age <= 3:
                    glyph = ("·", "›", "»", "›")[age]  # noqa: RUF001
                    text.append(glyph, style=_style("PRIMARY", plain))
                    text.append(" ")
                else:
                    text.append("  ")
            else:
                text.append("  ")
        line = label
        if cell_len(line) > max(0, width - (2 if motion else 0)):
            line = _clip(line, max(0, width - (2 if motion else 0)))
        text.append(line)
    return text


def _swarm(view: StoryView, frame: Frame, *, width: int, plain: bool, motion: bool) -> Text:
    text = Text()
    text.append("node state att route")
    spinner = ("|", "/", "-", "\\")[frame.index % 4]
    flashes = dict(frame.worker_flashes)
    for node, state, route, attempt in view.workers:
        text.append("\n")
        flash_age = frame.index - flashes[node] if node in flashes else 99
        node_style = _style("PRIMARY", plain) if motion and 0 <= flash_age <= 3 else ""
        text.append(_cap16(node), style=node_style)
        state_text = state
        if motion and node in view.spinning and state == "RUNNING":
            state_text = f"{spinner} RUNNING"
        text.append(f" {state_text} {attempt if attempt is not None else '?'} {_cap16(route)}")
    for seq, node, from_route, to_route in view.moves:
        text.append("\n")
        if plain:
            glyph = "~"
            token = ""
        else:
            glyph = "↻"
            token = "WARNING"
        if motion and seq > frame.previous_move_seq and frame.arrival_at is not None:
            age = frame.index - frame.arrival_at
            if 0 <= age <= 5:
                glyph = "↻"
                token = ("WARNING", "PRIMARY", "WARNING", "PRIMARY", "WARNING", "WARNING")[age]
        text.append(glyph, style=_style(token, plain) if token else "")
        text.append(f" R{seq} {_cap16(node)} {_cap16(from_route)} -> {_cap16(to_route)}")
    line = _clip(text.plain, width)
    if line == text.plain:
        return text
    return Text(line)


def _costs(view: StoryView, *, width: int, plain: bool) -> Text:
    text = Text()
    text.append("seq node route in out USD")
    for seq, node, route, tokens_in, tokens_out, usd in view.costs:
        text.append("\n")
        text.append(
            f"R{seq} {_cap16(node)} {_cap16(route)} "
            f"{tokens_in if tokens_in is not None else '?'} "
            f"{tokens_out if tokens_out is not None else '?'} "
            f"{repr(usd) if usd is not None else '?'}"
        )
    line = _clip(text.plain, width)
    return text if line == text.plain else Text(line)


def _page_body(
    view: StoryView, frame: Frame, *, width: int, plain: bool, motion: bool
) -> list[Text]:
    if frame.page == "Events":
        return [_events(view, frame, width=width, plain=plain, motion=motion)]
    if frame.page == "Swarm":
        return [_swarm(view, frame, width=width, plain=plain, motion=motion)]
    if frame.page == "Cost":
        return [_costs(view, width=width, plain=plain)]
    return [
        _ladder(view, frame, width=width, plain=plain, motion=motion),
        _budgets(view, width=width, plain=plain),
    ]


def _footer(view: StoryView, frame: Frame, *, width: int) -> Text:
    visible = [page for page in _PAGES if page in view.pages]
    labels = [
        f"[{index} {page}]" if page == frame.page else f"{index} {page}"
        for index, page in enumerate(_PAGES, 1)
        if page in visible
    ]
    footer = "  ".join(labels) + "  | Left/Right  r refresh  q quit"
    if width < 64 or cell_len(footer) > width:
        footer = (
            " ".join(
                f"[{index}]" if page == frame.page else str(index)
                for index, page in enumerate(_PAGES, 1)
                if page in visible
            )
            + " | < > r q"
        )
    return Text(_clip(footer, width))


def _plain_lines(view: StoryView, frame: Frame, *, width: int) -> list[str]:
    entries: list[list[str]] = []
    head: list[str] = [frame.page.upper(), _identity(view, width=width, plain=True).plain]
    if view.state == StoryState.BLOCKED:
        head.append(_clip(f"Reason: {view.reason}", width))
    if view.warning:
        head.append(_clip(f"Warning: {view.warning}", width))
    head.append(_wall(view, frame, width=width, plain=True).plain)
    entries.append(head)
    if frame.page == "Events":
        rows = [label for _, label in view.ledger_rows] or ["No ledger events"]
        entries.append(["Ledger / newest first", *rows])
    elif frame.page == "Swarm":
        body = _swarm(view, frame, width=max(1, width), plain=True, motion=False).plain
        entries.append(["EXECUTE / last recorded", *body.split("\n")])
    elif frame.page == "Cost":
        body = _costs(view, width=max(1, width), plain=True).plain
        entries.append(["EXECUTE / reported attempts only", *body.split("\n")])
    else:
        ladder = _ladder(view, frame, width=width, plain=True, motion=False, max_rows=None).plain
        budget_lines = _budgets(view, width=width, plain=True).plain.split("\n")
        entries.append(["Stages", *ladder.split("\n")])
        entries.append(["Budgets used/limit", *budget_lines])
    lines: list[str] = [_clip(line, width) for line in entries[0]]
    for block in entries[1:]:
        lines.append("")
        lines.extend(_clip(line, width) for line in block)
    return lines


def _head(view: StoryView, frame: Frame, *, width: int) -> list[Text]:
    items: list[Text] = [_identity(view, width=width, plain=False)]
    if view.warning:
        items.append(Text(_clip(f"Warning: {view.warning}", width), style=_style("WARNING", False)))
    if view.state == StoryState.BLOCKED:
        items.append(Text(_clip(f"Reason: {view.reason}", width), style=_style("WARNING", False)))
    items.append(_wall(view, frame, width=width, plain=False))
    return items


def _borderless(view: StoryView, frame: Frame, *, width: int, height: int, motion: bool) -> Text:
    if height <= 1:
        return _clip_text(_identity(view, width=width, plain=False), width)
    extra: list[Text] = []
    if view.state == StoryState.BLOCKED:
        extra.append(Text(_clip(f"Reason: {view.reason}", width), style=_style("WARNING", False)))
    if view.warning:
        extra.append(Text(_clip(f"Warning: {view.warning}", width), style=_style("WARNING", False)))
    extra.append(_wall(view, frame, width=width, plain=False))
    if view.budgets:
        name, used, limit = view.budgets[0]
        extra.append(Text(_clip(f"{name} {used}/{limit}", width)))
    available = max(0, height - 2)
    extra = extra[:available]
    page_rows = max(0, height - 1 - len(extra) - 1)
    page_lines: list[Text] = []
    if page_rows > 0:
        if frame.page == "Overview":
            ladder = _ladder(
                view, frame, width=width, plain=False, motion=motion, max_rows=page_rows
            )
            page_lines = [Text(_clip(line, width)) for line in ladder.plain.split("\n")]
        else:
            blocks = _page_body(view, frame, width=width, plain=False, motion=motion)
            raw: list[str] = []
            for block in blocks:
                raw.extend(block.plain.split("\n"))
            page_lines = [Text(_clip(line, width)) for line in raw[:page_rows]]
    lines: list[Text] = [_identity(view, width=width, plain=False)]
    lines.extend(extra)
    lines.extend(page_lines)
    footer = _footer(view, frame, width=width)
    gap = max(0, height - len(lines) - 1)
    lines.extend(Text("") for _ in range(gap))
    lines.append(footer)
    built = Text()
    for index, line in enumerate(lines):
        if index:
            built.append("\n")
        built.append_text(line)
    return built


def render_story(
    view: StoryView, frame: Frame, *, width: int, height: int, plain: bool, motion: bool
) -> RenderableType:
    if plain:
        title = _title_text(
            frame.page, width=width, height=height, frame=frame, plain=True, motion=False
        )
        lines = _plain_lines(view, frame, width=width)
        return Text("\n".join([line.plain for line in title] + lines[1:]))
    effective_motion = motion and not plain and view.state not in _TERMINAL
    if height <= 1:
        return _clip_text(_identity(view, width=width, plain=False), width)
    if width < 32 or height < 14:
        return _borderless(view, frame, width=width, height=height, motion=effective_motion)
    title = _title_text(
        frame.page, width=width, height=height, frame=frame, plain=False, motion=effective_motion
    )
    head = _head(view, frame, width=width)
    footer = _footer(view, frame, width=width)
    panel_count = 2 if frame.page == "Overview" else 1
    body_budget = height - len(title) - len(head) - 1
    if body_budget < panel_count * 3:
        return _borderless(view, frame, width=width, height=height, motion=effective_motion)
    inner = max(1, width - 4)
    remaining = body_budget - 2 * panel_count
    if frame.page == "Overview":
        cols = _columns(inner)
        stage_count = len(_STAGES) + len([state for state in view.visited if state not in _STAGES])
        ladder_total = max(1, (stage_count + cols - 1) // cols)
        budget_total = max(1, (len(view.budgets) + cols - 1) // cols) if view.budgets else 1
        ladder_cap = max(1, math.floor(remaining * 0.6))
        budget_cap = max(1, remaining - ladder_cap)
        alloc_ladder = min(ladder_total, ladder_cap)
        alloc_budget = min(budget_total, budget_cap)
        spare = remaining - alloc_ladder - alloc_budget
        if spare > 0:
            add = min(spare, ladder_total - alloc_ladder)
            alloc_ladder += add
            spare -= add
            add = min(spare, budget_total - alloc_budget)
            alloc_budget += add
        panels: list[RenderableType] = [
            _section(
                "Stages",
                _ladder(
                    view,
                    frame,
                    width=inner,
                    plain=False,
                    motion=effective_motion,
                    max_rows=alloc_ladder,
                ),
                plain=False,
                width=width,
            ),
            _section(
                "Budgets used/limit",
                _budgets(view, width=inner, plain=False, max_rows=alloc_budget),
                plain=False,
                width=width,
            ),
        ]
        used_panel_rows = alloc_ladder + alloc_budget
    else:
        blocks = _page_body(view, frame, width=inner, plain=False, motion=effective_motion)
        raw_lines: list[str] = []
        for block in blocks:
            raw_lines.extend(block.plain.split("\n"))
        shown = raw_lines[:remaining]
        title_text = {
            "Events": "Ledger / newest first",
            "Swarm": "EXECUTE / last recorded",
            "Cost": "EXECUTE / reported attempts only",
        }[frame.page]
        panels = [_section(title_text, Text("\n".join(shown)), plain=False, width=width)]
        used_panel_rows = len(shown)
    used = len(title) + len(head) + used_panel_rows + 2 * panel_count + 1
    gap = max(0, height - used)
    body: list[RenderableType] = [*title, *head, *panels]
    body.extend(Text("") for _ in range(gap))
    body.append(footer)
    return Group(*body)


__all__ = ["Frame", "render_story"]
