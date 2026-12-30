"""Frontier decomposition: goal -> prompt -> WorkGraph, deterministic topology.

Only this module decides *how many* concurrent workers a plan gets and *which*
topology (SOLO / WORKER_CRITIC / PARALLEL_WORK_UNITS) runs it -- the rule is a
pure function of the parsed graph shape, never a model's opinion. The frontier
model only proposes node decomposition; ``choose_topology`` is deterministic
and replayable from the same nodes.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import textwrap
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, overload

from verdict.context_pack import ContextPlan, estimate_tokens
from verdict.orchestration.contracts import (
    AnswerOnlyExecutor,
    NodeKind,
    OrchestrationError,
    Topology,
    WorkerExecutor,
    WorkerTerminal,
    WorkGraph,
    WorkNode,
)
from verdict.orchestration.controller_operations import bounded_executor_call
from verdict.orchestration.verification import resolve_verify_argv
from verdict.orchestration.worker_context import WorkerContext, WorkerPrompt, build_worker_context
from verdict.security import redact_text
from verdict.variants import builder_identity

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)

_NODE_FIELDS = (
    "node_id, objective, kind, story, depends_on, owned_files, required_context, "
    "acceptance, verification_command, barrier, risk, required_capabilities, "
    "coding, reasoning, min_context_tokens"
)


# ---------------------------------------------------------------- topology


def _layers(nodes: Sequence[WorkNode]) -> tuple[tuple[str, ...], ...]:
    """Topological layers over ``nodes``, tolerant of dep ids outside the set."""
    known = {n.node_id for n in nodes}
    remaining = {n.node_id: {d for d in n.depends_on if d in known} for n in nodes}
    done: set[str] = set()
    result: list[tuple[str, ...]] = []
    while remaining:
        ready = sorted(i for i, deps in remaining.items() if deps <= done)
        if not ready:
            raise OrchestrationError(f"choose_topology: dependency cycle among {sorted(remaining)}")
        result.append(tuple(ready))
        done.update(ready)
        for i in ready:
            del remaining[i]
    return tuple(result)


def choose_topology(
    nodes: Sequence[WorkNode], *, max_parallel: int = 3, risk_hint: str = "medium"
) -> tuple[Topology, int, tuple[str, ...]]:
    """Deterministic, replayable topology choice. Never asks a model.

    Rules (first match wins):
      1. one node, kind=implement, risk_hint=low       -> SOLO(1)
      2. one node, otherwise                            -> WORKER_CRITIC(1)
      3. >=2 implement nodes AND a layer of width>=2     -> PARALLEL_WORK_UNITS(min(max_parallel, widest))
      4. otherwise (multiple nodes, no parallel layer)   -> WORKER_CRITIC(1)
    """
    if not nodes:
        raise OrchestrationError("choose_topology: nodes must be non-empty")
    if max_parallel < 1:
        raise OrchestrationError("choose_topology: max_parallel must be >= 1")

    implement_nodes = [n for n in nodes if n.kind is NodeKind.IMPLEMENT]
    layers = _layers(nodes)
    widest = max((len(layer) for layer in layers), default=0)
    risks = sorted({n.risk for n in nodes})
    rationale: list[str] = [
        f"nodes={len(nodes)} implement_nodes={len(implement_nodes)} "
        f"risk_hint={risk_hint} risks={risks}",
        f"layers={len(layers)} widest_layer={widest}",
    ]

    if len(nodes) == 1:
        node = nodes[0]
        if node.kind is NodeKind.IMPLEMENT and risk_hint == "low":
            rationale.append(
                "decision=SOLO: single implement node, low risk_hint -> one worker, no critic"
            )
            return Topology.SOLO, 1, tuple(rationale)
        rationale.append(
            f"decision=WORKER_CRITIC: single node (kind={node.kind.value}, "
            f"risk_hint={risk_hint}) -> worker+critic pair"
        )
        return Topology.WORKER_CRITIC, 1, tuple(rationale)

    if len(implement_nodes) >= 2 and widest >= 2:
        chosen = min(max_parallel, widest)
        rationale.append(
            f"decision=PARALLEL_WORK_UNITS: {len(implement_nodes)} implement nodes, "
            f"widest_layer={widest} -> max_parallel=min({max_parallel},{widest})={chosen}"
        )
        return Topology.PARALLEL_WORK_UNITS, chosen, tuple(rationale)

    rationale.append(
        f"decision=WORKER_CRITIC: {len(nodes)} nodes but no layer width>=2 "
        f"(implement_nodes={len(implement_nodes)}, widest_layer={widest}) -> sequential worker+critic"
    )
    return Topology.WORKER_CRITIC, 1, tuple(rationale)


# ---------------------------------------------------------------- planning prompt


def build_planning_prompt(
    goal: str, repo_map: str, constraints: str, *, spec: str = "", acceptance: str = ""
) -> str:
    """Instruct a frontier model to emit ONLY ``{"nodes": [...]}`` matching WorkNode."""
    prompt = textwrap.dedent(f"""\
        You are decomposing a goal into a small, bounded DAG of work nodes for
        autonomous coding workers that will each run independently.

        GOAL:
        {goal.strip()}

        REPO MAP:
        {repo_map.strip()}

        CONSTRAINTS:
        {constraints.strip() or "(none)"}

        OUTPUT CONTRACT:
        Respond with ONLY a single JSON object, no prose, no markdown code fences:
        {{"nodes": [...]}}
        Each element of "nodes" is an object with EXACTLY these fields:
        {_NODE_FIELDS}
        - kind is one of: implement, research, integrate, review.
        - depends_on, owned_files, required_context, acceptance, required_capabilities
          are lists of strings.
        - verification_command is a list of strings (an argv list). Use "python"
          as argv[0] for Python verification commands (e.g.
          ["python", "-m", "pytest", "-q", "tests/test_x.py"]); the runtime
          resolves it to the active interpreter when needed.
        - required_capabilities uses ONLY model features from: tools, reasoning,
          vision, structured_output (Verdict selects the model; describe work
          in "objective"/"acceptance", not here).
        - barrier must be either "" (empty string) or one of the known runtime
          barrier names: "integration", "ownership", "no_change". Do NOT put
          prose descriptions in barrier; use acceptance or story for that.
        - research nodes (kind="research") have owned_files=[] and produce
          their output as answer text only, never files. Do NOT give a research
          node any owned_files.
        - a node with kind="integrate" owns no files: owned_files must be []. It
          writes nothing and no worker runs for it; it only merges the work of the
          nodes it depends_on and runs its verification_command. Any file that must
          be written (a test, a doc, a config), including the test file its own
          verification_command runs, belongs to an implement node it depends_on, so
          move that work into an implement node.

        RULES:
        1. Decompose into 2-8 nodes total.
        2. Each node must be a small, bounded unit of work: no node should require
           more than roughly 300 changed lines.
        3. owned_files must be disjoint between any two nodes that can run
           concurrently (neither depends on the other, directly or transitively).
        4. Only set depends_on when a node genuinely consumes another node's
           output; never add a dependency that only reflects a desired ordering.
        5. Every node with kind="implement" MUST have a non-empty, runnable,
           scoped verification_command (for example a pytest invocation limited
           to the files/tests it touches).
           Any test file referenced in verification_command MUST appear in
           owned_files (the worker needs write access to run and fix the tests
           it is verified by). So two nodes that can run concurrently must not
           reference the same test file: give each node its own test file.
        6. Include exactly one final node with kind="integrate" that depends_on
           ALL implement nodes, whose verification_command runs the combined
           test suite. The integrate node has owned_files=[] and its
           verification_command may name only test files that already exist in the
           repo or that an implement node creates. Keep verification_command
           test-focused: repo quality gates are run by the runtime at integration.
        7. Use short, stable, snake_case or kebab-case node_id values.
        8. If new shared package-marker files (for example __init__.py) are needed,
           exactly one node must own each file. Every node that needs the file
           must depend_on that owner. Otherwise implement nodes must not require
           those files: Python namespace packages import without __init__.py.

        Return ONLY the JSON object described above.
        """).strip()
    sections = []
    if spec.strip():
        sections.append(f"APPROVED SPEC:\n{spec.strip()}")
    if acceptance.strip():
        sections.append(f"ACCEPTANCE CRITERIA:\n{acceptance.strip()}")
    if sections:
        prompt = re.sub(
            r"\n\n(\s*)REPO MAP:\n",
            lambda match: "\n\n" + "\n\n".join(sections) + f"\n\n{match.group(1)}REPO MAP:\n",
            prompt,
            count=1,
        )
    return prompt


# ---------------------------------------------------------------- parsing


def _extract_json_object(text: str) -> str:
    fence = _JSON_FENCE_RE.search(text)
    candidate = fence.group(1) if fence else text
    start = candidate.find("{")
    if start == -1:
        raise OrchestrationError("parse_plan: no JSON object found in planner output")
    depth = 0
    for i, ch in enumerate(candidate[start:], start=start):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return candidate[start : i + 1]
    raise OrchestrationError("parse_plan: unterminated JSON object in planner output")


# Model-capability vocabulary Verdict understands. Planner models describe WORK
# ("edit files", "run pytest"); Verdict alone decides MODEL requirements, so free
# text never reaches the eligibility ladder.
KNOWN_MODEL_CAPABILITIES = frozenset({"tools", "reasoning", "vision", "structured_output"})
_CAPABILITY_ALIASES = {
    "tool_calling": "tools",
    "tool_use": "tools",
    "function_calling": "tools",
    "thinking": "reasoning",
    "json": "structured_output",
}
WORKER_MIN_CONTEXT_TOKENS = 32_000  # agent system prompt + tools + hydrated node context


def normalize_node_requirements(item: Mapping[str, Any]) -> dict[str, Any]:
    """Map planner-proposed requirements onto Verdict's capability vocabulary.

    - every code-writing worker needs tool calling (it edits files and runs checks);
    - unknown capability phrases are dropped (recorded in ``acceptance`` context
      is unnecessary: they describe work, not model features);
    - min_context_tokens is floored at what a real agent turn needs.
    """
    data = dict(item)
    raw = data.get("required_capabilities") or []
    caps: set[str] = set()
    if isinstance(raw, list):
        for value in raw:
            key = str(value).strip().lower().replace(" ", "_").replace("-", "_")
            key = _CAPABILITY_ALIASES.get(key, key)
            if key in KNOWN_MODEL_CAPABILITIES:
                caps.add(key)
    kind = str(data.get("kind", "implement"))
    if kind in {"implement", "research", "review"}:
        caps.add("tools")
    if data.get("reasoning") is True:
        caps.add("reasoning")
    data["required_capabilities"] = sorted(caps)
    try:
        requested = int(data.get("min_context_tokens") or 0)
    except (TypeError, ValueError):
        requested = 0
    data["min_context_tokens"] = max(requested, WORKER_MIN_CONTEXT_TOKENS)
    return data


# ---------------------------------------------------------------- verification ownership


_PYTEST_FILE_RE = re.compile(r"tests/\S+\.py")
_PYTEST_K_FILE_RE = re.compile(r"tests/\S+\.py(?:::|\s)")


def _test_files_from_argv(argv: Sequence[str]) -> list[str]:
    """Extract test file paths from a verification command (pytest argv).

    Recognises:
      - bare positional ``tests/test_foo.py``
      - ``tests/test_foo.py::TestClass::test_method``
      - ``-k`` selectors are ignored (they name *tests*, not *files*);
        the preceding positional file argument is already captured.
    """
    files: list[str] = []
    for token in argv:
        m = _PYTEST_FILE_RE.match(token)
        if m:
            # Strip ::selector if present
            path = token.split("::")[0]
            if path not in files:
                files.append(path)
    return files


def ensure_verification_files_owned(nodes: list[WorkNode]) -> list[WorkNode]:
    """Add test files from each node's verification_command to owned_files.

    This is a deterministic post-planning fixup: the planner model often lists
    only *source* files in ``owned_files`` but points ``verification_command``
    at test files the worker must edit.  The runtime ownership barrier rejects
    edits to files outside ``owned_files``, so the worker fails on a correct
    edit — a plan defect, not a worker defect.

    Returns a new list with corrected nodes (unchanged nodes are reused).
    """
    result: list[WorkNode] = []
    for node in nodes:
        if node.kind is not NodeKind.IMPLEMENT or not node.verification_command:
            result.append(node)
            continue
        test_files = _test_files_from_argv(node.verification_command)
        missing = [f for f in test_files if not node.owns(f)]
        if not missing:
            result.append(node)
            continue
        new_owned = list(node.owned_files) + missing
        result.append(
            WorkNode(
                node_id=node.node_id,
                objective=node.objective,
                kind=node.kind,
                story=node.story,
                depends_on=node.depends_on,
                owned_files=tuple(new_owned),
                required_context=node.required_context,
                acceptance=node.acceptance,
                verification_command=node.verification_command,
                barrier=node.barrier,
                risk=node.risk,
                required_capabilities=node.required_capabilities,
                coding=node.coding,
                reasoning=node.reasoning,
                min_context_tokens=node.min_context_tokens,
            )
        )
    return result


@dataclass(frozen=True)
class OwnershipConflict:
    """One file owned by two implement nodes that may run at the same time."""

    path: str
    nodes: tuple[str, str]
    # Nodes that own ``path`` only because their verification_command runs it.
    via_verification: tuple[str, ...] = ()


class PlanValidationError(OrchestrationError):
    """The planner answered, but its plan failed validation (model quality, not capacity)."""

    def __init__(self, message: str, conflicts: Sequence[OwnershipConflict] = ()) -> None:
        super().__init__(message)
        self.conflicts = tuple(conflicts)


def ownership_conflicts(
    nodes: Sequence[WorkNode], declared: Mapping[str, WorkNode]
) -> tuple[OwnershipConflict, ...]:
    """Every file shared by two concurrent implement nodes, for the repair prompt.

    WorkGraph stays the validator and stops at the first conflicting pair. This
    lists all pairs under the same rule, so one repair round can fix them all.
    ``declared`` holds the nodes as the planner wrote them, before test files
    from verification commands were added to owned_files.
    """
    deps = {node.node_id: node.depends_on for node in nodes}

    def ancestors(node_id: str) -> set[str]:
        seen: set[str] = set()
        stack = list(deps.get(node_id, ()))
        while stack:
            current = stack.pop()
            if current not in seen:
                seen.add(current)
                stack.extend(deps.get(current, ()))
        return seen

    writers = [node for node in nodes if node.kind is NodeKind.IMPLEMENT]
    conflicts: list[OwnershipConflict] = []
    for i, left in enumerate(writers):
        for right in writers[i + 1 :]:
            if left.node_id in ancestors(right.node_id) or right.node_id in ancestors(left.node_id):
                continue
            for path in sorted(set(left.owned_files) & set(right.owned_files)):
                via = tuple(
                    node.node_id
                    for node in (left, right)
                    if node.node_id in declared and path not in declared[node.node_id].owned_files
                )
                conflicts.append(OwnershipConflict(path, (left.node_id, right.node_id), via))
    return tuple(conflicts)


def build_repair_prompt(prompt: str, error: OrchestrationError) -> str:
    """Planning prompt plus the validation error, with each ownership conflict spelled out."""
    lines = [prompt, "", "Your previous response failed validation with this error:", str(error)]
    conflicts = error.conflicts if isinstance(error, PlanValidationError) else ()
    if conflicts:
        lines += [
            "",
            "OWNERSHIP CONFLICTS (two nodes can run in parallel when neither depends_on "
            "the other, directly or transitively; parallel nodes must not own the same file):",
        ]
        for conflict in conflicts:
            left, right = conflict.nodes
            line = f"- {conflict.path}: owned by both node {left} and node {right}"
            if conflict.via_verification:
                line += f" (via the verification_command of {', '.join(conflict.via_verification)})"
            lines.append(line)
        lines += [
            "For each file above, do one of:",
            "  1. Keep the file in exactly one node. For a test file, give the other node "
            "its own new test file and run that file in its verification_command.",
            "  2. Serialize the two nodes: one node depends_on the other.",
            "  3. Merge the two nodes into one node.",
        ]
    lines += ["", "Emit ONLY the corrected JSON object. No prose, no fences."]
    return "\n".join(lines)


def parse_plan(text: str, goal: str, *, max_parallel: int = 3) -> WorkGraph:
    """Parse frontier output (tolerant of fences/prose) into a validated, topologized WorkGraph."""
    raw = _extract_json_object(text)
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise OrchestrationError(f"parse_plan: invalid JSON: {exc}") from exc
    if not isinstance(payload, Mapping) or "nodes" not in payload:
        raise OrchestrationError("parse_plan: JSON object must have a 'nodes' key")
    raw_nodes = payload["nodes"]
    if not isinstance(raw_nodes, list) or not raw_nodes:
        raise OrchestrationError("parse_plan: 'nodes' must be a non-empty list")

    nodes: list[WorkNode] = []
    for i, item in enumerate(raw_nodes):
        if not isinstance(item, Mapping):
            raise OrchestrationError(f"parse_plan: node[{i}] must be an object")
        data = normalize_node_requirements(item)
        acceptance = data.get("acceptance")
        if isinstance(acceptance, str) and acceptance.strip():
            data["acceptance"] = [acceptance]
        try:
            nodes.append(WorkNode.from_dict(data))
        except (OrchestrationError, TypeError) as exc:
            raise OrchestrationError(f"parse_plan: node[{i}]: {exc}") from exc

    declared = {node.node_id: node for node in nodes}
    nodes = ensure_verification_files_owned(nodes)
    try:
        graph = WorkGraph(goal=goal, nodes=tuple(nodes), max_parallel=max_parallel)
    except OrchestrationError as exc:
        conflicts = ownership_conflicts(nodes, declared)
        if conflicts:
            raise PlanValidationError(str(exc), conflicts) from exc
        raise
    topology, chosen_max_parallel, rationale = choose_topology(
        graph.nodes, max_parallel=max_parallel
    )
    return WorkGraph(
        goal=goal,
        nodes=graph.nodes,
        topology=topology,
        rationale=rationale,
        max_parallel=chosen_max_parallel,
    )


# ---------------------------------------------------------------- repo map

_AGENTS_MD_WHERE_THINGS_LIVE_MAX_BYTES = 4096


def _agents_md_where_things_live(root: Path) -> str:
    """Extract the 'Where things live' table from AGENTS.md, for planner context.

    Returns the section text (from the heading through the last row) capped at
    ``_AGENTS_MD_WHERE_THINGS_LIVE_MAX_BYTES`` bytes.  Returns an empty string
    when the file is absent, unreadable, or has no such section.
    """
    agents_md = root / "AGENTS.md"
    try:
        text = agents_md.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    # Match from the heading to the next same-level heading or end of file.
    m = re.search(r"^## Where things live\b(.*?)(?=^## |\Z)", text, re.DOTALL | re.MULTILINE)
    if not m:
        return ""
    section = ("## Where things live" + m.group(1)).rstrip()
    return section.encode("utf-8")[:_AGENTS_MD_WHERE_THINGS_LIVE_MAX_BYTES].decode(
        "utf-8", errors="ignore"
    )


def repo_map(
    root: Path,
    *,
    max_files: int = 400,
    include: tuple[str, ...] = ("verdict", "tests", "docs", "openspec"),
) -> str:
    """Compact listing of tracked python/markdown files with line counts, for minimal hydration.

    Slots are allocated round-robin across the ``include`` groups so a large
    ``verdict/`` tree cannot crowd out ``tests/``, ``docs/`` or ``openspec/``.
    Output stays in include-tuple order and alphabetical within each group.

    When ``root/AGENTS.md`` contains a "Where things live" section that section
    is prepended so the planner can assign owned files correctly without an
    operator ``--constraints-file``.
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "ls-files"],
            capture_output=True,
            text=True,
            timeout=20,
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise OrchestrationError(f"repo_map: git ls-files failed: {exc}") from exc

    # Group files by their include prefix, preserving include-tuple order.
    by_prefix: dict[str, list[str]] = {p: [] for p in include}
    for line in proc.stdout.splitlines():
        rel = line.strip()
        if not rel or not (rel.endswith(".py") or rel.endswith(".md")):
            continue
        for p in include:
            if rel.startswith(p.rstrip("/") + "/") or rel == p.rstrip("/"):
                by_prefix[p].append(rel)
                break

    groups = {p: sorted(by_prefix[p]) for p in include}
    taken = {p: 0 for p in include}
    remaining = max_files
    while remaining > 0:
        progressed = False
        for p in include:
            if remaining == 0:
                break
            if taken[p] < len(groups[p]):
                taken[p] += 1
                remaining -= 1
                progressed = True
        if not progressed:
            break
    tracked: list[str] = []
    for p in include:
        tracked.extend(groups[p][: taken[p]])

    lines = [f"{len(tracked)} tracked files (py/md) under {', '.join(include)}:"]
    for rel in tracked:
        path = root / rel
        try:
            count = sum(1 for _ in path.open("r", encoding="utf-8", errors="replace"))
        except OSError:
            count = 0
        lines.append(f"{rel}\t{count}")
    file_listing = "\n".join(lines)

    agents_section = _agents_md_where_things_live(root)
    if agents_section:
        return (
            '[AGENTS.md "Where things live"]\n'
            + agents_section
            + "\n\n[File listing]\n"
            + file_listing
        )
    return file_listing


# ---------------------------------------------------------------- frontier planner


class PlanningExecutorError(OrchestrationError):
    """The planning model call itself failed; carries the structured terminal."""

    def __init__(self, message: str, terminal: WorkerTerminal) -> None:
        super().__init__(message)
        self.terminal = terminal


def _persist_invalid_plan_output(
    output: str, run_dir: Path | None, *, attempt: int, phase: str
) -> str | None:
    """Retain bounded diagnostic evidence, redacting before byte truncation."""
    if run_dir is None:
        return None
    path = run_dir / f"planner-{attempt}-{phase}-invalid.txt"
    # Redact first, then bound. Model output can still hold secrets no pattern
    # knows, so the file is owner-only (0600) and never follows a symlink.
    data = redact_text(output).encode("utf-8")[: 64 * 1024]
    body = data.decode("utf-8", errors="ignore").encode("utf-8")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(
            path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
        )
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, body)
        finally:
            os.close(fd)
    except OSError:
        # Diagnostics must never hide the real validation error.
        return None
    return str(path)


class FrontierPlanner:
    """Runs one frontier planning pass (with one repair round) into a validated WorkGraph."""

    async def plan(
        self,
        goal: str,
        *,
        repo: Path,
        executor: WorkerExecutor,
        route_id: str,
        timeout_seconds: float = 600,
        constraints: str = "",
        spec: str = "",
        acceptance: str = "",
        events: Any | None = None,
        run_dir: Path | None = None,
        attempt: int = 1,
        max_attempts: int = 1,
    ) -> tuple[WorkGraph, WorkerTerminal]:
        # The prompt already carries the repo map and the JSON contract, so the
        # planning and repair calls need one answer, not an agent tool loop
        # (a tool-enabled planner explored the repo until the 600 s timeout).
        executor = AnswerOnlyExecutor(executor)
        repo_map_text = repo_map(repo)
        if events is not None:
            events.emit(
                "plan_context", repo_map_sha256=hashlib.sha256(repo_map_text.encode()).hexdigest()
            )
        prompt = build_planning_prompt(
            goal, repo_map_text, constraints, spec=spec, acceptance=acceptance
        )
        terminal = await bounded_executor_call(
            executor,
            prompt,
            route_id=route_id,
            cwd=repo,
            timeout_seconds=timeout_seconds,
            run_dir=run_dir,
            phase="planner",
            attempt_id=f"plan-{attempt}",
        )
        if not terminal.ok:
            raise PlanningExecutorError(
                "FrontierPlanner: planning executor failed: "
                f"{terminal.error or terminal.stop_reason or 'unknown error'}",
                terminal,
            )
        try:
            return parse_plan(terminal.output, goal), terminal
        except OrchestrationError as first_error:
            output_path = _persist_invalid_plan_output(
                terminal.output, run_dir, attempt=attempt, phase="initial"
            )
            repair_prompt = build_repair_prompt(prompt, first_error)
            if events is not None:
                events.emit(
                    "plan_repair_started",
                    route_id=route_id,
                    attempt=attempt + 1,
                    budget=max_attempts + 1,
                    reason=str(first_error)[:300],
                    planner_output_path=output_path,
                )
            repaired = await bounded_executor_call(
                executor,
                repair_prompt,
                route_id=route_id,
                cwd=repo,
                timeout_seconds=timeout_seconds,
                run_dir=run_dir,
                phase="plan_repair",
                attempt_id=f"plan-{attempt}-repair",
            )
            if events is not None:
                events.emit(
                    "plan_repair_terminal",
                    route_id=route_id,
                    attempt=attempt + 1,
                    budget=max_attempts + 1,
                    ok=repaired.ok,
                    error=(repaired.error or "")[:300],
                )
            if not repaired.ok:
                raise PlanningExecutorError(
                    "FrontierPlanner: repair executor failed: "
                    f"{repaired.error or repaired.stop_reason or 'unknown error'}",
                    repaired,
                ) from first_error
            try:
                graph = parse_plan(repaired.output, goal)
            except OrchestrationError as second_error:
                repair_path = _persist_invalid_plan_output(
                    repaired.output, run_dir, attempt=attempt, phase="repair"
                )
                raise PlanValidationError(
                    f"FrontierPlanner: plan invalid after one repair round: {second_error}"
                    + (f" (raw output: {repair_path})" if repair_path else ""),
                    second_error.conflicts if isinstance(second_error, PlanValidationError) else (),
                ) from second_error
            return graph, repaired


# ---------------------------------------------------------------- node hydration


@overload
def hydrate_node_prompt(
    node: WorkNode,
    *,
    repo: Path,
    goal: str,
    max_context_bytes: int = 60_000,
    max_prompt_bytes: int | None = None,
    context_plan: ContextPlan | None = None,
    mandatory_suffix: str = "",
    prepared_context: WorkerContext | None = None,
    structured: Literal[False] = False,
) -> str: ...


@overload
def hydrate_node_prompt(
    node: WorkNode,
    *,
    repo: Path,
    goal: str,
    max_context_bytes: int = 60_000,
    max_prompt_bytes: int | None = None,
    context_plan: ContextPlan | None = None,
    mandatory_suffix: str = "",
    prepared_context: WorkerContext | None = None,
    structured: Literal[True],
) -> WorkerPrompt: ...


def hydrate_node_prompt(
    node: WorkNode,
    *,
    repo: Path,
    goal: str,
    max_context_bytes: int = 60_000,
    max_prompt_bytes: int | None = None,
    context_plan: ContextPlan | None = None,
    mandatory_suffix: str = "",
    prepared_context: WorkerContext | None = None,
    structured: bool = False,
) -> str | WorkerPrompt:
    """Hydrate one node with an advisory native pack; never authorize a route.

    Candidate windows remain unknown unless the caller supplies context_plan.
    The byte allowance still shrinks on the runtime's context-overflow retry.
    """
    lines: list[str] = [
        f"GOAL: {goal.strip()}",
        "",
        f"NODE: {node.node_id}",
        f"OBJECTIVE: {node.objective}",
    ]
    if node.acceptance:
        lines.append("ACCEPTANCE:")
        lines.extend(f"  - {item}" for item in node.acceptance)
    lines.append(f"OWNED_FILES: {', '.join(node.owned_files) or '(none)'}")
    if node.verification_command:
        resolved, _ = resolve_verify_argv(node.verification_command)
        lines.append(f"VERIFICATION_COMMAND: {shlex.join(resolved)}")
    lines.append("")

    context_index = len(lines)

    lines.append("RULES:")
    lines.append(
        "  - Start from task using supplied findings; do not re-verify settled evidence "
        "unless a check fails, its cited source changes, or a named open question needs research. "
        "Settled means supplied observed snapshot, NOT authenticated truth or route authority. "
        "Independent acceptance checks still must run."
    )
    lines.append("  - Do not create summary/notes files; report in your final message.")
    if node.owned_files:
        lines.append("  - Only edit files listed in OWNED_FILES. Never touch any other file.")
    else:
        lines.append("  - You have NO owned files. Do NOT create, edit, or write any files.")
        lines.append("  - Put all findings, summaries, and notes in your final answer text.")
    lines.extend(
        [
            "  - Do not modify anything outside the worktree: no files under $HOME, "
            "no symlinks, no PATH or shell-profile edits, and no package installs.",
            "  - If a file outside OWNED_FILES is required, do not create or modify it. "
            "Finish with 'RESULT: BLOCKED <reason>' naming that file.",
        ]
    )
    if node.verification_command:
        lines.append("  - Run VERIFICATION_COMMAND yourself and ensure it passes before finishing.")
        lines.append(
            "  - If VERIFICATION_COMMAND cannot run as given, stop and finish with "
            "'RESULT: BLOCKED <reason>'. Do not change the host to make it run."
        )
    lines.append(
        "  - Finish your final message with exactly 'RESULT: DONE' on success, "
        "or 'RESULT: BLOCKED <reason>' if you cannot complete the objective."
    )
    mandatory_prompt = "\n".join(lines) + mandatory_suffix
    allowed_bytes = (
        min(max_context_bytes, max(0, max_prompt_bytes - len(mandatory_prompt.encode()) - 1))
        if max_prompt_bytes is not None
        else max_context_bytes
    )
    mandatory_tokens = estimate_tokens(mandatory_prompt) + 1
    if prepared_context is not None:
        if len(prepared_context.text.encode()) > allowed_bytes:
            raise ValueError("Prepared context exceeds remaining byte budget")
        if context_plan is not None and prepared_context.pack is not None:
            ceiling = context_plan.input_token_budget
            if context_plan.candidate_context_window is not None:
                ceiling = min(
                    ceiling,
                    context_plan.candidate_context_window
                    - context_plan.output_token_reserve
                    - context_plan.tool_token_reserve,
                )
            if prepared_context.pack.used_tokens > max(0, ceiling - mandatory_tokens):
                raise ValueError("Prepared context exceeds selected candidate token budget")
        context = prepared_context
    else:
        context = build_worker_context(
            node,
            repo=repo,
            max_context_bytes=allowed_bytes,
            context_plan=context_plan,
            mandatory_prompt_tokens=mandatory_tokens,
        )
    if context.pack is not None:
        context.pack.verify_for_consumption(context.pack_digest, consumer_role="planner")
    if context.text:
        lines.insert(context_index, context.text)
    prompt = "\n".join(lines) + mandatory_suffix
    if structured:
        return WorkerPrompt(
            prompt,
            context,
            estimate_tokens(mandatory_prompt) + 1,
            len(mandatory_prompt.encode()),
            builder_identity(hydrate_node_prompt),
        )
    return prompt
