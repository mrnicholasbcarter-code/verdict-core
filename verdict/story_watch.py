"""Read-only projection helpers for durable story lifecycle state."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from verdict.paths import verdict_home as resolve_home
from verdict.repository_identity import RepositoryIdentity, classify_diagnostic
from verdict.story_lifecycle.budget import fold_budget
from verdict.story_lifecycle.ledger import (
    LedgerCorruptError,
    SchemaVersionUnsupportedError,
    StageEntry,
    StageLedger,
)
from verdict.story_lifecycle.machine import TRANSITIONS, StoryEvent, StoryState
from verdict.story_lifecycle.repository import checked_state_path


@dataclass(frozen=True, slots=True)
class Snapshot:
    story_id: str
    entries: tuple[StageEntry, ...]
    events: tuple[Any, ...] = ()
    warning: str = ""


@dataclass(frozen=True, slots=True)
class StoryView:
    story_id: str
    state: StoryState
    visited: frozenset[StoryState]
    blocked_from: str
    reason: str
    deadline: float
    budgets: tuple[tuple[str, int, int], ...]
    ledger_rows: tuple[tuple[int, str], ...]
    workers: tuple[tuple[str, str, str, int | None], ...] = ()
    moves: tuple[tuple[int, str, str, str], ...] = ()
    costs: tuple[tuple[int, str, str, int | None, int | None, float | None], ...] = ()
    pages: tuple[str, ...] = ("Overview", "Events")
    warning: str = ""


def _under_home(home: Path, path: Path) -> bool:
    current = home
    try:
        relative = path.relative_to(home)
    except ValueError:
        return False
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            return False
    return True


def read_story(
    home: Path, identity: RepositoryIdentity, number: int, *, previous: Snapshot | None = None
) -> Snapshot:
    root = home.resolve()
    lifecycle = checked_state_path(root, f"repos/{identity.key}/lifecycle")
    base = checked_state_path(root, f"repos/{identity.key}/lifecycle/stories")
    if not _under_home(root, lifecycle):
        raise ValueError("unsafe path")
    try:
        children = sorted(base.iterdir(), key=lambda path: path.name)
    except FileNotFoundError:
        raise LookupError("no ledger") from None
    candidates: list[tuple[float, str, tuple[StageEntry, ...]]] = []
    pattern = re.compile(r"story-([0-9]+)-[0-9a-f]{12}\Z")
    for child in children:
        match = pattern.fullmatch(child.name)
        if match is None or int(match.group(1)) != number:
            continue
        if not _under_home(root, child):
            raise ValueError("unsafe path")
        ledger = StageLedger(lifecycle, child.name, reject_symlinks=True)
        try:
            entries = tuple(ledger.fold())
        except SchemaVersionUnsupportedError:
            raise
        except LedgerCorruptError:
            raise
        except (KeyError, TypeError, ValueError, OSError) as exc:
            raise LedgerCorruptError(1, "invalid ledger") from exc
        bound = [entry for entry in entries if entry.kind == "story_bound"]
        if not bound:
            continue
        if len(bound) != 1 or any(
            entry.kind != "lease" or entry.fields.get("action") not in {"acquire", "release"}
            for entry in entries[: bound[0].seq - 1]
        ):
            raise LedgerCorruptError(bound[-1].seq, "invalid binding")
        fold_budget(list(entries))
        candidates.append((bound[0].fields["story_started_at"], child.name, entries))
    if not candidates:
        raise LookupError("no ledger")
    if previous is not None:
        old = next((item for item in candidates if item[1] == previous.story_id), None)
        if (
            old is None
            or len(old[2]) < len(previous.entries)
            or any(
                old[2][index].sha256 != entry.sha256 for index, entry in enumerate(previous.entries)
            )
        ):
            raise RuntimeError("ledger_changed")
    candidates.sort(key=lambda item: (item[0], item[1]))
    _, story_id, entries = candidates[-1]
    return Snapshot(story_id, entries)


def safe_label(value: object, limit: int) -> str:
    if not isinstance(value, str) or not value:
        return "?"
    classification = classify_diagnostic(value, command="story-watch", max_bytes=8192)
    if not classification.checked or classification.withheld:
        return "[withheld]"
    from verdict.terminal_ui import clean

    text = clean(value)
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    text = " ".join(text.split()).encode("ascii", "replace").decode("ascii")
    if len(text) > limit:
        return text[: max(0, limit - 3)] + "..."
    return text


def project(snapshot: Snapshot) -> StoryView:
    budget = fold_budget(list(snapshot.entries))
    state = StoryState.INTAKE
    visited = {state}
    blocked_from = ""
    reason = ""
    rows: list[tuple[int, str]] = []
    for entry in snapshot.entries:
        fields = entry.fields
        if entry.kind == "transition":
            try:
                source = StoryState(fields["from"])
                event = StoryEvent(fields["event"])
                target = StoryState(fields["to"])
                allowed = TRANSITIONS[(source, event)].target
            except (KeyError, ValueError, TypeError):
                raise ValueError(f"invalid transition seq={entry.seq}") from None
            if source != state or allowed != target:
                raise ValueError(f"invalid transition seq={entry.seq}")
            state = target
            visited.add(state)
            if state == StoryState.BLOCKED:
                blocked_from = source.value
                reason = safe_label(fields.get("reason"), 120)
            elif state in {StoryState.FAILED, StoryState.CANCELLED}:
                blocked_from = source.value
                reason = ""
            else:
                if source == StoryState.BLOCKED:
                    blocked_from = ""
                reason = ""
        if entry.kind == "debit":
            rows.append(
                (
                    entry.seq,
                    f"L{entry.seq} debit {safe_label(fields.get('budget'), 32)} +{fields.get('amount', '?')}",
                )
            )
        elif entry.kind == "transition":
            rows.append(
                (
                    entry.seq,
                    f"L{entry.seq} {safe_label(fields.get('from'), 32)} -> {safe_label(fields.get('to'), 32)} {safe_label(fields.get('event'), 32)}",
                )
            )
        else:
            rows.append((entry.seq, f"L{entry.seq} {safe_label(entry.kind, 32)}"))
    ceilings = snapshot.entries[
        next(i for i, e in enumerate(snapshot.entries) if e.kind == "story_bound")
    ].fields["ceilings"]
    budgets = tuple((name, budget.spent[name], limit) for name, limit in sorted(ceilings.items()))
    return StoryView(
        snapshot.story_id,
        state,
        frozenset(visited),
        blocked_from,
        reason,
        budget.deadline,
        budgets,
        tuple(rows),
        pages=("Overview", "Events"),
        warning=snapshot.warning,
    )


def navigate(page: str, pages: tuple[str, ...], key: str) -> str:
    if not pages:
        return page
    if key in {"LEFT", "RIGHT"}:
        current = pages.index(page) if page in pages else 0
        step = -1 if key == "LEFT" else 1
        return pages[(current + step) % len(pages)]
    if key in {"1", "2", "3", "4"}:
        index = int(key) - 1
        expected = ("Overview", "Events", "Swarm", "Cost")[index]
        return expected if expected in pages else page
    return page


def watch_story(
    number: int,
    *,
    no_motion: bool = False,
    root: Path | None = None,
    home: Path | None = None,
    console: Any = None,
    key_reader: Any = None,
    clock: Any = None,
    wall: Any = None,
    max_iterations: int = 86400,
) -> int:
    """Inspect a durable story; this path never invokes lifecycle actions."""
    import os
    import sys
    import time

    from rich.console import Console

    from verdict.design import presentation_mode
    from verdict.orchestration.cockpit_nav import _RealKeyReader
    from verdict.repository_identity import resolve_repository

    monotonic = clock or time.monotonic
    epoch = wall or time.time
    output = console or Console()
    origin = (root or Path.cwd()).resolve()
    state_home = (home or resolve_home()).resolve()
    try:
        identity = resolve_repository(origin)
    except Exception:
        print("story watch: repository unavailable", file=sys.stderr)
        return 1
    mode = presentation_mode(output.file, env=dict(os.environ))
    plain = mode.color is False
    if plain:
        output = Console(
            file=output.file, force_terminal=False, color_system=None, width=mode.width
        )
        try:
            snapshot = read_story(state_home, identity, number)
            view = project(snapshot)
            from verdict.orchestration.story_pages import Frame, render_story

            for page in view.pages:
                output.print(
                    render_story(
                        view,
                        Frame(0, epoch(), page),
                        width=mode.width,
                        height=1000,
                        plain=True,
                        motion=False,
                    )
                )
            return 0
        except LookupError:
            print(f"story watch: no ledger for #{number}", file=sys.stderr)
            return 1
        except SchemaVersionUnsupportedError:
            print("story watch: ledger_schema_unsupported", file=sys.stderr)
            return 1
        except LedgerCorruptError as exc:
            print(f"story watch: ledger_corrupt seq={exc.seq}", file=sys.stderr)
            return 1
        except ValueError:
            print("story watch: invalid transition seq=1", file=sys.stderr)
            return 1
    from rich.live import Live

    reader = key_reader or _RealKeyReader()
    page = "Overview"
    live = Live(console=output, refresh_per_second=10, transient=False, auto_refresh=False)
    iterations = 0
    force_refresh = False
    last_view = None
    last_snapshot = None
    next_poll = monotonic()
    frozen_wall: float | None = None
    terminal = False
    try:
        live.start(refresh=False)
        while iterations < max_iterations:
            iterations += 1
            now = monotonic()
            if last_view is None:
                snapshot = read_story(state_home, identity, number, previous=last_snapshot)
                view = project(snapshot)
                last_snapshot = snapshot
                last_view = view
                force_refresh = False
                next_poll = now + 1.0
                if view.state in {StoryState.DONE, StoryState.FAILED, StoryState.CANCELLED}:
                    terminal = True
                    frozen_wall = epoch()
            else:
                view = last_view
            page = page if page in view.pages else "Overview"
            from verdict.orchestration.story_pages import Frame, render_story

            live.update(
                render_story(
                    view,
                    Frame(
                        int(monotonic() * 10),
                        frozen_wall if frozen_wall is not None else epoch(),
                        page,
                    ),
                    width=mode.width,
                    height=output.height,
                    plain=False,
                    motion=mode.animate and not no_motion,
                ),
                refresh=True,
            )
            try:
                key = reader.read(timeout=0.05)
            except EOFError:
                return 0
            if key == "q":
                return 0
            if key == "r" and not terminal:
                force_refresh = True
            page = navigate(page, view.pages, key or "")
            now = clock() if clock is not None else monotonic()
            if not terminal and (force_refresh or now >= next_poll):
                snapshot = read_story(state_home, identity, number, previous=last_snapshot)
                view = project(snapshot)
                last_snapshot = snapshot
                last_view = view
                force_refresh = False
                next_poll = now + 1.0
                if view.state in {StoryState.DONE, StoryState.FAILED, StoryState.CANCELLED}:
                    terminal = True
                    frozen_wall = epoch()
            if iterations >= max_iterations:
                break
        print("story watch: iteration limit reached", file=sys.stderr)
        return 0
    except KeyboardInterrupt:
        return 130
    except LookupError:
        print(f"story watch: no ledger for #{number}", file=sys.stderr)
        return 1
    except SchemaVersionUnsupportedError:
        print("story watch: ledger_schema_unsupported", file=sys.stderr)
        return 1
    except LedgerCorruptError as exc:
        print(f"story watch: ledger_corrupt seq={exc.seq}", file=sys.stderr)
        return 1
    except RuntimeError:
        print("story watch: ledger_changed", file=sys.stderr)
        return 1
    except Exception:
        print("story watch: state unavailable", file=sys.stderr)
        return 1
    finally:
        live.stop()
        reader.close()


__all__ = [
    "Snapshot",
    "StoryView",
    "navigate",
    "project",
    "read_story",
    "safe_label",
    "watch_story",
]
