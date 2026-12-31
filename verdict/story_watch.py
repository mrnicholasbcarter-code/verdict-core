"""Read-only projection helpers for durable story lifecycle state."""

from __future__ import annotations

import json
import math
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from verdict.orchestration.contracts import OrchestrationError
from verdict.paths import verdict_home as resolve_home
from verdict.repository_identity import RepositoryIdentity, classify_diagnostic
from verdict.story_lifecycle.budget import budget_fields, fold_budget
from verdict.story_lifecycle.ledger import (
    LedgerCorruptError,
    SchemaVersionUnsupportedError,
    StageEntry,
    StageLedger,
)
from verdict.story_lifecycle.machine import TRANSITIONS, StoryEvent, StoryState
from verdict.story_lifecycle.repository import checked_state_path

TERMINAL_STATES = frozenset({StoryState.DONE, StoryState.FAILED, StoryState.CANCELLED})


class NoLedgerError(LookupError):
    pass


class UnsafePathError(ValueError):
    pass


class StateUnavailableError(RuntimeError):
    pass


class InvalidBudgetError(ValueError):
    pass


class InvalidTransitionError(ValueError):
    def __init__(self, seq: int) -> None:
        super().__init__(f"invalid transition seq={seq}")
        self.seq = seq


class LedgerChangedError(RuntimeError):
    pass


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
    spinning: frozenset[str] = frozenset()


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


def _safe_state_path(root: Path, relative: str) -> Path:
    try:
        path = checked_state_path(root, relative)
    except ValueError as exc:
        raise UnsafePathError("unsafe path") from exc
    except OSError as exc:
        raise StateUnavailableError("state unavailable") from exc
    if not _under_home(root, path):
        raise UnsafePathError("unsafe path")
    return path


def _budget_name(state: str) -> str:
    if state == StoryState.CI_REPAIR.value:
        return "repair_attempts"
    return state.lower()


def _entries_terminal(entries: tuple[StageEntry, ...]) -> bool:
    for entry in entries:
        if entry.kind == "transition":
            try:
                target = StoryState(entry.fields.get("to"))
            except (ValueError, TypeError):
                continue
            if target in TERMINAL_STATES:
                return True
    return False


def _read_run_events(
    root: Path, identity: RepositoryIdentity, story_id: str
) -> tuple[tuple[Any, ...], str]:
    try:
        relative = f"repos/{identity.key}/runs/{story_id}/events.jsonl"
        run_path = _safe_state_path(root, relative)
        if not _under_home(root, run_path):
            return (), "run events unavailable"
        try:
            info = os.lstat(run_path)
        except FileNotFoundError:
            return (), ""
        except PermissionError:
            return (), "run events unavailable"
        except OSError:
            return (), "run events unavailable"
        if not stat.S_ISREG(info.st_mode):
            return (), "run events unavailable"
        from verdict.orchestration.receipt import _parse_events_bytes, _read_bytes_nofollow

        try:
            raw = _read_bytes_nofollow(run_path)
        except OrchestrationError:
            return (), "run events unavailable"
        if not raw:
            return (), ""
        cut = raw.rfind(b"\n")
        if cut < 0:
            return (), "run tail pending"
        prefix = raw[: cut + 1]
        incomplete = cut != len(raw) - 1
        try:
            prefix.decode("utf-8", errors="strict")
            lines = prefix.split(b"\n")[:-1]
            for seq, line in enumerate(lines, start=1):
                value = json.loads(line.decode("utf-8"))
                if not isinstance(value, dict) or type(value.get("seq")) is not int:
                    raise ValueError("bad seq")
                if value["seq"] != seq:
                    raise ValueError("noncontiguous seq")
                stamp = value.get("at")
                if not isinstance(stamp, str) or not stamp:
                    raise ValueError("bad at")
                datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            events = tuple(_parse_events_bytes(prefix, run_path))
            if len(events) != len(lines) or any(e.seq != i for i, e in enumerate(events, 1)):
                raise ValueError("noncontiguous seq")
        except (OrchestrationError, UnicodeError, ValueError, TypeError, KeyError):
            return (), "run events unavailable"
        return events, ("run tail pending" if incomplete else "")
    except (OrchestrationError, UnsafePathError, StateUnavailableError):
        return (), "run events unavailable"


def read_story(
    home: Path, identity: RepositoryIdentity, number: int, *, previous: Snapshot | None = None
) -> Snapshot:
    if previous is not None and _entries_terminal(previous.entries):
        return previous
    root = home.resolve()
    lifecycle = _safe_state_path(root, f"repos/{identity.key}/lifecycle")
    base = _safe_state_path(root, f"repos/{identity.key}/lifecycle/stories")
    if not _under_home(root, base):
        raise UnsafePathError("unsafe path")
    try:
        base_info = os.lstat(base)
    except FileNotFoundError:
        if previous is not None:
            raise LedgerChangedError("ledger_changed") from None
        raise NoLedgerError("no ledger") from None
    except PermissionError:
        raise StateUnavailableError("state unavailable") from None
    except OSError:
        raise StateUnavailableError("state unavailable") from None
    if stat.S_ISLNK(base_info.st_mode):
        raise UnsafePathError("unsafe path")
    if not stat.S_ISDIR(base_info.st_mode):
        raise StateUnavailableError("state unavailable")
    try:
        children = sorted(base.iterdir(), key=lambda path: path.name)
    except FileNotFoundError:
        if previous is not None:
            raise LedgerChangedError("ledger_changed") from None
        raise NoLedgerError("no ledger") from None
    except PermissionError:
        raise StateUnavailableError("state unavailable") from None
    except OSError:
        raise StateUnavailableError("state unavailable") from None
    pattern = re.compile(r"story-([0-9]+)-[0-9a-f]{12}\Z")
    candidates: list[tuple[float, str, tuple[StageEntry, ...]]] = []
    for child in children:
        match = pattern.fullmatch(child.name)
        if match is None or int(match.group(1)) != number:
            continue
        try:
            child_info = os.lstat(child)
        except FileNotFoundError:
            continue
        except PermissionError:
            raise StateUnavailableError("state unavailable") from None
        except OSError:
            raise StateUnavailableError("state unavailable") from None
        if stat.S_ISLNK(child_info.st_mode) or not stat.S_ISDIR(child_info.st_mode):
            raise UnsafePathError("unsafe path")
        if not _under_home(root, child):
            raise UnsafePathError("unsafe path")
        ledger_path = child / "ledger.jsonl"
        try:
            ledger_info = os.lstat(ledger_path)
        except FileNotFoundError:
            ledger_info = None
        except PermissionError:
            raise StateUnavailableError("state unavailable") from None
        except OSError:
            raise StateUnavailableError("state unavailable") from None
        if ledger_info is not None and (
            stat.S_ISLNK(ledger_info.st_mode) or not stat.S_ISREG(ledger_info.st_mode)
        ):
            raise UnsafePathError("unsafe path")
        if ledger_info is not None:
            try:
                with open(ledger_path, "rb"):
                    pass
            except PermissionError:
                raise StateUnavailableError("state unavailable") from None
            except FileNotFoundError:
                ledger_info = None
            except OSError:
                raise StateUnavailableError("state unavailable") from None
        stage_ledger = StageLedger(lifecycle, child.name, reject_symlinks=True)
        try:
            entries = tuple(stage_ledger.fold())
        except SchemaVersionUnsupportedError:
            raise
        except LedgerCorruptError as exc:
            detail = exc.detail or ""
            if "ledger unreadable:" in detail and (
                "Permission denied" in detail or "Operation not permitted" in detail
            ):
                raise StateUnavailableError("state unavailable") from None
            if "Permission denied" in detail:
                raise StateUnavailableError("state unavailable") from None
            if "unsafe state path" in detail or "state file is not regular" in detail:
                raise UnsafePathError("unsafe path") from None
            raise
        except PermissionError:
            raise StateUnavailableError("state unavailable") from None
        except OSError:
            raise StateUnavailableError("state unavailable") from None
        bound = [entry for entry in entries if entry.kind == "story_bound"]
        if not bound:
            if any(entry.kind != "lease" for entry in entries) or any(
                entry.fields.get("action") not in {"acquire", "release"} for entry in entries
            ):
                raise LedgerCorruptError(entries[-1].seq if entries else 1, "invalid binding")
            continue
        if len(bound) > 1:
            raise LedgerCorruptError(bound[1].seq, "duplicate story_bound")
        first = bound[0]
        if any(
            entry.kind != "lease" or entry.fields.get("action") not in {"acquire", "release"}
            for entry in entries[: first.seq - 1]
        ):
            raise LedgerCorruptError(first.seq, "invalid binding")
        try:
            fields = first.fields
            ceilings = fields["ceilings"]
            started = fields["story_started_at"]
            wall_seconds = fields["wall_seconds"]
            policy = budget_fields(ceilings, story_started_at=started, wall_seconds=wall_seconds)
            fold_budget(list(entries))
        except InvalidBudgetError:
            raise
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            raise InvalidBudgetError("invalid budget") from exc
        candidates.append((float(policy["story_started_at"]), child.name, entries))
    if previous is not None:
        old = next((item for item in candidates if item[1] == previous.story_id), None)
        if (
            old is None
            or len(old[2]) < len(previous.entries)
            or any(
                old[2][index].seq != entry.seq or old[2][index].sha256 != entry.sha256
                for index, entry in enumerate(previous.entries)
            )
        ):
            raise LedgerChangedError("ledger_changed")
    if not candidates:
        raise NoLedgerError("no ledger")
    candidates.sort(key=lambda item: (item[0], item[1]))
    _, story_id, entries = candidates[-1]
    events: tuple[Any, ...] = ()
    warning = ""
    if any(
        entry.kind == "transition" and entry.fields.get("to") == StoryState.EXECUTE.value
        for entry in entries
    ):
        events, warning = _read_run_events(root, identity, story_id)
    return Snapshot(story_id, entries, events, warning)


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
        if limit >= 4:
            return text[: limit - 3] + "..."
        return text[:limit]
    return text


def _scalar(value: object) -> str:
    if type(value) is int:
        return str(value)
    if isinstance(value, str):
        return safe_label(value, 32)
    return "?"


def _row_text(entry: StageEntry) -> str:
    fields = entry.fields
    kind = entry.kind
    if kind == "lease":
        return f"lease {safe_label(fields.get('action'), 32)}"
    if kind == "story_bound":
        return "story_bound"
    if kind == "research_basis":
        return "research_basis"
    if kind == "intent":
        return f"intent {safe_label(fields.get('effect_kind'), 32)}"
    if kind == "outcome":
        return f"outcome {safe_label(fields.get('status'), 32)}"
    if kind == "debit":
        return (
            f"debit {safe_label(fields.get('budget'), 32)} +{_scalar(fields.get('amount'))} "
            f"#{_scalar(fields.get('ordinal'))}"
        )
    if kind == "handoff":
        parent = fields.get("parent")
        records = [*(fields.get("children") or {}).values(), *([parent] if parent else [])]
        if not records:
            return "handoff"
        last = records[-1]
        name = safe_label(last["key"].get("node_id", "story"), 64)
        return f"handoff {name} {last['phase']}: next {safe_label(last['next_action'], 120)}"
    if kind == "transition":
        event = safe_label(fields.get("event"), 32)
        text = f"{safe_label(fields.get('from'), 32)} -> {safe_label(fields.get('to'), 32)} {event}"
        if fields.get("event") == "block":
            text += f": {safe_label(fields.get('reason'), 120)}"
        return text
    return "other"


def _valid_attempt(data: Mapping[str, Any]) -> tuple[bool, int | None]:
    if "attempt" not in data or data.get("attempt") is None:
        return True, None
    value = data["attempt"]
    if type(value) is not int or value <= 0:
        return False, None
    return True, value


def _telemetry(
    events: tuple[Any, ...], state: StoryState
) -> tuple[
    tuple[tuple[str, str, str, int | None], ...],
    tuple[tuple[int, str, str, str], ...],
    tuple[tuple[int, str, str, int | None, int | None, float | None], ...],
    str,
    frozenset[str],
]:
    relevant = {"node_state", "dispatch", "terminal", "reassign"}
    origins: dict[str, str] = {}
    records: dict[str, dict[str, Any]] = {}
    walker_error = False
    run_finished_seq = 0
    move_records: list[tuple[int, str, str, str]] = []
    sanitized: list[dict[str, Any]] = []
    for event in events:
        if event.type == "run_finished":
            run_finished_seq = max(run_finished_seq, event.seq)
            continue
        if event.type not in relevant:
            continue
        raw_node = getattr(event, "node_id", "")
        if not isinstance(raw_node, str) or not raw_node.strip():
            walker_error = True
            continue
        node = safe_label(raw_node, 64)
        prior = origins.get(node)
        if prior is not None and prior != raw_node:
            walker_error = True
            continue
        origins[node] = raw_node
        data = event.data if isinstance(event.data, Mapping) else {}
        ok, attempt = _valid_attempt(data)
        if not ok:
            walker_error = True
            continue
        record = records.setdefault(
            node,
            {
                "state_seq": None,
                "attempt": None,
                "last_seq": 0,
                "terminal_seq": None,
                "reassign_seq": None,
                "route": "?",
            },
        )
        payload: dict[str, Any] = {}
        if event.type == "node_state":
            try:
                NodeStateValue(data.get("state"))
            except (ValueError, TypeError):
                walker_error = True
                continue
            payload["state"] = data["state"]
            route_raw = data.get("route_id")
            if route_raw is not None:
                route = safe_label(route_raw, 64)
                payload["route_id"] = route
                record["route"] = route
        elif event.type == "dispatch":
            route_raw = data.get("route_id")
            if route_raw is not None:
                route = safe_label(route_raw, 64)
                payload["route_id"] = route
                record["route"] = route
        elif event.type == "reassign":
            from_raw = data.get("from_route")
            to_raw = data.get("to_route")
            prior_route = record["route"]
            from_route = safe_label(from_raw, 64) if from_raw is not None else prior_route
            to_route = safe_label(to_raw, 64) if to_raw is not None else prior_route
            payload["from_route"] = from_route
            payload["to_route"] = to_route
            move_records.append((event.seq, node, from_route, to_route))
            record["reassign_seq"] = event.seq
            record["route"] = to_route
        if attempt is not None:
            record["attempt"] = attempt
            payload["attempt"] = attempt
        if event.type == "node_state":
            record["state_seq"] = event.seq
        elif event.type == "terminal":
            record["terminal_seq"] = event.seq
            payload["ok"] = bool(data.get("ok"))
        record["last_seq"] = max(record["last_seq"], event.seq)
        sanitized.append(
            {
                "seq": event.seq,
                "at": event.at,
                "type": event.type,
                "node_id": raw_node,
                "data": payload,
            }
        )
    from verdict.orchestration.tui import RunView

    try:
        run_view = RunView.from_events(sanitized)
    except (OrchestrationError, ValueError, TypeError, KeyError):
        walker_error = True
        run_view = None
    costs: list[tuple[int, str, str, int | None, int | None, float | None]] = []
    for event in events:
        if event.type != "terminal":
            continue
        data = event.data if isinstance(event.data, Mapping) else {}
        usage = data.get("usage")
        if not isinstance(usage, Mapping):
            continue
        tokens_in = usage.get("input_tokens")
        tokens_out = usage.get("output_tokens")
        raw_usd = usage.get("cost_usd")
        usd: int | float | None = raw_usd if type(raw_usd) in {int, float} else None
        if type(tokens_in) is not int or tokens_in < 0:
            tokens_in = None
        if type(tokens_out) is not int or tokens_out < 0:
            tokens_out = None
        if usd is not None and (not math.isfinite(float(usd)) or usd < 0):
            usd = None
        if tokens_in is None and tokens_out is None and usd is None:
            continue
        raw_node = getattr(event, "node_id", "")
        node = safe_label(raw_node, 64) if isinstance(raw_node, str) and raw_node.strip() else "?"
        raw_route = data.get("route_id")
        route = (
            safe_label(raw_route, 64) if isinstance(raw_route, str) and raw_route.strip() else "?"
        )
        costs.append((event.seq, node, route, tokens_in, tokens_out, usd))
    costs.sort(key=lambda row: row[0], reverse=True)
    if walker_error:
        return (), (), tuple(costs), "worker data unavailable", frozenset()
    workers: list[tuple[str, str, str, int | None]] = []
    spinning: set[str] = set()
    for node, record in sorted(records.items(), key=lambda item: -item[1]["last_seq"]):
        view_node = run_view.nodes.get(node) if run_view is not None else None
        terminal_seq = record["terminal_seq"]
        state_seq = record["state_seq"]
        projected_state = (
            view_node.state.value if view_node is not None and state_seq is not None else None
        )
        if terminal_seq is not None and (state_seq is None or state_seq <= terminal_seq):
            shown_state = "returned"
        elif projected_state is not None:
            shown_state = projected_state
        else:
            shown_state = "?"
        route = view_node.route_id if view_node is not None and view_node.route_id else "?"
        workers.append((node, shown_state, route, record["attempt"]))
        if (
            state == StoryState.EXECUTE
            and projected_state == "RUNNING"
            and state_seq is not None
            and (terminal_seq is None or state_seq > terminal_seq)
            and (record["reassign_seq"] is None or state_seq > record["reassign_seq"])
            and state_seq > run_finished_seq
        ):
            spinning.add(node)
    moves = tuple(sorted(move_records, key=lambda item: item[0], reverse=True)[:3])
    return tuple(workers), moves, tuple(costs), "", frozenset(spinning)


class NodeStateValue:
    def __init__(self, value: object) -> None:
        if not isinstance(value, str) or value not in {
            "PLANNED",
            "ADMITTED",
            "DISPATCHED",
            "RUNNING",
            "TERMINAL_SUCCESS",
            "TERMINAL_FAILURE",
            "VALIDATED",
            "REJECTED",
            "BLOCKED",
        }:
            raise ValueError("invalid node state")
        self.value = value


def _budget_rows(view_fields: tuple[Any, ...]) -> tuple[Any, ...]:
    return view_fields


def project(snapshot: Snapshot) -> StoryView:
    entries = list(snapshot.entries)
    try:
        bound_entry = next(entry for entry in entries if entry.kind == "story_bound")
        ceilings = bound_entry.fields["ceilings"]
        started = bound_entry.fields["story_started_at"]
        wall_seconds = bound_entry.fields["wall_seconds"]
        budget_fields(ceilings, story_started_at=started, wall_seconds=wall_seconds)
        budget = fold_budget(entries)
    except InvalidBudgetError:
        raise
    except (KeyError, TypeError, ValueError, IndexError, StopIteration) as exc:
        raise InvalidBudgetError("invalid budget") from exc
    state = StoryState.INTAKE
    visited = {state}
    blocked_from = ""
    reason = ""
    templates: list[tuple[int, str]] = []
    for entry in entries:
        fields = entry.fields
        if entry.kind == "transition":
            try:
                source = StoryState(fields["from"])
                event = StoryEvent(fields["event"])
                target = StoryState(fields["to"])
                allowed = TRANSITIONS[(source, event)].target
            except (KeyError, ValueError, TypeError):
                raise InvalidTransitionError(entry.seq) from None
            if source != state or allowed != target:
                raise InvalidTransitionError(entry.seq)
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
        templates.append((entry.seq, f"L{entry.seq} {_row_text(entry)}"))
    rows = tuple(list(reversed(templates))[:20])
    current_key = _budget_name(state.value)
    source_key = _budget_name(blocked_from) if blocked_from else ""
    ladder = {stage.value.lower(): index for index, stage in enumerate(StoryState)}
    ladder["repair_attempts"] = len(ladder)

    def budget_order(item: tuple[str, int]) -> tuple[int, int, str]:
        name = item[0]
        if name == current_key:
            return (0, 0, "")
        if name == source_key:
            return (0, 1, "")
        if budget.spent.get(name, 0) > 0:
            return (1, 0, name)
        if name in ladder:
            return (2, ladder[name], "")
        return (3, 0, name)

    order = sorted(ceilings.items(), key=budget_order)
    budgets: list[tuple[str, int, int]] = []
    seen: set[str] = set()
    for name, limit in order:
        if name in seen:
            continue
        seen.add(name)
        budgets.append((safe_label(name, 32), int(budget.spent[name]), int(limit)))
    workers, moves, costs, telemetry_warning, spinning = _telemetry(snapshot.events, state)
    pages = ["Overview", "Events"]
    if not telemetry_warning and workers:
        pages.append("Swarm")
    if costs:
        pages.append("Cost")
    warning = snapshot.warning
    if telemetry_warning:
        warning = f"{warning}; {telemetry_warning}" if warning else telemetry_warning
    return StoryView(
        snapshot.story_id,
        state,
        frozenset(visited),
        blocked_from,
        reason,
        budget.deadline,
        tuple(budgets),
        rows,
        workers,
        moves,
        costs,
        tuple(pages),
        warning,
        spinning,
    )


def navigate(page: str, pages: tuple[str, ...], key: str) -> str:
    if not pages:
        return page
    if key in {"LEFT", "RIGHT"}:
        current = pages.index(page) if page in pages else 0
        step = -1 if key == "LEFT" else 1
        return pages[(current + step) % len(pages)]
    if key in {"1", "2", "3", "4"}:
        expected = ("Overview", "Events", "Swarm", "Cost")[int(key) - 1]
        return expected if expected in pages else page
    return page


def _frame_index(now: float, t0: float) -> int:
    return max(0, math.floor(10.0 * (now - t0)))


def _stdin_is_tty() -> bool:
    import sys

    try:
        hook = getattr(sys.stdin, "isatty", None)
        return bool(hook and hook())
    except Exception:
        return False


def _error_message(exc: BaseException, number: int) -> str:
    if isinstance(exc, NoLedgerError):
        return f"story watch: no ledger for #{number}"
    if isinstance(exc, UnsafePathError):
        return "story watch: unsafe path"
    if isinstance(exc, InvalidBudgetError):
        return "story watch: invalid budget"
    if isinstance(exc, InvalidTransitionError):
        return f"story watch: invalid transition seq={exc.seq}"
    if isinstance(exc, LedgerChangedError):
        return "story watch: ledger_changed"
    if isinstance(exc, SchemaVersionUnsupportedError):
        return "story watch: ledger_schema_unsupported"
    if isinstance(exc, LedgerCorruptError):
        seq = getattr(exc, "seq", None)
        if type(seq) is int and seq > 0:
            return f"story watch: ledger_corrupt seq={seq}"
        return "story watch: ledger_corrupt"
    if isinstance(exc, StateUnavailableError):
        return "story watch: state unavailable"
    if isinstance(exc, RuntimeError) and str(exc) == "ledger_changed":
        return "story watch: ledger_changed"
    if isinstance(exc, ValueError) and str(exc).startswith("invalid transition seq="):
        return f"story watch: {exc}"
    return "story watch: state unavailable"


def _close_quietly(live: Any, reader: Any) -> None:
    from contextlib import suppress

    if live is not None:
        with suppress(Exception):
            live.stop()
    if reader is not None:
        with suppress(Exception):
            reader.close()


def _is_terminal(state: StoryState) -> bool:
    return state in TERMINAL_STATES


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
    import sys
    import time

    from rich.console import Console

    from verdict.design import presentation_mode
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
    env = os.environ
    plain = (
        mode.color is False
        or "NO_COLOR" in env
        or "CI" in env
        or env.get("TERM") == "dumb"
        or "VERDICT_PLAIN" in env
        or (key_reader is None and not _stdin_is_tty())
    )
    if plain:
        output = Console(
            file=output.file, force_terminal=False, color_system=None, width=mode.width
        )
        try:
            snapshot = read_story(state_home, identity, number)
            view = project(snapshot)
            from verdict.orchestration.story_pages import Frame, render_story

            pages_rendered = [
                render_story(
                    view,
                    Frame(0, epoch(), page),
                    width=mode.width,
                    height=1000,
                    plain=True,
                    motion=False,
                )
                for page in view.pages
            ]
            for index, rendered in enumerate(pages_rendered):
                if index:
                    output.print()
                output.print(rendered)
            return 0
        except KeyboardInterrupt:
            return 130
        except Exception as exc:
            print(_error_message(exc, number), file=sys.stderr)
            return 1
    from rich.live import Live

    from verdict.orchestration.cockpit_nav import _RealKeyReader
    from verdict.orchestration.story_pages import Frame, render_story

    reader = key_reader
    live: Live | None = None
    try:
        t0 = monotonic()
        snapshot = read_story(state_home, identity, number)
        view = project(snapshot)
        previous_seq = max((row[0] for row in view.ledger_rows), default=0)
        # ledger_rows is capped; use full ledger tail from entries for feed anchor.
        previous_seq = max((entry.seq for entry in snapshot.entries), default=0)
        previous_move_seq = max((row[0] for row in view.moves), default=0)
        arrival_at: int | None = None
        switch_at: int | None = None
        worker_flashes: dict[str, int] = {}
        page = "Overview" if "Overview" in view.pages else view.pages[0]
        terminal = _is_terminal(view.state)
        frozen_wall: float | None = epoch() if terminal else None
        if reader is None:
            reader = _RealKeyReader()
        live = Live(console=output, refresh_per_second=10, transient=False, auto_refresh=False)

        def dimensions() -> tuple[int, int]:
            width = int(getattr(output, "width", 0) or mode.width)
            height = int(getattr(output, "height", 0) or 24)
            return width, height

        def compose(frame_index: int, wall_value: float, *, force_motion: bool) -> Any:
            width, height = dimensions()
            motion = force_motion and mode.animate and not no_motion and not terminal
            return render_story(
                view,
                Frame(
                    frame_index,
                    wall_value,
                    page,
                    switch_at,
                    arrival_at,
                    previous_seq,
                    previous_move_seq,
                    tuple(worker_flashes.items()),
                ),
                width=width,
                height=height,
                plain=False,
                motion=motion,
            )

        live.start(refresh=False)
        initial_index = _frame_index(monotonic(), t0)
        initial_wall = frozen_wall if frozen_wall is not None else epoch()
        live.update(compose(initial_index, initial_wall, force_motion=True), refresh=True)
        last_draw = monotonic()
        next_poll = t0 + 1.0
        r_requested = False
        iterations = 0
        last_snapshot = snapshot
        last_view = view
        while iterations < max_iterations:
            iterations += 1
            try:
                key = reader.read(timeout=0.05)
            except EOFError:
                return 0
            if key == "q":
                return 0
            if key == "r" and not terminal:
                r_requested = True
            changed = False
            selected = navigate(page, view.pages, key or "")
            if selected != page:
                page = selected
                switch_at = _frame_index(monotonic(), t0)
                changed = True
            now_sample = monotonic()
            if not terminal and (r_requested or now_sample >= next_poll):
                sample = monotonic()
                r_requested = False
                new_snapshot = read_story(state_home, identity, number, previous=last_snapshot)
                next_poll = sample + 1.0
                new_view = project(new_snapshot)
                data_changed = new_snapshot != last_snapshot or new_view != last_view
                if data_changed:
                    f_now = _frame_index(monotonic(), t0)
                    old_events = bool(last_snapshot.events)
                    new_events = bool(new_snapshot.events)
                    reset = new_snapshot.story_id != last_snapshot.story_id or (
                        not old_events and new_events
                    )
                    if reset:
                        previous_seq = max((entry.seq for entry in new_snapshot.entries), default=0)
                        previous_move_seq = max((row[0] for row in new_view.moves), default=0)
                        arrival_at = None
                        worker_flashes.clear()
                    else:
                        old_tail = max((entry.seq for entry in last_snapshot.entries), default=0)
                        new_tail = max((entry.seq for entry in new_snapshot.entries), default=0)
                        if new_tail > old_tail:
                            previous_seq = old_tail
                            arrival_at = f_now
                        old_move = max((row[0] for row in last_view.moves), default=0)
                        new_move = max((row[0] for row in new_view.moves), default=0)
                        if new_move > old_move:
                            previous_move_seq = old_move
                            arrival_at = f_now
                        old_workers = {
                            row[0]: (row[1], row[2], row[3]) for row in last_view.workers
                        }
                        new_workers = {row[0]: (row[1], row[2], row[3]) for row in new_view.workers}
                        for node, values in new_workers.items():
                            if node not in old_workers or old_workers[node] != values:
                                worker_flashes[node] = f_now
                        worker_flashes = {
                            node: stamp
                            for node, stamp in worker_flashes.items()
                            if f_now - stamp < 4
                        }
                    last_snapshot = new_snapshot
                    last_view = new_view
                    snapshot = new_snapshot
                    view = new_view
                    changed = True
                    if _is_terminal(view.state):
                        terminal = True
                        frozen_wall = epoch()
            if page not in view.pages:
                page = "Overview" if "Overview" in view.pages else view.pages[0]
                switch_at = _frame_index(monotonic(), t0)
                changed = True
            draw_now = monotonic()
            animating = mode.animate and not no_motion and not terminal
            if changed or (animating and draw_now - last_draw >= 0.1):
                frame_index = _frame_index(draw_now, t0)
                wall_now = frozen_wall if frozen_wall is not None else epoch()
                live.update(compose(frame_index, wall_now, force_motion=True), refresh=True)
                last_draw = draw_now
        print("story watch: iteration limit reached", file=sys.stderr)
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(_error_message(exc, number), file=sys.stderr)
        return 1
    finally:
        _close_quietly(live, reader)


__all__ = [
    "InvalidBudgetError",
    "InvalidTransitionError",
    "LedgerChangedError",
    "NoLedgerError",
    "Snapshot",
    "StateUnavailableError",
    "StoryView",
    "UnsafePathError",
    "navigate",
    "project",
    "read_story",
    "safe_label",
    "watch_story",
]
