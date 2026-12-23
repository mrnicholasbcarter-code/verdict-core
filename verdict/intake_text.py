"""Pure build-issue text intake (D6). No I/O; even accepted text is untrusted."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Protocol

from verdict.openspec_lifecycle import _is_placeholder_only


class IssueText(Protocol):
    """Read-only view of the staged reader's IssueText."""

    @property
    def title(self) -> str: ...

    @property
    def body(self) -> str: ...


@dataclass(frozen=True)
class StripCounts:
    """Counts of removed text classes; never contains source content."""

    invisible: int = 0
    html_comments: int = 0
    link_definitions: int = 0


@dataclass(frozen=True)
class Sections:
    """Sanitised sections eligible for downstream intake validation."""

    goal: str = field(repr=False)
    outcome: str | None = field(repr=False)
    acceptance_check: str = field(repr=False)


@dataclass(frozen=True)
class ParsedText:
    """Only depends_on goes to D7, even on section refusals (D8 aggregates reasons)."""

    reasons: tuple[str, ...]
    stripped: StripCounts | None = None
    title: str | None = field(default=None, repr=False)
    sections: Sections | None = None
    depends_on: str | None = field(default=None, repr=False)


class _AmbiguousError(Exception):
    """Abort the whole text tier, including any earlier counts."""


_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_ATX = re.compile(r"^ {0,3}#{1,6}(?:[ \t]|$)")
_HEADING = re.compile(r"^(#{1,2}) (.*)$")
_DEFINITION = re.compile(
    r"^ {0,3}\[(?:[^\[\]\\]|\\.)+\]:[ \t]*(?:<[^<>\s]*>|[^\s<>]+)(?:[ \t]+(?:\"[^\"]*\"|'[^']*'|\([^)]*\)))?[ \t]*$"
)
_TAG = re.compile(r"</?([A-Za-z][A-Za-z0-9-]*)(?=[\s/>])")
_UNSAFE = frozenset(
    {
        "script",
        "style",
        "iframe",
        "img",
        "svg",
        "object",
        "embed",
        "a",
        "div",
        "span",
        "details",
        "summary",
        "picture",
        "source",
        "link",
        "meta",
        "template",
        "noscript",
        "textarea",
        "input",
        "form",
        "button",
        "base",
    }
)
_KEPT = ("goal", "outcome", "acceptance check")


def _invisible(c: str) -> bool:
    return c not in "\n\t" and (
        unicodedata.category(c) in {"Cf", "Cc"}
        or 0x180B <= ord(c) <= 0x180D
        or ord(c) == 0x180F
        or 0xFE00 <= ord(c) <= 0xFE0F
        or 0xE0000 <= ord(c) <= 0xE007F
        or 0xE0100 <= ord(c) <= 0xE01EF
    )


def _heading_name(value: str) -> str:
    return " ".join(value.rstrip(" \t").rstrip("#").casefold().split())


def _inline(
    paragraph: str, offset: int, code: bytearray, *, before_heading: bool, comments: dict[int, int]
) -> None:
    """Match maximal backtick runs, indexing the next equal run in one reverse pass."""
    runs = list(re.finditer(r"`+", paragraph))
    next_run: dict[int, int] = {}
    closers: dict[int, int] = {}
    for i in reversed(range(len(runs))):
        size = len(runs[i][0])
        if size in next_run:
            closers[i] = next_run[size]
        next_run[size] = i
    i = 0
    while i < len(runs):
        start = runs[i].start()
        opener = comments.get(offset + start)
        if opener is not None and not code[opener]:
            i += 1
            continue
        slashes = len(paragraph[:start]) - len(paragraph[:start].rstrip("\\"))
        if slashes % 2:
            i += 1
            continue
        if i not in closers:
            # Only reject an unmatched opener when it could hide later markup.
            if before_heading or "<!--" in paragraph[start:]:
                raise _AmbiguousError
            break
        i = closers[i] + 1
        end = runs[i - 1].end()
        code[offset + start : offset + end] = b"\1" * (end - start)


def _classify(lines: list[str]) -> tuple[bytearray, set[int]]:
    """Return a literal mask and fence boundaries in LF-joined source coordinates."""
    code = bytearray(sum(len(line) + 1 for line in lines))
    fences: set[int] = set()
    fence = ""
    offset = 0
    for line in [*lines, ""]:
        marker = _FENCE.match(line)
        if marker and marker[1][0] == "`" and "`" in marker[2]:
            marker = None
        if fence or marker:
            code[offset : offset + len(line)] = b"\1" * len(line)
            if not fence and marker:
                fence = marker[1]
                fences.add(offset)
            elif marker and marker[1].startswith(fence) and not marker[2].strip(" \t"):
                fences.add(offset)
                fence = ""
        offset += len(line) + 1
    source = "\n".join(lines)
    # Inline spans are paired only inside one paragraph/list item container.
    # Ignore backticks inside closed comments while pairing inline spans.
    comments: dict[int, int] = {}
    candidate = None
    for token in re.finditer(r"<!--|--!>|-->|`+", source):
        start = token.start()
        if code[start]:
            continue
        if token[0] == "<!--":
            candidate = start
        elif token[0] in ("-->", "--!>"):
            candidate = None
        elif candidate is not None:
            comments[start] = candidate
    paragraph: list[str] = []
    paragraph_offset = 0
    offset = 0
    for line in [*lines, ""]:
        masked = bool(line) and offset < len(code) and code[offset]
        marker = _FENCE.match(line)
        heading = _ATX.match(line)
        list_item = re.match(r"^ {0,3}(?:[-+*]|[0-9]+[.)])[ \t]+", line)
        thematic = re.fullmatch(r" {0,3}([*_-])(?:[ \t]*\1){2,}[ \t]*", line)
        if paragraph and (
            masked or marker or heading or thematic or list_item or not line.strip(" \t")
        ):
            # Mask comments in place so source coordinates still include every heading and list item.
            block = "\n".join(paragraph)
            _inline(block, paragraph_offset, code, before_heading=bool(heading), comments=comments)
            paragraph.clear()
        if heading and not masked:
            _inline(line, offset, code, before_heading=False, comments=comments)
        if not masked and not marker and not heading and not thematic and line.strip(" \t"):
            if not paragraph:
                paragraph_offset = offset
            paragraph.append(line)
        offset += len(line) + 1
    if fence:
        raise _AmbiguousError
    return code, fences


_COMMENT_END = re.compile(r"--!?>")


def _clean(raw: str) -> tuple[str, bytearray, StripCounts]:
    source = raw.replace("\r\n", "\n").replace("\r", "\n")
    body = "".join(c for c in source if not _invisible(c))
    invisible = len(source) - len(body)
    comments = definitions = 0
    dependency_pattern = re.compile(r"(?m)^ {0,3}##[ \t]+(.*)$")
    origins = list(range(len(body)))
    required: set[int] = set()
    for _ in range(8):
        lines = body.split("\n")
        code, fences = _classify(lines)
        visible = {
            origins[match.start()]
            for match in dependency_pattern.finditer(body)
            if not code[match.start()] and _heading_name(match[1]) == "depends on"
        }
        if not required.issubset(visible):
            raise _AmbiguousError
        required.update(visible)
        pieces: list[slice] = []
        offset = kept = 0
        for line in lines:
            start = offset
            offset += len(line) + 1
            if start in fences and start < kept:
                raise _AmbiguousError
            if start >= kept and not code[start] and _DEFINITION.fullmatch(line):
                pieces.append(slice(kept, start))
                continuation = re.match(
                    r"\n {0,3}(?:\"[^\"\n]*\"|'[^'\n]*'|\([^\)\n]*\))[ \t]*(?=\n|$)",
                    body[start + len(line) :],
                )
                kept = start + len(line) + continuation.end() if continuation else offset
                definitions += 1
                continue
            for match in re.finditer("<!--", line):
                pos = start + match.start()
                if code[pos] and start not in fences:
                    close_match = _COMMENT_END.search(body, pos + 4)
                    if close_match is not None:
                        close = close_match.start()
                        if any(
                            _heading_name(m[1]) == "depends on"
                            for m in dependency_pattern.finditer(body, pos, close)
                        ):
                            raise _AmbiguousError
                if pos < kept or code[pos]:
                    continue
                close_match = _COMMENT_END.search(body, pos + 4)
                if close_match is None or re.match(r"^(?: {4}| {0,3}\t)", line):
                    raise _AmbiguousError
                end = close_match.start()
                end_len = len(close_match.group())
                if any(code[pos : end + end_len]):
                    raise _AmbiguousError
                pieces.append(slice(kept, pos))
                kept = end + end_len
                comments += 1
        if not pieces:
            return body, code, StripCounts(invisible, comments, definitions)
        pieces.append(slice(kept, None))
        body = "".join(body[part] for part in pieces)
        origins = [index for part in pieces for index in origins[part]]
    raise _AmbiguousError


def _sections(body: str, code: bytearray) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    name = ""
    content: list[str] = []
    offset = 0
    heading_counts: dict[str, int] = {}
    for line in [*body.split("\n"), "# end"]:
        heading = _HEADING.match(line) if offset >= len(code) or not code[offset] else None
        if heading:
            if heading[1] == "##":
                normalized = _heading_name(heading[2])
                heading_counts[normalized] = heading_counts.get(normalized, 0) + 1
            if name in (*_KEPT, "depends on"):
                sections.setdefault(name, []).append("\n".join(content).strip())
            name = ""
            if heading[1] == "##":
                name = _heading_name(heading[2])
            content.clear()
        else:
            content.append(line)
        offset += len(line) + 1
    if any(count > 1 for count in heading_counts.values()):
        sections["__duplicate_heading__"] = []
    return sections


def _unsafe(value: str) -> bool:
    for tag in _TAG.finditer(value):
        name = tag[1].lower()
        cursor = tag.end()
        quote = ""
        while cursor < len(value):
            char = value[cursor]
            if quote:
                if char == quote:
                    quote = ""
            elif char in "\\\"'":
                quote = char
            elif char == ">":
                break
            cursor += 1
        if cursor == len(value) or quote:
            return True
        token = value[tag.start() : cursor + 1]
        bare_placeholder = token in (f"<{name}>", f"</{name}>") and name in {"run", "story", "slug"}
        if name in _UNSAFE or (token[1:-1].strip().rstrip("/").strip() and not bare_placeholder):
            return True
    return False


def parse_issue_text(issue: IssueText) -> ParsedText:
    """Sanitise both fields atomically; return D8 reasons in table order."""
    try:
        body, code, counts = _clean(issue.body)
        title, _, extra = _clean(issue.title)
    except _AmbiguousError:
        return ParsedText(("markup_ambiguous",))
    stripped = StripCounts(
        counts.invisible + extra.invisible,
        counts.html_comments + extra.html_comments,
        counts.link_definitions + extra.link_definitions,
    )
    parts = _sections(body, code)
    kept = [part for name in _KEPT for part in parts.get(name, [])]
    reasons = []
    if any(_unsafe(part) for part in kept):
        reasons.append("unsafe_markup")
    heading_counts: dict[str, int] = {}
    body_lines = body.split("\n")
    heading_code, _ = _classify(body_lines)
    offset = 0
    for line in body_lines:
        match = re.match(r"^ {0,3}##[ \t]+([^\n]+)", line)
        if match and not heading_code[offset]:
            normalized = " ".join(match[1].rstrip(" \t").rstrip("#").casefold().split())
            heading_counts[normalized] = heading_counts.get(normalized, 0) + 1
        offset += len(line) + 1
    if any(count > 1 for count in heading_counts.values()):
        reasons.append("section_ambiguous")
    for name, reason in (("goal", "goal_missing"), ("acceptance check", "acceptance_missing")):
        if name not in parts or all(_is_placeholder_only(value) for value in parts[name]):
            reasons.append(reason)
    if any(len(part) > 16384 for part in kept):
        reasons.append("section_too_large")
    depends_on = "\n".join(parts["depends on"]) if "depends on" in parts else None
    if reasons:
        return ParsedText(tuple(reasons), stripped, depends_on=depends_on)
    sections = Sections(
        parts["goal"][0],
        parts["outcome"][0] if "outcome" in parts else None,
        parts["acceptance check"][0],
    )
    return ParsedText((), stripped, " ".join(title.split())[:200], sections, depends_on)
