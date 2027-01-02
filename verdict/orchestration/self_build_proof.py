"""S06 SelfBuildProof runner.

Production path on current main:

1. ``verdict doctor`` must be green (fail closed otherwise)
2. ``verdict story run <issue>`` advances the durable lifecycle
3. Receipt, ready_at and research fetches are loaded from the story run on disk
4. Closeout status is read; this runner never merges
5. S06 metrics and labeled fault evidence are written to the output directory

Unauthorized merge is refused. Manual interventions label the run ``assisted``.
Failed or blocked stories cannot be autonomous proof.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from verdict.orchestration.s06_faults import (
    FAULT_ENV,
    FAULT_TYPES,
    FaultHarness,
    S06FaultError,
    apply_fault_to_receipt,
    parse_serve_endpoint,
    receipt_fault_fields,
)
from verdict.orchestration.s06_metrics import (
    FORMULAS,
    METRIC_NAMES,
    S06MetricsError,
    aggregate_s06_metrics,
    compute_s06_metrics,
    require_complete_metrics,
)
from verdict.security import redact_text

ELIGIBLE_LABELS = frozenset({"type/story", "horizon:next"})
SIZE_LABELS = frozenset({"size:S", "size:M"})
FAILED_STATES = frozenset({"blocked", "failed", "cancelled"})
# States that show a story got past an injected fault. Most are not terminal:
# ``story run`` also returns at waits on checks, merge, freshness or confirmation,
# which a fault drill cannot finish by itself. Recovery is not completion;
# ``_run_one`` still requires ``done`` and its evidence before a run counts.
RECOVERED_STATES = frozenset(
    {
        "ready",
        "done",
        "wait_merge",
        "wait_checks",
        "closeout",
        "wait_freshness",
        "wait_confirmation",
    }
)


class SelfBuildProofError(RuntimeError):
    """Fail-closed proof error."""


@dataclass
class ProofPorts:
    doctor: Callable[[], Mapping[str, Any]]
    story_run: Callable[[int], Mapping[str, Any]]
    closeout_status: Callable[[int], Mapping[str, Any]]
    load_issue: Callable[[int], Mapping[str, Any]]
    list_eligible: Callable[[], Sequence[Mapping[str, Any]]]
    merge: Callable[[int], Mapping[str, Any]] | None = None
    now: Callable[[], datetime] = field(default=lambda: datetime.now(timezone.utc))


@dataclass
class SelfBuildProof:
    """Orchestrate doctor, story run, metrics, faults and the proof report."""

    ports: ProofPorts
    output_dir: Path
    consecutive: int = 1
    fault: str | None = None
    merge_authorized: bool = False
    interventions_manual: int | None = None
    interventions_authorized: int | None = None
    supplied_graph: bool = False
    supplied_scope: bool = False

    def run_proof(self, issue_number: int | None = None) -> dict[str, Any]:
        if self.consecutive < 1:
            raise SelfBuildProofError("consecutive must be a positive integer")
        if self.fault is not None and self.fault not in FAULT_TYPES:
            raise SelfBuildProofError(f"unknown fault type: {self.fault}")
        if self.interventions_manual is None or self.interventions_authorized is None:
            raise SelfBuildProofError("intervention counts are required")
        if self.interventions_manual < 0 or self.interventions_authorized < 0:
            raise SelfBuildProofError("intervention counts must be non-negative")

        doctor = dict(self.ports.doctor())
        if doctor.get("ok") is not True:
            raise SelfBuildProofError("doctor is not green; proof run refused")

        issues = self._select_issues(issue_number)
        self.output_dir.mkdir(parents=True, exist_ok=True)

        runs: list[dict[str, Any]] = []
        streak_broken = False
        proof_ok = True
        fault_evidence: dict[str, Any] | None = None
        for issue in issues:
            record, fault_evidence = self._run_one(issue)
            runs.append(record)
            if record["claim"] != "autonomous" or record.get("proof_ok") is not True:
                streak_broken = True
            if record.get("proof_ok") is not True:
                proof_ok = False

        aggregate = aggregate_s06_metrics(runs)
        report = {
            "schema": "verdict.self-build-proof/v1",
            "generated_at": self.ports.now().isoformat().replace("+00:00", "Z"),
            "doctor": {"status": doctor.get("status", "ok"), "ok": True},
            "consecutive_requested": self.consecutive,
            "runs": runs,
            "aggregate": aggregate,
            "fault": fault_evidence,
            "repeatability": (not streak_broken) and len(runs) == self.consecutive,
            "proof_ok": proof_ok,
            "merge_authorized": self.merge_authorized,
            "limitations": _limitations(),
            "recovery": _recovery_procedures(),
            "commands": [run["command"] for run in runs],
        }
        self._write_outputs(report)
        if not proof_ok:
            raise SelfBuildProofError(
                "proof run failed or blocked, or completion evidence is pending"
            )
        return report

    def refuse_unauthorized_merge(self, issue_number: int) -> dict[str, Any]:
        """Refuse merge unless this proof run was explicitly merge-authorized."""
        if self.merge_authorized:
            if self.ports.merge is None:
                raise SelfBuildProofError("merge authorized but no merge port is wired")
            return dict(self.ports.merge(issue_number))
        return {
            "merged": False,
            "refused": True,
            "reason": "unauthorized_merge",
            "issue": issue_number,
        }

    def _select_issues(self, issue_number: int | None) -> list[dict[str, Any]]:
        if issue_number is not None:
            if issue_number <= 0:
                raise SelfBuildProofError("issue number must be positive")
            first = _require_eligible_issue(dict(self.ports.load_issue(issue_number)))
            selected = [first]
            if self.consecutive == 1:
                return selected
            eligible = [_require_eligible_issue(dict(item)) for item in self.ports.list_eligible()]
            later = [item for item in eligible if int(item["number"]) > issue_number]
            selected.extend(later[: self.consecutive - 1])
            if len(selected) < self.consecutive:
                raise SelfBuildProofError("not enough eligible stories for --consecutive")
            return selected

        eligible = [_require_eligible_issue(dict(item)) for item in self.ports.list_eligible()]
        eligible.sort(key=lambda item: int(item["number"]))
        if len(eligible) < self.consecutive:
            raise SelfBuildProofError("not enough eligible stories for --consecutive")
        return eligible[: self.consecutive]

    def _run_one(self, issue: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
        number = int(issue["number"])
        harness = FaultHarness()
        fault_evidence: dict[str, Any] | None = None
        previous_fault = os.environ.get(FAULT_ENV)
        previous_evidence = os.environ.get("VERDICT_S06_EVIDENCE")
        previous_nonce = os.environ.get("VERDICT_S06_NONCE")
        try:
            if self.fault is not None:
                fault_evidence = self._arm_execution_fault(harness, self.fault, issue=number)
            story = dict(self.ports.story_run(number))
            if not story:
                raise SelfBuildProofError(f"story run for #{number} returned empty evidence")
            if self.fault is not None:
                fired = fault_fired_in_story(story, self.fault)
                if fault_evidence is not None:
                    fault_evidence["fault_fired"] = fired
                    fault_evidence["fault_injected"] = fired
                    if not fired:
                        fault_evidence["recovered"] = False
                        raise SelfBuildProofError("armed fault did not fire")
                recovered_story = self._recover_after_fault(harness, number, story)
                if fault_evidence is not None:
                    fault_evidence["recovered"] = _story_recovered(recovered_story)
                    fault_evidence["recovery_state"] = recovered_story.get("state")
                    if fault_evidence["recovered"] is not True:
                        raise SelfBuildProofError("fault recovery failed closed")
                story = recovered_story
        finally:
            harness.clear_ci_failure()
            harness.clear_network_partition()
            if previous_fault is None:
                os.environ.pop(FAULT_ENV, None)
            else:
                os.environ[FAULT_ENV] = previous_fault
            if previous_evidence is None:
                os.environ.pop("VERDICT_S06_EVIDENCE", None)
            else:
                os.environ["VERDICT_S06_EVIDENCE"] = previous_evidence
            if previous_nonce is None:
                os.environ.pop("VERDICT_S06_NONCE", None)
            else:
                os.environ["VERDICT_S06_NONCE"] = previous_nonce

        closeout = dict(self.ports.closeout_status(number))
        merge = self.refuse_unauthorized_merge(number)

        ready_at = story.get("ready_at") or issue.get("ready_at")
        merged_at = story.get("merged_at")
        done_at = closeout.get("done_at") or story.get("done_at")
        receipt = story.get("receipt")
        story_id = story.get("story_id")
        story_state = str(story.get("state") or "")
        if not (
            isinstance(story_id, str)
            and bool(story_id)
            and isinstance(receipt, Mapping)
            and receipt.get("run_id") == story_id
            and story.get("receipt_verified") is True
        ):
            receipt = None
        proof_ok = (
            story_state == "done"
            and story.get("ok") is True
            and receipt is not None
            and receipt.get("outcome") == "COMPLETE"
            and story.get("closeout_issue") == number
        )

        run_input: dict[str, Any] = {
            "issue_created_at": issue.get("created_at"),
            "ready_at": ready_at,
            "merged_at": merged_at,
            "done_at": done_at if proof_ok else None,
            "receipt": receipt,
            "research_fetches": story.get("research_fetches") if receipt is not None else None,
            "interventions_manual": self.interventions_manual,
            "interventions_authorized": self.interventions_authorized,
        }
        try:
            measured = compute_s06_metrics(run_input)
            require_complete_metrics(measured)
        except S06MetricsError as exc:
            raise SelfBuildProofError(f"metrics failed closed: {exc}") from exc

        if not proof_ok:
            # An unproven story has accepted no work, whatever its receipt says.
            for name in ("first_pass_rate", "accepted_work_per_paid_quota"):
                measured["metrics"][name] = None
                measured["reasons"][name] = "story completion unverified"
        claim = classify_claim(
            interventions_manual=int(self.interventions_manual or 0),
            supplied_graph=self.supplied_graph,
            supplied_scope=self.supplied_scope,
            fault=self.fault,
            fault_evidence=fault_evidence,
            authorized_approvals_recorded=bool(issue.get("authorized_approvals_recorded")),
            story_ok=proof_ok,
            story_state=story_state,
        )
        command = f"verdict self-build-proof --issue {number} --consecutive 1"
        if self.fault:
            command += f" --fault {self.fault}"
        record = {
            "issue": number,
            "command": command,
            "story": {"story_id": story_id, "state": story_state, "ok": story.get("ok")},
            "closeout": closeout,
            "merge": merge,
            "metrics": measured["metrics"],
            "metric_reasons": measured["reasons"],
            "formulas": measured["formulas"],
            "claim": claim,
            "proof_ok": proof_ok,
            "fault_injected": bool(fault_evidence),
            "fault_type": None if fault_evidence is None else fault_evidence.get("fault_type"),
        }
        if fault_evidence is not None and fault_evidence.get("fault_injected") is True:
            record.update(receipt_fault_fields(fault_evidence))
            if isinstance(receipt, Mapping):
                record["labeled_receipt"] = apply_fault_to_receipt(receipt, fault_evidence)
        return record, fault_evidence

    def _arm_execution_fault(
        self, harness: FaultHarness, fault_type: str, *, issue: int
    ) -> dict[str, Any]:
        os.environ[FAULT_ENV] = fault_type
        import secrets

        from verdict.orchestration.s06_faults import clear_story_fault_files
        from verdict.paths import verdict_home

        nonce = secrets.token_hex(16)
        os.environ["VERDICT_S06_NONCE"] = nonce
        evidence_path = self.output_dir / "s06_fault_events.jsonl"
        if evidence_path.exists():
            evidence_path.unlink()
        os.environ["VERDICT_S06_EVIDENCE"] = str(evidence_path)
        clear_story_fault_files(home=verdict_home(), issue=issue)
        try:
            if fault_type == "ci_failure":
                harness.arm_ci_failure()
            elif fault_type == "network_partition":
                host, port = parse_serve_endpoint()
                harness.arm_network_partition(host=host, port=port)
        except S06FaultError as exc:
            raise SelfBuildProofError(f"fault injection failed closed: {exc}") from exc
        return {
            "fault_injected": False,
            "fault_fired": False,
            "fault_type": fault_type,
            "recovered": False,
            "detail": f"{fault_type} armed on the story execution path",
        }

    def _recover_after_fault(
        self, harness: FaultHarness, number: int, first: Mapping[str, Any]
    ) -> dict[str, Any]:
        harness.clear_ci_failure()
        harness.clear_network_partition()
        os.environ.pop(FAULT_ENV, None)
        recovered = dict(self.ports.story_run(number))
        if not recovered:
            raise SelfBuildProofError(f"recovery story run for #{number} returned empty evidence")
        recovered["first_fault_state"] = first.get("state")
        recovered["first_fault_ok"] = first.get("ok")
        return recovered

    def _write_outputs(self, report: Mapping[str, Any]) -> None:
        output = self.output_dir
        measurements = {
            "runs": [
                {"issue": run["issue"], "metrics": run["metrics"], "claim": run["claim"]}
                for run in report["runs"]
            ],
            "aggregate": report["aggregate"],
            "formulas": dict(FORMULAS),
        }
        (output / "measurements.json").write_text(
            json.dumps(measurements, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        (output / "proof.json").write_text(
            json.dumps(report, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8"
        )
        (output / "SELF_BUILD_PROOF.md").write_text(render_report(report), encoding="utf-8")
        if report.get("fault") is not None:
            (output / "fault.json").write_text(
                json.dumps(report["fault"], indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )


def classify_claim(
    *,
    interventions_manual: int,
    supplied_graph: bool,
    supplied_scope: bool,
    fault: str | None,
    fault_evidence: Mapping[str, Any] | None,
    authorized_approvals_recorded: bool,
    story_ok: bool = False,
    story_state: str = "",
) -> str:
    if story_state in FAILED_STATES:
        return "failed"
    if not story_ok or story_state != "done":
        return "pending"
    if interventions_manual > 0 or supplied_graph or supplied_scope:
        return "assisted"
    if fault is not None:
        if not fault_evidence or fault_evidence.get("fault_injected") is not True:
            return "assisted"
        if fault_evidence.get("fault_fired") is not True:
            return "assisted"
        if fault_evidence.get("fault_type") != fault:
            return "assisted"
        if fault_evidence.get("recovered") is not True:
            return "assisted"
    if not authorized_approvals_recorded:
        return "assisted"
    return "autonomous"


def render_report(report: Mapping[str, Any]) -> str:
    lines = [
        "# SELF_BUILD_PROOF",
        "",
        f"Generated: {report.get('generated_at')}",
        "",
        "## Commands",
        "",
    ]
    for command in report.get("commands") or []:
        lines.append(f"- `{command}`")
    lines.extend(["", "## Measurements", ""])
    for name in METRIC_NAMES:
        lines.append(f"- `{name}`: {FORMULAS[name]}")
    lines.extend(["", "## Runs", ""])
    for run in report.get("runs") or []:
        lines.append(
            f"- issue #{run['issue']}: claim={run['claim']} "
            f"manual={run['metrics']['interventions_manual']}"
        )
        for name in METRIC_NAMES:
            lines.append(f"  - {name}: {run['metrics'][name]}")
    aggregate = report.get("aggregate") or {}
    null_counts = aggregate.get("null_run_counts") if isinstance(aggregate, Mapping) else None
    if isinstance(null_counts, Mapping):
        lines.extend(["", "## Aggregate null-run counts", ""])
        for name, count in null_counts.items():
            lines.append(f"- `{name}`: {count}")
    lines.extend(["", "## Limitations", ""])
    for item in report.get("limitations") or []:
        lines.append(f"- {item}")
    lines.extend(["", "## Recovery", ""])
    recovery = report.get("recovery") or {}
    if isinstance(recovery, Mapping):
        for fault_type, text in recovery.items():
            lines.append(f"- `{fault_type}`: {text}")
    lines.extend(
        ["", "## Independent reviewer sign-off", "", "Reviewer:", "Verdict:", "Head SHA:", ""]
    )
    return "\n".join(lines)


def run_proof_entry(
    issue_number: int | None = None,
    *,
    output_dir: Path,
    consecutive: int = 1,
    fault: str | None = None,
    interventions_manual: int,
    interventions_authorized: int,
) -> dict[str, Any]:
    """Production entry used by ``verdict self-build-proof``."""
    runner = SelfBuildProof(
        ports=production_ports(),
        output_dir=output_dir,
        consecutive=consecutive,
        fault=fault,
        interventions_manual=interventions_manual,
        interventions_authorized=interventions_authorized,
    )
    return runner.run_proof(issue_number)


def production_ports(*, repo: Path | None = None) -> ProofPorts:
    root = Path.cwd() if repo is None else repo

    def doctor() -> Mapping[str, Any]:
        from verdict.actions.registry import run_action

        result = run_action("doctor", {"fix": False, "preflight_timeout": 120.0})
        data = dict(result.data)
        data["ok"] = bool(result.ok)
        data["status"] = data.get("status") or ("ok" if result.ok else "issues_found")
        return data

    def story_run(issue: int) -> Mapping[str, Any]:
        from verdict.actions.registry import run_action
        from verdict.paths import verdict_home

        result = run_action("story-run", {"number": issue})
        data = dict(result.data)
        data["ok"] = bool(result.ok)
        data["state"] = data.get("state") or data.get("status")
        story_id = data.get("story_id")
        if isinstance(story_id, str) and story_id:
            data.update(load_story_evidence(story_id, home=verdict_home(), root=root))
        from verdict.orchestration.s06_faults import load_fault_evidence

        events = load_fault_evidence()
        if events:
            data["s06_fault_events"] = events
            data["s06_fault"] = events[-1]
        return data

    def closeout_status(issue: int) -> Mapping[str, Any]:
        import io

        from verdict.closeout.cli import production_context, status_command

        ctx = production_context()
        captured = io.StringIO()
        ctx = type(ctx)(ctx.runtime, ctx.clock, captured, ctx.err, ctx.decl_dir)
        code = status_command(ctx, as_json=True)
        payload: dict[str, Any] = {"ok": code == 0, "issue": issue, "exit_code": code}
        try:
            parsed = json.loads(captured.getvalue() or "{}")
        except json.JSONDecodeError:
            parsed = {}
        if isinstance(parsed, dict):
            payload["stories"] = parsed.get("stories")
            for row in parsed.get("stories") or []:
                if not isinstance(row, Mapping):
                    continue
                story_name = str(row.get("story") or "")
                if story_name in {str(issue), f"#{issue}"} or story_name.startswith(
                    f"story-{issue}-"
                ):
                    payload["state"] = row.get("state")
                    payload["reason"] = row.get("reason")
                    payload["until"] = row.get("until")
                    # closeout status JSON emits state/reason/until, never done_at.
                    # A wait-window `until` is not a completion timestamp.
        return payload

    def load_issue(issue: int) -> Mapping[str, Any]:
        return _gh_issue(root, issue)

    def list_eligible() -> Sequence[Mapping[str, Any]]:
        return _gh_eligible_issues(root)

    return ProofPorts(
        doctor=doctor,
        story_run=story_run,
        closeout_status=closeout_status,
        load_issue=load_issue,
        list_eligible=list_eligible,
        merge=None,
    )


def load_story_evidence(story_id: str, *, home: Path, root: Path) -> dict[str, Any]:
    """Load receipt, ready_at and research fetches from the story run on disk."""
    from verdict.orchestration.deliver_service import read_delivery_record
    from verdict.orchestration.receipt import _read_bytes_nofollow, verify_run_receipt_from_bytes
    from verdict.repository_identity import resolve_repository

    evidence: dict[str, Any] = {"closeout_issue": None, "receipt_verified": False}
    if not story_id or story_id == ".." or Path(story_id).name != story_id:
        return evidence
    try:
        identity = resolve_repository(root)
    except (OSError, ValueError):
        return evidence
    run_dir = home / "repos" / identity.key / "runs" / story_id

    try:
        raw = _read_bytes_nofollow(run_dir / "receipt.json")
        events_raw = _read_bytes_nofollow(run_dir / "events.jsonl")
        # Same snapshot as verify_run_receipt(repair=False), including torn tails.
        if not verify_run_receipt_from_bytes(raw, events_raw, run_dir):
            receipt = json.loads(raw)
            if receipt.get("run_id") == story_id:
                evidence["receipt"] = receipt
                evidence["receipt_verified"] = True
                evidence["outcome"] = receipt.get("outcome")
                evidence["research_fetches"] = _research_from_receipt(receipt)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    try:
        delivery = read_delivery_record(run_dir)
        if delivery is not None and delivery.run_id == story_id:
            evidence["ready_at"] = delivery.delivered_at or None
            if _closeout_passed(run_dir, identity.repository, delivery.pr_url):
                evidence["closeout_issue"] = delivery.issue_number
    except (OSError, ValueError):
        pass
    from verdict.orchestration.s06_faults import load_fault_evidence

    events = load_fault_evidence(run_dir=run_dir)
    if events:
        evidence["s06_fault_events"] = events
        evidence["s06_fault"] = events[-1]
    ledger_path = (
        home / "repos" / identity.key / "lifecycle" / "stories" / story_id / "ledger.jsonl"
    )
    if ledger_path.is_file():
        evidence["ledger_fault"] = _fault_from_ledger(ledger_path)
    return evidence


def _closeout_passed(run_dir: Path, repository: str, pr_url: str) -> bool:
    """Bind the terminal ledger transition to the delivered and accepted PR."""
    from verdict.orchestration.receipt import _read_bytes_nofollow
    from verdict.story_lifecycle.closeout_stage import merge_accepted_for
    from verdict.story_lifecycle.ledger import StageLedger
    from verdict.story_lifecycle.machine import StoryEvent, StoryState

    ledger = StageLedger(run_dir.parent.parent / "lifecycle", run_dir.name, reject_symlinks=True)
    entries = ledger.fold()
    last = next((e.fields for e in reversed(entries) if e.kind == "transition"), {})
    proof = last.get("evidence")
    if (
        last.get("event") != StoryEvent.CLOSEOUT_PASSED.value
        or last.get("from") != StoryState.CLOSEOUT.value
        or last.get("to") != StoryState.DONE.value
        or not isinstance(proof, Mapping)
        or proof.get("status") != "passed"
        or proof.get("dod_check") is not True
        or not isinstance(proof.get("evidence"), str)
        or not merge_accepted_for(pr_url, entries, repository)
    ):
        return False
    dod = json.loads(_read_bytes_nofollow(Path(proof["evidence"])))
    pr = dod.get("pr") if isinstance(dod, dict) else None
    return (
        type(pr) is int
        and pr > 0
        and pr_url.casefold() == f"https://github.com/{repository}/pull/{pr}".casefold()
    )


def _fault_from_ledger(path: Path) -> dict[str, Any]:
    """Extract CI-gate or gateway-refusal evidence from story ledger transitions."""
    found: dict[str, Any] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return found
    for line in lines:
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        checks = entry.get("checks")
        if isinstance(checks, list) and any(
            isinstance(item, Mapping) and item.get("name") == "s06-ci-failure" for item in checks
        ):
            found = {
                "fault_type": "ci_failure",
                "fault_fired": True,
                "ci_gate_failed": True,
                "source": "ledger",
            }
        detail = str(entry.get("detail") or entry.get("reason") or "")
        if "connection" in detail.lower() and "refus" in detail.lower():
            found = {
                "fault_type": "network_partition",
                "fault_fired": True,
                "gateway_attempted": True,
                "connection_refused": True,
                "source": "ledger",
            }
    return found


def _research_from_receipt(receipt: Mapping[str, Any]) -> list[dict[str, Any]] | None:
    fetches: list[dict[str, Any]] = []
    found = False
    for node in receipt.get("nodes") or []:
        if not isinstance(node, Mapping):
            continue
        for attempt in node.get("attempts") or []:
            if not isinstance(attempt, Mapping):
                continue
            pack = attempt.get("context_pack")
            size = None
            if isinstance(pack, Mapping):
                size = pack.get("context_bytes")
            if size is None:
                size = attempt.get("context_bytes")
            if isinstance(size, int) and not isinstance(size, bool):
                found = True
                fetches.append(
                    {
                        "identity": f"{node.get('node_id')}:{attempt.get('attempt')}",
                        "context_bytes": size,
                    }
                )
    return fetches if found else None


def _story_recovered(story: Mapping[str, Any]) -> bool:
    state = str(story.get("state") or "")
    return story.get("ok") is True or state in RECOVERED_STATES


def fault_fired_in_story(story: Mapping[str, Any], fault_type: str) -> bool:
    """True only when first-run evidence shows the expected fault actually fired."""
    receipt = story.get("receipt")
    if isinstance(receipt, Mapping):
        if receipt.get("fault_injected") is True and receipt.get("fault_type") == fault_type:
            return True
        for node in receipt.get("nodes") or []:
            if not isinstance(node, Mapping):
                continue
            for attempt in node.get("attempts") or []:
                if (
                    isinstance(attempt, Mapping)
                    and attempt.get("fault_injected") is True
                    and attempt.get("fault_type") == fault_type
                ):
                    return True
    records: list[Mapping[str, Any]] = []
    raw_events = story.get("s06_fault_events")
    if isinstance(raw_events, list):
        records.extend(item for item in raw_events if isinstance(item, Mapping))
    for key in ("s06_fault", "ledger_fault"):
        item = story.get(key)
        if isinstance(item, Mapping):
            records.append(item)
    nonce = os.environ.get("VERDICT_S06_NONCE") or ""
    if not nonce:
        return False
    matched = [record for record in records if record.get("fault_nonce") == nonce]
    if fault_type == "ci_failure":
        return any(
            record.get("fault_type") == "ci_failure" and record.get("ci_gate_failed") is True
            for record in matched
        )
    if fault_type == "network_partition":
        return any(
            record.get("fault_type") == "network_partition"
            and record.get("gateway_attempted") is True
            and record.get("connection_refused") is True
            for record in matched
        )
    return story.get("fault_fired") is True and story.get("fault_type") == fault_type


def _require_issue_fields(issue: Mapping[str, Any]) -> dict[str, Any]:
    number = issue.get("number")
    created = issue.get("created_at")
    if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
        raise SelfBuildProofError("issue.number must be a positive integer")
    if not isinstance(created, str) or not created:
        raise SelfBuildProofError("issue.created_at is required")
    labels = issue.get("labels") or []
    if not isinstance(labels, list):
        raise SelfBuildProofError("issue.labels must be a list")
    return dict(issue)


def _require_eligible_issue(issue: Mapping[str, Any]) -> dict[str, Any]:
    checked = _require_issue_fields(issue)
    labels = {str(item) for item in checked.get("labels") or []}
    if not ELIGIBLE_LABELS.issubset(labels):
        raise SelfBuildProofError("issue is missing required eligibility labels")
    if not (SIZE_LABELS & labels):
        raise SelfBuildProofError("issue is missing size:S or size:M")
    return checked


def _gh_issue(repo: Path, number: int) -> dict[str, Any]:
    payload = _gh_json(repo, [f"repos/{{owner}}/{{repo}}/issues/{number}"])
    if not isinstance(payload, dict):
        raise SelfBuildProofError("GitHub issue payload is not an object")
    labels = [
        str(item.get("name"))
        for item in payload.get("labels") or []
        if isinstance(item, Mapping) and item.get("name")
    ]
    return {
        "number": int(payload["number"]),
        "created_at": str(payload.get("created_at") or ""),
        "labels": labels,
        "title": str(payload.get("title") or ""),
        "authorized_approvals_recorded": "merge:auto" in labels,
        "state": payload.get("state"),
    }


def _gh_eligible_issues(repo: Path) -> list[dict[str, Any]]:
    payload = _gh_json(
        repo, ["repos/{owner}/{repo}/issues?state=open&labels=type/story,horizon:next&per_page=100"]
    )
    if not isinstance(payload, list):
        raise SelfBuildProofError("GitHub issue list is not an array")
    eligible: list[dict[str, Any]] = []
    for item in payload:
        if not isinstance(item, Mapping) or item.get("pull_request"):
            continue
        labels = [
            str(label.get("name"))
            for label in item.get("labels") or []
            if isinstance(label, Mapping) and label.get("name")
        ]
        labelset = set(labels)
        if not ELIGIBLE_LABELS.issubset(labelset):
            continue
        if not (SIZE_LABELS & labelset):
            continue
        eligible.append(
            {
                "number": int(item["number"]),
                "created_at": str(item.get("created_at") or ""),
                "labels": labels,
                "title": str(item.get("title") or ""),
                "authorized_approvals_recorded": "merge:auto" in labelset,
            }
        )
    eligible.sort(key=lambda row: int(row["number"]))
    return eligible


def _gh_json(repo: Path, args: list[str]) -> Any:
    from verdict.pr_watcher_github import GitHubClientError, _GhApiClient

    del repo  # gh resolves {owner}/{repo} from the current checkout
    try:
        raw = _GhApiClient()._call(*args)
    except GitHubClientError as exc:
        raise SelfBuildProofError(
            f"GitHub read failed closed: {redact_text(str(exc))[:240]}"
        ) from exc
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SelfBuildProofError("GitHub response was not JSON") from exc


def _limitations() -> list[str]:
    return [
        "Live autonomous completion still requires installed main, GitHub, and admitted routes.",
        "This runner never merges; unauthorized merge is refused.",
        "ACP remains opt-in; OpenCode is the default worker.",
        "issue_to_merge_seconds and issue_to_done_seconds stay null until those timestamps exist.",
        "Assisted runs (manual intervention, supplied DAG or scope) do not count as autonomous proof.",
    ]


def _recovery_procedures() -> dict[str, str]:
    return {
        "planner_timeout": "Kill the hung planner at 300s, label the fault, resume from durable story state.",
        "worker_crash": "SIGKILL is isolated; resume or reassign the worker from the lease and checkpoint.",
        "ci_failure": "Clear VERDICT_S06_CI_FAILURE, re-run checks, and keep the injected failure out of the real failure rate.",
        "network_partition": "Restore VERDICT_SERVE_URL, confirm the serve endpoint accepts connections, then resume.",
    }
