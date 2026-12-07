"""The draft evidence (D9) and its withdrawal (D8).

A draft is assembled from verified ledger entries only: the ledger is replayed (its chain and
its output digests checked) and every cited step is checked again against its own output file.
Nothing is read from a live command, and nothing is written outside the closeout home, always
through the ``ledger`` write helper. The draft carries no confirmation: only a person adds one.

Layout under ``<home>/<story>/``::

    draft/docs/proof/dod/<story>.json          the evidence
    draft/docs/proof/dod/<story>/<seq>-<step>.txt   the cited outputs, byte for byte
    report.md                                  every run, failed and voided ones too
    rejected/<n>/                              a candidate the draft check refused
    withdrawn/<draft seq>/                     a draft whose declaration changed
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from verdict.closeout import declaration, execute, ledger

ENVIRONMENT = "operator-host"
WITHDRAW_REASON = "declaration_changed"
REJECTED_REASON = "draft_rejected"
CHECK_TIMEOUT_SECONDS = 120
_EVIDENCE_DIR = "docs/proof/dod"


class DraftRefusedError(ValueError):
    """The ledger does not support a draft; nothing was written."""


@dataclass(frozen=True)
class CheckOutput:
    """What the draft check said. ``exit_code`` is None when it could not run to an end."""

    exit_code: int | None
    text: str


CheckRunner = Callable[[Sequence[str]], CheckOutput]


def local_checker(prefix: Sequence[str], cwd: Path, timeout: float) -> CheckRunner:
    """Run ``prefix + args`` as a child process (the tests' route: a given checker command)."""

    def run(args: Sequence[str]) -> CheckOutput:
        try:
            done = subprocess.run(
                [*prefix, *args],
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return CheckOutput(None, f"the draft check could not run: {exc}")
        return CheckOutput(done.returncode, execute.scrub_text(done.stdout + done.stderr))

    return run


def spawn_checker(
    spawn: Callable[..., execute.SpawnResult], root: Path, timeout: float
) -> CheckRunner:
    """Run the check through the ``check_dod`` spawn kind: installed main's interpreter and script."""

    def run(args: Sequence[str]) -> CheckOutput:
        try:
            result = spawn("check_dod", list(args), root=root, timeout=timeout)
        except OSError as exc:
            return CheckOutput(None, f"the draft check could not run: {exc}")
        text = execute.scrub_output(result.stdout, result.stderr, cut=result.cut)
        if result.failure is not None:
            # Any capture failure (timeout, cap, a pipe held open) is no answer, whatever the
            # direct child's exit code: a partial check output must not offer a candidate.
            detail = execute.scrub_text(result.detail)
            text = f"{text}\n{result.failure}: {detail}".strip()
            return CheckOutput(None, text)
        return CheckOutput(result.exit_code, text)

    return run


# --- reading the ledger ------------------------------------------------------------------


def _is_step(entry: ledger.Entry) -> bool:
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


# --- building -----------------------------------------------------------------------------


def _refuse(message: str) -> DraftRefusedError:
    return DraftRefusedError(message)


def _output(story: str, entry: ledger.Entry) -> bytes:
    """The bytes of a step's output, checked once more against the digest in its entry."""
    rel = entry.fields.get("output")
    digest = entry.fields.get("output_sha256")
    if not isinstance(rel, str) or not isinstance(digest, str):
        raise _refuse(f"entry {entry.seq} has no output to cite")
    try:
        data = ledger.read_file(f"{story}/{rel}")
    except (OSError, ledger.PathRefusedError) as exc:
        raise _refuse(f"output of entry {entry.seq} is not readable: {exc}") from exc
    if hashlib.sha256(data).hexdigest() != digest:
        raise _refuse(f"output of entry {entry.seq} does not match its digest")
    return data


def _cycle_steps(
    decl: declaration.Declaration, entries: Sequence[ledger.Entry], fp: str, number: int, kind: str
) -> dict[str, ledger.Entry]:
    """The steps of one cycle of this fingerprint; ``_passed_cycles`` already vouched they held."""
    group = [
        e
        for e in entries
        if _is_step(e) and e.fields["cycle"] == number and e.fields.get("fingerprint") == fp
    ]
    steps: dict[str, ledger.Entry] = {}
    for entry in group:
        if entry.fields["step"] != "on_main":
            steps[entry.fields["step"]] = entry
    wanted = [f"item-{n}" for n in range(1, len(decl.acceptance) + 1)] + ["doctor"]
    for name in wanted:
        found = steps.get(name)
        if found is None:
            raise _refuse(f"cycle {number} has no {name} run")
        if found.kind != kind:
            raise _refuse(f"cycle {number} {name} is not a {kind} run")
    return {name: steps[name] for name in wanted}


def _passed_cycles(
    decl: declaration.Declaration, entries: Sequence[ledger.Entry], fp: str
) -> tuple[int, int]:
    """The first and the latest passing cycle of this fingerprint (the same rule as ``cycle``)."""
    wanted = {f"item-{n}" for n in range(1, len(decl.acceptance) + 1)} | {"doctor"}
    grouped: dict[int, list[ledger.Entry]] = {}
    for entry in entries:
        if _is_step(entry) and entry.fields.get("fingerprint") == fp:
            grouped.setdefault(int(entry.fields["cycle"]), []).append(entry)
    passed: list[int] = []
    on_main_seen = False
    for number in sorted(grouped):
        group = grouped[number]
        ran = {e.fields["step"] for e in group if e.kind != "skip"}
        on_main_seen = on_main_seen or any(
            e.kind != "skip"
            and e.fields["step"] == "on_main"
            and e.fields.get("failed") is None
            and e.fields.get("pending") is False
            for e in group
        )
        clean = all(e.kind != "skip" and e.fields.get("failed") is None for e in group)
        if clean and wanted <= ran and on_main_seen:
            passed.append(number)
    if len(passed) < 2:
        raise _refuse("the ledger holds no first and fresh passing cycle of this declaration")
    return passed[0], passed[-1]


def _on_main(entries: Sequence[ledger.Entry], fp: str, merge_oid: str) -> ledger.Entry:
    for entry in reversed(entries):
        fields = entry.fields
        if (
            _is_step(entry)
            and entry.kind != "skip"
            and fields["step"] == "on_main"
            and fields.get("fingerprint") == fp
            and fields.get("failed") is None
            and fields.get("pending") is False
        ):
            if fields.get("sha") != merge_oid:
                raise _refuse("the on_main run is not of the merge commit")
            return entry
    raise _refuse("no passing on_main run")


def _merge_oid(entries: Sequence[ledger.Entry], pr: int) -> str:
    for entry in reversed(entries):
        if entry.kind == "merge" and entry.fields.get("pr") == pr:
            return str(entry.fields["oid"])
    raise _refuse(f"no merge commit recorded for pull request {pr}")


def _artifact(story: str, entry: ledger.Entry) -> tuple[dict[str, str], bytes, str]:
    data = _output(story, entry)
    name = f"{entry.seq}-{entry.fields['step']}.txt"
    rel = f"{_EVIDENCE_DIR}/{story}/{name}"
    return {"path": rel, "sha256": hashlib.sha256(data).hexdigest()}, data, rel


def _run(story: str, entry: ledger.Entry, marker: str, files: dict[str, bytes]) -> dict[str, Any]:
    artifact, data, rel = _artifact(story, entry)
    files[rel] = data
    fields = entry.fields
    return {
        "at": fields["at"],
        "sha": fields["sha"],
        "environment": ENVIRONMENT,
        "command": fields["command"],
        "real_state_marker": marker,
        "exit_code": fields["exit_code"],
        "raw_output": artifact,
    }


def _stamp(now: datetime) -> str:
    return now.astimezone(timezone.utc).isoformat()


def _free(rel: str) -> str:
    candidate, n = rel, 1
    while ledger.exists(candidate):
        n += 1
        candidate = f"{rel}-{n}"
    return candidate


def build_draft(
    decl: declaration.Declaration,
    *,
    installed_root: Path,
    installed_sha: str,
    now: datetime,
    check: CheckRunner,
) -> ledger.Entry | None:
    """Assemble, check and offer the draft of ``decl``; the entry, or None when rejected.

    Raises ``DraftRefusedError`` (writing nothing) when the verified ledger does not hold a first
    and a fresh cycle of the current declaration, passing, with an on_main run of the merge commit.
    A candidate the check refuses is moved to ``rejected/`` and recorded as a ``skip``.
    """
    story = decl.story
    try:
        entries = ledger.replay(story)
    except ledger.LedgerCorruptError as exc:
        raise _refuse(f"the ledger is corrupt: {exc}") from exc
    fp = declaration.fingerprint(decl)
    first_cycle, fresh_cycle = _passed_cycles(decl, entries, fp)
    first = _cycle_steps(decl, entries, fp, first_cycle, "first")
    fresh = _cycle_steps(decl, entries, fp, fresh_cycle, "fresh")
    merge_oid = _merge_oid(entries, decl.pr)
    on_main = _on_main(entries, fp, merge_oid)

    files: dict[str, bytes] = {}
    acceptance: list[dict[str, Any]] = []
    for index, item in enumerate(decl.acceptance, start=1):
        one, two = first[f"item-{index}"], fresh[f"item-{index}"]
        acceptance.append(
            {
                "criterion": item.criterion,
                "expect": item.expect,
                "expect_exit_code": item.expect_exit_code,
                "first_run": _run(story, one, item.real_state_marker, files),
                "fresh_run": _run(story, two, item.real_state_marker, files),
            }
        )
    doctor = fresh["doctor"]
    doctor_artifact, doctor_data, doctor_rel = _artifact(story, doctor)
    files[doctor_rel] = doctor_data
    on_main_run = _run(story, on_main, str(on_main.fields.get("marker") or ""), files)
    evidence: dict[str, Any] = {
        "schema_version": 1,
        "story": story,
        "kind": decl.kind,
        "author": decl.author,
        "merged_sha": merge_oid,
        "pr": decl.pr,
        "on_main": on_main_run,
        "acceptance": acceptance,
        "freshness_window_hours": decl.freshness_window_hours,
        "stays_true_job": decl.stays_true_job,
        "setup_doctor": {
            "status": "green",
            "command": doctor.fields["command"],
            "at": doctor.fields["at"],
            "raw_output": doctor_artifact,
        },
        "openspec": (
            {"change": decl.openspec_change}
            if decl.openspec_change is not None
            else {"status": "not_applicable", "reason": decl.openspec_not_applicable}
        ),
    }
    text = json.dumps(evidence, indent=2) + "\n"

    if ledger.exists(f"{story}/draft"):  # left by an interrupted build: never reused
        ledger.move_dir(f"{story}/draft", _free(f"{story}/rejected/leftover-{entries[-1].seq + 1}"))
    root_rel = f"{story}/draft"
    for rel, data in files.items():
        ledger.write_file(f"{root_rel}/{rel}", data)
    evidence_rel = f"{root_rel}/{_EVIDENCE_DIR}/{story}.json"
    ledger.write_file(evidence_rel, text.encode("utf-8"))

    draft_dir = ledger.closeout_home() / story / "draft"
    result = check(
        [
            "--draft",
            "--root",
            str(installed_root),
            "--evidence-root",
            str(draft_dir),
            str(draft_dir / _EVIDENCE_DIR / f"{story}.json"),
        ]
    )
    if result.exit_code != 0:
        seq = entries[-1].seq + 1
        target = _free(f"{story}/rejected/{seq}")
        ledger.move_dir(root_rel, target)
        ledger.write_file(f"{target}/checker-output.txt", result.text.encode("utf-8"))
        ledger.append(
            story,
            "skip",
            {
                "reason": REJECTED_REASON,
                "fingerprint": fp,
                "installed_sha": installed_sha,
                "exit_code": result.exit_code,
                "rejected": target.removeprefix(f"{story}/"),
                "at": _stamp(now),
            },
        )
        write_report(decl)
        return None
    entry = ledger.append(
        story,
        "draft",
        {
            "fingerprint": fp,
            "first_cycle": first_cycle,
            "fresh_cycle": fresh_cycle,
            "installed_sha": installed_sha,
            "evidence": f"draft/{_EVIDENCE_DIR}/{story}.json",
            "evidence_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "at": _stamp(now),
        },
    )
    write_report(decl)
    return entry


# --- withdrawing --------------------------------------------------------------------------


def withdraw_stale(decl: declaration.Declaration, now: datetime) -> bool:
    """Take back an offered draft whose declaration changed; True when anything was written.

    The move comes first, then the ``withdraw`` entry, then the report, so an interrupted
    withdrawal finishes on the next run: a draft already moved needs only its entry.
    """
    story = decl.story
    entries = ledger.replay(story)
    fp = declaration.fingerprint(decl)
    live = offered(entries)
    changed = False
    if live is not None and live.fields.get("fingerprint") != fp:
        if ledger.exists(f"{story}/draft"):
            ledger.move_dir(f"{story}/draft", f"{story}/withdrawn/{live.seq}")
        ledger.append(
            story,
            "withdraw",
            {
                "draft": live.seq,
                "draft_fingerprint": live.fields.get("fingerprint"),
                "fingerprint": fp,
                "reason": WITHDRAW_REASON,
                "at": _stamp(now),
            },
        )
        changed = True
    return write_report(decl) or changed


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
        if not _is_step(entry):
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
