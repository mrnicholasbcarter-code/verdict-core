"""Tests for verdict.orchestration.deliver_service, with a fake recording runner."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from verdict.orchestration.contracts import WorkGraph, WorkNode
from verdict.orchestration.deliver_publish import DEFAULT_PUSH_TIMEOUT_S, CommandResult
from verdict.orchestration.deliver_service import (
    DELIVERY_DIGEST_FILE,
    DELIVERY_FILE,
    PENDING_FILE,
    DeliverOutcome,
    DeliverRunRequest,
    DeliverStatus,
    deliver_run,
    read_delivery_record,
    write_delivery_record,
)
from verdict.orchestration.receipt import EventLog, write_run_receipt
from verdict.repository_identity import resolve_origin

VERIFY = ("pytest", "-q", "tests/test_a.py")
INTEGRATION = "a1b2c3d4e5f6a7b8c9d0a1b2c3d4e5f6a7b8c9d0"
PASS = {"status": "PASS", "reviewer": "ocr v1", "route_id": "gm/gemini-3", "findings": []}
PR_URL = "https://github.com/mrnicholasbcarter-code/verdict-core/pull/77"
FIXED = datetime(2026, 11, 26, 12, 0, 0, tzinfo=timezone.utc)
BRANCH = "verdict/issue-1269-deliver-it"


def _make_run(
    tmp_path: Path, *, outcome: str = "COMPLETE", review: dict[str, Any] | None = PASS
) -> Path:
    run_dir = tmp_path / "runs" / "run-1"
    run_dir.mkdir(parents=True)
    graph = WorkGraph(
        goal="add feature x",
        nodes=(WorkNode("a", "build a", owned_files=("pkg/a.py",), verification_command=VERIFY),),
    )
    (run_dir / "graph.json").write_text(json.dumps(graph.to_dict()))
    log = EventLog(run_dir / "events.jsonl")
    log.emit("run_started", run_id="run-1", goal="add feature x")
    log.emit("dispatch", node_id="a", attempt=1, route_id="cc/claude-sonnet-5", capacity_class="x")
    log.emit("terminal", node_id="a", attempt=1, ok=True, duration_seconds=2.0)
    log.emit("verify", node_id="a", ok=True, command=list(VERIFY), exit_code=0)
    log.emit("integrate", ok=True, commits=[INTEGRATION], ref=INTEGRATION, commit=INTEGRATION)
    log.emit("barrier", name="integration", ok=True)
    log.emit("controller", state="REVIEW_INDEPENDENCE", level="family", reviewer_route="x")
    if review is not None:
        (run_dir / "review.json").write_text(json.dumps(review))
        log.emit(
            "review",
            status=review["status"],
            route_id=review.get("route_id", ""),
            blocking=review.get("blocking", 0),
            findings=len(review.get("findings", ())),
        )
    log.emit("run_finished", outcome=outcome, reason="done", integration_ref=INTEGRATION)
    write_run_receipt(run_dir)
    return run_dir


class FakeRunner:
    def __init__(self, handlers: dict[tuple[str, ...], CommandResult] | None = None) -> None:
        self.calls: list[list[str]] = []
        #: the ``timeout`` each call was made with (``None``: the runner's own default),
        #: aligned with ``calls``; the real ``run_command`` takes the same keyword
        self.timeouts: list[float | None] = []
        self.handlers = handlers or {}

        self._remote_refs: dict[str, str] = {}

    def __call__(
        self, argv: Sequence[str], cwd: Path | None, *, timeout: float | None = None
    ) -> CommandResult:
        self.calls.append(list(argv))
        self.timeouts.append(timeout)
        for prefix, result in self.handlers.items():
            if tuple(argv[: len(prefix)]) == prefix:
                return result
        if list(argv) == ["git", "rev-parse", "HEAD"]:
            return CommandResult(0, INTEGRATION + "\n")
        if argv[:3] == ["git", "remote", "get-url"]:
            return CommandResult(0, "https://github.com/mrnicholasbcarter-code/verdict-core.git\n")
        if argv[:3] == ["gh", "pr", "list"]:
            return CommandResult(0, "[]")
        if argv[:3] == ["gh", "pr", "create"]:
            return CommandResult(0, PR_URL + "\n")
        if argv[:2] == ["git", "push"]:
            spec = argv[-1]
            if ":" in spec:
                local, remote_ref = spec.split(":", 1)
                self._remote_refs[remote_ref] = local.lstrip("+")
            return CommandResult(0, "")
        if argv and argv[0] == "git" and "ls-remote" in argv[:5]:
            ref_arg = next((a for a in reversed(argv) if a.startswith("refs/heads/")), "")
            sha = self._remote_refs.get(ref_arg, "")
            return CommandResult(0, f"{sha}\t{ref_arg}\n" if sha else "")
        return CommandResult(0, "")

    @property
    def mutating(self) -> list[list[str]]:
        return [
            c for c in self.calls if c[:2] == ["git", "push"] or c[:3] == ["gh", "pr", "create"]
        ]


def _request(run_dir: Path, **kw: Any) -> DeliverRunRequest:
    # These historical publisher fixtures intentionally exercise manual-unbound delivery.
    kw.setdefault("manual_unbound", True)
    return DeliverRunRequest(run_dir=run_dir, issue_number=1269, issue_title="Deliver it!", **kw)


class ReadyGhRunner(FakeRunner):
    """GitHub fake for gate-green, row-2 PR snapshot and post-ready readback calls."""

    def __init__(
        self,
        *,
        head: str = INTEGRATION,
        repo_slug: str | None = None,
        body: str = "",
        checks: str = "success",
        handlers: dict[tuple[str, ...], CommandResult] | None = None,
        snapshot_overrides: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(handlers)
        from verdict.repository_identity import resolve_repository

        self.snapshot_overrides = dict(snapshot_overrides or {})
        self.head = str(self.snapshot_overrides.get("headRefOid", head))
        self.is_draft = True
        self.body = body
        self.checks = checks
        self.repo_slug = repo_slug or resolve_repository(Path.cwd()).repository

    def __call__(
        self, argv: Sequence[str], cwd: Path | None, *, timeout: float | None = None
    ) -> CommandResult:
        call = list(argv)
        if call[:3] == ["gh", "pr", "ready"] and ("gh", "pr", "ready") not in self.handlers:
            self.calls.append(call)
            self.timeouts.append(timeout)
            self.is_draft = False
            return CommandResult(0, "")
        if call[:3] == ["gh", "pr", "create"] and not self.body:
            self.body = Path(call[call.index("--body-file") + 1]).read_text(encoding="utf-8")
        if call[:3] == ["gh", "pr", "view"] and ("gh", "pr", "view") not in self.handlers:
            payload = {
                "number": 77,
                "url": PR_URL,
                "state": "OPEN",
                "isDraft": self.is_draft,
                "headRefOid": self.head,
                "baseRefName": "main",
                "headRefName": BRANCH,
                "headRepository": {"nameWithOwner": self.repo_slug},
                "headRepositoryOwner": {"login": self.repo_slug.split("/")[0]},
                "body": self.body,
            }
            payload.update(self.snapshot_overrides)
            self.calls.append(call)
            self.timeouts.append(timeout)
            return CommandResult(0, json.dumps(payload))
        if call[:2] == ["gh", "api"] and ("gh", "api") not in self.handlers:
            if "/check-runs" in call[2]:
                status = "completed" if self.checks in ("success", "failure") else "in_progress"
                conc = self.checks if status == "completed" else None
                run = {"name": "ci", "status": status, "conclusion": conc, "head_sha": self.head}
                return CommandResult(0, json.dumps({"total_count": 1, "check_runs": [run]}))
            if call[2].endswith("/status"):
                st = "success" if self.checks == "success" else "pending"
                self.calls.append(call)
                self.timeouts.append(timeout)
                return CommandResult(
                    0, json.dumps({"state": st, "total_count": 0, "sha": self.head, "statuses": []})
                )
        if call == ["git", "rev-parse", "HEAD"]:
            self.calls.append(call)
            self.timeouts.append(timeout)
            return CommandResult(0, self.head + "\n")
        return super().__call__(argv, cwd, timeout=timeout)


@pytest.fixture(autouse=True)
def _fake_binding_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """Legacy unit fixtures read an empty, readable binding store (confirmed absent)."""
    from verdict.orchestration import deliver_service as _ds

    monkeypatch.setattr(_ds, "DEFAULT_READ_RUN_BINDING", lambda _run: None)
    monkeypatch.setattr(_ds.DeliveryWorktree, "_has_holder", lambda self: False)
    monkeypatch.setattr(_ds.ReviewWorktree, "_has_holder", lambda self: False)


def _clock() -> datetime:
    return FIXED


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_ineligible_run_is_refused_without_commands(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path, outcome="BLOCKED")
    runner = FakeRunner()
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.REFUSED
    assert outcome.reason == "run_not_complete"
    assert not outcome.ok
    assert runner.calls == []
    assert not (run_dir / DELIVERY_FILE).exists()


@pytest.mark.parametrize("changed", [None, 0, 1, 2])
def test_only_the_sealed_run_is_delivered(tmp_path: Path, changed: int | None) -> None:
    run_dir = _make_run(tmp_path)
    sealed = [
        INTEGRATION,
        "sha256:" + _sha(run_dir / "receipt.json"),
        "sha256:" + _sha(run_dir / "events.jsonl"),
    ]
    if changed is not None:
        sealed[changed] = "0" * 40 if changed == 0 else "sha256:" + "0" * 64
    runner = FakeRunner()
    # A refusal has to hold for a real delivery too, so only the match is a dry run.
    seal = (sealed[0], sealed[1], sealed[2])
    request = _request(run_dir, sealed_run=seal, dry_run=changed is None)
    outcome = deliver_run(request, runner=runner, clock=_clock)
    if changed is None:
        assert outcome.status is DeliverStatus.DRY_RUN
    else:
        assert (outcome.status, outcome.reason) == (DeliverStatus.REFUSED, "receipt_mismatch")
    assert runner.calls == []


def test_failed_review_is_refused_with_gate_reason(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path, review=None)
    runner = FakeRunner()
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.REFUSED
    assert outcome.reason == "review_failed"
    assert runner.calls == []


def test_dry_run_returns_rendered_plan_and_runs_nothing(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    runner = FakeRunner()
    outcome = deliver_run(_request(run_dir, dry_run=True), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.DRY_RUN
    assert outcome.ok
    assert outcome.branch == BRANCH
    assert outcome.base_branch == "main"
    assert outcome.title.startswith("verdict: ")
    assert "Refs #1269" in outcome.body
    assert outcome.pr_url == ""
    assert runner.mutating == []
    assert runner.calls == []
    assert not (run_dir / DELIVERY_FILE).exists()


def test_dry_run_runs_no_command_and_never_reaches_the_worktree_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.orchestration import deliver_service

    def unreachable(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("the worktree check must not run on a dry run")

    monkeypatch.setattr(deliver_service, "_check_worktree", unreachable)
    run_dir = _make_run(tmp_path)
    runner = FakeRunner()
    outcome = deliver_run(_request(run_dir, dry_run=True), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.DRY_RUN
    assert runner.calls == []


@pytest.mark.parametrize(
    ("published", "reason"),
    [
        pytest.param({"headRefOid": "b" * 40}, "head_moved", id="branch-moved"),
        pytest.param(
            {"headRepository": {"nameWithOwner": "someone/fork"}}, "pr_not_draft", id="fork"
        ),
        pytest.param({"baseRefName": "release"}, "pr_not_draft", id="other-base"),
        pytest.param({"url": PR_URL + "0", "number": 770}, "pr_not_draft", id="other-pr"),
        pytest.param({"isDraft": False}, "pr_not_draft", id="already-ready"),
        pytest.param({"body": "replaced"}, "delivery_record_mismatch", id="body-replaced"),
    ],
)
def test_a_sealed_run_needs_a_pull_request_that_carries_it(
    tmp_path: Path, published: dict[str, Any], reason: str
) -> None:
    run_dir = _make_run(tmp_path)
    digests = ["sha256:" + _sha(run_dir / name) for name in ("receipt.json", "events.jsonl")]
    runner = ReadyGhRunner()
    runner.snapshot_overrides = published
    request = _request(
        run_dir, sealed_run=(INTEGRATION, digests[0], digests[1]), run_ready_gate=False
    )
    outcome = deliver_run(request, runner=runner, clock=_clock)
    assert (outcome.status, outcome.reason) == (DeliverStatus.REFUSED, reason)
    assert not (run_dir / DELIVERY_FILE).exists()
    assert not (run_dir / PENDING_FILE).exists()


@pytest.mark.parametrize("retried", [False, True])
def test_a_repair_head_is_not_the_sealed_run_that_was_just_published(
    tmp_path: Path, retried: bool
) -> None:
    """Also when only the creation marker shows that an earlier attempt published it."""
    from verdict.orchestration import deliver_service

    run_dir = _make_run(tmp_path)
    repaired = "b" * 40
    record: dict[str, Any] = {
        "head": repaired,
        "parent": INTEGRATION,
        "origin": "loop_fix",
        "state": "pushed",
    }
    record |= {"attempt": 1, "tree_digest": "tree"}
    raw = json.dumps({"schema": "verdict.ci-repair/v1", "records": [record]}).encode()
    (run_dir / "ci_repair.json").write_bytes(raw)
    (run_dir / deliver_service._REPAIR_SHA_FILE).write_text(deliver_service._digest(raw) + "\n")
    lineage = deliver_service._read_repair_lineage(run_dir, INTEGRATION)
    assert lineage is not None and lineage.current_head == repaired
    digests = ["sha256:" + _sha(run_dir / name) for name in ("receipt.json", "events.jsonl")]
    runner = ReadyGhRunner()
    runner.snapshot_overrides = {"headRefOid": repaired}
    if retried:
        (run_dir / "pr-create.intent").write_text("ab" * 16, encoding="ascii")
        body = f"<!-- verdict-create:{'ab' * 16} -->"
        runner.snapshot_overrides["body"] = body
        row = {"number": 77, "url": PR_URL, "state": "OPEN", "isDraft": True}
        row |= {"headRefOid": repaired, "body": body}
        runner.handlers[("gh", "pr", "list")] = CommandResult(0, json.dumps([row]))
    request = _request(
        run_dir, sealed_run=(INTEGRATION, digests[0], digests[1]), run_ready_gate=False
    )
    outcome = deliver_run(request, runner=runner, clock=_clock)
    assert (outcome.status, outcome.reason) == (DeliverStatus.REFUSED, "head_moved")
    assert not (run_dir / DELIVERY_FILE).exists()
    assert not (run_dir / PENDING_FILE).exists()


def test_a_ready_pull_request_known_only_by_its_marker_is_not_the_sealed_delivery(
    tmp_path: Path,
) -> None:
    run_dir = _make_run(tmp_path)
    (run_dir / "pr-create.intent").write_text("ab" * 16, encoding="ascii")
    body = f"<!-- verdict-create:{'ab' * 16} -->"
    runner = ReadyGhRunner(body=body)
    runner.is_draft = False
    row = {"number": 77, "url": PR_URL, "state": "OPEN", "isDraft": False}
    row |= {"headRefOid": INTEGRATION, "body": body}
    runner.handlers[("gh", "pr", "list")] = CommandResult(0, json.dumps([row]))
    digests = ["sha256:" + _sha(run_dir / name) for name in ("receipt.json", "events.jsonl")]
    request = _request(run_dir, sealed_run=(INTEGRATION, digests[0], digests[1]))
    outcome = deliver_run(request, runner=runner, clock=_clock)
    assert (outcome.status, outcome.reason) == (DeliverStatus.REFUSED, "pr_not_draft")
    assert not (run_dir / DELIVERY_FILE).exists()
    assert not (run_dir / PENDING_FILE).exists()


def _digest_body(receipt: str, events: str, *, damage: str = "") -> str:
    """The receipt section of a rendered body, damaged one way."""
    if damage == "elsewhere":  # The right values, but not where the body states its run.
        return f"Replaces {receipt} and {events}"
    lines = {"receipt": f"- Receipt digest: `{receipt}`", "events": f"- Events digest: `{events}`"}
    if damage in lines:
        lines[damage] = lines[damage][:-65] + "0" * 64 + "`"
    if damage in ("conflicting", "indented"):
        indent = " " if damage == "indented" else ""
        lines["other"] = f"{indent}- Receipt digest: `sha256:{'0' * 64}`"
    if damage in ("spaces", "tab", "nbsp"):
        gap = {"spaces": "  ", "tab": "\t", "nbsp": "\u00a0"}[damage]
        lines["other"] = f"- Receipt{gap}digest: `sha256:{'0' * 64}`"
    if damage in ("bullet", "ordered"):
        mark = "*" if damage == "bullet" else "1."
        lines["other"] = f"{mark} Receipt digest: `sha256:{'0' * 64}`"
    section = ["## Receipt", "", "- Receipt: `receipt.json` of run `run-1`", *lines.values(), ""]
    around = {"comment": ("<!--", "-->"), "backticks": ("```", "```"), "tildes": ("~~~", "~~~")}
    around |= {"unclosed": ("````\r\n```", "````"), "mixed": ("```\r\n~~~", "```")}
    # Marks inside the other construct, or on a line that is no fence, do not count.
    around |= {"fence-in-comment": ("<!--\r\n```\r\n-->\r\n```", "```")}
    around |= {"comment-in-fence": ("```\r\n-->\r\n```\r\n<!--", "-->")}
    around |= {"no-fence": ("```a`\r\n```", "```"), "empty-comment": ("<!-->\r\n```\r\n-->", "```")}
    around |= {"text-after-mark": ("```\r\n``` text", "```")}
    if damage in around:
        section = [around[damage][0], *section, around[damage][1]]
    return "\r\n".join(
        ["<!-- note -->", "<!-->", "<!--", "```", "-->", "```", "<!--", "```", *section]
    )


DAMAGED_BODIES = ["receipt", "events", "elsewhere", "conflicting", "indented", "bullet"]
DAMAGED_BODIES += ["ordered", "comment", "backticks", "tildes", "unclosed", "mixed"]
DAMAGED_BODIES += ["spaces", "tab", "nbsp", "fence-in-comment", "comment-in-fence", "no-fence"]
DAMAGED_BODIES += ["empty-comment", "text-after-mark"]


@pytest.mark.parametrize("changed", [{"body": "replaced"}, {"head": "b" * 40}])
@pytest.mark.parametrize(("good_reads", "readied"), [(1, False), (2, True)])
def test_a_pull_request_changed_while_the_ready_gate_runs_is_not_delivered(
    tmp_path: Path, good_reads: int, readied: bool, changed: dict[str, str]
) -> None:
    """Read at publication, again before the pull request leaves draft, and after it has."""
    run_dir = _make_run(tmp_path)
    digests = ["sha256:" + _sha(run_dir / name) for name in ("receipt.json", "events.jsonl")]

    class Replacing(ReadyGhRunner):
        reads = 0

        def __call__(
            self, argv: Sequence[str], cwd: Path | None, *, timeout: float | None = None
        ) -> CommandResult:
            if list(argv[:3]) == ["gh", "pr", "view"] and "body" in " ".join(argv):
                self.reads += 1
                if self.reads > good_reads:
                    vars(self).update(changed)
            return super().__call__(argv, cwd, timeout=timeout)

    runner = Replacing()
    request = _request(run_dir, sealed_run=(INTEGRATION, digests[0], digests[1]))
    outcome = deliver_run(request, runner=runner, clock=_clock)
    reason = "ready_unproven" if readied else "delivery_record_mismatch"
    assert (outcome.status, outcome.reason) == (DeliverStatus.FAILED, reason)
    assert (["gh", "pr", "ready"] in [call[:3] for call in runner.calls]) == readied
    assert not (run_dir / DELIVERY_FILE).exists()


@pytest.mark.parametrize("changed", [{}, {"head": "b" * 40}, {"is_draft": True}])
def test_a_sealed_ready_delivery_is_reported_only_while_github_shows_it(
    tmp_path: Path, changed: dict[str, Any]
) -> None:
    run_dir = _make_run(tmp_path)
    digests = ["sha256:" + _sha(run_dir / name) for name in ("receipt.json", "events.jsonl")]
    runner = ReadyGhRunner()
    request = _request(run_dir, sealed_run=(INTEGRATION, digests[0], digests[1]))
    first = deliver_run(request, runner=runner, clock=_clock)
    assert (first.status, first.ready) == (DeliverStatus.DELIVERED, True)
    vars(runner).update(changed)
    again = deliver_run(request, runner=runner, clock=_clock)
    if not changed:
        assert again.status is DeliverStatus.ALREADY_DELIVERED
        return
    assert (again.status, again.reason) == (DeliverStatus.FAILED, "delivery_record_mismatch")


@pytest.mark.parametrize(
    "changed",
    [{}, {"body": "replaced"}, {"head": "b" * 40}, {"is_draft": True}, {"state": "CLOSED"}],
)
def test_a_ready_pull_request_changed_during_revalidation_is_not_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: dict[str, Any]
) -> None:
    from verdict.orchestration import deliver_service as _ds

    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "vh"))
    run_dir = _make_run(tmp_path)
    digests = ["sha256:" + _sha(run_dir / name) for name in ("receipt.json", "events.jsonl")]
    _seed_pending_record(run_dir)
    runner = ReadyGhRunner(body=_digest_body(*digests))
    runner.is_draft = False
    original = _ds.revalidate_head

    def change_meanwhile(*args: Any, **kwargs: Any) -> Any:
        result = original(*args, **kwargs)
        assert result[0].passed
        for name, value in changed.items():
            if name == "state":
                runner.snapshot_overrides[name] = value
            else:
                setattr(runner, name, value)
        return result

    monkeypatch.setattr(_ds, "revalidate_head", change_meanwhile)
    request = _request(run_dir, sealed_run=(INTEGRATION, digests[0], digests[1]))
    outcome = deliver_run(request, runner=runner, reviewer=_RecordingReviewer(), clock=_clock)
    if not changed:
        assert (outcome.status, outcome.ready) == (DeliverStatus.ADOPTED_READY, True)
        return
    assert (outcome.status, outcome.reason) == (DeliverStatus.FAILED, "ready_unproven")
    assert not (run_dir / DELIVERY_FILE).exists()
    assert not (run_dir / _ds.EVIDENCE_FILE).exists()


@pytest.mark.parametrize("ready", [True, False])
@pytest.mark.parametrize(
    "changed",
    [
        "",
        "body",
        "head",
        "draft",
        "closed",
        "unreadable",
        "record_url",
        "record_commit",
        "missing",
        "seal",
        "repository",
        "log",
    ],
)
def test_a_recorded_delivery_is_shown_live_only_while_github_agrees(
    tmp_path: Path, ready: bool, changed: str
) -> None:
    from verdict.orchestration.deliver_service import delivery_shown_live

    run_dir = _make_run(tmp_path)
    digests = ["sha256:" + _sha(run_dir / name) for name in ("receipt.json", "events.jsonl")]
    seal = (INTEGRATION, digests[0], digests[1])
    runner = ReadyGhRunner()
    request = _request(run_dir, sealed_run=seal, repository=runner.repo_slug, run_ready_gate=ready)
    first = deliver_run(request, runner=runner, clock=_clock)
    assert (first.status, first.ready) == (DeliverStatus.DELIVERED, ready)
    record = read_delivery_record(run_dir)
    assert record is not None
    if changed == "body":
        runner.body = "replaced"
    elif changed == "head":
        runner.head = "b" * 40
    elif changed == "draft":
        runner.is_draft = not runner.is_draft
    elif changed == "closed":
        runner.snapshot_overrides["state"] = "CLOSED"
    elif changed == "unreadable":
        runner.handlers[("gh", "pr", "view")] = CommandResult(1, "", "no answer")
    elif changed == "record_url":
        write_delivery_record(run_dir, replace(record, pr_url=PR_URL + "0"))
    elif changed == "record_commit":
        write_delivery_record(run_dir, replace(record, integration_commit="b" * 40))
    elif changed == "missing":
        for name in (DELIVERY_FILE, DELIVERY_DIGEST_FILE):
            (run_dir / name).unlink()
    elif changed == "seal":
        request = replace(request, sealed_run=("b" * 40, digests[0], digests[1]))
    elif changed == "repository":
        request = replace(request, repository="acme/other")
    elif changed == "log":
        EventLog(run_dir / "events.jsonl").emit("run_started", run_id="run-1")
    runner.calls.clear()
    before = {path.name: path.read_bytes() for path in run_dir.iterdir() if path.is_file()}
    assert delivery_shown_live(request, runner=runner) == (None if changed else record)
    assert all(call[:3] == ["gh", "pr", "view"] for call in runner.calls)
    assert before == {p.name: p.read_bytes() for p in run_dir.iterdir() if p.is_file()}


@pytest.mark.parametrize(
    ("proof", "shown"),
    [
        ("current", True),
        ("other-head", False),
        ("changed", False),
        ("missing", False),
        ("damaged", False),
        ("unbound", False),
    ],
)
def test_a_ready_record_covers_only_the_head_its_evidence_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, proof: str, shown: bool
) -> None:
    """The repair lineage and the pull request moved on together, but the evidence may not have."""
    from verdict.orchestration import deliver_service as _ds

    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "vh"))
    run_dir = _make_run(tmp_path)
    digests = ["sha256:" + _sha(run_dir / name) for name in ("receipt.json", "events.jsonl")]
    runner = ReadyGhRunner()
    request = _request(
        run_dir, sealed_run=(INTEGRATION, digests[0], digests[1]), repository=runner.repo_slug
    )
    assert deliver_run(request, runner=runner, clock=_clock).ready is True
    record = read_delivery_record(run_dir)
    assert record is not None and record.ready_evidence_digest == ""
    assert _ds.delivery_shown_live(request, runner=runner) == record

    repaired = "b" * 40
    row = {"head": repaired, "parent": INTEGRATION, "origin": "loop_fix"}
    row |= {"tree_digest": "t", "attempt": 1, "state": "observed"}
    _write_ci_repair_file(run_dir, [row])
    runner.head = repaired
    if proof != "unbound":
        path = _seed_ready_evidence(
            run_dir, head_sha=INTEGRATION if proof == "other-head" else repaired
        )
        evidence = _ds.read_ready_evidence(run_dir)
        digest = _ds._digest(json.dumps(evidence, sort_keys=True).encode())
        write_delivery_record(run_dir, replace(record, ready_evidence_digest=digest))
        if proof == "changed":
            _seed_ready_evidence(run_dir, head_sha=repaired, ci_polls=7)
        elif proof == "missing":
            path.unlink()
        elif proof == "damaged":
            path.write_text("{")
    live = _ds.delivery_shown_live(request, runner=runner)
    assert (live is not None) == shown
    again = deliver_run(request, runner=runner, clock=_clock)
    if shown:
        assert again.status is DeliverStatus.ALREADY_DELIVERED
        return
    assert (again.status, again.reason) == (DeliverStatus.FAILED, "delivery_record_mismatch")


@pytest.mark.parametrize("finished", ["pending", "draft", "ready"])
def test_a_sealed_retry_checks_the_draft_an_unsealed_delivery_adopted(
    tmp_path: Path, finished: str
) -> None:
    """An unsealed delivery records the current digests without reading the description."""
    from verdict.orchestration import deliver_service

    run_dir = _make_run(tmp_path)
    digests = ["sha256:" + _sha(run_dir / name) for name in ("receipt.json", "events.jsonl")]
    body = _digest_body(*digests, damage="receipt")
    runner = ReadyGhRunner(body=body)
    row = {"number": 77, "url": PR_URL, "isDraft": True, "headRefOid": INTEGRATION}
    row |= {"headRepository": {"nameWithOwner": runner.repo_slug}, "baseRefName": "main"}
    row |= {"headRefName": BRANCH, "state": "OPEN", "body": body}
    runner.handlers[("gh", "pr", "list")] = CommandResult(0, json.dumps([row]))
    pending: list[bytes] = []
    original = deliver_service._write_delivery_pending

    def keep(directory: Path, record: Any) -> Path:
        path = original(directory, record)
        pending.append(path.read_bytes())
        return path

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(deliver_service, "_write_delivery_pending", keep)
        unsealed = _request(run_dir, run_ready_gate=finished == "ready")
        first = deliver_run(unsealed, runner=runner, clock=_clock)
    assert (first.status, first.ready) == (DeliverStatus.DELIVERED, finished == "ready")
    runner.calls.clear()
    if finished == "pending":  # The owner died before the finished record was written.
        for name in (DELIVERY_FILE, DELIVERY_DIGEST_FILE):
            (run_dir / name).unlink()
        (run_dir / PENDING_FILE).write_bytes(pending[-1])
    request = _request(run_dir, sealed_run=(INTEGRATION, digests[0], digests[1]))
    outcome = deliver_run(request, runner=runner, clock=_clock)
    assert (outcome.status, outcome.reason) == (DeliverStatus.FAILED, "delivery_record_mismatch")
    assert ["gh", "pr", "ready"] not in [call[:3] for call in runner.calls]


def test_a_log_the_receipt_cannot_be_rebuilt_from_is_refused(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    EventLog(run_dir / "events.jsonl").emit("pack_withdraw", item_ids=7)
    outcome = deliver_run(_request(run_dir), runner=FakeRunner(), clock=_clock)
    assert (outcome.status, outcome.reason) == (DeliverStatus.REFUSED, "receipt_invalid")


@pytest.mark.parametrize("damage", ["", *DAMAGED_BODIES])
def test_a_draft_known_only_by_its_marker_must_describe_the_sealed_run(
    tmp_path: Path, damage: str
) -> None:
    run_dir = _make_run(tmp_path)
    (run_dir / "pr-create.intent").write_text("ab" * 16, encoding="ascii")
    digests = ["sha256:" + _sha(run_dir / name) for name in ("receipt.json", "events.jsonl")]
    marker = f"<!-- verdict-create:{'ab' * 16} -->"
    body = _digest_body(*digests, damage=damage) + "\r\n" + marker
    runner = ReadyGhRunner(body=body)
    row = {"number": 77, "url": PR_URL, "state": "OPEN", "isDraft": True}
    row |= {"headRefOid": INTEGRATION, "body": body}
    runner.handlers[("gh", "pr", "list")] = CommandResult(0, json.dumps([row]))
    request = _request(
        run_dir, sealed_run=(INTEGRATION, digests[0], digests[1]), run_ready_gate=False
    )
    outcome = deliver_run(request, runner=runner, clock=_clock)
    if not damage:
        assert outcome.status is DeliverStatus.DELIVERED
        return
    assert (outcome.status, outcome.reason) == (DeliverStatus.FAILED, "delivery_record_mismatch")
    assert not (run_dir / DELIVERY_FILE).exists()
    assert not (run_dir / PENDING_FILE).exists()


@pytest.mark.parametrize("damage", ["", *DAMAGED_BODIES])
def test_a_reused_draft_must_describe_the_sealed_run(tmp_path: Path, damage: str) -> None:
    run_dir = _make_run(tmp_path)
    digests = ["sha256:" + _sha(run_dir / name) for name in ("receipt.json", "events.jsonl")]
    body = _digest_body(*digests, damage=damage)
    runner = ReadyGhRunner(body=body)
    row = {"number": 77, "url": PR_URL, "isDraft": True, "headRefOid": INTEGRATION}
    row |= {"headRepository": {"nameWithOwner": runner.repo_slug}, "baseRefName": "main"}
    row |= {"headRefName": BRANCH, "state": "OPEN", "body": body}
    runner.handlers[("gh", "pr", "list")] = CommandResult(0, json.dumps([row]))
    request = _request(
        run_dir, sealed_run=(INTEGRATION, digests[0], digests[1]), run_ready_gate=False
    )
    outcome = deliver_run(request, runner=runner, clock=_clock)
    assert not outcome.created
    if not damage:
        assert outcome.status is DeliverStatus.DELIVERED
        return
    assert (outcome.status, outcome.reason) == (DeliverStatus.REFUSED, "delivery_record_mismatch")
    assert not (run_dir / DELIVERY_FILE).exists()
    assert not (run_dir / PENDING_FILE).exists()


@pytest.mark.parametrize("sealed", [False, True])
def test_successful_deliver_returns_url_and_writes_record(tmp_path: Path, sealed: bool) -> None:
    run_dir = _make_run(tmp_path)
    runner = ReadyGhRunner() if sealed else FakeRunner()
    digests = ["sha256:" + _sha(run_dir / name) for name in ("receipt.json", "events.jsonl")]
    seal = (INTEGRATION, digests[0], digests[1]) if sealed else None
    outcome = deliver_run(_request(run_dir, sealed_run=seal), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.DELIVERED
    assert outcome.pr_url == PR_URL
    assert outcome.branch == BRANCH
    assert outcome.created
    assert outcome.delivered_at == "2026-11-26T12:00:00Z"
    assert len(runner.mutating) == 2
    lease = f"--force-with-lease=refs/heads/{BRANCH}:"  # create-only: the branch must not exist
    assert ["git", "push", lease, "origin", f"{INTEGRATION}:refs/heads/{BRANCH}"] in runner.calls

    record = read_delivery_record(run_dir)
    assert record is not None
    assert record.pr_url == PR_URL
    assert record.branch == BRANCH
    assert record.delivered_at == "2026-11-26T12:00:00Z"
    assert record.run_id == "run-1"
    assert record.issue_number == 1269
    assert outcome.record_path == run_dir / DELIVERY_FILE
    digest = (run_dir / DELIVERY_DIGEST_FILE).read_text().strip()
    assert digest == "sha256:" + _sha(run_dir / DELIVERY_FILE)


def test_lost_create_response_does_not_create_again(tmp_path: Path) -> None:
    request = _request(_make_run(tmp_path))
    remote_prs: list[str] = []

    class LostResponse(FakeRunner):
        def __call__(
            self, argv: Sequence[str], cwd: Path | None, *, timeout: float | None = None
        ) -> CommandResult:
            if list(argv[:3]) == ["gh", "pr", "create"]:
                remote_prs.append(PR_URL)  # GitHub applied the effect before the response was lost.
                return CommandResult(124, "", "response timed out")
            return super().__call__(argv, cwd)

    first = deliver_run(request, runner=LostResponse(), clock=_clock)
    second = deliver_run(request, runner=LostResponse(), clock=_clock)
    assert remote_prs == [PR_URL]
    assert first.reason == second.reason == "creation_unconfirmed"
    assert not second.ok and not (request.run_dir / DELIVERY_FILE).exists()


def test_crash_after_reservation_before_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.orchestration import deliver_publish

    request = _request(_make_run(tmp_path))

    def crash(*args: Any, **kwargs: Any) -> None:
        raise SystemExit("stopped before send")

    with monkeypatch.context() as patch:
        patch.setattr(deliver_publish, "create_draft_pr", crash)
        with pytest.raises(SystemExit, match="before send"):
            deliver_run(request, runner=FakeRunner())
    retry = FakeRunner()
    assert deliver_run(request, runner=retry).reason == "creation_unconfirmed"
    assert not retry.mutating


def test_resume_recovers_only_linked_draft(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    request = _request(run_dir)
    captured: list[str] = []

    class LostResponse(FakeRunner):
        def __call__(
            self, argv: Sequence[str], cwd: Path | None, *, timeout: float | None = None
        ) -> CommandResult:
            if list(argv[:3]) == ["gh", "pr", "create"]:
                captured.append(Path(argv[argv.index("--body-file") + 1]).read_text())
                return CommandResult(1, "", "lost response")
            return super().__call__(argv, cwd, timeout=timeout)

    assert deliver_run(request, runner=LostResponse()).reason == "creation_unconfirmed"
    row = dict(url=PR_URL, state="OPEN", isDraft=True, headRefOid=INTEGRATION, body="unrelated")
    linked = dict(row, body=captured[0])

    def make_linked_runner(
        candidate: dict[str, Any], all_rows: list[dict[str, Any]]
    ) -> ReadyGhRunner:
        class _LinkedRunner(ReadyGhRunner):
            def __call__(
                self, argv: Any, cwd: Any, *, timeout: float | None = None
            ) -> CommandResult:
                call = list(argv)
                if call[:3] == ["gh", "pr", "view"]:
                    payload = {
                        "number": 77,
                        "url": candidate["url"],
                        "state": "OPEN",
                        "isDraft": self.is_draft,
                        "headRefOid": candidate["headRefOid"],
                        "baseRefName": "main",
                        "headRefName": BRANCH,
                        "headRepository": {"nameWithOwner": self.repo_slug},
                        "body": candidate["body"],
                    }
                    return CommandResult(0, json.dumps(payload))
                return super().__call__(argv, cwd, timeout=timeout)

        return _LinkedRunner(
            handlers={("gh", "pr", "list"): CommandResult(0, json.dumps(all_rows))}
        )

    for rows, expected in [
        ([row], False),
        ([linked, dict(linked, state="CLOSED")], False),
        ([row] * 99 + [linked], False),  # lookup cap reached: uniqueness is unknown
        ([row, linked], True),
    ]:
        candidate = next(
            (
                r
                for r in rows
                if r.get("url") == PR_URL and "<!-- verdict-create:" in r.get("body", "")
            ),
            row,
        )
        runner = make_linked_runner(candidate, rows)
        outcome = deliver_run(request, runner=runner)
        assert outcome.ok is expected
        assert not any(c[:3] == ["gh", "pr", "create"] for c in runner.calls)
        if expected:
            assert outcome.pr_url == PR_URL and not outcome.created
        else:
            assert outcome.reason == "creation_unconfirmed"


def test_second_deliver_is_idempotent(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    first = deliver_run(_request(run_dir), runner=ReadyGhRunner(), clock=_clock)
    second_runner = FakeRunner()
    second = deliver_run(
        _request(run_dir),
        runner=second_runner,
        clock=lambda: datetime(2030, 1, 1, tzinfo=timezone.utc),
    )
    assert second.status is DeliverStatus.ALREADY_DELIVERED
    assert second.ok
    assert second.pr_url == first.pr_url == PR_URL
    assert second.delivered_at == first.delivered_at
    assert second_runner.calls == []


def test_publisher_error_fails_without_record(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    runner = FakeRunner(
        handlers={("git", "push"): CommandResult(1, "", "remote: rejected by vgate")}
    )
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.FAILED
    assert outcome.reason == "push_failed"
    assert not outcome.ok
    assert "vgate" in outcome.message
    assert not (run_dir / DELIVERY_FILE).exists()
    assert not (run_dir / DELIVERY_DIGEST_FILE).exists()


def _assert_worktree_refused(run_dir: Path, outcome: DeliverOutcome, runner: FakeRunner) -> None:
    assert outcome.status is DeliverStatus.FAILED
    assert outcome.reason == "worktree_not_at_integration_commit"
    assert not outcome.ok
    assert outcome.title
    assert outcome.body
    assert not any(c[:2] == ["git", "push"] for c in runner.calls)
    assert not any(c[:3] == ["gh", "pr", "create"] for c in runner.calls)
    assert runner.mutating == []
    assert not (run_dir / DELIVERY_FILE).exists()
    assert not (run_dir / DELIVERY_DIGEST_FILE).exists()


def test_worktree_at_another_commit_fails_without_push_pr_or_record(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    runner = FakeRunner(handlers={("git", "rev-parse", "HEAD"): CommandResult(0, "f" * 40 + "\n")})
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    _assert_worktree_refused(run_dir, outcome, runner)


def test_dirty_worktree_fails_without_push_pr_or_record(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    runner = FakeRunner(
        handlers={("git", "status", "--porcelain"): CommandResult(0, " M verdict/a.py\n")}
    )
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    _assert_worktree_refused(run_dir, outcome, runner)


def test_worktree_check_commands_come_before_the_push(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    runner = FakeRunner()
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.DELIVERED
    head = runner.calls.index(["git", "rev-parse", "HEAD"])
    status = next(
        i for i, c in enumerate(runner.calls) if c[:3] == ["git", "status", "--porcelain"]
    )
    push = next(i for i, c in enumerate(runner.calls) if c[:2] == ["git", "push"])
    assert head < status < push


def test_unauthenticated_gh_fails_with_publisher_reason(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    runner = FakeRunner(handlers={("gh", "auth", "status"): CommandResult(1, "", "not logged in")})
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.FAILED
    assert outcome.reason == "gh_unauthenticated"
    assert runner.mutating == []
    assert not (run_dir / DELIVERY_FILE).exists()


def test_failure_before_create_can_be_retried(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    bad = FakeRunner(handlers={("gh", "pr", "list"): CommandResult(1, "", "boom")})
    assert deliver_run(_request(run_dir), runner=bad, clock=_clock).status is DeliverStatus.FAILED
    good = deliver_run(_request(run_dir), runner=FakeRunner(), clock=_clock)
    assert good.status is DeliverStatus.DELIVERED


def test_receipt_and_events_are_byte_identical(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    before = {n: (run_dir / n).read_bytes() for n in ("events.jsonl", "receipt.json")}
    deliver_run(_request(run_dir, dry_run=True), runner=FakeRunner(), clock=_clock)
    deliver_run(_request(run_dir), runner=FakeRunner(), clock=_clock)
    deliver_run(_request(run_dir), runner=FakeRunner(), clock=_clock)
    after = {n: (run_dir / n).read_bytes() for n in before}
    assert before == after


def test_delivered_run_still_verifies_receipt(tmp_path: Path) -> None:
    from verdict.orchestration.receipt import verify_run_receipt

    run_dir = _make_run(tmp_path)
    deliver_run(_request(run_dir), runner=FakeRunner(), clock=_clock)
    assert verify_run_receipt(run_dir, repair=False) == []


def test_tampered_delivery_record_fails_closed(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    deliver_run(_request(run_dir), runner=FakeRunner(), clock=_clock)
    path = run_dir / DELIVERY_FILE
    path.write_text(path.read_text().replace(PR_URL, "https://example.com/pull/1"))
    runner = FakeRunner()
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.FAILED
    assert outcome.reason == "delivery_record_invalid"
    assert runner.calls == []


def test_record_for_another_issue_is_a_mismatch(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    deliver_run(_request(run_dir), runner=FakeRunner(), clock=_clock)
    runner = FakeRunner()
    other = DeliverRunRequest(run_dir=run_dir, issue_number=5, issue_title="x")
    outcome = deliver_run(other, runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.FAILED
    assert outcome.reason == "delivery_record_mismatch"
    assert outcome.pr_url == PR_URL
    assert runner.calls == []


def test_record_write_failure_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from verdict.orchestration import deliver_service

    def boom(run_dir: Path, record: object) -> Path:
        raise OSError("disk full")

    monkeypatch.setattr(deliver_service, "write_delivery_record", boom)
    run_dir = _make_run(tmp_path)
    outcome = deliver_run(_request(run_dir), runner=FakeRunner(), clock=_clock)
    assert outcome.status is DeliverStatus.FAILED
    assert outcome.reason == "record_write_failed"
    assert outcome.pr_url == PR_URL


def test_to_dict_is_json_serializable_for_every_status(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    outcomes: list[DeliverOutcome] = [
        deliver_run(_request(run_dir, dry_run=True), runner=FakeRunner(), clock=_clock),
        deliver_run(_request(run_dir), runner=ReadyGhRunner(), clock=_clock),
        deliver_run(_request(run_dir), runner=FakeRunner(), clock=_clock),
        deliver_run(_request(tmp_path / "missing"), runner=FakeRunner(), clock=_clock),
    ]
    statuses = [json.loads(json.dumps(o.to_dict()))["status"] for o in outcomes]
    assert statuses == ["dry_run", "delivered", "already_delivered", "refused"]
    delivered = outcomes[1].to_dict()
    assert delivered["pr_url"] == PR_URL
    assert delivered["record_path"] == str(run_dir / DELIVERY_FILE)
    assert delivered["ok"] is True


def test_default_runner_is_used_when_none_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.orchestration import deliver_service

    seen = FakeRunner()
    monkeypatch.setattr(deliver_service, "run_command", seen)
    run_dir = _make_run(tmp_path)
    push_dir = tmp_path / "pushdir"
    push_dir.mkdir()
    outcome = deliver_run(
        _request(run_dir, repo_dir=push_dir), clock=_clock, holder_scan=lambda _p: False
    )
    assert outcome.status is DeliverStatus.DELIVERED
    assert seen.calls
    # only the push carries the push timeout; every other command keeps the runner's default
    pushes = [t for c, t in zip(seen.calls, seen.timeouts, strict=True) if c[:2] == ["git", "push"]]
    assert pushes == [DEFAULT_PUSH_TIMEOUT_S]
    assert all(
        t is None
        for c, t in zip(seen.calls, seen.timeouts, strict=True)
        if c[:2] != ["git", "push"]
    )


# --- F10: a stored record is bound to this run, not only to the issue number --------------


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("run_id", "run-from-somewhere-else"),
        ("integration_commit", "f" * 40),
        ("receipt_digest", "sha256:" + "0" * 64),
        ("events_digest", "sha256:" + "1" * 64),
        ("receipt_digest", ""),  # an old or hand-made record that carries no digest
    ],
)
def test_record_copied_from_another_run_of_the_same_issue_is_a_mismatch(
    tmp_path: Path, field: str, value: str
) -> None:
    run_dir = _make_run(tmp_path)
    deliver_run(_request(run_dir), runner=FakeRunner(), clock=_clock)
    record = read_delivery_record(run_dir)
    assert record is not None
    # a perfectly valid json + digest pair, for the right issue, but not for this run
    write_delivery_record(run_dir, replace(record, **{field: value}))
    runner = FakeRunner()
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.FAILED
    assert not outcome.ok
    assert outcome.reason == "delivery_record_mismatch"
    assert field in outcome.message
    assert outcome.pr_url == PR_URL
    assert runner.calls == []


def test_record_that_matches_this_run_is_still_already_delivered(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    deliver_run(_request(run_dir), runner=ReadyGhRunner(), clock=_clock)
    runner = FakeRunner()
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.ALREADY_DELIVERED
    assert runner.calls == []


# --- F1: the library entry refuses a deadline that is not a finite positive number ---------


@pytest.mark.parametrize("deadline", [math.nan, math.inf, -math.inf, 0.0, -5.0])
@pytest.mark.parametrize("dry_run", [False, True])
def test_unbounded_or_zero_ci_deadline_is_refused_before_any_command(
    tmp_path: Path, deadline: float, dry_run: bool
) -> None:
    run_dir = _make_run(tmp_path)
    runner = FakeRunner()
    outcome = deliver_run(
        _request(run_dir, ci_deadline_s=deadline, dry_run=dry_run), runner=runner, clock=_clock
    )
    assert outcome.status is DeliverStatus.REFUSED
    assert outcome.reason == "invalid_request"
    assert "deadline" in outcome.message
    assert runner.calls == []
    assert not (run_dir / DELIVERY_FILE).exists()


# --- F4: an open pull request that is already ready is never reused as a draft -------------


def test_open_pr_that_is_already_ready_fails_with_pr_not_draft_and_is_not_recorded(
    tmp_path: Path,
) -> None:
    run_dir = _make_run(tmp_path)
    ready_pr = json.dumps([{"number": 3, "url": PR_URL, "isDraft": False}])
    runner = FakeRunner(handlers={("gh", "pr", "list"): CommandResult(0, ready_pr)})
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.FAILED
    assert outcome.reason == "pr_not_draft"
    assert outcome.ready is False
    assert not (run_dir / DELIVERY_FILE).exists()  # nothing claims ready=False for a ready PR
    assert not (run_dir / DELIVERY_DIGEST_FILE).exists()
    assert not any(c[:3] == ["gh", "pr", "ready"] or c[:2] == ["gh", "api"] for c in runner.calls)
    assert not any(c[:3] == ["gh", "pr", "create"] for c in runner.calls)


def test_ready_pr_without_record_is_adopted(tmp_path: Path) -> None:
    """Interrupted ready PR correlated by pending identity + exact evidence is adopted (D5)."""
    from verdict.orchestration import deliver_service as _ds

    run_dir = _make_run(tmp_path)
    runner = ReadyGhRunner()
    runner.is_draft = False
    # Seed verified run-bound pending identity via helper.
    plan = _ds.plan_delivery(_request(run_dir))
    assert isinstance(plan, _ds.DeliverPlan)
    _ds._write_delivery_pending(
        run_dir,
        _ds._DeliveryPending(
            run_id=plan.run_id,
            issue_number=plan.issue_number,
            repository=runner.repo_slug,
            pr_url=PR_URL,
            branch=plan.head_branch,
            base_branch=plan.base_branch,
            integration_commit=plan.integration_commit,
            receipt_digest=plan.receipt_digest,
            events_digest=plan.events_digest,
            head_sha=INTEGRATION,
            created=True,
            created_at="2026-11-26T12:00:00Z",
        ),
    )
    _ds._write_delivery_evidence(
        run_dir,
        _ds._DeliveryEvidence(
            repository=runner.repo_slug,
            pr_url=PR_URL,
            head_sha=INTEGRATION,
            reviewer_route="gm/gemini-3",
            reviewer_family="google",
            review_status="PASS",
            review_digest="sha256:" + "1" * 64,
            checks=({"name": "ci", "status": "completed", "conclusion": "success"},),
            collected_at="2026-11-26T12:00:00Z",
            ci_polls=1,
        ),
    )
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.ADOPTED_READY
    assert outcome.ok and outcome.ready is True
    assert outcome.ready_reason == "adopted_ready"
    assert outcome.evidence == "recorded"
    record = read_delivery_record(run_dir)
    assert record is not None and record.ready is True and record.evidence == "recorded"
    assert not (run_dir / _ds.PENDING_FILE).exists()
    assert not (run_dir / _ds.EVIDENCE_FILE).exists()
    assert not any(c[:3] == ["gh", "pr", "ready"] for c in runner.calls)
    assert not any(c[:3] == ["gh", "pr", "create"] for c in runner.calls)


def test_push_from_keeps_the_checkout_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    root = tmp_path / "explicit"
    root.mkdir()
    for args in (
        ["init", "-q", "-b", "main"],
        ["config", "user.email", "t@example.org"],
        ["config", "user.name", "t"],
    ):
        subprocess.run(["git", "-C", str(root), *args], check=True)
    (root / "a.txt").write_text("one\n")
    subprocess.run(["git", "-C", str(root), "add", "a.txt"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "one"], check=True)
    subprocess.run(
        ["git", "-C", str(root), "remote", "add", "origin", "https://github.com/acme/repo.git"],
        check=True,
    )
    # Separate linked worktree (isolated from origin_root and cwd) dirtied with untracked file.
    wt_sep = tmp_path / "separate-wt"
    subprocess.run(
        ["git", "-C", str(root), "worktree", "add", "--detach", str(wt_sep), "HEAD"],
        check=True,
        capture_output=True,
    )
    (wt_sep / "dirty.txt").write_text("dirty\n")
    run_dir = _make_run(tmp_path)
    home = tmp_path / "vh"
    monkeypatch.setenv("VERDICT_HOME", str(home))

    # Separate clean worktree at wrong commit / dirty -> worktree_not_at_integration_commit
    outcome = deliver_run(
        _request(
            run_dir, repo_dir=wt_sep, repo_root=root, manual_unbound=True, run_ready_gate=False
        ),
        runner=None,
        clock=_clock,
    )
    assert outcome.status is DeliverStatus.FAILED, outcome
    assert outcome.reason == "worktree_not_at_integration_commit", outcome
    assert not (run_dir / DELIVERY_FILE).exists()
    assert (wt_sep / "dirty.txt").is_file()

    # Protected main checkout itself and symlink alias -> push_worktree_not_isolated before gate/push
    monkeypatch.chdir(tmp_path)  # cwd outside protected root
    for target in (root,):
        out2 = deliver_run(
            _request(
                run_dir, repo_dir=target, repo_root=root, manual_unbound=True, run_ready_gate=False
            ),
            runner=FakeRunner(),
            clock=_clock,
        )
        assert out2.reason == "push_worktree_not_isolated", out2
    link = tmp_path / "alias-link"
    link.symlink_to(wt_sep, target_is_directory=True)
    out3 = deliver_run(
        _request(run_dir, repo_dir=link, repo_root=root, manual_unbound=True, run_ready_gate=False),
        runner=FakeRunner(),
        clock=_clock,
    )
    assert out3.reason == "push_worktree_not_isolated", out3


def test_run_directory_outside_a_checkout_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    root = tmp_path / "src-checkout"
    root.mkdir()
    for args in (
        ["init", "-q"],
        ["config", "user.email", "t@example.org"],
        ["config", "user.name", "t"],
    ):
        subprocess.run(["git", "-C", str(root), *args], check=True)
    (root / "a.txt").write_text("one\n")
    subprocess.run(["git", "-C", str(root), "add", "a.txt"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "one"], check=True)
    sha = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    subprocess.run(
        ["git", "-C", str(root), "remote", "add", "origin", "https://github.com/acme/repo.git"],
        check=True,
    )
    outside = tmp_path / "outside-runs"
    outside.mkdir()
    monkeypatch.chdir(tmp_path)
    run_dir = _make_run(outside)
    events = run_dir / "events.jsonl"
    events.write_text(events.read_text().replace(INTEGRATION, sha))
    from verdict.orchestration.receipt import write_run_receipt as _wr

    _wr(run_dir)
    home = tmp_path / "vh2"
    monkeypatch.setenv("VERDICT_HOME", str(home))

    refs: dict[str, str] = {}

    class LocalGitRunner:
        def __init__(self) -> None:
            self.calls: list[list[str]] = []

        def __call__(self, argv, cwd, *, timeout=None):
            self.calls.append(list(argv))
            if "push" in argv[:5] and argv[0] == "git":
                spec = argv[-1]
                if ":" in spec:
                    local, rr = spec.split(":", 1)
                    refs[rr] = local.lstrip("+")
                return CommandResult(0, "")
            if "ls-remote" in argv[:5] and argv[0] == "git":
                ref_arg = next((a for a in reversed(argv) if a.startswith("refs/heads/")), "")
                sha = refs.get(ref_arg, "")
                return CommandResult(0, f"{sha}\t{ref_arg}\n" if sha else "")
            if argv and argv[0] == "gh":
                if argv[:3] == ["gh", "pr", "list"]:
                    return CommandResult(0, "[]")
                if argv[:3] == ["gh", "pr", "create"]:
                    return CommandResult(0, "https://github.com/acme/repo/pull/9\n")
                return CommandResult(0, "{}")
            proc = subprocess.run(list(argv), cwd=cwd, capture_output=True, text=True, check=False)
            return CommandResult(proc.returncode, proc.stdout, proc.stderr)

    runner = LocalGitRunner()
    outcome = deliver_run(
        DeliverRunRequest(
            run_dir=run_dir,
            issue_number=1269,
            issue_title="outside",
            manual_unbound=True,
            repo_root=root,
            run_ready_gate=False,
        ),
        runner=runner,
        clock=_clock,
        holder_scan=lambda _p: False,
    )
    assert outcome.status is DeliverStatus.DELIVERED, outcome
    record = read_delivery_record(run_dir)
    assert record is not None and record.repository == "acme/repo"
    assert record.binding == "manual_unbound"
    status_out = subprocess.run(
        ["git", "-C", str(root), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert status_out == ""
    assert not (root / ".verdict").exists()


def _origin_repo(tmp_path: Path, name: str, url: str) -> Path:
    import subprocess

    r = tmp_path / name
    r.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    subprocess.run(["git", "-C", str(r), "config", "user.email", "t@e.org"], check=True)
    subprocess.run(["git", "-C", str(r), "config", "user.name", "t"], check=True)
    (r / "f").write_text("x")
    subprocess.run(["git", "-C", str(r), "add", "f"], check=True)
    subprocess.run(["git", "-C", str(r), "commit", "-qm", "i"], check=True)
    subprocess.run(["git", "-C", str(r), "remote", "add", "origin", url], check=True)
    return r


def test_repository_changed_between_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_a = _origin_repo(tmp_path, "repo-a", "https://github.com/acme/repo.git")
    repo_b = _origin_repo(tmp_path, "repo-b", "https://github.com/other/repo.git")
    # Align run integration commit to repo_a HEAD sha
    import subprocess as _sp

    from verdict.orchestration.receipt import write_run_receipt as _wr

    sha_a = _sp.run(
        ["git", "-C", str(repo_a), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    run_dir = _make_run(tmp_path)
    (run_dir / "events.jsonl").write_text(
        (run_dir / "events.jsonl").read_text().replace(INTEGRATION, sha_a)
    )
    _wr(run_dir)

    # Fake runner returns repo_a sha for HEAD checks and origin for get-url
    def make_run(sha_val: str, origin_url: str) -> Any:
        class _R(FakeRunner):
            def __call__(
                self, argv: Any, cwd: Path | None, *, timeout: float | None = None
            ) -> CommandResult:
                if list(argv[:3]) == ["git", "remote", "get-url"] or "get-url" in list(argv)[:6]:
                    return CommandResult(0, origin_url + "\n")
                if list(argv) == ["git", "rev-parse", "HEAD"]:
                    return CommandResult(0, sha_val + "\n")
                return super().__call__(argv, cwd, timeout=timeout)

        return _R()

    home = tmp_path / "vh"
    monkeypatch.setenv("VERDICT_HOME", str(home))
    first = deliver_run(
        _request(run_dir, repo_root=repo_a, manual_unbound=True, run_ready_gate=False),
        runner=make_run(sha_a, "https://github.com/acme/repo.git"),
        clock=_clock,
    )
    assert first.status is DeliverStatus.DELIVERED, first
    # Second attempt: origin changed to another repository (request repository omitted)
    second = deliver_run(
        _request(run_dir, repo_root=repo_b, manual_unbound=True, run_ready_gate=False),
        runner=make_run(sha_a, "https://github.com/other/repo.git"),
        clock=_clock,
    )
    assert second.reason == "delivery_record_mismatch", second
    assert second.status is not DeliverStatus.DELIVERED


def test_initial_validation_mismatch_is_run_repository_mismatch_never_origin_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    repo = tmp_path / "realrepo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "remote",
            "add",
            "origin",
            "https://github.com/OriginOwner/OriginRepo.git",
        ],
        check=True,
    )
    run_dir = _make_run(tmp_path)
    outcome = deliver_run(
        _request(run_dir, repo_root=repo, repository="OtherOwner/OtherRepo", manual_unbound=True),
        runner=FakeRunner(),
        clock=_clock,
    )
    assert outcome.reason == "run_repository_mismatch", outcome
    assert outcome.reason != "origin_changed"


def test_stored_record_mismatch_is_delivery_record_mismatch_never_origin_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_a = _origin_repo(tmp_path, "st-a", "https://github.com/acme/repo.git")
    repo_b = _origin_repo(tmp_path, "st-b", "https://github.com/changed-origin/repo.git")
    import subprocess as _sp

    from verdict.orchestration.receipt import write_run_receipt as _wr

    sha_a = _sp.run(
        ["git", "-C", str(repo_a), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    run_dir = _make_run(tmp_path)
    (run_dir / "events.jsonl").write_text(
        (run_dir / "events.jsonl").read_text().replace(INTEGRATION, sha_a)
    )
    _wr(run_dir)

    class _R(FakeRunner):
        sha = sha_a
        origin = "https://github.com/acme/repo.git"

        def __call__(
            self, argv: Any, cwd: Path | None, *, timeout: float | None = None
        ) -> CommandResult:
            if "get-url" in list(argv)[:6]:
                return CommandResult(0, self.origin + "\n")
            if list(argv) == ["git", "rev-parse", "HEAD"]:
                return CommandResult(0, self.sha + "\n")
            return super().__call__(argv, cwd, timeout=timeout)

    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "vh2"))
    first = deliver_run(
        _request(run_dir, repo_root=repo_a, manual_unbound=True, run_ready_gate=False),
        runner=_R(),
        clock=_clock,
    )
    assert first.status is DeliverStatus.DELIVERED, first
    r2 = _R()
    r2.origin = "https://github.com/changed-origin/repo.git"
    second = deliver_run(
        _request(run_dir, repo_root=repo_b, manual_unbound=True, run_ready_gate=False),
        runner=r2,
        clock=_clock,
    )
    assert second.reason == "delivery_record_mismatch", second
    assert second.reason != "origin_changed"


def test_ssh_userinfo_rules(tmp_path: Path) -> None:
    import subprocess

    from verdict.repository_identity import OriginResolutionError

    for url, bad in (
        ("ssh://git@github.com/a/b", False),
        ("ssh://git:FAKE@github.com/a/b", True),
        ("ssh://other@github.com/a/b", True),
        ("git@github.com:a/b", False),
    ):
        r = tmp_path / ("u" + str(abs(hash(url))))
        subprocess.run(["git", "init", "-q", str(r)], check=True)
        subprocess.run(["git", "-C", str(r), "remote", "add", "origin", url], check=True)
        if bad:
            with pytest.raises(OriginResolutionError) as exc:
                resolve_origin(r)
            assert exc.value.code == "origin_credentials_in_url"
        else:
            assert resolve_origin(r).repository == "a/b"


def test_credential_on_another_host_is_refused(tmp_path: Path) -> None:
    import subprocess

    from verdict.repository_identity import OriginResolutionError

    r = tmp_path / "otherhost"
    subprocess.run(["git", "init", "-q", str(r)], check=True)
    subprocess.run(
        ["git", "-C", str(r), "remote", "add", "origin", "https://u:fakepass@gitlab.example/a/b"],
        check=True,
    )
    with pytest.raises(OriginResolutionError) as exc:
        resolve_origin(r)
    assert exc.value.code == "origin_credentials_in_url"


def test_record_repository_compared_without_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_a = _origin_repo(tmp_path, "case-a", "https://github.com/Acme/Repo.git")
    import subprocess as _sp

    repo_b = tmp_path / "case-b"
    _sp.run(["git", "clone", "-q", str(repo_a), str(repo_b)], check=True)
    _sp.run(
        [
            "git",
            "-C",
            str(repo_b),
            "remote",
            "set-url",
            "origin",
            "https://github.com/acme/repo.git",
        ],
        check=True,
    )

    from verdict.orchestration.receipt import write_run_receipt as _wr

    sha_a = _sp.run(
        ["git", "-C", str(repo_a), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    run_dir = _make_run(tmp_path)
    (run_dir / "events.jsonl").write_text(
        (run_dir / "events.jsonl").read_text().replace(INTEGRATION, sha_a)
    )
    _wr(run_dir)

    class _R(ReadyGhRunner):
        def __init__(self) -> None:
            super().__init__(
                head=sha_a,
                repo_slug="Acme/Repo",
                snapshot_overrides={"url": "https://github.com/Acme/Repo/pull/77"},
            )
            self.is_draft = True

        def __call__(
            self, argv: Any, cwd: Path | None, *, timeout: float | None = None
        ) -> CommandResult:
            if "get-url" in list(argv)[:6]:
                return CommandResult(0, "https://github.com/Acme/Repo.git\n")
            if list(argv[:3]) == ["gh", "pr", "create"]:
                return CommandResult(0, "https://github.com/Acme/Repo/pull/77\n")
            return super().__call__(argv, cwd, timeout=timeout)

    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "vh3"))
    first = deliver_run(
        _request(run_dir, repo_root=repo_a, manual_unbound=True, run_ready_gate=False),
        runner=_R(),
        clock=_clock,
    )
    assert first.status is DeliverStatus.DELIVERED, first
    second = deliver_run(
        _request(run_dir, repo_root=repo_b, manual_unbound=True, run_ready_gate=False),
        runner=_R(),
        clock=_clock,
    )
    # Non-ready final record is retryable (row 1); case-only repository spelling is NOT a mismatch.
    assert second.status is DeliverStatus.DELIVERED, second
    assert second.reason != "delivery_record_mismatch"
    assert second.reason != "origin_changed"


def test_home_key_is_case_insensitive() -> None:
    from verdict.repository_identity import resolve_origin

    def runner(argv, cwd):
        if "--push" in argv:
            return type("R", (), {"returncode": 0, "stdout": b"git@github.com:Acme/Proj.git\n"})()
        return type("R", (), {"returncode": 0, "stdout": b"https://github.com/acme/proj.git\n"})()

    import tempfile

    with tempfile.TemporaryDirectory() as d:
        a = resolve_origin(Path(d), runner=runner)
        b = resolve_origin(
            Path(d),
            runner=lambda argv, cwd, **k: type(
                "R", (), {"returncode": 0, "stdout": b"https://github.com/acme/proj.git\n"}
            )(),
        )
        assert a.key == b.key


def test_different_names_are_different_repositories() -> None:
    import tempfile

    from verdict.repository_identity import resolve_origin

    with tempfile.TemporaryDirectory() as d:
        one = resolve_origin(
            Path(d),
            runner=lambda argv, cwd, **k: type(
                "R", (), {"returncode": 0, "stdout": b"https://github.com/acme/repo-one.git\n"}
            )(),
        )
        two = resolve_origin(
            Path(d),
            runner=lambda argv, cwd, **k: type(
                "R", (), {"returncode": 0, "stdout": b"https://github.com/acme/repo-two.git\n"}
            )(),
        )
        assert one.repository != two.repository
        assert one.key != two.key


# --- deliver-hands-off section 2: pending record, evidence, journal and adoption ---


class _RecordingReviewer:
    def __init__(self, result: Any = None) -> None:
        from verdict.orchestration.contracts import ReviewResult

        self.result = result if result is not None else ReviewResult("PASS", "ocr", "cx/gpt-5.5")
        self.requests: list[Any] = []

    def __call__(self, request: Any) -> Any:
        self.requests.append(request)
        if self.result.status == "PASS" and not self.result.attempts:
            heads = {"head_at_start": request.head_sha, "head_at_end": request.head_sha}
            return replace(self.result, attempts=({"status": "PASS", **heads},))
        return self.result


def _seed_pending_record(run_dir: Path, **overrides: Any) -> Path:
    from verdict.orchestration import deliver_service as _ds
    from verdict.repository_identity import resolve_repository

    plan = _ds.plan_delivery(_request(run_dir))
    assert isinstance(plan, _ds.DeliverPlan)
    data: dict[str, Any] = {
        "run_id": plan.run_id,
        "issue_number": plan.issue_number,
        "repository": resolve_repository(Path.cwd()).repository,
        "pr_url": PR_URL,
        "branch": plan.head_branch,
        "base_branch": plan.base_branch,
        "integration_commit": plan.integration_commit,
        "receipt_digest": plan.receipt_digest,
        "events_digest": plan.events_digest,
        "head_sha": plan.integration_commit.lower(),
        "created": True,
        "created_at": "2026-11-26T12:00:00Z",
    }
    data.update(overrides)
    return _ds._write_delivery_pending(run_dir, _ds._DeliveryPending(**data))


def _seed_ready_evidence(run_dir: Path, **overrides: Any) -> Path:
    from verdict.orchestration import deliver_service as _ds
    from verdict.repository_identity import resolve_repository

    data: dict[str, Any] = {
        "repository": resolve_repository(Path.cwd()).repository,
        "pr_url": PR_URL,
        "head_sha": INTEGRATION,
        "reviewer_route": "cx/gpt-5.5",
        "reviewer_family": "gpt",
        "review_status": "PASS",
        "review_digest": "sha256:" + "3" * 64,
        "checks": ({"name": "ci", "status": "completed", "conclusion": "success"},),
        "collected_at": "2026-11-26T12:00:00Z",
        "ci_polls": 1,
    }
    data.update(overrides)
    return _ds._write_delivery_evidence(run_dir, _ds._DeliveryEvidence(**data))


def test_foreign_pr_url_pending_resume_is_rejected(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    foreign_url = "https://github.com/other-owner/verdict-core/pull/77"
    _seed_pending_record(run_dir, pr_url=foreign_url)
    runner = ReadyGhRunner(snapshot_overrides={"url": foreign_url})

    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)

    assert outcome.reason == "pr_not_draft"
    assert not outcome.ready
    assert not (run_dir / DELIVERY_FILE).exists()
    assert any(call[:3] == ["gh", "pr", "view"] for call in runner.calls)
    assert not any(call[:3] == ["gh", "pr", "ready"] for call in runner.calls)


def test_pending_record_is_written_before_the_ready_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.orchestration import deliver_service as _ds

    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "vh"))
    run_dir = _make_run(tmp_path)
    runner = ReadyGhRunner()
    from verdict.orchestration import ready_gate as _rg

    real_collect = _rg.collect_pr_ready_evidence
    observed: list[dict[str, Any]] = []

    def spy_collect(plan: Any, **kwargs: Any) -> Any:
        p = run_dir / _ds.PENDING_FILE
        assert p.is_file(), "pending record must exist before the gate runs"
        raw = json.loads(p.read_text(encoding="utf-8"))
        assert raw["schema"] == "verdict.delivery-pending/v1"
        assert raw["ready"] is False
        assert raw["reason"] == "ready_gate_pending"
        assert raw["run_id"] == plan.run_id
        assert raw["issue_number"] == plan.issue_number
        assert raw["pr_url"] == PR_URL
        assert raw["branch"] == plan.head_branch
        assert raw["base_branch"] == plan.base_branch
        assert raw["integration_commit"] == plan.integration_commit
        assert raw["receipt_digest"] == plan.receipt_digest
        assert raw["events_digest"] == plan.events_digest
        assert raw["repository"] == runner.repo_slug
        assert not any(c[:3] == ["gh", "pr", "ready"] for c in runner.calls)
        observed.append(raw)
        return real_collect(plan, **kwargs)

    monkeypatch.setattr(_rg, "collect_pr_ready_evidence", spy_collect)
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.DELIVERED and outcome.ready is True
    assert len(observed) == 1
    record = read_delivery_record(run_dir)
    assert record is not None and record.ready is True
    assert not (run_dir / _ds.PENDING_FILE).exists()
    assert not (run_dir / _ds.EVIDENCE_FILE).exists()


def test_pending_write_failure_leaves_a_draft_and_runs_no_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.orchestration import deliver_service as _ds

    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "vh"))
    run_dir = _make_run(tmp_path)
    runner = ReadyGhRunner()
    rev = _RecordingReviewer()
    real_aw = _ds._atomic_write

    def fail_pending(path: Path, data: bytes) -> None:
        if Path(path).name == _ds.PENDING_FILE:
            raise OSError("simulated disk full")
        real_aw(path, data)

    monkeypatch.setattr(_ds, "_atomic_write", fail_pending)
    outcome = deliver_run(_request(run_dir), runner=runner, reviewer=rev, clock=_clock)
    assert outcome.status is DeliverStatus.FAILED
    assert outcome.reason == "record_write_failed"
    assert not outcome.ok
    assert runner.is_draft is True  # PR stays a draft
    assert rev.requests == []  # no review call
    assert not any(c[:2] == ["gh", "api"] for c in runner.calls)  # no check-run calls
    assert not any(c[:3] == ["gh", "pr", "ready"] for c in runner.calls)
    assert not (run_dir / DELIVERY_FILE).exists()
    assert not (run_dir / DELIVERY_DIGEST_FILE).exists()


def test_evidence_is_written_before_gh_pr_ready_and_failure_blocks_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.orchestration import deliver_service as _ds

    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "vh"))
    run_dir = _make_run(tmp_path)
    runner = ReadyGhRunner()
    from verdict.orchestration import ready_gate as _rg

    real_mark = _rg.mark_pr_ready
    seen: list[dict[str, Any]] = []

    def spy_mark(**kwargs: Any) -> Any:
        ep = run_dir / _ds.EVIDENCE_FILE
        assert ep.is_file(), "evidence must be written before gh pr ready"
        raw = json.loads(ep.read_text(encoding="utf-8"))
        assert raw["schema"] == "verdict.delivery-ready-evidence/v1"
        assert raw["head_sha"] == INTEGRATION
        assert raw["review_status"] == "PASS"
        assert raw["reviewer_route"] and raw["review_digest"].startswith("sha256:")
        assert raw["collected_at"]
        assert raw["pr_url"] == PR_URL
        assert raw["repository"] == runner.repo_slug
        assert raw["checks"] and all(
            c["conclusion"] in {"success", "neutral", "skipped"} for c in raw["checks"]
        )
        seen.append(raw)
        return real_mark(**kwargs)

    with monkeypatch.context() as m:
        m.setattr(_rg, "mark_pr_ready", spy_mark)
        outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.DELIVERED and outcome.ready is True
    assert len(seen) == 1
    assert not (run_dir / _ds.PENDING_FILE).exists()
    assert not (run_dir / _ds.EVIDENCE_FILE).exists()

    # Failure writing evidence ends record_write_failed with NO `gh pr ready`.
    run_dir2 = _make_run(tmp_path / "second")
    runner2 = ReadyGhRunner()
    real_aw = _ds._atomic_write

    def fail_evidence(path: Path, data: bytes) -> None:
        if Path(path).name == _ds.EVIDENCE_FILE:
            raise OSError("simulated disk full")
        real_aw(path, data)

    monkeypatch.setattr(_ds, "_atomic_write", fail_evidence)
    out2 = deliver_run(_request(run_dir2), runner=runner2, clock=_clock)
    assert out2.status is DeliverStatus.FAILED and out2.reason == "record_write_failed"
    assert not any(c[:3] == ["gh", "pr", "ready"] for c in runner2.calls)
    assert runner2.is_draft is True
    assert not (run_dir2 / DELIVERY_FILE).exists()


def test_resume_from_pending_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from verdict.orchestration import deliver_service as _ds

    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "vh"))

    # Draft PR at accepted head: gate runs without push or create.
    run_dir = _make_run(tmp_path / "draft")
    _seed_pending_record(run_dir)
    runner = ReadyGhRunner()
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.DELIVERED and outcome.ready is True
    assert runner.mutating == []
    assert not any(c[:2] == ["git", "push"] for c in runner.calls)
    assert not any(c[:3] == ["gh", "pr", "create"] for c in runner.calls)
    assert len([c for c in runner.calls if c[:3] == ["gh", "pr", "ready"]]) == 1
    record = read_delivery_record(run_dir)
    assert record is not None and record.ready is True
    assert not (run_dir / _ds.PENDING_FILE).exists()

    # Pending + ready + unrecorded head -> head_moved, PR untouched.
    run_dir2 = _make_run(tmp_path / "unrecorded-ready")
    _seed_pending_record(run_dir2)
    unrec = "9" * 40
    runner2 = ReadyGhRunner(head=unrec)
    runner2.is_draft = False
    rev2 = _RecordingReviewer()
    out2 = deliver_run(_request(run_dir2), runner=runner2, reviewer=rev2, clock=_clock)
    assert out2.reason == "head_moved" and not out2.ok
    assert rev2.requests == []
    assert not any(c[:3] == ["gh", "pr", "ready"] for c in runner2.calls)
    assert not (run_dir2 / DELIVERY_FILE).exists()
    assert (run_dir2 / _ds.PENDING_FILE).exists()

    # Retargeted draft -> pr_not_draft BEFORE head validation (even at unrecorded head).
    run_dir3 = _make_run(tmp_path / "retargeted")
    _seed_pending_record(run_dir3)
    runner3 = ReadyGhRunner(
        head=unrec, snapshot_overrides={"baseRefName": "release-2", "headRefOid": unrec}
    )
    out3 = deliver_run(_request(run_dir3), runner=runner3, clock=_clock)
    assert out3.reason == "pr_not_draft"
    assert not any(c[:3] == ["gh", "pr", "ready"] for c in runner3.calls)
    assert not (run_dir3 / DELIVERY_FILE).exists()

    # Closed PR -> pr_not_open and changes nothing.
    run_dir4 = _make_run(tmp_path / "closed")
    p4 = _seed_pending_record(run_dir4)
    before4 = p4.read_bytes()
    runner4 = ReadyGhRunner(snapshot_overrides={"state": "CLOSED"})
    out4 = deliver_run(_request(run_dir4), runner=runner4, clock=_clock)
    assert out4.reason == "pr_not_open"
    assert p4.read_bytes() == before4
    assert runner4.mutating == []
    assert not (run_dir4 / DELIVERY_FILE).exists()


def test_retry_after_failed_final_write_adopts_the_ready_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.orchestration import deliver_service as _ds

    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "vh"))
    run_dir = _make_run(tmp_path)
    runner1 = ReadyGhRunner()

    def fail_final(run_dir_arg: Path, record: Any) -> Path:
        raise OSError("simulated disk full")

    with monkeypatch.context() as m:
        m.setattr(_ds, "write_delivery_record", fail_final)
        first = deliver_run(_request(run_dir), runner=runner1, clock=_clock)
    assert first.status is DeliverStatus.FAILED
    assert first.reason == "record_write_failed"
    assert not (run_dir / DELIVERY_FILE).exists()
    assert any(c[:3] == ["gh", "pr", "ready"] for c in runner1.calls)
    # PR was marked ready with pending and evidence retained on disk.
    pending_raw = json.loads((run_dir / _ds.PENDING_FILE).read_text(encoding="utf-8"))
    ev_raw = json.loads((run_dir / _ds.EVIDENCE_FILE).read_text(encoding="utf-8"))
    assert pending_raw["pr_url"] == PR_URL
    assert ev_raw["pr_url"] == PR_URL and ev_raw["head_sha"] == INTEGRATION

    # Retry: adopt without push, create, review or `gh pr ready`.
    runner2 = ReadyGhRunner()
    runner2.is_draft = False
    rev2 = _RecordingReviewer()
    second = deliver_run(_request(run_dir), runner=runner2, reviewer=rev2, clock=_clock)
    assert second.status is DeliverStatus.ADOPTED_READY
    assert second.ok and second.ready is True
    assert second.ready_reason == "adopted_ready"
    assert second.evidence == "recorded"
    assert rev2.requests == []
    assert runner2.mutating == []
    assert not any(c[:3] == ["gh", "pr", "ready"] for c in runner2.calls)
    record = read_delivery_record(run_dir)
    assert record is not None and record.ready is True and record.ready_reason == "adopted_ready"
    assert not (run_dir / _ds.PENDING_FILE).exists()
    assert not (run_dir / _ds.EVIDENCE_FILE).exists()


def test_foreign_ready_pr_stays_pr_not_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.orchestration import deliver_service as _ds
    from verdict.orchestration.deliver_service import DeliveryRecord

    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "vh"))
    # Open ready PR with neither pending nor matching marker -> pr_not_draft.
    run_dir = _make_run(tmp_path)
    row = json.dumps([{"number": 77, "url": PR_URL, "isDraft": False, "headRefOid": INTEGRATION}])
    runner = ReadyGhRunner(handlers={("gh", "pr", "list"): CommandResult(0, row)})
    runner.is_draft = False
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    assert outcome.reason == "pr_not_draft"
    assert not outcome.ready
    assert not (run_dir / DELIVERY_FILE).exists()
    assert not any(c[:3] == ["gh", "pr", "ready"] for c in runner.calls)
    assert not any(c[:3] == ["gh", "pr", "create"] for c in runner.calls)

    # Ready PR with intent file present but marker absent from PR body -> step 4 pr_not_draft.
    run_dir2 = _make_run(tmp_path / "no-marker")
    plan = _ds.plan_delivery(_request(run_dir2))
    assert isinstance(plan, _ds.DeliverPlan)
    nr = DeliveryRecord(
        run_id=plan.run_id,
        issue_number=plan.issue_number,
        pr_url=PR_URL,
        branch=plan.head_branch,
        base_branch=plan.base_branch,
        integration_commit=plan.integration_commit,
        receipt_digest=plan.receipt_digest,
        events_digest=plan.events_digest,
        delivered_at="2026-11-26T12:00:00Z",
        created=True,
        ready=False,
        ready_reason="ci_red",
        repository=runner.repo_slug,
    )
    _ds.write_delivery_record(run_dir2, nr)
    (run_dir2 / "pr-create.intent").write_text("a" * 32, encoding="ascii")
    runner2 = ReadyGhRunner()
    runner2.is_draft = False
    runner2.body = "body without the run marker"
    before = (run_dir2 / DELIVERY_FILE).read_bytes()
    out2 = deliver_run(_request(run_dir2), runner=runner2, clock=_clock)
    assert out2.reason == "pr_not_draft"
    assert (run_dir2 / DELIVERY_FILE).read_bytes() == before
    assert not any(c[:3] == ["gh", "pr", "ready"] for c in runner2.calls)


def test_pr_readied_by_hand_after_failed_checks_is_revalidated_not_adopted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.orchestration import deliver_service as _ds
    from verdict.orchestration.contracts import ReviewResult

    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "vh"))
    # Checks red on current head -> revalidation ends ci_red, no adoption, PR untouched.
    run_dir = _make_run(tmp_path)
    _seed_pending_record(run_dir)
    runner = ReadyGhRunner(checks="failure")
    runner.is_draft = False
    rev = _RecordingReviewer()
    outcome = deliver_run(_request(run_dir), runner=runner, reviewer=rev, clock=_clock)
    assert outcome.status is DeliverStatus.FAILED
    assert outcome.reason == "ci_red"
    assert not (run_dir / DELIVERY_FILE).exists()
    assert not any(c[:3] == ["gh", "pr", "ready"] for c in runner.calls)
    assert not any(c[:3] == ["gh", "pr", "edit"] for c in runner.calls)
    assert runner.is_draft is False  # left as-is, never re-drafted
    assert len(rev.requests) == 1  # review ran in revalidation
    assert rev.requests[0].head_sha == INTEGRATION
    assert rev.requests[0].repo is not None
    assert str(rev.requests[0].repo).endswith("review/worktree")
    assert (run_dir / _ds.PENDING_FILE).exists()

    # Review fails -> named gate reason `review_failed`.
    run_dir2 = _make_run(tmp_path / "rev-fail")
    _seed_pending_record(run_dir2)
    runner2 = ReadyGhRunner()
    runner2.is_draft = False
    failing_rev = _RecordingReviewer(
        ReviewResult("ERROR", "ocr", "cx/gpt-5.5", detail="reviewer failed")
    )
    out2 = deliver_run(_request(run_dir2), runner=runner2, reviewer=failing_rev, clock=_clock)
    assert out2.status is DeliverStatus.FAILED and out2.reason == "review_failed"
    assert not (run_dir2 / DELIVERY_FILE).exists()
    assert not any(c[:3] == ["gh", "pr", "ready"] for c in runner2.calls)

    # Now checks pass and review passes -> adopted with evidence `revalidated`, never gh pr ready.
    runner3 = ReadyGhRunner(checks="success")
    runner3.is_draft = False
    rev3 = _RecordingReviewer()
    out3 = deliver_run(_request(run_dir), runner=runner3, reviewer=rev3, clock=_clock)
    assert out3.status is DeliverStatus.ADOPTED_READY
    assert out3.evidence == "revalidated" and out3.ready_reason == "adopted_ready"
    assert out3.ok and out3.ready is True
    assert not any(c[:3] == ["gh", "pr", "ready"] for c in runner3.calls)
    record = read_delivery_record(run_dir)
    assert record is not None and record.ready is True and record.evidence == "revalidated"


def test_evidence_for_an_older_head_is_revalidated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "vh"))
    run_dir = _make_run(tmp_path)
    _seed_pending_record(run_dir)
    _seed_ready_evidence(run_dir, head_sha="0" * 40)
    runner = ReadyGhRunner()
    runner.is_draft = False
    rev = _RecordingReviewer()
    outcome = deliver_run(_request(run_dir), runner=runner, reviewer=rev, clock=_clock)
    assert outcome.status is DeliverStatus.ADOPTED_READY
    assert outcome.evidence == "revalidated"
    assert len(rev.requests) == 1  # old-head evidence was not used as authority
    assert rev.requests[0].head_sha == INTEGRATION
    assert not any(c[:3] == ["gh", "pr", "ready"] for c in runner.calls)
    record = read_delivery_record(run_dir)
    assert record is not None and record.evidence == "revalidated" and record.ready is True


@pytest.mark.parametrize("pr_is_draft", [True, False])
def test_unrecorded_head_is_not_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pr_is_draft: bool
) -> None:
    from verdict.orchestration import deliver_service as _ds

    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "vh"))
    run_dir = _make_run(tmp_path)
    first = deliver_run(
        _request(run_dir, run_ready_gate=False), runner=ReadyGhRunner(), clock=_clock
    )
    assert first.status is DeliverStatus.DELIVERED
    assert (run_dir / _ds.PENDING_FILE).exists()
    before = (run_dir / DELIVERY_FILE).read_bytes()

    unrec = "f" * 40
    runner = ReadyGhRunner(head=unrec)
    runner.is_draft = pr_is_draft
    rev = _RecordingReviewer()
    outcome = deliver_run(_request(run_dir), runner=runner, reviewer=rev, clock=_clock)
    assert outcome.reason == "head_moved"
    assert outcome.reason != "pr_not_draft"
    assert outcome.status is DeliverStatus.REFUSED
    assert (run_dir / DELIVERY_FILE).read_bytes() == before
    assert rev.requests == []
    assert runner.mutating == []
    assert not any(c[:3] == ["gh", "pr", "ready"] for c in runner.calls)

    # Cross-repository (fork) head repository is pr_not_draft, even at accepted SHA.
    runner_fork = ReadyGhRunner(
        snapshot_overrides={"headRepository": {"nameWithOwner": "someone-fork/other-repo"}}
    )
    runner_fork.is_draft = pr_is_draft
    out_fork = deliver_run(
        _request(run_dir), runner=runner_fork, reviewer=_RecordingReviewer(), clock=_clock
    )
    assert out_fork.reason == "pr_not_draft"
    assert (run_dir / DELIVERY_FILE).read_bytes() == before


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("run_id", "story-other-run"),
        ("issue_number", 9999),
        ("branch", "other-branch"),
        ("base_branch", "other-base"),
        ("integration_commit", "0" * 40),
        ("receipt_digest", "sha256:" + "0" * 64),
        ("events_digest", "sha256:" + "1" * 64),
        ("repository", "other-owner/other-repo"),
    ],
)
def test_pending_record_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, bad: Any
) -> None:

    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "vh"))
    run_dir = _make_run(tmp_path)
    p = _seed_pending_record(run_dir, **{field: bad})
    before = p.read_bytes()
    runner = ReadyGhRunner()
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.FAILED
    assert outcome.reason == "delivery_record_mismatch"
    assert runner.calls == []
    assert p.read_bytes() == before
    assert not (run_dir / DELIVERY_FILE).exists()


@pytest.mark.parametrize("fail_at", [1, 2, 3])
def test_interrupted_final_replacement_journal_recovers_idempotently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_at: int
) -> None:
    from dataclasses import replace as _replace

    from verdict.orchestration import deliver_service as _ds

    run_dir = _make_run(tmp_path)
    first = deliver_run(_request(run_dir), runner=ReadyGhRunner(checks="failure"), clock=_clock)
    assert first.ready is False
    old_record = read_delivery_record(run_dir)
    assert old_record is not None
    prior_bytes = (run_dir / DELIVERY_FILE).read_bytes()
    prior_sha = (run_dir / DELIVERY_DIGEST_FILE).read_text(encoding="utf-8")
    next_record = _replace(
        old_record, ready=True, ready_reason="", delivered_at="2026-11-27T00:00:00Z"
    )

    real_aw = _ds._atomic_write
    calls: list[int] = []

    def crash_on_call(path: Path, data: bytes) -> None:
        # Only intercept writes of final-record files (skip pending/evidence if any).
        calls.append(1)
        # write_delivery_record performs exactly three _atomic_write calls.
        count_in_wdr = getattr(crash_on_call, "n", 0) + 1
        crash_on_call.n = count_in_wdr  # type: ignore[attr-defined]
        if count_in_wdr == fail_at:
            raise OSError(f"injected crash at step {fail_at}")
        real_aw(path, data)

    with monkeypatch.context() as m:
        m.setattr(_ds, "_atomic_write", crash_on_call)
        with pytest.raises(OSError, match="injected crash"):
            _ds.write_delivery_record(run_dir, next_record)

    # Reconcile twice: recovery is idempotent and yields verified prior pair before commit.
    _ds._reconcile_delivery_journal(run_dir, old_record.run_id, old_record.issue_number)
    _ds._reconcile_delivery_journal(run_dir, old_record.run_id, old_record.issue_number)
    assert (run_dir / DELIVERY_FILE).read_bytes() == prior_bytes
    assert (run_dir / DELIVERY_DIGEST_FILE).read_text(encoding="utf-8") == prior_sha
    assert read_delivery_record(run_dir) == old_record
    assert not (run_dir / _ds.JOURNAL_FILE).exists()

    # Clean commit writes the new verified pair and clears journal.
    _ds.write_delivery_record(run_dir, next_record)
    committed = read_delivery_record(run_dir)
    assert committed is not None and committed.ready is True
    assert not (run_dir / _ds.JOURNAL_FILE).exists()


def _write_ci_repair_file(run_dir: Path, records: list[dict[str, Any]]) -> None:
    from verdict.orchestration import deliver_service as _ds

    data = (
        json.dumps({"schema": "verdict.ci-repair/v1", "records": records}, sort_keys=True) + "\n"
    ).encode()
    _ds._atomic_write(run_dir / "ci_repair.json", data)
    _ds._atomic_write(run_dir / "ci_repair.sha256", (_ds._digest(data) + "\n").encode())


@pytest.mark.parametrize("families", [None, (), (" GPT ",), ("fixer", "gpt"), ("",)])
def test_ready_repair_needs_independent_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, families: tuple[str, ...] | None
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "vh"))
    run_dir = _make_run(tmp_path)
    _seed_pending_record(run_dir)
    head = "b" * 40
    row = {"head": head, "parent": INTEGRATION, "origin": "loop_fix"}
    row |= {"tree_digest": "t", "attempt": 1, "state": "observed"}
    _write_ci_repair_file(run_dir, [row])
    _seed_ready_evidence(run_dir, head_sha=head, fixer_families=families)
    runner = ReadyGhRunner(head=head)
    runner.is_draft = False
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    assert (outcome.status, outcome.reason) == (DeliverStatus.FAILED, "ready_unproven")
    assert not outcome.ready and read_delivery_record(run_dir) is None
    assert not any(c[:3] == ["gh", "pr", "ready"] for c in runner.calls)


def test_repair_lineage_heads_and_evidence_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "vh"))
    run_dir = _make_run(tmp_path)
    _seed_pending_record(run_dir)
    h0 = INTEGRATION
    hb = "a" * 40
    hc = "b" * 40
    records = [
        {
            "head": h0,
            "parent": "1" * 40,
            "origin": "delivery",
            "tree_digest": "t0",
            "attempt": 0,
            "state": "observed",
        },
        {
            "head": hb,
            "parent": h0,
            "origin": "loop_fix",
            "tree_digest": "t1",
            "attempt": 1,
            "state": "superseded",
        },
        {
            "head": hc,
            "parent": hb,
            "origin": "loop_fix",
            "tree_digest": "t2",
            "attempt": 2,
            "state": "observed",
        },
    ]
    _write_ci_repair_file(run_dir, records)

    # Historic integration H0 or superseded repair hb -> head_not_current (not head_moved).
    for hist in (h0, hb):
        runner_h = ReadyGhRunner(head=hist)
        out_h = deliver_run(_request(run_dir), runner=runner_h, clock=_clock)
        assert out_h.reason == "head_not_current", (hist, out_h)

    # Unrecorded head on chain -> head_moved.
    runner_u = ReadyGhRunner(head="c" * 40)
    out_u = deliver_run(_request(run_dir), runner=runner_u, clock=_clock)
    assert out_u.reason == "head_moved"

    # Ready PR at current repair tip hc with matching recorded evidence -> adopted.
    _seed_ready_evidence(run_dir, head_sha=hc, fixer_families=("first", "second"))
    runner_ok = ReadyGhRunner(head=hc)
    runner_ok.is_draft = False
    out_ok = deliver_run(_request(run_dir), runner=runner_ok, clock=_clock)
    assert out_ok.status is DeliverStatus.ADOPTED_READY and out_ok.ready is True
    assert not any(c[:3] == ["gh", "pr", "ready"] for c in runner_ok.calls)

    # Fresh case: ready PR at current tip without matching persisted evidence -> ready_unproven, no fresh review.
    run_dir2 = _make_run(tmp_path / "no-ev")
    _seed_pending_record(run_dir2)
    _write_ci_repair_file(run_dir2, records)
    runner_ne = ReadyGhRunner(head=hc)
    runner_ne.is_draft = False
    rev_ne = _RecordingReviewer()
    out_ne = deliver_run(_request(run_dir2), runner=runner_ne, reviewer=rev_ne, clock=_clock)
    assert out_ne.reason == "ready_unproven"
    assert rev_ne.requests == []  # never substitute fresh review with lineage
    assert not any(c[:3] == ["gh", "pr", "ready"] for c in runner_ne.calls)

    # Corrupt lineage digest -> fails closed record_invalid (no fallback to integration commit).
    (run_dir2 / "ci_repair.json").write_bytes(b'{"tampered": true}\n')
    runner_c = ReadyGhRunner(head=h0)
    out_c = deliver_run(_request(run_dir2), runner=runner_c, clock=_clock)
    assert out_c.reason == "record_invalid"
    assert out_c.status is DeliverStatus.FAILED
    assert rev_ne.requests == []


def test_ready_pr_with_run_marker_and_no_pending_record_is_adopted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec scenario: open ready PR carries run's marker, accepted head, branches match + evidence."""

    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "vh"))
    run_dir = _make_run(tmp_path)
    token = "ab" * 16
    (run_dir / "pr-create.intent").write_text(token, encoding="ascii")
    marker_line = f"<!-- verdict-create:{token} -->"
    body = "Refs #1269\n\n" + marker_line + "\n"
    _seed_ready_evidence(run_dir)

    runner = ReadyGhRunner(body=body)
    runner.is_draft = False
    row = json.dumps(
        [
            {
                "number": 77,
                "url": PR_URL,
                "state": "OPEN",
                "isDraft": False,
                "headRefOid": INTEGRATION,
                "body": body,
            }
        ]
    )
    runner.handlers[("gh", "pr", "list")] = CommandResult(0, row)
    rev = _RecordingReviewer()
    outcome = deliver_run(_request(run_dir), runner=runner, reviewer=rev, clock=_clock)
    assert outcome.status is DeliverStatus.ADOPTED_READY
    assert outcome.evidence == "recorded"
    assert rev.requests == []
    assert runner.mutating == []
    assert not any(c[:3] == ["gh", "pr", "ready"] for c in runner.calls)
    record = read_delivery_record(run_dir)
    assert record is not None and record.ready is True and record.ready_reason == "adopted_ready"
