"""Staged read-only GitHub reads for ``verdict build-issue`` (the ``build-issue-intake`` change).

Four reads at most, each made only after the one before it passed:

1. standing: who the ``gh`` login is, whether it may write, and who wrote the issue;
2. metadata: the standing facts again, plus labels, label events, blockers and the
   edit history's editors (never its text);
3. text: the title and body together with a fresh copy of every fact the earlier
   reads decided on, compared with both earlier reads before the text is handed on;
4. dependencies: one positional alias per dependency identity.

Every query is a constant in this module. The owner, the name and the numbers go in as
separate ``gh`` arguments, no issue text is ever an argument, and no shell is used. All
commands go through the injectable ``CommandRunner`` of ``verdict.orchestration.deliver_publish``.
The only GraphQL operation is a ``query``.

The repository is a parameter: the shared origin resolver owns remotes, this module
parses none. Statuses and reason codes are the stable strings of design D8.

Validation, wherever a fact is read (the requested number, the target issue, its blockers and
every dependency answer):

* an issue or pull request number is a JSON integer in 1..2147483647, checked before it is
  compared or put into a query, and an empty ``nameWithOwner`` is invalid;
* ``stateReason`` is a selected key, present even when null. ``OPEN`` allows ``null`` and
  ``REOPENED`` (an issue that was closed and reopened keeps ``REOPENED``) and nothing else;
  ``CLOSED`` allows ``null``, ``COMPLETED``, ``NOT_PLANNED`` and ``DUPLICATE``;
* ``createdAt`` and ``updatedAt`` are canonical UTC ``YYYY-MM-DDTHH:MM:SSZ``, so the text
  order of two of them is their time order. The actor who last applied the story label is the
  one of the event with the maximum ``createdAt`` among the story label's events; two such
  events at that instant are ``github_response_invalid`` (refused rather than guessed);
* a connection is judged on its totals first: a ``totalCount`` that is not a non-negative
  integer, or is smaller than the nodes returned, is invalid; a page that is not the whole
  answer is ``github_response_incomplete``, and that wins over malformed nodes because an
  incomplete page cannot be judged.

A malformed answer is always ``github_response_invalid`` and never ``dependency_unverifiable``:
that reason is for a well-formed answer that does not resolve the identity that was asked about.

``IntakeReads`` keeps the identities the parser wrote (``parsed_identities``) next to the retained
metadata, and derives the dependencies it must cover from those two: the union of the parsed
identities and the metadata's blockers, in the driver's order, with the cap of 25. On construction
and on ``dataclasses.replace`` it checks that every derived identity has exactly one fact or one
reasoned unresolved record, with no extras and no duplicates, and it copies every sequence it is
given into a tuple, so a list the caller keeps cannot change it afterwards. The result can therefore
no longer contradict its own retained metadata or parsed identities. A value object cannot attest
that every one of its inputs was rewritten together and consistently; and code that subclasses it,
overrides ``__post_init__`` or writes to ``vars()`` is not a trust boundary this module defends.
"""

from __future__ import annotations

import functools
import json
import re
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import InitVar, dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Generic, TypeVar

from verdict.intake_dependencies import DependencyFact, DependencyState, classify_dependency_state
from verdict.openspec_vendor.validate_openspec_change import validate_change as _validate_change
from verdict.orchestration.deliver_publish import CommandResult, CommandRunner, run_command
from verdict.security import redact_text

STATUS_OK = "ok"
STATUS_REFUSED = "refused"
STATUS_FAILED = "failed"

MAX_DEPENDENCIES = 25
INT32_MAX = 2147483647
WRITE_PERMISSIONS = frozenset({"ADMIN", "MAINTAIN", "WRITE"})
STORY_TAG = "type/story"
OPERATOR_ONLY_TAG = "operator-only"
EPIC_TAG = "epic"
OVERSIZED_TAGS = ("size:XL",)
# The kinds a drift can name, in the order a decision lists them.
CHANGED_KINDS = ("operator", "permission", "author", "state", "body_edit", "labels", "blockers")

_TIER3_ORDER = (
    "unsafe_markup",
    "markup_ambiguous",
    "section_ambiguous",
    "goal_missing",
    "acceptance_missing",
    "section_too_large",
    "dependency_open",
    "dependency_not_completed",
    "dependency_unverifiable",
)
_DEPENDENCY_REASON = {
    DependencyState.OPEN: "dependency_open",
    DependencyState.NOT_COMPLETED: "dependency_not_completed",
    DependencyState.UNVERIFIABLE: "dependency_unverifiable",
}


_MISSING_EXECUTABLE_RC = 127
_TIMEOUT_RC = 124
_TIMED_OUT_RE = re.compile(r"^command timed out after (\S+)s$")
_REPOSITORY_RE = re.compile(r"^([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)$")
_MAX_DETAIL = 300
_TIME_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", re.ASCII)
_NOT_LOGGED_IN_RE = re.compile(r"gh auth login|not logged in|authentication required", re.I)

_ACTOR = "__typename login ... on User { databaseId }"
_PAGE = "totalCount pageInfo { hasNextPage }"
_VIEWER = "viewer { login databaseId }"

STANDING_QUERY = (
    "query($owner: String!, $name: String!, $n: Int!) { "
    + _VIEWER
    + " repository(owner: $owner, name: $name) { viewerPermission"
    + " issueOrPullRequest(number: $n) { __typename"
    + " ... on Issue { state author { "
    + _ACTOR
    + " } } } } }"
)

# Every fact the metadata and the text read decide on. No title, no body, no comment and
# no revision text: a revision is selected by its editor and deletion mark only.
_ISSUE_FACTS = (
    "state stateReason updatedAt author { "
    + _ACTOR
    + " } labels(first: 100) { "
    + _PAGE
    + " nodes { name } } blockedBy(first: 50) { "
    + _PAGE
    + " nodes { number repository { nameWithOwner } } } userContentEdits(first: 100) { "
    + _PAGE
    + " nodes { deletedAt editor { "
    + _ACTOR
    + " } } } timelineItems(first: 100, itemTypes: [LABELED_EVENT, UNLABELED_EVENT]) { "
    + _PAGE
    + " nodes { __typename ... on LabeledEvent { createdAt label { name } actor { "
    + _ACTOR
    + " } } ... on UnlabeledEvent { createdAt label { name } actor { "
    + _ACTOR
    + " } } } }"
)


def _issue_query(extra_fields: str) -> str:
    return (
        "query($owner: String!, $name: String!, $n: Int!) { "
        + _VIEWER
        + " repository(owner: $owner, name: $name) { viewerPermission"
        + " issueOrPullRequest(number: $n) { __typename ... on Issue { "
        + extra_fields
        + _ISSUE_FACTS
        + " } } } }"
    )


METADATA_QUERY = _issue_query("")
TEXT_QUERY = _issue_query("title body ")

_DEPENDENCY_SELECTION = (
    "__typename ... on Issue { number repository { nameWithOwner } state stateReason }"
    " ... on PullRequest { number repository { nameWithOwner } prState: state merged }"
)

T = TypeVar("T")


class Stage(Enum):
    STANDING = "standing"
    METADATA = "metadata"
    TEXT = "text"
    DEPENDENCY = "dependency"


# --------------------------------------------------------------------------- outcomes


@dataclass(frozen=True)
class Outcome:
    """The result of one stage: ``ok``, ``refused`` (reasons) or ``failed`` (code)."""

    status: str
    reasons: tuple[str, ...] = ()
    code: str | None = None
    changed: tuple[str, ...] = ()
    detail: str = ""

    @property
    def reason(self) -> str | None:
        return self.reasons[0] if self.reasons else None

    @property
    def exit_code(self) -> int:
        """0 for ``ok``, 3 for ``refused``, 4 for ``failed`` (design D8)."""
        return {STATUS_OK: 0, STATUS_REFUSED: 3}.get(self.status, 4)


def _ok() -> Outcome:
    return Outcome(STATUS_OK)


def _refused(reasons: Sequence[str]) -> Outcome:
    return Outcome(STATUS_REFUSED, reasons=tuple(reasons))


def _failed(code: str, detail: str = "", changed: Sequence[str] = ()) -> Outcome:
    return Outcome(STATUS_FAILED, code=code, changed=tuple(changed), detail=detail[:_MAX_DETAIL])


def evaluate_tier_three(
    text_reasons: Sequence[str], dependency_outcome: Outcome, facts: Sequence[DependencyFact]
) -> Outcome:
    """Purely combine readable-text and dependency evidence in D8 order.

    A failed dependency read makes no decision about either tier's issue rules. Otherwise all
    refusal reasons are unioned and returned in the fixed tier-three order.
    """
    if dependency_outcome.status == STATUS_FAILED:
        return dependency_outcome
    reasons = set(text_reasons) | set(dependency_outcome.reasons)
    for fact in facts:
        state = classify_dependency_state(fact.kind, fact.state, fact.state_reason, fact.merged)
        if state in _DEPENDENCY_REASON:
            reasons.add(_DEPENDENCY_REASON[state])
    ordered = tuple(code for code in _TIER3_ORDER if code in reasons)
    if ordered:
        return _refused(ordered)
    if reasons:
        return _refused(tuple(sorted(reasons)))
    return _ok()


# Results are produced only by this module's readers and ``run_staged_reads``: each guarded class
# takes this private token as a required, keyword-only, init-only field. ``dataclasses.replace``
# and ``copy.replace`` cannot supply an ``InitVar`` that has no default, so they refuse, and a
# direct call without the token is a ``TypeError``. This is not a trust boundary against code that
# reaches for private names; that is a stated non-goal.
_DRIVER_TOKEN = object()


def _require_token(token: object, cls: str) -> None:
    if token is not _DRIVER_TOKEN:
        raise TypeError(f"{cls} is produced only by run_staged_reads and its stage readers")


@dataclass(frozen=True)
class StageResult(Generic[T]):
    outcome: Outcome
    value: T | None = None
    _token: InitVar[object] = field(kw_only=True)

    def __post_init__(self, _token: object) -> None:
        _require_token(_token, "StageResult")
        if self.outcome.status == STATUS_OK and self.value is None:
            raise ValueError("an ok stage result carries its value")


def _stage(outcome: Outcome, value: T | None = None) -> StageResult[T]:
    return StageResult(outcome, value, _token=_DRIVER_TOKEN)


class _BadAnswerError(Exception):
    """A body that cannot be used: ``code`` is the failure code it maps to."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


def _invalid(detail: str) -> _BadAnswerError:
    return _BadAnswerError("github_response_invalid", detail)


# --------------------------------------------------------------------------- snapshots


@dataclass(frozen=True)
class Viewer:
    login: str
    database_id: int


@dataclass(frozen=True)
class Actor:
    kind: str
    login: str
    database_id: int | None


@dataclass(frozen=True)
class StandingSnapshot:
    viewer: Viewer
    permission: str
    issue_type: str
    state: str | None
    # ``None`` is a deleted ("ghost") author. A pull request carries neither state nor author.
    author: Actor | None


@dataclass(frozen=True)
class Revision:
    editor: Actor | None
    deleted: bool


@dataclass(frozen=True)
class TagEvent:
    kind: str
    tag: str
    actor: Actor | None
    created_at: str


@dataclass(frozen=True)
class Blocker:
    repository: str
    number: int


@dataclass(frozen=True)
class MetadataSnapshot:
    standing: StandingSnapshot
    state_reason: str | None
    updated_at: str
    tags: tuple[str, ...]
    events: tuple[TagEvent, ...]
    blockers: tuple[Blocker, ...]
    revisions: tuple[Revision, ...]
    revision_count: int

    def __post_init__(self) -> None:
        for name in ("tags", "events", "blockers", "revisions"):
            object.__setattr__(self, name, _as_tuple(getattr(self, name), name))


@dataclass(frozen=True)
class IssueText:
    """The title and body, with the snapshot they were read under."""

    title: str
    body: str
    snapshot: MetadataSnapshot

    def __repr__(self) -> str:
        return "IssueText(<untrusted text withheld>)"


UNRESOLVED_REASONS = frozenset({"other_repository", "not_found", "identity_mismatch", "too_many"})


@dataclass(frozen=True)
class UnresolvedDependency:
    """An identity that was expected and could not be answered, with why."""

    repository: str
    number: int
    reason: str


def _identity_key(repository: str, number: int) -> tuple[str, int]:
    return (repository.lower(), number)


def _valid_identity(repository: object, number: object, what: str) -> tuple[str, int]:
    """One ``(repository, number)`` with the scalar guard: a non-empty ``str`` and a non-bool
    ``int`` in 1..2147483647. It is the one place identities are judged, whether they come from
    the parser, a blocker, a fact or an unresolved record."""
    return (_repository_name(repository, f"{what}.repository"), _number(number, f"{what}.number"))


def _as_tuple(value: object, what: str) -> tuple[Any, ...]:
    """A copy of a list or tuple as a tuple; anything else (a str, a set, an iterator) is refused."""
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{what} must be a list or a tuple")
    return tuple(value)


@dataclass(frozen=True)
class DependencyAnswer:
    """The facts and the unresolved identities of one dependency read, in the order asked.

    Produced only by ``read_dependencies`` (it takes the driver token). Every identity in it has
    passed the scalar guard, so ``7.0``, ``True`` and ``7+0j`` are never a fact for #7.
    """

    facts: tuple[DependencyFact, ...]
    unresolved: tuple[UnresolvedDependency, ...]
    _token: InitVar[object] = field(kw_only=True)

    def __post_init__(self, _token: object) -> None:
        _require_token(_token, "DependencyAnswer")
        facts = _as_tuple(self.facts, "facts")
        unresolved = _as_tuple(self.unresolved, "unresolved")
        if not all(isinstance(f, DependencyFact) for f in facts):
            raise ValueError("facts must be DependencyFact values")
        if not all(isinstance(u, UnresolvedDependency) for u in unresolved):
            raise ValueError("unresolved must be UnresolvedDependency values")
        if any(u.reason not in UNRESOLVED_REASONS for u in unresolved):
            raise ValueError("an unresolved dependency has no valid reason")
        try:
            for fact in facts:
                _valid_identity(fact.repository, fact.number, "fact")
            for record in unresolved:
                _valid_identity(record.repository, record.number, "unresolved")
        except _BadAnswerError as bad:
            raise ValueError(bad.detail) from None
        object.__setattr__(self, "facts", facts)
        object.__setattr__(self, "unresolved", unresolved)

    @property
    def unresolved_identities(self) -> tuple[tuple[str, int], ...]:
        return tuple((u.repository, u.number) for u in self.unresolved)

    def fact_for(self, repository: str, number: int) -> DependencyFact | None:
        """The fact for an identity (repository compared without case), never by position."""
        wanted = _identity_key(repository, number)
        for fact in self.facts:
            if _identity_key(fact.repository, fact.number) == wanted:
                return fact
        return None


# --------------------------------------------------------------------------- classification


@dataclass(frozen=True)
class Classified:
    """What a ``gh`` answer means, before any field of it is read."""

    kind: str  # "data" | "refused" | "failed"
    body: dict[str, Any] | None = None
    reasons: tuple[str, ...] = ()
    code: str | None = None
    detail: str = ""
    unresolved_aliases: tuple[str, ...] = ()


def _is_present(errors: object) -> bool:
    return errors is not None and errors != []


def _standing_not_found(body: dict[str, Any], errors: object) -> bool:
    """Rule 3: exactly one error, the number's own NOT_FOUND, and the rest of the body whole."""
    if not isinstance(errors, list) or len(errors) != 1:
        return False
    error = errors[0]
    if not isinstance(error, dict) or error.get("type") != "NOT_FOUND":
        return False
    if error.get("path") != ["repository", "issueOrPullRequest"]:
        return False
    data = body.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("viewer"), dict):
        return False
    repo = data.get("repository")
    if not isinstance(repo, dict) or not isinstance(repo.get("viewerPermission"), str):
        return False
    return "issueOrPullRequest" in repo and repo["issueOrPullRequest"] is None


def _dependency_not_found(
    body: dict[str, Any], errors: object, aliases: Sequence[str]
) -> tuple[str, ...] | None:
    """Rule 4: every error is a NOT_FOUND at ``["repository", alias]`` of a distinct, null alias."""
    data = body.get("data")
    repo = data.get("repository") if isinstance(data, dict) else None
    if not isinstance(repo, dict) or not isinstance(errors, list) or not errors:
        return None
    named: list[str] = []
    for error in errors:
        if not isinstance(error, dict) or error.get("type") != "NOT_FOUND":
            return None
        path = error.get("path")
        if not (isinstance(path, list) and len(path) == 2 and path[0] == "repository"):
            return None
        alias = path[1]
        if not isinstance(alias, str) or alias not in aliases:
            return None
        named.append(alias)
    if len(set(named)) != len(named):
        return None
    if any(alias not in repo or repo[alias] is not None for alias in named):
        return None
    return tuple(named)


def _error_types(errors: object) -> str:
    if not isinstance(errors, list):
        return "errors is not a list"
    types = [str(e.get("type")) if isinstance(e, dict) else "?" for e in errors]
    return "graphql errors: " + ", ".join(types[:5])


def classify_answer(
    stage: Stage, result: CommandResult, *, aliases: Sequence[str] = ()
) -> Classified:
    """Classify a ``gh api graphql`` answer by design D2, "Classifying a ``gh`` answer".

    The detail never quotes ``stdout`` (it can hold issue text); only error types and
    redacted ``stderr`` appear in it.
    """
    nonzero = result.returncode != 0
    if result.returncode == _MISSING_EXECUTABLE_RC:
        return Classified("failed", code="gh_missing", detail="gh is not available")
    if result.returncode == _TIMEOUT_RC and _TIMED_OUT_RE.search(result.stderr):
        return Classified("failed", code="github_unreachable", detail=result.stderr.strip())
    stderr = redact_text(result.stderr.strip())[:_MAX_DETAIL]
    if nonzero and _NOT_LOGGED_IN_RE.search(result.stderr):
        return Classified("failed", code="gh_unauthenticated", detail=stderr)
    try:
        parsed: object = json.loads(result.stdout)
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict):
        if nonzero:
            return Classified("failed", code="github_unreachable", detail=stderr or "not JSON")
        return Classified("failed", code="github_response_invalid", detail="stdout is not JSON")
    body: dict[str, Any] = parsed
    errors = body.get("errors")
    if _is_present(errors):
        if stage is Stage.STANDING and _standing_not_found(body, errors):
            return Classified("refused", reasons=("issue_not_found",))
        if stage is Stage.DEPENDENCY:
            unresolved = _dependency_not_found(body, errors, aliases)
            if unresolved is not None:
                return Classified("data", body=body, unresolved_aliases=unresolved)
        code = "github_unreachable" if nonzero else "github_response_invalid"
        return Classified("failed", code=code, detail=_error_types(errors))
    if nonzero:
        return Classified("failed", code="github_unreachable", detail=stderr or "gh failed")
    return Classified("data", body=body)


# --------------------------------------------------------------------------- parsing helpers


def _obj(value: object, what: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _invalid(f"{what} is not an object")
    return value


def _field(obj: Mapping[str, Any], key: str, what: str) -> Any:
    if key not in obj:
        raise _invalid(f"{what}.{key} is missing")
    return obj[key]


def _text(value: object, what: str) -> str:
    if not isinstance(value, str):
        raise _invalid(f"{what} is not a string")
    return value


def _int(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _invalid(f"{what} is not an integer")
    return value


def _optional_text(value: object, what: str) -> str | None:
    return None if value is None else _text(value, what)


def _actor(value: object, what: str) -> Actor | None:
    """An actor, or ``None`` for a deleted account."""
    if value is None:
        return None
    obj = _obj(value, what)
    kind = _text(_field(obj, "__typename", what), f"{what}.__typename")
    login = _text(_field(obj, "login", what), f"{what}.login")
    database_id = _int(obj.get("databaseId"), f"{what}.databaseId") if kind == "User" else None
    return Actor(kind, login, database_id)


def _viewer(data: Mapping[str, Any]) -> Viewer:
    obj = _obj(_field(data, "viewer", "data"), "data.viewer")
    return Viewer(
        _text(_field(obj, "login", "viewer"), "viewer.login"),
        _int(_field(obj, "databaseId", "viewer"), "viewer.databaseId"),
    )


def _number(value: object, what: str) -> int:
    """An issue or pull request number: a JSON integer in 1..2147483647."""
    number = _int(value, what)
    if not 1 <= number <= INT32_MAX:
        raise _invalid(f"{what} is outside 1..{INT32_MAX}")
    return number


def _repository_name(value: object, what: str) -> str:
    name = _text(value, what)
    if not name:
        raise _invalid(f"{what} is empty")
    return name


def _timestamp(value: object, what: str) -> str:
    """Canonical UTC ``YYYY-MM-DDTHH:MM:SSZ``, so the text order is the time order."""
    text = _text(value, what)
    parts = re.split(r"[-T:Z]", text)
    if not _TIME_RE.fullmatch(text):
        raise _invalid(f"{what} is not canonical UTC")
    try:
        year, month, day, hour, minute, second = (int(part) for part in parts[:6])
        datetime(year, month, day, hour, minute, second)
    except ValueError:
        raise _invalid(f"{what} is not a real instant") from None
    return text


_STATE_REASONS: dict[str, frozenset[str | None]] = {
    "OPEN": frozenset({None, "REOPENED"}),
    "CLOSED": frozenset({None, "COMPLETED", "NOT_PLANNED", "DUPLICATE"}),
}


def _state(value: object, what: str) -> str:
    state = _text(value, what)
    if state not in _STATE_REASONS:
        raise _invalid(f"{what} is not an issue state")
    return state


def _state_reason(node: Mapping[str, Any], state: str, what: str) -> str | None:
    """The selected ``stateReason`` key (present even when null), valid for the state."""
    reason = _optional_text(_field(node, "stateReason", what), f"{what}.stateReason")
    if reason not in _STATE_REASONS[state]:
        raise _invalid(f"{what}.stateReason does not belong to the state")
    return reason


@dataclass(frozen=True)
class _Connection:
    nodes: list[Any]
    incomplete: bool


def _connection(value: object, what: str) -> _Connection:
    """The totals and paging of a connection, judged before any node is looked at."""
    conn = _obj(value, what)
    nodes = _field(conn, "nodes", what)
    if not isinstance(nodes, list):
        raise _invalid(f"{what}.nodes is not a list")
    page = _obj(_field(conn, "pageInfo", what), f"{what}.pageInfo")
    has_next = _field(page, "hasNextPage", f"{what}.pageInfo")
    if not isinstance(has_next, bool):
        raise _invalid(f"{what}.pageInfo.hasNextPage is not a boolean")
    total = _int(_field(conn, "totalCount", what), f"{what}.totalCount")
    if total < 0 or total < len(nodes):
        raise _invalid(f"{what}.totalCount is incoherent")
    return _Connection(nodes, has_next or total > len(nodes))


def _whole_connections(
    node: Mapping[str, Any], names: Sequence[str]
) -> dict[str, list[dict[str, Any]]]:
    """Every connection judged on totals first, then converted: incomplete beats malformed."""
    judged = {name: _connection(_field(node, name, "issue"), name) for name in names}
    for name, conn in judged.items():
        if conn.incomplete:
            raise _BadAnswerError("github_response_incomplete", f"{name} has more than one page")
    return {name: [_obj(n, f"{name}.nodes[]") for n in conn.nodes] for name, conn in judged.items()}


def _data_and_repository(body: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    data = _obj(body.get("data"), "data")
    repo = _obj(data.get("repository"), "data.repository")
    return data, repo


def _standing_from(data: Mapping[str, Any], repo: Mapping[str, Any]) -> StandingSnapshot:
    viewer = _viewer(data)
    permission = _text(_field(repo, "viewerPermission", "repository"), "viewerPermission")
    issue = _field(repo, "issueOrPullRequest", "repository")
    if issue is None:
        raise _invalid("issueOrPullRequest is null without a NOT_FOUND error")
    node = _obj(issue, "issueOrPullRequest")
    kind = _text(_field(node, "__typename", "issueOrPullRequest"), "__typename")
    if kind == "PullRequest":
        return StandingSnapshot(viewer, permission, kind, None, None)
    if kind != "Issue":
        raise _invalid(f"unexpected issue type {kind}")
    state = _state(_field(node, "state", "issue"), "issue.state")
    author = _actor(_field(node, "author", "issue"), "issue.author")
    return StandingSnapshot(viewer, permission, kind, state, author)


def _metadata_from(standing: StandingSnapshot, node: Mapping[str, Any]) -> MetadataSnapshot:
    parts = _whole_connections(node, ("labels", "blockedBy", "userContentEdits", "timelineItems"))
    tags = tuple(sorted(_text(_field(n, "name", "tag"), "tag.name") for n in parts["labels"]))
    blockers = tuple(
        sorted(
            (
                Blocker(
                    _repository_name(
                        _field(
                            _obj(_field(n, "repository", "blocker"), "blocker.repository"),
                            "nameWithOwner",
                            "blocker.repository",
                        ),
                        "blocker.repository.nameWithOwner",
                    ),
                    _number(_field(n, "number", "blocker"), "blocker.number"),
                )
                for n in parts["blockedBy"]
            ),
            key=lambda b: (b.repository.lower(), b.number),
        )
    )
    revisions = tuple(
        Revision(
            _actor(_field(n, "editor", "revision"), "revision.editor"),
            _field(n, "deletedAt", "revision") is not None,
        )
        for n in parts["userContentEdits"]
    )
    events = []
    for n in parts["timelineItems"]:
        kind = _text(_field(n, "__typename", "event"), "event.__typename")
        if kind not in ("LabeledEvent", "UnlabeledEvent"):
            raise _invalid(f"unexpected timeline item {kind}")
        tag = _obj(_field(n, "label", "event"), "event.label")
        events.append(
            TagEvent(
                kind,
                _text(_field(tag, "name", "event.label"), "event.label.name"),
                _actor(_field(n, "actor", "event"), "event.actor"),
                _timestamp(_field(n, "createdAt", "event"), "event.createdAt"),
            )
        )
    events.sort(key=lambda e: e.created_at)
    for name in _operator_tags(tags):
        applied = [e.created_at for e in events if e.tag == name]
        if applied and applied.count(applied[-1]) > 1:
            kind = "story" if name == STORY_TAG else "size"
            raise _invalid(f"two {kind} label events share the latest instant")
    if standing.state is None:
        raise _invalid("an issue without a state")
    return MetadataSnapshot(
        standing=standing,
        state_reason=_state_reason(node, standing.state, "issue"),
        updated_at=_timestamp(_field(node, "updatedAt", "issue"), "issue.updatedAt"),
        tags=tags,
        events=tuple(events),
        blockers=blockers,
        revisions=revisions,
        revision_count=len(revisions),
    )


# --------------------------------------------------------------------------- rules


def _is_operator(actor: Actor | None, viewer: Viewer) -> bool:
    return (
        actor is not None
        and actor.kind == "User"
        and actor.login == viewer.login
        and actor.database_id == viewer.database_id
    )


def standing_reasons(snapshot: StandingSnapshot) -> tuple[str, ...]:
    """Tier 1 (D4 rules 1 and 2, and the type), in the order of the D8 table."""
    reasons: list[str] = []
    if snapshot.issue_type == "PullRequest":
        reasons.append("not_an_issue")
    if snapshot.permission not in WRITE_PERMISSIONS:
        reasons.append("operator_not_authorised")
    if snapshot.issue_type == "Issue" and not _is_operator(snapshot.author, snapshot.viewer):
        reasons.append("not_operator_authored")
    return tuple(reasons)


def _operator_tags(tags: Iterable[str]) -> tuple[str, ...]:
    """Labels that grant work or set its limits, so only the operator may apply them."""
    return tuple(tag for tag in tags if tag == STORY_TAG or tag.casefold().startswith("size:"))


def provenance_reasons(snapshot: MetadataSnapshot) -> tuple[str, ...]:
    """Tier 2 provenance: ``body_edited_by_other`` and ``label_applied_by_other`` (D4 rules 3, 4)."""
    viewer = snapshot.standing.viewer
    reasons: list[str] = []
    if any(r.deleted or not _is_operator(r.editor, viewer) for r in snapshot.revisions):
        reasons.append("body_edited_by_other")
    for tag in _operator_tags(snapshot.tags):
        latest = [e for e in snapshot.events if e.tag == tag][-1:]
        if (
            not latest
            or latest[0].kind != "LabeledEvent"
            or not _is_operator(latest[0].actor, viewer)
        ):
            reasons.append("label_applied_by_other")
            break
    return tuple(reasons)


def scope_reasons(snapshot: MetadataSnapshot) -> tuple[str, ...]:
    """Tier 2 scope (D5), in table order. No ``size:*`` tag is allowed to be required."""
    reasons: list[str] = []
    if snapshot.standing.state != "OPEN":
        reasons.append("issue_closed")
    if STORY_TAG not in snapshot.tags:
        reasons.append("missing_story_label")
    if OPERATOR_ONLY_TAG in snapshot.tags:
        reasons.append("operator_only")
    if EPIC_TAG in snapshot.tags:
        reasons.append("epic_issue")
    if any(tag in snapshot.tags for tag in OVERSIZED_TAGS):
        reasons.append("needs_splitting")
    return tuple(reasons)


_TIER2_ORDER = (
    "body_edited_by_other",
    "issue_closed",
    "missing_story_label",
    "label_applied_by_other",
    "operator_only",
    "epic_issue",
    "needs_splitting",
)


def metadata_reasons(snapshot: MetadataSnapshot) -> tuple[str, ...]:
    """Every tier 2 reason, in the fixed order of the D8 table."""
    found = set(provenance_reasons(snapshot)) | set(scope_reasons(snapshot))
    return tuple(code for code in _TIER2_ORDER if code in found)


# --------------------------------------------------------------------------- drift


def _standing_diff(a: StandingSnapshot, b: StandingSnapshot) -> set[str]:
    kinds: set[str] = set()
    if a.viewer != b.viewer:
        kinds.add("operator")
    if a.permission != b.permission:
        kinds.add("permission")
    if a.author != b.author or a.issue_type != b.issue_type:
        kinds.add("author")
    if a.state != b.state:
        kinds.add("state")
    return kinds


def _full_diff(a: MetadataSnapshot, b: MetadataSnapshot) -> set[str]:
    kinds = _standing_diff(a.standing, b.standing)
    if a.state_reason != b.state_reason:
        kinds.add("state")
    if a.revisions != b.revisions or a.revision_count != b.revision_count:
        kinds.add("body_edit")
    if a.tags != b.tags or a.events != b.events:
        kinds.add("labels")
    if a.blockers != b.blockers:
        kinds.add("blockers")
    return kinds


def _drift(kinds: set[str], current: StandingSnapshot) -> Outcome | None:
    """``issue_changed_during_read`` when anything differs or a standing rule no longer holds.

    Only kinds that differ are named. Re-applying the standing rules is the guard behind the
    comparison: a rule that fails with no difference found still ends the run, naming its kind.
    """
    if not kinds:
        reapplied = standing_reasons(current)
        if "operator_not_authorised" in reapplied:
            kinds.add("permission")
        if "not_operator_authored" in reapplied or "not_an_issue" in reapplied:
            kinds.add("author")
    return _drift_outcome(kinds) if kinds else None


def _drift_outcome(kinds: set[str]) -> Outcome:
    ordered = tuple(k for k in CHANGED_KINDS if k in kinds)
    detail = "changed: " + ", ".join(ordered) if ordered else "no tracked field changed"
    return _failed("issue_changed_during_read", detail, ordered)


# --------------------------------------------------------------------------- running a query


def _argv(query: str, repository: str, numbers: Sequence[tuple[str, int]]) -> list[str]:
    owner, name = repository.split("/", 1)
    argv = ["gh", "api", "graphql", "-f", f"query={query}", "-f", f"owner={owner}"]
    argv += ["-f", f"name={name}"]
    for variable, number in numbers:
        argv += ["-F", f"{variable}={number}"]
    return argv


@functools.cache
def _allowed_queries() -> frozenset[str]:
    """The only query strings that may reach the runner: the named constants and the
    dependency query for 1..25 identities."""
    generated = (_dependency_query(count) for count in range(1, MAX_DEPENDENCIES + 1))
    return frozenset({STANDING_QUERY, METADATA_QUERY, TEXT_QUERY, *generated})


def _read(
    runner: CommandRunner,
    stage: Stage,
    query: str,
    repository: str,
    numbers: Sequence[tuple[str, int]],
    cwd: Path | None,
    aliases: Sequence[str] = (),
) -> Classified:
    if query not in _allowed_queries():
        raise ValueError("not one of the named read-only queries")
    return classify_answer(stage, runner(_argv(query, repository, numbers), cwd), aliases=aliases)


def _stopped(answer: Classified) -> Outcome:
    if answer.kind == "refused":
        return _refused(answer.reasons)
    return _failed(answer.code or "github_response_invalid", answer.detail)


def check_gh(runner: CommandRunner, cwd: Path | None = None) -> Outcome:
    """``gh_missing`` or ``gh_unauthenticated`` before the first query."""
    if runner(["gh", "--version"], cwd).returncode != 0:
        return _failed("gh_missing", "gh is not available")
    if runner(["gh", "auth", "status"], cwd).returncode != 0:
        return _failed("gh_unauthenticated", "gh is not authenticated")
    return _ok()


def read_standing(
    runner: CommandRunner, repository: str, number: int, cwd: Path | None = None
) -> StageResult[StandingSnapshot]:
    answer = _read(runner, Stage.STANDING, STANDING_QUERY, repository, [("n", number)], cwd)
    if answer.kind != "data" or answer.body is None:
        return _stage(_stopped(answer))
    try:
        data, repo = _data_and_repository(answer.body)
        snapshot = _standing_from(data, repo)
    except _BadAnswerError as bad:
        return _stage(_failed(bad.code, bad.detail))
    reasons = standing_reasons(snapshot)
    if reasons:
        return _stage(_refused(reasons), snapshot)
    return _stage(_ok(), snapshot)


def _read_issue_facts(
    runner: CommandRunner, stage: Stage, query: str, repository: str, number: int, cwd: Path | None
) -> tuple[Outcome | None, MetadataSnapshot | None, Mapping[str, Any]]:
    answer = _read(runner, stage, query, repository, [("n", number)], cwd)
    if answer.kind != "data" or answer.body is None:
        return _stopped(answer), None, {}
    try:
        data, repo = _data_and_repository(answer.body)
        standing = _standing_from(data, repo)
        if standing.issue_type != "Issue":
            # A pull request where the standing read saw an issue: the issue changed.
            return _drift_outcome({"state"}), None, {}
        node = _obj(repo["issueOrPullRequest"], "issueOrPullRequest")
        snapshot = _metadata_from(standing, node)
    except _BadAnswerError as bad:
        return _failed(bad.code, bad.detail), None, {}
    return None, snapshot, node


def read_metadata(
    runner: CommandRunner,
    repository: str,
    number: int,
    standing: StandingSnapshot,
    cwd: Path | None = None,
) -> StageResult[MetadataSnapshot]:
    """The metadata read, compared with standing, then provenance and scope (tier 2)."""
    stopped, snapshot, _ = _read_issue_facts(
        runner, Stage.METADATA, METADATA_QUERY, repository, number, cwd
    )
    if stopped is not None or snapshot is None:
        return _stage(stopped or _failed("github_response_invalid"))
    drift = _drift(_standing_diff(standing, snapshot.standing), snapshot.standing)
    if drift is not None:
        return _stage(drift)
    reasons = metadata_reasons(snapshot)
    if reasons:
        return _stage(_refused(reasons), snapshot)
    return _stage(_ok(), snapshot)


def read_text(
    runner: CommandRunner,
    repository: str,
    number: int,
    standing: StandingSnapshot,
    metadata: MetadataSnapshot,
    cwd: Path | None = None,
) -> StageResult[IssueText]:
    """The text read: one snapshot, compared with the metadata read and the standing read.

    Changed text is dropped here, before anything can parse, record or log it.
    """
    stopped, snapshot, node = _read_issue_facts(
        runner, Stage.TEXT, TEXT_QUERY, repository, number, cwd
    )
    if stopped is not None or snapshot is None:
        return _stage(stopped or _failed("github_response_invalid"))
    kinds = _full_diff(metadata, snapshot) | _standing_diff(standing, snapshot.standing)
    drift = _drift(kinds, snapshot.standing)
    if drift is None and snapshot.updated_at != metadata.updated_at:
        drift = _drift_outcome(set())
    if drift is not None:
        return _stage(drift)
    try:
        title = _text(_field(node, "title", "issue"), "issue.title")
        body = _text(_field(node, "body", "issue"), "issue.body")
    except _BadAnswerError as bad:
        return _stage(_failed(bad.code, bad.detail))
    return _stage(_ok(), IssueText(title, body, snapshot))


# --------------------------------------------------------------------------- dependencies


def _dependency_query(count: int) -> str:
    variables = "".join(f", $n{i}: Int!" for i in range(count))
    aliases = " ".join(
        f"d{i}: issueOrPullRequest(number: $n{i}) {{ {_DEPENDENCY_SELECTION} }}"
        for i in range(count)
    )
    return (
        f"query($owner: String!, $name: String!{variables}) {{ "
        f"repository(owner: $owner, name: $name) {{ {aliases} }} }}"
    )


_PULL_REQUEST_STATES = frozenset({"OPEN", "CLOSED", "MERGED"})


def _fact(node: Mapping[str, Any], asked: tuple[str, int]) -> DependencyFact | None:
    """The validated fact for one alias, or ``None`` when it answers for another identity.

    A malformed node is ``github_response_invalid`` and never reaches a caller; only a well
    formed answer for a different ``(repository, number)`` is left unresolved.
    """
    kind = _text(_field(node, "__typename", "dependency"), "dependency.__typename")
    if kind not in ("Issue", "PullRequest"):
        raise _invalid(f"unexpected dependency type {kind}")
    number = _number(_field(node, "number", "dependency"), "dependency.number")
    repository = _obj(_field(node, "repository", "dependency"), "dependency.repository")
    name = _repository_name(_field(repository, "nameWithOwner", "repository"), "nameWithOwner")
    if kind == "Issue":
        state = _state(_field(node, "state", "dependency"), "dependency.state")
        fact = DependencyFact(
            name, number, kind, state, _state_reason(node, state, "dependency"), None
        )
    else:
        state = _text(_field(node, "prState", "dependency"), "dependency.prState")
        if state not in _PULL_REQUEST_STATES:
            raise _invalid("dependency.prState is not a pull request state")
        merged = _field(node, "merged", "dependency")
        if not isinstance(merged, bool):
            raise _invalid("dependency.merged is not a boolean")
        if merged != (state == "MERGED"):
            raise _invalid("dependency.merged contradicts dependency.prState")
        fact = DependencyFact(name, number, kind, state, None, merged)
    if _identity_key(name, number) != _identity_key(*asked):
        return None
    return fact


def normalise_identities(raw: object) -> tuple[tuple[str, int], ...]:
    """Validate EVERY ``(repository, number)`` pair, then drop repeats, first spelling winning.

    This is the single owner of identity normalisation. A pair is a tuple of exactly two: a
    non-empty ``str`` and a non-bool ``int`` in 1..2147483647. All pairs are judged before any
    comparison or hashing, so a bad pair cannot hide behind an equal good one (``7.0`` after
    ``7``) and an unhashable one never reaches a ``set``. Repeats compare without case.
    """
    if not isinstance(raw, (list, tuple)):
        raise _invalid("identities must be a list or a tuple")
    valid: list[tuple[str, int]] = []
    for pair in raw:
        if not isinstance(pair, tuple) or len(pair) != 2:
            raise _invalid("an identity must be a (repository, number) tuple")
        valid.append(
            (_repository_name(pair[0], "identity.repository"), _number(pair[1], "identity.number"))
        )
    seen: set[tuple[str, int]] = set()
    distinct: list[tuple[str, int]] = []
    for name, number in valid:
        key = _identity_key(name, number)
        if key not in seen:
            seen.add(key)
            distinct.append((name, number))
    return tuple(distinct)


def dependency_union(parsed: object, blockers: Sequence[Blocker]) -> tuple[tuple[str, int], ...]:
    """The union of the parser's identities and GitHub's blockers, in that order, each once.

    This is the single owner of the union, its order and its first-spelling rule; the driver
    derives the identities to ask about with it and ``IntakeReads`` derives what a result must
    cover with it. The cap of 25 is applied by ``read_dependencies`` (and checked against the
    same union by ``IntakeReads``).
    """
    if not isinstance(parsed, (list, tuple)):
        raise _invalid("identities must be a list or a tuple")
    return normalise_identities([*parsed, *((b.repository, b.number) for b in blockers)])


def read_dependencies(
    runner: CommandRunner,
    repository: str,
    identities: Sequence[tuple[str, int]],
    cwd: Path | None = None,
) -> StageResult[DependencyAnswer]:
    """One query with a positional alias per distinct identity of this repository.

    Every identity is validated (a number in 1..2147483647, a non-empty repository) before
    anything is compared or asked; a bad one is ``github_response_invalid`` and no read is
    made. An identity in another repository is never asked about, more than 25 are none of them
    asked about, and an alias that does not resolve or answers another identity is unresolved,
    each with its reason; ``dependency_unverifiable`` is then the outcome while the facts that
    were answered are still returned. Facts carry their identity: match by it, never by position.
    """
    try:
        distinct = list(normalise_identities(identities))
    except _BadAnswerError as bad:
        return _stage(_failed(bad.code, bad.detail))
    if len(distinct) > MAX_DEPENDENCIES:
        # Too many to ask about: none is resolved, so none can be verified (D7).
        too_many = tuple(UnresolvedDependency(n, i, "too_many") for n, i in distinct)
        return _stage(
            _refused(("dependency_unverifiable",)),
            DependencyAnswer((), too_many, _token=_DRIVER_TOKEN),
        )
    unresolved: dict[tuple[str, int], UnresolvedDependency] = {}
    asked: list[tuple[str, int]] = []
    for name, number in distinct:
        if name.lower() == repository.lower():
            asked.append((name, number))
        else:
            unresolved[_identity_key(name, number)] = UnresolvedDependency(
                name, number, "other_repository"
            )
    facts: dict[tuple[str, int], DependencyFact] = {}
    if asked:
        aliases = [f"d{i}" for i in range(len(asked))]
        numbers = [(f"n{i}", ident[1]) for i, ident in enumerate(asked)]
        answer = _read(
            runner,
            Stage.DEPENDENCY,
            _dependency_query(len(asked)),
            repository,
            numbers,
            cwd,
            aliases,
        )
        if answer.kind != "data" or answer.body is None:
            return _stage(_stopped(answer))
        try:
            _, repo = _data_and_repository(answer.body)
            for alias, ident in zip(aliases, asked, strict=True):
                node = _field(repo, alias, "repository")
                key = _identity_key(*ident)
                if alias in answer.unresolved_aliases or node is None:
                    unresolved[key] = UnresolvedDependency(ident[0], ident[1], "not_found")
                    continue
                fact = _fact(_obj(node, alias), ident)
                if fact is None:
                    unresolved[key] = UnresolvedDependency(ident[0], ident[1], "identity_mismatch")
                else:
                    facts[key] = fact
        except _BadAnswerError as bad:
            return _stage(_failed(bad.code, bad.detail))
    ordered_facts = tuple(
        facts[k] for k in map(lambda i: _identity_key(*i), distinct) if k in facts
    )
    ordered_unresolved = tuple(
        unresolved[k] for k in map(lambda i: _identity_key(*i), distinct) if k in unresolved
    )
    value = DependencyAnswer(ordered_facts, ordered_unresolved, _token=_DRIVER_TOKEN)
    if ordered_unresolved:
        return _stage(_refused(("dependency_unverifiable",)), value)
    return _stage(_ok(), value)


# --------------------------------------------------------------------------- the whole run

STAGES = ("standing", "metadata", "text", "dependency")


@dataclass(frozen=True)
class TextParse:
    """Parsed issue identities and the distinct text and dependency refusal reasons."""

    reasons: tuple[str, ...] = ()
    dependencies: tuple[tuple[str, int], ...] = ()
    dependency_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class IntakeReads:
    """What the four stages established.

    Produced only by ``run_staged_reads``: the class takes the private driver token as a required
    init-only field, so ``dataclasses.replace``, ``copy.replace`` and a direct call cannot build
    one. That is a guard against honest mistakes and not a trust boundary against deliberate use
    of private names, which is a stated non-goal. The checks below are the driver's own assertions.

    An ``ok`` result exists only when all four stages ran, in order, and left their facts, and its
    snapshots agree: ``standing`` is the standing of ``metadata``, and the text was read under
    exactly the metadata (as ``read_metadata`` and ``read_text`` compare them). ``parsed_identities``
    is the source evidence the parser gave; with the retained metadata's blockers it determines
    ``expected_dependencies`` (derived, read-only), and the dependency answer must cover them
    exactly: every identity has one fact or one unresolved record with a reason, none twice, none
    extra, and over the cap of 25 all of them are ``too_many``. Dependencies are validated facts
    only; whether one is met is decided elsewhere (task 5.1).
    """

    outcome: Outcome
    stages_run: tuple[str, ...] = ()
    standing: StandingSnapshot | None = None
    metadata: MetadataSnapshot | None = None
    text: IssueText | None = field(default=None, repr=False)
    dependencies: DependencyAnswer | None = None
    parsed_identities: tuple[tuple[str, int], ...] = ()
    _token: InitVar[object] = field(kw_only=True)

    def __post_init__(self, _token: object) -> None:
        _require_token(_token, "IntakeReads")
        stages = _as_tuple(self.stages_run, "stages_run")
        object.__setattr__(self, "stages_run", stages)
        try:
            parsed = normalise_identities(self.parsed_identities)
        except _BadAnswerError as bad:
            raise ValueError(f"parsed_identities: {bad.detail}") from None
        object.__setattr__(self, "parsed_identities", parsed)
        if stages != STAGES[: len(stages)]:
            raise ValueError("stages_run is not a prefix of the four stages in order")
        self._check_snapshots()
        if self.dependencies is not None:
            if "dependency" not in stages or self.metadata is None:
                raise ValueError("a dependency answer needs the dependency stage and the metadata")
            self._check_coverage(self.dependencies)
        if self.outcome.status != STATUS_OK:
            return
        complete = (
            stages == STAGES
            and self.standing is not None
            and self.metadata is not None
            and self.text is not None
            and self.dependencies is not None
            and not self.dependencies.unresolved
        )
        if not complete:
            raise ValueError("an ok result needs all four stages and their facts")

    def _check_snapshots(self) -> None:
        if self.metadata is not None and self.standing != self.metadata.standing:
            raise ValueError("the standing differs from the standing the metadata was read under")
        if self.metadata is not None and self.standing is None:
            raise ValueError("metadata without the standing read")
        if self.text is not None and (self.metadata is None or self.text.snapshot != self.metadata):
            raise ValueError("the text was not read under the retained metadata")

    @property
    def expected_dependencies(self) -> tuple[tuple[str, int], ...]:
        """The identities this result must cover: parsed identities, then retained blockers."""
        blockers = self.metadata.blockers if self.metadata is not None else ()
        return dependency_union(self.parsed_identities, blockers)

    def _check_coverage(self, answer: DependencyAnswer) -> None:
        expected = [_identity_key(name, number) for name, number in self.expected_dependencies]
        facts = [_identity_key(f.repository, f.number) for f in answer.facts]
        unresolved = [_identity_key(u.repository, u.number) for u in answer.unresolved]
        answered = facts + unresolved
        if len(set(answered)) != len(answered):
            raise ValueError("a dependency identity appears twice")
        if set(answered) != set(expected):
            raise ValueError("the dependency answer does not cover exactly the expected identities")
        too_many = len(expected) > MAX_DEPENDENCIES
        if too_many and (answer.facts or any(u.reason != "too_many" for u in answer.unresolved)):
            raise ValueError("over the cap no dependency is answered")
        if not too_many and any(u.reason == "too_many" for u in answer.unresolved):
            raise ValueError("too_many is only valid over the cap")


def _result(
    outcome: Outcome,
    stages: Sequence[str] = (),
    standing: StandingSnapshot | None = None,
    metadata: MetadataSnapshot | None = None,
    text: IssueText | None = None,
    dependencies: DependencyAnswer | None = None,
    parsed: Sequence[tuple[str, int]] = (),
) -> IntakeReads:
    return IntakeReads(
        outcome,
        tuple(stages),
        standing,
        metadata,
        text,
        dependencies,
        tuple(parsed),
        _token=_DRIVER_TOKEN,
    )


def run_staged_reads(
    repository: str,
    number: int,
    *,
    parse: Callable[[IssueText], TextParse],
    runner: CommandRunner = run_command,
    cwd: Path | None = None,
) -> IntakeReads:
    """Standing, metadata, text, then dependencies; each only after the one before it passed.

    ``repository`` is ``owner/name`` as the shared resolver gave it. ``parse`` is the parser's
    entry point: it is called once, after the text snapshot matched, and never when any earlier
    stage refused or failed. Only readable text refusals allow the dependency read to proceed.
    """
    if isinstance(number, bool) or not isinstance(number, int) or not 1 <= number <= INT32_MAX:
        return _result(_refused(("invalid_request",)))
    if not _REPOSITORY_RE.match(repository):
        raise ValueError("repository must be owner/name from the shared resolver")
    gh = check_gh(runner, cwd)
    if gh.status != STATUS_OK:
        return _result(gh)
    stages = ["standing"]
    standing = read_standing(runner, repository, number, cwd)
    if standing.value is None:
        return _result(standing.outcome, stages)
    if standing.outcome.status != STATUS_OK:
        return _result(standing.outcome, stages, standing.value)
    stages.append("metadata")
    metadata = read_metadata(runner, repository, number, standing.value, cwd)
    if metadata.value is None:
        return _result(metadata.outcome, stages, standing.value)
    if metadata.outcome.status != STATUS_OK:
        return _result(metadata.outcome, stages, standing.value, metadata.value)
    stages.append("text")
    text = read_text(runner, repository, number, standing.value, metadata.value, cwd)
    if text.value is None:
        return _result(text.outcome, stages, standing.value, metadata.value)
    parsed = parse(text.value)
    if (
        set(parsed.reasons)
        - {
            "unsafe_markup",
            "section_ambiguous",
            "goal_missing",
            "acceptance_missing",
            "section_too_large",
        }
        or "section_ambiguous" in parsed.reasons
        or "markup_ambiguous" in parsed.reasons
    ):
        reasons = tuple(code for code in _TIER3_ORDER if code in parsed.reasons)
        return _result(
            _refused(reasons or parsed.reasons), stages, standing.value, metadata.value, text.value
        )
    stages.append("dependency")
    try:
        identities = dependency_union(parsed.dependencies, metadata.value.blockers)
    except _BadAnswerError as bad:
        failed = _failed(bad.code, bad.detail)
        return _result(failed, stages, standing.value, metadata.value, text.value)
    dependencies = read_dependencies(runner, repository, identities, cwd)
    outcome = evaluate_tier_three(
        (*parsed.reasons, *parsed.dependency_reasons),
        dependencies.outcome,
        dependencies.value.facts if dependencies.value is not None else (),
    )
    return _result(
        outcome,
        stages,
        standing.value,
        metadata.value,
        text.value,
        dependencies.value,
        tuple(parsed.dependencies),
    )


_HEX40_FULL_RE = re.compile(r"[0-9a-f]{40}")
_CHANGE_ID_RE = re.compile(r"[A-Za-z0-9._-]+")
_MAX_SPEC_PR_CANDIDATES = 15


def _read_spec_pr_rows(
    runner: CommandRunner, cwd: Path | None, repository: str, issue: int
) -> list[dict[str, Any]] | None:
    """Read candidate spec PRs and their detail rows for ``_design_status`` (GET only)."""
    if isinstance(issue, bool) or not isinstance(issue, int) or issue < 1:
        return None
    if not isinstance(repository, str) or not re.fullmatch(
        r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", repository
    ):
        return None
    prefix = f"verdict/spec-issue-{issue}-"
    try:
        listing_res = runner(
            [
                "gh",
                "api",
                f"repos/{repository}/pulls?state=all&per_page=100&sort=created&direction=desc",
            ],
            cwd,
        )
        if listing_res.returncode != 0:
            return None
        listing = json.loads(listing_res.stdout)
    except Exception:
        return None
    if not isinstance(listing, list):
        return None

    candidates: list[int] = []
    for item in listing:
        if not isinstance(item, dict):
            continue
        number = item.get("number")
        head = item.get("head")
        ref = head.get("ref") if isinstance(head, dict) else None
        if (
            isinstance(number, int)
            and not isinstance(number, bool)
            and number >= 1
            and isinstance(ref, str)
            and ref.startswith(prefix)
        ):
            candidates.append(number)
            if len(candidates) >= _MAX_SPEC_PR_CANDIDATES:
                break

    rows: list[dict[str, Any]] = []
    for number in candidates:
        try:
            detail_res = runner(["gh", "api", f"repos/{repository}/pulls/{number}"], cwd)
            if detail_res.returncode != 0:
                return None
            detail = json.loads(detail_res.stdout)
        except Exception:
            return None
        if not isinstance(detail, dict):
            return None

        head = detail.get("head")
        base = detail.get("base")
        user = detail.get("user")
        head_ref = head.get("ref") if isinstance(head, dict) else None
        base_ref = base.get("ref") if isinstance(base, dict) else None
        merged_at = detail.get("merged_at")
        merged = detail.get("merged") is True or bool(merged_at)
        if merged:
            state = "MERGED"
        elif detail.get("state") == "closed":
            state = "CLOSED"
        else:
            state = "OPEN"
        merged_by = detail.get("merged_by")
        merger_login = merged_by.get("login") if isinstance(merged_by, dict) else None
        merge_sha = detail.get("merge_commit_sha")
        author_login = user.get("login") if isinstance(user, dict) else None
        body = detail.get("body")
        title = detail.get("title")
        html_url = detail.get("html_url")
        rows.append(
            {
                "number": number,
                "headRefName": head_ref if isinstance(head_ref, str) else "",
                "baseRefName": base_ref if isinstance(base_ref, str) else None,
                "state": state,
                "mergedAt": merged_at if isinstance(merged_at, str) and merged_at else None,
                "mergedBy": {"login": merger_login} if isinstance(merger_login, str) else None,
                "mergeCommit": {"oid": merge_sha}
                if isinstance(merge_sha, str) and merge_sha
                else None,
                "body": body if isinstance(body, str) else "",
                "url": html_url if isinstance(html_url, str) else "",
                "title": title if isinstance(title, str) else "",
                "author": {"login": author_login} if isinstance(author_login, str) else None,
            }
        )
    return rows


def _git_read(repo_root: Path, args: list[str]) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), *args], capture_output=True, text=True, timeout=60
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _valid_change_ref(change_id: str, merge_sha: str) -> bool:
    return (
        isinstance(change_id, str)
        and bool(_CHANGE_ID_RE.fullmatch(change_id))
        and change_id not in (".", "..")
        and isinstance(merge_sha, str)
        and bool(_HEX40_FULL_RE.fullmatch(merge_sha))
    )


def _read_spec_files_at_commit(
    repo_root: Path, change_id: str, merge_sha: str
) -> dict[str, str] | None:
    """Read change blobs at ``merge_sha`` keyed relative to the change directory."""
    if not _valid_change_ref(change_id, merge_sha):
        return None
    prefix = f"openspec/changes/{change_id}/"
    listing = _git_read(repo_root, ["ls-tree", "-r", "--name-only", merge_sha, "--", prefix])
    if listing is None:
        return None
    files: dict[str, str] = {}
    for path in listing.splitlines():
        if not path.startswith(prefix):
            continue
        rel = path[len(prefix) :]
        if not rel or ".." in rel.split("/"):
            continue
        content = _git_read(repo_root, ["show", f"{merge_sha}:{path}"])
        if content is None:
            return None
        files[rel] = content
    return files or None


def _validate_spec_at_commit(repo_root: Path, change_id: str, merge_sha: str) -> tuple[bool, str]:
    """Materialize the merged change tree into a temp dir and run the vendored validator."""
    if not _valid_change_ref(change_id, merge_sha):
        return False, "invalid change_id or merge_sha"
    files = _read_spec_files_at_commit(repo_root, change_id, merge_sha)
    if not files:
        return False, "change missing or unreadable at merge commit"
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel, text in files.items():
                target = root / "openspec" / "changes" / change_id / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
            change_dir = root / "openspec" / "changes" / change_id
            errors = _validate_change(change_dir)
            if errors:
                reason = "; ".join(
                    f"{getattr(err, 'artifact', '')}: {getattr(err, 'reason', err)}".strip(": ")
                    for err in errors
                )
                return False, reason or "validation failed"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
    return True, ""
