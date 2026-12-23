"""Offline fixtures for build-issue intake D6 (tasks 4.1-4.4)."""

from __future__ import annotations

from dataclasses import dataclass
from itertools import product

import pytest

from verdict import intake_text as text


@dataclass(frozen=True)
class Issue:
    title: str
    body: str


STORY = "## Goal\nShip\n## Acceptance check\nWorks"
BLOCKER = "\n## Depends on\n#9"


def parse(body: str, title: str = "Story") -> text.ParsedText:
    return text.parse_issue_text(Issue(title, body))


def test_invisibles_before_markup_and_newlines_before_controls() -> None:
    invisible = "\u200d\u202e\ufeff\x00\x7f\x85\ufe0f\U000e0100\U000e0000\U000e007f"
    # Additional classes forbidden at the dependency handoff: Cs, Co, Cn, Zl, Zp.
    forbidden = "\ud800\ue000\u0378\u2028\u2029"
    result = parse(
        f"## Go{invisible}al\r\nShip\t<!\u200b--secret-->now\r[ref]: hidden\r"
        f"## Acceptance check\nWorks\n## Depends on\n#{forbidden}9"
    )
    assert not result.reasons
    assert result.stripped == text.StripCounts(invisible=11, html_comments=1, link_definitions=1)
    assert result.sections == text.Sections("Ship\tnow", None, "Works")
    assert result.depends_on == "#\ud800\ue000\u0378\u2028\u20299"
    assert "secret" not in repr(result)


def test_removal_reclassifies_new_comment_to_fixed_point() -> None:
    result = parse(STORY + "<!<!--first-->--second-->!" + BLOCKER)
    assert result.sections == text.Sections("Ship", None, "Works!")
    assert result.stripped == text.StripCounts(html_comments=2)
    assert result.depends_on == "#9"


@pytest.mark.parametrize(
    "literal",
    [
        "`<!--`",
        "``a ` <!-- ` b``",
        "`\u200b`<!--``",
        "`multiline\n<!--\n[ref]: literal\nend`",
        "```md\n<!--\n## Goal\n[ref]: literal\n```",
        "   ~~~~ info\n<!--\n~~~\n## Depends on\n   ~~~~~\t",
        "``\u200b`\n<!--\n```",
    ],
)
def test_literal_opener_does_not_hide_open_dependency(literal: str) -> None:
    result = parse(STORY + "\n" + literal + BLOCKER)
    assert not result.reasons
    assert result.depends_on == "#9"
    assert result.stripped == text.StripCounts(invisible=literal.count("\u200b"))
    assert result.sections == text.Sections(
        "Ship", None, "Works\n" + literal.replace("\u200b", "").rstrip()
    )


@pytest.mark.parametrize(
    "ambiguous",
    [
        "<!--unclosed",
        "`<!--paired comment-->``",
        "`<!--\n\n`",
        "`<!--\n## Notes\n`",
        "```\n<!-- -->",
        "~~~~\n<!--\n~~~",
        "```\n<!--\n```not a close",
        "    <!--hidden-->",
        " \tstuff <!--hidden-->",
        "<!--\n```\n```\n-->",
        "<!--\n   ~~~\n-->",
        "<!<!--first-->--unclosed",
        "<!" * 9 + "<!--hidden-->" + "---->" * 9,
    ],
)
def test_ambiguous_is_atomic_even_after_other_removals(ambiguous: str) -> None:
    result = parse("\u200b<!--gone-->\n## Goal\n<script>\n" + ambiguous + BLOCKER)
    assert result.reasons == ("markup_ambiguous",)
    assert result.stripped is None
    assert result.sections is None
    assert result.title is None
    assert result.depends_on is None


def test_generated_sanitisation_preserves_visible_dependency_or_refuses() -> None:
    # 144 combinations, with literal code, comments and joins at different boundaries.
    for hidden, literal, newline, prefix in product(
        ("\u200b", "\ufe0f", "\x1b", "\U000e0061"),
        ("`<!--`", "~~~\n<!--\n~~~", "<!--private-->", "`<!--", "<!--", ""),
        ("\r", "\r\n", "\n"),
        ("", "[ref]: private\n"),
    ):
        body = STORY + "\n" + prefix + literal + BLOCKER
        body = body.replace("<!", "<!" + hidden).replace("\n", newline)
        result = parse(body)
        if literal in ("`<!--", "<!--"):
            assert result.reasons == ("markup_ambiguous",)
        else:
            assert not result.reasons
            assert result.depends_on == "#9"
            kept = literal if literal.startswith(("`", "~")) else ""
            assert result.sections == text.Sections("Ship", None, ("Works\n" + kept).strip())


def test_only_record_sections_survive_and_headings_use_the_same_code_boundaries() -> None:
    result = parse(
        "preamble\n## Why\ndiscard\n##   gOAL  ###  \nShip\n### Detail\nmore\n# Next\ndrop\n"
        "## Outcome\nDone\n##  Acceptance   CHECK ##\nWorks\n## Notes\nignored" + BLOCKER
    )
    assert not result.reasons
    assert result.sections == text.Sections("Ship\n### Detail\nmore", "Done", "Works")
    assert result.depends_on == "#9"
    assert parse(STORY).depends_on is None


@pytest.mark.parametrize(
    ("body", "reasons"),
    [
        ("", ("goal_missing", "acceptance_missing")),
        ("<!--\n## Goal\nShip\n-->\n## Acceptance check\nWorks", ("goal_missing",)),
        (STORY + "\n## goal\nOther", ("section_ambiguous",)),
        (STORY + "\n## Acceptance CHECK\nOther", ("section_ambiguous",)),
        (STORY + "\n## Outcome\na\n## Outcome\nb", ("section_ambiguous",)),
        (STORY + BLOCKER + BLOCKER, ("section_ambiguous",)),
        (STORY.replace("Ship", "- tbd\n1. pending!"), ("goal_missing",)),
        (STORY.replace("Works", "<!--hidden-->"), ("acceptance_missing",)),
    ],
)
def test_section_refusal_releases_no_record_text(body: str, reasons: tuple[str, ...]) -> None:
    result = parse(body)
    assert result.reasons == reasons
    assert result.title is None
    assert result.sections is None
    assert result.stripped is not None


@pytest.mark.parametrize("placeholder", ("TBD", "todo", "n/a", "None", "-", "...", "pending"))
def test_placeholder_acceptance_is_missing(placeholder: str) -> None:
    result = parse(STORY.replace("Works", placeholder) + BLOCKER)
    assert result.reasons == ("acceptance_missing",)
    assert result.depends_on == "#9"  # D8 still aggregates dependency reasons.


@pytest.mark.parametrize("name", ("Goal", "Outcome", "Acceptance check"))
def test_bound_is_in_characters_after_stripping(name: str) -> None:
    body = "## Goal\na\n## Outcome\na\n## Acceptance check\na".replace(
        f"## {name}\na", f"## {name}\n" + "é" * 16384 + "<!--hidden-->"
    )
    assert not parse(body).reasons
    assert parse(body.replace("é<!--", "éx<!--")).reasons == ("section_too_large",)


@pytest.mark.parametrize(
    "markup",
    [
        "<script>",
        "</ScRiPt>",
        "<img src=x>",
        "<run a>",
        "<slug\nattr='v'>",
        "<SVG/>",
        "<form>",
        "<span>",
        "<input disabled>",
        "<x-data title='>'>",
        "<scr\u200bipt>",
    ],
)
def test_unsafe_markup_only_in_kept_sections(markup: str) -> None:
    assert parse(STORY + "\n## Outcome\n" + markup).reasons == ("unsafe_markup",)
    assert not parse(STORY + "\n## Notes\n" + markup).reasons


def test_all_text_reasons_are_ordered_and_counts_survive() -> None:
    result = parse("## Goal\nTBD\n## Outcome\n<script>" + "x" * 16384 + "\n## Outcome\nb" + BLOCKER)
    assert result.reasons == (
        "unsafe_markup",
        "section_ambiguous",
        "goal_missing",
        "acceptance_missing",
        "section_too_large",
    )
    assert result.stripped == text.StripCounts()
    assert result.depends_on == "#9"


def test_title_is_sanitised_single_line_bounded_and_not_part_of_goal() -> None:
    result = parse(STORY, "Hello\r\n<!--hidden-->\u200bworld\t" + "x" * 201)
    assert result.title == "Hello world " + "x" * 188
    assert result.sections == text.Sections("Ship", None, "Works")
    assert result.stripped == text.StripCounts(invisible=1, html_comments=1)


@pytest.mark.parametrize(
    "suffix",
    [
        "~~<!--x-->~\n## Depends on\n#9\n~~~",
        "text <!-- ` --> then `<!--`\n## Depends on\n#9 -->",
        "- `one\n- <!--secret--> `",
    ],
)
def test_comment_stripping_never_reclassifies_visible_dependency(suffix: str) -> None:
    result = parse(STORY + "\n" + suffix)
    if suffix.startswith("- `one"):
        assert "secret" not in repr(result)
        assert result.stripped is not None and result.stripped.html_comments == 1
    else:
        assert "dependency_open" in result.reasons or result.reasons == ("markup_ambiguous",)
    assert result.depends_on is None or result.depends_on == "#9"
    assert "secret" not in repr(result)


def test_visible_reference_prose_is_not_a_link_definition() -> None:
    result = parse(STORY + "\n## Depends on\n[owner]: #9 still open")
    assert "[owner]: #9 still open" in (result.depends_on or "")
    assert result.stripped is not None and result.stripped.link_definitions == 0


@pytest.mark.parametrize("title", ['"hidden title"', "'hidden title'", "(hidden title)"])
def test_unindented_reference_definition_title_is_removed_with_its_definition(title: str) -> None:
    result = parse(STORY + f"\n[ref]: target\n{title}")

    assert not result.reasons
    assert result.sections is not None
    assert result.sections.acceptance_check == "Works"
    assert result.stripped == text.StripCounts(link_definitions=1)


@pytest.mark.parametrize("title", ['"title"', "'title'", "(title)"])
def test_four_space_reference_title_is_not_consumed_as_a_continuation(title: str) -> None:
    result = parse(STORY + f"\n[ref]: target\n    {title}")

    assert not result.reasons
    assert result.sections is not None
    assert result.sections.acceptance_check == f"Works\n    {title}"
    assert result.stripped == text.StripCounts(link_definitions=1)


@pytest.mark.parametrize(
    "definition",
    [
        "[ref]: target <!--unclosed",
        '[ref]: target\n   "continuation title"',
        "[ref]: target\n   'continuation title'",
        "[ref]: target\n   (continuation title)",
        "[owner]: #9 still open",
        '[ref]: target\n    "title"',
        "[ref]: target\n    (title)",
        "[ref]: target\n    'title'",
    ],
)
def test_link_definition_is_parsed_as_a_whole_or_refused(definition: str) -> None:
    result = parse(STORY + "\n## Depends on\n" + definition)
    if "unclosed" in definition:
        assert result.reasons == ("markup_ambiguous",)
    elif "continuation title" in definition:
        assert result.depends_on in (None, "")
    else:
        assert "continuation title" not in repr(result)


@pytest.mark.parametrize("tag", ['<img alt="1 < 2" src=x>', '<run title="<">', '<script foo="<">'])
def test_quoted_less_than_cannot_bypass_tag_validation(tag: str) -> None:
    result = parse(STORY.replace("Ship", tag))
    assert "unsafe_markup" in result.reasons


@pytest.mark.parametrize("char", ["\u180b", "\u180c", "\u180d", "\u180f"])
def test_mongolian_variation_selectors_are_removed(char: str) -> None:
    result = parse(STORY + f"\n## Depends on\n#1{char}2")
    assert result.depends_on == "#12"
    assert result.stripped is not None and result.stripped.invisible == 1


def test_non_d6_unicode_separators_are_not_removed() -> None:
    result = parse(STORY + "\n## Depends on\n#1\u20282")
    assert result.depends_on == "#1\u20282"
    assert result.stripped is not None and result.stripped.invisible == 0


def test_tab_after_hashes_does_not_start_goal_section() -> None:
    assert parse(STORY.replace("## Goal", "##\tGoal")).reasons == ("goal_missing",)


def test_duplicate_notes_report_section_ambiguity() -> None:
    result = parse(STORY + "\n## Notes\none\n## Notes\ntwo")
    assert "section_ambiguous" in result.reasons


def test_shell_syntax_and_bare_placeholders_are_inert(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[object] = []
    monkeypatch.setattr("subprocess.Popen", lambda *args, **kwargs: calls.append(args))
    monkeypatch.setattr("os.system", calls.append)
    payload = "$(touch /tmp/x); `command` <run> <slug> <story>"
    result = parse(STORY.replace("Ship", payload), payload)
    assert result.title == payload
    assert result.sections == text.Sections(payload, None, "Works")
    assert payload not in repr(result)
    assert not calls


@pytest.mark.parametrize(
    "suffix",
    ["~~<!--x-->~\n## Depends on\n#9\n~~~", "text <!-- ` --> then `<!--`\n## Depends on\n#9 -->"],
)
def test_stripping_never_hides_visible_dependency_in_manufactured_or_misclassified_code(
    suffix: str,
) -> None:
    result = parse(STORY + "\n" + suffix)
    assert result.reasons == ("markup_ambiguous",)
    assert result.depends_on is None


def test_inline_code_spans_do_not_cross_markdown_list_item_boundaries() -> None:
    result = parse(STORY + "\n- `one\n- <!--secret--> `")
    assert "secret" not in repr(result)
    assert result.stripped == text.StripCounts(html_comments=1)


def test_link_definition_requires_a_complete_commonmark_definition() -> None:
    result = parse(STORY + "\n## Depends on\n[owner]: #9 still open")
    assert not result.reasons
    assert result.depends_on == "[owner]: #9 still open"
    assert result.stripped == text.StripCounts()


def test_link_definition_unclosed_comment_refuses_atomically() -> None:
    result = parse(STORY + "\n[ref]: target <!--unclosed")
    assert result.reasons == ("markup_ambiguous",)
    assert result.stripped is None
    assert result.depends_on is None


def test_literal_comment_before_newline_build_is_preserved() -> None:
    result = parse(STORY.replace("Ship", "### Show `<!-- literal -->`\nBuild"))

    assert not result.reasons
    assert result.sections is not None
    assert result.sections.goal == "### Show `<!-- literal -->`\nBuild"


def test_inline_hidden_comment_is_refused_as_ambiguous() -> None:
    result = parse(STORY.replace("Ship", "Use `oops <!-- hidden -->\n"))

    assert result.reasons == ("markup_ambiguous",)
    assert result.sections is None


def test_build_list_marker_does_not_preserve_hidden_comment() -> None:
    result = parse(STORY.replace("Ship", "Build `x\n***\ntext <!-- hidden --> `\n"))

    assert not result.reasons
    assert result.sections is not None
    assert "hidden" not in result.sections.goal
    assert result.stripped == text.StripCounts(html_comments=1)


def test_show_opener_preserves_inline_literal_and_strips_outside_comment() -> None:
    result = parse(STORY.replace("Ship", "Show `<!--` then <!-- hidden -->"))

    assert not result.reasons
    assert result.sections is not None
    assert result.sections.goal == "Show `<!--` then"
    assert result.stripped == text.StripCounts(html_comments=1)


def test_stripping_cannot_manufacture_a_fence_that_hides_dependency() -> None:
    result = parse(STORY + "\n~~<!--x-->~\n## Depends on\n#9\n~~~")
    assert result.reasons == ("markup_ambiguous",)
    assert result.stripped is None
    assert result.depends_on is None


def test_backticks_in_comments_do_not_hide_visible_dependency() -> None:
    suffix = "text <!-- ` --> then `<!--`\n## Depends on\n#9 -->"
    result = parse(STORY + "\n" + suffix)
    assert result.reasons == ("markup_ambiguous",)
    assert result.stripped is None
    assert result.depends_on is None


def test_inline_code_does_not_span_separate_list_items() -> None:
    result = parse(STORY + "\n- `one\n- <!--secret--> `")
    assert not result.reasons
    assert result.stripped == text.StripCounts(html_comments=1)
    assert "secret" not in repr(result)


def test_definition_like_visible_dependency_is_not_stripped() -> None:
    result = parse(STORY + "\n## Depends on\n[owner]: #9 still open")
    assert not result.reasons
    assert result.depends_on == "[owner]: #9 still open"
    assert result.stripped == text.StripCounts()


def test_unclosed_comment_is_checked_before_link_definition_removal() -> None:
    result = parse(STORY + "\n[ref]: target <!--unclosed")
    assert result.reasons == ("markup_ambiguous",)
    assert result.stripped is None


def test_link_definition_continuation_title_is_removed() -> None:
    result = parse(STORY.replace("Ship", 'Ship\n[ref]: /url\n  "hidden title"'))
    assert not result.reasons
    assert result.sections == text.Sections("Ship", None, "Works")
    assert "hidden title" not in repr(result)
    assert result.stripped == text.StripCounts(link_definitions=1)


@pytest.mark.parametrize(
    "markup", ['<img alt="1 < 2" src=x>', '<run title="<">', '<script foo="<">']
)
def test_unsafe_markup_cannot_hide_less_than_inside_attributes(markup: str) -> None:
    assert parse(STORY.replace("Ship", markup)).reasons == ("unsafe_markup",)


@pytest.mark.parametrize("selector", ["\u180b", "\u180c", "\u180d", "\u180f"])
def test_mongolian_variation_selectors_are_removed_before_dependency_parse(selector: str) -> None:
    result = parse(STORY + f"\n## Depends on\n#{selector}9")
    assert not result.reasons
    assert result.depends_on == "#9"
    assert result.stripped == text.StripCounts(invisible=1)


def test_characters_outside_d6_invisible_set_are_not_silently_removed() -> None:
    dependency = "#1\u20282"
    result = parse(STORY + "\n## Depends on\n" + dependency)
    assert not result.reasons
    assert result.depends_on == dependency
    assert result.stripped == text.StripCounts()


def test_duplicate_discarded_headings_are_ambiguous() -> None:
    result = parse(STORY + "\n## Notes\nfirst\n## Notes\nsecond")
    assert result.reasons == ("section_ambiguous",)


@pytest.mark.parametrize("opener", ["```", "~~~"])
def test_unclosed_fence_is_markup_ambiguous(opener: str) -> None:
    result = parse(STORY + "\n" + opener + "\n## Depends on\n#9")

    assert result.reasons == ("markup_ambiguous",)
    assert result.depends_on is None


def test_unmatched_backtick_that_could_hide_markup_is_ambiguous() -> None:
    result = parse(STORY + "\nvisible ` inline opener\n## Depends on\n#9")

    assert result.reasons == ("markup_ambiguous",)
    assert result.depends_on is None


def test_literal_opener_does_not_mask_code_in_next_section() -> None:
    result = parse("## Goal\nShow `<!--`\n\n## Acceptance check\nKeep `<!-- literal -->`")
    assert not result.reasons
    assert result.stripped == text.StripCounts()


def test_real_comment_after_literal_opener_masks_its_own_backticks() -> None:
    result = parse("## Goal\nShow `<!--`\n\n## Acceptance check\nKeep <!-- `hidden` --> this")
    assert not result.reasons
    assert result.stripped == text.StripCounts(html_comments=1)


def test_stripping_cannot_hide_normalized_dependency_heading() -> None:
    result = parse(STORY + "\n~<!-- -->~~\n## Depends  on\n#9\n~<!-- -->~~")
    assert result.reasons == ("markup_ambiguous",)


def test_new_dependency_heading_cannot_replace_hidden_original() -> None:
    result = parse(
        STORY + "\n~<!-- -->~~\n## Depends on\n#9\n~<!-- -->~~\n## Dep<!-- -->ends on\n#10"
    )
    assert result.reasons == ("markup_ambiguous",)


def test_html_comment_end_tag_accepts_bang_form() -> None:
    result = parse(STORY.replace("Ship", "A<!--hidden--!>B"))
    assert not result.reasons
    assert result.sections is not None
    assert result.sections.goal == "AB"
