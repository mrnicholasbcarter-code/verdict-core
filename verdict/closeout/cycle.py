"""One closeout cycle per invocation, and the story state derived from the ledger (D3, D7, D8).

State is never stored. :func:`story_status` and the front half of :func:`run_story` replay the
story's ledger against the declaration's fingerprint and an injected clock; no argument,
option or file sets the clock or the window. The caller holds the ledger lock (wave 4); a
story whose ledger fails verification stops alone (``ledger_corrupt``).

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
from datetime import datetime, timedelta, timezone
from typing import Any

from verdict.closeout import declaration, draft, execute, identity, ledger, onmain
from verdict.closeout.allowlist import RefusalError
from verdict.closeout.identity import InstalledMain, Run

__all__ = [
    "DOCTOR_ARGV",
    "MAX_FAILED_CYCLES",
    "ON_MAIN_WAIT",
    "InstalledMain",
    "Runtime",
    "StoryResult",
    "production_runtime",
    "reset_story",
    "run_all",
    "run_story",
    "story_status",
]

DOCTOR_ARGV = ("doctor", "--json")
DOCTOR_TIMEOUT_SECONDS = 180
MAX_FAILED_CYCLES = 3
ON_MAIN_WAIT = timedelta(hours=24)

WAIT_EXCEEDED = "on_main_wait_exceeded"
DOCTOR_FAILED = "doctor_not_green"

# States (the ``status`` vocabulary, spec "status").
NOT_STARTED = "not_started"
WAITING_INSTALL = "waiting_install"
NEEDS_FIRST = "needs_first"
WAITING_CHECKS = "waiting_checks"
WAITING_WINDOW = "waiting_window"
NEEDS_FRESH = "needs_fresh"
NEEDS_DRAFT = "needs_draft"
DRAFT_INVALID = "draft_invalid"
AWAITING_CONFIRMATION = "awaiting_confirmation"
NEEDS_PERSON = "needs_person"
LEDGER_CORRUPT = "ledger_corrupt"
REFUSED = "refused"

_RUNNABLE = (NEEDS_FIRST, NEEDS_FRESH, WAITING_CHECKS)
_WAITING_SKIPS = ("pr_not_merged", "merge_commit_not_installed")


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


@dataclass(frozen=True)
class StoryResult:
    story: str
    state: str
    reason: str | None = None
    until: datetime | None = None  # end of the wait for waiting_window / waiting_checks
    failed_cycles: int = 0
    ran: bool = False  # a cycle ran in this invocation
    seq: int | None = None  # ledger_corrupt: the entry that failed verification
    exit_code: int = 0
    skip: identity.Skip | None = None
    draft: str | None = None  # "stale": an offered draft whose declaration changed


# --- replay ------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Cycle:
    number: int
    status: str  # passed | failed | pending | incomplete
    first_seq: int
    last_seq: int
    at: datetime  # the latest step time of the cycle


def _when(entry: ledger.Entry) -> datetime:
    return datetime.fromisoformat(str(entry.fields["at"]))


def _stamp(now: datetime) -> str:
    return now.astimezone(timezone.utc).isoformat()


def _is_step(entry: ledger.Entry) -> bool:
    return "step" in entry.fields and "cycle" in entry.fields


def _on_main_passed(entry: ledger.Entry) -> bool:
    fields = entry.fields
    return (
        entry.kind != "skip"
        and fields.get("step") == "on_main"
        and fields.get("failed") is None
        and fields.get("pending") is False
    )


def _expected_steps(decl: declaration.Declaration) -> list[str]:
    return [f"item-{n}" for n in range(1, len(decl.acceptance) + 1)] + ["doctor"]


def _cycles(
    entries: Sequence[ledger.Entry], decl: declaration.Declaration, fp: str
) -> list[_Cycle]:
    """The cycles of this fingerprint, in order; other fingerprints count nothing."""
    grouped: dict[int, list[ledger.Entry]] = {}
    for entry in entries:
        if _is_step(entry) and entry.fields.get("fingerprint") == fp:
            grouped.setdefault(int(entry.fields["cycle"]), []).append(entry)
    expected = _expected_steps(decl)
    out: list[_Cycle] = []
    on_main_seen = False
    for number in sorted(grouped):
        group = grouped[number]
        ran = {e.fields["step"] for e in group if e.kind != "skip"}
        on_main_seen = on_main_seen or any(_on_main_passed(e) for e in group)
        if any(e.kind != "skip" and e.fields.get("failed") is not None for e in group):
            status = "failed"
        elif any(e.kind == "skip" for e in group) or not set(expected) <= ran:
            status = "incomplete"
        elif any(e.fields.get("pending") is True for e in group):
            status = "pending"
        elif not on_main_seen:
            status = "incomplete"
        else:
            status = "passed"
        out.append(
            _Cycle(
                number,
                status,
                min(e.seq for e in group),
                max(e.seq for e in group),
                max(_when(e) for e in group),
            )
        )
    return out


def _after_reset(entries: Sequence[ledger.Entry]) -> int:
    return max((e.seq for e in entries if e.kind == "reset"), default=0)


def _wait_start(entries: Sequence[ledger.Entry], fp: str) -> datetime | None:
    """When the current wait for required checks began (replay of ``on_main`` entries).

    It starts at the first pending ``on_main`` after the latest answer that settled the
    question: a pass, or a failure that is not itself the exceeded wait. A reset also ends it.
    """
    boundary = _after_reset(entries)
    start: datetime | None = None
    for entry in entries:
        fields = entry.fields
        if entry.seq <= boundary or entry.kind == "skip" or not _is_step(entry):
            continue
        if fields.get("step") != "on_main" or fields.get("fingerprint") != fp:
            continue
        failed = fields.get("failed")
        if fields.get("pending") is True:
            start = start or _when(entry)
        elif failed is None or failed != WAIT_EXCEEDED:
            start = None
    return start


def _merge_oid(entries: Sequence[ledger.Entry], pr: int) -> str | None:
    """The cached merge commit for this ``pr`` (the cache is keyed on it)."""
    for entry in reversed(entries):
        if entry.kind == "merge" and entry.fields.get("pr") == pr:
            oid = entry.fields.get("oid")
            return oid if isinstance(oid, str) and identity.is_sha(oid) else None
    return None


def _derive(
    decl: declaration.Declaration, entries: Sequence[ledger.Entry], now: datetime
) -> StoryResult:
    """The story's state, and ``draft: stale`` when an offered draft no longer matches."""
    state = _derive_state(decl, entries, now)
    if draft.is_stale(entries, declaration.fingerprint(decl)):
        return dataclasses.replace(state, draft="stale")
    return state


def _last_merge_skip(entries: Sequence[ledger.Entry]) -> str | None:
    """The reason of the newest step-less ``skip`` (a merge lookup or ancestry skip), if any."""
    for entry in reversed(entries):
        if entry.kind == "skip" and not _is_step(entry):
            reason = entry.fields.get("reason")
            return reason if isinstance(reason, str) else None
    return None


def _derive_state(
    decl: declaration.Declaration, entries: Sequence[ledger.Entry], now: datetime
) -> StoryResult:
    story = decl.story
    fp = declaration.fingerprint(decl)
    if not entries:
        return StoryResult(story, NOT_STARTED)
    if _merge_oid(entries, decl.pr) is None:
        return StoryResult(story, WAITING_INSTALL, _last_merge_skip(entries) or "pr_not_merged")
    cycles = _cycles(entries, decl, fp)
    if not cycles:
        changed = any(_is_step(e) and e.fields.get("fingerprint") != fp for e in entries)
        return StoryResult(story, NEEDS_FIRST, "declaration_changed" if changed else None)
    boundary = _after_reset(entries)
    failed = sum(1 for c in cycles if c.status == "failed" and c.last_seq > boundary)
    latest = cycles[-1]

    def make(
        state: str, *, reason: str | None = None, until: datetime | None = None, exit_code: int = 0
    ) -> StoryResult:
        return StoryResult(story, state, reason, until, failed, exit_code=exit_code)

    first = next((c for c in cycles if c.status == "passed"), None)
    if first is None:
        if failed >= MAX_FAILED_CYCLES:
            return make(NEEDS_PERSON, exit_code=1)
        if latest.status == "pending":
            start = _wait_start(entries, fp) or latest.at
            return make(WAITING_CHECKS, until=start + ON_MAIN_WAIT)
        return make(NEEDS_FIRST, exit_code=_cycle_exit(latest))
    later = [c for c in cycles if c.number > first.number]
    if later and later[-1].status == "passed":
        if draft.is_live(entries, fp):
            return make(AWAITING_CONFIRMATION)
        if draft.rejection(entries, fp) is not None:
            return make(DRAFT_INVALID, exit_code=1)
        return make(NEEDS_DRAFT)
    if failed >= MAX_FAILED_CYCLES:
        return make(NEEDS_PERSON, exit_code=1)
    if later:
        return make(NEEDS_FRESH, exit_code=_cycle_exit(later[-1]))
    end = first.at + timedelta(hours=decl.freshness_window_hours)
    if now < end:
        return make(WAITING_WINDOW, until=end)
    return make(NEEDS_FRESH)


def _cycle_exit(cycle: _Cycle) -> int:
    return 1 if cycle.status in ("failed", "incomplete") else 0


def _replayed(story: str) -> tuple[list[ledger.Entry], StoryResult | None]:
    try:
        return ledger.replay(story), None
    except ledger.LedgerCorruptError as exc:
        return [], StoryResult(story, LEDGER_CORRUPT, str(exc), seq=exc.seq, exit_code=1)


def story_status(decl: declaration.Declaration, clock: Callable[[], datetime]) -> StoryResult:
    """The state of one story by replay alone: no process is started, nothing is written."""
    entries, corrupt = _replayed(decl.story)
    if corrupt is not None:
        return corrupt
    return _derive(decl, entries, clock())


# --- running a cycle ---------------------------------------------------------------------


def _record_skip(
    decl: declaration.Declaration, runtime: Runtime, skip: identity.Skip
) -> StoryResult:
    """Write the named skip (and its broken field) to the ledger; return the story's result.

    The entry has no ``step`` or ``cycle``, so it is not a run and never counts toward one.
    """
    fields: dict[str, Any] = {"reason": skip.reason, "pr": decl.pr, "at": _stamp(runtime.clock())}
    if skip.field is not None:
        fields["field"] = skip.field
    ledger.append(decl.story, "skip", fields)
    return _skipped(decl.story, skip)


def _skipped(story: str, skip: identity.Skip) -> StoryResult:
    state = (
        WAITING_INSTALL
        if skip.reason.startswith("lookup_") or skip.reason in _WAITING_SKIPS
        else REFUSED
    )
    code = 0 if skip.reason in _WAITING_SKIPS else 1
    return StoryResult(story, state, skip.reason, exit_code=code, skip=skip)


def run_story(decl: declaration.Declaration, runtime: Runtime) -> StoryResult:
    """One invocation for one story: replay, withdrawal, state, then identity only for a cycle.

    Nothing is spawned until the state says a cycle may run (or the merge is still unknown):
    a story in its window or waiting for a person asks neither ``gh`` nor ``git``.
    """
    entries, corrupt = _replayed(decl.story)
    if corrupt is not None:
        return corrupt
    # A changed declaration takes its offered draft back before any command is spawned.
    draft.withdraw_stale(decl, runtime.clock())
    entries = ledger.replay(decl.story)
    root = runtime.installed.root
    oid = _merge_oid(entries, decl.pr)
    if oid is None:
        found = identity.lookup_merge(decl.pr, runtime.run, cwd=root)
        if isinstance(found, identity.Skip):
            return _record_skip(decl, runtime, found)
        oid = found.oid
        ledger.append(
            decl.story, "merge", {"pr": decl.pr, "oid": oid, "at": _stamp(runtime.clock())}
        )
        entries = ledger.replay(decl.story)
    state = _derive(decl, entries, runtime.clock())
    ran = False
    if state.state in _RUNNABLE:
        problem = identity.check_merge_installed(oid, runtime.installed.sha, runtime.run, cwd=root)
        if problem is not None:
            return _record_skip(decl, runtime, problem)
        _run_cycle(decl, runtime, entries, oid)
        ran = True
        entries = ledger.replay(decl.story)
        state = _derive(decl, entries, runtime.clock())
    if runtime.build_drafts and _wants_draft(state, entries, decl, runtime):
        refused = _build_draft(decl, runtime)
        if refused is not None:
            return dataclasses.replace(refused, ran=ran)
        state = _derive(decl, ledger.replay(decl.story), runtime.clock())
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


def run_all(decls: Sequence[declaration.Declaration], runtime: Runtime) -> list[StoryResult]:
    """Every story in turn; a story that cannot be read or run stops only itself."""
    return [run_story(decl, runtime) for decl in decls]


def reset_story(decl: declaration.Declaration, runtime: Runtime) -> StoryResult:
    """Record a ``reset`` for a story that needs a person; history stays, the count restarts."""
    entries, corrupt = _replayed(decl.story)
    if corrupt is not None:
        return corrupt
    now = runtime.clock()
    state = _derive(decl, entries, now)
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
        decl.story, "reset", {"fingerprint": declaration.fingerprint(decl), "at": _stamp(now)}
    )
    return _derive(decl, ledger.replay(decl.story), now)


def _next_cycle(entries: Sequence[ledger.Entry]) -> int:
    return max((int(e.fields["cycle"]) for e in entries if _is_step(e)), default=0) + 1


def _run_cycle(
    decl: declaration.Declaration, runtime: Runtime, entries: Sequence[ledger.Entry], oid: str
) -> None:
    fp = declaration.fingerprint(decl)
    number = _next_cycle(entries)
    cycles = _cycles(entries, decl, fp)
    kind = "fresh" if any(c.status == "passed" for c in cycles) else "first"
    on_main_done = any(_on_main_passed(e) for e in entries if e.fields.get("fingerprint") == fp)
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
            "at": _stamp(started),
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
            "at": _stamp(runtime.clock()),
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
        start = _wait_start(entries, base["fingerprint"]) or now
        if now - start >= ON_MAIN_WAIT:
            failed, pending = WAIT_EXCEEDED, False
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
            "at": _stamp(now),
            "failed": failed,
            "pending": pending,
            "required": [execute.scrub_text(name) for name in result.required],
            "detail": execute.scrub_text(result.detail),
            "marker": execute.scrub_text(result.marker),
            "required_output": {"path": rel, "sha256": hashlib.sha256(required_text).hexdigest()},
        },
        output=execute.scrub_text(result.stdout).encode("utf-8"),
    )
