r"""Dependency extraction and resolution for ``verdict build-issue`` (design D7).

A pure function over a parsed ``## Depends on`` section, the ``blockedBy`` nodes of
the metadata read and the ``data.repository`` object of the dependency read. It
calls nothing: the caller runs the read and hands the answer in.

A dependency is identified by ``(repository, number)``, never by the number alone.
The repository is compared case-insensitively. The only supported repository is
the one of the current checkout; a dependency in any other repository is
``dependency_unverifiable`` and is never queried, resolved against, merged with or
deduplicated into a local number.

Repository spelling. ``repository`` (the argument of every function here) MUST be
the ``nameWithOwner`` GitHub reported for the current checkout, never the string a
git remote spelled; the integration task (6.1) obtains it from the staged read. This
module never re-cases it and never infers canonical casing from a case-insensitive
match: the local identity is stored exactly as given. Another repository takes
GitHub's own spelling when any ``blockedBy`` node names it (that one spelling then
applies to every number of that repository), otherwise the lowercase form of the text
that named it. That lowercase form is a refusal-safe fallback, not proof of the
canonical spelling: such an identity is never queried and is always
``dependency_unverifiable``. Every comparison is case-insensitive.

Reference numbers are canonical positive decimals (no sign, no leading zero, ASCII
digits) of at most 2147483647, and a reference is never accepted as a prefix of a
longer token. Any other number written as a reference makes the line
``dependency_unverifiable``.

The one rule for a ``## Depends on`` line (fail closed, by allowlist). A line is
checkable only if every character on it is allowed, it is already in NFKC form, and,
after the recognised canonical tokens are removed, EVERYTHING left on it is
separators and ordinary ASCII words:

0. Allowlist. Every character of the line must be in ``ALLOWED_LINE_CHARACTERS``:
   ASCII printable (U+0020-U+007E), TAB, and exactly six typographic characters,
   U+2013 and U+2014 (en and em dash) and U+2018, U+2019, U+201C, U+201D (curly
   quotes). CR and LF are line separators, not line characters. Any other character
   anywhere on the line (a letter, mark, digit, symbol, space or separator, or a
   control, format, surrogate, private-use or unassigned code point) refuses the whole
   line as ambiguous. This is an allowlist because a character outside it cannot be
   classified as part of a reference, a separator or a hostname: a denylist loses to
   the next look-alike. It deliberately refuses non-ASCII prose, so a section written
   in another language, or with accents, must be rewritten with ASCII words (the
   references themselves are ASCII anyway). The sanitiser (design D6) already strips
   controls and format characters upstream, so seeing one means the caller broke that
   contract. Lines are split at CR, LF and CR LF only.
1. Normalization stability. A line that is not already in NFKC form is refused too,
   before anything is extracted, so no boundary or identity is ever decided on text
   that normalization would change. This is independent of the allowlist and stays
   even if the allowlist is ever widened.
2. Canonical tokens. GitHub name syntax is checked by shape only (never looked up): an
   owner is 1-39 letters, digits or hyphens with no leading or trailing hyphen; a name
   is 1-100 letters, digits, ``.``, ``_`` or ``-`` and is not ``.`` or ``..``. A token
   shaped ``owner/name#N`` whose owner or name is impossible refuses the whole line; a
   valid but foreign repository is only that identity's ``dependency_unverifiable``.
   ``#N`` and ``owner/name#N`` with N a canonical positive ASCII
   decimal 1..2147483647. The character before the token (for ``owner/name#N``, before
   the owner) must be the start of the line, a space or tab, or one of ``( [ " ' , ; :``
   and U+2018, U+201C; any other character before it (a letter, a digit, ``-``, ``_``,
   ``.``, ``+``, ``|``, ``*``, a dash, a closing quote ...) means the reference is
   glued to something unclassifiable and refuses the whole line. Single quotes
   (straight or U+2018) can also be apostrophes, so they cannot establish a boundary
   on their own: before them there must already be a boundary or the end of another
   reference. Thus ``don't skip 'a/b#1'`` is fine but ``other'a/b#1`` is ambiguous.
   Delimiters are punctuation, not markup, and need not balance.
   On the right, the token must be followed by whitespace, the end of the line or one
   of ``. , ; : ) ! ? ] * > " '`` and U+2019, U+201D. So ``other,a/b#1`` reads
   ``a/b#1`` as a standalone reference, ``other+a/b#1`` is refused, and Markdown bold
   (``**#1**``) is refused too. A leading ``none``,
   ``nothing`` or ``n/a`` (any case) is a canonical token too: it declares no
   dependency. Like a reference it is replaced by a stand-in letter in the remainder,
   so ``none.com`` is a hostname-like token and is refused.
   A line is atomic: every reference on it is validated first, and if any number is
   invalid or any part of the line is refused, no identity from that line is added.
   Identities from other lines are kept.
3. The remainder. Prose words are permitted, including words such as ``GitHub``,
   ``http`` and ``www``. Refuse the whole line as ``dependency_unverifiable`` if the
   remainder contains ``#``; angle brackets; ``/``, ``\\``, ``%``, ``@``, ``](``; or a
   hostname-like dot or dotted numeric address (a single decimal point is allowed). These signal an
   adjacent or malformed reference, URL/path, markup or host; a line containing one
   is atomic and no reference on it counts as met. Obvious URLs such as
   ``https://host/path`` and hostnames such as ``example.com`` are refused without
   rejecting ordinary explanatory language.
4. A line with no canonical token and no ``none`` keyword is prose and refused.

The line grammar follows D7: a reference-bearing line may include explanatory prose,
including ordinary digits, as long as the reference tokens are unambiguous. Unsupported
references, URLs, paths and hostname-like remainders remain ambiguous and refuse the
whole line. A line with no dependency reference must begin with ``none``, ``nothing``
or ``n/a`` (case-insensitive) to be checkable.

Limits. Natural-language intent is not understood: ASCII number words such as "two"
or "second" are ordinary words and may express a dependency the checker cannot see, and
reference-style Markdown links whose definition is outside the section are not detected.
(Fullwidth words, CJK numerals and dingbat digits are not ordinary words: they are
outside the character allowlist and refuse the line before parsing.) The safety claim is
"every canonical reference on an accepted line is checked", not "every dependency the
author meant". Labels such as ``S02`` and ``ADR-054`` are allowed. Grouped numeric
references refuse the whole line, and non-ASCII characters outside the six
typographic marks (arrows, check marks, no-break spaces, emoji) refuse it too; authors
must write Depends-on sections as canonical references plus plain words. Also:
(a) a contextual mention on a Depends-on line counts as a dependency even if the prose
says "not a prerequisite" (real issues #1511-#1516 show this), so the author must put
context outside the Depends-on section; (b) keywords never cancel explicit references
(``none #1`` counts #1); (c) keyword boundaries are loose (``none-approval``) and may
accept an empty list.

Result contents. The plan, the resolution and ``trace`` carry structured identities,
``(repository, number)``, by design. They are not issue prose, but the result is NOT a
text-free diagnostic: a caller must not log the raw trace as free text. Everything else
is reported by line number or count.

Nothing here keeps issue text. Prose, ambiguous and invalid lines are reported by
line number (and a count for invalid references); no token from the issue reaches a
result, a trace or an exception message, except as part of a structured identity.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum

MAX_DEPENDENCY_IDENTITIES = 25
MAX_ISSUE_NUMBER = 2**31 - 1

REASON_OPEN = "dependency_open"
REASON_NOT_COMPLETED = "dependency_not_completed"
REASON_UNVERIFIABLE = "dependency_unverifiable"
REASON_RESPONSE_INVALID = "github_response_invalid"

# Fixed order of the reason table (design D8).
_REASON_ORDER = (REASON_OPEN, REASON_NOT_COMPLETED, REASON_UNVERIFIABLE)

FOUND_SECTION = "section"
FOUND_BLOCKED_BY = "blocked_by"

# GitHub name syntax, by shape only (no lookup): an owner is 1-39 characters of
# letters, digits and hyphens with no leading or trailing hyphen; a name is 1-100 of
# letters, digits, ``.``, ``_`` and ``-``, and is not ``.`` or ``..``.
_OWNER = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?")
_NAME = re.compile(r"[A-Za-z0-9._-]{1,100}")


def _valid_repository(value: str) -> bool:
    owner, slash, name = value.partition("/")
    return (
        bool(slash)
        and _OWNER.fullmatch(owner) is not None
        and _NAME.fullmatch(name) is not None
        and name not in {".", ".."}
    )


# Try a qualified reference only at the start of a maximal owner run. Otherwise a
# missing slash or failed right edge retries every suffix of the same word. Keep the
# entire run (even if overlong) for _valid_repository. This is a scan constraint,
# not a token boundary: bare #N is always tried and _valid_left_edges checks both forms.
_OWNER_CHAR = r"[A-Za-z0-9-]"
_REFERENCE = re.compile(
    rf"(?P<repo>(?<!{_OWNER_CHAR}){_OWNER_CHAR}+/[A-Za-z0-9._-]+)?"
    r"#(?P<num>[0-9]+)"
    r"(?=[\s.,;:)!?\]*>\"'\u2019\u201d]|$)"
)
# Unambiguous separators and openers. Single quotes must themselves start at a boundary.
_LEFT_EDGE = frozenset(' \t([",;:\u201c')
_SINGLE_QUOTES = frozenset("'\u2018")
_LINE_BREAK = re.compile(r"\r\n|\r|\n")
# Allowlist of line characters. A character outside it cannot be classified as part of
# a reference, a separator or a hostname, so a line holding one is refused whole. It is
# an allowlist, not a denylist, because every denylist so far lost to one more
# look-alike (combining marks, fraction and division slashes, fullwidth forms, IDNA
# separators). The six typographic characters are the en and em dash and the curly
# single and double quotes, which ordinary prose uses. CR and LF are line separators,
# not line characters, so they are not in the set.
ALLOWED_LINE_CHARACTERS: frozenset[str] = frozenset(
    {chr(code) for code in range(0x20, 0x7F)}
    | {"\t", "\u2013", "\u2014", "\u2018", "\u2019", "\u201c", "\u201d"}
)
# DNS hostnames have alphabetic labels; do not mistake numeric version/date prose for
# a hostname. Other IDNA label separators never reach here: the allowlist refuses them.
_HOSTNAME_DOT = re.compile(r"[A-Za-z0-9]\.[A-Za-z]|[A-Za-z]\.\d|\d\.\d+\.\d")
# ``/`` also covers ``://`` and every URL path, so ``://`` needs no clause of its own.
_REMAINDER_CHARS = frozenset("#/\\%@<>")
# Stands in for a recognised token while the remainder is judged, so that a dot
# glued to it (``#1.com``) still reads as a hostname-like token.
_TOKEN_STAND_IN = "x"
_NO_DEPENDENCY_LINE = re.compile(r"(?:none|nothing|n/a)(?![A-Za-z0-9_/])", re.IGNORECASE)


class DependencyAnswerError(ValueError):
    """A GitHub answer has a missing field or an unexpected type."""

    reason = REASON_RESPONSE_INVALID


class DependencyState(str, Enum):
    MET = "met"
    OPEN = "open"
    NOT_COMPLETED = "not_completed"
    UNVERIFIABLE = "unverifiable"


_STATE_REASON = {
    DependencyState.OPEN: REASON_OPEN,
    DependencyState.NOT_COMPLETED: REASON_NOT_COMPLETED,
    DependencyState.UNVERIFIABLE: REASON_UNVERIFIABLE,
}


@dataclass(frozen=True)
class DependencyIdentity:
    """One dependency: a repository (as spelled, see ``found`` for how) and a number."""

    repository: str
    number: int
    found: tuple[str, ...]

    @property
    def qualified(self) -> str:
        return f"{self.repository}#{self.number}"

    @property
    def key(self) -> tuple[str, int]:
        return (self.repository.lower(), self.number)


@dataclass(frozen=True)
class DependencyPlan:
    """What was found, and which identities the dependency read must ask for."""

    identities: tuple[DependencyIdentity, ...]
    # (alias, identity) for the local identities only, aliases ``d0``, ``d1``, ...
    queries: tuple[tuple[str, DependencyIdentity], ...]
    over_limit: bool
    prose_line_numbers: tuple[int, ...]
    ambiguous_line_numbers: tuple[int, ...]
    invalid_reference_lines: tuple[int, ...]
    invalid_reference_count: int
    repository: str


@dataclass(frozen=True)
class Dependency:
    identity: DependencyIdentity
    state: DependencyState


@dataclass(frozen=True)
class DependencyResolution:
    dependencies: tuple[Dependency, ...]
    reasons: tuple[str, ...]
    over_limit: bool
    prose_line_numbers: tuple[int, ...]
    ambiguous_line_numbers: tuple[int, ...]
    invalid_reference_lines: tuple[int, ...]
    invalid_reference_count: int

    @property
    def reason(self) -> str | None:
        return self.reasons[0] if self.reasons else None

    @property
    def trace(self) -> tuple[tuple[str, str, tuple[str, ...]], ...]:
        """Each identity, qualified, with its state and discovery sources."""
        return tuple(
            (d.identity.qualified, d.state.value, d.identity.found) for d in self.dependencies
        )

    def accepted_dependencies(self) -> list[dict[str, object]] | None:
        """The ``dependencies`` of an accepted record, or ``None`` if any reason holds.

        A refused decision has no ``dependencies`` field, so a refusal never
        persists the qualified identities; they live on ``trace`` only.
        """
        if self.reasons:
            return None
        return [
            {
                "identity": d.identity.qualified,
                "state": d.state.value,
                "found": list(d.identity.found),
            }
            for d in self.dependencies
        ]

    def decision_payload_fields(self) -> dict[str, list[dict[str, object]]]:
        """Fields owned by this result for a decision JSON payload.

        Refused results omit ``dependencies`` entirely; accepted results include the
        verified identities. Decision-log metadata is added by the integration layer.
        """
        dependencies = self.accepted_dependencies()
        if dependencies is None:
            return {}
        return {"dependencies": dependencies}


def _valid_number(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= MAX_ISSUE_NUMBER


def _parse_reference_number(text: str) -> int | None:
    if text.startswith("0") or len(text) > 10:
        return None
    number = int(text)
    return number if _valid_number(number) else None


class _Collector:
    def __init__(self, repository: str) -> None:
        self._local = repository.lower()
        self._repository = repository
        self._order: list[tuple[str, int]] = []
        # One spelling per repository, shared by all of its numbers.
        self._spelling: dict[str, str] = {}
        self._found: dict[tuple[str, int], list[str]] = {}

    def add(self, repository: str, number: int, source: str, *, authoritative: bool) -> None:
        name = repository.lower()
        local = name == self._local
        if name not in self._spelling:
            self._spelling[name] = self._repository if local else name
        if authoritative and not local:
            # GitHub's own spelling of another repository wins over the text form.
            self._spelling[name] = repository
        key = (name, number)
        if key not in self._found:
            self._order.append(key)
            self._found[key] = []
        if source not in self._found[key]:
            self._found[key].append(source)

    def identities(self) -> tuple[DependencyIdentity, ...]:
        return tuple(
            DependencyIdentity(self._spelling[k[0]], k[1], tuple(self._found[k]))
            for k in self._order
        )


def _blocker_identity(node: object) -> tuple[str, int]:
    if not isinstance(node, Mapping):
        raise DependencyAnswerError("blockedBy node is not an object")
    number = node.get("number")
    if not _valid_number(number):
        raise DependencyAnswerError("blockedBy node has no usable number")
    repository = node.get("repository")
    name = repository.get("nameWithOwner") if isinstance(repository, Mapping) else None
    if not isinstance(name, str) or not _valid_repository(name):
        raise DependencyAnswerError("blockedBy node has no usable repository")
    assert isinstance(number, int)
    return name, number


def _valid_left_edges(text: str, references: Sequence[re.Match[str]]) -> bool:
    """Look through single quotes to the separator, not into a preceding reference."""
    previous_end = 0
    for match in references:
        start = match.start()
        while start > previous_end and text[start - 1] in _SINGLE_QUOTES:
            start -= 1
        if start > previous_end and text[start - 1] not in _LEFT_EDGE:
            return False
        previous_end = match.end()
    return True


def _remainder_is_unsafe(remainder: str) -> bool:
    """Rule 3: anything left on a line that is not a separator or an ordinary word.

    The line is ASCII plus six typographic characters and NFKC-stable by now.
    """
    if _REMAINDER_CHARS & set(remainder) or "](" in remainder:
        return True
    return _HOSTNAME_DOT.search(remainder) is not None


def _remainder(text: str, references: Sequence[re.Match[str]], keyword_end: int) -> str:
    """``text`` with each canonical token and the leading keyword replaced by a stand-in."""
    pieces: list[str] = []
    position = 0
    if keyword_end and not any(m.start() < keyword_end for m in references):
        pieces.append(_TOKEN_STAND_IN)
        position = keyword_end
    for match in references:
        pieces.append(text[position : match.start()])
        pieces.append(_TOKEN_STAND_IN)
        position = match.end()
    pieces.append(text[position:])
    return "".join(pieces)


def extract_dependencies(
    section: str | None, blocked_by: Sequence[object], *, repository: str
) -> DependencyPlan:
    """Gather every dependency identity, once each, and the aliases to ask for.

    ``section`` is the text of the ``## Depends on`` section (``None`` if the issue
    has none). ``blocked_by`` holds the ``blockedBy`` nodes of the metadata read.
    ``repository`` is ``owner/name`` of the current checkout. Raises
    ``DependencyAnswerError`` for a ``blockedBy`` node with no repository or no
    number.
    """
    if not _valid_repository(repository):
        raise ValueError("repository must be a valid owner/name")
    collector = _Collector(repository)
    prose: list[int] = []
    ambiguous: list[int] = []
    invalid_lines: list[int] = []
    invalid_count = 0

    for line_number, raw in enumerate(_LINE_BREAK.split(section or ""), start=1):
        # Allowlist first, then NFKC stability, both before any boundary or identity is
        # decided (design D6: the sanitiser should have removed what this refuses).
        if not set(raw) <= ALLOWED_LINE_CHARACTERS or unicodedata.normalize("NFKC", raw) != raw:
            ambiguous.append(line_number)
            continue
        text = raw.strip()
        if not text:
            continue
        matches = list(_REFERENCE.finditer(text))
        if not _valid_left_edges(text, matches) or any(
            text[match.end() : match.end() + 1] in {".", ",", "'", "\u2019"}
            and text[match.end() + 1 : match.end() + 2].isascii()
            and text[match.end() + 1 : match.end() + 2].isdigit()
            for match in matches
        ):
            ambiguous.append(line_number)
            continue
        keyword = _NO_DEPENDENCY_LINE.match(text)
        if not matches and keyword is None:
            prose.append(line_number)
            continue
        if _remainder_is_unsafe(_remainder(text, matches, keyword.end() if keyword else 0)):
            ambiguous.append(line_number)
            continue
        # Line-atomic: validate every reference first, add identities only if all hold.
        parsed = [(m, _parse_reference_number(m.group("num"))) for m in matches]
        line_invalid = sum(
            1
            for m, number in parsed
            if number is None or (m.group("repo") and not _valid_repository(m.group("repo")))
        )
        if line_invalid:
            invalid_lines.append(line_number)
            invalid_count += line_invalid
            continue
        for match, number in parsed:
            assert number is not None
            collector.add(
                match.group("repo") or repository, number, FOUND_SECTION, authoritative=False
            )

    for node in blocked_by:
        name, number = _blocker_identity(node)
        collector.add(name, number, FOUND_BLOCKED_BY, authoritative=True)

    identities = collector.identities()
    over_limit = len(identities) > MAX_DEPENDENCY_IDENTITIES
    local = repository.lower()
    queries: tuple[tuple[str, DependencyIdentity], ...] = ()
    if not over_limit:
        asked = [i for i in identities if i.repository.lower() == local]
        queries = tuple((f"d{n}", ident) for n, ident in enumerate(asked))
    return DependencyPlan(
        identities=identities,
        queries=queries,
        over_limit=over_limit,
        prose_line_numbers=tuple(prose),
        ambiguous_line_numbers=tuple(ambiguous),
        invalid_reference_lines=tuple(invalid_lines),
        invalid_reference_count=invalid_count,
        repository=repository,
    )


@dataclass(frozen=True)
class DependencyFact:
    """One validated answer, carrying the full identity it answers for."""

    repository: str
    number: int
    kind: str
    state: str
    state_reason: str | None
    merged: bool | None


def _read_answer(value: object) -> DependencyFact:
    if isinstance(value, DependencyFact):
        return value
    if not isinstance(value, Mapping):
        raise DependencyAnswerError("dependency answer is not an object")
    typename = value.get("__typename")
    number = value.get("number")
    state = value.get("state")
    repository = value.get("repository")
    name = repository.get("nameWithOwner") if isinstance(repository, Mapping) else None
    if not isinstance(typename, str) or not isinstance(state, str):
        raise DependencyAnswerError("dependency answer lacks its type or state")
    if not _valid_number(number) or not isinstance(name, str) or not _valid_repository(name):
        raise DependencyAnswerError(
            "dependency answer lacks its number or has an invalid repository"
        )
    assert isinstance(number, int)
    state_reason: str | None = None
    merged: bool | None = None
    if typename == "Issue":
        if "stateReason" not in value:
            raise DependencyAnswerError("issue answer lacks stateReason")
        raw_reason = value["stateReason"]
        if raw_reason is not None and not isinstance(raw_reason, str):
            raise DependencyAnswerError("stateReason is not a string")
        state_reason = raw_reason
    elif typename == "PullRequest":
        raw_merged = value.get("merged")
        if not isinstance(raw_merged, bool):
            raise DependencyAnswerError("pull request answer lacks merged")
        merged = raw_merged
    return DependencyFact(name, number, typename, state, state_reason, merged)


def classify_dependency_state(
    typename: str, state: str, state_reason: str | None, merged: bool | None
) -> DependencyState:
    if typename == "Issue":
        if state == "OPEN":
            return DependencyState.OPEN
        if state == "CLOSED" and state_reason == "COMPLETED":
            return DependencyState.MET
        if state == "CLOSED" and state_reason == "NOT_PLANNED":
            return DependencyState.NOT_COMPLETED
    elif typename == "PullRequest":
        if state == "MERGED" and merged is True:
            return DependencyState.MET
        if state == "OPEN" and merged is False:
            return DependencyState.OPEN
        if state == "CLOSED" and merged is False:
            return DependencyState.NOT_COMPLETED
    return DependencyState.UNVERIFIABLE


def resolve_dependencies(
    plan: DependencyPlan, answers: Mapping[str, object]
) -> DependencyResolution:
    """Classify each identity from the dependency read's ``data.repository`` object.

    ``answers`` maps the aliases of ``plan.queries`` to their raw answer, validated fact, or ``None``
    for an alias GitHub reported as ``NOT_FOUND`` (D2, rule 4). An alias that was
    not asked, an asked alias that is absent, or an answer of the wrong shape raises
    ``DependencyAnswerError``. An answer is used only if its number and
    repository equal the identity asked for.
    """
    asked = dict(plan.queries)
    for alias in answers:
        if alias not in asked:
            raise DependencyAnswerError("dependency answer names an alias that was not asked")
    resolved: dict[tuple[str, int], DependencyState] = {}
    for alias, identity in plan.queries:
        if alias not in answers:
            raise DependencyAnswerError("dependency answer lacks an asked alias")
        value = answers[alias]
        if value is None:
            resolved[identity.key] = DependencyState.UNVERIFIABLE
            continue
        answer = _read_answer(value)
        if answer.number != identity.number or answer.repository.lower() != identity.key[0]:
            resolved[identity.key] = DependencyState.UNVERIFIABLE
        else:
            resolved[identity.key] = classify_dependency_state(
                answer.kind, answer.state, answer.state_reason, answer.merged
            )

    dependencies = tuple(
        Dependency(i, resolved.get(i.key, DependencyState.UNVERIFIABLE)) for i in plan.identities
    )
    found = {_STATE_REASON[d.state] for d in dependencies if d.state in _STATE_REASON}
    if (
        plan.prose_line_numbers
        or plan.ambiguous_line_numbers
        or plan.invalid_reference_lines
        or plan.over_limit
    ):
        found.add(REASON_UNVERIFIABLE)
    return DependencyResolution(
        dependencies=dependencies,
        reasons=tuple(r for r in _REASON_ORDER if r in found),
        over_limit=plan.over_limit,
        prose_line_numbers=plan.prose_line_numbers,
        ambiguous_line_numbers=plan.ambiguous_line_numbers,
        invalid_reference_lines=plan.invalid_reference_lines,
        invalid_reference_count=plan.invalid_reference_count,
    )


def check_dependencies(
    section: str | None,
    blocked_by: Sequence[object],
    answers: Mapping[str, object],
    *,
    repository: str,
) -> DependencyResolution:
    """Extract, then resolve: the whole of D7 as one pure function."""
    return resolve_dependencies(
        extract_dependencies(section, blocked_by, repository=repository), answers
    )
