"""Durable worker handoffs and the parent checkpoint, kept in the story ledger.

One ``handoff`` ledger entry holds every record one decision changed, so a child and its
parent can never be saved apart. Only the holder of the story lease can append, which makes
the coordinator's fence the authority for ownership, dispatch, acceptance and integration.
Workers never write here: a worker is an owner name and a generation number.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any

from verdict.orchestration.contracts import (
    NodeKind,
    ReviewResult,
    WorkGraph,
    WorkNode,
    canonical_digest,
)
from verdict.orchestration.deliver_publish import run_command
from verdict.orchestration.runtime import NodeRun
from verdict.security import redact_text
from verdict.story_lifecycle.budget import fold_budget
from verdict.story_lifecycle.checkpoint import CheckpointUnrestorableError, _decode, _snapshot
from verdict.story_lifecycle.lease import LockLostError, StoryFencedOutError, StoryLease
from verdict.story_lifecycle.ledger import StageEntry

KIND = "handoff"
SCHEMA = 1
#: The largest integer every JSON reader keeps exact. Ownership stops here instead of wrapping.
MAX_GENERATION = 2**53 - 1
_TEXT = 2000

_KEY = {"repository", "story_digest", "run_id", "node_id"}
_CHILD: dict[str, type] = {
    "schema": int,
    "key": dict,
    "revision": int,
    "issue": int,
    "parent_revision": int,
    "objective": str,
    "rationale": str,
    "location": str,
    "instructions": list,
    "verification_command": list,
    "target_sha": str,
    "owned_paths": list,
    "non_goals": list,
    "scope": str,
    "dependencies": list,
    "evidence": list,
    "phase": str,
    "owner": str,
    "generation": int,
    "authorization": dict,
    "operation_id": str,
    "attempts": list,
    "budget": dict,
    "decisions": list,
    "changed_paths": list,
    "checks": list,
    "risks": list,
    "result": dict,
    "review": str,
    "blockers": list,
    "next_action": str,
}
# Present only once a node has stopped for good; see ``HandoffBook.release``.
_OPTIONAL = {"terminal"}
_PARENT: dict[str, type] = {
    "schema": int,
    "key": dict,
    "revision": int,
    "issue": int,
    "objective": str,
    "target_sha": str,
    "scope": str,
    "phase": str,
    "children": dict,
    "reviews": list,
    "proof": list,
    "blockers": list,
    "next_action": str,
}
_PHASES = {"ready", "assigned", "dispatched", "accepted", "verified"}
_RECOVERY = {
    "stale_head": "check out the recorded target commit",
    "changed_scope": "restore the recorded plan; to change the plan, change the issue and start a new story",
    "missing_evidence": "restore the named evidence, then clear the block",
    "dependency_unresolved": "finish the named dependency first",
    "conflicting_ownership": "let the current owner finish, or restart the coordinator",
    "generation_exhausted": "start a new story",
    "budget_exhausted": "none: the story's limits are spent",
    "budget_missing": "resume the story so its attempt is charged",
    "outcome_ambiguous": "restore the run's records, or decide the outcome by hand",
    "review_rejected": "fix the findings, or clear the block to ask for a new review",
    "review_conflict": "clear the block to ask for a new review",
    "self_review": "review with a route that did not write the code",
    "review_unavailable": "clear the block to ask for a new review",
}


class HandoffBlockedError(RuntimeError):
    """The recorded state does not permit this step."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"handoff_blocked: {code}" + (f": {detail}" if detail else ""))


def _text(value: object) -> str:
    return redact_text(value)[:_TEXT]


def _check(record: Any, fields: Mapping[str, type], label: str) -> dict[str, Any]:
    """Refuse an incomplete or newer record. An empty list is present; a missing one is not."""
    if not isinstance(record, dict) or record.get("schema") != SCHEMA:
        raise HandoffBlockedError("unsupported_record", label)
    wrong = sorted(
        {name for name in fields if type(record.get(name)) is not fields[name]}
        | (record.keys() - fields.keys() - (_OPTIONAL if fields is _CHILD else set()))
    )
    if wrong:
        raise HandoffBlockedError("incomplete_record", f"{label}: {', '.join(wrong)}")
    if "terminal" in record and type(record["terminal"]) is not dict:
        raise HandoffBlockedError("incomplete_record", f"{label}: terminal")
    if record["revision"] < 1 or record.get("generation", 0) < 0:
        raise HandoffBlockedError("incomplete_record", label)
    if not _KEY - {"node_id"} <= record["key"].keys() <= _KEY:
        raise HandoffBlockedError("incomplete_record", f"{label}: key")
    return record


def fold_handoffs(
    entries: Sequence[StageEntry],
) -> tuple[dict[str, dict[str, Any]], dict[str, Any] | None]:
    """Return the current child records by node and the parent, or refuse the whole history."""
    children: dict[str, dict[str, Any]] = {}
    parent: dict[str, Any] | None = None
    for entry in entries:
        if entry.kind != KIND:
            continue
        changed, top = entry.fields.get("children"), entry.fields.get("parent")
        if not isinstance(changed, dict):
            raise HandoffBlockedError("incomplete_record", "children")
        for node_id, raw in changed.items():
            record = _check(raw, _CHILD, node_id)
            before = children.get(node_id)
            if record["phase"] not in _PHASES or record["key"].get("node_id") != node_id:
                raise HandoffBlockedError("incomplete_record", node_id)
            if record["revision"] != (before["revision"] if before else 0) + 1:
                raise HandoffBlockedError("revision_conflict", node_id)
            step = record["generation"] - (before["generation"] if before else 0)
            moved = record["owner"] != (before["owner"] if before else "")
            if step not in (0, 1) or (moved and step != 1):
                raise HandoffBlockedError("conflicting_ownership", node_id)
            children[node_id] = record
        if top is not None:
            record = _check(top, _PARENT, "parent")
            if record["revision"] != (parent["revision"] if parent else 0) + 1:
                raise HandoffBlockedError("revision_conflict", "parent")
            parent = record
    return deepcopy(children), deepcopy(parent)


def _next_action(record: Mapping[str, Any]) -> str:
    if record["blockers"]:
        blocker = record["blockers"][-1]
        return f"blocked by {blocker['code']}: {blocker['recovery']}"
    return {
        "ready": "assign a worker",
        "assigned": "authorize the dispatch",
        "dispatched": "wait for the worker, or reconcile its outcome after a restart",
        "accepted": "review the integrated result",
        "verified": "none",
    }[record["phase"]]


def _blocker(code: str, detail: str) -> dict[str, str]:
    recovery = _RECOVERY.get(code, "read the reason, fix it, then clear the block")
    return {"code": code, "detail": _text(detail), "recovery": recovery}


class HandoffBook:
    """The coordinator's view of every handoff in one story run.

    ``run_golden_path`` drives it. Each method folds the ledger again, so a decision is
    always made on, and saved against, the state it was checked with.
    """

    def __init__(
        self,
        lease: StoryLease,
        *,
        repository: str,
        issue: int,
        story_digest: str,
        design_digest: str,
        target_sha: str,
        root: Path,
        run_dir: Path,
        clock: Callable[[], float] = time.time,
        runner: Callable[..., Any] = run_command,
    ) -> None:
        self.lease = lease
        self.repository = repository
        self.issue = issue
        self.story_digest = story_digest
        self.design_digest = design_digest
        self.target_sha = target_sha
        self.root = root
        self.run_dir = run_dir
        self.clock = clock
        self.runner = runner
        self.graph: WorkGraph | None = None
        #: The generation this coordinator last saw for each node it assigned.
        self._held: dict[str, tuple[str, int]] = {}

    # ------------------------------------------------------------- storage

    def _state(self) -> tuple[list[StageEntry], dict[str, dict[str, Any]], dict[str, Any] | None]:
        entries = self.lease.ledger.fold()
        return entries, *fold_handoffs(entries)

    def _save(
        self, children: Mapping[str, dict[str, Any]], parent: dict[str, Any] | None = None
    ) -> None:
        """Append every changed record at once. The lease refuses a superseded coordinator."""
        _entries, current, top = self._state()
        for node_id, record in children.items():
            before = current.get(node_id)
            if record["revision"] != (before["revision"] if before else 0):
                raise HandoffBlockedError("revision_conflict", node_id)
            record["revision"] += 1
            record["next_action"] = _next_action(record)
        if parent is not None:
            if parent["revision"] != (top["revision"] if top else 0):
                raise HandoffBlockedError("revision_conflict", "parent")
            parent["revision"] += 1
        self.lease.append(KIND, {"children": dict(children), "parent": parent})

    def _own(self, record: dict[str, Any], owner: str) -> None:
        if record["generation"] >= MAX_GENERATION:
            raise HandoffBlockedError("generation_exhausted", record["key"]["node_id"])
        record["generation"] += 1
        record["owner"] = owner
        record["authorization"] = {}

    def _git(self, *args: str) -> str | None:
        done = self.runner(["git", *args], self.root)
        return done.stdout.strip() if done.returncode == 0 else None

    # ---------------------------------------------------------- validation

    def _graph_digest(self, entries: Sequence[StageEntry]) -> str:
        """The plan on disk, only while the ledger still names it for this design."""
        plan = next(
            (e for e in reversed(entries) if e.kind in ("plan_recorded", "plan_replaced")), None
        )
        # A replacement plan names no design: replan already tied it to the approved one.
        if plan is None or (
            plan.kind == "plan_recorded" and plan.fields.get("design_digest") != self.design_digest
        ):
            raise HandoffBlockedError("missing_evidence", "recorded plan for the approved design")
        try:
            data = json.loads((self.run_dir / "graph.json").read_text(encoding="utf-8"))
            digest = WorkGraph.from_dict(data, allow_merge_only_owned_files=True).digest()
        except FileNotFoundError as exc:
            raise HandoffBlockedError("missing_evidence", "graph.json") from exc
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise HandoffBlockedError("missing_evidence", "readable graph.json") from exc
        if digest != plan.fields.get("graph_digest"):
            raise HandoffBlockedError("changed_scope", "graph.json is not the recorded plan")
        return digest

    def _scope(self, node: WorkNode, graph_digest: str) -> str:
        return canonical_digest(
            {
                "story": self.story_digest,
                "design": self.design_digest,
                "graph": graph_digest,
                "node": node.to_dict(),
            }
        )

    def _result_digest(self, node_id: str, commit: str) -> str:
        """Digest the node's saved result, if it exists and names this commit."""
        path = self.run_dir / "results" / f"{node_id}.json"
        try:
            raw = path.read_bytes()
            named = json.loads(raw).get("git_head")
        except (OSError, ValueError, AttributeError) as exc:
            raise HandoffBlockedError("missing_evidence", f"result of {node_id}") from exc
        if named != commit or self._git("cat-file", "-e", f"{commit}^{{commit}}") is None:
            raise HandoffBlockedError("missing_evidence", f"commit of {node_id}")
        return "sha256:" + hashlib.sha256(raw).hexdigest()

    def _validate(
        self,
        node: WorkNode,
        record: Mapping[str, Any],
        entries: Sequence[StageEntry],
        children: Mapping[str, Mapping[str, Any]],
        commits: Mapping[str, str],
    ) -> None:
        """Check everything an assignment or a dispatch depends on against its real source."""
        self._check_budget(entries)
        head = self._git("rev-parse", "HEAD")
        if head != self.target_sha or record["target_sha"] != self.target_sha:
            raise HandoffBlockedError(
                "stale_head", f"at {head or 'an unreadable commit'}, expected {self.target_sha}"
            )
        if record["scope"] != self._scope(node, self._graph_digest(entries)):
            raise HandoffBlockedError("changed_scope", node.node_id)
        if [d["node_id"] for d in record["dependencies"]] != list(node.depends_on):
            raise HandoffBlockedError("changed_scope", f"dependencies of {node.node_id}")
        for wanted in record["dependencies"]:
            name = wanted["node_id"]
            child = children.get(name)
            if (
                child is None
                or child["phase"] not in ("accepted", "verified")
                or child["scope"] != wanted["scope"]
                or child["result"].get("commit") != commits.get(name)
            ):
                raise HandoffBlockedError("dependency_unresolved", name)
            if self._result_digest(name, commits[name]) != child["result"]["evidence"]:
                raise HandoffBlockedError("dependency_unresolved", f"proof of {name} changed")

    def _check_budget(self, entries: Sequence[StageEntry]) -> dict[str, Any]:
        """The ledger decides what is left. A handoff only reports it."""
        budget = fold_budget(list(entries))
        if not 0 <= self.clock() < budget.deadline:
            raise HandoffBlockedError("budget_exhausted", "wall deadline")
        debit = next((e for e in reversed(entries) if e.kind == "debit"), None)
        paid = (
            debit is not None
            and debit.fields["budget"] == "execute"
            and any(e.seq == debit.seq for e in budget.unmatched)
        )
        if not paid:
            raise HandoffBlockedError("budget_missing", "no charged execution attempt")
        return self._budget(entries)

    def _budget(self, entries: Sequence[StageEntry]) -> dict[str, Any]:
        budget = fold_budget(list(entries))
        limits = next(e for e in entries if e.kind == "story_bound").fields["ceilings"]
        return {
            "limits": dict(limits),
            "spent": budget.spent,
            "remaining": budget.remaining,
            "deadline": budget.deadline,
        }

    # -------------------------------------------------------------- opening

    def _key(self, node_id: str | None = None) -> dict[str, str]:
        key = {
            "repository": self.repository,
            "story_digest": self.story_digest,
            "run_id": self.run_dir.name,
        }
        return key if node_id is None else {**key, "node_id": node_id}

    def _new_child(
        self, node: WorkNode, graph: WorkGraph, digest: str, before: Mapping[str, Any] | None
    ) -> dict[str, Any]:
        scopes = {n.node_id: self._scope(n, digest) for n in graph.nodes}
        merge = node.kind is NodeKind.INTEGRATE
        return {
            "schema": SCHEMA,
            "key": self._key(node.node_id),
            "revision": before["revision"] if before else 0,
            "issue": self.issue,
            "parent_revision": 0,
            "objective": _text(node.objective),
            "rationale": _text(graph.goal),
            "location": "a new git worktree of the target commit plus its dependencies' commits",
            "instructions": [_text(item) for item in node.acceptance],
            "verification_command": [_text(item) for item in node.verification_command],
            "target_sha": self.target_sha,
            "owned_paths": list(node.owned_files),
            "non_goals": ["changing files outside owned_paths", "publishing or merging"],
            "scope": scopes[node.node_id],
            "dependencies": [{"node_id": d, "scope": scopes[d]} for d in node.depends_on],
            "evidence": [
                {"kind": "design", "digest": self.design_digest},
                {"kind": "plan", "digest": digest},
            ],
            "phase": "ready",
            "owner": "",
            "generation": before["generation"] if before else 0,
            "authorization": {},
            # One logical action for this scope, whoever performs it and however often.
            "operation_id": canonical_digest([self._key(node.node_id), scopes[node.node_id]]),
            "attempts": [],
            "budget": {},
            "decisions": ["merged by the coordinator, without a worker"] if merge else [],
            "changed_paths": [],
            "checks": [],
            "risks": [f"declared risk: {node.risk}"],
            "result": {},
            "review": "",
            "blockers": [],
            "next_action": "",
        }

    def open(self, graph: WorkGraph, resumed: Mapping[str, tuple[str, str]]) -> str:
        """Load or create the records and settle what an earlier coordinator left open.

        ``resumed`` maps a node to the commit and route the run's events say were validated.
        Returns the reason the run must not start, or an empty string.
        """
        self.graph = graph
        entries: list[StageEntry] | None = None
        children: dict[str, dict[str, Any]] | None = None
        parent: dict[str, Any] | None = None
        try:
            entries, children, parent = self._state()
            if parent is None:
                parent = {
                    "schema": SCHEMA,
                    "key": self._key(),
                    "revision": 0,
                    "issue": self.issue,
                    "objective": _text(graph.goal),
                    "target_sha": self.target_sha,
                    "scope": "",
                    "phase": "running",
                    "children": {},
                    "reviews": [],
                    "proof": [],
                    "blockers": [],
                    "next_action": "",
                }
            digest = self._graph_digest(entries)
            budget = self._budget(entries)
            changed: dict[str, dict[str, Any]] = {}
            problems: list[dict[str, str]] = []
            for node in graph.nodes:
                name = node.node_id
                record = children.get(name)
                if record is not None and record["key"] != self._key(name):
                    raise HandoffBlockedError("changed_scope", f"{name} belongs to another run")
                if record is None or record["scope"] != self._scope(node, digest):
                    if record is not None and (record["attempts"] or record["result"]):
                        raise HandoffBlockedError("changed_scope", f"{name} already started")
                    record = self._new_child(node, graph, digest, record)
                record["blockers"], record["budget"] = [], budget
                try:
                    self._reconcile(record, resumed.get(name))
                except HandoffBlockedError as exc:
                    record["blockers"] = [_blocker(exc.code, exc.detail)]
                    problems.append(record["blockers"][0])
                changed[name] = record
            if set(children) - set(changed):
                unknown = sorted(set(children) - set(changed))
                if any(children[n]["attempts"] or children[n]["result"] for n in unknown):
                    raise HandoffBlockedError("changed_scope", f"{unknown[0]} left the plan")
            parent.update(scope=digest, target_sha=self.target_sha, blockers=problems)
            self._save(changed, self._project(parent, changed))
        except HandoffBlockedError as exc:
            # Only persist against a successfully folded state; never repair malformed records.
            if entries is not None and children is not None and exc.code != "revision_conflict":
                assert parent is not None
                parent["blockers"] = [_blocker(exc.code, exc.detail)]
                parent["phase"] = "blocked"
                parent["next_action"] = (
                    f"blocked by {exc.code}: {_RECOVERY.get(exc.code, 'read the reason, fix it, then clear the block')}"
                )
                self._save({}, parent)
            return str(exc)
        return f"handoff_blocked: {problems[0]['code']}" if problems else ""

    def _reconcile(self, record: dict[str, Any], validated: tuple[str, str] | None) -> None:
        """Decide what the last known attempt did, from evidence and never from silence."""
        name = record["key"]["node_id"]
        started = [a for a in record["attempts"] if a["status"] == "started"]
        if record["phase"] in ("accepted", "verified"):
            if validated is None or validated[0] != record["result"].get("commit"):
                raise HandoffBlockedError("outcome_ambiguous", f"{name}: run events disagree")
            if self._result_digest(name, validated[0]) != record["result"]["evidence"]:
                raise HandoffBlockedError("missing_evidence", f"result of {name} changed")
            return
        if validated is not None:
            # The effect finished before it was acknowledged: adopt it, do not repeat it.
            self._accept(record, validated[0], validated[1], base=f"{validated[0]}^")
            return
        if started:
            # A takeover stops the worker, but cannot undo an effect it already performed.
            raise HandoffBlockedError("outcome_ambiguous", f"{name}: dispatch not reconciled")
        if record["owner"]:
            self._own(record, "")
        record["phase"] = "ready"

    def restore(self, nodes: Mapping[str, NodeRun]) -> str:
        """Give each node back what its earlier attempts showed.

        A checkpoint is written only when a run ends, so after a crash the failures, the
        excluded routes and the escalation level come from here. Returns the reason the
        story may not continue.
        """
        entries, children, parent = self._state()
        saved = max((e.seq for e in entries if e.kind == "checkpoint"), default=0)
        cleared = max(
            (
                e.seq
                for e in entries
                if e.kind == "transition" and e.fields.get("event") == "clear_block"
            ),
            default=0,
        )
        stopped: dict[str, dict[str, Any]] = {}
        for name in nodes:
            record = children[name]
            terminal = record.get("terminal")
            if terminal is not None and cleared < min(
                e.seq
                for e in entries
                if e.kind == KIND and e.fields["children"].get(name, {}).get("terminal") == terminal
            ):
                reason = f"non-recoverable: {terminal.get('category')}"
                record["blockers"] = [_blocker("node_blocked", reason)]
                stopped[name] = record
        if stopped:
            # Report every stopped node: one ``clear_block`` releases them all.
            assert parent is not None
            parent["blockers"] = [
                {**blocker, "detail": f"{name}: {blocker['detail']}"}
                for name, child in stopped.items()
                for blocker in child["blockers"]
            ]
            self._save(stopped, self._project(parent, children))
            return f"handoff_blocked: node_blocked: {', '.join(stopped)}"
        for name, run in nodes.items():
            attempts = children[name]["attempts"]
            if not attempts or children[name]["phase"] != "ready":
                continue
            run.route_id = attempts[-1]["route_id"]
            settled = max(
                e.seq
                for e in entries
                if e.kind == KIND
                and any(
                    a["fence"] == e.fence
                    for a in e.fields["children"].get(name, {}).get("attempts", [])
                )
            )
            progress = attempts[-1].get("progress")
            if settled < saved or progress is None:  # None: saved before progress was kept
                continue
            try:
                fields = _decode(progress)
            except (CheckpointUnrestorableError, KeyError, TypeError, ValueError):
                exc = HandoffBlockedError("incomplete_record", f"{name}: progress")
                record = children[name]
                record["blockers"] = [_blocker(exc.code, exc.detail)]
                assert parent is not None
                parent["blockers"] = record["blockers"]
                self._save({name: record}, self._project(parent, children))
                return str(exc)
            fields["attempt"] = max(run.attempt, fields["attempt"])
            for field_name, value in fields.items():
                setattr(run, field_name, value)
        return ""

    # -------------------------------------------------------------- workers

    def assign(self, run: NodeRun, commits: Mapping[str, str]) -> str:
        """Give one node to one worker. Returns the reason it may not have it."""
        node, owner = run.node, self._owner(run)
        entries, children, _parent = self._state()
        record = children[node.node_id]
        try:
            if record["owner"]:
                raise HandoffBlockedError("conflicting_ownership", record["owner"])
            if record["phase"] != "ready":
                raise HandoffBlockedError("conflicting_ownership", f"already {record['phase']}")
            self._validate(node, record, entries, children, commits)
            self._own(record, owner)
        except HandoffBlockedError as exc:
            return self._refuse(record, exc)
        last = record["attempts"][-1] if record["attempts"] else None
        if last is not None and last["route_id"] != run.route_id:
            kind = "changed route" if run.escalation_tier_ceiling is None else "escalated"
            record["decisions"].append(
                f"attempt {run.attempt}: {kind} from {last['route_id']} (tier {last.get('tier')}) "
                f"to {run.route_id} (tier {run.last_selected_tier}) after {last['status']}"
            )
        record.update(phase="assigned", blockers=[], budget=self._budget(entries))
        self._save({node.node_id: record})
        self._held[node.node_id] = (owner, record["generation"])
        return ""

    def authorize(self, run: NodeRun, commits: Mapping[str, str]) -> str:
        """Check everything again and save the intent, immediately before the send."""
        node = run.node
        entries, children, _parent = self._state()
        record = children[node.node_id]
        try:
            if record["phase"] != "assigned":
                raise HandoffBlockedError(
                    "conflicting_ownership", f"not assigned: {record['phase']}"
                )
            if (record["owner"], record["generation"]) != self._held.get(node.node_id):
                raise HandoffBlockedError("conflicting_ownership", record["owner"] or "no owner")
            if record["owner"] != self._owner(run) or any(
                a["status"] == "started" for a in record["attempts"]
            ):
                raise HandoffBlockedError(
                    "conflicting_ownership", "assignment or prior attempt mismatch"
                )
            self._validate(node, record, entries, children, commits)
        except HandoffBlockedError as exc:
            return self._refuse(record, exc)
        record["authorization"] = {
            "operation_id": record["operation_id"],
            "generation": record["generation"],
            "context": canonical_digest([record["scope"], record["dependencies"], self.target_sha]),
        }
        for earlier in record["attempts"]:
            earlier.pop("progress", None)  # only the latest state is ever restored
        record["attempts"].append(
            {
                "attempt": run.attempt,
                "route_id": run.route_id,
                "generation": record["generation"],
                "fence": self.lease.fence,
                "status": "started",
                "tier": run.last_selected_tier,
                "finding": "",
                "progress": self._progress(run),
            }
        )
        record["phase"] = "dispatched"
        self._save({node.node_id: record})
        return ""

    def check_dispatch(self, run: NodeRun, commits: Mapping[str, str]) -> str:
        """Revalidate the authorized dispatch immediately before the external send."""
        self.lease.perform_effect(lambda: None)
        node = run.node
        entries, children, _parent = self._state()
        record = children[node.node_id]
        try:
            if (record["owner"], record["generation"]) != self._held.get(node.node_id):
                raise HandoffBlockedError("conflicting_ownership", record["owner"] or "no owner")
            if record["owner"] != self._owner(run) or record["phase"] != "dispatched":
                raise HandoffBlockedError(
                    "conflicting_ownership", "dispatch owner or phase changed"
                )
            authorization = record["authorization"]
            expected_context = canonical_digest(
                [record["scope"], record["dependencies"], self.target_sha]
            )
            sent = {
                "attempt": run.attempt,
                "route_id": run.route_id,
                "generation": record["generation"],
                "fence": self.lease.fence,
                "status": "started",
            }
            if (
                authorization
                != {
                    "operation_id": record["operation_id"],
                    "generation": record["generation"],
                    "context": expected_context,
                }
                or not record["attempts"]
                or {k: record["attempts"][-1].get(k) for k in sent} != sent
            ):
                raise HandoffBlockedError(
                    "conflicting_ownership", "dispatch authorization mismatch"
                )
            self._validate(node, record, entries, children, commits)
        except HandoffBlockedError as exc:
            return self._refuse(record, exc)
        return ""

    def _progress(self, run: NodeRun) -> dict[str, Any]:
        progress = _snapshot(run)
        for failure in progress["failures"]:
            failure["evidence"] = _text(failure["evidence"])
        return progress

    def release(self, run: NodeRun, reason: str) -> None:
        """Take the node back after a failed attempt. Its attempts stay on record."""
        node_id = run.node.node_id
        _entries, children, _parent = self._state()
        record = children[node_id]
        if not record["owner"] or record["phase"] in ("accepted", "verified"):
            return
        for attempt in record["attempts"]:
            if attempt["status"] == "started":
                attempt["status"] = f"failed: {_text(reason)[:80]}"
                attempt["finding"] = _text(run.failures[-1].evidence) if run.failures else ""
                attempt["progress"] = self._progress(run)
        if run.failures and run.failures[-1].action == "BLOCK":
            # Saved with the release, so a crash before ``blocked`` cannot lose the stop.
            record["terminal"] = {
                "category": run.failures[-1].category,
                "attempt": run.attempt,
                "fence": self.lease.fence,
            }
        self._own(record, "")
        record["phase"] = "ready"
        self._held.pop(node_id, None)
        self._save({node_id: record})

    def blocked(self, run: NodeRun, reason: str) -> None:
        """Record why a node stopped, for whoever continues it."""
        node_id = run.node.node_id
        try:
            self.release(run, reason)
            _entries, children, parent = self._state()
            record = children[node_id]
            if record["phase"] in ("accepted", "verified"):
                return
            # A refusal was saved with its own code; keep it and show it on the parent.
            record["blockers"] = record["blockers"] or [_blocker("node_blocked", reason)]
            children[node_id] = record
            assert parent is not None
            parent["blockers"] = [
                {**blocker, "detail": f"{name}: {blocker['detail']}"}
                for name, child in children.items()
                for blocker in child["blockers"]
            ]
            self._save({node_id: record}, self._project(parent, children))
        except (StoryFencedOutError, LockLostError):
            return  # A newer coordinator owns the story and has already settled this node.

    def guard(self, node_id: str) -> None:
        """Refuse to accept a result this coordinator or this worker no longer owns."""
        self.lease.perform_effect(lambda: None)
        _entries, children, _parent = self._state()
        record = children[node_id]
        if (record["owner"], record["generation"]) != self._held.get(node_id):
            raise HandoffBlockedError("conflicting_ownership", node_id)

    def accept(self, run: NodeRun) -> None:
        """Save the validated result against the operation that produced it."""
        _entries, children, parent = self._state()
        record = children[run.node.node_id]
        self._accept(record, run.commit, run.route_id, base=run.worktree_base)
        self._held.pop(run.node.node_id, None)
        children[run.node.node_id] = record
        assert parent is not None
        self._save({run.node.node_id: record}, self._project(parent, children))

    def _accept(self, record: dict[str, Any], commit: str, route_id: str, *, base: str) -> None:
        name = record["key"]["node_id"]
        evidence = self._result_digest(name, commit)
        paths = self._git("diff", "--name-only", base, commit) or ""
        for attempt in record["attempts"]:
            if attempt["status"] == "started":
                attempt["status"] = "accepted"
        if record["owner"]:
            self._own(record, "")
        record.update(
            phase="accepted",
            blockers=[],
            changed_paths=paths.splitlines()[:200],
            checks=[{"command": record["verification_command"], "result": "passed"}],
            result={"commit": commit, "evidence": evidence, "producer": route_id},
        )

    def brief(self, node_id: str) -> str:
        """What a replacement worker should know about attempts from an earlier coordinator."""
        _entries, children, _parent = self._state()
        earlier = [a for a in children[node_id]["attempts"] if a["fence"] != self.lease.fence]
        if not earlier:
            return ""
        lines = [
            f"- attempt {a['attempt']} on {a['route_id']}: {a['status']}"
            + (f"\n  {a['finding'][-600:]}" if a.get("finding") else "")
            for a in earlier
        ]
        return (
            "\n\nEARLIER_ATTEMPTS (from a previous run that stopped):\n"
            + "\n".join(lines[-3:])
            + "\n"
        )

    def _owner(self, run: NodeRun) -> str:
        return f"{self.run_dir.name}:{run.node.node_id}:a{run.attempt}"

    def _refuse(self, record: dict[str, Any], exc: HandoffBlockedError) -> str:
        """Save the blocker on an otherwise unchanged record."""
        record["blockers"] = [_blocker(exc.code, exc.detail)]
        self._save({record["key"]["node_id"]: record})
        return str(exc)

    # --------------------------------------------------- review and parent

    def _project(
        self, parent: dict[str, Any], children: Mapping[str, Mapping[str, Any]]
    ) -> dict[str, Any]:
        """Copy each child's outcome into the parent. The child id keeps it to one entry."""
        assert self.graph is not None
        parent["children"] = {
            node.node_id: {
                "phase": children[node.node_id]["phase"],
                "scope": children[node.node_id]["scope"],
                "result": children[node.node_id]["result"],
                "review": children[node.node_id]["review"],
            }
            for node in self.graph.nodes
            if node.node_id in children
        }
        phases = {child["phase"] for child in parent["children"].values()}
        parent["phase"] = (
            "blocked"
            if parent["blockers"]
            else "verified"
            if phases == {"verified"}
            else "accepted"
            if phases <= {"accepted", "verified"}
            else "running"
        )
        parent["next_action"] = {
            "blocked": "read the blockers, fix them, then clear the block",
            "running": "run the nodes that are ready",
            "accepted": "review the integrated result",
            "verified": "publish the integrated result",
        }[parent["phase"]]
        return parent

    def _context(self, children: Mapping[str, Mapping[str, Any]]) -> str:
        """What a review covers: every child's scope, commit and saved evidence."""
        return canonical_digest(
            {name: [c["scope"], c["result"]] for name, c in sorted(children.items())}
        )

    def producers(self) -> frozenset[str]:
        """Every route that ever worked on the story, in this run or an earlier one."""
        _entries, children, _parent = self._state()
        return frozenset(
            str(route)
            for child in children.values()
            for route in (
                child["result"].get("producer"),
                *(attempt["route_id"] for attempt in child["attempts"]),
            )
            if route
        )

    def reviewed(self, commit: str, review: ReviewResult) -> str:
        """Record one independent verdict on the integrated result. Returns why it fails."""
        self.lease.perform_effect(lambda: None)
        entries, children, parent = self._state()
        assert parent is not None and self.graph is not None
        children = {n.node_id: children[n.node_id] for n in self.graph.nodes}
        verdict = "approve" if review.passed else "reject" if review.status == "FAIL" else "error"
        submission = {
            "reviewer": review.reviewer,
            "route_id": review.route_id,
            "verdict": verdict,
            "result": commit,
            "context": self._context(children),
        }
        cleared = sum(
            e.kind == "transition" and e.fields.get("event") == "clear_block" for e in entries
        )
        # The id names the question asked, so a second answer to it is a conflict. The merge
        # commit is not part of it: merging the same results again gives another commit.
        context = submission["context"]
        review_id = canonical_digest([self._key(), submission, cleared])
        known = [r for r in parent["reviews"] if r["id"] == review_id]
        same = any({k: r[k] for k in submission} == submission for r in known)
        problem = ""
        if (
            not review.route_id
            or not review.route_id.strip()
            or review.route_id in self.producers()
        ):
            problem = "self_review"
        elif verdict != "approve":
            problem = "review_rejected" if verdict == "reject" else "review_unavailable"
        elif any(
            r["route_id"] == review.route_id
            and r["context"] == context
            and r["cleared"] == cleared
            and r["verdict"] == "reject"
            for r in parent["reviews"]
        ):
            problem = "review_conflict"
        elif any(
            r["verdict"] == "reject" and r["context"] == context and r["cleared"] == cleared
            for r in parent["reviews"]
        ):
            problem = "review_rejected"
        if not same:
            parent["reviews"].append({"id": review_id, "cleared": cleared, **submission})
        elif not problem and all(c["phase"] == "verified" for c in children.values()):
            return ""  # the same submission again: its first record stands
        try:
            if problem:
                raise HandoffBlockedError(problem, review.route_id or "unnamed reviewer")
            self._check_children(children, entries)
        except HandoffBlockedError as exc:
            for child in children.values():
                if child["phase"] == "verified":
                    child.update(phase="accepted", review="")
            parent["blockers"] = [_blocker(exc.code, exc.detail)]
            self._save(children, self._project(parent, children))
            return str(exc)
        for child in children.values():
            child.update(phase="verified", review=review_id)
        parent["blockers"] = []
        self._save(children, self._project(parent, children))
        return ""

    def _check_children(
        self, children: Mapping[str, Mapping[str, Any]], entries: Sequence[StageEntry]
    ) -> None:
        """Nothing the review covered may have changed since it was read."""
        assert self.graph is not None
        digest = self._graph_digest(entries)
        for node in self.graph.nodes:
            child = children[node.node_id]
            if child["phase"] not in ("accepted", "verified"):
                raise HandoffBlockedError("dependency_unresolved", node.node_id)
            if child["scope"] != self._scope(node, digest):
                raise HandoffBlockedError("changed_scope", node.node_id)
            result = child["result"]
            if self._result_digest(node.node_id, result["commit"]) != result["evidence"]:
                raise HandoffBlockedError("missing_evidence", f"{node.node_id} changed")

    def finish(self, graph: WorkGraph, proof: Mapping[str, str]) -> str:
        """Link the sealed receipt to the verified parent, once."""
        self.graph = graph
        entries, children, parent = self._state()
        if parent is None:
            return ""  # the run finished before handoffs existed; its receipt stands alone
        try:
            children = {
                n.node_id: children[n.node_id] for n in graph.nodes if n.node_id in children
            }
            if len(children) != len(graph.nodes) or parent["phase"] != "verified":
                raise HandoffBlockedError("review_unavailable", "result has no recorded approval")
            self._check_children(children, entries)
        except HandoffBlockedError as exc:
            return str(exc)
        links = [{"kind": kind, "digest": digest} for kind, digest in sorted(proof.items())]
        if parent["proof"] != links:
            parent["proof"] = links
            self._save({}, parent)
        return ""
