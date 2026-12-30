"""Staged read-only GitHub reads of ``verdict build-issue`` (tasks 1.3, 1.4, 2.1 and 3.1).

Fixtures: the answers under ``tests/fixtures/build_issue/recorded/`` are RECORDED. Each is the
raw stdout of one of this module's own query constants (or the dependency query) run through
``gh api graphql`` against mrnicholasbcarter-code/verdict-core, read-only, with a sibling
``.meta.json`` naming the date, the query constant and the issue number; they cover an open
story (#1214, no blockers), an open story with a prose-only ``Depends on`` (#1270), a closed
``COMPLETED`` issue (#1481), a merged pull request (#1525), a number that does not exist, and
the dependency read. The files named ``*.synthetic.json`` are HAND-BUILT because the case cannot
be recorded from a public, operator-authored repository: a foreign editor or label actor, a
deleted revision, drift between two reads, a paginated connection, a ``NOT_FOUND`` mixed with
other errors, a malformed node. Nothing here calls GitHub, runs ``gh`` or touches the network.
"""

from __future__ import annotations

import ast
import copy
import dataclasses
import hashlib
import inspect
import json
import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest

from verdict import intake_reads
from verdict.intake_reads import (
    METADATA_QUERY,
    STANDING_QUERY,
    TEXT_QUERY,
    IssueText,
    Outcome,
    Stage,
    classify_answer,
    read_dependencies,
    run_staged_reads,
)
from verdict.orchestration.deliver_publish import CommandResult

FIXTURES = Path(__file__).parent / "fixtures" / "build_issue"
REPO = "acme/widgets"

Body = dict[str, Any]


RECORDED = FIXTURES / "recorded"
REAL_REPO = "mrnicholasbcarter-code/verdict-core"


def load_recorded(name: str) -> CommandResult:
    """A recorded raw answer, replayed with the exit status it was recorded with."""
    meta = json.loads((RECORDED / f"{name}.meta.json").read_text())
    return CommandResult(int(meta["exit_status"]), (RECORDED / f"{name}.json").read_text(), "")


class RecordedRunner:
    """Replays recorded answers and refuses a query that is not the one that was recorded.

    The digest in each ``.meta.json`` is the SHA-256 of the exact query bytes that were sent when
    the answer was captured; if the code now sends anything else the replay fails until the
    fixture is re-recorded, so a recorded answer never vouches for a query it was not given to.
    """

    def __init__(self, *names: str) -> None:
        self.names = list(names)
        self.calls: list[list[str]] = []
        self.queries: list[str] = []

    def __call__(self, argv: Sequence[str], cwd: Path | None) -> CommandResult:
        self.calls.append(list(argv))
        if argv[:2] == ["gh", "--version"] or argv[:3] == ["gh", "auth", "status"]:
            return CommandResult(0)
        assert argv[:3] == ["gh", "api", "graphql"], argv
        assert self.names, "a read was made that the test did not expect"
        name = self.names.pop(0)
        meta = json.loads((RECORDED / f"{name}.meta.json").read_text())
        query = next(a for a in argv if a.startswith("query="))[len("query=") :]
        digest = hashlib.sha256(query.encode("utf-8")).hexdigest()
        assert digest == meta["query_sha256"], f"{name}: the query changed; re-record the fixture"
        numbers = [int(a.split("=", 1)[1]) for a in argv if re.fullmatch(r"n\d*=\d+", a)]
        assert numbers == meta["numbers"], f"{name}: asked {numbers}, recorded {meta['numbers']}"
        self.queries.append(query)
        return load_recorded(name)


def _forge(result: Any, **changes: Any) -> Any:
    """Rebuild a result with some fields changed, passing the driver's private token.

    Only for the tests that exercise ``IntakeReads.__post_init__`` on its own: the public
    ``dataclasses.replace`` cannot do this, which is what the token gate is for.
    """
    values = {f.name: getattr(result, f.name) for f in dataclasses.fields(result)}
    values.update(changes)
    return intake_reads.IntakeReads(**values, _token=intake_reads._DRIVER_TOKEN)


def _forge_answer(answer: Any, **changes: Any) -> Any:
    values = {f.name: getattr(answer, f.name) for f in dataclasses.fields(answer)}
    values.update(changes)
    return intake_reads.DependencyAnswer(**values, _token=intake_reads._DRIVER_TOKEN)


def _answer(facts: Any, unresolved: Any) -> Any:
    """A dependency answer built with the driver's private token (tests of ``__post_init__`` only)."""
    return intake_reads.DependencyAnswer(facts, unresolved, _token=intake_reads._DRIVER_TOKEN)


def fixture(name: str) -> tuple[int, Body]:
    recorded = json.loads((FIXTURES / f"{name}.synthetic.json").read_text())
    return int(recorded["exit"]), recorded["stdout"]


def answer(exit_status: int, body: object) -> CommandResult:
    return CommandResult(exit_status, body if isinstance(body, str) else json.dumps(body), "")


class FakeRunner:
    """Replays queued answers for ``gh api graphql`` and records every argv."""

    def __init__(self, *answers: CommandResult, preflight: bool = True) -> None:
        self.answers = list(answers)
        self.calls: list[list[str]] = []
        self.preflight = preflight

    def __call__(self, argv: Sequence[str], cwd: Path | None) -> CommandResult:
        self.calls.append(list(argv))
        if argv[:2] == ["gh", "--version"] or argv[:3] == ["gh", "auth", "status"]:
            return CommandResult(0 if self.preflight else 1)
        assert argv[:3] == ["gh", "api", "graphql"], argv
        if not self.answers and any("d0: issueOrPullRequest" in a for a in argv):
            return self.canned_dependencies(argv)
        assert self.answers, "a read was made that the test did not expect"
        return self.answers.pop(0)

    @staticmethod
    def canned_dependencies(argv: Sequence[str]) -> CommandResult:
        """A closed, completed issue for every number asked: the answer of an unqueued fourth read."""
        numbers = [int(a.split("=", 1)[1]) for a in argv if a[:1] == "n" and a[1:2].isdigit()]
        nodes = {
            f"d{i}": {
                "__typename": "Issue",
                "number": n,
                "repository": {"nameWithOwner": REPO},
                "state": "CLOSED",
                "stateReason": "COMPLETED",
            }
            for i, n in enumerate(numbers)
        }
        return answer(0, {"data": {"repository": nodes}})

    @property
    def queries(self) -> list[str]:
        return [a.split("=", 1)[1] for call in self.calls for a in call if a.startswith("query=")]


def issue_of(body: Body) -> Body:
    node: Body = body["data"]["repository"]["issueOrPullRequest"]
    return node


def edit(name: str, change: Callable[[Body], None]) -> Body:
    body = copy.deepcopy(fixture(name)[1])
    change(body)
    return body


def with_issue(name: str, **fields: Any) -> Body:
    return edit(name, lambda b: issue_of(b).update(fields))


def with_data(name: str, **fields: Any) -> Body:
    return edit(name, lambda b: b["data"].update(fields))


def with_repo(name: str, **fields: Any) -> Body:
    return edit(name, lambda b: b["data"]["repository"].update(fields))


def ok(name: str, body: Body | None = None) -> CommandResult:
    return answer(0, body if body is not None else fixture(name)[1])


def replay(name: str) -> CommandResult:
    status, body = fixture(name)
    return answer(status, body)


def happy_runner() -> FakeRunner:
    return FakeRunner(ok("standing_ok"), ok("metadata_ok"), ok("text_ok"))


def run(runner: FakeRunner, on_text: Callable[[IssueText], object] | None = None) -> Any:
    """The driver with a parser that accepts everything and reports each text it was given."""

    def parse(text: IssueText) -> intake_reads.TextParse:
        if on_text is not None:
            on_text(text)
        return intake_reads.TextParse()

    return run_staged_reads(REPO, 42, runner=runner, parse=parse)


def graphql_calls(runner: FakeRunner) -> int:
    return sum(1 for c in runner.calls if c[:3] == ["gh", "api", "graphql"])


def assert_failed(result: Any, code: str, *, text_kept: bool = False) -> None:
    assert result.outcome.status == "failed", result.outcome
    assert result.outcome.code == code, result.outcome
    assert result.outcome.exit_code == 4
    assert (result.text is not None) == text_kept


def assert_refused(result: Any, *reasons: str, text_kept: bool = False) -> None:
    assert result.outcome.status == "refused", result.outcome
    assert result.outcome.reasons == reasons
    assert result.outcome.exit_code == 3
    assert (result.text is not None) == text_kept


# --------------------------------------------------------------------------- the happy path


def test_four_reads_in_order_and_text_only_after_the_third() -> None:
    runner = happy_runner()
    parsed: list[IssueText] = []
    result = run(runner, parsed.append)
    assert result.outcome.status == "ok" and result.outcome.exit_code == 0
    assert result.stages_run == ("standing", "metadata", "text", "dependency")
    assert runner.queries[:3] == [STANDING_QUERY, METADATA_QUERY, TEXT_QUERY]
    assert len(runner.queries) == 4
    assert len(parsed) == 1 and parsed[0].title == "Add the widget"
    assert "Add the widget." in parsed[0].body
    assert "Add the widget" not in repr(parsed[0])


def test_repository_and_number_are_separate_arguments_never_issue_text() -> None:
    runner = happy_runner()
    run(runner)
    for call in runner.calls[2:5]:
        assert call[:3] == ["gh", "api", "graphql"]
        assert call.count("-f") == 3 and call.count("-F") == 1
        assert "owner=acme" in call and "name=widgets" in call and "n=42" in call
    dependency = runner.calls[5]
    assert dependency.count("-f") == 3 and dependency.count("-F") == 1
    assert "owner=acme" in dependency and "name=widgets" in dependency and "n0=7" in dependency
    assert all(isinstance(a, str) for c in runner.calls for a in c)


def test_invalid_number_makes_no_call() -> None:
    for number in (0, -3):
        runner = FakeRunner()
        result = run_staged_reads(REPO, number, runner=runner, parse=ready_parse())
        assert_refused(result, "invalid_request")
        assert runner.calls == []


def test_the_repository_is_a_parameter_and_is_never_parsed_from_a_remote() -> None:
    with pytest.raises(ValueError):
        run_staged_reads("not a repository", 1, runner=FakeRunner(), parse=ready_parse())


# --------------------------------------------------------------------------- gh and transport


def test_gh_missing_and_unauthenticated_stop_before_any_query() -> None:
    def runner_for(missing_at: str) -> FakeRunner:
        class R(FakeRunner):
            def __call__(self, argv: Sequence[str], cwd: Path | None) -> CommandResult:
                self.calls.append(list(argv))
                return CommandResult(1 if argv[1] == missing_at else 0)

        return R()

    missing = runner_for("--version")
    assert_failed(run(missing), "gh_missing")
    assert graphql_calls(missing) == 0
    unauthenticated = runner_for("auth")
    assert_failed(run(unauthenticated), "gh_unauthenticated")
    assert graphql_calls(unauthenticated) == 0


def test_not_logged_in_at_query_time_is_gh_unauthenticated() -> None:
    result = classify_answer(
        Stage.STANDING, CommandResult(1, "", "To get started with GitHub CLI, run: gh auth login")
    )
    assert (result.kind, result.code) == ("failed", "gh_unauthenticated")


def test_missing_executable_at_query_time_is_gh_missing() -> None:
    result = classify_answer(Stage.STANDING, CommandResult(127, "", "no such file"))
    assert (result.kind, result.code) == ("failed", "gh_missing")


TRANSPORT = [
    pytest.param(
        CommandResult(124, "", "command timed out after 120s"), "github_unreachable", id="timeout"
    ),
    pytest.param(
        CommandResult(1, "", "connection reset"), "github_unreachable", id="nonzero-no-body"
    ),
    pytest.param(
        CommandResult(1, "<html>bad gateway</html>", ""),
        "github_unreachable",
        id="nonzero-non-json",
    ),
    pytest.param(
        CommandResult(0, "<html>ok?</html>", ""), "github_response_invalid", id="zero-non-json"
    ),
    pytest.param(
        CommandResult(0, "[1, 2]", ""), "github_response_invalid", id="zero-json-not-object"
    ),
    pytest.param(
        CommandResult(1, "[1, 2]", ""), "github_unreachable", id="nonzero-json-not-object"
    ),
]


@pytest.mark.parametrize("stage_index", [0, 1, 2])
@pytest.mark.parametrize(("bad", "code"), TRANSPORT)
def test_transport_failures_at_every_read(stage_index: int, bad: CommandResult, code: str) -> None:
    good = [ok("standing_ok"), ok("metadata_ok"), ok("text_ok")]
    runner = FakeRunner(*good[:stage_index], bad)
    result = run(runner)
    assert_failed(result, code)
    assert graphql_calls(runner) == stage_index + 1


def test_a_failure_detail_never_carries_a_token_or_the_body() -> None:
    secret = "ghp_" + "a" * 36
    result = classify_answer(Stage.TEXT, CommandResult(1, "", f"token {secret} rejected"))
    assert secret not in result.detail
    boom = classify_answer(
        Stage.TEXT,
        CommandResult(1, json.dumps({"errors": [{"type": "X", "message": "SECRET BODY"}]}), ""),
    )
    assert "SECRET BODY" not in boom.detail


# --------------------------------------------------------------------------- 1.4 classification


def test_rule3_sole_number_not_found_is_issue_not_found_at_exit_1() -> None:
    runner = FakeRunner(replay("standing_not_found"))
    result = run(runner)
    assert_refused(result, "issue_not_found")
    assert result.outcome.code is None and graphql_calls(runner) == 1


def test_rule3_same_body_at_exit_0_gives_the_same_answer() -> None:
    _, body = fixture("standing_not_found")
    assert_refused(run(FakeRunner(answer(0, body))), "issue_not_found")


def not_found_error(path: list[str], kind: str = "NOT_FOUND") -> Body:
    return {"type": kind, "path": path, "message": "x"}


NUMBER_PATH = ["repository", "issueOrPullRequest"]
STANDING_NEGATIVES: dict[str, Body] = {
    "two-identical": with_data("standing_not_found")
    | {"errors": [not_found_error(NUMBER_PATH)] * 2},
    "two-different": {
        **fixture("standing_not_found")[1],
        "errors": [not_found_error(NUMBER_PATH), not_found_error(["repository", "other"])],
    },
    "plus-other-type": {
        **fixture("standing_not_found")[1],
        "errors": [not_found_error(NUMBER_PATH), not_found_error(NUMBER_PATH, "FORBIDDEN")],
    },
    "repository-path": {
        **fixture("standing_not_found")[1],
        "errors": [not_found_error(["repository"])],
    },
    "other-type-at-number": {
        **fixture("standing_not_found")[1],
        "errors": [not_found_error(NUMBER_PATH, "FORBIDDEN")],
    },
    "issue-missing": edit(
        "standing_not_found", lambda b: b["data"]["repository"].pop("issueOrPullRequest")
    ),
    "issue-not-null": edit(
        "standing_not_found",
        lambda b: b["data"]["repository"].update(issueOrPullRequest={"__typename": "Issue"}),
    ),
    "viewer-missing": edit("standing_not_found", lambda b: b["data"].pop("viewer")),
    "permission-missing": edit(
        "standing_not_found", lambda b: b["data"]["repository"].pop("viewerPermission")
    ),
}


@pytest.mark.parametrize("name", sorted(STANDING_NEGATIVES))
@pytest.mark.parametrize(
    ("exit_status", "code"), [(1, "github_unreachable"), (0, "github_response_invalid")]
)
def test_rule3_negatives_are_failed_never_issue_not_found(
    name: str, exit_status: int, code: str
) -> None:
    result = run(FakeRunner(answer(exit_status, STANDING_NEGATIVES[name])))
    assert_failed(result, code)
    assert result.outcome.reasons == ()


@pytest.mark.parametrize("stage", [1, 2])
def test_rule5_number_not_found_after_the_standing_read_is_failed(stage: int) -> None:
    good = [ok("standing_ok"), ok("metadata_ok")]
    status, body = fixture("standing_not_found")
    runner = FakeRunner(*good[:stage], answer(status, body))
    result = run(runner)
    assert_failed(result, "github_unreachable")
    assert result.outcome.reasons == ()


def test_a_pull_request_is_not_an_issue_and_ends_the_run() -> None:
    runner = FakeRunner(load_recorded("standing_1525"))
    result = run(runner)
    assert_refused(result, "not_an_issue")
    assert graphql_calls(runner) == 1


def test_a_pull_request_at_a_later_read_is_a_drift() -> None:
    pull = edit(
        "metadata_ok",
        lambda b: b["data"]["repository"].update(issueOrPullRequest={"__typename": "PullRequest"}),
    )
    result = run(FakeRunner(ok("standing_ok"), ok("metadata_ok", pull)))
    assert_failed(result, "issue_changed_during_read")


def test_any_other_graphql_error_is_failed() -> None:
    body = with_data("standing_ok") | {"errors": [not_found_error(["repository"], "FORBIDDEN")]}
    assert_failed(run(FakeRunner(answer(1, body))), "github_unreachable")
    assert_failed(run(FakeRunner(answer(0, body))), "github_response_invalid")


@pytest.mark.parametrize(
    "errors",
    [
        pytest.param(None, id="null"),
        pytest.param([], id="empty"),
        pytest.param("absent", id="absent"),
    ],
)
@pytest.mark.parametrize("name", ["standing_ok", "metadata_ok", "text_ok"])
def test_rule6_nonzero_exit_with_json_and_no_errors_is_failed(name: str, errors: Any) -> None:
    body = copy.deepcopy(fixture(name)[1])
    if errors != "absent":
        body["errors"] = errors
    index = ["standing_ok", "metadata_ok", "text_ok"].index(name)
    good = [ok("standing_ok"), ok("metadata_ok")]
    result = run(FakeRunner(*good[:index], answer(1, body)))
    assert_failed(result, "github_unreachable")


def test_rule6_same_bodies_at_exit_0_are_validated_as_usual() -> None:
    empties: tuple[list[Any] | None, ...] = (None, [])
    for errors in empties:
        body = copy.deepcopy(fixture("standing_ok")[1])
        body["errors"] = errors
        result = run(FakeRunner(answer(0, body), ok("metadata_ok"), ok("text_ok")))
        assert result.outcome.status == "ok"


def test_rule6_dependency_read_without_errors_at_nonzero_exit_is_failed() -> None:
    _, body = fixture("dependency_ok")
    result = read_dependencies(FakeRunner(answer(1, body)), REPO, [(REPO, 7), (REPO, 8)])
    assert result.outcome.status == "failed" and result.outcome.code == "github_unreachable"


# --------------------------------------------------------------------------- dependency read


def test_dependency_answers_are_accepted_for_the_identity_asked() -> None:
    runner = FakeRunner(replay("dependency_ok"))
    result = read_dependencies(runner, REPO, [("Acme/Widgets", 7), (REPO, 8), (REPO, 7)])
    assert result.outcome.status == "ok"
    assert result.value is not None
    assert [(f.number, f.state, f.state_reason) for f in result.value.facts] == [
        (7, "CLOSED", "COMPLETED"),
        (8, "OPEN", None),
    ]
    assert (
        "$n0" in runner.queries[0] and "$n1" in runner.queries[0] and "$n2" not in runner.queries[0]
    )
    assert "title" not in runner.queries[0] and "body" not in runner.queries[0]


def test_rule4_dependency_not_found_at_exit_1_is_unverifiable_and_never_unreachable() -> None:
    runner = FakeRunner(replay("dependency_not_found"))
    result = read_dependencies(runner, REPO, [(REPO, 7), (REPO, 999999)])
    assert result.outcome.status == "refused"
    assert result.outcome.reasons == ("dependency_unverifiable",)
    assert result.outcome.exit_code == 3
    assert result.value is not None
    assert result.value.unresolved_identities == ((REPO, 999999),)
    assert [f.number for f in result.value.facts] == [7]


def dependency_body(**aliases: Any) -> Body:
    return {"data": {"repository": aliases}}


D0 = fixture("dependency_ok")[1]["data"]["repository"]["d0"]
D1 = fixture("dependency_ok")[1]["data"]["repository"]["d1"]


def nf(alias: str) -> Body:
    return not_found_error(["repository", alias])


RULE4_NEGATIVES: dict[str, Body] = {
    "two-errors-same-alias": {**dependency_body(d0=D0, d1=None), "errors": [nf("d1"), nf("d1")]},
    "alias-not-asked": {**dependency_body(d0=D0, d1=None, d9=None), "errors": [nf("d9")]},
    "alias-not-null": {**dependency_body(d0=D0, d1=D1), "errors": [nf("d1")]},
    "alias-absent": {**dependency_body(d0=D0), "errors": [nf("d1")]},
    "other-type": {
        **dependency_body(d0=D0, d1=None),
        "errors": [not_found_error(["repository", "d1"], "FORBIDDEN")],
    },
    "other-path": {**dependency_body(d0=D0, d1=None), "errors": [not_found_error(["repository"])]},
    "deeper-path": {
        **dependency_body(d0=D0, d1=None),
        "errors": [not_found_error(["repository", "d1", "state"])],
    },
    "with-other-error": {
        **dependency_body(d0=D0, d1=None),
        "errors": [nf("d1"), not_found_error(["repository", "d0"], "FORBIDDEN")],
    },
    "repository-missing": {"data": {}, "errors": [nf("d1")]},
    "the-standing-shape": {**fixture("standing_not_found")[1]},
}


@pytest.mark.parametrize("name", sorted(RULE4_NEGATIVES))
@pytest.mark.parametrize(
    ("exit_status", "code"), [(1, "github_unreachable"), (0, "github_response_invalid")]
)
def test_rule4_negatives_fail_the_whole_dependency_read(
    name: str, exit_status: int, code: str
) -> None:
    result = read_dependencies(
        FakeRunner(answer(exit_status, RULE4_NEGATIVES[name])), REPO, [(REPO, 7), (REPO, 8)]
    )
    assert result.outcome.status == "failed" and result.outcome.code == code
    assert result.value is None


def test_rule4_two_different_null_aliases_each_named_are_both_unverifiable() -> None:
    body = {**dependency_body(d0=None, d1=None), "errors": [nf("d0"), nf("d1")]}
    result = read_dependencies(FakeRunner(answer(1, body)), REPO, [(REPO, 7), (REPO, 8)])
    assert result.outcome.reasons == ("dependency_unverifiable",)
    assert result.value is not None and len(result.value.unresolved) == 2


def test_the_two_rules_cannot_both_fire() -> None:
    standing_shape = fixture("standing_not_found")
    assert (
        classify_answer(Stage.DEPENDENCY, answer(*standing_shape), aliases=["d0"]).kind == "failed"
    )
    dependency_shape = fixture("dependency_not_found")
    assert classify_answer(Stage.STANDING, answer(*dependency_shape)).kind == "failed"


def test_a_dependency_answering_with_another_identity_is_unverifiable() -> None:
    wrong = copy.deepcopy(D0) | {"number": 99}
    result = read_dependencies(
        FakeRunner(answer(0, dependency_body(d0=wrong, d1=D1))), REPO, [(REPO, 7), (REPO, 8)]
    )
    assert result.outcome.reasons == ("dependency_unverifiable",)
    assert result.value is not None and result.value.unresolved_identities == ((REPO, 7),)


def test_another_repository_is_never_asked_about() -> None:
    runner = FakeRunner(answer(0, dependency_body(d0=D0)))
    result = read_dependencies(runner, REPO, [("other/repo", 7), (REPO, 7)])
    assert result.outcome.reasons == ("dependency_unverifiable",)
    assert result.value is not None and result.value.unresolved_identities == (("other/repo", 7),)
    assert "$n1" not in runner.queries[0]


def test_more_than_25_dependencies_are_unverifiable_with_no_call() -> None:
    runner = FakeRunner()
    result = read_dependencies(runner, REPO, [(REPO, n) for n in range(1, 27)])
    assert result.outcome.reasons == ("dependency_unverifiable",)
    assert graphql_calls(runner) == 0


# --------------------------------------------------------------------------- 1.3 completeness and shape


def incomplete(connection: str, **changes: Any) -> Body:
    def mutate(body: Body) -> None:
        issue_of(body)[connection].update(changes)

    return edit("metadata_ok", mutate)


SHAPE_CASES = [
    pytest.param(
        incomplete("labels", pageInfo={"hasNextPage": True}),
        "github_response_incomplete",
        id="labels-next-page",
    ),
    pytest.param(
        incomplete("labels", totalCount=101), "github_response_incomplete", id="labels-total"
    ),
    pytest.param(
        incomplete("blockedBy", pageInfo={"hasNextPage": True}),
        "github_response_incomplete",
        id="blockers-next-page",
    ),
    pytest.param(
        incomplete("userContentEdits", totalCount=130),
        "github_response_incomplete",
        id="edits-total",
    ),
    pytest.param(
        incomplete("timelineItems", pageInfo={"hasNextPage": True}),
        "github_response_incomplete",
        id="events-next-page",
    ),
    pytest.param(
        with_issue("metadata_ok", labels={"nodes": "type/story"}),
        "github_response_invalid",
        id="labels-not-a-list",
    ),
    pytest.param(
        with_issue(
            "metadata_ok",
            labels={"totalCount": 1, "pageInfo": {"hasNextPage": False}, "nodes": {"name": "x"}},
        ),
        "github_response_invalid",
        id="labels-nodes-object",
    ),
    pytest.param(
        with_issue("metadata_ok", labels=None), "github_response_invalid", id="labels-null"
    ),
    pytest.param(incomplete("labels", pageInfo={}), "github_response_invalid", id="no-hasNextPage"),
    pytest.param(
        edit("metadata_ok", lambda b: issue_of(b).pop("author")),
        "github_response_invalid",
        id="author-missing",
    ),
    pytest.param(
        with_issue("metadata_ok", author={"__typename": "User", "login": "octo"}),
        "github_response_invalid",
        id="user-without-id",
    ),
    pytest.param(
        edit("metadata_ok", lambda b: issue_of(b).pop("updatedAt")),
        "github_response_invalid",
        id="updatedAt-missing",
    ),
    pytest.param(
        with_issue(
            "metadata_ok",
            blockedBy={
                "totalCount": 1,
                "pageInfo": {"hasNextPage": False},
                "nodes": [{"number": 7}],
            },
        ),
        "github_response_invalid",
        id="blocker-without-repository",
    ),
    pytest.param(
        with_issue(
            "metadata_ok",
            blockedBy={
                "totalCount": 1,
                "pageInfo": {"hasNextPage": False},
                "nodes": [{"repository": {"nameWithOwner": "a/b"}}],
            },
        ),
        "github_response_invalid",
        id="blocker-without-number",
    ),
    pytest.param(
        edit("metadata_ok", lambda b: b["data"].pop("viewer")),
        "github_response_invalid",
        id="viewer-missing",
    ),
    pytest.param(
        edit("metadata_ok", lambda b: b["data"].pop("repository")),
        "github_response_invalid",
        id="repository-missing",
    ),
]


@pytest.mark.parametrize(("body", "code"), SHAPE_CASES)
def test_metadata_shape_and_completeness(body: Body, code: str) -> None:
    runner = FakeRunner(ok("standing_ok"), ok("metadata_ok", body))
    assert_failed(run(runner), code)
    assert graphql_calls(runner) == 2


def test_a_missing_author_at_the_standing_read_is_invalid() -> None:
    body = edit("standing_ok", lambda b: issue_of(b).pop("author"))
    assert_failed(run(FakeRunner(ok("standing_ok", body))), "github_response_invalid")


def test_text_without_title_or_body_is_invalid() -> None:
    body = edit("text_ok", lambda b: issue_of(b).pop("body"))
    result = run(FakeRunner(ok("standing_ok"), ok("metadata_ok"), ok("text_ok", body)))
    assert_failed(result, "github_response_invalid")


# --------------------------------------------------------------------------- 1.3 drift


GHOST: Body | None = None
OTHER_USER = {"__typename": "User", "login": "mallory", "databaseId": 9}


def changed_metadata(**changes: Any) -> Body:
    return with_issue("metadata_ok", **changes)


def metadata_with_viewer(viewer: Body) -> Body:
    return with_data("metadata_ok", viewer=viewer)


def with_permission(name: str, permission: str) -> Body:
    return with_repo(name, viewerPermission=permission)


def labelled(*names: str) -> Body:
    return {
        "totalCount": len(names),
        "pageInfo": {"hasNextPage": False},
        "nodes": [{"name": n} for n in names],
    }


def page(nodes: list[Body]) -> Body:
    return {"totalCount": len(nodes), "pageInfo": {"hasNextPage": False}, "nodes": nodes}


FOREIGN_EDIT = page(
    [
        {"deletedAt": None, "editor": {"__typename": "User", "login": "octo", "databaseId": 1001}},
        {"deletedAt": None, "editor": OTHER_USER},
    ]
)
NEW_BLOCKER = page(
    [
        {"number": 7, "repository": {"nameWithOwner": "acme/widgets"}},
        {"number": 8, "repository": {"nameWithOwner": "acme/widgets"}},
    ]
)

# (name, body for metadata read, expected kinds); each differs from standing only here.
METADATA_DRIFT = [
    pytest.param(changed_metadata(state="CLOSED"), ("state",), id="state"),
    pytest.param(with_permission("metadata_ok", "READ"), ("permission",), id="permission-drop"),
    pytest.param(changed_metadata(author=OTHER_USER), ("author",), id="author"),
    pytest.param(changed_metadata(author=GHOST), ("author",), id="author-deleted"),
    pytest.param(
        metadata_with_viewer({"login": "someone-else", "databaseId": 1001}),
        ("operator",),
        id="login",
    ),
    pytest.param(
        metadata_with_viewer({"login": "octo", "databaseId": 2002}), ("operator",), id="login-id"
    ),
]


@pytest.mark.parametrize(("body", "kinds"), METADATA_DRIFT)
def test_metadata_drift_from_standing_is_failed_before_any_rule(
    body: Body, kinds: tuple[str, ...]
) -> None:
    runner = FakeRunner(ok("standing_ok"), ok("metadata_ok", body))
    result = run(runner)
    assert_failed(result, "issue_changed_during_read")
    assert result.outcome.reasons == ()
    for kind in kinds:
        assert kind in result.outcome.changed
    assert graphql_calls(runner) == 2


def test_permission_lost_at_the_metadata_read_never_queries_text() -> None:
    runner = FakeRunner(
        ok("standing_ok"), ok("metadata_ok", with_permission("metadata_ok", "READ"))
    )
    result = run(runner)
    assert result.outcome.changed == ("permission",)
    assert runner.queries == [STANDING_QUERY, METADATA_QUERY]
    assert TEXT_QUERY not in runner.queries


def test_a_foreign_edit_already_at_the_metadata_read_is_refused_not_failed() -> None:
    body = changed_metadata(userContentEdits=FOREIGN_EDIT)
    runner = FakeRunner(ok("standing_ok"), ok("metadata_ok", body))
    assert_refused(run(runner), "body_edited_by_other")
    assert TEXT_QUERY not in runner.queries


TEXT_DRIFT = [
    pytest.param(
        with_issue("text_ok", userContentEdits=FOREIGN_EDIT), "body_edit", id="foreign-revision"
    ),
    pytest.param(
        with_issue("text_ok", labels=labelled("type/story", "size:M", "extra")),
        "labels",
        id="label",
    ),
    pytest.param(with_issue("text_ok", state="CLOSED"), "state", id="state"),
    pytest.param(with_issue("text_ok", blockedBy=NEW_BLOCKER), "blockers", id="blocker"),
    pytest.param(
        with_data("text_ok", viewer={"login": "renamed", "databaseId": 1001}),
        "operator",
        id="login",
    ),
    pytest.param(with_permission("text_ok", "READ"), "permission", id="permission-drop"),
    pytest.param(with_issue("text_ok", author=OTHER_USER), "author", id="author"),
]


@pytest.mark.parametrize(("body", "kind"), TEXT_DRIFT)
def test_text_snapshot_changed_since_the_metadata_read(body: Body, kind: str) -> None:
    parsed: list[IssueText] = []
    runner = FakeRunner(ok("standing_ok"), ok("metadata_ok"), ok("text_ok", body))
    result = run(runner, parsed.append)
    assert_failed(result, "issue_changed_during_read")
    assert kind in result.outcome.changed
    assert parsed == [] and result.text is None
    assert result.outcome.reasons == ()
    # The changed text is gone: in the outcome, its detail and the whole result.
    assert "Add the widget" not in repr(result) and "Add the widget" not in result.outcome.detail


@pytest.mark.parametrize(
    ("body", "kind"),
    [
        pytest.param(with_permission("metadata_ok", "READ"), "permission", id="permission"),
        pytest.param(changed_metadata(author=OTHER_USER), "author", id="author"),
        pytest.param(changed_metadata(state="CLOSED"), "state", id="state"),
    ],
)
def test_metadata_and_text_agree_with_each_other_and_both_differ_from_standing(
    body: Body, kind: str
) -> None:
    text_body = copy.deepcopy(fixture("text_ok")[1])
    if kind == "permission":
        text_body["data"]["repository"]["viewerPermission"] = "READ"
    else:
        issue_of(text_body).update({kind if kind != "author" else "author": issue_of(body)[kind]})
    runner = FakeRunner(ok("standing_ok"), ok("metadata_ok", body))
    assert_failed(run(runner), "issue_changed_during_read")
    assert TEXT_QUERY not in runner.queries
    # The text-stage comparison with standing is the second line of defence on its own.
    standing = intake_reads.read_standing(FakeRunner(ok("standing_ok")), REPO, 42).value
    assert standing is not None
    metadata_runner = FakeRunner(ok("metadata_ok"))
    metadata = intake_reads.read_metadata(metadata_runner, REPO, 42, standing).value
    assert metadata is not None
    guarded = intake_reads.read_text(
        FakeRunner(ok("text_ok", text_body)), REPO, 42, standing, metadata
    )
    assert guarded.outcome.code == "issue_changed_during_read"
    assert guarded.value is None


def test_updated_at_alone_changing_is_a_drift() -> None:
    body = with_issue("text_ok", updatedAt="2026-12-11T00:00:00Z")
    result = run(FakeRunner(ok("standing_ok"), ok("metadata_ok"), ok("text_ok", body)))
    assert_failed(result, "issue_changed_during_read")


def test_a_pull_request_at_the_text_read_is_a_drift() -> None:
    body = edit(
        "text_ok",
        lambda b: b["data"]["repository"].update(issueOrPullRequest={"__typename": "PullRequest"}),
    )
    result = run(FakeRunner(ok("standing_ok"), ok("metadata_ok"), ok("text_ok", body)))
    assert_failed(result, "issue_changed_during_read")


def test_the_text_comparison_catches_a_drop_from_standing_even_when_metadata_matches_text() -> None:
    standing = intake_reads.read_standing(FakeRunner(ok("standing_ok")), REPO, 42).value
    assert standing is not None
    degraded = with_permission("metadata_ok", "READ")
    metadata = intake_reads.read_metadata(
        FakeRunner(ok("metadata_ok", degraded)), REPO, 42, standing
    )
    assert metadata.outcome.code == "issue_changed_during_read"


# --------------------------------------------------------------------------- 2.1 operator and provenance


def standing_with(**issue_fields: Any) -> Body:
    return with_issue("standing_ok", **issue_fields)


STANDING_REFUSALS = [
    pytest.param(
        with_permission("standing_ok", "READ"), "operator_not_authorised", id="read-permission"
    ),
    pytest.param(with_permission("standing_ok", "TRIAGE"), "operator_not_authorised", id="triage"),
    pytest.param(
        standing_with(author={"__typename": "User", "login": "octo", "databaseId": 77}),
        "not_operator_authored",
        id="same-login-different-id",
    ),
    pytest.param(
        standing_with(author={"__typename": "User", "login": "mallory", "databaseId": 1001}),
        "not_operator_authored",
        id="same-id-different-login",
    ),
    pytest.param(
        standing_with(author={"__typename": "Bot", "login": "dependabot"}),
        "not_operator_authored",
        id="bot-author",
    ),
    pytest.param(
        standing_with(author={"__typename": "Organization", "login": "octo"}),
        "not_operator_authored",
        id="organisation-author",
    ),
    pytest.param(standing_with(author=GHOST), "not_operator_authored", id="ghost-author"),
]


@pytest.mark.parametrize(("body", "reason"), STANDING_REFUSALS)
def test_standing_refusals_stop_before_metadata_and_text(body: Body, reason: str) -> None:
    parsed: list[IssueText] = []
    runner = FakeRunner(ok("standing_ok", body))
    result = run(runner, parsed.append)
    assert_refused(result, reason)
    assert runner.queries == [STANDING_QUERY]
    assert parsed == []


@pytest.mark.parametrize("permission", ["ADMIN", "MAINTAIN", "WRITE"])
def test_write_permissions_are_accepted(permission: str) -> None:
    runner = FakeRunner(
        ok("standing_ok", with_permission("standing_ok", permission)),
        ok("metadata_ok", with_permission("metadata_ok", permission)),
        ok("text_ok", with_permission("text_ok", permission)),
    )
    assert run(runner).outcome.status == "ok"


def test_standing_refusals_are_reported_together_in_table_order() -> None:
    body = with_repo("standing_ok", viewerPermission="READ")
    issue_of(body)["author"] = OTHER_USER
    assert_refused(
        run(FakeRunner(ok("standing_ok", body))), "operator_not_authorised", "not_operator_authored"
    )


def metadata_refusal(**fields: Any) -> FakeRunner:
    return FakeRunner(
        ok("standing_ok"), ok("metadata_ok", with_issue("metadata_ok", **fields)), ok("text_ok")
    )


EDITOR = {"__typename": "User", "login": "octo", "databaseId": 1001}
REVISION_REFUSALS = [
    pytest.param(
        page([{"deletedAt": None, "editor": EDITOR}, {"deletedAt": None, "editor": OTHER_USER}]),
        id="foreign-editor",
    ),
    pytest.param(page([{"deletedAt": None, "editor": None}]), id="unattributed"),
    pytest.param(
        page([{"deletedAt": "2026-12-01T00:00:00Z", "editor": EDITOR}]), id="hidden-revision"
    ),
    pytest.param(
        page([{"deletedAt": None, "editor": {**EDITOR, "databaseId": 5}}]), id="same-login-other-id"
    ),
    pytest.param(
        page([{"deletedAt": None, "editor": {"__typename": "Bot", "login": "octo"}}]),
        id="bot-editor",
    ),
]


@pytest.mark.parametrize("revisions", REVISION_REFUSALS)
def test_body_edit_history_refusals(revisions: Body) -> None:
    runner = metadata_refusal(userContentEdits=revisions)
    assert_refused(run(runner), "body_edited_by_other")
    assert TEXT_QUERY not in runner.queries


def story_events(*events: Body) -> Body:
    return page(list(events))


def event(kind: str, actor: Body | None, at: str, tag: str = "type/story") -> Body:
    return {"__typename": kind, "createdAt": at, "label": {"name": tag}, "actor": actor}


#: The synthetic issue has this label, and GitHub records who applied every label.
SIZE_EVENT = event("LabeledEvent", EDITOR, "2026-12-08T08:00:00Z", tag="size:M")


def test_a_label_removed_after_being_applied_is_missing_not_foreign() -> None:
    timeline = story_events(
        SIZE_EVENT,
        event("LabeledEvent", EDITOR, "2026-12-09T09:00:00Z"),
        event("UnlabeledEvent", EDITOR, "2026-12-10T09:00:00Z"),
    )
    runner = metadata_refusal(timelineItems=timeline, labels=labelled("size:M"))
    assert_refused(run(runner), "missing_story_label")


@pytest.mark.parametrize("actor", [EDITOR, OTHER_USER, None])
def test_only_the_operator_may_set_the_size(actor: Body | None) -> None:
    events = [event("LabeledEvent", EDITOR, "2026-12-09T09:00:00Z")]
    if actor is not None:
        events.append(event("LabeledEvent", actor, "2026-12-09T10:00:00Z", tag="size:L"))
    fields = {"timelineItems": story_events(*events), "labels": labelled("type/story", "size:L")}
    replies = [ok("standing_ok")]
    replies += [ok(name, with_issue(name, **fields)) for name in ("metadata_ok", "text_ok")]
    result = run(FakeRunner(*replies))
    if actor is EDITOR:
        assert result.outcome.status == "ok", result.outcome
    else:
        assert_refused(result, "label_applied_by_other")


def test_a_label_applied_by_another_actor_is_refused() -> None:
    timeline = story_events(event("LabeledEvent", OTHER_USER, "2026-12-09T09:00:00Z"))
    assert_refused(run(metadata_refusal(timelineItems=timeline)), "label_applied_by_other")


def test_a_label_with_no_event_or_a_deleted_actor_is_refused() -> None:
    assert_refused(run(metadata_refusal(timelineItems=page([]))), "label_applied_by_other")
    ghost = story_events(event("LabeledEvent", None, "2026-12-09T09:00:00Z"))
    assert_refused(run(metadata_refusal(timelineItems=ghost)), "label_applied_by_other")


def test_the_latest_label_event_decides_and_order_is_by_time() -> None:
    timeline = story_events(
        SIZE_EVENT,
        event("LabeledEvent", EDITOR, "2026-12-11T09:00:00Z"),
        event("LabeledEvent", OTHER_USER, "2026-12-09T09:00:00Z"),
    )
    assert run(metadata_refusal(timelineItems=timeline)).outcome.status != "refused"
    relabelled = story_events(
        event("LabeledEvent", EDITOR, "2026-12-09T09:00:00Z"),
        event("LabeledEvent", OTHER_USER, "2026-12-11T09:00:00Z"),
    )
    assert_refused(run(metadata_refusal(timelineItems=relabelled)), "label_applied_by_other")


def test_other_labels_events_do_not_vouch_for_the_story_label() -> None:
    timeline = story_events(event("LabeledEvent", EDITOR, "2026-12-09T09:00:00Z", tag="size:M"))
    assert_refused(run(metadata_refusal(timelineItems=timeline)), "label_applied_by_other")


def test_tier_one_and_two_refusals_never_reach_the_text_stage_or_the_parser() -> None:
    cases = [
        FakeRunner(ok("standing_ok", with_permission("standing_ok", "READ"))),
        FakeRunner(ok("standing_ok", standing_with(author=OTHER_USER))),
        FakeRunner(load_recorded("standing_1525")),
        FakeRunner(replay("standing_not_found")),
        metadata_refusal(userContentEdits=page([{"deletedAt": None, "editor": None}])),
        metadata_refusal(labels=labelled("size:M")),
    ]
    for runner in cases:
        parsed: list[IssueText] = []
        result = run(runner, parsed.append)
        assert result.outcome.status == "refused"
        assert parsed == [] and result.text is None
        assert TEXT_QUERY not in runner.queries


# --------------------------------------------------------------------------- 3.1 scope


def scope(*names: str, state: str = "OPEN") -> FakeRunner:
    timeline = story_events(
        *(
            event("LabeledEvent", EDITOR, "2026-12-09T09:00:00Z", tag=n)
            for n in names
            if n == "type/story" or n.startswith("size:")
        )
    )
    metadata = with_issue(
        "metadata_ok", labels=labelled(*names), state=state, timelineItems=timeline
    )
    standing = standing_with(state=state)
    text = with_issue("text_ok", labels=labelled(*names), state=state, timelineItems=timeline)
    return FakeRunner(ok("standing_ok", standing), ok("metadata_ok", metadata), ok("text_ok", text))


def test_closed_is_issue_closed() -> None:
    assert_refused(run(scope("type/story", state="CLOSED")), "issue_closed")


def test_missing_story_label() -> None:
    assert_refused(run(scope("size:M")), "missing_story_label")


def test_operator_only() -> None:
    assert_refused(run(scope("type/story", "operator-only")), "operator_only")


def test_epic() -> None:
    assert_refused(run(scope("type/story", "epic")), "epic_issue")


def test_oversized_is_needs_splitting() -> None:
    assert_refused(run(scope("type/story", "size:XL")), "needs_splitting")


@pytest.mark.parametrize("labels", [(), ("size:XS",), ("size:S",), ("size:M",), ("size:L",)])
def test_no_size_label_is_required_and_up_to_l_is_accepted(labels: tuple[str, ...]) -> None:
    runner = scope("type/story", *labels)
    assert run(runner).outcome.status == "ok"


def test_scope_reasons_are_reported_together_in_table_order() -> None:
    runner = scope("type/story", "operator-only", "size:XL")
    assert_refused(run(runner), "operator_only", "needs_splitting")
    every = scope("operator-only", "epic", "size:XL", state="CLOSED")
    assert_refused(
        run(every),
        "issue_closed",
        "missing_story_label",
        "operator_only",
        "epic_issue",
        "needs_splitting",
    )


def test_an_operator_only_story_with_no_goal_reports_only_operator_only() -> None:
    runner = scope("type/story", "operator-only")
    empty = with_issue("text_ok", body="")
    runner.answers[-1] = ok("text_ok", empty)
    result = run(runner)
    assert_refused(result, "operator_only")
    assert TEXT_QUERY not in runner.queries


def test_provenance_and_scope_share_one_tier_in_table_order() -> None:
    timeline = story_events(event("LabeledEvent", OTHER_USER, "2026-12-09T09:00:00Z"))
    body = with_issue(
        "metadata_ok",
        labels=labelled("type/story", "operator-only", "size:XL"),
        timelineItems=timeline,
        userContentEdits=FOREIGN_EDIT,
    )
    assert_refused(
        run(FakeRunner(ok("standing_ok"), ok("metadata_ok", body))),
        "body_edited_by_other",
        "label_applied_by_other",
        "operator_only",
        "needs_splitting",
    )


# --------------------------------------------------------------------------- query inspection


def selected_fields(query: str) -> set[str]:
    return set(__import__("re").findall(r"[A-Za-z_]+", query))


@pytest.mark.parametrize("query", [STANDING_QUERY, METADATA_QUERY])
def test_standing_and_metadata_queries_select_no_text(query: str) -> None:
    words = selected_fields(query)
    assert not {"title", "body", "bodyText", "bodyHTML", "comments", "diff"} & words


@pytest.mark.parametrize("query", [STANDING_QUERY, METADATA_QUERY, TEXT_QUERY])
def test_no_query_selects_comments_or_revision_text(query: str) -> None:
    words = selected_fields(query)
    assert not {"comments", "diff", "bodyText", "bodyHTML"} & words
    assert "userContentEdits" not in words or "diff" not in words


def test_standing_query_selects_only_the_standing_facts() -> None:
    words = selected_fields(STANDING_QUERY)
    assert not {"labels", "timelineItems", "blockedBy", "userContentEdits", "updatedAt"} & words
    assert {"viewer", "viewerPermission", "issueOrPullRequest", "state", "author"} <= words


def test_text_is_requested_by_the_text_query_alone() -> None:
    assert {"title", "body"} <= selected_fields(TEXT_QUERY)
    assert {
        "viewer",
        "viewerPermission",
        "author",
        "state",
        "labels",
        "blockedBy",
    } <= selected_fields(TEXT_QUERY)


def test_every_query_is_a_plain_query() -> None:
    queries = [STANDING_QUERY, METADATA_QUERY, TEXT_QUERY, intake_reads._dependency_query(3)]
    for query in queries:
        assert query.lstrip().startswith("query(")
        assert "mutation" not in query.lower() and "subscription" not in query.lower()


# --------------------------------------------------------------------------- forbidden verbs

FORBIDDEN_NAME_PARTS = (
    "merge",
    "approve",
    "close",
    "label",
    "comment",
    "assign",
    "edit",
    "create",
    "push",
    "mutation",
)
FORBIDDEN_ARGV_LITERALS = frozenset(
    {
        "merge",
        "--approve",
        "close",
        "reopen",
        "--add-label",
        "add-label",
        "comment",
        "edit",
        "create",
        "mutation",
        "-X",
        "--method",
        "PATCH",
        "POST",
        "PUT",
        "DELETE",
        "push",
    }
)
EXPECTED_PUBLIC = {
    "classify_answer",
    "check_gh",
    "read_standing",
    "read_metadata",
    "read_text",
    "read_dependencies",
    "run_staged_reads",
    "standing_reasons",
    "provenance_reasons",
    "scope_reasons",
    "metadata_reasons",
}


def public_callables() -> list[str]:
    names: list[str] = []
    for name, obj in vars(intake_reads).items():
        if name.startswith("_") or getattr(obj, "__module__", None) != intake_reads.__name__:
            continue
        if inspect.isfunction(obj) or inspect.isclass(obj):
            names.append(name)
        if inspect.isclass(obj):
            names.extend(
                f"{name}.{m}" for m, v in vars(obj).items() if not m.startswith("_") and callable(v)
            )
    return names


def all_defined_names() -> list[str]:
    """Every def and class in the source, private ones included."""
    tree = ast.parse(inspect.getsource(intake_reads))
    return [
        n.name
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    ]


def forbidden_names(names: list[str]) -> list[str]:
    return [
        n for n in names if any(p in n.rsplit(".", 1)[-1].lower() for p in FORBIDDEN_NAME_PARTS)
    ]


def string_constants(source: str) -> list[str]:
    return [
        n.value
        for n in ast.walk(ast.parse(source))
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    ]


def test_public_surface_has_no_forbidden_verb() -> None:
    names = public_callables()
    assert set(names) >= EXPECTED_PUBLIC
    assert forbidden_names(names) == []
    assert forbidden_names(all_defined_names()) == []


def test_source_has_no_forbidden_argv_literal_and_no_mutation_literal() -> None:
    constants = string_constants(inspect.getsource(intake_reads))
    assert sorted(c for c in constants if c in FORBIDDEN_ARGV_LITERALS) == []
    assert [c for c in constants if "mutation" in c.lower()] == []


@pytest.mark.parametrize(
    "verb",
    [
        "merge_pr",
        "approve",
        "close_issue",
        "add_label",
        "comment_on",
        "assign_to",
        "edit_body",
        "create_issue",
        "push_ref",
        "mutation_x",
    ],
)
def test_the_deny_list_catches_each_forbidden_name(verb: str) -> None:
    assert forbidden_names([f"Client.{verb}"]) == [f"Client.{verb}"]


def test_the_deny_list_allows_the_read_names() -> None:
    assert forbidden_names(sorted(EXPECTED_PUBLIC)) == []


def test_the_only_commands_issued_are_version_auth_status_and_graphql_queries() -> None:
    runner = happy_runner()
    run(runner)
    dependency = FakeRunner(replay("dependency_ok"))
    read_dependencies(dependency, REPO, [(REPO, 7), (REPO, 8)])
    for call in runner.calls + dependency.calls:
        assert call[0] == "gh"
        assert call[1:3] in (["api", "graphql"], ["auth", "status"]) or call[1] == "--version"
        assert not {"-X", "--method", "--input"} & set(call)
        assert not set(FORBIDDEN_ARGV_LITERALS) & set(call)
        if call[1] == "api":
            assert call[2] == "graphql"
            query = next(a for a in call if a.startswith("query="))
            assert query.startswith("query=query(")
    assert isinstance(Outcome("ok"), Outcome)


def test_the_module_reads_no_token_and_parses_no_remote() -> None:
    source = inspect.getsource(intake_reads)
    for needle in ("GH_TOKEN", "GITHUB_TOKEN", "os.environ", 'git", "remote', "remote get-url"):
        assert needle not in source


# --------------------------------------------------------------------------- round 2: malformed dependency facts


def dependency_with(**fields: Any) -> Body:
    """The first dependency node of the synthetic answer, with some fields replaced."""
    return dependency_body(d0=copy.deepcopy(D0) | fields, d1=D1)


def read_two(body: Body) -> Any:
    return read_dependencies(FakeRunner(answer(0, body)), REPO, [(REPO, 7), (REPO, 8)])


def assert_invalid_dependency(result: Any) -> None:
    assert result.outcome.status == "failed", result.outcome
    assert result.outcome.code == "github_response_invalid", result.outcome
    assert result.outcome.exit_code == 4
    assert result.value is None


@pytest.mark.parametrize(
    "number",
    [
        pytest.param(True, id="json-true"),
        pytest.param(7.0, id="float-7.0"),
        pytest.param("7", id="string"),
        pytest.param(None, id="null"),
        pytest.param([7], id="list"),
    ],
)
def test_a_dependency_number_must_be_a_json_integer(number: Any) -> None:
    assert_invalid_dependency(read_two(dependency_with(number=number)))


def test_json_true_is_not_the_integer_one() -> None:
    body = dependency_body(d0=copy.deepcopy(D0) | {"number": True})
    result = read_dependencies(FakeRunner(answer(0, body)), REPO, [(REPO, 1)])
    assert_invalid_dependency(result)


def test_a_dependency_repository_must_be_an_object_with_a_name() -> None:
    assert_invalid_dependency(read_two(dependency_with(repository=None)))
    assert_invalid_dependency(read_two(dependency_with(repository={"nameWithOwner": 7})))
    assert_invalid_dependency(read_two(dependency_with(repository={})))


def test_a_missing_state_reason_key_is_invalid_but_an_explicit_null_is_not() -> None:
    open_node = copy.deepcopy(D1)
    assert "stateReason" in open_node and open_node["stateReason"] is None
    del open_node["stateReason"]
    assert_invalid_dependency(read_two(dependency_body(d0=D0, d1=open_node)))
    explicit = read_two(dependency_body(d0=D0, d1=D1))
    assert explicit.outcome.status == "ok"


@pytest.mark.parametrize(
    "state",
    [
        pytest.param("open", id="lowercase"),
        pytest.param("MERGED", id="a-pr-state"),
        pytest.param("", id="empty"),
        pytest.param(None, id="null"),
        pytest.param(1, id="not-a-string"),
    ],
)
def test_an_issue_state_must_be_in_the_enum(state: Any) -> None:
    assert_invalid_dependency(read_two(dependency_with(state=state)))


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        pytest.param("CLOSED", "WONT_FIX", id="unknown-reason"),
        pytest.param("CLOSED", "REOPENED", id="closed-reopened"),
        pytest.param("OPEN", "COMPLETED", id="open-completed"),
        pytest.param("OPEN", "NOT_PLANNED", id="open-not-planned"),
        pytest.param("CLOSED", 3, id="reason-not-a-string"),
    ],
)
def test_a_state_reason_must_belong_to_the_state(state: str, reason: Any) -> None:
    assert_invalid_dependency(read_two(dependency_with(state=state, stateReason=reason)))


@pytest.mark.parametrize("state", ["OPEN", "CLOSED"])
@pytest.mark.parametrize("reason", [None, "REOPENED", "COMPLETED", "NOT_PLANNED", "DUPLICATE"])
def test_the_consistent_state_and_reason_pairs_are_accepted(state: str, reason: str | None) -> None:
    consistent = {
        "OPEN": (None, "REOPENED"),
        "CLOSED": (None, "COMPLETED", "NOT_PLANNED", "DUPLICATE"),
    }
    result = read_two(dependency_with(state=state, stateReason=reason))
    assert (result.outcome.status == "ok") == (reason in consistent[state])


def pull_request(number: int = 7, **fields: Any) -> Body:
    node = {
        "__typename": "PullRequest",
        "number": number,
        "repository": {"nameWithOwner": REPO},
        "prState": "MERGED",
        "merged": True,
    }
    return node | fields


def test_a_consistent_pull_request_is_accepted() -> None:
    result = read_two(dependency_body(d0=pull_request(), d1=D1))
    assert result.outcome.status == "ok"
    fact = result.value.facts[0]
    assert (fact.kind, fact.state, fact.merged, fact.state_reason) == (
        "PullRequest",
        "MERGED",
        True,
        None,
    )
    closed = read_two(dependency_body(d0=pull_request(prState="CLOSED", merged=False), d1=D1))
    assert closed.outcome.status == "ok"


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"prState": "MERGED", "merged": False}, id="merged-state-not-merged"),
        pytest.param({"prState": "OPEN", "merged": True}, id="open-but-merged"),
        pytest.param({"prState": "CLOSED", "merged": True}, id="closed-but-merged"),
        pytest.param({"prState": "DRAFT", "merged": False}, id="unknown-state"),
        pytest.param({"prState": "merged", "merged": True}, id="lowercase-state"),
        pytest.param({"prState": None, "merged": True}, id="null-state"),
        pytest.param({"prState": "MERGED", "merged": "true"}, id="merged-string"),
        pytest.param({"prState": "MERGED", "merged": None}, id="merged-null"),
        pytest.param({"prState": "MERGED", "merged": 1}, id="merged-int"),
    ],
)
def test_an_inconsistent_pull_request_answer_is_invalid(fields: Body) -> None:
    assert_invalid_dependency(read_two(dependency_body(d0=pull_request(**fields), d1=D1)))


@pytest.mark.parametrize("missing", ["prState", "merged", "number", "repository", "__typename"])
def test_a_missing_required_dependency_key_is_invalid(missing: str) -> None:
    node = pull_request()
    del node[missing]
    assert_invalid_dependency(read_two(dependency_body(d0=node, d1=D1)))


def test_an_unexpected_dependency_typename_is_invalid_not_unresolved() -> None:
    assert_invalid_dependency(read_two(dependency_with(__typename="Discussion")))


def test_genuine_identity_mismatches_stay_unresolved_not_invalid() -> None:
    for fields in ({"number": 99}, {"repository": {"nameWithOwner": "acme/other"}}):
        result = read_two(dependency_with(**fields))
        assert result.outcome.status == "refused", fields
        assert result.outcome.reasons == ("dependency_unverifiable",)
        assert result.value.unresolved_identities == ((REPO, 7),)


# --------------------------------------------------------------------------- round 2: the four-stage driver


def text_parse(**fields: Any) -> Any:
    return intake_reads.TextParse(**fields)


def ready_parse(dependencies: Sequence[tuple[str, int]] = ()) -> Callable[[IssueText], Any]:
    return lambda _text: text_parse(dependencies=tuple(dependencies))


def run4(runner: FakeRunner, parse: Callable[[IssueText], Any] | None = None) -> Any:
    return run_staged_reads(REPO, 42, runner=runner, parse=parse or ready_parse())


def blocker_answer() -> CommandResult:
    return answer(0, dependency_body(d0=D0))


def completed_dependency(number: int) -> Body:
    return D0 | {"number": number}


def four_stage_runner() -> FakeRunner:
    return FakeRunner(ok("standing_ok"), ok("metadata_ok"), ok("text_ok"), blocker_answer())


def test_the_driver_runs_all_four_stages_in_order_and_returns_the_facts() -> None:
    runner = four_stage_runner()
    result = run4(runner)
    assert result.outcome.status == "ok"
    assert result.stages_run == ("standing", "metadata", "text", "dependency")
    kinds = [c[1] for c in runner.calls]
    assert kinds == ["--version", "auth", "api", "api", "api", "api"]
    assert runner.queries[:3] == [STANDING_QUERY, METADATA_QUERY, TEXT_QUERY]
    assert runner.queries[3] == intake_reads._dependency_query(1)
    assert result.dependencies is not None
    assert [(f.repository, f.number, f.state) for f in result.dependencies.facts] == [
        (REPO, 7, "CLOSED")
    ]
    assert result.dependencies.unresolved_identities == ()


def test_the_dependencies_are_the_parsers_and_the_blockers_together() -> None:
    both = FakeRunner(
        ok("standing_ok"),
        ok("metadata_ok"),
        ok("text_ok"),
        answer(0, dependency_body(d0=completed_dependency(8), d1=D0)),
    )
    result = run4(both, ready_parse([(REPO, 8), ("Acme/Widgets", 7)]))
    assert result.outcome.status == "ok"
    assert both.queries[3] == intake_reads._dependency_query(2)
    assert sorted(f.number for f in result.dependencies.facts) == [7, 8]


def test_an_ok_result_cannot_exist_without_the_dependency_read() -> None:
    base = run4(four_stage_runner())
    with pytest.raises(ValueError):
        _forge(base, stages_run=base.stages_run[:3], dependencies=None)
    with pytest.raises(ValueError):
        _forge(base, text=None)
    with pytest.raises(ValueError):
        _forge(base, stages_run=base.stages_run[:3])
    with pytest.raises(ValueError):
        _forge(base, dependencies=None)


def test_skipping_the_fourth_stage_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[Sequence[tuple[str, int]]] = []
    real = intake_reads.read_dependencies

    def spy(
        runner: Any, repository: str, identities: Sequence[tuple[str, int]], cwd: Any = None
    ) -> Any:
        asked.append(list(identities))
        return real(runner, repository, identities, cwd)

    monkeypatch.setattr(intake_reads, "read_dependencies", spy)
    result = run4(four_stage_runner())
    assert result.outcome.status == "ok"
    assert len(asked) == 1 and asked[0] == [(REPO, 7)]


def test_a_parser_refusal_stops_before_the_fourth_stage() -> None:
    runner = four_stage_runner()
    refuse = lambda _t: text_parse(reasons=("markup_ambiguous",))  # noqa: E731
    result = run4(runner, refuse)
    assert_refused(result, "markup_ambiguous", text_kept=True)
    assert result.stages_run == ("standing", "metadata", "text")
    assert len(runner.queries) == 3 and runner.answers  # the dependency answer was never consumed
    assert result.dependencies is None


def test_a_dependency_transport_failure_propagates() -> None:
    runner = FakeRunner(
        ok("standing_ok"),
        ok("metadata_ok"),
        ok("text_ok"),
        CommandResult(1, "", "connection reset"),
    )
    result = run4(runner)
    assert_failed(result, "github_unreachable", text_kept=True)
    assert result.stages_run == ("standing", "metadata", "text", "dependency")
    assert result.dependencies is None


def test_a_malformed_dependency_answer_propagates_as_invalid() -> None:
    bad = answer(0, dependency_body(d0=copy.deepcopy(D0) | {"number": True}))
    result = run4(FakeRunner(ok("standing_ok"), ok("metadata_ok"), ok("text_ok"), bad))
    assert_failed(result, "github_response_invalid", text_kept=True)
    assert result.dependencies is None


def test_an_unverifiable_dependency_is_refused_and_still_returns_the_facts() -> None:
    runner = FakeRunner(
        ok("standing_ok"), ok("metadata_ok"), ok("text_ok"), answer(0, dependency_body(d0=D0))
    )
    result = run4(runner, ready_parse([("other/repo", 3)]))
    assert result.outcome.status == "refused"
    assert result.outcome.reasons == ("dependency_unverifiable",)
    assert result.outcome.exit_code == 3
    assert result.text is not None
    assert result.dependencies is not None
    assert result.dependencies.unresolved_identities == (("other/repo", 3),)
    assert [f.number for f in result.dependencies.facts] == [7]


def test_no_dependencies_means_no_query_but_the_stage_still_ran() -> None:
    no_blockers = with_issue("metadata_ok", blockedBy=page([]))
    text = with_issue("text_ok", blockedBy=page([]))
    runner = FakeRunner(ok("standing_ok"), ok("metadata_ok", no_blockers), ok("text_ok", text))
    result = run4(runner)
    assert result.outcome.status == "ok"
    assert result.stages_run == ("standing", "metadata", "text", "dependency")
    assert graphql_calls(runner) == 3
    assert result.dependencies is not None and result.dependencies.facts == ()


def test_the_dependency_stage_returns_facts_and_decides_nothing() -> None:
    result = run4(four_stage_runner())
    fact = result.dependencies.facts[0]
    assert not hasattr(result.dependencies, "met") and not hasattr(fact, "met")
    assert not any(name in vars(intake_reads) for name in ("dependencies_met", "is_met", "unmet"))


# --------------------------------------------------------------------------- recorded real answers

RECORDED_NAMES = sorted(p.name[: -len(".meta.json")] for p in RECORDED.glob("*.meta.json"))
SECRET_WORDS = ("token", "authorization", "bearer", "ghp_", "gho_", "cookie")


def test_every_recorded_answer_has_a_meta_file_with_its_provenance() -> None:
    assert len(RECORDED_NAMES) == 12
    for name in RECORDED_NAMES:
        meta = json.loads((RECORDED / f"{name}.meta.json").read_text())
        assert meta["recorded"] is True and meta["repository"] == REAL_REPO
        assert meta["date"] == "2026-12-12" and isinstance(meta["exit_status"], int)
        assert (RECORDED / f"{name}.json").is_file()
        constant = meta["query_constant"]
        recorded_query = (
            intake_reads._dependency_query(len(meta["issues"]))
            if constant.startswith("_dependency_query")
            else getattr(intake_reads, constant)
        )
        assert recorded_query.startswith("query(") and "mutation" not in recorded_query.lower()
        assert meta.get("issue") or meta.get("issues")


def test_recorded_files_carry_no_credential_text() -> None:
    for path in RECORDED.iterdir():
        text = path.read_text().lower()
        assert not [w for w in SECRET_WORDS if w in text], path.name


def recorded_snapshot(stage: Stage, name: str) -> Any:
    classified = classify_answer(stage, load_recorded(name))
    assert classified.kind == "data" and classified.body is not None
    data, repo = intake_reads._data_and_repository(classified.body)
    standing = intake_reads._standing_from(data, repo)
    return standing, repo


@pytest.mark.parametrize(("number", "state"), [(1214, "OPEN"), (1270, "OPEN"), (1481, "CLOSED")])
def test_recorded_standing_of_an_operator_authored_issue(number: int, state: str) -> None:
    standing, _ = recorded_snapshot(Stage.STANDING, f"standing_{number}")
    assert (standing.issue_type, standing.state) == ("Issue", state)
    assert intake_reads.standing_reasons(standing) == ()
    assert standing.author is not None and standing.author.login == standing.viewer.login


def test_recorded_pull_request_is_not_an_issue() -> None:
    standing, _ = recorded_snapshot(Stage.STANDING, "standing_1525")
    assert standing.issue_type == "PullRequest"
    runner = RecordedRunner("standing_1525")
    result = run_staged_reads(REAL_REPO, 1525, runner=runner, parse=ready_parse())
    assert_refused(result, "not_an_issue")
    assert runner.queries == [STANDING_QUERY]


def test_recorded_missing_number_is_issue_not_found_at_exit_1() -> None:
    answered = load_recorded("standing_999999")
    assert answered.returncode == 1
    classified = classify_answer(Stage.STANDING, answered)
    assert (classified.kind, classified.reasons) == ("refused", ("issue_not_found",))
    result = run_staged_reads(
        REAL_REPO, 999999, runner=RecordedRunner("standing_999999"), parse=ready_parse()
    )
    assert_refused(result, "issue_not_found")


@pytest.mark.parametrize("number", [1214, 1270])
def test_recorded_open_stories_pass_provenance_and_scope(number: int) -> None:
    classified = classify_answer(Stage.METADATA, load_recorded(f"metadata_{number}"))
    assert classified.body is not None
    data, repo = intake_reads._data_and_repository(classified.body)
    snapshot = intake_reads._metadata_from(
        intake_reads._standing_from(data, repo), repo["issueOrPullRequest"]
    )
    assert intake_reads.STORY_TAG in snapshot.tags
    assert snapshot.blockers == () and snapshot.revisions == ()
    assert intake_reads.metadata_reasons(snapshot) == ()
    assert intake_reads.OPERATOR_ONLY_TAG not in snapshot.tags


def test_recorded_closed_issue_without_the_story_label_is_refused_by_scope() -> None:
    runner = RecordedRunner("standing_1481", "metadata_1481")
    result = run_staged_reads(REAL_REPO, 1481, runner=runner, parse=ready_parse())
    assert_refused(result, "issue_closed", "missing_story_label")
    assert runner.queries == [STANDING_QUERY, METADATA_QUERY]


@pytest.mark.parametrize("number", [1214, 1270])
def test_recorded_story_runs_every_stage_to_ok(number: int) -> None:
    runner = RecordedRunner(f"standing_{number}", f"metadata_{number}", f"text_{number}")
    texts: list[IssueText] = []

    def parse(text: IssueText) -> intake_reads.TextParse:
        texts.append(text)
        return intake_reads.TextParse()

    result = run_staged_reads(REAL_REPO, number, runner=runner, parse=parse)
    assert result.outcome.status == "ok", result.outcome
    assert result.stages_run == intake_reads.STAGES
    assert result.dependencies is not None and result.dependencies.facts == ()
    assert runner.queries == [STANDING_QUERY, METADATA_QUERY, TEXT_QUERY]
    assert len(texts) == 1 and texts[0].title and texts[0].body


def test_recorded_dependency_answer_is_validated_into_facts() -> None:
    asked = [(REAL_REPO, 1481), (REAL_REPO, 1525), (REAL_REPO, 1214)]
    result = read_dependencies(RecordedRunner("dependency_resolved"), REAL_REPO, asked)
    assert result.outcome.status == "ok" and result.value is not None
    facts = {(f.number, f.kind, f.state, f.state_reason, f.merged) for f in result.value.facts}
    assert facts == {
        (1481, "Issue", "CLOSED", "COMPLETED", None),
        (1525, "PullRequest", "MERGED", None, True),
        (1214, "Issue", "OPEN", None, None),
    }


def test_recorded_unresolvable_dependency_is_unverifiable_not_unreachable() -> None:
    answered = load_recorded("dependency_not_found")
    assert answered.returncode == 1
    asked = [(REAL_REPO, 1481), (REAL_REPO, 999999)]
    result = read_dependencies(RecordedRunner("dependency_not_found"), REAL_REPO, asked)
    assert result.outcome.status == "refused"
    assert result.outcome.reasons == ("dependency_unverifiable",)
    assert result.value is not None
    assert result.value.unresolved_identities == ((REAL_REPO, 999999),)
    assert [f.number for f in result.value.facts] == [1481]


def test_recorded_answers_replay_through_the_whole_gate_without_a_network() -> None:
    runner = RecordedRunner("standing_1214", "metadata_1214", "text_1214")
    run_staged_reads(REAL_REPO, 1214, runner=runner, parse=ready_parse())
    assert all(call[0] == "gh" for call in runner.calls)


# --------------------------------------------------------------------------- round 3: recorded digests


def test_every_recorded_meta_carries_the_digest_of_the_query_it_was_recorded_with() -> None:
    for name in RECORDED_NAMES:
        meta = json.loads((RECORDED / f"{name}.meta.json").read_text())
        digest = meta["query_sha256"]
        assert re.fullmatch(r"[0-9a-f]{64}", digest), name
        constant = meta["query_constant"]
        if constant.startswith("_dependency_query"):
            query = intake_reads._dependency_query(len(meta["issues"]))
        else:
            query = getattr(intake_reads, constant)
        assert hashlib.sha256(query.encode("utf-8")).hexdigest() == digest, name
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", meta["date"])


def test_a_replay_fails_when_the_query_the_code_sends_is_not_the_recorded_one() -> None:
    runner = RecordedRunner("standing_1214")
    other = ["gh", "api", "graphql", "-f", "query=query { viewer { login } }", "-F", "n=1214"]
    with pytest.raises(AssertionError, match="re-record"):
        runner(other, None)


def test_a_replay_fails_when_the_numbers_asked_are_not_the_recorded_ones() -> None:
    runner = RecordedRunner("standing_1214")
    argv = intake_reads._argv(STANDING_QUERY, REAL_REPO, [("n", 1270)])
    with pytest.raises(AssertionError, match="asked"):
        runner(argv, None)


# --------------------------------------------------------------------------- round 3: numbers and names

BAD_NUMBERS = [
    pytest.param(-1, id="minus-one"),
    pytest.param(0, id="zero"),
    pytest.param(2147483648, id="above-int32"),
    pytest.param(10**12, id="huge"),
    pytest.param(True, id="bool"),
    pytest.param(7.0, id="float"),
    pytest.param("7", id="string"),
    pytest.param(None, id="null"),
]
INT32_MAX = 2147483647


@pytest.mark.parametrize("number", BAD_NUMBERS)
def test_a_dependency_answer_number_outside_the_range_is_invalid_not_unverifiable(
    number: Any,
) -> None:
    assert_invalid_dependency(read_two(dependency_with(number=number)))


@pytest.mark.parametrize("number", [-1, 0, 2147483648])
def test_a_dependency_answer_with_a_bad_number_for_an_unasked_identity_is_invalid_too(
    number: int,
) -> None:
    result = read_dependencies(
        FakeRunner(answer(0, dependency_body(d0=copy.deepcopy(D0) | {"number": number}))),
        REPO,
        [(REPO, 5)],
    )
    assert_invalid_dependency(result)


def test_the_largest_number_is_accepted() -> None:
    node = copy.deepcopy(D0) | {"number": INT32_MAX}
    result = read_dependencies(
        FakeRunner(answer(0, dependency_body(d0=node))), REPO, [(REPO, INT32_MAX)]
    )
    assert result.outcome.status == "ok"


@pytest.mark.parametrize("number", [-1, 0, 2147483648, True, 7.0])
def test_a_requested_dependency_number_outside_the_range_makes_no_call(number: Any) -> None:
    runner = FakeRunner()
    result = read_dependencies(runner, REPO, [(REPO, 7), (REPO, number)])
    assert_invalid_dependency(result)
    assert graphql_calls(runner) == 0


@pytest.mark.parametrize("number", [0, -3, 2147483648])
def test_a_requested_issue_number_outside_the_range_makes_no_call(number: int) -> None:
    runner = FakeRunner()
    result = run_staged_reads(REPO, number, runner=runner, parse=ready_parse())
    assert_refused(result, "invalid_request")
    assert runner.calls == []


@pytest.mark.parametrize("number", [-1, 0, 2147483648])
def test_a_parser_identity_outside_the_range_fails_before_any_dependency_query(number: int) -> None:
    runner = four_stage_runner()
    result = run4(runner, ready_parse([(REPO, number)]))
    assert_failed(result, "github_response_invalid", text_kept=True)
    assert result.dependencies is None
    assert len(runner.queries) == 3


@pytest.mark.parametrize("number", BAD_NUMBERS)
@pytest.mark.parametrize("stage", ["metadata", "text"])
def test_a_blocker_number_outside_the_range_is_invalid(stage: str, number: Any) -> None:
    blockers = page([{"number": number, "repository": {"nameWithOwner": REPO}}])
    answers = [ok("standing_ok"), ok("metadata_ok")]
    if stage == "metadata":
        answers[1] = ok("metadata_ok", with_issue("metadata_ok", blockedBy=blockers))
    else:
        answers.append(ok("text_ok", with_issue("text_ok", blockedBy=blockers)))
    assert_failed(run(FakeRunner(*answers)), "github_response_invalid")


@pytest.mark.parametrize("name", ["", None, 7, {}])
def test_an_empty_or_mistyped_blocker_repository_is_invalid(name: Any) -> None:
    blockers = page([{"number": 7, "repository": {"nameWithOwner": name}}])
    body = with_issue("metadata_ok", blockedBy=blockers)
    assert_failed(
        run(FakeRunner(ok("standing_ok"), ok("metadata_ok", body))), "github_response_invalid"
    )


@pytest.mark.parametrize("name", [""])
def test_an_empty_dependency_repository_name_is_invalid_not_a_mismatch(name: str) -> None:
    assert_invalid_dependency(read_two(dependency_with(repository={"nameWithOwner": name})))


def test_an_empty_requested_repository_name_makes_no_call() -> None:
    runner = FakeRunner()
    assert_invalid_dependency(read_dependencies(runner, REPO, [("", 7)]))
    assert graphql_calls(runner) == 0


# --------------------------------------------------------------------------- round 3: state and reason

STATE_REASON_CASES = [
    pytest.param("OPEN", "COMPLETED", id="open-completed"),
    pytest.param("OPEN", "NOT_PLANNED", id="open-not-planned"),
    pytest.param("OPEN", "DUPLICATE", id="open-duplicate"),
    pytest.param("OPEN", "reopened", id="open-lowercase"),
    pytest.param("OPEN", 5, id="open-not-a-string"),
    pytest.param("CLOSED", "REOPENED", id="closed-reopened"),
    pytest.param("CLOSED", "WONT_FIX", id="closed-unknown"),
    pytest.param("BOGUS", None, id="unknown-state"),
    pytest.param(None, None, id="null-state"),
]


@pytest.mark.parametrize(("state", "reason"), STATE_REASON_CASES)
@pytest.mark.parametrize("stage", ["metadata", "text"])
def test_the_target_issues_state_and_reason_are_validated_like_a_dependencys(
    stage: str, state: Any, reason: Any
) -> None:
    answers = [ok("standing_ok"), ok("metadata_ok")]
    if stage == "metadata":
        answers[1] = ok("metadata_ok", with_issue("metadata_ok", state=state, stateReason=reason))
    else:
        answers.append(ok("text_ok", with_issue("text_ok", state=state, stateReason=reason)))
    assert_failed(run(FakeRunner(*answers)), "github_response_invalid")


@pytest.mark.parametrize("state", ["BOGUS", "open", None, 1])
def test_the_standing_read_validates_the_state_enum(state: Any) -> None:
    assert_failed(
        run(FakeRunner(ok("standing_ok", standing_with(state=state)))), "github_response_invalid"
    )


@pytest.mark.parametrize("stage", ["metadata", "text"])
def test_the_selected_state_reason_key_must_be_present_even_when_null(stage: str) -> None:
    gone = edit(
        "metadata_ok" if stage == "metadata" else "text_ok",
        lambda b: issue_of(b).pop("stateReason"),
    )
    answers = [ok("standing_ok"), ok("metadata_ok")]
    if stage == "metadata":
        answers[1] = ok("metadata_ok", gone)
    else:
        answers.append(ok("text_ok", gone))
    assert_failed(run(FakeRunner(*answers)), "github_response_invalid")


def test_open_with_reopened_is_valid_for_the_target_issue_and_for_a_dependency() -> None:
    reopened_meta = with_issue("metadata_ok", stateReason="REOPENED")
    reopened_text = with_issue("text_ok", stateReason="REOPENED")
    runner = FakeRunner(
        ok("standing_ok"), ok("metadata_ok", reopened_meta), ok("text_ok", reopened_text)
    )
    result = run(runner)
    assert result.outcome.status == "ok"
    assert result.metadata.state_reason == "REOPENED"
    dependency = read_two(dependency_with(state="OPEN", stateReason="REOPENED"))
    assert dependency.outcome.status == "ok"


def test_the_module_documents_open_with_reopened_and_the_trust_boundary() -> None:
    doc = " ".join((intake_reads.__doc__ or "").split())
    assert "REOPENED" in doc
    assert "not a trust boundary" in doc
    assert "maximum" in doc and "createdAt" in doc


# --------------------------------------------------------------------------- round 3: exact dependency coverage


def run_with_blocker() -> Any:
    return run4(four_stage_runner())


def test_the_result_retains_the_expected_identities() -> None:
    result = run_with_blocker()
    assert result.expected_dependencies == ((REPO, 7),)
    assert result.dependencies.fact_for(REPO, 7).state == "CLOSED"


def test_dropping_the_facts_of_an_ok_result_raises() -> None:
    result = run_with_blocker()
    with pytest.raises(ValueError):
        _forge(result, dependencies=_answer((), ()))


def test_an_ok_result_with_a_fact_missing_duplicated_or_extra_raises() -> None:
    result = run_with_blocker()
    fact = result.dependencies.facts[0]
    stranger = dataclasses.replace(fact, number=9)
    for facts in (fact, fact), (fact, stranger), (stranger,):
        with pytest.raises(ValueError):
            _forge(result, dependencies=_answer(tuple(facts), ()))
    with pytest.raises(ValueError):
        _forge(result, parsed_identities=((REPO, 8),))


def test_coverage_matches_identities_case_insensitively_and_in_any_order() -> None:
    both = FakeRunner(
        ok("standing_ok"),
        ok("metadata_ok"),
        ok("text_ok"),
        answer(0, dependency_body(d0=completed_dependency(8), d1=D0)),
    )
    result = run4(both, ready_parse([(REPO, 8), ("Acme/Widgets", 7)]))
    assert result.outcome.status == "ok"
    swapped = tuple(reversed(result.dependencies.facts))
    assert _forge(result, dependencies=_answer(swapped, ()))


def test_an_empty_dependency_answer_is_legitimate_only_when_none_were_expected() -> None:
    none_expected = with_issue("metadata_ok", blockedBy=page([]))
    text = with_issue("text_ok", blockedBy=page([]))
    result = run4(
        FakeRunner(ok("standing_ok"), ok("metadata_ok", none_expected), ok("text_ok", text))
    )
    assert result.expected_dependencies == ()
    assert result.dependencies == _answer((), ())
    with pytest.raises(ValueError):
        _forge(result, parsed_identities=((REPO, 7),))


def unverifiable_result() -> Any:
    runner = FakeRunner(
        ok("standing_ok"), ok("metadata_ok"), ok("text_ok"), answer(0, dependency_body(d0=D0))
    )
    return run4(runner, ready_parse([("other/repo", 3)]))


def test_an_unresolved_identity_is_covered_with_its_reason() -> None:
    result = unverifiable_result()
    assert result.outcome.reasons == ("dependency_unverifiable",)
    assert result.expected_dependencies == (("other/repo", 3), (REPO, 7))
    assert [(u.repository, u.number, u.reason) for u in result.dependencies.unresolved] == [
        ("other/repo", 3, "other_repository")
    ]
    gap = _answer(result.dependencies.facts, ())
    with pytest.raises(ValueError):
        _forge(result, dependencies=gap)
    blank = intake_reads.UnresolvedDependency("other/repo", 3, "")
    with pytest.raises(ValueError):
        _forge(result, dependencies=_answer(result.dependencies.facts, (blank,)))


def test_an_identity_cannot_be_both_a_fact_and_unresolved() -> None:
    result = unverifiable_result()
    twice = intake_reads.UnresolvedDependency(REPO, 7, "not_found")
    both = _answer(result.dependencies.facts, (*result.dependencies.unresolved, twice))
    with pytest.raises(ValueError):
        _forge(result, dependencies=both)


def test_a_miss_in_the_middle_is_matched_by_identity_never_by_position() -> None:
    body = {
        "data": {"repository": {"d0": D0, "d1": None, "d2": completed_dependency(8)}},
        "errors": [nf("d1")],
    }
    runner = FakeRunner(ok("standing_ok"), ok("metadata_ok"), ok("text_ok"), answer(1, body))
    result = run4(runner, ready_parse([(REPO, 7), (REPO, 999999), (REPO, 8)]))
    assert result.outcome.reasons == ("dependency_unverifiable",)
    assert result.expected_dependencies == ((REPO, 7), (REPO, 999999), (REPO, 8))
    answered = result.dependencies
    assert [(f.repository, f.number) for f in answered.facts] == [(REPO, 7), (REPO, 8)]
    assert [(u.repository, u.number, u.reason) for u in answered.unresolved] == [
        (REPO, 999999, "not_found")
    ]
    assert answered.fact_for(REPO, 8).state == "CLOSED"
    assert answered.fact_for("ACME/widgets", 7).state == "CLOSED"
    assert answered.fact_for(REPO, 999999) is None


def test_a_union_over_the_cap_is_unverifiable_before_any_dependency_read() -> None:
    many = [(REPO, n) for n in range(100, 126)]
    runner = four_stage_runner()
    result = run4(runner, ready_parse(many))
    assert result.outcome.reasons == ("dependency_unverifiable",)
    assert len(runner.queries) == 3
    assert result.dependencies is not None and result.dependencies.facts == ()
    assert {u.reason for u in result.dependencies.unresolved} == {"too_many"}
    assert len(result.dependencies.unresolved) == 27
    assert result.stages_run == intake_reads.STAGES


def test_exactly_the_cap_is_asked() -> None:
    no_blockers = with_issue("metadata_ok", blockedBy=page([]))
    text = with_issue("text_ok", blockedBy=page([]))
    runner = FakeRunner(ok("standing_ok"), ok("metadata_ok", no_blockers), ok("text_ok", text))
    result = run4(runner, ready_parse([(REPO, n) for n in range(100, 125)]))
    assert result.outcome.status == "ok"
    assert runner.queries[3] == intake_reads._dependency_query(25)
    assert len(result.dependencies.facts) == 25


# --------------------------------------------------------------------------- round 3: timestamps

BAD_TIMES = [
    pytest.param("2026-12-09 09:00:00", id="space"),
    pytest.param("2026-12-09T09:00:00.000Z", id="fraction"),
    pytest.param("2026-12-09T09:00:00+00:00", id="offset"),
    pytest.param("2026-12-09T09:00:00", id="no-zone"),
    pytest.param("2026-12-09t09:00:00z", id="lowercase"),
    pytest.param("2026-13-09T09:00:00Z", id="month-13"),
    pytest.param("2026-02-30T09:00:00Z", id="no-such-day"),
    pytest.param("2026-12-09T25:00:00Z", id="hour-25"),
    pytest.param("2026-12-09T09:00:00Z ", id="trailing-space"),
    pytest.param(
        "\u0662\u0660\u0662\u0666-\u0661\u0662-\u0660\u0669T\u0660\u0669:\u0660\u0660:\u0660\u0660Z",
        id="non-ascii-digits",
    ),
    pytest.param("", id="empty"),
    pytest.param(None, id="null"),
    pytest.param(20261209, id="integer"),
]


@pytest.mark.parametrize("value", BAD_TIMES)
def test_a_label_event_time_must_be_canonical_utc(value: Any) -> None:
    timeline = story_events(event("LabeledEvent", EDITOR, value))
    assert_failed(run(metadata_refusal(timelineItems=timeline)), "github_response_invalid")


@pytest.mark.parametrize("value", BAD_TIMES)
def test_updated_at_must_be_canonical_utc(value: Any) -> None:
    runner = FakeRunner(
        ok("standing_ok"), ok("metadata_ok", with_issue("metadata_ok", updatedAt=value))
    )
    assert_failed(run(runner), "github_response_invalid")


def test_a_bad_time_on_an_unrelated_label_event_is_still_invalid() -> None:
    timeline = story_events(
        event("LabeledEvent", EDITOR, "2026-12-09T09:00:00Z"),
        event("LabeledEvent", EDITOR, "yesterday", tag="size:M"),
    )
    assert_failed(run(metadata_refusal(timelineItems=timeline)), "github_response_invalid")


def consistent_timeline(timeline: Body) -> FakeRunner:
    """Metadata and text agreeing on one timeline, so only the timeline rules are in play."""
    return FakeRunner(
        ok("standing_ok"),
        ok("metadata_ok", with_issue("metadata_ok", timelineItems=timeline)),
        ok("text_ok", with_issue("text_ok", timelineItems=timeline)),
    )


def test_two_story_label_events_at_the_latest_instant_are_invalid_not_guessed() -> None:
    for first, second in ((EDITOR, OTHER_USER), (EDITOR, EDITOR), (OTHER_USER, EDITOR)):
        timeline = story_events(
            event("LabeledEvent", first, "2026-12-09T09:00:00Z"),
            event("UnlabeledEvent", second, "2026-12-09T09:00:00Z"),
        )
        assert_failed(run(metadata_refusal(timelineItems=timeline)), "github_response_invalid")


def test_a_tie_below_the_latest_story_event_does_not_matter() -> None:
    timeline = story_events(
        SIZE_EVENT,
        event("LabeledEvent", OTHER_USER, "2026-12-08T09:00:00Z"),
        event("LabeledEvent", EDITOR, "2026-12-08T09:00:00Z"),
        event("LabeledEvent", EDITOR, "2026-12-09T09:00:00Z"),
    )
    assert run(consistent_timeline(timeline)).outcome.status == "ok"


def test_a_tie_matters_for_a_size_label_but_not_for_one_that_grants_nothing() -> None:
    def tied(tag: str) -> Body:
        return story_events(
            SIZE_EVENT,
            event("LabeledEvent", EDITOR, "2026-12-09T09:00:00Z"),
            event("LabeledEvent", EDITOR, "2026-12-10T09:00:00Z", tag=tag),
            event("UnlabeledEvent", EDITOR, "2026-12-10T09:00:00Z", tag=tag),
        )

    assert run(consistent_timeline(tied("horizon:now"))).outcome.status == "ok"
    assert_failed(run(consistent_timeline(tied("size:M"))), "github_response_invalid")


def test_the_latest_story_actor_is_the_maximum_time_whatever_the_node_order() -> None:
    timeline = story_events(
        SIZE_EVENT,
        event("LabeledEvent", EDITOR, "2026-12-11T09:00:00Z"),
        event("LabeledEvent", OTHER_USER, "2026-12-09T09:00:00Z"),
        event("LabeledEvent", OTHER_USER, "2026-12-10T09:00:00Z"),
    )
    assert run(consistent_timeline(timeline)).outcome.status == "ok"


# --------------------------------------------------------------------------- round 3: pagination coherence

CONNECTIONS = ["labels", "blockedBy", "userContentEdits", "timelineItems"]


@pytest.mark.parametrize("connection", CONNECTIONS)
@pytest.mark.parametrize("total", [-1, -100])
def test_a_negative_total_is_invalid(connection: str, total: int) -> None:
    assert_failed(
        run(
            FakeRunner(
                ok("standing_ok"), ok("metadata_ok", incomplete(connection, totalCount=total))
            )
        ),
        "github_response_invalid",
    )


@pytest.mark.parametrize("connection", CONNECTIONS)
def test_a_total_smaller_than_the_nodes_returned_is_invalid(connection: str) -> None:
    runner = FakeRunner(ok("standing_ok"), ok("metadata_ok", incomplete(connection, totalCount=0)))
    assert_failed(run(runner), "github_response_invalid")


@pytest.mark.parametrize("total", ["1", 1.0, True, None])
def test_a_total_that_is_not_an_integer_is_invalid(total: Any) -> None:
    runner = FakeRunner(
        ok("standing_ok"), ok("metadata_ok", incomplete("labels", totalCount=total))
    )
    assert_failed(run(runner), "github_response_invalid")


JUNK_NODES = [
    pytest.param(["junk"], id="string"),
    pytest.param([None], id="null"),
    pytest.param([{"nope": 1}], id="wrong-shape"),
    pytest.param([[]], id="list"),
]


@pytest.mark.parametrize("nodes", JUNK_NODES)
@pytest.mark.parametrize("connection", CONNECTIONS)
def test_an_incomplete_page_wins_over_malformed_nodes(connection: str, nodes: list[Any]) -> None:
    body = incomplete(
        connection, pageInfo={"hasNextPage": True}, nodes=nodes, totalCount=len(nodes)
    )
    assert_failed(
        run(FakeRunner(ok("standing_ok"), ok("metadata_ok", body))), "github_response_incomplete"
    )


@pytest.mark.parametrize("nodes", JUNK_NODES)
@pytest.mark.parametrize("connection", CONNECTIONS)
def test_malformed_nodes_on_a_complete_page_are_invalid(connection: str, nodes: list[Any]) -> None:
    body = incomplete(connection, nodes=nodes, totalCount=len(nodes))
    assert_failed(
        run(FakeRunner(ok("standing_ok"), ok("metadata_ok", body))), "github_response_invalid"
    )


def two_connections(first: tuple[str, Body], second: tuple[str, Body]) -> Body:
    def mutate(body: Body) -> None:
        issue_of(body)[first[0]].update(first[1])
        issue_of(body)[second[0]].update(second[1])

    return edit("metadata_ok", mutate)


MALFORMED = {"nodes": ["junk"], "totalCount": 1}
NEXT_PAGE = {"pageInfo": {"hasNextPage": True}}


@pytest.mark.parametrize(
    ("first", "second"),
    [
        pytest.param(
            ("labels", MALFORMED), ("blockedBy", NEXT_PAGE), id="malformed-then-incomplete"
        ),
        pytest.param(
            ("labels", NEXT_PAGE), ("blockedBy", MALFORMED), id="incomplete-then-malformed"
        ),
        pytest.param(
            ("timelineItems", MALFORMED),
            ("labels", NEXT_PAGE),
            id="later-malformed-earlier-incomplete",
        ),
        pytest.param(
            ("userContentEdits", NEXT_PAGE),
            ("labels", MALFORMED),
            id="later-incomplete-earlier-malformed",
        ),
    ],
)
def test_incomplete_wins_over_malformed_in_either_order_across_connections(
    first: tuple[str, Body], second: tuple[str, Body]
) -> None:
    body = two_connections(first, second)
    assert_failed(
        run(FakeRunner(ok("standing_ok"), ok("metadata_ok", body))), "github_response_incomplete"
    )


def test_an_incoherent_total_is_invalid_even_on_an_incomplete_page() -> None:
    body = incomplete("labels", pageInfo={"hasNextPage": True}, totalCount=-1)
    assert_failed(
        run(FakeRunner(ok("standing_ok"), ok("metadata_ok", body))), "github_response_invalid"
    )


# --------------------------------------------------------------------------- round 3: the query allowlist


def test_the_private_read_refuses_anything_but_the_named_queries() -> None:
    runner = FakeRunner()
    refused = [
        "mutation { addComment(input: {}) { clientMutationId } }",
        "query { viewer { login } } mutation { x }",
        "anything at all",
        "",
        STANDING_QUERY + " ",
        STANDING_QUERY + " mutation",
        intake_reads._dependency_query(26),
        intake_reads._dependency_query(0),
    ]
    for query in refused:
        with pytest.raises(ValueError):
            intake_reads._read(runner, Stage.STANDING, query, REPO, [("n", 1)], None)
    assert runner.calls == []


def test_the_private_read_accepts_each_named_constant_and_each_generated_count() -> None:
    for query in (STANDING_QUERY, METADATA_QUERY, TEXT_QUERY):
        runner = FakeRunner(ok("standing_ok"))
        intake_reads._read(runner, Stage.STANDING, query, REPO, [("n", 1)], None)
        assert runner.queries == [query]
    for count in range(1, 26):
        query = intake_reads._dependency_query(count)
        runner = FakeRunner(ok("dependency_ok"))
        numbers = [(f"n{i}", i + 1) for i in range(count)]
        intake_reads._read(runner, Stage.DEPENDENCY, query, REPO, numbers, None)
        assert runner.queries == [query]


# --------------------------------------------------------------------------- round 3: drift diagnostics


def test_a_drift_with_no_tracked_field_changed_says_so() -> None:
    body = with_issue("text_ok", updatedAt="2026-12-11T00:00:00Z")
    result = run(FakeRunner(ok("standing_ok"), ok("metadata_ok"), ok("text_ok", body)))
    assert_failed(result, "issue_changed_during_read")
    assert result.outcome.changed == ()
    assert "no tracked field changed" in result.outcome.detail
    assert not result.outcome.detail.rstrip().endswith("changed:")


def test_a_drift_that_names_kinds_still_lists_them() -> None:
    body = with_issue("text_ok", state="CLOSED", stateReason="COMPLETED")
    result = run(FakeRunner(ok("standing_ok"), ok("metadata_ok"), ok("text_ok", body)))
    assert "changed: state" in result.outcome.detail


# --------------------------------------------------------------------------- round 4: derived expectation


def facts_of(result: Any) -> tuple[Any, ...]:
    return tuple(result.dependencies.facts)


def test_replacing_the_answer_and_the_old_expectation_cannot_hide_a_blocker() -> None:
    result = run_with_blocker()
    assert result.metadata.blockers and result.expected_dependencies == ((REPO, 7),)
    empty = _answer((), ())
    with pytest.raises(ValueError):
        _forge(result, dependencies=empty, parsed_identities=())
    with pytest.raises(TypeError):
        _forge(result, dependencies=empty, expected_dependencies=())


def test_expected_dependencies_is_read_only_and_derived() -> None:
    result = run_with_blocker()
    with pytest.raises(AttributeError):
        result.expected_dependencies = ()
    assert "expected_dependencies" not in {f.name for f in dataclasses.fields(result)}
    assert "parsed_identities" in {f.name for f in dataclasses.fields(result)}


def test_emptying_the_parsed_identities_cannot_drop_a_retained_blocker() -> None:
    both = FakeRunner(
        ok("standing_ok"),
        ok("metadata_ok"),
        ok("text_ok"),
        answer(0, dependency_body(d0=completed_dependency(8), d1=D0)),
    )
    result = run4(both, ready_parse([(REPO, 8)]))
    assert result.outcome.status == "ok" and result.parsed_identities == ((REPO, 8),)
    with pytest.raises(ValueError):
        _forge(result, parsed_identities=())
    answer_without_8 = _answer(tuple(f for f in result.dependencies.facts if f.number != 8), ())
    with pytest.raises(ValueError):
        _forge(result, dependencies=answer_without_8)


def test_an_extra_parsed_identity_with_no_fact_raises() -> None:
    result = run_with_blocker()
    with pytest.raises(ValueError):
        _forge(result, parsed_identities=((REPO, 7), (REPO, 8)))
    with pytest.raises(ValueError):
        _forge(result, parsed_identities=(("other/repo", 1),))


def test_nothing_expected_is_valid_and_ok() -> None:
    none_expected = with_issue("metadata_ok", blockedBy=page([]))
    text = with_issue("text_ok", blockedBy=page([]))
    result = run4(
        FakeRunner(ok("standing_ok"), ok("metadata_ok", none_expected), ok("text_ok", text))
    )
    assert result.outcome.status == "ok"
    assert result.parsed_identities == () and result.expected_dependencies == ()
    again = _forge(result, dependencies=_answer((), ()))
    assert again.outcome.status == "ok"


def test_the_derived_expectation_is_the_driver_union_in_the_driver_order() -> None:
    both = FakeRunner(
        ok("standing_ok"),
        ok("metadata_ok"),
        ok("text_ok"),
        answer(0, dependency_body(d0=D1, d1=D0)),
    )
    result = run4(both, ready_parse([(REPO, 8), ("ACME/Widgets", 7)]))
    assert result.parsed_identities == ((REPO, 8), ("ACME/Widgets", 7))
    assert result.expected_dependencies == intake_reads.dependency_union(
        result.parsed_identities, result.metadata.blockers
    )
    assert result.expected_dependencies == ((REPO, 8), ("ACME/Widgets", 7))
    assert [(f.number) for f in result.dependencies.facts] == [8, 7]


def test_the_cap_rule_is_part_of_the_derivation() -> None:
    many = [(REPO, n) for n in range(100, 126)]
    result = run4(four_stage_runner(), ready_parse(many))
    assert len(result.expected_dependencies) == 27
    bad = _answer(
        (),
        tuple(
            intake_reads.UnresolvedDependency(r, n, "not_found")
            for r, n in result.expected_dependencies
        ),
    )
    with pytest.raises(ValueError):
        _forge(result, dependencies=bad)


def test_a_list_kept_by_the_caller_cannot_change_a_validated_answer() -> None:
    result = run_with_blocker()
    facts = list(result.dependencies.facts)
    rebuilt = _forge(result, dependencies=_forge_answer(result.dependencies, facts=facts))
    facts.clear()
    assert isinstance(rebuilt.dependencies.facts, tuple)
    assert [(f.repository, f.number) for f in rebuilt.dependencies.facts] == [(REPO, 7)]
    assert rebuilt.dependencies.fact_for(REPO, 7) is not None


def test_a_list_for_parsed_identities_is_copied_into_a_tuple() -> None:
    both = FakeRunner(
        ok("standing_ok"),
        ok("metadata_ok"),
        ok("text_ok"),
        answer(0, dependency_body(d0=completed_dependency(8), d1=D0)),
    )
    result = run4(both, ready_parse([(REPO, 8)]))
    parsed = [(REPO, 8)]
    rebuilt = _forge(result, parsed_identities=parsed)
    parsed.clear()
    assert rebuilt.parsed_identities == ((REPO, 8),)
    assert rebuilt.expected_dependencies == ((REPO, 8), (REPO, 7))


@pytest.mark.parametrize("bad", ["abc", 7, None, {(REPO, 7)}, iter([(REPO, 7)])])
def test_a_sequence_field_that_is_not_a_sequence_is_rejected(bad: Any) -> None:
    result = run_with_blocker()
    with pytest.raises(ValueError):
        _forge(result, parsed_identities=bad)
    with pytest.raises(ValueError):
        _forge_answer(result.dependencies, facts=bad)
    with pytest.raises(ValueError):
        _forge_answer(result.dependencies, unresolved=bad)


def test_the_docstring_states_what_a_value_object_can_and_cannot_attest() -> None:
    doc = " ".join((intake_reads.__doc__ or "").split())
    assert "cannot attest" in doc and "retained metadata" in doc


# --------------------------------------------------------------------------- round 4: validate every identity first

IDENTITY_ORDERS = [
    pytest.param([(REPO, 7), (REPO, 7.0)], id="int-then-float"),
    pytest.param([(REPO, 7.0), (REPO, 7)], id="float-then-int"),
    pytest.param([(REPO, 7), (REPO, True)], id="int-then-bool"),
    pytest.param([(REPO, True), (REPO, 1)], id="bool-then-int"),
    pytest.param([(REPO, 7), (REPO, [1])], id="int-then-list"),
    pytest.param([(REPO, 7), ("x",)], id="int-then-short-tuple"),
    pytest.param([(REPO, 7), (REPO, 7, 1)], id="int-then-long-tuple"),
    pytest.param([(REPO, 7), (REPO, 7), ("", 1)], id="empty-repository"),
    pytest.param([(REPO, 7), (7, 7)], id="repository-not-a-string"),
    pytest.param([(REPO, 7), [REPO, 7]], id="list-pair"),
    pytest.param([(REPO, 7), (REPO, 0)], id="zero"),
    pytest.param([(REPO, 7), (REPO, 2147483648)], id="above-int32"),
]


@pytest.mark.parametrize("identities", IDENTITY_ORDERS)
def test_every_parsed_identity_is_validated_before_any_dedupe(identities: list[Any]) -> None:
    runner = four_stage_runner()
    result = run4(runner, ready_parse(identities))
    assert_failed(result, "github_response_invalid", text_kept=True)
    assert result.stages_run == intake_reads.STAGES
    assert result.dependencies is None
    assert len(runner.queries) == 3


@pytest.mark.parametrize("identities", IDENTITY_ORDERS)
def test_read_dependencies_validates_every_identity_in_any_order(identities: list[Any]) -> None:
    runner = FakeRunner()
    assert_invalid_dependency(read_dependencies(runner, REPO, identities))
    assert graphql_calls(runner) == 0


def test_an_unhashable_identity_never_reaches_hashing() -> None:
    unhashable: list[Any] = [(REPO, 7), (REPO, [1])]
    result = run4(four_stage_runner(), ready_parse(unhashable))
    assert_failed(result, "github_response_invalid", text_kept=True)


def test_a_valid_repeat_is_still_deduplicated_first_spelling_wins() -> None:
    both = FakeRunner(
        ok("standing_ok"), ok("metadata_ok"), ok("text_ok"), answer(0, dependency_body(d0=D0))
    )
    result = run4(both, ready_parse([("Acme/Widgets", 7), (REPO, 7), ("ACME/WIDGETS", 7)]))
    assert result.outcome.status == "ok"
    assert result.parsed_identities == (("Acme/Widgets", 7),)
    assert result.expected_dependencies == (("Acme/Widgets", 7),)


def test_there_is_one_normalisation_and_one_union_implementation() -> None:
    source = inspect.getsource(intake_reads)
    assert "except AttributeError" not in source
    assert source.count("def normalise_identities") == 1
    assert source.count("def dependency_union") == 1
    assert "single owner" in source


# --------------------------------------------------------------------------- round 5: results come only from the driver

REFUSED = ("refused", ("not_an_issue",))


def guarded_instances() -> list[Any]:
    """One live instance of every guarded class, each built the way production builds it."""
    ok_result = run4(four_stage_runner())
    stage = intake_reads.read_standing(FakeRunner(ok("standing_ok")), REPO, 42)
    refused_stage = intake_reads.read_standing(FakeRunner(load_recorded("standing_1525")), REPO, 42)
    return [ok_result, ok_result.dependencies, stage, refused_stage]


GUARDED = guarded_instances()


def guarded_fields() -> list[Any]:
    return [
        pytest.param(instance, f.name, id=f"{type(instance).__name__}.{f.name}")
        for instance in GUARDED
        for f in dataclasses.fields(instance)
    ]


def test_every_guarded_class_declares_the_private_token_as_a_required_keyword() -> None:
    for cls in (intake_reads.IntakeReads, intake_reads.DependencyAnswer, intake_reads.StageResult):
        token = cls.__dataclass_fields__["_token"]
        assert token.default is dataclasses.MISSING and token.default_factory is dataclasses.MISSING
        assert token.kw_only is True
        assert "_token" not in {f.name for f in dataclasses.fields(cls)}


@pytest.mark.parametrize(("instance", "name"), guarded_fields())
def test_replace_refuses_every_field_of_every_guarded_class(instance: Any, name: str) -> None:
    with pytest.raises((TypeError, ValueError)):
        dataclasses.replace(instance, **{name: getattr(instance, name)})
    with pytest.raises((TypeError, ValueError)):
        dataclasses.replace(instance, **{name: None})


@pytest.mark.parametrize("instance", GUARDED, ids=lambda i: type(i).__name__)
def test_replace_with_no_change_is_refused_too(instance: Any) -> None:
    with pytest.raises((TypeError, ValueError)):
        dataclasses.replace(instance)


@pytest.mark.skipif(not hasattr(copy, "replace"), reason="copy.replace needs Python 3.13")
@pytest.mark.parametrize("instance", GUARDED, ids=lambda i: type(i).__name__)
def test_copy_replace_refuses_every_guarded_class(instance: Any) -> None:
    with pytest.raises((TypeError, ValueError)):
        copy.replace(instance)  # type: ignore[attr-defined]
    with pytest.raises((TypeError, ValueError)):
        copy.replace(instance, outcome=None) if hasattr(instance, "outcome") else copy.replace(  # type: ignore[attr-defined]
            instance, facts=()
        )


def test_direct_construction_without_the_token_is_a_type_error() -> None:
    with pytest.raises(TypeError):
        intake_reads.IntakeReads(Outcome("refused", reasons=("x",)))  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        intake_reads.DependencyAnswer((), ())  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        intake_reads.StageResult(Outcome("refused", reasons=("x",)))  # type: ignore[call-arg]


@pytest.mark.parametrize("token", [None, object(), "token", 0, True])
def test_a_wrong_token_is_a_type_error(token: Any) -> None:
    with pytest.raises(TypeError):
        intake_reads.IntakeReads(Outcome("refused", reasons=("x",)), _token=token)
    with pytest.raises(TypeError):
        intake_reads.DependencyAnswer((), (), _token=token)
    with pytest.raises(TypeError):
        intake_reads.StageResult(Outcome("refused", reasons=("x",)), _token=token)


def test_an_ok_stage_result_must_carry_its_value() -> None:
    with pytest.raises(ValueError):
        intake_reads.StageResult(Outcome("ok"), None, _token=intake_reads._DRIVER_TOKEN)


def test_the_driver_ok_path_still_satisfies_every_check() -> None:
    result = run4(four_stage_runner())
    assert result.outcome.status == "ok"
    assert result.standing == result.metadata.standing
    assert result.text.snapshot == result.metadata
    assert result.stages_run == intake_reads.STAGES
    assert _forge(result).outcome.status == "ok"


def test_every_driver_exit_returns_a_valid_result() -> None:
    results = [
        run_staged_reads(REPO, 0, runner=FakeRunner(), parse=ready_parse()),
        run(FakeRunner(ok("standing_ok", with_permission("standing_ok", "READ")))),
        run(metadata_refusal(labels=labelled("size:M"))),
        run4(four_stage_runner(), lambda _t: text_parse(reasons=("x",))),
        run4(four_stage_runner(), ready_parse([(REPO, 0)])),
        run4(
            FakeRunner(
                ok("standing_ok"), ok("metadata_ok"), ok("text_ok"), CommandResult(1, "", "x")
            )
        ),
        unverifiable_result(),
    ]
    for result in results:
        assert isinstance(result, intake_reads.IntakeReads)
        _forge(result)


# ---- the two review reproductions, through the forging helper


def other_standing_result() -> Any:
    result = run4(four_stage_runner())
    other = dataclasses.replace(result.standing, permission="MAINTAIN")
    return result, other


def test_contradictory_standing_and_metadata_snapshots_are_refused() -> None:
    result, other = other_standing_result()
    with pytest.raises(ValueError):
        _forge(result, standing=other)
    with pytest.raises(ValueError):
        _forge(result, standing=dataclasses.replace(result.standing, state="CLOSED"))


def test_metadata_without_the_standing_read_is_refused() -> None:
    result = run4(four_stage_runner())
    refused = Outcome("refused", reasons=("operator_only",))
    with pytest.raises(ValueError):
        _forge(
            result,
            outcome=refused,
            standing=None,
            text=None,
            dependencies=None,
            stages_run=("standing", "metadata"),
        )


def test_a_text_read_under_other_metadata_is_refused() -> None:
    result = run4(four_stage_runner())
    other_meta = dataclasses.replace(result.metadata, tags=("type/story", "extra"))
    with pytest.raises(ValueError):
        _forge(result, metadata=other_meta)
    wrong_text = dataclasses.replace(result.text, snapshot=other_meta)
    with pytest.raises(ValueError):
        _forge(result, text=wrong_text)
    with pytest.raises(ValueError):
        _forge(
            result,
            text=dataclasses.replace(
                result.text,
                snapshot=dataclasses.replace(result.metadata, updated_at="2026-12-11T00:00:00Z"),
            ),
        )


def test_text_without_metadata_is_refused() -> None:
    result = run4(four_stage_runner())
    refused = Outcome("refused", reasons=("missing_acceptance_check",))
    with pytest.raises(ValueError):
        _forge(
            result,
            outcome=refused,
            metadata=None,
            dependencies=None,
            stages_run=("standing", "metadata", "text"),
        )


def test_stages_must_be_a_prefix_of_the_documented_order() -> None:
    result = run4(four_stage_runner())
    for stages in (
        ("text", "metadata"),
        ("standing", "text"),
        ("metadata",),
        ("standing", "metadata", "text", "dependency", "x"),
    ):
        with pytest.raises(ValueError):
            _forge(result, outcome=Outcome("refused", reasons=("x",)), stages_run=stages)


def one_blocker_result(number: int) -> Any:
    """An ok result whose only expected dependency is ``(REPO, number)``, from the parser."""
    no_blockers = with_issue("metadata_ok", blockedBy=page([]))
    text = with_issue("text_ok", blockedBy=page([]))
    runner = FakeRunner(ok("standing_ok"), ok("metadata_ok", no_blockers), ok("text_ok", text))
    result = run4(runner, ready_parse([(REPO, number)]))
    assert result.outcome.status == "ok"
    return result


# A value that EQUALS the real number as a Python key, so only the scalar guard can refuse it.
EQUAL_BUT_NOT_AN_INT = [
    pytest.param(7, 7.0, id="float-7.0"),
    pytest.param(7, 7 + 0j, id="complex-7"),
    pytest.param(1, True, id="bool-true"),
    pytest.param(1, 1.0, id="float-1.0"),
    pytest.param(3, 3 + 0j, id="complex-3"),
]


@pytest.mark.parametrize(("real", "fake"), EQUAL_BUT_NOT_AN_INT)
def test_a_fact_number_that_equals_the_real_one_but_is_not_an_int_is_refused(
    real: int, fake: Any
) -> None:
    assert fake == real
    result = one_blocker_result(real)
    fact = dataclasses.replace(result.dependencies.facts[0], number=fake)
    with pytest.raises(ValueError):
        _forge(result, dependencies=_answer((fact,), ()))


@pytest.mark.parametrize(("real", "fake"), EQUAL_BUT_NOT_AN_INT)
def test_an_unresolved_number_that_equals_the_real_one_but_is_not_an_int_is_refused(
    real: int, fake: Any
) -> None:
    no_blockers = with_issue("metadata_ok", blockedBy=page([]))
    text = with_issue("text_ok", blockedBy=page([]))
    runner = FakeRunner(ok("standing_ok"), ok("metadata_ok", no_blockers), ok("text_ok", text))
    result = run4(runner, ready_parse([("other/repo", real)]))
    assert result.outcome.reasons == ("dependency_unverifiable",)
    record = dataclasses.replace(result.dependencies.unresolved[0], number=fake)
    with pytest.raises(ValueError):
        _forge(result, dependencies=_answer((), (record,)))


@pytest.mark.parametrize("number", [0, 2147483648, -1, "7", None])
def test_an_out_of_range_or_mistyped_fact_number_is_refused_through_the_forge(number: Any) -> None:
    result = run_with_blocker()
    fact = dataclasses.replace(result.dependencies.facts[0], number=number)
    with pytest.raises(ValueError):
        _forge(result, dependencies=_answer((fact,), ()))


@pytest.mark.parametrize("name", ["", None, 7, ["x"]])
def test_a_fact_repository_that_is_not_a_name_is_refused(name: Any) -> None:
    result = run_with_blocker()
    fact = dataclasses.replace(result.dependencies.facts[0], repository=name)
    with pytest.raises(ValueError):
        _forge(result, dependencies=_answer((fact,), ()))


def test_a_legitimate_forged_result_still_works() -> None:
    result = run_with_blocker()
    again = _forge(result, dependencies=_answer(result.dependencies.facts, ()))
    assert again.outcome.status == "ok" and again.expected_dependencies == ((REPO, 7),)
    refused = _forge(
        result,
        outcome=Outcome("refused", reasons=("dependency_unverifiable",)),
        dependencies=None,
        stages_run=result.stages_run,
    )
    assert refused.outcome.reasons == ("dependency_unverifiable",)


def test_the_docstring_states_the_driver_only_rule_and_the_non_goal() -> None:
    doc = " ".join((intake_reads.IntakeReads.__doc__ or "").split())
    assert "Produced only by ``run_staged_reads``" in doc
    assert "not a trust boundary" in doc and "non-goal" in doc


def test_readable_text_refusal_retains_dependency_evidence() -> None:
    result = run4(four_stage_runner(), lambda _: text_parse(reasons=("goal_missing",)))
    assert result.dependencies is not None
    assert result.outcome.reasons == ("goal_missing",)
    assert result.outcome.status == "refused"


def test_dependency_failure_outranks_readable_text_refusal() -> None:
    runner = FakeRunner(
        ok("standing_ok"),
        ok("metadata_ok"),
        ok("text_ok"),
        CommandResult(1, "", "connection reset"),
    )
    result = run4(runner, lambda _: text_parse(reasons=("acceptance_missing",)))
    assert_failed(result, "github_unreachable", text_kept=True)
    assert result.outcome.reasons == ()


def test_text_refusal_still_reads_dependencies_and_combines_tier_three_reasons() -> None:
    runner = FakeRunner(
        ok("standing_ok"),
        ok("metadata_ok"),
        ok("text_ok"),
        answer(0, dependency_body(d0=D0, d1=D1)),
    )
    result = run4(
        runner,
        lambda _: text_parse(
            reasons=("goal_missing", "section_too_large"), dependencies=((REPO, 7), (REPO, 8))
        ),
    )
    assert result.outcome.status == "refused"
    assert result.outcome.reasons == ("goal_missing", "section_too_large", "dependency_open")
    assert result.stages_run == intake_reads.STAGES
    assert result.dependencies is not None


def test_tier_three_reasons_follow_d8_order_not_parser_order() -> None:
    runner = FakeRunner(
        ok("standing_ok"),
        ok("metadata_ok"),
        ok("text_ok"),
        answer(0, dependency_body(d0=D0, d1=D1)),
    )
    result = run4(
        runner,
        lambda _: text_parse(
            reasons=("section_too_large", "acceptance_missing", "goal_missing", "unsafe_markup"),
            dependencies=((REPO, 7), (REPO, 8)),
        ),
    )
    assert result.outcome.reasons == (
        "unsafe_markup",
        "goal_missing",
        "acceptance_missing",
        "section_too_large",
        "dependency_open",
    )


def test_dependency_failure_discards_text_refusal_reasons() -> None:
    runner = FakeRunner(
        ok("standing_ok"),
        ok("metadata_ok"),
        ok("text_ok"),
        CommandResult(1, "", "connection reset"),
    )
    result = run4(runner, lambda _: text_parse(reasons=("goal_missing",)))
    assert result.outcome.status == "failed"
    assert result.outcome.code == "github_unreachable"
    assert result.outcome.reasons == ()
    assert result.stages_run == intake_reads.STAGES


def test_tier_three_evaluator_orders_all_independent_reasons() -> None:
    facts = (intake_reads.DependencyFact(REPO, 7, "Issue", "OPEN", None, None),)
    evaluated = intake_reads.evaluate_tier_three(
        ("section_too_large", "unsafe_markup", "goal_missing"),
        Outcome("refused", reasons=("dependency_unverifiable",)),
        facts,
    )
    assert evaluated.status == "refused"
    assert evaluated.reasons == (
        "unsafe_markup",
        "goal_missing",
        "section_too_large",
        "dependency_open",
        "dependency_unverifiable",
    )


def test_tier_three_evaluator_propagates_failure_without_partial_refusal() -> None:
    failed = Outcome("failed", code="github_unreachable")
    evaluated = intake_reads.evaluate_tier_three(
        ("goal_missing",),
        failed,
        (intake_reads.DependencyFact(REPO, 7, "Issue", "OPEN", None, None),),
    )
    assert evaluated is failed


def test_section_ambiguous_stops_before_dependency_read() -> None:
    runner = four_stage_runner()
    result = run4(runner, lambda _: text_parse(reasons=("section_ambiguous",)))
    assert result.outcome.reasons == ("section_ambiguous",)
    assert result.stages_run == ("standing", "metadata", "text")
    assert len(runner.queries) == 3
