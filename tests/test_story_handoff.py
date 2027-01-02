"""Durable worker handoffs (#1724): offline, with real git, ledgers and process kills."""

import asyncio
import fcntl
import json
import os
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest
from test_orch_runtime import Classifier, Selector
from test_story_execute_stage import APPROVAL, FakeIntake, _init_repo, _plan_deps

from verdict.orchestration.contracts import (
    NodeKind,
    ReviewFinding,
    ReviewResult,
    WorkerTerminal,
    WorkGraph,
    WorkNode,
)
from verdict.orchestration.forwarding import write_validated_results
from verdict.orchestration.receipt import verify_run_receipt
from verdict.orchestration.run import run_golden_path
from verdict.orchestration.runtime import NodeRun, RuntimePolicy
from verdict.repository_identity import resolve_repository
from verdict.story_lifecycle import handoff
from verdict.story_lifecycle.budget import DEFAULT_BUDGET_CEILINGS, restore_budget
from verdict.story_lifecycle.controller import Ports, StageResult, advance, clear_block
from verdict.story_lifecycle.handoff import HandoffBlockedError, HandoffBook, fold_handoffs
from verdict.story_lifecycle.lease import StoryFencedOutError, StoryLease
from verdict.story_lifecycle.ledger import StageEntry, StageLedger
from verdict.story_lifecycle.machine import StoryEvent, StoryState
from verdict.story_run import build_ports, make_execute_port, make_plan_port
from verdict.story_watch import _row_text

ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.org"}
ENV |= {"GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.org"}


def _node(name: str, deps: tuple[str, ...] = ()) -> WorkNode:
    return WorkNode(
        name,
        f"write {name}",
        depends_on=deps,
        owned_files=(f"{name}.txt",),
        verification_command=("test", "-f", f"{name}.txt"),
    )


GRAPH = WorkGraph("two small files", (_node("one"), _node("two", ("one",))))


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


# ------------------------------------------------------------------ records


@dataclass
class Bench:
    """One book over a real repository, story ledger and run directory."""

    repo: Path
    runs: Path
    ledger: StageLedger
    lease: StoryLease
    base: str
    clock: list[float] = field(default_factory=lambda: [1000.0])

    @property
    def run_dir(self) -> Path:
        return self.runs / "story-1"

    def book(self, lease: StoryLease | None = None, **changes: Any) -> HandoffBook:
        values: dict[str, Any] = {
            "repository": "acme/widgets",
            "issue": 42,
            "story_digest": "b" * 64,
            "design_digest": "e" * 64,
            "target_sha": self.base,
            "root": self.repo,
            "run_dir": self.run_dir,
            "clock": lambda: self.clock[0],
        }
        return HandoffBook(lease or self.lease, **(values | changes))

    def debit(self, lease: StoryLease, ordinal: int = 1) -> None:
        nothing = dict.fromkeys(("effect_id", "node_id", "route", "pool", "control_id"))
        lease.append(
            "debit",
            {
                "budget": "execute",
                "amount": 1,
                "ordinal": ordinal,
                "dispatch_id": f"story-1:execute:{ordinal}",
                **nothing,
            },
        )

    def takeover(self) -> StoryLease:
        """A new coordinator: the old lock is dropped without a release, as in a crash."""
        fcntl.flock(self.lease._lock_file, fcntl.LOCK_UN)
        self.lease = StoryLease.acquire(self.ledger, ttl_seconds=60, run_dir=self.run_dir)
        self.debit(self.lease, 1 + sum(e.kind == "debit" for e in self.ledger.fold()))
        return self.lease

    def commit(self, name: str) -> str:
        """Do the worker's job: a commit on its own branch plus its saved result."""
        tree = self.run_dir / f"tree-{name}-{len(list(self.run_dir.glob('tree-*')))}"
        _git(self.repo, "worktree", "add", "-q", "--detach", str(tree), self.base)
        (tree / f"{name}.txt").write_text(name)
        _git(tree, "add", "-A")
        _git(tree, "commit", "-qm", name)
        sha = _git(tree, "rev-parse", "HEAD")
        write_validated_results(
            self.run_dir,
            next(n for n in GRAPH.nodes if n.node_id == name),
            output="done",
            git_head=sha,
            repo=self.repo,
            base=self.base,
        )
        return sha

    def child(self, name: str) -> dict[str, Any]:
        return fold_handoffs(self.ledger.fold())[0][name]

    def parent(self) -> dict[str, Any]:
        parent = fold_handoffs(self.ledger.fold())[1]
        assert parent is not None
        return parent


@pytest.fixture
def bench(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Bench]:
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    base = _init_repo(tmp_path / "repo")
    ledger = StageLedger(tmp_path / "lifecycle", "story-1")
    lease = StoryLease.acquire(ledger, ttl_seconds=60)
    made = Bench(tmp_path / "repo", tmp_path / "runs", ledger, lease, base)
    made.run_dir.mkdir(parents=True)
    (made.run_dir / "graph.json").write_text(json.dumps({**GRAPH.to_dict(), "run_id": "story-1"}))
    lease.append(
        "story_bound", {"ceilings": {"execute": 5}, "story_started_at": 0.0, "wall_seconds": 5000.0}
    )
    lease.append("plan_recorded", {"graph_digest": GRAPH.digest(), "design_digest": "e" * 64})
    made.debit(lease)
    yield made
    made.lease.release()


def _run(name: str, attempt: int = 1, route: str = "cc/worker") -> NodeRun:
    node = next(n for n in GRAPH.nodes if n.node_id == name)
    return NodeRun(node, attempt=attempt, route_id=route)


def _finish_node(
    bench: Bench, book: HandoffBook, name: str, commits: dict[str, str], route: str = "cc/worker"
) -> str:
    run = _run(name, route=route)
    assert book.assign(run, commits) == ""
    assert book.authorize(run, commits) == ""
    run.commit, run.worktree_base = bench.commit(name), bench.base
    book.guard(name)
    book.accept(run)
    return run.commit


def _accepted(bench: Bench) -> tuple[HandoffBook, dict[str, str]]:
    book = bench.book()
    assert book.open(GRAPH, {}) == ""
    one = _finish_node(bench, book, "one", {})
    two = _finish_node(bench, book, "two", {"one": one}, route="cx/other")
    return book, {"one": one, "two": two}


PASS = ReviewResult("PASS", "ocr", "gm/reviewer")
FAIL = ReviewResult("FAIL", "ocr", "gm/reviewer", (ReviewFinding("high", "bug", "a", 1, "bad"),))


def _attempted(bench: Bench) -> HandoffBook:
    """A book whose first node has one attempt that failed and was given back."""
    book = bench.book()
    assert book.open(GRAPH, {}) == ""
    run = _run("one")
    assert book.assign(run, {}) == ""
    assert book.authorize(run, {}) == ""
    book.release(run, "unknown")
    return book


def test_attempts_saved_before_escalation_state_was_kept_still_resume(bench: Bench) -> None:
    book = _attempted(bench)
    record = fold_handoffs(bench.ledger.fold())[0]["one"]
    for name in ("tier", "finding", "progress"):
        del record["attempts"][-1][name]
    book._save({"one": record})
    bench.lease.release()
    bench.lease = StoryLease.acquire(bench.ledger, ttl_seconds=60)
    later = bench.book()
    assert later.open(GRAPH, {}) == ""

    run = _run("one", route="cx/other")

    assert not later.restore({"one": run})
    assert run.route_id == "cc/worker"
    assert "attempt 1 on cc/worker: failed: unknown" in later.brief("one")
    assert later.assign(run, {}) == ""


def test_an_unreadable_saved_attempt_blocks_the_story(bench: Bench) -> None:
    book = _attempted(bench)
    record = fold_handoffs(bench.ledger.fold())[0]["one"]
    record["attempts"][-1]["progress"] = {"attempt": "one"}
    book._save({"one": record})

    assert "incomplete_record" in book.restore({"one": _run("one")})
    children, parent = fold_handoffs(bench.ledger.fold())
    assert children["one"]["blockers"][0]["code"] == "incomplete_record"
    assert parent is not None and parent["phase"] == "blocked"


def test_a_fresh_session_reads_the_whole_job_from_the_record(bench: Bench) -> None:
    assert bench.book().open(GRAPH, {}) == ""
    fresh = StageLedger(bench.ledger.directory.parent.parent, "story-1")
    children, parent = fold_handoffs(fresh.fold())
    two = children["two"]
    assert two["key"] == {
        "repository": "acme/widgets",
        "story_digest": "b" * 64,
        "run_id": "story-1",
        "node_id": "two",
    }
    assert (two["issue"], two["target_sha"]) == (42, bench.base)
    assert (two["objective"], two["owned_paths"]) == ("write two", ["two.txt"])
    assert two["verification_command"] == ["test", "-f", "two.txt"]
    assert [d["node_id"] for d in two["dependencies"]] == ["one"]
    assert children["one"]["dependencies"] == []  # empty, not missing
    assert (two["owner"], two["generation"], two["next_action"]) == ("", 0, "assign a worker")
    assert two["budget"]["limits"] == {"execute": 5}
    assert (two["budget"]["remaining"]["execute"], two["budget"]["deadline"]) == (4, 5000.0)
    assert parent is not None and parent["next_action"] == "run the nodes that are ready"


@pytest.mark.parametrize("name", sorted(handoff._CHILD))
def test_a_missing_field_refuses_the_history(bench: Bench, name: str) -> None:
    bench.book().open(GRAPH, {})
    entry = next(e for e in bench.ledger.fold() if e.kind == "handoff")
    del entry.fields["children"]["one"][name]
    with pytest.raises(HandoffBlockedError):
        fold_handoffs([entry])


@pytest.mark.parametrize("change", [{"schema": 2}, {"surprise": 1}, {"generation": True}])
def test_an_unsupported_record_blocks_the_run_and_is_not_rewritten(
    bench: Bench, change: dict[str, Any]
) -> None:
    book = bench.book()
    book.open(GRAPH, {})
    one = bench.child("one")
    bench.lease.append(
        "handoff", {"children": {"one": {**one, "revision": 2, **change}}, "parent": None}
    )
    before = len(bench.ledger.fold())
    assert "handoff_blocked" in bench.book().open(GRAPH, {})
    assert len(bench.ledger.fold()) == before


def test_records_hold_no_secrets(bench: Bench) -> None:
    book = bench.book()
    book.open(GRAPH, {})
    token = "ghp_" + "a" * 36
    book.blocked(_run("one"), f"push failed for https://user:{token}@example.org")
    assert all(token not in json.dumps(e.fields) for e in bench.ledger.fold())


def test_a_stale_revision_is_not_saved(bench: Bench) -> None:
    book = bench.book()
    book.open(GRAPH, {})
    first, second = bench.child("one"), bench.child("one")
    book._save({"one": first})
    with pytest.raises(HandoffBlockedError, match="revision_conflict"):
        book._save({"one": second})
    assert bench.child("one")["revision"] == 2


# ----------------------------------------------------- assignment and dispatch


def _move_head(bench: Bench) -> str:
    _git(bench.repo, "commit", "--allow-empty", "-qm", "moved")
    return "stale_head"


def _change_plan(bench: Bench) -> str:
    changed = replace(GRAPH, goal="something else")
    (bench.run_dir / "graph.json").write_text(json.dumps(changed.to_dict()))
    return "changed_scope"


def _lose_plan(bench: Bench) -> str:
    (bench.run_dir / "graph.json").unlink()
    return "missing_evidence"


def _lose_dependency_proof(bench: Bench) -> str:
    (bench.run_dir / "results" / "one.json").unlink()
    return "missing_evidence"


def _supersede_dependency(bench: Bench) -> str:
    path = bench.run_dir / "results" / "one.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "output": "edited"}))
    return "dependency_unresolved"


def _expire(bench: Bench) -> str:
    bench.clock[0] = 5000.0
    return "budget_exhausted"


@pytest.mark.parametrize("at", ["assign", "authorize"])
@pytest.mark.parametrize(
    "break_it",
    [_move_head, _change_plan, _lose_plan, _lose_dependency_proof, _supersede_dependency, _expire],
)
def test_assignment_and_dispatch_check_the_real_state(
    bench: Bench, at: str, break_it: Callable[[Bench], str]
) -> None:
    book = bench.book()
    book.open(GRAPH, {})
    commits = {"one": _finish_node(bench, book, "one", {})}
    run = _run("two")
    if at == "authorize":
        assert book.assign(run, commits) == ""
    before = bench.child("two")
    code = break_it(bench)
    assert code in getattr(book, at)(run, commits)
    after = bench.child("two")
    assert after["blockers"][0]["code"] == code
    assert after["blockers"][0]["recovery"] in after["next_action"]
    assert after["attempts"] == [] and after["authorization"] == {}
    assert (after["owner"], after["generation"]) == (before["owner"], before["generation"])


def test_a_duplicate_authorize_is_refused_without_starting_another_attempt(bench: Bench) -> None:
    book = bench.book()
    assert book.open(GRAPH, {}) == ""
    run = _run("one")
    assert book.assign(run, {}) == ""
    assert book.authorize(run, {}) == ""
    assert book.authorize(run, {})
    assert len(bench.child("one")["attempts"]) == 1


def test_a_dispatch_recheck_accepts_unchanged_proof_and_rejects_changed_head(bench: Bench) -> None:
    book = bench.book()
    assert book.open(GRAPH, {}) == ""
    run = _run("one")
    assert book.assign(run, {}) == ""
    assert book.authorize(run, {}) == ""
    assert book.check_dispatch(run, {}) == ""

    _move_head(bench)
    assert "stale_head" in book.check_dispatch(run, {})


def test_a_dispatch_recheck_rejects_changed_dependency_proof(bench: Bench) -> None:
    book = bench.book()
    assert book.open(GRAPH, {}) == ""
    commits = {"one": _finish_node(bench, book, "one", {})}
    run = _run("two")
    assert book.assign(run, commits) == ""
    assert book.authorize(run, commits) == ""
    _supersede_dependency(bench)
    assert book.check_dispatch(run, commits)


def test_an_unfinished_dependency_blocks_its_dependent(bench: Bench) -> None:
    book = bench.book()
    book.open(GRAPH, {})
    assert "dependency_unresolved: one" in book.assign(_run("two"), {"one": ""})
    book.assign(_run("one"), {})
    book.release(_run("one"), "verification_failed")
    assert "dependency_unresolved: one" in book.assign(_run("two"), {"one": ""})
    done = _finish_node(bench, book, "one", {})
    assert "dependency_unresolved: one" in book.assign(_run("two"), {"one": bench.base})
    assert book.assign(_run("two"), {"one": done}) == ""


def test_an_unpaid_attempt_cannot_dispatch(bench: Bench) -> None:
    book = bench.book()
    book.open(GRAPH, {})
    bench.lease.append(
        "outcome", {"dispatch_id": "story-1:execute:1", "stage": "EXECUTE", "status": "returned"}
    )
    assert "budget_missing" in book.assign(_run("one"), {})
    assert restore_budget(bench.ledger).spent["execute"] == 1


def test_one_owner_at_a_time_and_generations_never_repeat(bench: Bench) -> None:
    book = bench.book()
    book.open(GRAPH, {})
    assert book.assign(_run("one"), {}) == ""
    held = bench.child("one")
    assert held["generation"] == 1
    assert "conflicting_ownership" in book.assign(_run("one", 2), {})
    again = bench.child("one")
    assert (again["owner"], again["generation"]) == (held["owner"], 1)
    book.release(_run("one"), "quota_exhausted")
    assert (bench.child("one")["owner"], bench.child("one")["generation"]) == ("", 2)
    assert book.assign(_run("one", 2), {}) == ""
    assert bench.child("one")["generation"] == 3


def test_a_replaced_worker_can_neither_dispatch_nor_deliver(bench: Bench) -> None:
    book = bench.book()
    book.open(GRAPH, {})
    old = _run("one")
    book.assign(old, {})
    record = bench.child("one")
    book._own(record, "someone-else")
    book._save({"one": record})
    assert "conflicting_ownership" in book.authorize(old, {})
    with pytest.raises(HandoffBlockedError, match="conflicting_ownership"):
        book.guard("one")


def test_an_exhausted_generation_blocks(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    book = bench.book()
    book.open(GRAPH, {})
    monkeypatch.setattr(handoff, "MAX_GENERATION", 0)
    assert "generation_exhausted" in book.assign(_run("one"), {})
    assert bench.child("one")["generation"] == 0


def test_stale_append_inside_authorize_does_not_invalidate_current_lease(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_book = bench.book()
    old_book.open(GRAPH, {})
    old_book.assign(_run("one"), {})
    old_lease = bench.lease
    append = old_lease.ledger.append
    taken_over = False

    def pause_old_append(kind: str, fields: dict[str, Any], **kwargs: Any) -> StageEntry:
        nonlocal taken_over
        if kind == "handoff" and not taken_over and kwargs.get("fence") == old_lease.fence:
            taken_over = True
            new_lease = bench.takeover()
            new_book = bench.book(new_lease)
            assert new_book.open(GRAPH, {}) == ""
            assert new_book.assign(_run("one"), {}) == ""
            assert new_book.authorize(_run("one"), {}) == ""
        return append(kind, fields, **kwargs)

    monkeypatch.setattr(old_lease.ledger, "append", pause_old_append)

    with pytest.raises(StoryFencedOutError):
        old_book.authorize(_run("one"), {})
    assert taken_over
    assert bench.lease is not old_lease
    bench.lease.release()


def test_a_replaced_coordinator_cannot_accept_or_integrate_any_node(bench: Bench) -> None:
    old = bench.book()
    old.open(GRAPH, {})
    old.assign(_run("one"), {})
    old.authorize(_run("one"), {})
    new = bench.book(bench.takeover())
    assert "outcome_ambiguous" in new.open(GRAPH, {})
    count = len(bench.ledger.fold())
    run = _run("one")
    run.commit = bench.commit("one")
    for act in (
        lambda: old.guard("one"),
        lambda: old.accept(run),
        lambda: old.assign(_run("two"), {}),
        lambda: old.reviewed(run.commit, PASS),
    ):
        with pytest.raises(StoryFencedOutError):
            act()
    old.blocked(_run("one"), "late report")  # ignored, never recorded
    assert len(bench.ledger.fold()) == count


# ------------------------------------------------------------------ recovery


def test_a_finished_effect_is_adopted_but_an_unconfirmed_send_blocks(bench: Bench) -> None:
    book = bench.book()
    book.open(GRAPH, {})
    run = _run("one")
    book.assign(run, {})
    book.authorize(run, {})
    operation = bench.child("one")["operation_id"]
    done = bench.commit("one")
    new = bench.book(bench.takeover())
    assert new.open(GRAPH, {"one": (done, "cc/worker")}) == ""
    one = bench.child("one")
    assert (one["phase"], one["result"]["commit"]) == ("accepted", done)
    assert one["changed_paths"] == ["one.txt"]
    assert one["operation_id"] == operation

    new.assign(_run("two"), {"one": done})
    new.authorize(_run("two"), {"one": done})
    last = bench.book(bench.takeover())
    assert "outcome_ambiguous" in last.open(GRAPH, {"one": (done, "cc/worker")})
    assert bench.child("two")["blockers"][0]["code"] == "outcome_ambiguous"
    assert last.assign(_run("two"), {"one": done})
    assert len(bench.child("two")["attempts"]) == 1


def test_takeover_can_reassign_before_dispatch_intent(bench: Bench) -> None:
    book = bench.book()
    assert book.open(GRAPH, {}) == ""
    assert book.assign(_run("one"), {}) == ""
    new = bench.book(bench.takeover())
    assert new.open(GRAPH, {}) == ""
    assert new.assign(_run("one"), {}) == ""


def test_an_unknown_outcome_is_never_retried(bench: Bench) -> None:
    book = bench.book()
    book.open(GRAPH, {})
    book.assign(_run("one"), {})
    book.authorize(_run("one"), {})
    # The same coordinator, so nothing has proved that the first worker stopped.
    assert "outcome_ambiguous" in bench.book().open(GRAPH, {})
    assert bench.parent()["blockers"][0]["code"] == "outcome_ambiguous"
    assert bench.parent()["phase"] == "blocked"


def test_an_accepted_result_needs_its_run_events_and_proof(bench: Bench) -> None:
    _book, commits = _accepted(bench)
    resumed = {name: (sha, "cc/worker") for name, sha in commits.items()}
    assert "outcome_ambiguous" in bench.book().open(GRAPH, {"two": resumed["two"]})
    _supersede_dependency(bench)
    assert "missing_evidence" in bench.book().open(GRAPH, resumed)


# -------------------------------------------------------- review and parent


def test_review_of_the_exact_result_verifies_every_child_once(bench: Bench) -> None:
    book, commits = _accepted(bench)
    assert book.reviewed(commits["two"], PASS) == ""
    parent = bench.parent()
    assert parent["phase"] == "verified" and parent["blockers"] == []
    review = parent["reviews"][0]
    assert review["result"] == commits["two"]
    assert {c["review"] for c in parent["children"].values()} == {review["id"]}
    count = len(bench.ledger.fold())
    assert book.reviewed(commits["two"], PASS) == ""  # lost acknowledgment
    assert len(bench.ledger.fold()) == count
    proof = {"receipt": "sha256:1", "events": "sha256:2"}
    assert book.finish(GRAPH, proof) == "" and book.finish(GRAPH, proof) == ""
    assert len(bench.ledger.fold()) == count + 1
    assert [p["kind"] for p in bench.parent()["proof"]] == ["events", "receipt"]


@pytest.mark.parametrize("route", ["cc/worker", "cx/other", ""])
def test_a_producer_cannot_review_its_own_result(bench: Bench, route: str) -> None:
    book, commits = _accepted(bench)
    review = ReviewResult("PASS", "", route)
    assert "self_review" in book.reviewed(commits["two"], review)
    assert bench.parent()["phase"] == "blocked"
    assert bench.child("two")["phase"] == "accepted"
    assert "review_unavailable" in book.finish(GRAPH, {})


def test_review_ids_track_verdict_and_reviewer_and_deduplicate_same_answer(bench: Bench) -> None:
    book, commits = _accepted(bench)
    assert book.reviewed(commits["two"], PASS) == ""
    original = bench.parent()["reviews"][-1]["id"]
    assert book.reviewed(commits["two"], PASS) == ""
    assert bench.parent()["reviews"][-1]["id"] == original
    assert "review_rejected" in book.reviewed(commits["two"], FAIL)
    verdict_id = bench.parent()["reviews"][-1]["id"]
    assert verdict_id != original
    changed_reviewer = replace(PASS, route_id="gm/second")
    assert "review_rejected" in book.reviewed(commits["two"], changed_reviewer)
    assert bench.parent()["reviews"][-1]["id"] != verdict_id
    assert "review_conflict" in book.reviewed(commits["two"], PASS)


def test_a_named_reviewer_without_a_route_is_unavailable(bench: Bench) -> None:
    book, commits = _accepted(bench)
    assert "self_review" in book.reviewed(
        commits["two"], ReviewResult("PASS", "named reviewer", "")
    )


def test_open_without_graph_evidence_records_parent_blocker(bench: Bench) -> None:
    bench.run_dir.joinpath("graph.json").unlink()
    book = bench.book()
    assert book.open(GRAPH, {})
    assert bench.parent()["blockers"]


def test_a_rejection_stays_until_an_operator_clears_it(bench: Bench) -> None:
    book, commits = _accepted(bench)
    assert "review_rejected" in book.reviewed(commits["two"], FAIL)
    assert "review_conflict" in book.reviewed(commits["two"], PASS)
    other = replace(PASS, route_id="gm/second")
    assert "review_rejected" in book.reviewed(commits["two"], other)
    assert bench.child("one")["phase"] == "accepted"
    assert [r["verdict"] for r in bench.parent()["reviews"]] == ["reject", "approve", "approve"]
    bench.lease.append("transition", {"event": "clear_block"})
    assert book.reviewed(commits["two"], PASS) == ""


def test_merging_the_same_results_again_does_not_undo_a_rejection(bench: Bench) -> None:
    book, commits = _accepted(bench)
    assert "review_rejected" in book.reviewed(commits["two"], FAIL)
    _git(bench.repo, "commit", "--allow-empty", "-qm", "the same results, merged again")
    again = _git(bench.repo, "rev-parse", "HEAD")
    assert "review_conflict" in book.reviewed(again, PASS)
    assert "review_rejected" in book.reviewed(again, replace(PASS, route_id="gm/second"))


def test_an_approval_may_be_repeated_after_another_merge(bench: Bench) -> None:
    book, commits = _accepted(bench)
    assert book.reviewed(commits["two"], PASS) == ""
    assert book.reviewed(commits["one"], PASS) == ""


def test_a_later_rejection_withdraws_the_approval(bench: Bench) -> None:
    book, commits = _accepted(bench)
    assert book.reviewed(commits["two"], PASS) == ""
    assert "review_rejected" in book.reviewed(commits["two"], FAIL)
    assert {bench.child(n)["phase"] for n in ("one", "two")} == {"accepted"}
    assert "review_unavailable" in book.finish(GRAPH, {})


def test_a_review_that_failed_to_run_can_be_repeated(bench: Bench) -> None:
    book, commits = _accepted(bench)
    broken = ReviewResult("ERROR", "ocr", "gm/reviewer")
    assert "review_unavailable" in book.reviewed(commits["two"], broken)
    assert book.reviewed(commits["two"], PASS) == ""


def test_evidence_changed_after_review_is_not_verified(bench: Bench) -> None:
    book, commits = _accepted(bench)
    _supersede_dependency(bench)
    assert "missing_evidence" in book.reviewed(commits["two"], PASS)
    assert bench.parent()["phase"] == "blocked"


def test_evidence_changed_after_verification_cannot_be_published(bench: Bench) -> None:
    book, commits = _accepted(bench)
    assert book.reviewed(commits["two"], PASS) == ""
    _change_plan(bench)
    assert "changed_scope" in book.finish(GRAPH, {})
    assert bench.parent()["proof"] == []


def test_the_watch_row_shows_the_next_action(bench: Bench) -> None:
    book, commits = _accepted(bench)
    book.reviewed(commits["two"], PASS)
    row = _row_text(bench.ledger.fold()[-1])
    assert row == "handoff story verified: next publish the integrated result"


# ---------------------------------------------- the real run, killed and resumed


class Worker:
    """Does its node's job, unless its script names the node, its route or both."""

    def __init__(self, log: Path, script: dict[str, Any]) -> None:
        self.log = log
        self.die_on, self.fail, self.hang, self.fail_route = (
            script.get(key, "") for key in ("die_on", "fail", "hang", "fail_route")
        )
        self.bad: set[str] = script.get("bad", set())
        self.prompts: list[str] = script.get("prompts", [])

    async def run(
        self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float
    ) -> WorkerTerminal:
        name = cwd.name.rsplit("-a", 1)[0]
        with self.log.open("a") as stream:
            stream.write(f"{name} earlier={'EARLIER_ATTEMPTS' in prompt}\n")
        self.prompts.append(prompt)
        if self.die_on in (name, f"{name}@{route_id}"):
            os._exit(9)
        if name == self.hang:
            await asyncio.sleep(60)
        if f"{name}@{route_id}" in self.bad:  # answers, but leaves the file out
            return WorkerTerminal(ok=True, output="RESULT: DONE", model=route_id)
        if name == self.fail or route_id == self.fail_route:
            return WorkerTerminal(ok=False, model=route_id, error="worker broke")
        (cwd / f"{name}.txt").write_text(name)
        return WorkerTerminal(ok=True, output="RESULT: DONE", model=route_id, stop_reason="stop")


class Judge:
    """Answers from the first route it was not told to avoid, as the real reviewer does."""

    def __init__(self, log: Path, die: bool = False, answer: ReviewResult = PASS) -> None:
        self.log, self.die, self.answer = log, die, answer

    async def review(self, **kwargs: Any) -> ReviewResult:
        with self.log.open("a") as stream:
            stream.write("review\n")
        if self.die:
            os._exit(9)
        pool = ["cc/worker", "cx/other", self.answer.route_id]
        route = next(r for r in pool if r not in kwargs["exclude_routes"])
        return replace(self.answer, route_id=route)


@dataclass
class Live:
    repo: Path
    ports: Ports
    ledger: StageLedger
    log: Path
    knobs: dict[str, Any]

    def go(self) -> Any:
        """Advance until the story leaves EXECUTE."""
        result = None
        for _ in range(12):
            result = advance(self.repo, 42, ports=self.ports)
            if result.state in {StoryState.VERIFY, StoryState.BLOCKED, StoryState.FAILED}:
                break
        return result

    def die(self, **knobs: Any) -> None:
        """Run the coordinator in its own process and require that it was killed."""
        pid = os.fork()
        if pid == 0:
            try:
                self.knobs.update(knobs)
                self.go()
            finally:
                os._exit(0)
        assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 9

    def lines(self) -> list[str]:
        return self.log.read_text().splitlines()


@pytest.fixture
def live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Live:
    repo, home = tmp_path / "repo", tmp_path / "home"
    monkeypatch.setenv("VERDICT_HOME", str(home))
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    _init_repo(repo)
    identity = resolve_repository(repo)
    knobs: dict[str, Any] = {}
    log = tmp_path / "calls.log"

    class RuntimeSelector(Selector):
        def inventory_route_ids(self) -> list[str]:
            return self.routes

        @property
        def last_select_stats(self) -> dict[str, int]:
            return {}

        def set_planner_band(self, band: Any) -> None:
            pass

    def execute(**kwargs: Any) -> Any:
        kwargs.pop("execution_base")
        if knobs.get("die_before_ack"):
            monkeypatch.setattr(HandoffBook, "accept", lambda *_a: os._exit(9))
        return asyncio.run(
            run_golden_path(
                **kwargs,
                selector=knobs.get("selector")
                or RuntimeSelector(["cc/worker", "cx/other", "gm/third"]),
                executor=Worker(log, knobs),
                classifier=Classifier(),
                reviewer=knobs.get("reviewer")
                or Judge(log, knobs.get("die_in_review", False), knobs.get("answer", PASS)),
                policy=RuntimePolicy(
                    require_review=True,
                    max_attempts_per_node=knobs.get("attempts", 2),
                    run_deadline_seconds=knobs.get("deadline", 600.0),
                    escalation_fallback=False,
                    **knobs.get("policy", {}),
                ),
            )
        )

    deps = _plan_deps([]) | {"planner": lambda ctx: knobs.get("graph", GRAPH), "runner": execute}
    ports = replace(
        build_ports(42, root=repo, home=home),
        intake=FakeIntake(identity.repository),
        budget_ceilings=dict(DEFAULT_BUDGET_CEILINGS),
        bind_policy=None,
        specify=lambda ctx: StageResult(StoryEvent.DESIGN_STARTED, {}),
        stages={
            StoryState.WAIT_APPROVAL: lambda ctx: StageResult(
                StoryEvent.DESIGN_APPROVED, {"merge_sha": APPROVAL.merge_sha}
            ),
            StoryState.PLAN: make_plan_port(root=repo, home=home, issue=42, deps=deps),
            StoryState.EXECUTE: make_execute_port(root=repo, home=home, issue=42, deps=deps),
        },
    )
    first = advance(repo, 42, ports=ports)
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", first.story_id)
    return Live(repo, ports, ledger, log, knobs)


def test_a_crash_after_dispatch_cannot_repeat_an_unconfirmed_effect(live: Live) -> None:
    live.die(die_on="two")
    assert live.go().state is StoryState.BLOCKED
    assert live.lines() == ["one earlier=False", "two earlier=False"]
    children, parent = fold_handoffs(live.ledger.fold())
    assert children["one"]["phase"] == "accepted"
    assert children["two"]["blockers"][0]["code"] == "outcome_ambiguous"
    assert parent is not None and parent["phase"] == "blocked"


@pytest.mark.parametrize(
    ("kill", "calls"),
    [
        # Killed after the result was saved but before it was acknowledged: adopted.
        ({"die_before_ack": True}, ["one earlier=False", "two earlier=False", "review"]),
        # Killed after both results were recorded: only the review runs again.
        ({"die_in_review": True}, ["one earlier=False", "two earlier=False", "review", "review"]),
    ],
)
def test_a_killed_coordinator_resumes_without_repeating_finished_work(
    live: Live, kill: dict[str, Any], calls: list[str]
) -> None:
    live.die(**kill)
    result = live.go()
    assert result.state is StoryState.VERIFY, result
    assert live.lines() == calls
    children, parent = fold_handoffs(live.ledger.fold())
    assert parent is not None
    assert parent["phase"] == "verified" and parent["blockers"] == []
    assert [p["kind"] for p in parent["proof"]] == ["events", "receipt"]
    assert {c["phase"] for c in children.values()} == {"verified"}
    assert sum(a["status"] == "accepted" for c in children.values() for a in c["attempts"]) == 2
    assert restore_budget(live.ledger).spent["execute"] == 2


def test_a_failed_worker_is_replaced_and_a_blocked_node_reaches_the_parent(live: Live) -> None:
    live.knobs["fail"] = "one"
    assert live.go().state is StoryState.BLOCKED
    children, parent = fold_handoffs(live.ledger.fold())
    assert parent is not None and parent["phase"] == "blocked"
    assert parent["blockers"][0]["detail"].startswith("one: ")
    one = children["one"]
    assert [a["route_id"] for a in one["attempts"]] == ["cc/worker", "cx/other"]
    assert all(a["status"].startswith("failed") for a in one["attempts"])
    assert (one["owner"], children["two"]["attempts"]) == ("", [])
    assert children["two"]["blockers"][0]["detail"] == "dependency blocked: one"


def test_a_moved_checkout_stops_the_story_before_any_worker_starts(live: Live) -> None:
    for _ in range(12):
        if advance(live.repo, 42, ports=live.ports).state is StoryState.EXECUTE:
            break
    _git(live.repo, "commit", "--allow-empty", "-qm", "moved")
    assert live.go().state is StoryState.BLOCKED
    assert not live.log.exists()
    children, _parent = fold_handoffs(live.ledger.fold())
    assert children["one"]["blockers"][0]["code"] == "stale_head"


def test_a_head_move_after_authorization_stops_before_worker_dispatch(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = HandoffBook.authorize
    authorized: list[str] = []

    def move_head_after_authorize(self: HandoffBook, run: Any, commits: Any) -> str:
        result = original(self, run, commits)
        if not result and not authorized:
            authorized.append(run.node.node_id)
            _git(live.repo, "commit", "--allow-empty", "-qm", "HEAD moved after authorization")
        return result

    monkeypatch.setattr(HandoffBook, "authorize", move_head_after_authorize)
    result = live.go()
    children, _parent = fold_handoffs(live.ledger.fold())

    assert authorized == ["one"]
    assert result.state is StoryState.BLOCKED
    assert not live.log.exists()
    runs = live.ledger.directory.parents[2] / "runs" / live.ledger.directory.name
    events = [json.loads(line) for line in (runs / "events.jsonl").read_text().splitlines()]
    assert not [e for e in events if e["type"] == "exposure"]
    assert [blocker["code"] for blocker in children["one"]["blockers"]] == ["stale_head"]


def test_clearing_a_block_returns_no_attempts_and_continues_from_the_record(live: Live) -> None:
    live.knobs["fail"] = "two"
    assert live.go().state is StoryState.BLOCKED
    live.knobs["fail"] = ""
    clear_block(live.repo, 42, ports=live.ports, reason="worker fixed")
    before = live.lines()
    assert live.go().state is StoryState.BLOCKED  # both attempts were already used
    assert live.lines() == before

    live.knobs["attempts"] = 3
    clear_block(live.repo, 42, ports=live.ports, reason="one more attempt allowed")
    assert live.go().state is StoryState.VERIFY
    assert live.lines() == [*before, "two earlier=True", "review"]


TWO_LEAVES = WorkGraph("two separate files", (_node("one"), _node("two")))


@pytest.mark.parametrize("kill", [False, True])
def test_the_reviewer_is_told_every_route_that_worked_earlier(live: Live, kill: bool) -> None:
    # cc/worker fails node one and is replaced; the review then stops the run.
    live.knobs["fail_route"] = "cc/worker"
    if kill:
        live.die(die_in_review=True)
    else:
        live.knobs["answer"] = ReviewResult("ERROR", "ocr", "gm/reviewer")
        assert live.go().state is StoryState.BLOCKED
        live.knobs["answer"] = PASS
        clear_block(live.repo, 42, ports=live.ports, reason="reviewer is back")
    assert live.go().state is StoryState.VERIFY
    _children, parent = fold_handoffs(live.ledger.fold())
    assert parent is not None and parent["reviews"][-1]["route_id"] == "gm/reviewer"


def test_a_killed_rejection_is_not_lost_when_the_leaves_are_merged_again(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    live.knobs["graph"] = TWO_LEAVES
    reviewed = HandoffBook.reviewed

    def reject_and_die(*args: Any) -> str:
        reviewed(*args)
        os._exit(9)

    with monkeypatch.context() as patch:
        patch.setattr(HandoffBook, "reviewed", reject_and_die)
        live.die(answer=FAIL)
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2030-01-01T00:00:00Z")  # another merge commit
    assert live.go().state is StoryState.BLOCKED
    _children, parent = fold_handoffs(live.ledger.fold())
    assert parent is not None
    first, second = parent["reviews"]
    assert first["result"] != second["result"] and first["context"] == second["context"]
    assert (first["verdict"], second["verdict"]) == ("reject", "approve")
    runs = live.ledger.directory.parents[2] / "runs" / live.ledger.directory.name
    events = [json.loads(line) for line in (runs / "events.jsonl").read_text().splitlines()]
    end = next(e["data"] for e in reversed(events) if e["type"] == "run_finished")
    assert end["outcome"] == "BLOCKED" and "review_conflict" in end["reason"]
    clear_block(live.repo, 42, ports=live.ports, reason="rejection judged wrong")
    assert live.go().state is StoryState.VERIFY


def test_the_receipt_of_a_refused_review_is_never_reused(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    reviewed = HandoffBook.reviewed

    def then_die(*args: Any) -> str:
        reviewed(*args)
        os._exit(9)

    with monkeypatch.context() as patch:
        patch.setattr(HandoffBook, "reviewed", then_die)
        live.die(answer=FAIL)
    assert live.go().state is StoryState.BLOCKED  # approved, but the rejection stands
    clear_block(live.repo, 42, ports=live.ports, reason="rejection judged wrong")
    with monkeypatch.context() as patch:
        patch.setattr(HandoffBook, "reviewed", then_die)
        live.die()  # approved this time, killed before the new receipt was sealed
    assert live.go().state is StoryState.VERIFY
    runs = live.ledger.directory.parents[2] / "runs" / live.ledger.directory.name
    assert verify_run_receipt(runs, repair=False) == []
    assert json.loads((runs / "receipt.json").read_text())["claimed_outcome"] == "COMPLETE"


def test_a_worker_stopped_by_the_deadline_is_released_and_reported(live: Live) -> None:
    live.knobs.update(hang="one", deadline=2.0)
    assert live.go().state is StoryState.BLOCKED
    children, parent = fold_handoffs(live.ledger.fold())
    assert (children["one"]["phase"], children["one"]["owner"]) == ("ready", "")
    assert children["one"]["attempts"][0]["status"] == "failed: CancelledError: "
    assert parent is not None and parent["phase"] == "blocked"
    assert parent["blockers"][0]["detail"].startswith("one: CancelledError")


def test_a_merge_node_is_recorded_like_any_other(live: Live) -> None:
    merge = replace(_node("both", ("one", "two")), kind=NodeKind.INTEGRATE, owned_files=())
    merge = replace(merge, verification_command=("test", "-f", "two.txt"))
    live.knobs["graph"] = WorkGraph("merge them", (*TWO_LEAVES.nodes, merge))
    assert live.go().state is StoryState.VERIFY
    children, _parent = fold_handoffs(live.ledger.fold())
    assert children["both"]["phase"] == "verified" and children["both"]["result"]["commit"]
    assert [a["route_id"] for a in children["both"]["attempts"]] == [""]


def test_a_result_is_not_committed_after_ownership_moved(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(_book: HandoffBook, node_id: str) -> None:
        raise HandoffBlockedError("conflicting_ownership", node_id)

    monkeypatch.setattr(HandoffBook, "guard", refuse)
    assert live.go().state is StoryState.BLOCKED
    children, _parent = fold_handoffs(live.ledger.fold())
    assert children["one"]["result"] == {}
    assert "review" not in live.lines()
