"""S06 SelfBuildProof runner.

Production path on current main:

1. ``verdict doctor`` must be green (fail closed otherwise)
2. ``verdict story run <issue>`` advances the durable lifecycle
3. Closeout status is read; this runner never merges
4. S06 metrics and labeled fault evidence are written to the output directory

Unauthorized merge is refused. Manual interventions label the run ``assisted``.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from verdict.orchestration.s06_faults import (
    FAULT_TYPES,
    FaultHarness,
    S06FaultError,
    apply_fault_to_receipt,
    receipt_fault_fields,
    spawn_sleeper,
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
    interventions_manual: int = 0
    interventions_authorized: int = 0
    supplied_graph: bool = False
    supplied_scope: bool = False

    def run_proof(self, issue_number: int | None = None) -> dict[str, Any]:
        if self.consecutive < 1:
            raise SelfBuildProofError("consecutive must be a positive integer")
        if self.fault is not None and self.fault not in FAULT_TYPES:
            raise SelfBuildProofError(f"unknown fault type: {self.fault}")
        if self.interventions_manual < 0 or self.interventions_authorized < 0:
            raise SelfBuildProofError("intervention counts must be non-negative")

        doctor = dict(self.ports.doctor())
        if doctor.get("ok") is not True and doctor.get("status") != "ok":
            raise SelfBuildProofError("doctor is not green; proof run refused")

        issues = self._select_issues(issue_number)
        self.output_dir.mkdir(parents=True, exist_ok=True)

        fault_evidence: dict[str, Any] | None = None
        if self.fault is not None:
            fault_evidence = self._run_fault_drill(self.fault)

        runs: list[dict[str, Any]] = []
        streak_broken = False
        for issue in issues:
            record = self._run_one(issue, fault_evidence)
            runs.append(record)
            if record["claim"] != "autonomous":
                streak_broken = True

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
            "merge_authorized": self.merge_authorized,
            "limitations": _limitations(),
            "recovery": _recovery_procedures(),
            "commands": [run["command"] for run in runs],
        }
        self._write_outputs(report)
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
            first = dict(self.ports.load_issue(issue_number))
            _require_issue_fields(first)
            selected = [first]
            if self.consecutive == 1:
                return selected
            eligible = [_require_issue_fields(dict(item)) for item in self.ports.list_eligible()]
            later = [item for item in eligible if int(item["number"]) > issue_number]
            selected.extend(later[: self.consecutive - 1])
            if len(selected) < self.consecutive:
                raise SelfBuildProofError("not enough eligible stories for --consecutive")
            return selected

        eligible = [_require_issue_fields(dict(item)) for item in self.ports.list_eligible()]
        eligible.sort(key=lambda item: int(item["number"]))
        if len(eligible) < self.consecutive:
            raise SelfBuildProofError("not enough eligible stories for --consecutive")
        return eligible[: self.consecutive]

    def _run_one(
        self, issue: Mapping[str, Any], fault_evidence: Mapping[str, Any] | None
    ) -> dict[str, Any]:
        number = int(issue["number"])
        story = dict(self.ports.story_run(number))
        if not story:
            raise SelfBuildProofError(f"story run for #{number} returned empty evidence")
        closeout = dict(self.ports.closeout_status(number))
        merge = self.refuse_unauthorized_merge(number)

        ready_at = story.get("ready_at") or issue.get("ready_at")
        merged_at = story.get("merged_at")
        done_at = closeout.get("done_at") or story.get("done_at")
        receipt = story.get("receipt")
        if receipt is not None and not isinstance(receipt, Mapping):
            raise SelfBuildProofError("story receipt must be an object")

        run_input: dict[str, Any] = {
            "issue_created_at": issue.get("created_at"),
            "ready_at": ready_at,
            "merged_at": merged_at,
            "done_at": done_at,
            "receipt": receipt if isinstance(receipt, Mapping) else None,
            "research_fetches": story.get("research_fetches"),
            "interventions_manual": self.interventions_manual,
            "interventions_authorized": self.interventions_authorized,
            "outcome": story.get("outcome")
            or (receipt.get("outcome") if isinstance(receipt, Mapping) else None),
        }
        try:
            measured = compute_s06_metrics(run_input)
            require_complete_metrics(measured)
        except S06MetricsError as exc:
            raise SelfBuildProofError(f"metrics failed closed: {exc}") from exc

        claim = classify_claim(
            interventions_manual=self.interventions_manual,
            supplied_graph=self.supplied_graph,
            supplied_scope=self.supplied_scope,
            fault=self.fault,
            fault_evidence=fault_evidence,
            authorized_approvals_recorded=bool(issue.get("authorized_approvals_recorded")),
        )
        command = f"verdict self-build-proof --issue {number} --consecutive 1"
        if self.fault:
            command += f" --fault {self.fault}"
        record = {
            "issue": number,
            "command": command,
            "story": {"state": story.get("state"), "ok": story.get("ok")},
            "closeout": closeout,
            "merge": merge,
            "metrics": measured["metrics"],
            "metric_reasons": measured["reasons"],
            "formulas": measured["formulas"],
            "claim": claim,
            "fault_injected": bool(fault_evidence),
            "fault_type": None if fault_evidence is None else fault_evidence.get("fault_type"),
        }
        if fault_evidence is not None:
            record.update(receipt_fault_fields(fault_evidence))
            if isinstance(receipt, Mapping):
                record["labeled_receipt"] = apply_fault_to_receipt(receipt, fault_evidence)
        return record

    def _run_fault_drill(self, fault_type: str) -> dict[str, Any]:
        harness = FaultHarness()
        child = None
        try:
            if fault_type in {"planner_timeout", "worker_crash"}:
                child = spawn_sleeper(30.0)
                kwargs: dict[str, Any] = {"pid": child.pid}
                if fault_type == "planner_timeout":
                    kwargs["timeout_seconds"] = 0.2
                record = harness.inject(fault_type, **kwargs)
            elif fault_type == "network_partition":
                port = _free_port()
                record = harness.inject(fault_type, host="127.0.0.1", port=port)
            else:
                record = harness.inject(fault_type)
        except S06FaultError as exc:
            raise SelfBuildProofError(f"fault injection failed closed: {exc}") from exc
        finally:
            if child is not None and child.poll() is None:
                child.kill()
                child.wait(timeout=2)
            harness.clear_ci_failure()
            harness.clear_network_partition()
        payload = record.to_dict()
        if payload.get("fault_injected") is not True or payload.get("fault_type") != fault_type:
            raise SelfBuildProofError("fault evidence missing required labels")
        return payload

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
) -> str:
    if interventions_manual > 0 or supplied_graph or supplied_scope:
        return "assisted"
    if fault is not None:
        if not fault_evidence or fault_evidence.get("fault_injected") is not True:
            return "assisted"
        if fault_evidence.get("fault_type") != fault:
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

        result = run_action("story-run", {"number": issue})
        data = dict(result.data)
        data["ok"] = bool(result.ok)
        data["state"] = data.get("state") or data.get("status")
        return data

    def closeout_status(issue: int) -> Mapping[str, Any]:
        import io

        from verdict.closeout.cli import production_context, status_command

        ctx = production_context()
        captured = io.StringIO()
        previous = ctx.out
        ctx = type(ctx)(ctx.runtime, ctx.clock, captured, ctx.err, ctx.decl_dir)
        del previous
        code = status_command(ctx, as_json=True)
        payload: dict[str, Any] = {"ok": code == 0, "issue": issue, "exit_code": code}
        try:
            parsed = json.loads(captured.getvalue() or "{}")
        except json.JSONDecodeError:
            parsed = {}
        if isinstance(parsed, dict):
            payload["stories"] = parsed.get("stories")
            for row in parsed.get("stories") or []:
                if isinstance(row, Mapping) and str(issue) in str(row.get("story") or ""):
                    payload["state"] = row.get("state")
                    if row.get("state") == "done":
                        payload["done_at"] = row.get("until")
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


def _free_port() -> int:
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    sock.close()
    return port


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
        "network_partition": "Release the serve port block, confirm verdict serve accepts connections, then resume.",
    }
