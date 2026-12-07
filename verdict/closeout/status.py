"""The story state vocabulary and the state derived from a ledger by replay alone (D3, D7, D8).

State is never stored. :func:`story_status` and the front half of ``cycle.run_story`` replay the
story's ledger against the declaration's fingerprint and an injected clock; no argument,
option or file sets the clock or the window. A story whose ledger fails verification stops
alone (``ledger_corrupt``). Nothing here starts a process or writes a file.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from verdict.closeout import declaration, draft_report, identity, ledger

MAX_FAILED_CYCLES = 3
ON_MAIN_WAIT = timedelta(hours=24)

WAIT_EXCEEDED = "on_main_wait_exceeded"

# The skips of the merge lookup and of the ancestry check made just before a cycle (D8).
WAITING_SKIPS = ("pr_not_merged", "merge_commit_not_installed")
MERGE_SKIP_PREFIXES = ("lookup_", "pr_not_merged", "merge_")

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

RUNNABLE = (NEEDS_FIRST, NEEDS_FRESH, WAITING_CHECKS)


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


def stamp(now: datetime) -> str:
    return now.astimezone(timezone.utc).isoformat()


def is_step(entry: ledger.Entry) -> bool:
    return "step" in entry.fields and "cycle" in entry.fields


def on_main_passed(entry: ledger.Entry) -> bool:
    fields = entry.fields
    return (
        entry.kind != "skip"
        and fields.get("step") == "on_main"
        and fields.get("failed") is None
        and fields.get("pending") is False
    )


def _expected_steps(decl: declaration.Declaration) -> list[str]:
    return [f"item-{n}" for n in range(1, len(decl.acceptance) + 1)] + ["doctor"]


def cycles_of(
    entries: Sequence[ledger.Entry], decl: declaration.Declaration, fp: str
) -> list[_Cycle]:
    """The cycles of this fingerprint, in order; other fingerprints count nothing."""
    grouped: dict[int, list[ledger.Entry]] = {}
    for entry in entries:
        if is_step(entry) and entry.fields.get("fingerprint") == fp:
            grouped.setdefault(int(entry.fields["cycle"]), []).append(entry)
    expected = _expected_steps(decl)
    out: list[_Cycle] = []
    on_main_seen = False
    for number in sorted(grouped):
        group = grouped[number]
        ran = {e.fields["step"] for e in group if e.kind != "skip"}
        on_main_seen = on_main_seen or any(on_main_passed(e) for e in group)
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


def wait_start(entries: Sequence[ledger.Entry], fp: str) -> datetime | None:
    """When the current wait for required checks began (replay of ``on_main`` entries).

    It starts at the first pending ``on_main`` after the latest answer that settled the
    question: a pass, or a failure that is not itself the exceeded wait. A reset also ends it.
    """
    boundary = _after_reset(entries)
    start: datetime | None = None
    for entry in entries:
        fields = entry.fields
        if entry.seq <= boundary or entry.kind == "skip" or not is_step(entry):
            continue
        if fields.get("step") != "on_main" or fields.get("fingerprint") != fp:
            continue
        failed = fields.get("failed")
        if fields.get("pending") is True:
            start = start or _when(entry)
        elif failed is None or failed != WAIT_EXCEEDED:
            start = None
    return start


def merge_oid(entries: Sequence[ledger.Entry], pr: int) -> str | None:
    """The cached merge commit for this ``pr`` (the cache is keyed on it)."""
    for entry in reversed(entries):
        if entry.kind == "merge" and entry.fields.get("pr") == pr:
            oid = entry.fields.get("oid")
            return oid if isinstance(oid, str) and identity.is_sha(oid) else None
    return None


def derive(
    decl: declaration.Declaration, entries: Sequence[ledger.Entry], now: datetime
) -> StoryResult:
    """The story's state, and ``draft: stale`` when an offered draft no longer matches."""
    state = _derive_state(decl, entries, now)
    if draft_report.is_stale(entries, declaration.fingerprint(decl)):
        return dataclasses.replace(state, draft="stale")
    return state


def _last_merge_skip(entries: Sequence[ledger.Entry], pr: int) -> str | None:
    """The reason of the newest merge-lookup or ancestry skip of ``pr`` that nothing has followed.

    A step (a cycle that ran, or one of its own skips) and a later ``merge`` entry of this ``pr``
    supersede it: the check that skipped has since passed. Skips of another ``pr`` and skips of
    other kinds (a rejected draft) count for nothing here.
    """
    for entry in reversed(entries):
        if is_step(entry) or (entry.kind == "merge" and entry.fields.get("pr") == pr):
            return None
        if entry.kind != "skip" or entry.fields.get("pr") != pr:
            continue
        reason = entry.fields.get("reason")
        if isinstance(reason, str) and reason.startswith(MERGE_SKIP_PREFIXES):
            return reason
    return None


def skip_result(story: str, reason: str) -> StoryResult:
    """The state a merge-lookup or ancestry skip leaves a story in (D8)."""
    state = WAITING_INSTALL if reason.startswith("lookup_") or reason in WAITING_SKIPS else REFUSED
    return StoryResult(story, state, reason, exit_code=0 if reason in WAITING_SKIPS else 1)


def _derive_state(
    decl: declaration.Declaration, entries: Sequence[ledger.Entry], now: datetime
) -> StoryResult:
    story = decl.story
    fp = declaration.fingerprint(decl)
    if not entries:
        return StoryResult(story, NOT_STARTED)
    if merge_oid(entries, decl.pr) is None:
        reason = _last_merge_skip(entries, decl.pr)
        return (
            skip_result(story, reason)
            if reason
            else StoryResult(story, WAITING_INSTALL, "pr_not_merged")
        )
    cycles = cycles_of(entries, decl, fp)
    if not cycles:
        changed = any(is_step(e) and e.fields.get("fingerprint") != fp for e in entries)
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
            start = wait_start(entries, fp) or latest.at
            return make(WAITING_CHECKS, until=start + ON_MAIN_WAIT)
        return make(NEEDS_FIRST, exit_code=_cycle_exit(latest))
    later = [c for c in cycles if c.number > first.number]
    if later and later[-1].status == "passed":
        if draft_report.is_live(entries, fp):
            return make(AWAITING_CONFIRMATION)
        if draft_report.rejection(entries, fp) is not None:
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


def replayed(story: str) -> tuple[list[ledger.Entry], StoryResult | None]:
    try:
        return ledger.replay(story), None
    except ledger.LedgerCorruptError as exc:
        return [], StoryResult(story, LEDGER_CORRUPT, str(exc), seq=exc.seq, exit_code=1)


def story_status(decl: declaration.Declaration, clock: Callable[[], datetime]) -> StoryResult:
    """The state of one story by replay alone: no process is started, nothing is written."""
    entries, corrupt = replayed(decl.story)
    if corrupt is not None:
        return corrupt
    now = clock()
    state = derive(decl, entries, now)
    if state.state in RUNNABLE:  # an ancestry skip just before the cycle that would have run
        reason = _last_merge_skip(entries, decl.pr)
        if reason is not None:
            state = dataclasses.replace(
                skip_result(decl.story, reason),
                failed_cycles=state.failed_cycles,
                draft=state.draft,
            )
    return state
