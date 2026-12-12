"""#1465: ``_Progress.emit`` and ``_update_openspec_progress`` must be thread-safe.

Both publish by writing a fixed ``*.tmp`` file and renaming it over the target. Two
overlapping writers shared that one temp file, so the second rename raised
``FileNotFoundError``. The overlap is forced here with an injected rendezvous rather than
left to scheduler luck: the first rename waits until a second writer has written the temp
file (or a short timeout passes, which is what happens when writers are serialised).
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from verdict.orchestration.contracts import OrchestrationError, WorkGraph, WorkNode
from verdict.orchestration.receipt import EventLog
from verdict.orchestration.run import _Progress, _update_openspec_progress

RENDEZVOUS_TIMEOUT = 0.3


@pytest.fixture
def force_overlap(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hold the first ``*.tmp`` rename until a second ``*.tmp`` write has happened."""
    original_write = Path.write_text
    original_replace = Path.replace
    second_write = threading.Event()
    state = {"writes": 0, "first_replace_done": False}
    guard = threading.Lock()

    def write_text(self: Path, *args: Any, **kwargs: Any) -> int:
        result = original_write(self, *args, **kwargs)
        if self.suffix == ".tmp":
            with guard:
                state["writes"] += 1
                if state["writes"] >= 2:
                    second_write.set()
        return result

    def replace(self: Path, target: Any) -> Any:
        if self.suffix == ".tmp":
            with guard:
                first = not state["first_replace_done"]
                state["first_replace_done"] = True
            if first:
                second_write.wait(RENDEZVOUS_TIMEOUT)
        return original_replace(self, target)

    monkeypatch.setattr(Path, "write_text", write_text)
    monkeypatch.setattr(Path, "replace", replace)


def _run_concurrently(*calls: Callable[[], Any]) -> list[BaseException]:
    errors: list[BaseException] = []

    def runner(call: Callable[[], Any]) -> None:
        try:
            call()
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=runner, args=(call,)) for call in calls]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()
    return errors


def test_progress_emit_survives_overlapping_writers(tmp_path: Path, force_overlap: None) -> None:
    log = EventLog(tmp_path / "events.jsonl")
    progress = _Progress(log, tmp_path / "progress.json", "run-1")

    errors = _run_concurrently(
        lambda: progress.emit("node_state", "a", state="RUNNING"),
        lambda: progress.emit("node_state", "b", state="RUNNING"),
    )

    assert errors == []
    assert [event.seq for event in log.read()] == [1, 2]
    published = json.loads((tmp_path / "progress.json").read_text())
    assert published["seq"] == 2
    assert not (tmp_path / "progress.tmp").exists()


def test_progress_emit_stress_keeps_latest_seq(tmp_path: Path) -> None:
    """Supplementary: scheduler-dependent, so it only reliably fails unfixed on tmpfs.

    The forced-overlap tests carry the proof; this one runs on ``/dev/shm`` when there is
    one, where the unfixed race shows up in nearly every run, and falls back to ``tmp_path``.
    """
    shm = Path("/dev/shm")
    root = Path(tempfile.mkdtemp(dir=shm)) if shm.is_dir() and os.access(shm, os.W_OK) else tmp_path
    try:
        log = EventLog(root / "events.jsonl")
        progress = _Progress(log, root / "progress.json", "run-1")

        errors = _run_concurrently(
            *[
                (lambda n=n: [progress.emit("node_state", f"n{n}", i=i) for i in range(50)])
                for n in range(4)
            ]
        )

        assert errors == []
        assert json.loads((root / "progress.json").read_text())["seq"] == 200
    finally:
        if root is not tmp_path:
            shutil.rmtree(root, ignore_errors=True)


def test_update_openspec_progress_survives_overlapping_writers(
    tmp_path: Path, force_overlap: None
) -> None:
    graph = WorkGraph(
        "g", (WorkNode("1.1", "do it", owned_files=("a.txt",), verification_command=("true",)),)
    )
    block: dict[str, Any] = {"change_dir": str(tmp_path / "no-change"), "proof_state": "PENDING"}
    graph_path = tmp_path / "graph.json"
    graph_path.write_text(json.dumps({**graph.to_dict(), "openspec": block}))
    log = EventLog(tmp_path / "events.jsonl")
    lock = threading.Lock()
    log.emit("node_state", "1.1", state="VALIDATED")

    errors = _run_concurrently(
        lambda: _update_openspec_progress(graph_path, block, graph, log, lock),
        lambda: _update_openspec_progress(graph_path, block, graph, log, lock),
    )

    assert errors == []
    assert json.loads(graph_path.read_text())["openspec"]["completed_tasks"] == ["1.1"]
    assert not (tmp_path / "graph.tmp").exists()


def test_openspec_progress_ignores_an_event_still_being_appended(tmp_path: Path) -> None:
    """Another thread's ``EventLog.emit`` can be mid-write while ``on_event`` reads.

    The torn tail has no newline yet; it must be left for that event's own ``on_event``
    instead of raising ``corrupt event`` out of ``_Progress.emit`` (#1465).
    """
    graph = WorkGraph(
        "g", (WorkNode("1.1", "do it", owned_files=("a.txt",), verification_command=("true",)),)
    )
    block: dict[str, Any] = {"change_dir": str(tmp_path / "none"), "proof_state": "PENDING"}
    graph_path = tmp_path / "graph.json"
    graph_path.write_text(json.dumps({**graph.to_dict(), "openspec": block}))
    log = EventLog(tmp_path / "events.jsonl")
    lock = threading.Lock()
    log.emit("node_state", "1.1", state="VALIDATED")
    with (tmp_path / "events.jsonl").open("a") as stream:
        stream.write('{"at":"2026-12-12T00:00:00Z","data":{"state":"RUN')

    _update_openspec_progress(graph_path, block, graph, log, lock)

    assert json.loads(graph_path.read_text())["openspec"]["completed_tasks"] == ["1.1"]


def test_read_complete_still_rejects_corruption_before_the_last_newline(tmp_path: Path) -> None:
    """Only the unterminated tail is tolerated; a bad earlier line must still fail closed."""
    path = tmp_path / "events.jsonl"
    log = EventLog(path)
    log.emit("node_state", "1.1", state="VALIDATED")
    with path.open("a") as stream:
        stream.write("not json\n")
        stream.write('{"partial":')

    with pytest.raises(OrchestrationError, match="corrupt event"):
        log.read_complete()
