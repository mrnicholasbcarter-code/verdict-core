"""One closeout cycle per invocation (D3, D7, D8).

State is never stored: ``status`` derives it from the ledger (:func:`story_status` re-exports
that), and the front half of :func:`run_story` replays the story's ledger against the
declaration's fingerprint and an injected clock; no argument, option or file sets the clock or
the window. The caller holds the ledger lock (wave 4).

A cycle is, in order: every acceptance item (declaration order), ``doctor``, then ``on_main``
while no run of it has passed under this fingerprint. Every step runs even when one fails.
``item-*`` and ``doctor`` entries carry the installed ``HEAD``; ``on_main`` carries the merge
commit. A cycle is ``passed``, ``failed``, ``pending`` (only ``on_main`` is waiting for a
required check) or ``incomplete`` (a step could not be started: a ``skip`` entry, no run).
"""

from __future__ import annotations

import dataclasses
import hashlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from verdict.closeout import declaration, draft, execute, identity, ledger, onmain
from verdict.closeout.allowlist import RefusalError
from verdict.closeout.identity import InstalledMain, Run
from verdict.closeout.status import (
    DRAFT_INVALID,
    LEDGER_CORRUPT,
    MAX_FAILED_CYCLES,
    NEEDS_DRAFT,
    NEEDS_PERSON,
    ON_MAIN_WAIT,
    REFUSED,
    RUNNABLE,
    WAIT_EXCEEDED,
    StoryResult,
    cycles_of,
    derive,
    is_step,
    merge_oid,
    on_main_passed,
    replayed,
    skip_result,
    stamp,
    story_status,
    wait_start,
)

__all__ = [
    "DOCTOR_ARGV",
    "LEDGER_CORRUPT",
    "MAX_FAILED_CYCLES",
    "ON_MAIN_WAIT",
    "InstalledMain",
    "Runtime",
    "StoryResult",
    "contained",
    "production_runtime",
    "reset_story",
    "run_story",
    "story_status",
]

DOCTOR_ARGV = ("doctor", "--json")
DOCTOR_TIMEOUT_SECONDS = 180
DOCTOR_FAILED = "doctor_not_green"


_RUNNABLE = RUNNABLE


@dataclass(frozen=True)
class Runtime:
    """Everything a story run touches from outside: the installed main, processes and time."""

    installed: InstalledMain
    run: Run  # identity lookups and the two ``gh api`` reads
    spawn: Callable[..., execute.SpawnResult]  # story commands (``verdict ...``)
    clock: Callable[[], datetime]  # aware UTC; the only source of "now"
    build_drafts: bool = False  # a story with two passing cycles then gets its draft (D9)
    check_dod_argv: tuple[str, ...] | None = None  # None: the ``check_dod`` spawn kind


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def production_runtime(installed: InstalledMain) -> Runtime:
    """The real adapter and the real spawn over the installed root, and the system clock."""
    return Runtime(
        installed, execute.make_run(installed.root), execute.spawn, _utc_now, build_drafts=True
    )


# --- running a cycle ---------------------------------------------------------------------


def _record_skip(
    decl: declaration.Declaration, runtime: Runtime, skip: identity.Skip
) -> StoryResult:
    """Write the named skip (and its broken field) to the ledger; return the story's result.

    The entry has no ``step`` or ``cycle``, so it is not a run and never counts toward one.
    """
    fields: dict[str, Any] = {"reason": skip.reason, "pr": decl.pr, "at": stamp(runtime.clock())}
    if skip.field is not None:
        fields["field"] = skip.field
    ledger.append(decl.story, "skip", fields)
    return _skipped(decl.story, skip)


def _skipped(story: str, skip: identity.Skip) -> StoryResult:
    return dataclasses.replace(skip_result(story, skip.reason), skip=skip)


def contained(story: str, exc: Exception) -> StoryResult:
    """The result that names an error which stopped one story, so the others can go on."""
    if isinstance(exc, ledger.LedgerCorruptError):
        return StoryResult(story, LEDGER_CORRUPT, str(exc), seq=exc.seq, exit_code=1)
    if isinstance(exc, ledger.PathRefusedError):
        return StoryResult(story, REFUSED, f"path_refused: {exc}", exit_code=1)
    return StoryResult(story, REFUSED, f"io_error: {exc}", exit_code=1)


def run_story(decl: declaration.Declaration, runtime: Runtime) -> StoryResult:
    """One invocation for one story; an error in its ledger or files stops this story alone."""
    try:
        return _run_story(decl, runtime)
    except (ledger.LedgerCorruptError, ledger.PathRefusedError, OSError) as exc:
        return contained(decl.story, exc)


def _run_story(decl: declaration.Declaration, runtime: Runtime) -> StoryResult:
    """One invocation for one story: replay, withdrawal, state, then identity only for a cycle.

    Nothing is spawned until the state says a cycle may run (or the merge is still unknown):
    a story in its window or waiting for a person asks neither ``gh`` nor ``git``.
    """
    entries, corrupt = replayed(decl.story)
    if corrupt is not None:
        return corrupt
    # A changed declaration takes its offered draft back before any command is spawned.
    draft.withdraw_stale(decl, runtime.clock())
    entries = ledger.replay(decl.story)
    root = runtime.installed.root
    oid = merge_oid(entries, decl.pr)
    if oid is None:
        found = identity.lookup_merge(decl.pr, runtime.run, cwd=root)
        if isinstance(found, identity.Skip):
            return _record_skip(decl, runtime, found)
        oid = found.oid
        ledger.append(
            decl.story, "merge", {"pr": decl.pr, "oid": oid, "at": stamp(runtime.clock())}
        )
        entries = ledger.replay(decl.story)
    state = derive(decl, entries, runtime.clock())
    ran = False
    if state.state in _RUNNABLE:
        problem = identity.check_merge_installed(oid, runtime.installed.sha, runtime.run, cwd=root)
        if problem is not None:
            return _record_skip(decl, runtime, problem)
        _run_cycle(decl, runtime, entries, oid)
        ran = True
        entries = ledger.replay(decl.story)
        state = derive(decl, entries, runtime.clock())
    if runtime.build_drafts and _wants_draft(state, entries, decl, runtime):
        refused = _build_draft(decl, runtime)
        if refused is not None:
            return dataclasses.replace(refused, ran=ran)
        state = derive(decl, ledger.replay(decl.story), runtime.clock())
    return dataclasses.replace(state, ran=ran)


def _wants_draft(
    state: StoryResult,
    entries: Sequence[ledger.Entry],
    decl: declaration.Declaration,
    runtime: Runtime,
) -> bool:
    """A draft is due, or was refused by an older installed main than this one."""
    if state.state == NEEDS_DRAFT:
        return True
    if state.state != DRAFT_INVALID:
        return False
    refusal = draft.rejection(entries, declaration.fingerprint(decl))
    return refusal is not None and refusal.fields.get("installed_sha") != runtime.installed.sha


def _build_draft(decl: declaration.Declaration, runtime: Runtime) -> StoryResult | None:
    """Build the draft; a StoryResult only when the ledger would not support one."""
    check: draft.CheckRunner
    if runtime.check_dod_argv is not None:
        check = draft.local_checker(
            runtime.check_dod_argv, runtime.installed.root, draft.CHECK_TIMEOUT_SECONDS
        )
    else:
        check = draft.spawn_checker(
            runtime.spawn, runtime.installed.root, draft.CHECK_TIMEOUT_SECONDS
        )
    try:
        draft.build_draft(
            decl,
            installed_root=runtime.installed.root,
            installed_sha=runtime.installed.sha,
            now=runtime.clock(),
            check=check,
        )
    except draft.DraftRefusedError as exc:
        return StoryResult(decl.story, NEEDS_DRAFT, f"draft_refused: {exc}", exit_code=1)
    return None


def reset_story(decl: declaration.Declaration, runtime: Runtime) -> StoryResult:
    """Record a ``reset`` for a story that needs a person; history stays, the count restarts."""
    entries, corrupt = replayed(decl.story)
    if corrupt is not None:
        return corrupt
    now = runtime.clock()
    state = derive(decl, entries, now)
    if state.state != NEEDS_PERSON:
        return StoryResult(
            state.story,
            state.state,
            "not_needs_person",
            state.until,
            state.failed_cycles,
            exit_code=1,
        )
    ledger.append(
        decl.story, "reset", {"fingerprint": declaration.fingerprint(decl), "at": stamp(now)}
    )
    return derive(decl, ledger.replay(decl.story), now)


def _next_cycle(entries: Sequence[ledger.Entry]) -> int:
    return max((int(e.fields["cycle"]) for e in entries if is_step(e)), default=0) + 1


def _run_cycle(
    decl: declaration.Declaration, runtime: Runtime, entries: Sequence[ledger.Entry], oid: str
) -> None:
    fp = declaration.fingerprint(decl)
    number = _next_cycle(entries)
    cycles = cycles_of(entries, decl, fp)
    kind = "fresh" if any(c.status == "passed" for c in cycles) else "first"
    on_main_done = any(on_main_passed(e) for e in entries if e.fields.get("fingerprint") == fp)
    base: dict[str, Any] = {"cycle": number, "fingerprint": fp}
    sha = runtime.installed.sha
    for index, item in enumerate(decl.acceptance, start=1):
        _command_step(
            decl,
            runtime,
            kind,
            {**base, "step": f"item-{index}", "criterion": item.criterion},
            item.argv,
            item.timeout_seconds,
            sha,
            lambda result, text, item=item: execute.judge(  # type: ignore[misc]
                exit_code=result.exit_code,
                failure=result.failure,
                text=text,
                expect=item.expect,
                expect_exit_code=item.expect_exit_code,
                real_state_marker=item.real_state_marker,
            ),
        )
    _command_step(
        decl,
        runtime,
        kind,
        {**base, "step": "doctor"},
        DOCTOR_ARGV,
        DOCTOR_TIMEOUT_SECONDS,
        sha,
        lambda result, text: result.failure or (None if result.exit_code == 0 else DOCTOR_FAILED),
    )
    if not on_main_done:
        _on_main_step(decl, runtime, kind, base, oid)


def _command_step(
    decl: declaration.Declaration,
    runtime: Runtime,
    kind: str,
    fields: dict[str, Any],
    argv: Sequence[str],
    timeout: float,
    sha: str,
    judge: Callable[[execute.SpawnResult, str], str | None],
) -> None:
    root = runtime.installed.root
    command = declaration.canonical_command(argv)
    started = runtime.clock()  # a step is stamped when it began, not when its output was judged
    try:
        result = runtime.spawn("verdict", list(argv), root=root, timeout=timeout)
    except (OSError, RefusalError) as exc:
        _skip(decl, runtime, fields, str(exc), getattr(exc, "reason", execute.SPAWN_ERROR))
        return
    if result.failure == execute.SPAWN_ERROR:
        _skip(decl, runtime, fields, result.detail or "")
        return
    text = execute.scrub_output(result.stdout, result.stderr, cut=result.cut)
    failed = judge(result, text)
    ledger.append(
        decl.story,
        kind,
        {
            **fields,
            "sha": sha,
            "command": command,
            "exit_code": result.exit_code,
            "at": stamp(started),
            "failed": failed,
        },
        output=text.encode("utf-8"),
    )


def _skip(
    decl: declaration.Declaration,
    runtime: Runtime,
    fields: dict[str, Any],
    detail: str,
    reason: str = execute.SPAWN_ERROR,
) -> None:
    """A step that could not be started: a ``skip`` entry, no output, no run."""
    ledger.append(
        decl.story,
        "skip",
        {
            **fields,
            "reason": reason,
            "detail": execute.scrub_text(detail)[:200],
            "at": stamp(runtime.clock()),
        },
    )


def _on_main_step(
    decl: declaration.Declaration, runtime: Runtime, kind: str, base: dict[str, Any], oid: str
) -> None:
    fields: dict[str, Any] = {**base, "step": "on_main"}
    root = runtime.installed.root
    now = runtime.clock()  # when the step began: it stamps the entry and starts any wait
    try:
        result = onmain.run_on_main(runtime.run, root=root, merge_sha=oid)
    except OSError as exc:
        _skip(decl, runtime, fields, str(exc))
        return
    failed = result.reason if result.outcome in (onmain.FAILED, onmain.UNKNOWN) else None
    pending = result.outcome == onmain.PENDING
    if pending:
        entries = ledger.replay(decl.story)
        start = wait_start(entries, base["fingerprint"]) or now
        if now - start >= ON_MAIN_WAIT:
            failed, pending = WAIT_EXCEEDED, False
    stdout = execute.scrub_text(result.stdout)
    marker = execute.scrub_text(result.marker)
    if failed is None and not pending and marker not in stdout:
        failed = "marker_missing"  # judged on what is stored, which is the scrubbed output
    seq = len(ledger.replay(decl.story)) + 1
    required_text = execute.scrub_text(result.required_text).encode("utf-8")
    rel = f"runs/{seq}-on_main-required.txt"
    ledger.write_file(f"{decl.story}/{rel}", required_text)
    ledger.append(
        decl.story,
        kind,
        {
            **fields,
            "sha": oid,
            "command": result.command,
            "exit_code": result.exit_code,
            "at": stamp(now),
            "failed": failed,
            "pending": pending,
            "required": [execute.scrub_text(name) for name in result.required],
            "detail": execute.scrub_text(result.detail),
            "marker": marker,
            "required_output": {"path": rel, "sha256": hashlib.sha256(required_text).hexdigest()},
        },
        output=stdout.encode("utf-8"),
    )
