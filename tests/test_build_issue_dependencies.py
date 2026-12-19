"""Dependency extraction and resolution for ``verdict build-issue`` (task 5.1).

One test per rule of design D7 and of the "Every declared dependency must be
checkable and complete" requirement. The answers are fixtures shaped like the
``data.repository`` object of the recorded dependency read (aliases ``d0``,
``d1``, ...); nothing here calls GitHub.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from timeit import repeat
from typing import Any

import pytest

from verdict.intake_dependencies import (
    MAX_DEPENDENCY_IDENTITIES,
    DependencyAnswerError,
    DependencyResolution,
    DependencyState,
    check_dependencies,
    extract_dependencies,
    resolve_dependencies,
)

REPO = "owner/name"

OPEN = "dependency_open"
NOT_COMPLETED = "dependency_not_completed"
UNVERIFIABLE = "dependency_unverifiable"


# --- fixture builders ---------------------------------------------------


def issue(
    number: int, *, state: str = "CLOSED", reason: str | None = "COMPLETED", repo: str = REPO
) -> dict[str, Any]:
    return {
        "__typename": "Issue",
        "number": number,
        "repository": {"nameWithOwner": repo},
        "state": state,
        "stateReason": reason,
    }


def pull(
    number: int, *, state: str = "MERGED", merged: bool = True, repo: str = REPO
) -> dict[str, Any]:
    return {
        "__typename": "PullRequest",
        "number": number,
        "repository": {"nameWithOwner": repo},
        "state": state,
        "merged": merged,
    }


def blocker(number: int | None, repo: str | None) -> dict[str, Any]:
    node: dict[str, Any] = {}
    if number is not None:
        node["number"] = number
    if repo is not None:
        node["repository"] = {"nameWithOwner": repo}
    return node


def run(
    section: str | None,
    blocked_by: Sequence[Mapping[str, Any]] = (),
    answers: Mapping[str, Any] | None = None,
    *,
    repository: str = REPO,
) -> DependencyResolution:
    return check_dependencies(section, blocked_by, answers or {}, repository=repository)


def refused_lines(resolution: DependencyResolution) -> tuple[int, ...]:
    """Lines refused as unverifiable: prose (no canonical token) or ambiguous."""
    return tuple(
        sorted(set(resolution.prose_line_numbers) | set(resolution.ambiguous_line_numbers))
    )


def states(resolution: DependencyResolution) -> dict[str, str]:
    return {dep.identity.qualified: dep.state.value for dep in resolution.dependencies}


# --- identity -----------------------------------------------------------


def test_identity_bare_and_qualified_reference_to_this_repository_are_one_identity() -> None:
    plan = extract_dependencies("- #9\n- owner/name#9", [], repository=REPO)

    assert [i.qualified for i in plan.identities] == ["owner/name#9"]
    assert plan.queries == (("d0", plan.identities[0]),)
    assert plan.identities[0].found == ("section",)


def test_identity_same_local_blocker_found_twice_is_one_dependency_with_both_sources() -> None:
    resolution = run("#9", [blocker(9, "owner/name")], {"d0": issue(9, state="OPEN", reason=None)})

    assert len(resolution.dependencies) == 1
    only = resolution.dependencies[0]
    assert only.identity.qualified == "owner/name#9"
    assert only.identity.found == ("section", "blocked_by")
    assert resolution.trace == (("owner/name#9", "open", ("section", "blocked_by")),)
    assert only.state is DependencyState.OPEN
    assert resolution.reasons == (OPEN,)


def test_identity_is_repository_and_number_never_number_alone() -> None:
    plan = extract_dependencies("#9", [blocker(9, "other/repo")], repository=REPO)

    assert [i.qualified for i in plan.identities] == ["owner/name#9", "other/repo#9"]


def test_identity_local_closed_completed_does_not_make_other_repo_blocker_met() -> None:
    """Local #9 closed as completed; other/repo#9 open in blockedBy: never met."""
    resolution = run("#9", [blocker(9, "other/repo")], {"d0": issue(9)})

    assert states(resolution) == {"owner/name#9": "met", "other/repo#9": "unverifiable"}
    assert resolution.trace == (
        ("owner/name#9", "met", ("section",)),
        ("other/repo#9", "unverifiable", ("blocked_by",)),
    )
    assert resolution.reasons == (UNVERIFIABLE,)
    assert resolution.reason == UNVERIFIABLE


def test_refused_same_number_foreign_dependency_is_absent_from_persisted_decision(
    tmp_path: Any,
) -> None:
    resolution = run("#9", [blocker(9, "other/repo")], {"d0": issue(9)})
    record: dict[str, Any] = {
        "status": "refused",
        "reasons": list(resolution.reasons),
        **resolution.decision_payload_fields(),
    }

    decision_path = tmp_path / "decision.json"
    decision_path.write_text(json.dumps(record), encoding="utf-8")
    persisted = json.loads(decision_path.read_text(encoding="utf-8"))

    assert persisted["status"] == "refused"
    assert persisted["reasons"] == [UNVERIFIABLE]
    assert "dependencies" not in persisted
    assert states(resolution) == {"owner/name#9": "met", "other/repo#9": "unverifiable"}
    assert resolution.trace == (
        ("owner/name#9", "met", ("section",)),
        ("other/repo#9", "unverifiable", ("blocked_by",)),
    )


def test_identity_blocker_only_in_other_repository_is_not_resolved_as_the_local_number() -> None:
    """The local #9 is closed as completed, but only other/repo#9 is a blocker."""
    plan = extract_dependencies(None, [blocker(9, "other/repo")], repository=REPO)

    assert plan.queries == ()
    resolution = resolve_dependencies(plan, {})
    assert states(resolution) == {"other/repo#9": "unverifiable"}
    assert resolution.reasons == (UNVERIFIABLE,)


def test_identity_nothing_is_queried_for_another_repository() -> None:
    plan = extract_dependencies("other/repo#9 and #4", [blocker(5, "third/one")], repository=REPO)

    assert [(alias, ident.qualified) for alias, ident in plan.queries] == [("d0", "owner/name#4")]


def test_identity_aliases_are_positional_and_never_taken_from_issue_text() -> None:
    plan = extract_dependencies("#7\n#3\n#7\ndnine #5", [], repository=REPO)

    assert [(alias, ident.number) for alias, ident in plan.queries] == [
        ("d0", 7),
        ("d1", 3),
        ("d2", 5),
    ]


def test_identity_answer_for_a_different_number_is_unverifiable_and_not_met() -> None:
    resolution = run("#9", answers={"d0": issue(10)})

    assert states(resolution) == {"owner/name#9": "unverifiable"}
    assert resolution.reasons == (UNVERIFIABLE,)


def test_identity_answer_for_a_different_repository_is_unverifiable_and_not_met() -> None:
    resolution = run("#9", answers={"d0": issue(9, repo="other/repo")})

    assert states(resolution) == {"owner/name#9": "unverifiable"}
    assert resolution.reasons == (UNVERIFIABLE,)


def test_identity_answer_repository_is_matched_case_insensitively() -> None:
    resolution = run("#9", answers={"d0": issue(9, repo="Owner/Name")})

    assert states(resolution) == {"owner/name#9": "met"}
    assert resolution.reasons == ()


def test_identity_blocked_by_node_without_repository_is_github_response_invalid() -> None:
    for node in (
        blocker(9, None),
        {"number": 9, "repository": None},
        {"number": 9, "repository": {}},
        {"number": 9, "repository": {"nameWithOwner": ""}},
        {"number": 9, "repository": {"nameWithOwner": 5}},
        {"number": 9, "repository": {"nameWithOwner": "no-slash"}},
    ):
        with pytest.raises(DependencyAnswerError) as caught:
            extract_dependencies(None, [node], repository=REPO)
        assert caught.value.reason == "github_response_invalid"


def test_identity_blocked_by_node_without_number_is_github_response_invalid() -> None:
    for node in (
        blocker(None, "owner/name"),
        {"number": None, "repository": {"nameWithOwner": "owner/name"}},
        {"number": "9", "repository": {"nameWithOwner": "owner/name"}},
        {"number": True, "repository": {"nameWithOwner": "owner/name"}},
        {"number": 0, "repository": {"nameWithOwner": "owner/name"}},
    ):
        with pytest.raises(DependencyAnswerError) as caught:
            extract_dependencies(None, [node], repository=REPO)
        assert caught.value.reason == "github_response_invalid"


def test_identity_node_without_a_repository_is_never_treated_as_a_local_dependency() -> None:
    with pytest.raises(DependencyAnswerError):
        run("#9", [blocker(9, None)], {"d0": issue(9)})


def test_answer_repository_syntax_is_validated_before_case_insensitive_match() -> None:
    # Unicode characters that casefold to an ASCII owner/repository name must not
    # pass the spelling check, in either component of owner/name.
    cases = (("k/b", "\u212a/b"), ("s/b", "\u017f/b"), ("b/k", "b/\u212a"), ("b/s", "b/\u017f"))
    for local, answer in cases:
        plan = extract_dependencies("#1", [], repository=local)
        with pytest.raises(DependencyAnswerError) as caught:
            resolve_dependencies(plan, {"d0": issue(1, repo=answer)})
        assert caught.value.reason == "github_response_invalid"


def test_reference_allows_ordinary_explanatory_words_including_github() -> None:
    resolution = run("#9 in GitHub Actions", answers={"d0": issue(9)})

    assert resolution.reasons == ()
    assert states(resolution) == {"owner/name#9": "met"}
    assert resolution.ambiguous_line_numbers == ()


def test_reference_allows_http_and_www_as_plain_words() -> None:
    resolution = run("#9 in HTTP tools and www context", answers={"d0": issue(9)})

    assert resolution.reasons == ()
    assert states(resolution) == {"owner/name#9": "met"}


def test_reference_allows_digit_bearing_explanatory_words() -> None:
    for line in (
        "#9 for phase 2",
        "#9 for phase two, milestone 2026",
        "#9 required by v1.2",
        "#9 required by release 2026.12",
    ):
        resolution = run(line, answers=completed_for(line))

        assert resolution.reasons == (), line
        assert states(resolution) == {"owner/name#9": "met"}, line
        assert resolution.ambiguous_line_numbers == (), line


def test_identity_answer_that_is_missing_unasked_or_malformed_is_github_response_invalid() -> None:
    plan = extract_dependencies("#9", [], repository=REPO)
    bad_answers: list[Mapping[str, Any]] = [
        {},  # asked alias absent
        {"d0": issue(9), "d1": issue(1)},  # alias that was not asked
        {"d0": "closed"},
        {"d0": {**issue(9), "number": "9"}},
        {"d0": {**issue(9), "repository": None}},
        {"d0": {**issue(9), "repository": {"nameWithOwner": 3}}},
        {"d0": {**issue(9), "state": None}},
        {"d0": {**issue(9), "__typename": 3}},
        {"d0": pull(9, merged=True) | {"merged": "yes"}},
    ]
    for answers in bad_answers:
        with pytest.raises(DependencyAnswerError) as caught:
            resolve_dependencies(plan, answers)
        assert caught.value.reason == "github_response_invalid"


# --- case ---------------------------------------------------------------


def test_case_repository_is_compared_case_insensitively_and_the_argument_is_never_recased() -> None:
    plan = extract_dependencies(
        "OWNER/NAME#9\nOwner/Name#9\n#9", [blocker(9, "oWnEr/nAmE")], repository=REPO
    )

    assert [i.qualified for i in plan.identities] == ["owner/name#9"]
    assert plan.identities[0].found == ("section", "blocked_by")


def test_case_local_identity_uses_the_github_spelling_supplied_by_the_caller_as_given() -> None:
    plan = extract_dependencies(
        "owner/name#9\n#9", [blocker(9, "OWNER/name")], repository="Owner/Name"
    )

    assert [i.qualified for i in plan.identities] == ["Owner/Name#9"]


def test_case_foreign_repository_without_a_blocker_falls_back_to_the_lowercase_text_form() -> None:
    plan = extract_dependencies("Other/REPO#9", [], repository=REPO)

    assert [i.qualified for i in plan.identities] == ["other/repo#9"]


def test_case_other_repository_spellings_are_one_identity_and_github_spelling_wins() -> None:
    plan = extract_dependencies(
        "other/repo#9\nOTHER/REPO#9", [blocker(9, "Other/Repo")], repository=REPO
    )

    assert [i.qualified for i in plan.identities] == ["Other/Repo#9"]
    assert plan.identities[0].found == ("section", "blocked_by")


def test_case_other_repository_is_case_folded_for_the_unverifiable_state() -> None:
    resolution = run("OTHER/REPO#9")

    assert states(resolution) == {"other/repo#9": "unverifiable"}


# --- bound --------------------------------------------------------------


def test_bound_is_25_identities() -> None:
    assert MAX_DEPENDENCY_IDENTITIES == 25


def test_bound_exactly_25_distinct_identities_are_all_resolved() -> None:
    section = "\n".join(f"#{n}" for n in range(1, 26))
    answers = {f"d{i}": issue(i + 1) for i in range(25)}

    resolution = run(section, answers=answers)

    assert len(resolution.dependencies) == 25
    assert resolution.reasons == ()
    assert resolution.over_limit is False


def test_bound_more_than_25_distinct_identities_is_unverifiable_and_nothing_is_queried() -> None:
    section = "\n".join(f"#{n}" for n in range(1, 27))
    plan = extract_dependencies(section, [], repository=REPO)

    assert plan.over_limit is True
    assert plan.queries == ()
    resolution = resolve_dependencies(plan, {})
    assert resolution.reasons == (UNVERIFIABLE,)
    assert resolution.over_limit is True
    assert resolution.accepted_dependencies() is None
    assert all(dep.state is DependencyState.UNVERIFIABLE for dep in resolution.dependencies)


def test_bound_counts_distinct_identities_not_references() -> None:
    section = "\n".join(["#1"] * 40 + ["owner/name#1"] * 40)

    plan = extract_dependencies(section, [], repository=REPO)

    assert plan.over_limit is False
    assert len(plan.identities) == 1


def test_bound_counts_identities_in_other_repositories_too() -> None:
    section = "\n".join(f"#{n}" for n in range(1, 25))
    blockers = [blocker(1, "other/repo"), blocker(2, "other/repo")]

    plan = extract_dependencies(section, blockers, repository=REPO)

    assert len(plan.identities) == 26
    assert plan.over_limit is True


def test_bound_blocked_by_identities_count_with_the_section_ones() -> None:
    section = "\n".join(f"#{n}" for n in range(1, 21))
    blockers = [blocker(n, "owner/name") for n in range(15, 31)]

    plan = extract_dependencies(section, blockers, repository=REPO)

    assert len(plan.identities) == 30
    assert plan.over_limit is True


# --- tiers: met, open, not completed, unresolved ------------------------


def test_tiers_closed_as_completed_and_merged_pull_request_are_met() -> None:
    resolution = run("#1\n#2", answers={"d0": issue(1), "d1": pull(2)})

    assert states(resolution) == {"owner/name#1": "met", "owner/name#2": "met"}
    assert resolution.reasons == ()
    assert resolution.reason is None


def test_tiers_open_issue_and_open_pull_request_are_dependency_open() -> None:
    resolution = run(
        "#1\n#2",
        answers={
            "d0": issue(1, state="OPEN", reason=None),
            "d1": pull(2, state="OPEN", merged=False),
        },
    )

    assert states(resolution) == {"owner/name#1": "open", "owner/name#2": "open"}
    assert resolution.reasons == (OPEN,)


def test_tiers_reopened_issue_is_open() -> None:
    resolution = run("#1", answers={"d0": issue(1, state="OPEN", reason="REOPENED")})

    assert states(resolution) == {"owner/name#1": "open"}


def test_tiers_not_planned_issue_and_unmerged_closed_pull_request_are_not_completed() -> None:
    resolution = run(
        "#1\n#2",
        answers={"d0": issue(1, reason="NOT_PLANNED"), "d1": pull(2, state="CLOSED", merged=False)},
    )

    assert states(resolution) == {"owner/name#1": "not_completed", "owner/name#2": "not_completed"}
    assert resolution.reasons == (NOT_COMPLETED,)


def test_tiers_null_alias_is_unresolved_and_unverifiable() -> None:
    resolution = run("#1\n#2", answers={"d0": issue(1), "d1": None})

    assert states(resolution) == {"owner/name#1": "met", "owner/name#2": "unverifiable"}
    assert resolution.reasons == (UNVERIFIABLE,)


def test_tiers_closed_issue_without_a_completed_reason_is_not_met() -> None:
    for reason in (None, "DUPLICATE", "SOMETHING_NEW"):
        resolution = run("#1", answers={"d0": issue(1, reason=reason)})

        assert states(resolution) == {"owner/name#1": "unverifiable"}, reason
        assert resolution.reasons == (UNVERIFIABLE,)


def test_tiers_contradictory_or_unknown_state_is_not_met() -> None:
    answers_list = [
        {"d0": pull(1, state="CLOSED", merged=True)},
        {"d0": pull(1, state="MERGED", merged=False)},
        {"d0": issue(1, state="LIMBO", reason=None)},
        {"d0": {**issue(1), "__typename": "Discussion"}},
    ]
    for answers in answers_list:
        resolution = run("#1", answers=answers)

        assert states(resolution) == {"owner/name#1": "unverifiable"}
        assert resolution.reasons == (UNVERIFIABLE,)


def test_tiers_reasons_are_reported_in_table_order_with_reason_the_first() -> None:
    resolution = run(
        "#1\n#2\n#3\n#4\nSB2 merged",
        answers={
            "d0": None,
            "d1": issue(2, reason="NOT_PLANNED"),
            "d2": issue(3, state="OPEN", reason=None),
            "d3": issue(4),
        },
    )

    assert resolution.reasons == (OPEN, NOT_COMPLETED, UNVERIFIABLE)
    assert resolution.reason == OPEN


def test_tiers_blocked_by_link_without_a_section_is_dependency_open() -> None:
    resolution = run(
        None, [blocker(1425, "owner/name")], {"d0": issue(1425, state="OPEN", reason=None)}
    )

    assert resolution.reasons == (OPEN,)
    assert states(resolution) == {"owner/name#1425": "open"}


def test_tiers_no_section_and_no_blockers_means_no_dependencies() -> None:
    resolution = run(None)

    assert resolution.dependencies == ()
    assert resolution.reasons == ()
    assert resolution.accepted_dependencies() == []


def test_tiers_accepted_record_lists_qualified_identity_state_and_how_it_was_found() -> None:
    resolution = run(
        "#1", [blocker(1, "owner/name"), blocker(2, "owner/name")], {"d0": issue(1), "d1": pull(2)}
    )

    assert resolution.accepted_dependencies() == [
        {"identity": "owner/name#1", "state": "met", "found": ["section", "blocked_by"]},
        {"identity": "owner/name#2", "state": "met", "found": ["blocked_by"]},
    ]
    json.dumps(resolution.accepted_dependencies())


def test_tiers_a_refused_resolution_has_no_dependencies_field_to_persist() -> None:
    resolution = run("#9", [blocker(9, "other/repo")], {"d0": issue(9)})

    assert resolution.reasons == (UNVERIFIABLE,)
    assert resolution.accepted_dependencies() is None


# --- prose-only refusal -------------------------------------------------


def test_prose_only_line_without_a_number_is_dependency_unverifiable() -> None:
    resolution = run("SB2 (build-issue) merged.")

    assert resolution.reasons == (UNVERIFIABLE,)
    assert resolution.reason == UNVERIFIABLE
    assert resolution.prose_line_numbers == (1,)
    assert resolution.dependencies == ()
    assert resolution.accepted_dependencies() is None


def test_prose_only_none_with_trailing_prose_declares_no_dependency() -> None:
    resolution = run("None; preparation only.")

    assert resolution.reasons == ()
    assert resolution.dependencies == ()
    assert resolution.prose_line_numbers == ()


@pytest.mark.parametrize(
    "line", ["none", "None", "NONE.", "nothing", "Nothing to wait for", "n/a", "N/A", "  n/a - new"]
)
def test_prose_only_none_nothing_and_na_in_any_case_are_checkable(line: str) -> None:
    resolution = run(line)

    assert resolution.reasons == ()
    assert resolution.prose_line_numbers == ()


@pytest.mark.parametrize("line", ["nonexistent", "nothingness", "n/ab", "notes: none", "- none"])
def test_prose_only_words_that_merely_start_like_none_are_not_checkable(line: str) -> None:
    resolution = run(line)

    assert resolution.reasons == (UNVERIFIABLE,)
    assert resolution.prose_line_numbers == (1,)


def test_prose_only_line_with_a_reference_may_carry_other_words() -> None:
    resolution = run("deliver merged, see #1269 for details", answers={"d0": issue(1269)})

    assert resolution.reasons == ()
    assert states(resolution) == {"owner/name#1269": "met"}
    assert resolution.prose_line_numbers == ()


def test_prose_only_line_among_checkable_lines_refuses_and_still_resolves_the_rest() -> None:
    resolution = run(
        "#1\n\n   \nSB2 (build-issue) merged.\nnone",
        answers={"d0": issue(1, state="OPEN", reason=None)},
    )

    assert resolution.reasons == (OPEN, UNVERIFIABLE)
    assert resolution.prose_line_numbers == (4,)


def test_prose_only_blank_and_empty_sections_declare_no_dependency() -> None:
    for section in ("", "\n\n", "   \n\t\n"):
        resolution = run(section)

        assert resolution.reasons == ()
        assert resolution.dependencies == ()
        assert resolution.accepted_dependencies() == []


def test_prose_only_nothing_is_queried_for_a_refused_prose_line() -> None:
    plan = extract_dependencies("SB2 (build-issue) merged.", [], repository=REPO)

    assert plan.queries == ()
    assert plan.prose_line_numbers == (1,)


@pytest.mark.parametrize("line", ["issue 9", "foo#9", "a/b/c#9", "see/#9", "&#9;", "#9abc"])
def test_prose_only_text_that_is_not_a_reference_is_not_one(line: str) -> None:
    plan = extract_dependencies(line, [], repository=REPO)

    assert plan.identities == ()
    assert set(plan.prose_line_numbers) | set(plan.ambiguous_line_numbers) == {1}


@pytest.mark.parametrize("ref", ["#0", "#007", "#99999999999", "owner/name#0", "secret/a#01"])
def test_prose_only_reference_with_an_impossible_number_is_unverifiable(ref: str) -> None:
    # The line is atomic: #4 on the refused line adds no identity; #5 on another line does.
    plan = extract_dependencies(f"{ref} and #4\n#5", [], repository=REPO)

    assert [i.qualified for i in plan.identities] == ["owner/name#5"]
    assert plan.invalid_reference_lines == (1,)
    assert plan.invalid_reference_count == 1
    resolution = resolve_dependencies(plan, {"d0": issue(5)})
    assert resolution.reasons == (UNVERIFIABLE,)
    assert resolution.invalid_reference_lines == (1,)
    assert resolution.accepted_dependencies() is None


def test_prose_only_no_issue_token_text_reaches_the_result_trace_or_exception() -> None:
    plan = extract_dependencies("secret/a#01 and #4\nsupersecret zebra\n#5", [], repository=REPO)
    resolution = resolve_dependencies(plan, {"d0": issue(5)})

    for token in ("secret", "a#01", "supersecret", "zebra"):
        for shown in (
            repr(plan),
            str(plan),
            repr(resolution),
            str(resolution),
            repr(resolution.trace),
        ):
            assert token not in shown
    with pytest.raises(DependencyAnswerError) as caught:
        resolve_dependencies(plan, {"d0": {**issue(5), "number": "secret"}})
    assert "secret" not in str(caught.value)


def test_prose_only_references_are_found_in_markdown_lists_and_punctuation() -> None:
    plan = extract_dependencies(
        "- [x] #1\n* (#2)\n+ owner/name#3, then #4.\n- other/repo#5;", [], repository=REPO
    )

    assert [i.qualified for i in plan.identities] == [
        "owner/name#1",
        "owner/name#2",
        "owner/name#3",
        "owner/name#4",
        "other/repo#5",
    ]


def test_repository_that_is_not_owner_slash_name_is_a_programming_error() -> None:
    with pytest.raises(ValueError):
        extract_dependencies("#1", [], repository="not-a-repo")


# --- separator grammar: every reference-shaped token on a line must be unambiguous


@pytest.mark.parametrize("line", ["#1/#2", "#1/other/repo#2", "#1-#2", "#1+#2", "#1&#2", "#1and#2"])
def test_separator_adjacent_references_through_other_characters_make_the_line_ambiguous(
    line: str,
) -> None:
    resolution = run(line)

    assert resolution.reasons == (UNVERIFIABLE,)
    assert resolution.reason == UNVERIFIABLE
    assert refused_lines(resolution) == (1,)
    assert resolution.dependencies == ()
    assert resolution.accepted_dependencies() is None


@pytest.mark.parametrize("line", ["#1/#2", "#1/other/repo#2", "#1-#2"])
def test_separator_ambiguous_line_never_reports_its_completed_first_reference_as_met(
    line: str,
) -> None:
    plan = extract_dependencies(line, [], repository="a/b")

    assert plan.queries == ()
    assert plan.identities == ()
    assert set(plan.prose_line_numbers) | set(plan.ambiguous_line_numbers) == {1}
    resolution = resolve_dependencies(plan, {})
    assert resolution.reasons == (UNVERIFIABLE,)
    assert all(state != "met" for _, state, _ in resolution.trace)
    assert resolution.accepted_dependencies() is None


def test_separator_ambiguity_is_per_line_and_other_lines_still_resolve() -> None:
    resolution = run("#1-#2\n#3", answers={"d0": issue(3)})

    assert states(resolution) == {"owner/name#3": "met"}
    assert refused_lines(resolution) == (1,)
    assert resolution.reasons == (UNVERIFIABLE,)


@pytest.mark.parametrize(
    "line", ["#1, #2", "#1,#2", "#1;#2", "#1; #2", "#1 and #2", "#1, and #2", "#1 #2"]
)
def test_separator_whitespace_comma_semicolon_and_and_separate_references(line: str) -> None:
    plan = extract_dependencies(line, [], repository=REPO)

    assert [i.number for i in plan.identities] == [1, 2]
    assert plan.ambiguous_line_numbers == ()


@pytest.mark.parametrize("line", ["#1/docs", "#1/", "#1/ #2", "#1/docs and #2"])
def test_separator_path_suffix_is_never_a_reference_and_never_a_prefix_match(line: str) -> None:
    resolution = run(line, answers={})

    assert resolution.dependencies == ()
    assert resolution.reasons == (UNVERIFIABLE,)
    assert resolution.accepted_dependencies() is None


def test_separator_unrecognised_reference_shape_beside_a_valid_one_is_ambiguous() -> None:
    for line in ("#1 &#9;", "#1 foo#2", "#1 a/b/c#2", "#1 #2abc"):
        plan = extract_dependencies(line, [], repository=REPO)

        assert plan.identities == (), line
        assert plan.ambiguous_line_numbers == (1,), line


# --- malformed numbers: never accept a prefix of a longer number --------


def completed_for(line: str) -> dict[str, Any]:
    """Answers, all closed as completed, for exactly the aliases the plan asks for."""
    plan = extract_dependencies(line, [], repository=REPO)
    return {alias: issue(ident.number) for alias, ident in plan.queries}


@pytest.mark.parametrize(
    "line",
    [
        "#1 #-2",
        "#1 #+2",
        "#1 #\uff12",
        "#1 #1.5",
        "#1 #2.5",
        "#1 #\u0662",
        "#1 #2x",
        "#1 #x",
        "#1 #_2",
        "#1 #1e3",
        "#1 owner/name#1.5",
        "#1 #1/2",
    ],
)
def test_malformed_number_beside_a_completed_reference_refuses_the_whole_line(line: str) -> None:
    resolution = run(line, answers=completed_for(line))

    assert resolution.reasons == (UNVERIFIABLE,)
    assert resolution.ambiguous_line_numbers == (1,)
    assert resolution.dependencies == ()
    assert all(state != "met" for _, state, _ in resolution.trace)
    assert resolution.accepted_dependencies() is None


def test_malformed_number_decimal_point_never_becomes_its_integer_prefix() -> None:
    plan = extract_dependencies("#1.5", [], repository=REPO)

    assert plan.identities == ()
    assert plan.queries == ()
    assert plan.ambiguous_line_numbers == (1,)


@pytest.mark.parametrize(
    "line", ["#1.", "#1,", "see #1;", "see #1.", "(#1)", "(#1).", "#1:", "#1!", "#1?", "[#1]"]
)
def test_malformed_number_sentence_ending_punctuation_still_names_the_reference(line: str) -> None:
    resolution = run(line, answers=completed_for(line))

    assert states(resolution) == {"owner/name#1": "met"}, line
    assert resolution.reasons == ()
    assert resolution.ambiguous_line_numbers == ()


def test_malformed_number_other_line_is_unaffected_by_a_refused_line() -> None:
    resolution = run("#1 #-2\n#1.", answers=completed_for("#1."))

    assert states(resolution) == {"owner/name#1": "met"}
    assert resolution.ambiguous_line_numbers == (1,)
    assert resolution.reasons == (UNVERIFIABLE,)


# --- casing across the numbers of one repository -------------------------


def test_case_one_github_spelling_applies_to_every_number_of_that_repository() -> None:
    plan = extract_dependencies(
        "other/repo#1 other/repo#2\nOTHER/REPO#3", [blocker(1, "Other/Repo")], repository=REPO
    )

    assert [i.qualified for i in plan.identities] == [
        "Other/Repo#1",
        "Other/Repo#2",
        "Other/Repo#3",
    ]


def test_case_spelling_from_a_later_blocker_also_reaches_earlier_text_references() -> None:
    plan = extract_dependencies("other/repo#1", [blocker(7, "Other/Repo")], repository=REPO)

    assert [i.qualified for i in plan.identities] == ["Other/Repo#1", "Other/Repo#7"]


def test_case_numbers_in_two_repositories_are_never_merged_by_spelling() -> None:
    plan = extract_dependencies("a/x#1 A/Y#1", [blocker(2, "A/X")], repository=REPO)

    assert [i.qualified for i in plan.identities] == ["A/X#1", "a/y#1", "A/X#2"]


# --- GitHub URLs are an unhandled reference form -------------------------


@pytest.mark.parametrize(
    "line",
    [
        "#1 [second](https://github.com/a/b/issues/2)",
        "[#1](https://github.com/other/repo/issues/2)",
        "[#1](https://github.com/a/b/issues/1)",
        "#1 https://github.com/a/b/pull/2",
        "#1 HTTPS://GitHub.com/A/B/Issues/2",
        "#1 http://www.github.com/a/b/issues/2",
        "#1 github.com/a/b/pull/2",
        "#1 <https://github.com/a/b/issues/2>",
        "https://github.com/owner/name/issues/9",
    ],
)
def test_url_github_issue_or_pull_link_refuses_the_whole_line(line: str) -> None:
    resolution = run(line, answers=completed_for(line))

    assert resolution.reasons == (UNVERIFIABLE,)
    assert refused_lines(resolution) == (1,)
    assert resolution.dependencies == ()
    assert resolution.accepted_dependencies() is None


def test_url_conflicting_label_and_target_never_counts_the_label_as_met() -> None:
    plan = extract_dependencies(
        "[#1](https://github.com/other/repo/issues/2)", [], repository="a/b"
    )

    assert plan.identities == ()
    assert plan.queries == ()


def test_url_to_something_that_is_not_an_issue_or_pull_is_refused_too() -> None:
    # Refusing every URL is deliberate: a link on a dependency line cannot be audited,
    # so it is never trusted, whether or not it points at an issue or a pull request.
    refused_line = run("#1 see https://github.com/a/b/wiki", answers={})

    assert refused_line.reasons == (UNVERIFIABLE,)
    assert refused_line.dependencies == ()


# --- ONE fail-closed rule: after the canonical references are removed, only
# separators and ordinary words may remain on the line --------------------

AB = "a/b"


def ab_answers(line: str) -> dict[str, Any]:
    """a/b#1 closed as completed; every other asked alias closed as completed too."""
    plan = extract_dependencies(line, [], repository=AB)
    return {alias: issue(ident.number, repo=AB) for alias, ident in plan.queries}


def refused(line: str) -> None:
    resolution = check_dependencies(line, [], ab_answers(line), repository=AB)

    assert resolution.reasons == (UNVERIFIABLE,), line
    assert resolution.reason == UNVERIFIABLE
    assert all(state != "met" for _, state, _ in resolution.trace), line
    assert resolution.dependencies == (), line
    assert resolution.accepted_dependencies() is None


@pytest.mark.parametrize(
    "line",
    [
        "#1 [second](https://github.com:443/a/b/issues/2)",
        "#1 https://github.com/a/b/%69ssues/2",
        "#1 \uff032",
        "#1 \uff03\uff12",
        "#1 # 2",
        "#1 #.5",
        "#1 #!2",
        "other/repo\u200b#1",
        "other/repo\u00ad#1",
        "#1 github.example.com/a/b/issues/2",
    ],
)
def test_rule_look_alike_or_unhandled_form_beside_a_completed_reference_refuses_the_line(
    line: str,
) -> None:
    refused(line)


@pytest.mark.parametrize(
    "line",
    [
        "#1 https://github.com/a/b/wiki",
        "#1 https://example.com/page",
        "#1 \ufe5f2",
        "#1 \u00b22",
        "#1 \uff0f#2",
        "#1 a\\b",
        "#1 50%",
        "#1 mail me@x",
        "#1 [x](y)",
        "#1 \u0662 days",
        "#1 \u2460 days",
    ],
)
def test_rule_every_url_host_script_or_normalised_look_alike_is_refused_not_trusted(
    line: str,
) -> None:
    # Refusing every URL is deliberate: a link on a dependency line cannot be audited
    # (the label, the host, the port, the encoding and the path can all disagree with
    # the number), so it is never trusted, whether or not it points at an issue.
    refused(line)


@pytest.mark.parametrize(
    "char",
    [
        "\u200b",
        "\u00ad",
        "\u202e",
        "\ufeff",
        "\x00",
        "\x0b",
        "\x0c",
        "\x7f",
        "\ud800",
        "\ue000",
        "\u0378",
    ],
)
def test_rule_control_format_surrogate_private_and_unassigned_characters_refuse_the_line(
    char: str,
) -> None:
    refused(f"#1 and{char}words")
    refused(f"#1{char}")


def test_rule_nothing_on_a_refused_line_counts_but_other_lines_still_resolve() -> None:
    line = "#1 see 2 weeks\n#3"
    resolution = check_dependencies(line, [], ab_answers(line), repository=AB)

    assert states(resolution) == {"a/b#1": "met", "a/b#3": "met"}
    assert resolution.ambiguous_line_numbers == ()
    assert resolution.reasons == ()


@pytest.mark.parametrize(
    "line", ["#1", "#1 and #2", "blocked by #1.", "#1, #2", "see #1;", "(#1)", "- [x] #1", "(#1)."]
)
def test_rule_plain_references_with_ordinary_words_are_still_checkable(line: str) -> None:
    resolution = check_dependencies(line, [], ab_answers(line), repository=AB)

    assert resolution.reasons == (), line
    assert resolution.ambiguous_line_numbers == ()
    assert {state for _, state, _ in resolution.trace} == {"met"}


@pytest.mark.parametrize("line", ["none", "NONE", "None; preparation only.", "n/a", "N/A - new"])
def test_rule_none_lines_stay_checkable_and_declare_no_dependency(line: str) -> None:
    resolution = check_dependencies(line, [], {}, repository=AB)

    assert resolution.reasons == ()
    assert resolution.dependencies == ()
    assert resolution.ambiguous_line_numbers == ()


def test_rule_none_line_with_ordinary_numeric_explanation_is_checkable() -> None:
    resolution = run("none, after 2 weeks")

    assert resolution.reasons == ()
    assert resolution.dependencies == ()


def test_rule_number_words_on_reference_lines_are_explanatory_prose() -> None:
    for line in ("1. #1", "SB2 merged, see #1"):
        resolution = run(line, answers=completed_for(line))

        assert resolution.reasons == (), line
        assert states(resolution) == {"owner/name#1": "met"}, line


def test_rule_line_splitting_is_cr_lf_only_so_a_vertical_tab_cannot_hide_a_line() -> None:
    plan = extract_dependencies("#1\x0b#2", [], repository=AB)

    assert plan.identities == ()
    assert plan.ambiguous_line_numbers == (1,)


# --- round 5: keyword stand-in, line-atomic numbers, marks, line separators -----


@pytest.mark.parametrize(
    "line", ["none.com #1", "nothing.com #1", "n/a.b #1", "none.a", "none.com", "NONE.com", "n/a.b"]
)
def test_keyword_leading_none_cannot_hide_a_hostname_dot(line: str) -> None:
    refused(line)


@pytest.mark.parametrize("line", ["none", "NONE", "n/a", "N/A", "nothing", "None."])
def test_keyword_plain_none_nothing_and_na_still_pass(line: str) -> None:
    resolution = check_dependencies(line, [], {}, repository=AB)

    assert resolution.reasons == ()
    assert resolution.dependencies == ()
    assert resolution.accepted_dependencies() == []


@pytest.mark.parametrize(
    "line",
    [
        "#1 #02",
        "#02 #1",
        "#1 #0",
        "#0 #1",
        "#1 #2147483648",
        "#2147483648 #1",
        "#1 sentinelxyz/a#01",
        "sentinelxyz/a#01 #1",
        "#1 and #000",
        "#1 a/b#2147483648",
    ],
)
def test_atomic_line_with_an_invalid_number_adds_no_identity_in_either_order(line: str) -> None:
    refused(line)
    plan = extract_dependencies(line, [], repository=AB)
    assert plan.identities == ()
    assert plan.queries == ()
    assert plan.invalid_reference_lines == (1,)
    assert plan.invalid_reference_count >= 1


def test_atomic_invalid_line_keeps_the_identities_of_other_lines() -> None:
    for section in ("#1 #02\n#5", "#5\n#1 #02", "#02 #1\n#5\n#0"):
        resolution = check_dependencies(section, [], ab_answers(section), repository=AB)

        assert states(resolution) == {"a/b#5": "met"}, section
        assert resolution.reasons == (UNVERIFIABLE,)
        assert resolution.accepted_dependencies() is None
        assert resolution.invalid_reference_lines[0] in (1, 2)


def test_percent_alone_beside_a_completed_reference_refuses_the_line() -> None:
    refused("#1 %")


@pytest.mark.parametrize(
    "line",
    ["e\u0301#1", "other\u0301a/b#1", "#1 and e\u0301a/b#1", "x\u0301#1", "#1 and e\u0301#1"],
)
def test_combining_mark_before_hash_or_inside_a_repository_token_refuses_the_line(
    line: str,
) -> None:
    refused(line)


def test_precomposed_and_decomposed_look_alikes_are_refused_the_same_way() -> None:
    refused("\u00e9#1")
    refused("e\u0301#1")


@pytest.mark.parametrize(
    "line",
    ["#1\u2028#2", "#1\u2029#2", "#1\x85#2", "#1\u2028prose", "#1\u2029prose", "#1\x85prose"],
)
def test_unicode_line_separators_refuse_the_line_instead_of_hiding_text(line: str) -> None:
    refused(line)


# --- round 6: normalization stability, IDNA separators, GitHub name syntax ---------


@pytest.mark.parametrize(
    "line",
    [
        "other\uff0da/b#1",
        "#1 other\uff0da/b#1",
        "other\uff0d#1",
        "none\u3002com #1",
        "none\uff0ecom #1",
        "none\uff61com #1",
    ],
)
def test_nfkc_line_that_normalization_would_change_is_refused_before_extraction(line: str) -> None:
    refused(line)


@pytest.mark.parametrize(
    "line",
    ["none\u3002com", "none\uff61com", "#1\u3002", "#1 a\u3002b", "#1 and\u3002", "#1 \u3002 x"],
)
def test_idna_label_separators_u3002_uff61_uff0e_are_refused_explicitly(line: str) -> None:
    # RFC 3490 label separators: U+002E, U+3002, U+FF0E, U+FF61.
    resolution = check_dependencies(line, [], ab_answers(line), repository=AB)

    assert resolution.reasons == (UNVERIFIABLE,)
    assert all(state != "met" for _, state, _ in resolution.trace)
    assert resolution.accepted_dependencies() is None


@pytest.mark.parametrize(
    "line",
    [
        "#1 a-/b#2",
        "#1 -a/b#2",
        "#1 a/" + "x" * 101 + "#2",
        "a/" + "x" * 101 + "#2 #1",
        "#1 " + "o" * 40 + "/b#2",
        "#1 a/..#2",
        "#1 a/.#2",
        "#1 -/b#2",
    ],
)
def test_github_name_syntax_impossible_owner_or_name_refuses_the_whole_line(line: str) -> None:
    refused(line)
    plan = extract_dependencies(line, [], repository=AB)
    assert plan.identities == ()
    assert plan.queries == ()


def test_overlong_repository_cannot_be_shortened_to_a_valid_suffix() -> None:
    section = "#1 " + "a" * 40 + "/b#1 a/" + "b" * 101 + "#2\n#5"
    plan = extract_dependencies(section, [], repository=AB)

    assert plan.invalid_reference_lines == (1,)
    assert plan.invalid_reference_count == 2
    assert [identity.qualified for _, identity in plan.queries] == ["a/b#5"]


@pytest.mark.parametrize("suffix", ["", " #1", "/b#1x"])
def test_long_owner_runs_scale_linearly(suffix: str) -> None:
    def cost(size: int) -> float:
        line = "a" * size + suffix
        return min(
            repeat(lambda: extract_dependencies(line, [], repository=AB), repeat=5, number=1)
        )

    # Eight times the input: allow headroom over 8x but catch quadratic (~64x) scans.
    short = cost(1024)
    assert cost(8192) < 24 * short


def test_github_name_syntax_impossible_name_does_not_refuse_other_lines() -> None:
    section = "#1 a-/b#2\n#5"
    resolution = check_dependencies(section, [], ab_answers(section), repository=AB)

    assert states(resolution) == {"a/b#5": "met"}
    assert resolution.reasons == (UNVERIFIABLE,)


@pytest.mark.parametrize(
    "line,identity",
    [
        ("a/b.c#1", "a/b.c#1"),
        ("a/b_#1", "a/b_#1"),
        ("a/b-#1", "a/b-#1"),
        ("ax/b#1", "ax/b#1"),
        ("a-x/b#1", "a-x/b#1"),
        ("a/" + "x" * 100 + "#1", "a/" + "x" * 100 + "#1"),
        ("o" * 39 + "/b#1", "o" * 39 + "/b#1"),
        ("a/..b#1", "a/..b#1"),
    ],
)
def test_github_name_syntax_valid_but_foreign_repository_is_unverifiable_not_refused(
    line: str, identity: str
) -> None:
    resolution = check_dependencies(line, [], {}, repository=AB)

    assert states(resolution) == {identity: "unverifiable"}
    assert resolution.reasons == (UNVERIFIABLE,)
    assert resolution.ambiguous_line_numbers == ()
    assert resolution.invalid_reference_lines == ()


def test_github_name_syntax_repository_argument_and_blockers_use_the_same_syntax() -> None:
    with pytest.raises(ValueError):
        extract_dependencies("#1", [], repository="a-/b")
    with pytest.raises(DependencyAnswerError):
        extract_dependencies(None, [blocker(1, "-a/b")], repository=AB)


def test_controls_plain_lines_still_resolve_after_the_new_checks() -> None:
    for line in ("#1 and #2", "none", "None; preparation only."):
        resolution = check_dependencies(line, [], ab_answers(line), repository=AB)
        assert resolution.reasons == (), line

    section = "#1\r\n#5"
    resolution = check_dependencies(section, [], ab_answers(section), repository=AB)
    assert states(resolution) == {"a/b#1": "met", "a/b#5": "met"}
    assert resolution.reasons == ()


# --- round 7: allowlist of line characters ---------------------------------------

TYPOGRAPHIC = ("\u2013", "\u2014", "\u2018", "\u2019", "\u201c", "\u201d")


def test_allowlist_is_ascii_printable_tab_and_six_typographic_characters_only() -> None:
    from verdict import intake_dependencies as module

    expected = {chr(c) for c in range(0x20, 0x7F)} | {"\t"} | set(TYPOGRAPHIC)
    assert frozenset(expected) == module.ALLOWED_LINE_CHARACTERS
    assert "\r" not in module.ALLOWED_LINE_CHARACTERS
    assert "\n" not in module.ALLOWED_LINE_CHARACTERS


@pytest.mark.parametrize(
    "line",
    [
        "#1 q\u0301.com",
        "none q\u0301.com",
        "other\u2044#1",
        "other\u2215#1",
        "other\u2044a/b#1",
        "other\u2215a/b#1",
        "#1 other\u2044a/b#1",
        "#1 other\u2215a/b#1",
        "#1 \u0430/b#2",
        "#1 \u03b1/b#2",
        "#1 caf\u00e9",
        "#1 \u4f9d\u5b58",
    ],
)
def test_allowlist_any_character_outside_it_refuses_the_whole_line(line: str) -> None:
    refused(line)
    plan = extract_dependencies(line, [], repository=AB)
    assert plan.identities == ()
    assert plan.queries == ()
    assert plan.ambiguous_line_numbers == (1,)


def test_allowlist_refusal_is_per_line_and_the_next_line_still_resolves() -> None:
    section = "#1 q\u0301.com\n#5"
    resolution = check_dependencies(section, [], ab_answers(section), repository=AB)

    assert states(resolution) == {"a/b#5": "met"}
    assert resolution.ambiguous_line_numbers == (1,)
    assert resolution.reasons == (UNVERIFIABLE,)


@pytest.mark.parametrize(
    "char",
    [
        "\u00e9",  # precomposed letter
        "e\u0301",  # letter plus combining mark
        "\u0301",  # lone mark
        "\u0430",  # Cyrillic letter
        "\u0662",  # Arabic-Indic digit
        "\u2460",  # circled digit
        "\u00b2",  # superscript
        "\u200b",  # Cf
        "\u2028",  # Zl
        "\u00a0",  # no-break space (Zs)
        "\u3000",  # ideographic space (Zs)
        "\u2003",  # em space (Zs)
        "\u2044",
        "\u2215",
        "\u3002",
        "\x7f",
        "\x1b",
        "\x0b",
        "\u2012",  # figure dash: only en and em dash are allowed
        "\u2010",  # hyphen
        "\u2212",  # minus
        "\u201a",  # low single quote
        "\u2026",  # ellipsis (NFKC would change it)
        "\U0001f600",
    ],
)
def test_allowlist_each_kind_of_character_outside_it_refuses_the_line(char: str) -> None:
    refused(f"#1 and{char}words")
    refused(f"#1{char}")
    refused(f"{char}#1")


@pytest.mark.parametrize("char", TYPOGRAPHIC)
def test_allowlist_each_of_the_six_typographic_characters_is_accepted(char: str) -> None:
    line = f"#1 {char} the resolver"
    resolution = check_dependencies(line, [], ab_answers(line), repository=AB)

    assert states(resolution) == {"a/b#1": "met"}, repr(char)
    assert resolution.reasons == ()
    assert resolution.ambiguous_line_numbers == ()


@pytest.mark.parametrize(
    "line",
    [
        "#1",
        "#1 and #2",
        "blocked by #1.",
        "#1, #2",
        "a/b#1",
        "#1 \u2014 the resolver",
        "#1 \u201cquoted\u201d",
        "#1 it\u2019s done \u2013 really",
        "#1\tand\t#2",
        "#1 \u2018x\u2019",
    ],
)
def test_allowlist_controls_still_resolve(line: str) -> None:
    resolution = check_dependencies(line, [], ab_answers(line), repository=AB)

    assert resolution.reasons == (), line
    assert resolution.ambiguous_line_numbers == ()
    assert {state for _, state, _ in resolution.trace} == {"met"}


def test_allowlist_crlf_and_lf_are_separators_not_line_characters() -> None:
    for section in ("#1\r\n#5", "#1\n#5", "#1\r#5"):
        resolution = check_dependencies(section, [], ab_answers(section), repository=AB)
        assert states(resolution) == {"a/b#1": "met", "a/b#5": "met"}, repr(section)


@pytest.mark.parametrize("line", ["none", "NONE", "None; preparation only.", "n/a"])
def test_allowlist_none_controls_still_pass(line: str) -> None:
    resolution = check_dependencies(line, [], {}, repository=AB)

    assert resolution.reasons == ()
    assert resolution.accepted_dependencies() == []


def test_allowlist_nfkc_stability_is_independent_of_the_allowlist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the allowlist is ever widened, a line NFKC would change is still refused."""
    from verdict import intake_dependencies as module

    monkeypatch.setattr(
        module, "ALLOWED_LINE_CHARACTERS", module.ALLOWED_LINE_CHARACTERS | {"\uff0d", "\uff03"}
    )
    refused("other\uff0da/b#1")
    refused("#1 \uff032")


@pytest.mark.parametrize(
    "line", ["none\uff0ecom #1", "none\uff61com #1", "#1 a\uff0eb", "#1 a\uff61b"]
)
def test_allowlist_fullwidth_full_stop_and_halfwidth_ideographic_full_stop_are_refused(
    line: str,
) -> None:
    # Redundant behind both the allowlist and NFKC (which maps U+FF0E and U+FF61 to a
    # dot); kept as an explicit regression test, not as a reason to weaken either.
    refused(line)


# --- repository syntax: character class, argument and blockers, fixed messages ----


@pytest.mark.parametrize(
    "name", ["a/b+c", "a/b c", "a/b$", "a/b#", "a/b/c", "a/b\n", "a/b\u00e9", "a/"]
)
def test_name_syntax_bad_repository_argument_is_value_error(name: str) -> None:
    with pytest.raises(ValueError):
        extract_dependencies("#1", [], repository=name)


@pytest.mark.parametrize(
    "name", ["a/b+c", "a/b c", "a/b$", "a/b#", "a/b/c", "a/b\n", "a/b\u00e9", "a/"]
)
def test_name_syntax_bad_blocked_by_repository_is_github_response_invalid(name: str) -> None:
    with pytest.raises(DependencyAnswerError) as caught:
        extract_dependencies(None, [blocker(1, name)], repository=AB)
    assert caught.value.reason == "github_response_invalid"


def test_error_messages_are_fixed_and_never_echo_caller_or_issue_text() -> None:
    sentinel = "sentinelxyz"
    with pytest.raises(ValueError) as caught:
        extract_dependencies("#1", [], repository=f"{sentinel}-/b")
    assert str(caught.value) == "repository must be a valid owner/name"
    assert sentinel not in repr(caught.value)

    plan = extract_dependencies("#1", [], repository=AB)
    bad_calls: list[Callable[[], object]] = [
        lambda: extract_dependencies(None, [blocker(1, f"{sentinel}-/b")], repository=AB),
        lambda: extract_dependencies(None, [{"number": sentinel}], repository=AB),
        lambda: extract_dependencies(None, [sentinel], repository=AB),
        lambda: resolve_dependencies(plan, {"d0": sentinel}),
        lambda: resolve_dependencies(plan, {sentinel: None}),
        lambda: resolve_dependencies(
            plan, {"d0": {**issue(1), "state": sentinel, "__typename": 3}}
        ),
        lambda: resolve_dependencies(plan, {"d0": {**issue(1), "stateReason": sentinel * 0 or 7}}),
    ]
    for call in bad_calls:
        with pytest.raises(DependencyAnswerError) as raised:
            call()
        assert sentinel not in str(raised.value)
        assert sentinel not in repr(raised.value)


def test_prose_only_non_ascii_digit_reference_is_refused_by_the_allowlist_not_read_as_prose() -> (
    None
):
    plan = extract_dependencies("#\u0669", [], repository=REPO)

    assert plan.identities == ()
    assert plan.ambiguous_line_numbers == (1,)
    assert plan.prose_line_numbers == ()


# --- round 8: left boundary, the mirror of the right-edge rule -----------------------


def left_edge_refused(line: str) -> None:
    """The line is refused whole, adds no identity, and a following ``#5`` still resolves."""
    section = f"{line}\n#5"
    resolution = check_dependencies(section, [], ab_answers(section), repository=AB)

    assert states(resolution) == {"a/b#5": "met"}, line
    assert resolution.ambiguous_line_numbers == (1,), line
    assert resolution.reasons == (UNVERIFIABLE,), line
    assert resolution.accepted_dependencies() is None
    plan = extract_dependencies(line, [], repository=AB)
    assert plan.identities == () and plan.queries == (), line


@pytest.mark.parametrize(
    "line",
    [
        "other\u2013a/b#1",
        "other\u2014a/b#1",
        "other\u2013#1",
        "other\u2014#1",
        "other\u2019s/b#2",
        "other+a/b#1",
        "other|a/b#1",
        "x#1",
        "#1 other\u2013a/b#2",
        "#1 other\u2014a/b#1",
        "a/b#1-#2",
        "foo_a/b#1",
        "foo.a/b#1",
        "foo=a/b#1",
        "**#1**",
        "**#1**.",
        "other\u201da/b#1",
        "other&a/b#1",
        "other*a/b#1",
        "other~a/b#1",
        "other<a/b#1",
        "other$a/b#1",
        "other!a/b#1",
        "other?a/b#1",
        "other\\a/b#1",
        "other>a/b#1",
        "##1",
    ],
)
def test_left_edge_reference_glued_to_the_character_before_it_refuses_the_whole_line(
    line: str,
) -> None:
    left_edge_refused(line)


def test_left_edge_a_valid_but_foreign_look_alike_owner_is_unverifiable_not_local() -> None:
    # ``ax/b#1`` is a well-formed foreign identity: it is unverifiable, never a/b#1 met.
    section = "ax/b#1\n#5"
    resolution = check_dependencies(section, [], ab_answers(section), repository=AB)

    assert states(resolution) == {"ax/b#1": "unverifiable", "a/b#5": "met"}
    assert resolution.reasons == (UNVERIFIABLE,)
    assert resolution.ambiguous_line_numbers == ()


@pytest.mark.parametrize("quote", ["'", "\u2018", "\u2019", "''"])
@pytest.mark.parametrize("prefix", ["other", "#1 other"])
@pytest.mark.parametrize("reference", ["#1", "a/b#1"])
def test_word_internal_apostrophe_cannot_introduce_a_reference(
    quote: str, prefix: str, reference: str
) -> None:
    left_edge_refused(f"{prefix}{quote}{reference}")


@pytest.mark.parametrize(
    "line,identities",
    [
        ("#1", ["a/b#1"]),
        ("#1 and #2", ["a/b#1", "a/b#2"]),
        ("(#1)", ["a/b#1"]),
        ("[#1]", ["a/b#1"]),
        ('"#1"', ["a/b#1"]),
        ("'#1'", ["a/b#1"]),
        ("'#1'#2", ["a/b#1", "a/b#2"]),
        ("don't skip 'a/b#1'", ["a/b#1"]),
        ("label:\u2018a/b#1\u2019", ["a/b#1"]),
        ("#1's prerequisite", ["a/b#1"]),
        ('x"#1"', ["a/b#1"]),
        ("(#1", ["a/b#1"]),
        ("\u201c#1\u201d", ["a/b#1"]),
        ("\u2018#1\u2019", ["a/b#1"]),
        ("blocked by #1.", ["a/b#1"]),
        ("#1, #2", ["a/b#1", "a/b#2"]),
        ("#1,#2", ["a/b#1", "a/b#2"]),
        ("#1;#2", ["a/b#1", "a/b#2"]),
        ("Depends on:#1", ["a/b#1"]),
        ("other,a/b#1", ["a/b#1"]),
        ("other;a/b#1", ["a/b#1"]),
        ("a/b#1", ["a/b#1"]),
        ("a/b.c#1", ["a/b.c#1"]),
        ("#1 \u2014 the resolver", ["a/b#1"]),
        ("#1\tand\t#2", ["a/b#1", "a/b#2"]),
        ("\t#1", ["a/b#1"]),
    ],
)
def test_left_edge_start_whitespace_and_opening_separators_are_accepted(
    line: str, identities: list[str]
) -> None:
    plan = extract_dependencies(line, [], repository=AB)

    assert [i.qualified for i in plan.identities] == identities, line
    assert plan.ambiguous_line_numbers == (), line


def test_left_edge_other_repo_control_is_a_foreign_unverifiable_identity() -> None:
    resolution = check_dependencies("Other/Repo#2", [], {}, repository=AB)

    assert states(resolution) == {"other/repo#2": "unverifiable"}
    assert resolution.ambiguous_line_numbers == ()


def test_left_edge_none_controls_and_crlf_still_pass() -> None:
    for line in ("none", "None; preparation only."):
        assert check_dependencies(line, [], {}, repository=AB).accepted_dependencies() == []
    section = "#1\r\n#5"
    resolution = check_dependencies(section, [], ab_answers(section), repository=AB)
    assert states(resolution) == {"a/b#1": "met", "a/b#5": "met"}


def test_left_edge_other_comma_reads_the_next_reference_as_standalone_only() -> None:
    plan = extract_dependencies("other,a/b#1", [], repository=AB)

    assert [i.qualified for i in plan.identities] == ["a/b#1"]


@pytest.mark.parametrize("closing", ['"', "'", "\u2019", "\u201d"])
def test_left_edge_closing_quotes_are_in_the_right_edge_set(closing: str) -> None:
    plan = extract_dependencies(f"(#1{closing})", [], repository=AB)

    assert [i.qualified for i in plan.identities] == ["a/b#1"]


def test_remainder_allows_explanatory_digits_but_refuses_url_and_hostname_syntax() -> None:
    from verdict.intake_dependencies import _remainder_is_unsafe

    assert not _remainder_is_unsafe("phase 2 and milestone 2026")
    assert _remainder_is_unsafe("https://example.com")
    assert _remainder_is_unsafe("example.com")


@pytest.mark.parametrize(
    "line", ["#1 <https:example>", "none <mailto:user>", "#1 127.0.0.1", "none.123"]
)
def test_link_like_remainder_refuses_whole_line(line: str) -> None:
    plan = extract_dependencies(line, [], repository=REPO)
    assert plan.ambiguous_line_numbers == (1,)
    assert not plan.identities


@pytest.mark.parametrize("prefix", ["", REPO])
@pytest.mark.parametrize("separator", [",", "'", "\u2019"])
def test_grouped_number_refuses_whole_line(prefix: str, separator: str) -> None:
    plan = extract_dependencies(f"#9, {prefix}#1{separator}234", [], repository=REPO)
    assert plan.identities == ()
    assert plan.queries == ()
    assert plan.ambiguous_line_numbers == (1,)
