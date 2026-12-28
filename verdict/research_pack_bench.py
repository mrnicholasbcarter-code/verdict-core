"""RS1 research-stage bench: retrieval pack vs free researchers plus synthesis.

The bench changes no orchestrate pack path. Live calls require consent, a
budget and a stop-rule file written before the run. Tests inject fakes.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import yaml

from verdict.bench_harness import ArmResult, BenchTask, compare_arms, load_task_set, run_arm
from verdict.context_pack import estimate_tokens
from verdict.orchestration.contracts import WorkNode
from verdict.orchestration.worker_context import MAX_PACK_TOKEN_BUDGET, build_worker_context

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
_METRIC = r"[ABC]\.(?:" + "|".join(_METRIC_NAMES) + r")"
_NUM = r"[0-9]+(?:\.[0-9]+)?"
_COND = re.compile(
    rf"^\s*({_METRIC})\s*(==|!=|>=|<=|>|<)\s*"
    rf"(?:({_METRIC})|({_NUM})|(max|min)\(({_METRIC}),\s*({_METRIC})\))\s*$"
)
_MAX_SOURCE_BYTES = 262_144
_CITATION_STOP = frozenset({"that", "this", "with", "from", "returns", "return"})


class ResearchBenchError(ValueError):
    """Bench refused to run or produced an invalid report."""


#: Deterministic refusal reasons. Fixed text only: no clock, ordering or randomness.
NO_RESERVATION = "live invocation refused: no provable reservation"
UNCOVERED_RESERVATION = "live invocation refused: reservation cannot cover the invocation"
OVERRUN_RESERVATION = "live invocation refused: reported usage exceeded its reservation"


@dataclass(frozen=True)
class LiveReservation:
    """Caller-asserted authority for live spend, proven against the budget."""

    reservation_id: str
    calls: int
    tokens: int


@dataclass(frozen=True)
class BudgetReservation:
    """One proven claim on remaining calls and tokens."""

    kind: str
    calls: int
    tokens: int


def parse_live_reservation(value: Any) -> LiveReservation:
    """Return a provable reservation or refuse. Never defaults to authority."""
    if isinstance(value, LiveReservation):
        raw_id: Any = value.reservation_id
        raw_calls: Any = value.calls
        raw_tokens: Any = value.tokens
    elif isinstance(value, Mapping):
        raw_id = value.get("reservation_id")
        raw_calls = value.get("calls")
        raw_tokens = value.get("tokens")
    else:
        raise ResearchBenchError(NO_RESERVATION)
    if not isinstance(raw_id, str) or not raw_id.strip():
        raise ResearchBenchError(NO_RESERVATION)
    calls = _require_positive_int(raw_calls, "reservation calls")
    tokens = _require_positive_int(raw_tokens, "reservation tokens")
    return LiveReservation(reservation_id=raw_id, calls=calls, tokens=tokens)


class _BudgetLedger:
    """Deterministic call/token ledger. Refuses anything it cannot prove."""

    def __init__(
        self,
        *,
        max_calls: int | None,
        max_tokens: int | None,
        live: bool,
        reservation: LiveReservation | None,
    ) -> None:
        self._max_calls = max_calls
        self._max_tokens = max_tokens
        self._live = live
        self._reservation = reservation
        self._calls = 0
        self._tokens = 0
        self._held_calls = 0
        self._held_tokens = 0
        self._reservation_calls = reservation.calls if reservation is not None else 0
        self._reservation_tokens = reservation.tokens if reservation is not None else 0

    def remaining_calls(self) -> int | None:
        if self._max_calls is None:
            return None
        return self._max_calls - self._calls - self._held_calls

    def remaining_tokens(self) -> int | None:
        if self._max_tokens is None:
            return None
        return self._max_tokens - self._tokens - self._held_tokens

    def bound_caps(self, call_cap: int, token_cap: int) -> tuple[int, int]:
        """Return researcher caps no larger than the remaining budget."""
        remaining_calls = self.remaining_calls()
        remaining_tokens = self.remaining_tokens()
        if remaining_calls is not None and remaining_calls <= 0:
            raise ResearchBenchError("call budget exhausted")
        if remaining_tokens is not None and remaining_tokens <= 0:
            raise ResearchBenchError("token budget exhausted")
        calls = call_cap if remaining_calls is None else min(call_cap, remaining_calls)
        tokens = token_cap if remaining_tokens is None else min(token_cap, remaining_tokens)
        return calls, tokens

    def admit(self, kind: str, *, calls: int, tokens: int) -> BudgetReservation:
        """Prove one invocation fits before it runs; hold it until settled."""
        if self._live:
            if self._reservation is None:
                raise ResearchBenchError(NO_RESERVATION)
            remaining_calls = self.remaining_calls()
            remaining_tokens = self.remaining_tokens()
            if remaining_calls is not None and calls > remaining_calls:
                raise ResearchBenchError("call budget exhausted")
            if remaining_tokens is not None and tokens > remaining_tokens:
                raise ResearchBenchError("token budget exhausted")
            if calls > self._reservation_calls or tokens > self._reservation_tokens:
                raise ResearchBenchError(UNCOVERED_RESERVATION)
            self._reservation_calls -= calls
            self._reservation_tokens -= tokens
        else:
            if self._max_calls is not None and self._calls + 1 > self._max_calls:
                raise ResearchBenchError("call budget exhausted")
            if self._max_tokens is not None and self._tokens >= self._max_tokens:
                raise ResearchBenchError("token budget exhausted")
        self._held_calls += calls
        self._held_tokens += tokens
        return BudgetReservation(kind=kind, calls=calls, tokens=tokens)

    def settle(self, held: BudgetReservation, *, calls: int, tokens: int) -> None:
        """Apply reported usage. Live usage may never exceed what was proven."""
        self._held_calls -= held.calls
        self._held_tokens -= held.tokens
        if self._live and (calls > held.calls or tokens > held.tokens):
            raise ResearchBenchError(OVERRUN_RESERVATION)
        self._calls += calls
        self._tokens += tokens
        if self._max_calls is not None and self._calls > self._max_calls:
            raise ResearchBenchError("call budget exhausted")
        if self._max_tokens is not None and self._tokens > self._max_tokens:
            raise ResearchBenchError("token budget exhausted")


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


ResearcherFn = Callable[[BenchTask, int, int], Sequence[Mapping[str, Any]] | Mapping[str, Any]]
SynthFn = Callable[[BenchTask, Sequence[Finding], Path, int], Mapping[str, Any]]
SourceReader = Callable[[str, Path], str | None]


def _require_positive_int(value: Any, name: str) -> int:
    """Reject zero, negative, boolean and non-integer budgets before any call."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ResearchBenchError(f"{name} must be a positive integer")
    if value < 1:
        raise ResearchBenchError(f"{name} must be a positive integer")
    return value


def _require_non_negative_int(value: Any, name: str) -> int:
    """Reported usage must be a real non-negative integer before more work."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ResearchBenchError(f"{name} must be a non-negative integer")
    if value < 0:
        raise ResearchBenchError(f"{name} must be a non-negative integer")
    return value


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
    if value is None:
        raise ResearchBenchError(f"metric {arm}.{name} is undefined")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ResearchBenchError(f"metric {arm}.{name} is missing")
    return float(value)


def evaluate_condition(condition: str, report: Mapping[str, Any]) -> bool:
    match = _COND.match(condition)
    if match is None:
        raise ResearchBenchError("checkpoint condition cannot be parsed")
    left_ref, op, right_ref, literal, func, max_left, max_right = match.groups()
    left_arm, left_name = left_ref.split(".", 1)
    left = _metric_value(report, left_arm, left_name)
    if literal is not None:
        right = float(literal)
    elif func in {"max", "min"}:
        a_arm, a_name = max_left.split(".", 1)
        b_arm, b_name = max_right.split(".", 1)
        a = _metric_value(report, a_arm, a_name)
        b = _metric_value(report, b_arm, b_name)
        right = max(a, b) if func == "max" else min(a, b)
    else:
        if not right_ref:
            raise ResearchBenchError("checkpoint condition cannot be parsed")
        right_arm, right_name = right_ref.split(".", 1)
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
        if path.stat().st_size > _MAX_SOURCE_BYTES:
            return None
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None


def citation_holds(
    finding: Finding, repo: Path, reader: SourceReader = default_read_source
) -> bool:
    text = reader(finding.source, repo)
    if text is None:
        return False
    haystack = " ".join(text.lower().split())
    claim = " ".join(finding.claim.lower().split())
    if claim and claim in haystack:
        return True
    numbers = re.findall(r"\d+(?:\.\d+)?", finding.claim)
    if any(number not in text for number in numbers):
        return False
    tokens = [
        tok
        for tok in re.findall(r"[A-Za-z_][A-Za-z0-9_]{3,}", finding.claim)
        if tok.lower() not in _CITATION_STOP
    ]
    if not tokens:
        return bool(claim) and claim in haystack
    return all(tok.lower() in haystack for tok in tokens)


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


def retrieval_items(
    task: BenchTask, repo: Path, *, expand: bool = False, local_only: bool = True
) -> tuple[str, ...]:
    node = WorkNode(
        task.task_id,
        task.objective,
        owned_files=task.owned_files,
        required_context=task.required_context,
        verification_command=task.verification_command,
    )
    context = build_worker_context(
        node, repo=repo, max_context_bytes=1_000_000 if expand else 60_000, local_only=local_only
    )
    ranked: list[str] = []
    if context.pack is not None:
        ranked.extend(unit.content for unit in context.pack.units)
        seen = set(ranked)
        for decision in context.pack.decisions:
            if decision.action != "exclude":
                continue
            unit = next((u for u in context.pack.units if u.unit_id == decision.unit_id), None)
            if unit is not None and unit.content not in seen:
                ranked.append(unit.content)
                seen.add(unit.content)
    if not ranked and context.text:
        ranked.append(context.text)
    return tuple(ranked)


def arm_a_pack(task: BenchTask, repo: Path, *, local_only: bool = True) -> str:
    node = WorkNode(
        task.task_id,
        task.objective,
        owned_files=task.owned_files,
        required_context=task.required_context,
        verification_command=task.verification_command,
    )
    return build_worker_context(node, repo=repo, local_only=local_only).text


def pad_arm_c(arm_a_pack: str, ranked_items: Sequence[str], target_tokens: int) -> tuple[str, bool]:
    """Extend arm A with whole ranked retrieval items without exceeding arm B."""
    if target_tokens <= 0:
        return arm_a_pack, False
    size = estimate_tokens(arm_a_pack) if arm_a_pack else 0
    if size > target_tokens:
        return arm_a_pack, False

    candidates = [item for item in ranked_items if item and item not in arm_a_pack]
    text = arm_a_pack
    for item in candidates:
        candidate = f"{text}\n{item}" if text else item
        if estimate_tokens(candidate) > target_tokens:
            return text, size >= 0.95 * target_tokens
        text = candidate
        size = estimate_tokens(text)
    return text, True


def _repeated_share(kept: Sequence[Finding], arm_a: str) -> tuple[int, float]:
    if not kept:
        return 0, 0.0
    repeated = sum(1 for finding in kept if finding.claim.lower() in arm_a.lower())
    return repeated, repeated / len(kept)


def _arm_metrics(rows: Sequence[ArmResult]) -> dict[str, Any]:
    usable = [row for row in rows if not row.size_control_invalid]
    excluded_size_control = {row.task_id for row in rows if row.size_control_invalid}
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
        "frontier_tokens_per_accepted": (frontier / len(accepted)) if accepted else None,
        "free_tokens": free,
        "citation_errors": citations,
        "repeated_research_share": (repeated / kept) if kept else 0.0,
        "tasks": len(usable),
        "excluded_size_control": len(excluded_size_control),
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
    reservation: LiveReservation | Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run the three-arm bench. Refuses without a stop rule; no model call then."""
    rule = load_stop_rule(stop_rule)
    for tool in sorted(READ_TOOLS):
        grant_researcher_tool(tool)
    live = not fixture_mode
    if live:
        if not allow_live:
            raise ResearchBenchError("live research bench requires explicit consent")
        if max_calls is None or max_calls < 1 or max_tokens is None or max_tokens < 1:
            raise ResearchBenchError("live research bench requires a call and token budget")
        if researchers is None:
            raise ResearchBenchError("researchers are required for a live run")
    if not worker_route.strip():
        raise ResearchBenchError("worker_route is required")
    # Budgets and explicit caps are validated before the first callback: a zero,
    # negative, boolean or non-integer budget must never spend a call.
    _require_positive_int(worker_budget, "worker_budget")
    _require_positive_int(researcher_call_cap, "researcher_call_cap")
    _require_positive_int(researcher_token_cap, "researcher_token_cap")
    if max_calls is not None:
        _require_positive_int(max_calls, "max_calls")
    if max_tokens is not None:
        _require_positive_int(max_tokens, "max_tokens")
    live_reservation = parse_live_reservation(reservation) if live else None
    tasks = load_task_set(task_set)
    results: list[ArmResult] = []
    per_task: list[dict[str, Any]] = []
    ledger = _BudgetLedger(
        max_calls=max_calls, max_tokens=max_tokens, live=live, reservation=live_reservation
    )

    stopped_early = False
    checkpoint_triggered: int | None = None
    stop_action: str | None = None

    for task in tasks:
        if task.plan_nodes < 2:
            continue
        if live:
            held_a = ledger.admit("retrieval:arm_a", calls=1, tokens=MAX_PACK_TOKEN_BUDGET)
            pack_a = arm_a_pack(task, repo, local_only=False)
            ledger.settle(held_a, calls=1, tokens=0)
            held_items = ledger.admit("retrieval:ranked", calls=1, tokens=MAX_PACK_TOKEN_BUDGET)
            items_ranked = retrieval_items(task, repo, expand=True, local_only=False)
            ledger.settle(held_items, calls=1, tokens=0)
        else:
            pack_a = arm_a_pack(task, repo, local_only=True)
            items_ranked = retrieval_items(task, repo, expand=True, local_only=True)
        findings: list[Finding] = []
        citation_errors = 0
        kept: tuple[Finding, ...] = ()
        pack_b = pack_a
        research_free = 0
        research_calls = 0
        synth_frontier = 0
        synth_calls = 0
        if researchers is None and not fixture_mode:
            raise ResearchBenchError("researchers are required for a live run")
        if researchers is not None:
            call_cap, token_cap = ledger.bound_caps(researcher_call_cap, researcher_token_cap)
            held_research = ledger.admit(
                "researchers", calls=call_cap if live else 1, tokens=token_cap if live else 0
            )
            raw = researchers(task, call_cap, token_cap)
            raw_findings: list[Mapping[str, Any]]
            if isinstance(raw, Mapping):
                research_free = _require_non_negative_int(
                    raw.get("free_tokens") or 0, "researcher free_tokens"
                )
                research_calls = _require_non_negative_int(
                    raw.get("calls") or 1, "researcher calls"
                )
                payload = raw.get("findings") or []
                raw_findings = list(payload) if isinstance(payload, list) else []
            else:
                raw_findings = list(raw)
                research_calls = 1
            granted: list[Mapping[str, Any]] = []
            for item in raw_findings:
                tool = "read_file"
                if isinstance(item, Mapping) and item.get("tool"):
                    tool = str(item["tool"])
                grant_researcher_tool(tool)
                granted.append(item)
            findings = list(drop_uncited(granted))
            ledger.settle(held_research, calls=research_calls, tokens=research_free)
            if synthesizer is not None:
                held_synth = ledger.admit(
                    "synthesizer", calls=1, tokens=worker_budget if live else 0
                )
                synth = synthesizer(task, findings, repo, worker_budget)
                if not isinstance(synth, Mapping):
                    raise ResearchBenchError("synthesizer result must be an object")
                synth_frontier = _require_non_negative_int(
                    synth.get("frontier_tokens") or 0, "synthesizer frontier_tokens"
                )
                synth_calls = 1
                claimed = (
                    synth["kept"] if "kept" in synth and synth["kept"] is not None else findings
                )
                verified: list[Finding] = []
                citation_errors = 0
                for kept_item in claimed:
                    checked: Finding | None
                    if isinstance(kept_item, Finding):
                        checked = kept_item
                    elif isinstance(kept_item, Mapping):
                        dropped = drop_uncited((kept_item,))
                        checked = dropped[0] if dropped else None
                    else:
                        checked = None
                    if checked is None:
                        citation_errors += 1
                        continue
                    if citation_holds(checked, repo):
                        verified.append(checked)
                    else:
                        citation_errors += 1
                kept = tuple(verified)
                pack_b, _ignored, kept = synthesize_pack(task, kept, repo, worker_budget)
                del _ignored
                ledger.settle(held_synth, calls=synth_calls, tokens=synth_frontier)
            else:
                pack_b, citation_errors, kept = synthesize_pack(task, findings, repo, worker_budget)
                synth_calls = 0 if live else 1
                ledger.settle(
                    BudgetReservation("synthesis:local", calls=0, tokens=0),
                    calls=synth_calls,
                    tokens=synth_frontier,
                )
        pack_c, size_ok = pad_arm_c(pack_a, items_ranked, estimate_tokens(pack_b) if pack_b else 0)
        repeated, _share = _repeated_share(kept, pack_a)

        def _run(current: BenchTask, pack: str, arm: str) -> ArmResult:
            held = ledger.admit(f"worker:{arm}", calls=1, tokens=worker_budget if live else 0)
            row = run_arm(
                current,
                arm=arm,
                pack_text=pack,
                worker_route=worker_route,
                worker_budget=worker_budget,
                worker=worker,
            )
            ledger.settle(held, calls=1, tokens=row.frontier_tokens + row.free_tokens)
            return row

        row_a = replace(_run(task, pack_a, "A"), size_control_invalid=not size_ok)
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
            size_control_invalid=not size_ok,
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
                stopped_early = True
                checkpoint_triggered = int(checkpoint["after_tasks"])
                stop_action = str(checkpoint["else"])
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
        "comparison": compare_arms([row for row in results if not row.size_control_invalid]),
        "fixture_mode": fixture_mode,
        "stopped_early": stopped_early,
        "checkpoint_triggered": checkpoint_triggered,
        "stop_action": stop_action,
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
