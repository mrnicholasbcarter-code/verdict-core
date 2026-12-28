"""RS1 research-stage bench: retrieval pack vs free researchers plus synthesis.

The bench changes no orchestrate pack path. Live calls require consent, a
budget and a stop-rule file written before the run. Tests inject fakes.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from verdict.bench_harness import ArmResult, BenchTask, compare_arms, load_task_set, run_arm
from verdict.context_pack import estimate_tokens
from verdict.orchestration.contracts import WorkNode
from verdict.orchestration.worker_context import build_worker_context

READ_TOOLS = frozenset({"read_file", "search_code", "read_doc", "memory_search"})
WRITE_TOOLS = frozenset({"write_file", "apply_patch", "edit_file", "shell", "bash"})
DEFAULT_RESEARCHER_CALL_CAP = 4
DEFAULT_RESEARCHER_TOKEN_CAP = 8_000
DEFAULT_MAX_RESEARCHERS = 3
_METRIC_NAMES = (
    "first_attempt_pass",
    "frontier_tokens_per_accepted",
    "free_tokens",
    "citation_errors",
    "repeated_research_share",
)
_COND = re.compile(
    r"^\s*([ABC])\.(" + "|".join(_METRIC_NAMES) + r")\s*(==|!=|>=|<=|>|<)\s*"
    r"(max|min)?\(?\s*"
    r"(?:([ABC])\.(" + "|".join(_METRIC_NAMES) + r")|([0-9]+(?:\.[0-9]+)?))"
    r"(?:\s*,\s*([ABC])\.(" + "|".join(_METRIC_NAMES) + r"))?"
    r"\)?\s*$"
)


class ResearchBenchError(ValueError):
    """Bench refused to run or produced an invalid report."""


@dataclass(frozen=True)
class Finding:
    claim: str
    source: str

    def to_dict(self) -> dict[str, str]:
        return {"claim": self.claim, "source": self.source}


@dataclass(frozen=True)
class StopRule:
    options: tuple[str, ...]
    expected_result: str
    checkpoints: tuple[dict[str, Any], ...]
    decided_by: str
    digest: str
    raw: bytes


ResearcherFn = Callable[[BenchTask, int, int], Sequence[Mapping[str, Any]]]
SynthFn = Callable[[BenchTask, Sequence[Finding], Path, int], Mapping[str, Any]]
SourceReader = Callable[[str, Path], str | None]


def stop_rule_digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def load_stop_rule(path: Path | None) -> StopRule:
    if path is None:
        raise ResearchBenchError("stop rule is required")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ResearchBenchError("stop rule is unreadable") from exc
    if not raw.strip():
        raise ResearchBenchError("stop rule is empty")
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise ResearchBenchError("stop rule is not valid YAML") from exc
    if not isinstance(data, Mapping):
        raise ResearchBenchError("stop rule must be a mapping")
    for key in ("options", "expected_result", "checkpoints", "decided_by"):
        if key not in data:
            raise ResearchBenchError(f"stop rule missing {key}")
    options = data["options"]
    checkpoints = data["checkpoints"]
    if not isinstance(options, list) or not options:
        raise ResearchBenchError("stop rule options must be a non-empty list")
    if not isinstance(data["expected_result"], str) or not data["expected_result"].strip():
        raise ResearchBenchError("stop rule expected_result is required")
    if not isinstance(data["decided_by"], str) or not data["decided_by"].strip():
        raise ResearchBenchError("stop rule decided_by is required")
    if not isinstance(checkpoints, list) or not checkpoints:
        raise ResearchBenchError("stop rule checkpoints must be a non-empty list")
    parsed: list[dict[str, Any]] = []
    for entry in checkpoints:
        if not isinstance(entry, Mapping):
            raise ResearchBenchError("checkpoint must be a mapping")
        for key in ("after_tasks", "continue_if", "else"):
            if key not in entry:
                raise ResearchBenchError(f"checkpoint missing {key}")
        after = entry["after_tasks"]
        if isinstance(after, bool) or not isinstance(after, int) or after < 1:
            raise ResearchBenchError("checkpoint after_tasks must be a positive integer")
        condition = entry["continue_if"]
        if not isinstance(condition, str) or not _condition_ok(condition):
            raise ResearchBenchError("checkpoint condition cannot be parsed")
        if not isinstance(entry["else"], str) or not entry["else"].strip():
            raise ResearchBenchError("checkpoint else action is required")
        parsed.append(
            {"after_tasks": after, "continue_if": condition, "else": entry["else"].strip()}
        )
    return StopRule(
        options=tuple(str(item) for item in options),
        expected_result=data["expected_result"].strip(),
        checkpoints=tuple(parsed),
        decided_by=data["decided_by"].strip(),
        digest=stop_rule_digest(raw),
        raw=raw,
    )


def _condition_ok(condition: str) -> bool:
    return _COND.match(condition) is not None


def _metric_value(report: Mapping[str, Any], arm: str, name: str) -> float:
    arms = report.get("arms")
    if not isinstance(arms, Mapping) or arm not in arms:
        raise ResearchBenchError(f"report missing arm {arm}")
    value = arms[arm].get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ResearchBenchError(f"metric {arm}.{name} is missing")
    return float(value)


def evaluate_condition(condition: str, report: Mapping[str, Any]) -> bool:
    match = _COND.match(condition)
    if match is None:
        raise ResearchBenchError("checkpoint condition cannot be parsed")
    left_arm, left_name, op, func, right_arm, right_name, literal, right_arm_b, right_name_b = (
        match.groups()
    )
    left = _metric_value(report, left_arm, left_name)
    if literal is not None:
        right = float(literal)
    elif func in {"max", "min"}:
        if not right_arm or not right_name or not right_arm_b or not right_name_b:
            raise ResearchBenchError("checkpoint condition cannot be parsed")
        a = _metric_value(report, right_arm, right_name)
        b = _metric_value(report, right_arm_b, right_name_b)
        right = max(a, b) if func == "max" else min(a, b)
    else:
        if not right_arm or not right_name:
            raise ResearchBenchError("checkpoint condition cannot be parsed")
        right = _metric_value(report, right_arm, right_name)
    if op == ">":
        return left > right
    if op == "<":
        return left < right
    if op == ">=":
        return left >= right
    if op == "<=":
        return left <= right
    if op == "==":
        return left == right
    return left != right


def grant_researcher_tool(tool: str) -> str:
    name = tool.strip()
    if name in WRITE_TOOLS or name not in READ_TOOLS:
        raise ResearchBenchError(f"researcher tool refused: {name}")
    return name


def drop_uncited(findings: Sequence[Mapping[str, Any]]) -> tuple[Finding, ...]:
    kept: list[Finding] = []
    for raw in findings:
        if not isinstance(raw, Mapping):
            continue
        claim = raw.get("claim")
        source = raw.get("source")
        if not isinstance(claim, str) or not claim.strip():
            continue
        if not isinstance(source, str) or not source.strip():
            continue
        kept.append(Finding(claim.strip(), source.strip()))
    return tuple(kept)


def default_read_source(source: str, repo: Path) -> str | None:
    rel = source.split(":", 1)[-1] if source.startswith("file:") else source
    if "://" in rel or rel.startswith("urn:"):
        return None
    path = (repo / rel).resolve()
    try:
        path.relative_to(repo.resolve())
    except ValueError:
        return None
    if not path.is_file():
        return None
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None


def citation_holds(
    finding: Finding, repo: Path, reader: SourceReader = default_read_source
) -> bool:
    text = reader(finding.source, repo)
    if text is None:
        return False
    tokens = [
        tok
        for tok in re.findall(r"[A-Za-z0-9_]{4,}", finding.claim)
        if tok.lower() not in {"that", "this", "with", "from"}
    ]
    if not tokens:
        return finding.claim.lower() in text.lower()
    hits = sum(1 for tok in tokens if tok.lower() in text.lower())
    return hits >= max(1, (len(tokens) + 1) // 2)


def synthesize_pack(
    task: BenchTask,
    findings: Sequence[Finding],
    repo: Path,
    budget: int,
    *,
    reader: SourceReader = default_read_source,
) -> tuple[str, int, tuple[Finding, ...]]:
    kept: list[Finding] = []
    errors = 0
    for finding in findings:
        if citation_holds(finding, repo, reader):
            kept.append(finding)
        else:
            errors += 1
    lines = [f"OBJECTIVE: {task.objective}", "CITED_FINDINGS:"]
    for finding in kept:
        lines.append(f"- {finding.claim} [{finding.source}]")
    text = "\n".join(lines)
    while kept and estimate_tokens(text) > budget:
        kept.pop()
        text = "\n".join(
            [f"OBJECTIVE: {task.objective}", "CITED_FINDINGS:"]
            + [f"- {finding.claim} [{finding.source}]" for finding in kept]
        )
    return text, errors, tuple(kept)


def retrieval_items(task: BenchTask, repo: Path) -> tuple[str, ...]:
    node = WorkNode(
        task.task_id,
        task.objective,
        owned_files=task.owned_files,
        required_context=task.required_context,
        verification_command=task.verification_command,
    )
    context = build_worker_context(node, repo=repo)
    if context.pack is None:
        return (context.text,) if context.text else ()
    items = [unit.content for unit in context.pack.units]
    return tuple(items) if items else ((context.text,) if context.text else ())


def arm_a_pack(task: BenchTask, repo: Path) -> str:
    node = WorkNode(
        task.task_id,
        task.objective,
        owned_files=task.owned_files,
        required_context=task.required_context,
        verification_command=task.verification_command,
    )
    return build_worker_context(node, repo=repo).text


def pad_arm_c(arm_a_items: Sequence[str], target_tokens: int) -> tuple[str, bool]:
    """Pad arm A with next-ranked items. Never exceed arm B. Never truncate an item."""
    chosen: list[str] = []
    for item in arm_a_items:
        candidate = "\n".join([*chosen, item])
        if chosen and estimate_tokens(candidate) > target_tokens:
            break
        if not chosen and estimate_tokens(item) > target_tokens:
            break
        chosen.append(item)
    text = "\n".join(chosen)
    size = estimate_tokens(text) if text else 0
    ran_out = len(chosen) == len(arm_a_items)
    if target_tokens <= 0:
        return text, False
    if size > target_tokens:
        return text, False
    if size >= 0.95 * target_tokens:
        return text, True
    if ran_out:
        return text, True
    return text, False


def _repeated_share(kept: Sequence[Finding], arm_a: str) -> tuple[int, float]:
    if not kept:
        return 0, 0.0
    repeated = sum(1 for finding in kept if finding.claim.lower() in arm_a.lower())
    return repeated, repeated / len(kept)


def _arm_metrics(rows: Sequence[ArmResult]) -> dict[str, Any]:
    usable = [row for row in rows if not row.size_control_invalid]
    accepted = [row for row in usable if row.passed]
    frontier = sum(row.frontier_tokens for row in usable)
    free = sum(row.free_tokens for row in usable)
    citations = sum(row.citation_errors for row in usable)
    kept = sum(row.kept_findings for row in usable)
    repeated = sum(row.repeated_findings for row in usable)
    return {
        "first_attempt_pass": (sum(1 for row in usable if row.passed) / len(usable))
        if usable
        else 0.0,
        "frontier_tokens_per_accepted": (frontier / len(accepted)) if accepted else 0.0,
        "free_tokens": free,
        "citation_errors": citations,
        "repeated_research_share": (repeated / kept) if kept else 0.0,
        "tasks": len(usable),
        "excluded_size_control": sum(1 for row in rows if row.size_control_invalid),
    }


def render_markdown(report: Mapping[str, Any]) -> str:
    lines = [
        "# Research-stage bench report",
        "",
        f"stop_rule_sha256: {report['stop_rule_sha256']}",
        f"researcher_call_cap: {report['researcher_call_cap']}",
        f"researcher_token_cap: {report['researcher_token_cap']}",
        "",
        "| Arm | first-attempt pass | frontier tokens / accepted | free tokens | citation errors | repeated-research share |",
        "|---|---|---|---|---|---|",
    ]
    for arm in ("A", "B", "C"):
        metrics = report["arms"][arm]
        lines.append(
            f"| {arm} | {metrics['first_attempt_pass']} | {metrics['frontier_tokens_per_accepted']} "
            f"| {metrics['free_tokens']} | {metrics['citation_errors']} | {metrics['repeated_research_share']} |"
        )
    lines.append("")
    lines.append("## Per-task pack sizes")
    for row in report["per_task"]:
        lines.append(
            f"- {row['task_id']}: A={row['pack_tokens']['A']} B={row['pack_tokens']['B']} "
            f"C={row['pack_tokens']['C']} size_control_invalid={row['size_control_invalid']}"
        )
    return "\n".join(lines) + "\n"


def run_research_pack_bench(
    *,
    task_set: Path,
    stop_rule: Path | None,
    repo: Path,
    worker_route: str,
    worker_budget: int,
    worker: Callable[[BenchTask, str, str, int], Mapping[str, Any]],
    researchers: ResearcherFn | None = None,
    synthesizer: SynthFn | None = None,
    allow_live: bool = False,
    max_calls: int | None = None,
    max_tokens: int | None = None,
    researcher_call_cap: int = DEFAULT_RESEARCHER_CALL_CAP,
    researcher_token_cap: int = DEFAULT_RESEARCHER_TOKEN_CAP,
    fixture_mode: bool = False,
) -> dict[str, Any]:
    """Run the three-arm bench. Refuses without a stop rule; no model call then."""
    rule = load_stop_rule(stop_rule)
    for tool in sorted(READ_TOOLS):
        grant_researcher_tool(tool)
    if not fixture_mode:
        if not allow_live:
            raise ResearchBenchError("live research bench requires explicit consent")
        if max_calls is None or max_calls < 1 or max_tokens is None or max_tokens < 1:
            raise ResearchBenchError("live research bench requires a call and token budget")
    if not worker_route.strip():
        raise ResearchBenchError("worker_route is required")
    tasks = load_task_set(task_set)
    results: list[ArmResult] = []
    per_task: list[dict[str, Any]] = []
    calls = 0
    tokens = 0

    def _account(row: ArmResult) -> None:
        nonlocal calls, tokens
        calls += 1
        tokens += row.frontier_tokens + row.free_tokens
        if max_calls is not None and calls > max_calls:
            raise ResearchBenchError("call budget exhausted")
        if max_tokens is not None and tokens > max_tokens:
            raise ResearchBenchError("token budget exhausted")

    for task in tasks:
        if task.plan_nodes < 2:
            continue
        pack_a = arm_a_pack(task, repo)
        items_a = retrieval_items(task, repo)
        findings: list[Finding] = []
        citation_errors = 0
        kept: tuple[Finding, ...] = ()
        pack_b = pack_a
        research_free = 0
        synth_frontier = 0
        if researchers is None and not fixture_mode:
            raise ResearchBenchError("researchers are required for a live run")
        if researchers is not None:
            raw_findings: list[Mapping[str, Any]] = []
            for _ in range(DEFAULT_MAX_RESEARCHERS):
                raw_findings.extend(researchers(task, researcher_call_cap, researcher_token_cap))
                research_free += researcher_token_cap
            findings = list(drop_uncited(raw_findings))
            if synthesizer is not None:
                synth = synthesizer(task, findings, repo, worker_budget)
                pack_b = str(synth.get("pack") or "")
                citation_errors = int(synth.get("citation_errors") or 0)
                kept = tuple(synth.get("kept") or ())
                synth_frontier = int(synth.get("frontier_tokens") or 0)
            else:
                pack_b, citation_errors, kept = synthesize_pack(task, findings, repo, worker_budget)
        pack_c, size_ok = pad_arm_c(items_a, estimate_tokens(pack_b) if pack_b else 0)
        repeated, _share = _repeated_share(kept, pack_a)

        def _run(current: BenchTask, pack: str, arm: str) -> ArmResult:
            row = run_arm(
                current,
                arm=arm,
                pack_text=pack,
                worker_route=worker_route,
                worker_budget=worker_budget,
                worker=worker,
            )
            _account(row)
            return row

        row_a = _run(task, pack_a, "A")
        worker_b = _run(task, pack_b, "B")
        row_b = ArmResult(
            task_id=worker_b.task_id,
            arm="B",
            passed=worker_b.passed,
            pack_text=pack_b,
            pack_tokens=estimate_tokens(pack_b) if pack_b else 0,
            frontier_tokens=worker_b.frontier_tokens + synth_frontier,
            free_tokens=worker_b.free_tokens + research_free,
            worker_route=worker_route,
            worker_budget=worker_budget,
            verification_command=task.verification_command,
            citation_errors=citation_errors,
            repeated_findings=repeated,
            kept_findings=len(kept),
            error=worker_b.error,
        )
        worker_c = _run(task, pack_c, "C")
        row_c = ArmResult(
            task_id=worker_c.task_id,
            arm="C",
            passed=worker_c.passed,
            pack_text=pack_c,
            pack_tokens=estimate_tokens(pack_c) if pack_c else 0,
            frontier_tokens=worker_c.frontier_tokens,
            free_tokens=worker_c.free_tokens,
            worker_route=worker_route,
            worker_budget=worker_budget,
            verification_command=task.verification_command,
            size_control_invalid=not size_ok,
            error=worker_c.error,
        )
        results.extend((row_a, row_b, row_c))
        per_task.append(
            {
                "task_id": task.task_id,
                "pack_tokens": {
                    "A": row_a.pack_tokens,
                    "B": row_b.pack_tokens,
                    "C": row_c.pack_tokens,
                },
                "size_control_invalid": not size_ok,
                "citation_errors": citation_errors,
                "worker_route": worker_route,
                "worker_budget": worker_budget,
                "verification_command": list(task.verification_command),
            }
        )
        report_so_far = {
            "arms": {
                "A": _arm_metrics([r for r in results if r.arm == "A"]),
                "B": _arm_metrics([r for r in results if r.arm == "B"]),
                "C": _arm_metrics([r for r in results if r.arm == "C"]),
            }
        }
        done = len(per_task)
        for checkpoint in rule.checkpoints:
            if done == checkpoint["after_tasks"] and not evaluate_condition(
                checkpoint["continue_if"], report_so_far
            ):
                break
        else:
            continue
        break

    report = {
        "schema_version": 1,
        "stop_rule_sha256": rule.digest,
        "researcher_call_cap": researcher_call_cap,
        "researcher_token_cap": researcher_token_cap,
        "worker_route": worker_route,
        "worker_budget": worker_budget,
        "arms": {
            "A": _arm_metrics([r for r in results if r.arm == "A"]),
            "B": _arm_metrics([r for r in results if r.arm == "B"]),
            "C": _arm_metrics([r for r in results if r.arm == "C"]),
        },
        "per_task": per_task,
        "comparison": compare_arms(results),
        "fixture_mode": fixture_mode,
    }
    report["markdown"] = render_markdown(report)
    return report


def write_report(report: Mapping[str, Any], out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "report.json"
    md_path = out_dir / "report.md"
    payload = {k: v for k, v in report.items() if k != "markdown"}
    json_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    md_path.write_text(str(report.get("markdown") or render_markdown(report)), encoding="utf-8")
    return json_path, md_path
