"""The closeout ledger: an append-only hash chain, and the one helper that writes (D7, D10).

``<home>/<story>/ledger.jsonl`` holds one JSON object per line: ``seq``, ``prev`` (the previous
entry's digest, ``GENESIS`` for the first), ``kind``, the step fields, and ``sha256`` over the
canonical JSON of everything else. An output file ``runs/<seq>-<step>.txt`` is written and
flushed before the entry that cites it; the append is the commit point, so a crash leaves an
orphan file that nothing cites and the next append of that ``seq`` overwrites. Replay verifies
the chain and every cited output digest and names the first bad ``seq``.

Entries here are validated data. What a kind means for a story's state belongs to the state
machine that replays them, not to this module.

``<home>`` is ``verdict_home() / "closeout"``. Every write in this module goes through
``write_file`` (or ``lock``, which opens its file through the same checks), which refuses an
absolute path, ``..``, and any path that resolves outside ``<home>``.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import stat
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from verdict.paths import verdict_home

GENESIS = "0" * 64
KINDS = ("merge", "first", "fresh", "skip", "reset", "draft", "withdraw")

_RESERVED = frozenset({"seq", "prev", "kind", "sha256", "output", "output_sha256"})
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
_LOCK_NAME = ".lock"
_LEDGER_NAME = "ledger.jsonl"
_DRAFT_EVIDENCE_DIR = "docs/proof/dod"  # draft.py builds the evidence file here


class EntryError(ValueError):
    """The story name, kind, step or fields given to ``append`` are not valid data."""


class PathRefusedError(ValueError):
    """A write (or read) path was absolute, held ``..``, or resolved outside the home."""


class LockHeldError(Exception):
    """Another invocation holds ``<home>/.lock``; the CLI maps this to exit 3."""


class LedgerCorruptError(Exception):
    """The chain or a cited output failed verification at ``seq`` (the first bad one)."""

    def __init__(self, story: str, seq: int, reason: str) -> None:
        super().__init__(f"ledger_corrupt: story {story!r} entry {seq}: {reason}")
        self.story = story
        self.seq = seq
        self.reason = reason


@dataclass(frozen=True)
class Entry:
    """One verified ledger entry. ``fields`` are the step fields, output citation included."""

    seq: int
    prev: str
    kind: str
    fields: dict[str, Any]
    sha256: str


# --- the write boundary (D10) -------------------------------------------------------------


def closeout_home() -> Path:
    """``<verdict_home()>/closeout``, unresolved."""
    return verdict_home() / "closeout"


def _parts(rel: str | Path) -> tuple[str, ...]:
    """The components of ``rel``; refuse an empty, NUL-holding, absolute or ``..`` path."""
    text = os.fspath(rel)
    if not text or "\0" in text:
        raise PathRefusedError(f"refused path {text!r}: empty or holds a NUL")
    relative = Path(text)
    if relative.is_absolute():
        raise PathRefusedError(f"refused path {text!r}: absolute")
    if ".." in relative.parts:
        raise PathRefusedError(f"refused path {text!r}: holds '..'")
    if not relative.parts:
        raise PathRefusedError(f"refused path {text!r}: names the home itself")
    return relative.parts


def _open_dir(name: str, dir_fd: int | None = None) -> int:
    """Open a directory without following a symlink; a link or a non-directory is refused."""
    try:
        return os.open(
            name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd
        )
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise PathRefusedError(f"refused path {name!r}: a link or not a directory") from exc
        raise


@contextlib.contextmanager
def _directory(parts: tuple[str, ...], *, create: bool) -> Iterator[int]:
    """Yield a descriptor for the directory ``parts`` under the closeout home.

    The home is opened once (its own path may hold links, as ``/tmp`` or ``/home`` do); every
    component below it is opened relative to the descriptor before it with ``O_NOFOLLOW``, so a
    directory swapped for a symlink after any earlier look cannot lead out of the home.
    Missing directories are made (mode 0700) when ``create``; otherwise ``FileNotFoundError``.
    """
    base = closeout_home()
    if create:
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = _open_dir(os.fspath(base.resolve()))
    try:
        for name in parts:
            try:
                nxt = _open_dir(name, fd)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(name, 0o700, dir_fd=fd)
                nxt = _open_dir(name, fd)
            os.close(fd)
            fd = nxt
        yield fd
    finally:
        os.close(fd)


def _open_checked(rel: str | Path, flags: int, *, create: bool = True) -> int:
    """Open ``rel`` under the home and return a descriptor for a regular file.

    Never follows a symlink, never blocks on a FIFO, and refuses a file with other hard links
    when it is opened for writing (the caller truncates, after this check, on the descriptor).
    """
    parts = _parts(rel)
    with _directory(parts[:-1], create=create) as parent:
        try:
            fd = os.open(
                parts[-1],
                flags | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                0o600,
                dir_fd=parent,
            )
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENXIO, errno.EISDIR):
                raise PathRefusedError(
                    f"refused path {os.fspath(rel)!r}: not a regular file"
                ) from exc
            raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise PathRefusedError(f"refused path {os.fspath(rel)!r}: not a regular file")
        if info.st_nlink > 1 and flags & (os.O_WRONLY | os.O_RDWR):
            raise PathRefusedError(f"refused path {os.fspath(rel)!r}: has other hard links")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _display(rel: str | Path) -> Path:
    return closeout_home().resolve().joinpath(*_parts(rel))


def write_file(rel: str | Path, data: bytes, *, append: bool = False) -> Path:
    """Write ``data`` to ``rel`` under the closeout home, flushed to disk; return the path.

    ``append`` adds to the file (one ``write`` on an ``O_APPEND`` descriptor); otherwise the
    file is created or truncated, after the descriptor is known to be a lone regular file.
    """
    fd = _open_checked(rel, os.O_WRONLY | os.O_CREAT | (os.O_APPEND if append else 0))
    try:
        if not append:
            os.ftruncate(fd, 0)
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
        os.fsync(fd)
    finally:
        os.close(fd)
    return _display(rel)


@contextlib.contextmanager
def lock() -> Iterator[None]:
    """Hold a non-blocking exclusive ``flock`` on ``<home>/.lock``.

    Raises ``LockHeldError`` at once when another invocation holds it.
    """
    fd = _open_checked(_LOCK_NAME, os.O_RDWR | os.O_CREAT)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise LockHeldError("another closeout invocation holds the lock") from exc
        yield
    finally:
        os.close(fd)  # closing the descriptor releases the lock


# --- entries ------------------------------------------------------------------------------


def _canonical(body: dict[str, Any]) -> str:
    return json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(body: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()


def _check_name(label: str, value: object) -> str:
    if not isinstance(value, str) or not _NAME.match(value):
        raise EntryError(f"{label} {value!r} is not a plain name")
    return value


def _check_json(value: object, where: str) -> None:
    """Accept only what survives a JSON round trip unchanged: str keys, finite numbers, lists."""
    if value is None or isinstance(value, (bool, int, str)):
        return
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise EntryError(f"{where} is not a finite number")
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _check_json(item, f"{where}[{index}]")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise EntryError(f"{where} has a non-string key {key!r}")
            _check_json(item, f"{where}.{key}")
        return
    raise EntryError(f"{where} is a {type(value).__name__}, not JSON data")


def _output_rel(story: str, seq: int, step: str) -> str:
    return f"{story}/runs/{seq}-{step}.txt"


def append(story: str, kind: str, fields: dict[str, Any], *, output: bytes | None = None) -> Entry:
    """Append one entry to ``story``'s ledger after verifying what is already there.

    With ``output``, ``runs/<seq>-<step>.txt`` is written and flushed first and the entry cites
    it (``output`` path and ``output_sha256``); the append of the entry is the commit point.
    Nothing is written when the arguments are invalid or the existing chain is corrupt.
    """
    _check_name("story", story)
    if kind not in KINDS:
        raise EntryError(f"kind {kind!r} is not one of {', '.join(KINDS)}")
    clash = sorted(_RESERVED & fields.keys())
    if clash:
        raise EntryError(f"fields use reserved names: {', '.join(clash)}")
    _check_json(fields, "fields")
    if "step" in fields:
        _check_name("step", fields["step"])
    if output is not None and "step" not in fields:
        raise EntryError("an entry with output needs a step")

    existing = replay(story)
    seq = len(existing) + 1
    body: dict[str, Any] = {
        "seq": seq,
        "prev": existing[-1].sha256 if existing else GENESIS,
        "kind": kind,
        **fields,
    }
    if output is not None:
        rel = _output_rel(story, seq, fields["step"])
        write_file(rel, output)
        body["output"] = rel.removeprefix(f"{story}/")
        body["output_sha256"] = hashlib.sha256(output).hexdigest()
    digest = _digest(body)
    line = _canonical({**body, "sha256": digest}) + "\n"
    write_file(f"{story}/{_LEDGER_NAME}", line.encode("utf-8"), append=True)
    return _entry(body, digest)


def _entry(body: dict[str, Any], digest: str) -> Entry:
    fields = {k: v for k, v in body.items() if k not in ("seq", "prev", "kind")}
    return Entry(
        seq=body["seq"], prev=body["prev"], kind=body["kind"], fields=fields, sha256=digest
    )


# --- replay -------------------------------------------------------------------------------


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key!r}")
        result[key] = value
    return result


def _reject_constant(name: str) -> Any:
    raise ValueError(f"non-finite number {name}")


def replay(story: str) -> list[Entry]:
    """Return ``story``'s entries after verifying the chain and every cited output.

    An unstarted story replays as ``[]``. Raises ``LedgerCorruptError`` naming the first bad
    ``seq``. Output files that no entry cites are never looked at.
    """
    _check_name("story", story)
    try:
        raw = read_file(f"{story}/{_LEDGER_NAME}")
    except FileNotFoundError:
        return []
    except (PathRefusedError, OSError) as exc:
        # An unsafe or unreadable ledger is that story's corruption, not a crash of the run.
        raise LedgerCorruptError(story, 1, f"ledger is not readable safely ({exc})") from exc
    chunks = raw.split(b"\n")
    if chunks.pop() != b"":
        raise LedgerCorruptError(story, len(chunks) + 1, "last line is not newline-terminated")

    entries: list[Entry] = []
    prev = GENESIS
    for seq, chunk in enumerate(chunks, start=1):
        entry = _verify_line(story, seq, chunk, prev)
        entries.append(entry)
        prev = entry.sha256
    return entries


def _verify_line(story: str, seq: int, chunk: bytes, prev: str) -> Entry:
    def bad(reason: str) -> LedgerCorruptError:
        return LedgerCorruptError(story, seq, reason)

    try:
        parsed = json.loads(
            chunk.decode("utf-8"), object_pairs_hook=_object, parse_constant=_reject_constant
        )
    except ValueError as exc:  # includes UnicodeDecodeError and JSONDecodeError
        raise bad(f"unreadable line ({exc})") from exc
    if not isinstance(parsed, dict):
        raise bad("line is not an object")
    body: dict[str, Any] = dict(parsed)
    claimed = body.pop("sha256", None)
    if type(body.get("seq")) is not int or body["seq"] != seq:
        raise bad(f"seq is {body.get('seq')!r}, expected {seq}")
    if body.get("prev") != prev:
        raise bad("prev does not match the previous entry's digest")
    if body.get("kind") not in KINDS:
        raise bad(f"unknown kind {body.get('kind')!r}")
    if not isinstance(claimed, str) or claimed != _digest(body):
        raise bad("sha256 does not match the entry")
    _verify_output(story, seq, body, bad)
    _verify_required_output(story, seq, body, bad)
    _verify_on_main_marker(story, seq, body, bad)
    _verify_draft_evidence(story, seq, body, bad)
    return _entry(body, claimed)


def _verify_output(
    story: str, seq: int, body: dict[str, Any], bad: Callable[[str], LedgerCorruptError]
) -> None:
    cited = body.get("output")
    if cited is None:
        if "output_sha256" in body:
            raise bad("output_sha256 without output")
        return
    step = body.get("step")
    if not isinstance(step, str) or cited != f"runs/{seq}-{step}.txt":
        raise bad(f"output {cited!r} is not runs/<seq>-<step>.txt")
    actual = _cited_digest(story, [cited], f"output file {cited}", bad)
    if actual != body.get("output_sha256"):
        raise bad(f"output file {cited} does not match its digest")


def _cited_digest(
    story: str, rels: list[str], what: str, bad: Callable[[str], LedgerCorruptError]
) -> str:
    """The sha256 of the first of ``rels`` (under ``story``) that exists, else a corrupt ledger."""
    for rel in rels:
        try:
            return hashlib.sha256(read_file(f"{story}/{rel}")).hexdigest()
        except FileNotFoundError:
            continue
        except (PathRefusedError, OSError) as exc:
            raise bad(f"{what} is not readable safely ({exc})") from exc
    raise bad(f"{what} is missing")


def _verify_required_output(
    story: str, seq: int, body: dict[str, Any], bad: Callable[[str], LedgerCorruptError]
) -> None:
    """An ``on_main`` entry's ``required_output`` is the file at its fixed path, intact."""
    cited = body.get("required_output")
    if cited is None:
        return
    expected = f"runs/{seq}-on_main-required.txt"
    digest = cited.get("sha256") if isinstance(cited, dict) else None
    if not isinstance(digest, str) or cited.get("path") != expected:
        raise bad(f"required_output must cite {expected} with a sha256")
    actual = _cited_digest(story, [expected], f"required_output file {expected}", bad)
    if actual != digest:
        raise bad(f"required_output file {expected} does not match its digest")


def _verify_on_main_marker(
    story: str, seq: int, body: dict[str, Any], bad: Callable[[str], LedgerCorruptError]
) -> None:
    """An ``on_main`` step recorded as passed has its marker in the scrubbed output it stored."""
    marker = body.get("marker")
    if body.get("step") != "on_main" or body.get("kind") == "skip" or not marker:
        return
    if body.get("failed") is not None or body.get("pending") is not False:
        return
    try:
        text = read_file(_output_rel(story, seq, "on_main")).decode("utf-8", errors="replace")
    except (OSError, PathRefusedError):  # _verify_output names an unreadable output
        text = ""
    if not isinstance(marker, str) or marker not in text:
        raise bad("on_main marker is not in the output stored for the step")


def _verify_draft_evidence(
    story: str, seq: int, body: dict[str, Any], bad: Callable[[str], LedgerCorruptError]
) -> None:
    """A ``draft`` entry's evidence is intact at its own location (``withdrawn/<seq>`` first).

    A newer ``draft/`` (a later offer, or an interrupted build) is never held against it.
    """
    if body.get("kind") != "draft":
        return
    cited = body.get("evidence")
    expected = f"draft/{_DRAFT_EVIDENCE_DIR}/{story}.json"
    if cited != expected or not isinstance(body.get("evidence_sha256"), str):
        raise bad(f"draft evidence must cite {expected} with an evidence_sha256")
    moved = f"withdrawn/{seq}/{expected.removeprefix('draft/')}"
    actual = _cited_digest(story, [moved, expected], f"draft evidence {expected}", bad)
    if actual != body["evidence_sha256"]:
        raise bad(f"draft evidence {expected} does not match its evidence_sha256")


def read_file(rel: str | Path) -> bytes:
    """The bytes of ``rel`` under the closeout home (a link, FIFO or directory is refused)."""
    fd = _open_checked(rel, os.O_RDONLY, create=False)
    with os.fdopen(fd, "rb") as handle:
        return handle.read()


def exists(rel: str | Path) -> bool:
    """Whether ``rel`` exists under the closeout home; a symlink anywhere on it is refused."""
    parts = _parts(rel)
    try:
        with _directory(parts[:-1], create=False) as parent:
            info = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(info.st_mode):
        raise PathRefusedError(f"refused path {os.fspath(rel)!r}: a symbolic link")
    return True


def move_dir(src: str | Path, dst: str | Path) -> Path:
    """Move the directory ``src`` to a new ``dst``, both under the closeout home; return ``dst``.

    ``dst`` must not exist, so a move never merges into or overwrites anything. Both parents
    are pinned descriptors and the move is one ``renameat``, so it either happened or did not.
    """
    src_parts, dst_parts = _parts(src), _parts(dst)
    with (
        _directory(src_parts[:-1], create=False) as src_parent,
        _directory(dst_parts[:-1], create=True) as dst_parent,
    ):
        try:
            info = os.stat(src_parts[-1], dir_fd=src_parent, follow_symlinks=False)
        except FileNotFoundError:
            info = None
        if info is None or not stat.S_ISDIR(info.st_mode):
            raise PathRefusedError(f"refused move {os.fspath(src)!r}: not a directory")
        try:
            os.stat(dst_parts[-1], dir_fd=dst_parent, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise PathRefusedError(f"refused move to {os.fspath(dst)!r}: already exists")
        os.rename(src_parts[-1], dst_parts[-1], src_dir_fd=src_parent, dst_dir_fd=dst_parent)
    return _display(dst)
