"""Verdict's GitHub surface has no merge, approve, close or label verb.

The surface is every module that builds a ``gh`` command: the ``verdict deliver`` client
(``deliver_publish``, ``ready_gate``), the PR watcher, the worktree registry and closeout.

Deny-list only: new methods (for example a mark-ready call) are allowed, but nothing
whose name contains a forbidden verb, public, private or nested, and no ``gh`` argv
literal for those verbs, including ``--label`` (a label applied at ``gh pr create``).
This test only imports and inspects; it runs no command and touches no network or home.
"""

from __future__ import annotations

import ast
import inspect
from types import ModuleType
from typing import Any

import pytest

from verdict import pr_watcher_github, worktree_registry
from verdict.closeout import execute as closeout_execute
from verdict.closeout import identity as closeout_identity
from verdict.closeout import onmain as closeout_onmain
from verdict.orchestration import deliver_publish, ready_gate

FORBIDDEN_NAME_PARTS = ("merge", "approve", "close", "label")
FORBIDDEN_ARGV_LITERALS = frozenset(
    {"merge", "--approve", "close", "--add-label", "add-label", "--label"}
)
MODULES = (
    deliver_publish,
    ready_gate,
    pr_watcher_github,
    worktree_registry,
    closeout_execute,
    closeout_identity,
    closeout_onmain,
)
# Names that contain a forbidden part but only read: each was checked to make no write call.
READ_ONLY_NAMES: dict[str, frozenset[str]] = {
    # GraphQL search for merged pull requests (`is:merged`).
    "verdict.pr_watcher_github": frozenset({"list_merged_prs"}),
    # `gh pr view --json state,mergeCommit` and an ancestry check of the merge commit.
    "verdict.closeout.identity": frozenset(
        {"MergeIdentity", "lookup_merge", "check_merge_installed"}
    ),
}


def _public_callable_names(module: ModuleType) -> list[str]:
    """Public functions and classes defined in ``module``, plus their public methods."""
    names: list[str] = []
    for name, obj in vars(module).items():
        if name.startswith("_"):
            continue
        if not (inspect.isfunction(obj) or inspect.isclass(obj)):
            continue
        if getattr(obj, "__module__", None) != module.__name__:
            continue
        names.append(name)
        if inspect.isclass(obj):
            names.extend(
                f"{name}.{member}"
                for member, value in vars(obj).items()
                if not member.startswith("_") and callable(_unwrap(value))
            )
    return names


def _unwrap(value: Any) -> Any:
    if isinstance(value, (staticmethod, classmethod)):
        return value.__func__
    if isinstance(value, property):
        return value.fget
    return value


def forbidden_names(names: list[str], allowed: frozenset[str] = frozenset()) -> list[str]:
    return [
        name
        for name in names
        if name.rsplit(".", 1)[-1] not in allowed
        and any(part in name.rsplit(".", 1)[-1].lower() for part in FORBIDDEN_NAME_PARTS)
    ]


def _allowed(module: ModuleType) -> frozenset[str]:
    return READ_ONLY_NAMES.get(module.__name__, frozenset())


def defined_names(source: str) -> list[str]:
    """Every function, method and class name defined in ``source``, private and nested included."""
    return [
        node.name
        for node in ast.walk(ast.parse(source))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    ]


def forbidden_literals(source: str) -> list[str]:
    tree = ast.parse(source)
    return sorted(
        {
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value in FORBIDDEN_ARGV_LITERALS
        }
    )


@pytest.mark.parametrize("module", MODULES, ids=lambda m: m.__name__)
def test_public_surface_has_no_forbidden_verb(module: ModuleType) -> None:
    names = _public_callable_names(module)
    assert names, f"no public callables found in {module.__name__}"
    assert forbidden_names(names, _allowed(module)) == []


@pytest.mark.parametrize("module", MODULES, ids=lambda m: m.__name__)
def test_no_defined_name_has_a_forbidden_verb(module: ModuleType) -> None:
    """Private and nested helpers count too: a ``_merge_pr`` method is still a merge method."""
    names = defined_names(inspect.getsource(module))
    assert names, f"no definitions found in {module.__name__}"
    assert forbidden_names(names, _allowed(module)) == []


@pytest.mark.parametrize("module", MODULES, ids=lambda m: m.__name__)
def test_read_only_allowlist_is_not_stale(module: ModuleType) -> None:
    """An allowlisted name that no longer exists must leave the list, not linger as a gap."""
    missing = _allowed(module) - set(defined_names(inspect.getsource(module)))
    assert not missing, f"{module.__name__}: allowlisted names not defined: {sorted(missing)}"


def test_allowlist_names_only_modules_under_test() -> None:
    assert set(READ_ONLY_NAMES) <= {m.__name__ for m in MODULES}


@pytest.mark.parametrize("module", MODULES, ids=lambda m: m.__name__)
def test_source_has_no_forbidden_gh_argv_literal(module: ModuleType) -> None:
    source = inspect.getsource(module)
    assert forbidden_literals(source) == []


@pytest.mark.parametrize("verb", ["merge_pr", "approve", "close_issue", "add_label", "relabel"])
def test_deny_list_catches_a_forbidden_method_on_a_fake_client(verb: str) -> None:
    class FakeClient:
        def create_draft_pr(self) -> None: ...
        def mark_ready(self) -> None: ...

    setattr(FakeClient, verb, lambda self: None)
    names = [f"FakeClient.{m}" for m in vars(FakeClient) if not m.startswith("_")]
    assert forbidden_names(names) == [f"FakeClient.{verb}"]


def test_deny_list_allows_a_mark_ready_method() -> None:
    class FakeClient:
        def mark_ready(self) -> None: ...

    names = [f"FakeClient.{m}" for m in vars(FakeClient) if not m.startswith("_")]
    assert forbidden_names(names) == []


@pytest.mark.parametrize("verb", sorted(FORBIDDEN_ARGV_LITERALS))
def test_literal_check_catches_forbidden_gh_argv(verb: str) -> None:
    source = f'cmd = ["gh", "pr", "{verb}", "1"]\n'
    assert forbidden_literals(source) == [verb]


@pytest.mark.parametrize("verb", ["_merge_pr", "_approve", "_close_issue", "_add_label"])
def test_name_check_catches_a_private_method(verb: str) -> None:
    source = f"class Client:\n    def mark_ready(self): ...\n    def {verb}(self): ...\n"
    assert forbidden_names(defined_names(source)) == [verb]


def test_name_check_catches_a_nested_function() -> None:
    source = "def publish() -> None:\n    def _merge() -> None: ...\n"
    assert forbidden_names(defined_names(source)) == ["_merge"]


def test_allowlist_does_not_hide_a_new_merge_method() -> None:
    allowed = READ_ONLY_NAMES["verdict.pr_watcher_github"]
    source = "class Client:\n    def list_merged_prs(self): ...\n    def merge_pr(self): ...\n"
    assert forbidden_names(defined_names(source), allowed) == ["merge_pr"]
