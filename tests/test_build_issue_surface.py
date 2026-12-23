"""The intake code reads GitHub and writes local evidence, but has no mutation affordance."""

from __future__ import annotations

import ast
import inspect
from types import ModuleType

import pytest

from verdict import intake, intake_dependencies, intake_reads, intake_record, intake_text

MODULES = (intake, intake_reads, intake_text, intake_dependencies, intake_record)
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
    "orchestrate",
    "deliver",
)
FORBIDDEN_LITERALS = frozenset(
    {
        "gh pr merge",
        "gh pr close",
        "gh issue edit",
        "gh pr create",
        "gh pr review",
        "git push",
        "--label",
        "--add-label",
        "--assignee",
    }
)
FORBIDDEN_IMPORTS = frozenset(
    {
        "verdict.orchestration.cli",
        "verdict.autodev_run",
        "verdict.models",
        "verdict.llm",
        "verdict.providers",
    }
)
FORBIDDEN_IMPORT_NAMES = frozenset(
    {"publish_run", "deliver_run", "orchestrate_run", "create_model_client"}
)


def defined_names(source: str) -> list[str]:
    return [
        node.name
        for node in ast.walk(ast.parse(source))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    ]


def forbidden_names(names: list[str]) -> list[str]:
    return [
        name
        for name in names
        if any(part in name.rsplit(".", 1)[-1].lower() for part in FORBIDDEN_NAME_PARTS)
    ]


def forbidden_literals(source: str) -> list[str]:
    tree = ast.parse(source)
    return sorted(
        {
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value in FORBIDDEN_LITERALS
        }
    )


def imports(source: str) -> set[str]:
    tree = ast.parse(source)
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
    return found


def forbidden_import_names(source: str) -> set[str]:
    tree = ast.parse(source)
    return {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.name in FORBIDDEN_IMPORT_NAMES
    }


@pytest.mark.parametrize("module", MODULES, ids=lambda module: module.__name__)
def test_intake_api_has_no_outbound_mutation_surface(module: ModuleType) -> None:
    source = inspect.getsource(module)
    assert forbidden_names(defined_names(source)) == []
    assert forbidden_literals(source) == []
    assert imports(source).isdisjoint(FORBIDDEN_IMPORTS)
    assert not forbidden_import_names(source)


def test_deny_list_catches_mutating_method_names() -> None:
    source = (
        "class Client:\n    def list_issues(self): ...\n    def merge_pull_request(self): ...\n"
    )
    assert forbidden_names(defined_names(source)) == ["merge_pull_request"]


def test_intake_runner_only_executes_fixed_read_queries() -> None:
    source = inspect.getsource(intake_reads)
    tree = ast.parse(source)
    argv_lists = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.List, ast.Tuple))
        and node.elts
        and isinstance(node.elts[0], ast.Constant)
        and node.elts[0].value == "gh"
    ]
    forbidden_commands = {"merge", "close", "edit", "create", "review", "comment", "assign"}
    for argv in argv_lists:
        values = {
            element.value
            for element in argv.elts
            if isinstance(element, ast.Constant) and isinstance(element.value, str)
        }
        assert not values.intersection(forbidden_commands)
    assert "graphql" in source.lower()


def test_surface_scanner_rejects_imported_publish_entrypoint() -> None:
    source = "from verdict.orchestration.deliver_publish import deliver_run\n"
    assert forbidden_import_names(source) == {"deliver_run"}
