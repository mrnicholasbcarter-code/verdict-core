"""The ledger reads and the report of a closeout draft (D8, D9).

``offered``, ``is_stale``, ``is_live`` and ``rejection`` read a story's draft state from its
replayed ledger; ``render_report`` is a pure function of that ledger and ``write_report`` is its
one writer (through the ``ledger`` write helper). ``draft`` builds and withdraws drafts and
re-exports these names, so callers keep one import.
"""

from __future__ import annotations

from collections.abc import Sequence

from verdict.closeout import declaration, ledger

REJECTED_REASON = "draft_rejected"

# --- reading the ledger ------------------------------------------------------------------


def is_step(entry: ledger.Entry) -> bool:
    return "step" in entry.fields and "cycle" in entry.fields


def offered(entries: Sequence[ledger.Entry]) -> ledger.Entry | None:
    """The latest ``draft`` entry that no ``withdraw`` entry has taken back."""
    withdrawn = {e.fields.get("draft") for e in entries if e.kind == "withdraw"}
    for entry in reversed(entries):
        if entry.kind == "draft" and entry.seq not in withdrawn:
            return entry
    return None


def is_stale(entries: Sequence[ledger.Entry], fingerprint: str) -> bool:
    """An offered draft whose declaration is no longer the current one."""
    live = offered(entries)
    return live is not None and live.fields.get("fingerprint") != fingerprint


def is_live(entries: Sequence[ledger.Entry], fingerprint: str) -> bool:
    live = offered(entries)
    return live is not None and live.fields.get("fingerprint") == fingerprint


def rejection(entries: Sequence[ledger.Entry], fingerprint: str) -> ledger.Entry | None:
    """The latest refusal of this fingerprint's candidate, unless a draft was offered since."""
    for entry in reversed(entries):
        if entry.kind == "draft" and entry.fields.get("fingerprint") == fingerprint:
            return None
        if (
            entry.kind == "skip"
            and entry.fields.get("reason") == REJECTED_REASON
            and entry.fields.get("fingerprint") == fingerprint
        ):
            return entry
    return None


# --- the report ---------------------------------------------------------------------------


def _draft_line(entries: Sequence[ledger.Entry], fp: str) -> list[str]:
    live = offered(entries)
    if live is not None:
        return [
            f"draft: offered (entry {live.seq}, fingerprint {live.fields.get('fingerprint')})",
            "confirmation: pending",
        ]
    lines = ["draft: none offered", "confirmation: none"]
    rejected = rejection(entries, fp)
    if rejected is not None:
        lines[0] = (
            f"draft: rejected by the draft check (entry {rejected.seq},"
            f" kept in {rejected.fields.get('rejected')})"
        )
    return lines


def render_report(decl: declaration.Declaration, entries: Sequence[ledger.Entry]) -> str:
    """The report of a story, a pure function of its ledger."""
    fp = declaration.fingerprint(decl)
    lines = [
        f"# Closeout report: {decl.story}",
        "",
        f"pull request: {decl.pr}",
        f"fingerprint: {fp}",
        *_draft_line(entries, fp),
        "",
        "## Withdrawn drafts",
        "",
    ]
    withdrawals = [e for e in entries if e.kind == "withdraw"]
    for entry in withdrawals:
        lines.append(
            f"- withdrawn draft {entry.fields.get('draft')} at {entry.fields.get('at')}:"
            f" {entry.fields.get('reason')} (was {entry.fields.get('draft_fingerprint')},"
            f" now {entry.fields.get('fingerprint')})"
        )
    if not withdrawals:
        lines.append("none")
    lines += ["", "## Runs", ""]
    for entry in entries:
        if not is_step(entry):
            continue
        fields = entry.fields
        if entry.kind == "skip":
            label = "skipped"
        elif fields.get("fingerprint") != fp:
            label = "voided"
        elif fields.get("failed") is not None:
            label = "failed"
        else:
            label = "run"
        line = (
            f"- {label} seq {entry.seq} cycle {fields['cycle']} step {fields['step']}"
            f" kind {entry.kind} at {fields.get('at')}"
        )
        if entry.kind != "skip":
            line += f" exit {fields.get('exit_code')}"
        if fields.get("failed") is not None:
            line += f" failed {fields['failed']}"
        if fields.get("pending") is True:
            line += " pending"
        line += f" output {fields.get('output') or 'none'}"
        lines.append(line)
        if fields["step"] == "on_main" and fields.get("required"):
            lines.append(f"  required checks: {', '.join(str(n) for n in fields['required'])}")
    lines.append("")
    return "\n".join(lines)


def write_report(decl: declaration.Declaration) -> bool:
    """Rewrite ``report.md`` when it differs from the ledger's; True when it was written.

    A story with no draft history has no report.
    """
    story = decl.story
    entries = ledger.replay(story)
    if not any(
        e.kind in ("draft", "withdraw") or e.fields.get("reason") == REJECTED_REASON
        for e in entries
    ):
        return False
    text = render_report(decl, entries).encode("utf-8")
    rel = f"{story}/report.md"
    if ledger.exists(rel) and ledger.read_file(rel) == text:
        return False
    ledger.write_file(rel, text)
    return True
