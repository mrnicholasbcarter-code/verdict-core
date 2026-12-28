"""Source a story names, for the SPECIFY snapshot.

A design is judged against the snapshot alone, so the snapshot must hold the code the
story is about: the functions, classes and tests it names, the functions that use them,
and the project types that code depends on. Everything is read through ``read``, which
the caller pins to one commit.
"""

from __future__ import annotations

import ast
import contextlib
import re
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

_NAME_LIMIT = 12
_ITEM_LIMIT = 40
_TYPE_LIMIT = 12
_ITEM_BYTES = 12_000
_USER_DEPTH = 3
_FLOW = re.compile(
    r"^\s*(?:async |await |def |class |if |elif |else|for |while |try|except|finally|with |"
    r"return|raise|continue|break|@)|\w\("
)

Definition = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef


@dataclass(frozen=True)
class _Item:
    path: str
    name: str
    start: int
    end: int
    is_class: bool


class _Module:
    """One parsed file: its definitions, and the names each one uses."""

    def __init__(self, path: str, source: str) -> None:
        self.path = path
        self.source = source
        self.shown: list[str] | None = None
        self.items: list[_Item] = []
        self.uses: dict[_Item, Counter[str]] = {}
        tree = ast.parse(source)
        aliases = {
            alias.asname: alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
            if alias.asname
        }
        self._visit(tree, "", aliases)

    def _visit(self, parent: ast.AST, prefix: str, aliases: dict[str, str]) -> None:
        for node in ast.iter_child_nodes(parent):
            if not isinstance(node, Definition):
                continue
            start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            item = _Item(
                self.path,
                f"{prefix}{node.name}",
                start,
                node.end_lineno or node.lineno,
                isinstance(node, ast.ClassDef),
            )
            self.items.append(item)
            names: Counter[str] = Counter()
            for child in ast.walk(node):
                if isinstance(child, ast.Name):
                    names[aliases.get(child.id, child.id)] += 1
                elif isinstance(child, ast.Attribute):
                    names[child.attr] += 1
            self.uses[item] = names
            if isinstance(node, ast.ClassDef):
                self._visit(node, f"{item.name}.", aliases)

    def render(self, item: _Item, clean: Callable[[str], str], limit: int) -> str:
        if self.shown is None:
            # Clean the whole file before slicing; a changed line count would misplace code.
            shown = clean(self.source).splitlines()
            self.shown = shown if len(shown) == len(self.source.splitlines()) else []
        numbered = [
            (pos, self.shown[pos - 1].rstrip())
            for pos in range(item.start, min(item.end, len(self.shown)) + 1)
            if self.shown[pos - 1].strip()
        ]
        if not numbered:
            return ""
        header = f"### {item.path} {item.name} (L{item.start}-{item.end})"
        text = "\n".join([header, *(f"L{pos}: {line}" for pos, line in numbered)])
        if len(text.encode("utf-8")) <= limit:
            return text
        # Too long to show whole: keep the order of calls and branches, and say so.
        header += " [outline: some lines omitted]"
        kept, used = [header], len(header.encode("utf-8"))
        for pos, line in numbered:
            entry = f"L{pos}: {line}"
            size = len(entry.encode("utf-8")) + 1
            if _FLOW.search(line) and used + size <= limit:
                kept.append(entry)
                used += size
        return "\n".join(kept)


def named_symbols(text: str) -> list[str]:
    """Identifiers written in the story, in order: snake_case, or CamelCase in backticks."""
    found: list[str] = []
    quoted = " ".join(re.findall(r"`([^`\n]+)`", text))
    for token in [
        *re.findall(r"\b[A-Za-z_][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+\b", text),
        *re.findall(r"\b[A-Z][a-z0-9]+[A-Z][A-Za-z0-9]*\b", quoted),
    ]:
        if token not in found:
            found.append(token)
    return found[:_NAME_LIMIT]


def named_code_evidence(
    text: str,
    *,
    find: Callable[[Iterable[str]], Sequence[str]],
    find_definitions: Callable[[Iterable[str]], Sequence[str]] | None = None,
    read: Callable[[str], str | None],
    clean: Callable[[str], str],
    max_bytes: int,
) -> str:
    """Render the code ``text`` names, then what uses it, then the types it depends on.

    ``find`` returns paths that mention any of the given names. Tests are read only when
    ``find_definitions`` confirms that they define a named symbol; they never count as users.
    """
    names = named_symbols(text)
    if not names or max_bytes <= 0:
        return ""
    modules: dict[str, _Module | None] = {}

    def module(path: str) -> _Module | None:
        if path not in modules:
            source = read(path) if path.endswith(".py") else None
            modules[path] = None
            if source is not None:
                with contextlib.suppress(SyntaxError, ValueError):
                    modules[path] = _Module(path, source)
        return modules[path]

    def defined(wanted: Iterable[str], *, named_tests: bool = False) -> list[_Item]:
        order = list(dict.fromkeys(wanted))
        by_name: dict[str, list[_Item]] = {name: [] for name in order}
        if not order:
            return []
        test_definitions = (
            set(find_definitions(order)) if named_tests and find_definitions else set()
        )
        for path in find(order):
            if path.startswith("tests/") and path not in test_definitions:
                continue
            for item in mod.items if (mod := module(path)) else ():
                short = item.name.rsplit(".", 1)[-1]
                if short in by_name:
                    by_name[short].append(item)
        return [item for name in order for item in by_name[name]]

    chosen: list[_Item] = []

    def add(items: Iterable[_Item]) -> list[_Item]:
        fresh = [item for item in dict.fromkeys(items) if item not in chosen]
        chosen.extend(fresh)
        return fresh

    named = add(defined(names, named_tests=True))
    if not named:
        return ""
    frontier = [item for item in named if not item.path.startswith("tests/")]
    for depth in range(_USER_DEPTH):
        targets = {item.name.rsplit(".", 1)[-1] for item in frontier}
        if not targets:
            break
        # A story's own names are rare enough to follow anywhere. The names of the code
        # that uses them ("run") are not, so later steps stay in the files already reached.
        paths = find(sorted(targets)) if depth == 0 else sorted({i.path for i in frontier})
        frontier = add(
            item
            for path in paths
            if not path.startswith("tests/") and (mod := module(path))
            for item in mod.items
            if not item.is_class and targets & mod.uses[item].keys()
        )

    mentioned: Counter[str] = Counter()
    for item in chosen:
        mod = module(item.path)
        if mod is not None:
            for name, count in mod.uses[item].items():
                if re.match(r"[A-Z][a-z]", name):
                    # Types the named code itself uses come before those of its users.
                    mentioned[name] += count + (1_000 if item in named else 0)
    types = [name for name, _ in mentioned.most_common(_TYPE_LIMIT)]
    add(item for item in defined(types) if item.is_class and not item.path.startswith("tests/"))

    blocks = ["named_code:"]
    used = len(blocks[0].encode("utf-8"))
    for item in chosen[:_ITEM_LIMIT]:
        mod = module(item.path)
        room = max_bytes - used - 2
        if mod is None or room < 200:
            continue
        block = mod.render(item, clean, min(_ITEM_BYTES, room))
        size = len(block.encode("utf-8")) + 2
        if block and used + size <= max_bytes:
            blocks.append(block)
            used += size
    return "\n\n".join(blocks) if len(blocks) > 1 else ""
