"""Closeout declarations (D1): the list of stories is ``proof/closeout/<story>.yaml``.

A file is parsed with a safe loader that refuses duplicate keys, validated against
``proof/closeout.schema.json``, then checked for what a schema cannot say: the story equals
the file stem, ``argv`` is accepted by ``allowlist.match``, and ``expect`` and
``real_state_marker`` hold no host path and nothing the D6 scrub would rewrite.

Loading never raises for a bad file. Each file yields one :class:`LoadResult`, so a refused
declaration stops only its own story, and every refusal names the field. A reason never
quotes the value it refused: the value may be the secret or the path.

The loaded :class:`Declaration` is frozen and holds every field the fingerprint (task 8.4)
reads: ``pr``, ``freshness_window_hours`` and per item ``criterion``, ``argv``, ``expect``,
``expect_exit_code`` and ``real_state_marker``. The window is normalised to an ``int`` when
it is a whole number, so ``1`` and ``1.0`` cannot hash differently.
"""

from __future__ import annotations

import copy
import functools
import hashlib
import json
import math
import shlex
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

from verdict.closeout import allowlist, execute
from verdict.security import redact_text

SCHEMA_PATH = Path(__file__).resolve().parents[2] / "proof" / "closeout.schema.json"
_STORY_FILE_SUFFIX = ".yaml"
_MAX_FIELD_CHARS = 80

# Reason templates by schema keyword; ``{}`` is the schema's own value, never the instance.
_REASONS = {
    "type": "must be of type {}",
    "const": "must be {}",
    "enum": "must be one of {}",
    "minimum": "must be at least {}",
    "maximum": "must be at most {}",
    "minLength": "must be at least {} characters",
    "minItems": "must hold at least {} items",
    "pattern": "must match the pattern {}",
    "oneOf": "must match exactly one of its allowed forms",
}


@dataclass(frozen=True)
class Refusal:
    """One refused field and why; ``field`` is a dotted path such as ``acceptance[0].argv``."""

    field: str
    reason: str


@dataclass(frozen=True)
class AcceptanceItem:
    """One acceptance item: a criterion, the allowlisted command and what proves it ran."""

    criterion: str
    argv: tuple[str, ...]
    expect: str
    expect_exit_code: int
    real_state_marker: str
    timeout_seconds: int


@dataclass(frozen=True)
class Declaration:
    """A validated story declaration."""

    story: str
    kind: str
    author: str
    pr: int
    freshness_window_hours: int | float
    stays_true_job: str
    openspec_change: str | None
    openspec_not_applicable: str | None
    live: bool
    acceptance: tuple[AcceptanceItem, ...]


@dataclass(frozen=True)
class LoadResult:
    """The outcome for one declaration file: the declaration, or the refusals, never both."""

    story: str
    path: Path
    declaration: Declaration | None
    refusals: tuple[Refusal, ...]

    @property
    def ok(self) -> bool:
        return self.declaration is not None


class _DuplicateKeyError(yaml.YAMLError):
    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key


class _Loader(yaml.SafeLoader):
    """``SafeLoader`` that refuses a key given twice in one mapping (the last would win)."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        seen: set[Any] = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            try:
                duplicate = key in seen
            except TypeError:  # an unhashable key: the base class refuses it by name
                break
            if duplicate:
                raise _DuplicateKeyError(_safe_name(key))
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


@functools.cache
def _schema() -> Mapping[str, Any]:
    loaded = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise TypeError(f"{SCHEMA_PATH.name} must hold a JSON object")
    return loaded


def load_schema() -> dict[str, Any]:
    """Return a copy of ``proof/closeout.schema.json``."""
    return copy.deepcopy(dict(_schema()))


def _safe_name(value: object) -> str:
    return redact_text(str(value))[:_MAX_FIELD_CHARS]


def _join(parts: Iterable[str | int]) -> str:
    out = ""
    for part in parts:
        if isinstance(part, int):
            out += f"[{part}]"
        else:
            out += f".{_safe_name(part)}" if out else _safe_name(part)
    return out


def _field_of(path: Iterable[str | int]) -> tuple[str, bool]:
    """Render a schema path; cut it after the first index that is not an ``acceptance`` item."""
    parts: list[str | int] = []
    truncated = False
    previous: str | int | None = None
    for part in path:
        if isinstance(part, int) and previous != "acceptance":
            truncated = True
            break
        parts.append(part)
        previous = part
    return _join(parts), truncated


def _refusals_for(error: ValidationError) -> list[Refusal]:
    base = list(error.absolute_path)
    schema = error.schema if isinstance(error.schema, dict) else {}
    if error.validator == "additionalProperties" and isinstance(error.instance, dict):
        known = schema.get("properties", {})
        return [
            Refusal(_join([*base, str(key)]), "is not a key the schema names")
            for key in error.instance
            if key not in known
        ]
    if error.validator == "required" and isinstance(error.instance, dict):
        return [
            Refusal(_join([*base, str(name)]), "is required")
            for name in schema.get("required", [])
            if name not in error.instance
        ]
    field, truncated = _field_of(base)
    template = _REASONS.get(str(error.validator))
    if template is None:
        reason = f"violates {error.validator}"
    elif error.validator == "const":
        reason = template.format(json.dumps(error.validator_value))
    else:
        reason = template.format(error.validator_value)
    if truncated:
        reason = f"an element {reason}"
    if field == "live":
        reason += " (live runs are not part of this change)"
    return [Refusal(field or "file", reason)]


def _schema_refusals(data: Mapping[str, Any]) -> list[Refusal]:
    validator = Draft202012Validator(dict(_schema()))
    errors = sorted(validator.iter_errors(data), key=lambda e: [str(p) for p in e.absolute_path])
    return [refusal for error in errors for refusal in _refusals_for(error)]


def _text_refusal(field: str, value: object) -> Refusal | None:
    if isinstance(value, str) and execute.scrub_text(value) != value:
        return Refusal(field, "holds a host path or text the output scrub would rewrite")
    return None


def _semantic_refusals(data: Mapping[str, Any], stem: str) -> list[Refusal]:
    found: list[Refusal] = []
    story = data.get("story")
    if isinstance(story, str) and story != stem:
        found.append(Refusal("story", "must equal the file name without its extension"))
    window = data.get("freshness_window_hours")
    if isinstance(window, float) and not math.isfinite(window):
        # NaN passes a numeric ``minimum`` and infinity cannot be added to a timestamp.
        found.append(Refusal("freshness_window_hours", "must be a finite number of hours"))
    items = data.get("acceptance")
    for index, item in enumerate(items if isinstance(items, list) else []):
        if not isinstance(item, dict):
            continue
        prefix = f"acceptance[{index}]"
        argv = item.get("argv")
        if isinstance(argv, list) and argv and all(isinstance(token, str) for token in argv):
            try:
                allowlist.match(argv)
            except allowlist.RefusalError as exc:
                found.append(Refusal(f"{prefix}.argv", _safe_name(execute.scrub_text(str(exc)))))
        for name in ("expect", "real_state_marker"):
            refusal = _text_refusal(f"{prefix}.{name}", item.get(name))
            if refusal is not None:
                found.append(refusal)
    return found


def _build(data: Mapping[str, Any]) -> Declaration:
    openspec = data["openspec"]
    window = data["freshness_window_hours"]
    if isinstance(window, float) and window.is_integer():
        window = int(window)
    return Declaration(
        story=data["story"],
        kind=data["kind"],
        author=data["author"],
        pr=data["pr"],
        freshness_window_hours=window,
        stays_true_job=data["stays_true_job"],
        openspec_change=openspec.get("change"),
        openspec_not_applicable=openspec.get("reason") if "change" not in openspec else None,
        live=data["live"],
        acceptance=tuple(
            AcceptanceItem(
                criterion=item["criterion"],
                argv=tuple(item["argv"]),
                expect=item["expect"],
                expect_exit_code=item["expect_exit_code"],
                real_state_marker=item["real_state_marker"],
                timeout_seconds=item["timeout_seconds"],
            )
            for item in data["acceptance"]
        ),
    )


def _parse(path: Path) -> tuple[Mapping[str, Any] | None, Refusal | None]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None, Refusal("file", "cannot be read as UTF-8 text")
    try:
        data = yaml.load(text, Loader=_Loader)
    except _DuplicateKeyError as exc:
        return None, Refusal(exc.key, "is given more than once")
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" near line {mark.line + 1}" if mark is not None else ""
        return None, Refusal("file", f"is not valid YAML{where}")
    if not isinstance(data, dict):
        return None, Refusal("file", "must hold a mapping of fields")
    return data, None


def load_declaration(path: Path) -> LoadResult:
    """Load one declaration file; never raises for a bad file."""
    stem = path.name.removesuffix(_STORY_FILE_SUFFIX)
    data, failure = _parse(path)
    if data is None:
        return LoadResult(stem, path, None, (failure,) if failure else ())
    refusals = _schema_refusals(data)
    for extra in _semantic_refusals(data, stem):
        if all(extra.field != known.field for known in refusals):
            refusals.append(extra)
    if refusals:
        return LoadResult(stem, path, None, tuple(refusals))
    return LoadResult(stem, path, _build(data), ())


def load_declarations(directory: Path) -> list[LoadResult]:
    """Load every ``<story>.yaml`` in ``directory``, in file-name order, one result each.

    A missing directory has no stories. One refused file never stops another.
    """
    if not directory.is_dir():
        return []
    files = sorted(p for p in directory.iterdir() if p.suffix == _STORY_FILE_SUFFIX and p.is_file())
    return [load_declaration(path) for path in files]


def canonical_command(argv: Iterable[str]) -> str:
    """``verdict`` followed by the shell-joined arguments; never an interpreter or a host path."""
    return "verdict " + shlex.join(list(argv))


def fingerprint(declaration: Declaration) -> str:
    """SHA-256 of the canonical JSON of the evidence-defining fields (spec Terms, D8).

    ``pr``, ``freshness_window_hours`` and, per item in order, ``criterion``, the canonical
    command, ``expect``, ``expect_exit_code`` and ``real_state_marker``. ``timeout_seconds``,
    ``author``, ``stays_true_job``, ``kind``, ``live`` and the openspec fields are outside it.
    """
    body = {
        "pr": declaration.pr,
        "freshness_window_hours": declaration.freshness_window_hours,
        "acceptance": [
            {
                "criterion": item.criterion,
                "command": canonical_command(item.argv),
                "expect": item.expect,
                "expect_exit_code": item.expect_exit_code,
                "real_state_marker": item.real_state_marker,
            }
            for item in declaration.acceptance
        ],
    }
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
