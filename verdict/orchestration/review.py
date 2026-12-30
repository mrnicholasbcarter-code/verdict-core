"""Independent OpenCodeReview: independent, fail-closed semantic review via OpenCodeReview (``ocr``).

``OpenCodeReviewer`` runs Alibaba's ``open-code-review`` CLI (v1.12.x) as an
independent semantic review gate that implements the :class:`Reviewer` protocol
from :mod:`verdict.orchestration.contracts`.

Independence and fail-closed behaviour are the whole point:

* The reviewer model is selected fresh, with the implementers' routes/families
  excluded, so the review is never done by a model that wrote the code.
* The gate never returns ``PASS`` unless the review really ran and is clean. A
  non-zero exit, timeout, missing/unparseable output, or an "every item failed"
  run all become ``ERROR`` (never ``PASS``).

The user's global ``ocr`` config is never mutated: the CLI stores config under
``$HOME/.opencodereview/config.json``, so each run gets an isolated ``HOME``
inside ``out_dir`` that is populated with a temporary provider config (including
the API key) and deleted afterwards. The API key is read from an environment
variable at runtime and never written into the repo, argv, or logs.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol, cast

from verdict.credentials_store import resolve_gateway_key
from verdict.orchestration.contracts import (
    FailureClassification,
    ModelSelector,
    ReviewFinding,
    ReviewResult,
    TaskRequirements,
    dispatch_blocker,
    require_launchable,
)
from verdict.orchestration.controller_operations import (
    OwnershipError,
    executor_timeout_within,
    owned_worker_command,
)
from verdict.orchestration.deliver_publish import run_command
from verdict.orchestration.eligibility import _OPAQUE_PREFIXES
from verdict.orchestration.health_cache import default_cache_path
from verdict.orchestration.provider_catalog import aliased_pools_for
from verdict.orchestration.worker_isolation import (
    IsolationError,
    authorize_command,
    authorize_write,
    isolate_worker_env,
    write_isolated,
)
from verdict.story_lifecycle.review_coverage import _is_sha40, _read_confined_bounded

__all__ = [
    "REVIEW_BUDGET_CEILING",
    "REVIEW_BUDGET_FLOOR",
    "OcrRun",
    "OcrRunner",
    "OpenCodeReviewer",
    "make_subprocess_runner",
]

# ---------------------------------------------------------------------------
# Token-budget constants and helpers
# ---------------------------------------------------------------------------

#: Minimum OCR token budget; matches the original hard-coded value.
REVIEW_BUDGET_FLOOR: int = 400_000

#: Hard ceiling on the OCR token budget.  Set to comfortably cover real-world
#: diffs where a reviewer needs ~4 M tokens for 200 KB of changed content.
REVIEW_BUDGET_CEILING: int = 4_000_000
_AUTHOR_CONCLUSION_FIELD = re.compile(
    r"(?i)^\s*(?:author[_ -]?(?:conclusion|summary)|conclusion_by_author)\s*:"
)


def _filter_author_conclusions(background: str) -> str:
    """Remove author-produced conclusions before they reach the independent reviewer."""
    if not isinstance(background, str):
        raise TypeError("review background must be text")
    kept: list[str] = []
    skipping_continuation = False
    for line in background.splitlines():
        if _AUTHOR_CONCLUSION_FIELD.match(line):
            skipping_continuation = True
            continue
        if skipping_continuation and (not line.strip() or line[:1].isspace()):
            continue
        skipping_continuation = False
        kept.append(line)
    return "\n".join(kept)


# Scaling factor: total_changed_bytes * _BUDGET_BYTES_TO_TOKENS = estimated
# token budget.  Calibrated from live run 20261120T054320Z: 4 files totalling
# ~200 KB of diff content; reviewer consumed 437 k tokens against a 400 k
# ceiling, failing 2 of 4 items.  The same reviewer requires approximately 4 M
# tokens for diffs of this size.  Factor of 20 gives:
#   20 KB → 400 k (floor),  50 KB → 1 M,  200 KB → 4 M (ceiling).
_BUDGET_BYTES_TO_TOKENS: int = 20


def _changed_file_total_bytes(
    *, repo: Path, base_ref: str, head_ref: str, differ: DiffLister
) -> int:
    """Sum the byte sizes of all files changed between ``base_ref`` and ``head_ref``.

    Returns 0 on any error so callers fall back to the floor budget.
    Deleted files raise ``OSError`` on stat and are silently skipped.
    """
    try:
        changed = differ(repo=repo, base_ref=base_ref, head_ref=head_ref)
    except (OSError, subprocess.SubprocessError, ValueError):
        return 0
    total = 0
    for raw in changed:
        path = raw.replace("\\", "/").strip()
        if not path:
            continue
        with contextlib.suppress(OSError):
            total += (repo / path).stat().st_size
    return total


def _scaled_token_budget(total_bytes: int, *, floor: int, ceiling: int) -> int:
    """Scale an OCR token budget from total changed-file bytes.

    Formula: ``max(floor, min(ceiling, total_bytes * _BUDGET_BYTES_TO_TOKENS))``.

    At 50 KB of changes the result is 1 M; at 200 KB the ceiling (4 M) applies.
    """
    estimated = total_bytes * _BUDGET_BYTES_TO_TOKENS
    return max(floor, min(ceiling, estimated))


# OCR severity vocabulary -> Verdict's normalized ladder.
_SEVERITY_MAP: Mapping[str, str] = {
    "critical": "critical",
    "blocker": "critical",
    "fatal": "critical",
    "high": "high",
    "error": "high",
    "major": "high",
    "medium": "medium",
    "moderate": "medium",
    "warning": "medium",
    "warn": "medium",
    "low": "low",
    "minor": "low",
    "info": "info",
    "informational": "info",
    "note": "info",
    "notice": "info",
    "suggestion": "info",
}
_VALID_SEVERITY = frozenset({"critical", "high", "medium", "low", "info"})


def _normalize_severity(raw: object) -> str:
    text = str(raw or "").strip().lower()
    return _SEVERITY_MAP.get(text, "info")


@dataclass(frozen=True)
class OcrRun:
    """Terminal result of one ``ocr`` subprocess invocation."""

    exit_code: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    # BOD-224: killed because it made no progress (no output) for the idle window.
    idle_timed_out: bool = False


class OcrRunner(Protocol):
    """Runs one ``ocr`` argv to a terminal :class:`OcrRun`.

    Implementations must never raise for process/transport failures and must
    enforce ``timeout`` themselves (returning ``timed_out=True`` on expiry).
    ``env`` carries the isolated ``HOME`` and must be applied to the child.
    Some runners also accept an optional ``stop_event`` keyword for cooperative
    cancellation and cleanup before the caller reports a terminal failure.
    """

    def __call__(
        self, argv: Sequence[str], *, env: Mapping[str, str], timeout: float
    ) -> OcrRun: ...


_RUNNER_SETTLE_SECONDS = 2.0


def make_subprocess_runner(idle_seconds: float | None = None) -> OcrRunner:
    """``ocr`` child-process runner with a hard timeout and an optional idle timeout.

    Progress is any new stdout/stderr bytes or growth of the ``--output`` file.
    When nothing progresses for ``idle_seconds`` the whole process group is
    killed and the run is reported as ``idle_timed_out`` (BOD-224), so a hung
    reviewer is replaced long before the hard timeout.
    """

    def run(
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        timeout: float,
        stop_event: threading.Event | None = None,
    ) -> OcrRun:
        return _run_with_watchdog(
            argv, env=env, timeout=timeout, idle_seconds=idle_seconds, stop_event=stop_event
        )

    return run


def _run_with_watchdog(
    argv: Sequence[str],
    *,
    env: Mapping[str, str],
    timeout: float,
    idle_seconds: float | None,
    stop_event: threading.Event | None = None,
) -> OcrRun:
    import signal

    environment = isolate_worker_env("reviewer", {**os.environ, **dict(env)})
    try:
        argv = owned_worker_command(list(argv), environment)
    except OwnershipError as exc:
        return OcrRun(exit_code=125, stderr=f"owned worker launch refused: {exc}")
    output_path = Path(argv[argv.index("--output") + 1]) if "--output" in argv else None
    try:
        proc = subprocess.Popen(
            argv,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except (OSError, ValueError) as exc:
        return OcrRun(exit_code=127, stderr=str(exc))

    chunks: dict[str, list[bytes]] = {"stdout": [], "stderr": []}
    last_activity = [time.monotonic()]

    def pump(name: str, stream: Any) -> None:
        for chunk in iter(lambda: stream.read1(4096), b""):
            chunks[name].append(chunk)
            last_activity[0] = time.monotonic()

    readers = [
        threading.Thread(target=pump, args=(name, stream), daemon=True)
        for name, stream in (("stdout", proc.stdout), ("stderr", proc.stderr))
    ]
    for reader in readers:
        reader.start()

    started = time.monotonic()
    output_size = -1
    reason = ""
    while proc.poll() is None:
        now = time.monotonic()
        if output_path is not None:
            try:
                size = output_path.stat().st_size
            except OSError:
                size = -1
            if size != output_size:
                output_size = size
                if size >= 0:
                    last_activity[0] = now
        if now - started >= timeout:
            reason = "timeout"
            break
        if idle_seconds is not None and now - last_activity[0] >= idle_seconds:
            reason = "idle"
            break
        if stop_event is not None and stop_event.is_set():
            reason = "cancelled"
            break
        time.sleep(0.05)
    if reason:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()
    proc.wait()
    for reader in readers:
        reader.join(timeout=2)
    stdout = b"".join(chunks["stdout"]).decode("utf-8", "replace")
    stderr = b"".join(chunks["stderr"]).decode("utf-8", "replace")
    if reason:
        if reason == "cancelled" and not stderr:
            stderr = "ocr review stopped after cancellation"
        return OcrRun(
            exit_code=124,
            stdout=stdout,
            stderr=stderr,
            timed_out=reason == "timeout",
            idle_timed_out=reason == "idle",
        )
    return OcrRun(exit_code=proc.returncode or 0, stdout=stdout, stderr=stderr)


def _call_accepts_keyword(callable_obj: Callable[..., object], keyword: str) -> bool:
    try:
        parameters = inspect.signature(callable_obj).parameters
    except (TypeError, ValueError):
        return False
    return keyword in parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
    )


async def _select_bounded(
    select: Callable[..., tuple[Any, tuple[Any, ...]]],
    requirements: TaskRequirements,
    *,
    now: datetime,
    timeout_seconds: float,
) -> tuple[Any | None, tuple[Any, ...]] | None:
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(select, requirements, now=now), timeout_seconds
        )
    except asyncio.TimeoutError:
        return None


async def _run_runner_bounded(
    runner: OcrRunner, argv: Sequence[str], *, env: Mapping[str, str], timeout_seconds: float
) -> OcrRun:
    runner_timeout = executor_timeout_within(timeout_seconds) if timeout_seconds > 0 else 0.0
    runner_timeout = max(0.0, runner_timeout)
    settle_budget = max(0.0, timeout_seconds - runner_timeout)
    stop_event = threading.Event()
    accepts_stop_event = _call_accepts_keyword(cast(Callable[..., object], runner), "stop_event")

    def call_runner() -> OcrRun:
        if accepts_stop_event:
            return cast(Callable[..., OcrRun], runner)(
                argv, env=env, timeout=runner_timeout, stop_event=stop_event
            )
        return runner(argv, env=env, timeout=runner_timeout)

    task = asyncio.create_task(asyncio.to_thread(call_runner))

    async def request_stop_and_wait(*, preserve_provider_timeout: bool) -> OcrRun:
        stop_event.set()
        cleanup_wait = min(_RUNNER_SETTLE_SECONDS, settle_budget)
        try:
            run = await asyncio.wait_for(asyncio.shield(task), cleanup_wait)
        except asyncio.TimeoutError:
            return OcrRun(exit_code=124, stderr="ocr review cleanup UNKNOWN after cancellation")
        if preserve_provider_timeout and run.timed_out and "stopped" not in run.stderr.lower():
            return run
        return OcrRun(
            exit_code=run.exit_code,
            stdout=run.stdout,
            stderr="ocr review stopped after cancellation",
            timed_out=False,
            idle_timed_out=run.idle_timed_out,
        )

    try:
        return await asyncio.wait_for(asyncio.shield(task), runner_timeout)
    except asyncio.TimeoutError:
        return await request_stop_and_wait(preserve_provider_timeout=True)
    except asyncio.CancelledError:
        return await request_stop_and_wait(preserve_provider_timeout=False)


_subprocess_runner = make_subprocess_runner()


# OCR v1.12.9 ``default_path`` drops ordinary test files unless ``--rule``
# ``include`` names them. Broad recursive test globs also re-admit
# fixture/testdata/generated paths that OCR otherwise keeps out, so production
# must include only the *exact* changed paths that look like ordinary tests and
# are not under those protected directories. Include stays additive; omit
# ``exclude`` so custom/security excludes still merge with OCR defaults.
_OCR_PROTECTED_PATH_PARTS: frozenset[str] = frozenset(
    {"fixtures", "testdata", "generated", "__fixtures__"}
)

# Characters OCR's path matcher treats as glob/pattern syntax. A name
# containing any of these cannot be emitted as a literal, individually
# representable rule and must block the review before spawn.
_OCR_GLOB_METACHARS: frozenset[str] = frozenset("*?[]")

# Basename / path heuristics mirroring OCR's ordinary test default_path set,
# without duplicating OCR's full policy list as recursive globs.
_OCR_ORDINARY_TEST_BASENAME_SUFFIXES: tuple[str, ...] = (
    "_test.py",
    "_test.go",
    "_test.rs",
    "_test.zig",
    "Test.java",
    "Tests.java",
    "Test.swift",
    "Tests.swift",
    "_spec.rb",
    "Spec.hs",
    "Spec.lhs",
    "Test.fs",
)

_OCR_ORDINARY_TEST_DOT_SUFFIXES: tuple[str, ...] = (
    ".test.js",
    ".test.jsx",
    ".test.ts",
    ".test.tsx",
    ".spec.js",
    ".spec.jsx",
    ".spec.ts",
    ".spec.tsx",
    ".test.ets",
)


def _posix_path_parts(path: str) -> tuple[str, ...]:
    return tuple(part for part in path.replace("\\", "/").split("/") if part and part != ".")


def _is_ocr_protected_path(path: str) -> bool:
    """True when a changed path sits under OCR-protected fixture/testdata/generated dirs.

    Components are split on literal ``/`` only; backslash is never normalized,
    so a literal backslash name cannot masquerade as a protected segment.
    """
    parts = {part.lower() for part in path.split("/") if part and part != "."}
    return bool(parts & {p.lower() for p in _OCR_PROTECTED_PATH_PARTS})


def _looks_like_ordinary_ocr_test_path(path: str) -> bool:
    """Heuristic for ordinary tests OCR would drop via default_path.

    Intentionally narrower than OCR's full default_path list: only common
    test naming that we need to re-include for changed files. Protected
    directories are rejected separately.
    """
    if _is_ocr_protected_path(path):
        return False
    norm = path.replace("\\", "/").strip().rstrip("/")
    name = norm.rsplit("/", 1)[-1]
    # Directory-only / empty basename entries are not include targets.
    if not name or "." not in name:
        return False
    if name.startswith("test_") and name.endswith(".py"):
        return True
    if any(name.endswith(suffix) for suffix in _OCR_ORDINARY_TEST_BASENAME_SUFFIXES):
        return True
    if any(name.endswith(suffix) for suffix in _OCR_ORDINARY_TEST_DOT_SUFFIXES):
        return True
    parts = _posix_path_parts(norm)
    lower_parts = {p.lower() for p in parts}
    # ``__tests__/`` trees are ordinary JS/TS tests unless under fixtures/…
    if "__tests__" in lower_parts:
        return True
    # ``src/test/java`` / ``src/test`` Kotlin layouts
    return bool(
        "src" in lower_parts and "test" in lower_parts and name.endswith((".java", ".kt", ".kts"))
    )


def _looks_like_ocr_document_path(path: str) -> bool:
    """Ordinary file with a nonempty stem and final suffix ``.md`` or ``.txt``.

    Case-sensitive on the suffix: ``.mdx``, ``.rst``, ``.txt.bak`` and an
    extensionless ``README`` do not qualify. The original repo-relative
    spelling is preserved; only the suffix check is case-sensitive lowercase.
    """
    # Literal ``/`` basename only: never rewrite backslashes into separators,
    # so an intended document name is classified exactly as given and any
    # separator syntax is left to the representability guard (not silently
    # reclassified into a different document).
    norm = path.strip().rstrip("/")
    name = norm.rsplit("/", 1)[-1]
    if not name or "." not in name:
        return False
    stem, _, suffix = name.rpartition(".")
    if not stem:
        return False
    return suffix in ("md", "txt")


def _is_ocr_representable_name(path: str) -> bool:
    """True when ``path`` is a literal, individually representable OCR rule name.

    Unrepresentable names block the review before spawn: glob/pattern
    metacharacters, absolute or traversing paths, directory patterns, raw
    control characters, matcher-normalized leading/trailing whitespace, and
    non-UTF-8/surrogate-escaped bytes. Interior spaces and valid UTF-8 names
    are representable.
    """
    if not path:
        return False
    # Matcher normalizes leading/trailing whitespace away; not exact.
    if path.strip() != path:
        return False
    if path.startswith("/"):
        return False
    if "\\" in path:
        # A raw backslash is path-separator syntax, not a literal name; reject
        # rather than rewriting it into a different path.
        return False
    for part in path.split("/"):
        if part in ("", ".", ".."):
            return False
        if any(ch in part for ch in _OCR_GLOB_METACHARS):
            return False
        # Raw control characters (interior spaces are allowed).
        if any(ord(ch) < 0x20 for ch in part):
            return False
        # Surrogate-escaped undecodable filename bytes.
        if any(0xD800 <= ord(ch) <= 0xDFFF for ch in part):
            return False
    return True


def _changed_ocr_include_paths(
    *, repo: Path, base_ref: str, head_ref: str, differ: DiffLister
) -> list[str]:
    """Exact changed paths that should be OCR ``include`` entries.

    Only names from the reviewed ``base_ref..head_ref`` diff, in first-seen
    order, deduplicated by exact path. No tree scan or task-derived paths.
    ``_is_ocr_protected_path`` is checked before either allowance. Otherwise an
    ordinary test path or an ordinary document (nonempty stem, final suffix
    ``.md`` or ``.txt``) is admitted, preserving its original spelling.
    """
    selected: list[str] = []
    seen: set[str] = set()
    try:
        changed = differ(repo=repo, base_ref=base_ref, head_ref=head_ref)
    except (OSError, subprocess.SubprocessError, ValueError):
        # Lookup failure: keep review running with an empty include; invent no names.
        return []
    for path in changed:
        if not path or path in seen:
            continue
        seen.add(path)
        if _is_ocr_protected_path(path):
            continue
        if _looks_like_ordinary_ocr_test_path(path) or _looks_like_ocr_document_path(path):
            selected.append(path)
    return selected


def _write_ocr_changed_test_include_rule(directory: Path, include_paths: Sequence[str]) -> Path:
    """Write an ephemeral OCR ``--rule`` with exact changed-test includes.

    Lives under the review ``out_dir`` (same lifecycle as ``ocr-raw.json``) and
    never touches ``~/.opencodereview``. No ``exclude`` key: OCR merges custom
    excludes itself; we only add the needed includes.
    """
    directory.mkdir(parents=True, exist_ok=True)
    path = authorize_write(
        "reviewer",
        directory / "verdict-ocr-changed-test-include.json",
        output_dir=directory.resolve(),
    )
    payload: dict[str, object] = {"include": list(include_paths)}
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def _review_head(repo: Path, ref: str) -> str:
    if not _is_sha40(ref):
        return ""
    result = run_command(["git", "rev-parse", "--verify", f"{ref}^{{commit}}"], repo)
    return result.stdout.strip() if result.returncode == 0 else ""


class OpenCodeReviewer:
    """Independent, fail-closed semantic reviewer backed by the ``ocr`` CLI."""

    _REVIEWER_PREFIX = "open-code-review"
    _PROVIDER = "verdict-omniroute"

    def __init__(
        self,
        selector: ModelSelector,
        *,
        ocr_bin: str = "ocr",
        gateway_url: str = "http://127.0.0.1:20128/v1",
        api_key_env: str = "VERDICT_OMNIROUTE_API_KEY",
        effort: str = "low",
        timeout_seconds: float = 900,
        token_budget: int | None = None,
        token_budget_source: str = "",
        max_reviewer_attempts: int = 3,
        out_dir: Path,
        runner: OcrRunner | None = None,
        idle_timeout_seconds: float | None = 300,
        differ: DiffLister | None = None,
    ) -> None:
        self._selector = selector
        self._ocr_bin = ocr_bin
        self._gateway_url = gateway_url
        self._api_key_env = api_key_env
        self._effort = effort
        self._timeout_seconds = float(timeout_seconds)
        self._cache = default_cache_path()
        if token_budget is not None:
            budget_int = int(token_budget)
            if budget_int < 1:
                raise ValueError(f"token_budget must be a positive integer; got {budget_int}")
            if budget_int > REVIEW_BUDGET_CEILING:
                raise ValueError(
                    f"token_budget {budget_int} exceeds ceiling {REVIEW_BUDGET_CEILING}"
                )
            self._token_budget_override: int | None = budget_int
        else:
            self._token_budget_override = None
        self._token_budget_source: str = token_budget_source
        self._max_reviewer_attempts = max(1, int(max_reviewer_attempts))
        self._out_dir = Path(out_dir)
        self._idle_timeout_seconds = idle_timeout_seconds
        self._runner: OcrRunner = runner or make_subprocess_runner(idle_timeout_seconds)
        self._differ: DiffLister = differ or _git_diff_names

    async def review(
        self,
        *,
        repo: Path,
        base_ref: str,
        head_ref: str,
        background: str,
        exclude_routes: frozenset[str],
        exclude_families: frozenset[str],
        timeout_seconds: float | None = None,
    ) -> ReviewResult:
        background = _filter_author_conclusions(background)
        now = datetime.now(timezone.utc)
        budget = self._timeout_seconds
        if timeout_seconds is not None:
            budget = min(budget, executor_timeout_within(float(timeout_seconds)))
        review_deadline = time.monotonic() + budget
        requirements = TaskRequirements(
            required_capabilities=frozenset({"tools"}),
            coding=True,
            reasoning=True,
            frontier_worthy=True,
            exclude_routes=exclude_routes,
            exclude_families=exclude_families | aliased_pools_for(exclude_routes),
            role_ordering="strongest_first",
            arena_role="reviewer",
        )
        tried: set[str] = set()
        last: ReviewResult | None = None
        attempts: list[dict[str, object]] = []
        lost_retried = False
        for _attempt in range(self._max_reviewer_attempts):
            started = time.monotonic()
            remaining = review_deadline - started
            if remaining <= 0:
                return ReviewResult(
                    status="ERROR",
                    reviewer=self._REVIEWER_PREFIX,
                    route_id="",
                    detail="reviewer selection timed out; selector ownership/work unknown",
                    attempts=(
                        {
                            "route_id": "",
                            "status": "ERROR",
                            "category": "selector_timeout",
                            "scope": "none",
                            "duration_seconds": 0.0,
                        },
                    ),
                )
            selection = await _select_bounded(
                self._selector.select,
                replace(requirements, exclude_routes=frozenset(exclude_routes | tried)),
                now=now,
                timeout_seconds=executor_timeout_within(remaining),
            )
            if selection is None:
                return ReviewResult(
                    status="ERROR",
                    reviewer=self._REVIEWER_PREFIX,
                    route_id="",
                    detail="reviewer selection timed out; selector ownership/work unknown",
                    attempts=(
                        {
                            "route_id": "",
                            "status": "ERROR",
                            "category": "selector_timeout",
                            "scope": "none",
                            "duration_seconds": round(time.monotonic() - started, 3),
                        },
                    ),
                )
            chosen, _verdicts = selection
            if chosen is None:
                break
            # Launch gate: the reviewer route must be proven healthy or confirmed
            # live before OCR runs on it. Raises AdmissionBypassError on violation.
            require_launchable(self._selector, chosen.route_id, surface="OpenCodeReviewer.launch")
            # BOD-223/224: re-check launch-critical evidence immediately before
            # OCR launches; a reviewer cooled since selection is not launched.
            blocker = dispatch_blocker(self._selector, chosen.route_id, datetime.now(timezone.utc))
            if blocker is not None:
                attempts.append(
                    {
                        "route_id": chosen.route_id,
                        "status": "REVOKED",
                        "category": "pre_dispatch_revoked",
                        "detail": f"pre-dispatch recheck: {blocker} cooling",
                        "duration_seconds": 0.0,
                    }
                )
                tried.add(chosen.route_id)
                continue
            started = time.monotonic()
            remaining = review_deadline - started
            if remaining <= 0:
                last = ReviewResult(
                    status="ERROR",
                    reviewer=self._REVIEWER_PREFIX,
                    route_id=chosen.route_id,
                    detail="ocr review timed out",
                )
                break
            evidence: dict[str, object] = {}
            result = await self._review_once(
                chosen.route_id,
                repo=repo,
                evidence=evidence,
                base_ref=base_ref,
                head_ref=head_ref,
                background=background,
                timeout_seconds=remaining,
            )
            lost = result.status == "ERROR" and result.findings_lost > 0
            if result.status != "ERROR" or lost or not self._provider_failure(result):
                record: dict[str, object] = {
                    "route_id": chosen.route_id,
                    "status": result.status,
                    "category": "findings_lost" if lost else "",
                    **evidence,
                    "scope": "none",
                    "duration_seconds": round(time.monotonic() - started, 3),
                }
                if result.findings_lost:
                    record["findings_lost"] = result.findings_lost
                attempts.append(record)
                # Issue #1137: OCR dropped comment calls, so findings are unknown.
                # That is not a provider failure (no cooldown, no reselection):
                # rerun the review once within the bounded attempts, then fail closed.
                if lost and not lost_retried and _attempt + 1 < self._max_reviewer_attempts:
                    lost_retried = True
                    continue
                return replace(result, attempts=tuple(attempts))
            # The REVIEWER's provider failed (504/timeout/quota/identity), not the
            # review: classify it with the shared failure policy, cool the
            # correct scope, and reselect another independent reviewer.
            failure = self._classify_failure(chosen.route_id, result, now=now)
            attempts.append(
                {
                    "route_id": chosen.route_id,
                    "status": result.status,
                    "category": failure.category,
                    "scope": failure.scope,
                    "cooldown_seconds": failure.cooldown_seconds,
                    "detail": result.detail[:200],
                    "duration_seconds": round(time.monotonic() - started, 3),
                }
            )
            last = result
            tried.add(chosen.route_id)
            if failure.scope != "none" and failure.cooldown_seconds > 0:
                self._selector.record_failure(chosen.route_id, failure, now=now)
        if last is not None:
            return replace(
                last,
                detail=f"{last.detail}; reviewer pool exhausted after {len(tried)}",
                attempts=tuple(attempts),
            )
        return ReviewResult(
            status="ERROR",
            reviewer=self._REVIEWER_PREFIX,
            route_id="",
            detail="no independent reviewer eligible",
            attempts=tuple(attempts),
        )

    @staticmethod
    def _classify_failure(
        route_id: str, result: ReviewResult, *, now: datetime
    ) -> FailureClassification:
        """Reviewer failures use the same policy as workers (BOD-224).

        A provider 429/401/402 cools the whole provider; a timeout or 5xx cools
        the route; an identity mismatch or an unobserved OCR-reported model is
        route-scoped and reselects another reviewer. An unclassifiable reviewer
        error keeps the previous conservative route cooldown. Coverage vetoes
        are not classified here: they are not provider failures.
        """
        from verdict.orchestration.contracts import WorkerTerminal
        from verdict.orchestration.recovery import FailureIntelligence

        detail = result.detail
        if detail.startswith(("identity_mismatch", "identity_unobserved")):
            return FailureClassification("model_mismatch", "REROUTE", 3600, "route", detail)
        match = re.search(r"(?<!\d)(4\d\d|5\d\d)(?!\d)", detail)
        terminal = WorkerTerminal(
            ok=False,
            model=route_id,
            error=detail,
            status_code=int(match.group(1)) if match else None,
            stop_reason="timeout" if "timed out" in detail.lower() else "error",
        )
        failure = FailureIntelligence().classify(terminal, now=now)
        if failure.category in {"unknown", "no_final_answer"}:
            return FailureClassification("upstream_temporary", "REROUTE", 300, "route", detail)
        return failure

    def _compute_budget(self, *, repo: Path, base_ref: str, head_ref: str) -> tuple[int, str]:
        """Return ``(budget_tokens, source)`` for this review invocation.

        When the caller provided an explicit override (``token_budget`` kwarg),
        use it verbatim with the caller-supplied source label.  Otherwise scale
        from the total byte size of changed files; use ``"default"`` (floor)
        when no changed files are found, ``"scaled"`` otherwise.
        """
        if self._token_budget_override is not None:
            return self._token_budget_override, self._token_budget_source or "flag"
        total_bytes = _changed_file_total_bytes(
            repo=repo, base_ref=base_ref, head_ref=head_ref, differ=self._differ
        )
        if total_bytes == 0:
            return REVIEW_BUDGET_FLOOR, "default"
        scaled = _scaled_token_budget(
            total_bytes, floor=REVIEW_BUDGET_FLOOR, ceiling=REVIEW_BUDGET_CEILING
        )
        return scaled, "scaled"

    async def _review_once(
        self,
        route_id: str,
        *,
        evidence: dict[str, object],
        repo: Path,
        base_ref: str,
        head_ref: str,
        background: str,
        timeout_seconds: float,
    ) -> ReviewResult:

        self._out_dir.mkdir(parents=True, exist_ok=True)
        try:
            raw_path = authorize_write(
                "reviewer", "ocr-raw.json", output_dir=self._out_dir.resolve()
            )
            home_dir = authorize_write(
                "reviewer", f".ocr-home-{uuid.uuid4().hex}", output_dir=self._out_dir.resolve()
            )
        except IsolationError as exc:
            return self._error(route_id, str(self._out_dir), f"review isolation refused: {exc}")
        try:
            api_key = self._read_api_key()
        except KeyError as exc:
            return ReviewResult(
                status="ERROR", reviewer=self._REVIEWER_PREFIX, route_id=route_id, detail=str(exc)
            )

        budget, budget_source = self._compute_budget(
            repo=repo, base_ref=base_ref, head_ref=head_ref
        )
        try:
            self._write_isolated_config(home_dir, api_key)
            # Ephemeral --rule under review out_dir (same lifecycle as ocr-raw;
            # isolated HOME still holds OCR config and is deleted after).
            # Include exact changed ordinary tests and documents only; no exclude key.
            include_paths = _changed_ocr_include_paths(
                repo=repo, base_ref=base_ref, head_ref=head_ref, differ=self._differ
            )
            # Guard: an intended inclusion that cannot be represented exactly
            # blocks the review before spawn, even when a sibling is selectable.
            for path in include_paths:
                if not _is_ocr_representable_name(path):
                    # Constant detail: provider recovery matches on error text,
                    # and the offending name is never logged.
                    return self._error(route_id, str(raw_path), "unrepresentable diff name")
            try:
                written_rule = _write_ocr_changed_test_include_rule(self._out_dir, include_paths)
                rule_path = authorize_write(
                    "reviewer", written_rule, output_dir=self._out_dir.resolve()
                )
            except IsolationError as exc:
                return self._error(route_id, str(raw_path), f"review isolation refused: {exc}")
            argv = [
                self._ocr_bin,
                "review",
                "--repo",
                str(repo),
                "--from",
                base_ref,
                "--to",
                head_ref,
                "--format",
                "json",
                "--audience",
                "agent",
                "--effort",
                self._effort,
                "--max-tokens-budget",
                str(budget),
                "--provider",
                self._PROVIDER,
                "--model",
                route_id,
                "--background",
                background,
                "--output",
                str(raw_path),
                "--rule",
                str(rule_path),
            ]
            try:
                authorize_command("reviewer", argv)
            except IsolationError as exc:
                return self._error(route_id, str(raw_path), f"review isolation refused: {exc}")
            raw_path.unlink(missing_ok=True)
            start = _review_head(repo, head_ref)
            run = await _run_runner_bounded(
                self._runner,
                argv,
                env=isolate_worker_env("reviewer", {"HOME": str(home_dir)}),
                timeout_seconds=timeout_seconds,
            )
            end = _review_head(repo, head_ref)
        finally:
            shutil.rmtree(home_dir, ignore_errors=True)

        result = self._interpret(run, raw_path, route_id, budget, budget_source, evidence=evidence)
        if result.passed and start and start == end == head_ref and evidence:
            from verdict.story_lifecycle.readiness import git_diff_digest

            diff = git_diff_digest(repo, base_ref, start, runner=run_command)
            if diff:
                evidence.update(head_at_start=start, head_at_end=end, diff_digest=diff)
        return result

    # -- internals ---------------------------------------------------------

    def _read_api_key(self) -> str:
        if self._api_key_env != "VERDICT_OMNIROUTE_API_KEY":
            value = os.environ.get(self._api_key_env)
            if value:
                return value
        resolved = resolve_gateway_key()
        if resolved is not None:
            return resolved[0]
        raise KeyError(f"missing API key env {self._api_key_env}")

    def _write_isolated_config(self, home_dir: Path, api_key: str) -> None:
        cfg_dir = home_dir / ".opencodereview"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        config = {
            "custom_providers": {
                self._PROVIDER: {"url": self._gateway_url, "protocol": "openai", "api_key": api_key}
            },
            "llm": {},
        }
        write_isolated("reviewer", home_dir, cfg_dir / "config.json", json.dumps(config, indent=2))

    def _interpret(
        self,
        run: OcrRun,
        raw_path: Path,
        route_id: str,
        token_budget_used: int = 0,
        token_budget_source: str = "",
        *,
        evidence: dict[str, object] | None = None,
    ) -> ReviewResult:
        raw_ref = str(raw_path)
        if "ocr review cleanup UNKNOWN" in run.stderr:
            return self._error(route_id, raw_ref, run.stderr)
        if "ocr review stopped after cancellation" in run.stderr:
            return self._error(route_id, raw_ref, run.stderr)
        if run.exit_code == 125 and (
            "owned worker launch refused" in run.stderr
            or "owned review launch refused" in run.stderr
        ):
            return self._error(route_id, raw_ref, run.stderr)
        if run.timed_out:
            return self._error(route_id, raw_ref, "ocr review timed out")
        if run.idle_timed_out:
            # Worded so the shared failure policy classifies it as a timeout.
            return self._error(
                route_id,
                raw_ref,
                f"ocr review timed out: no progress for {self._idle_timeout_seconds}s",
            )
        if run.exit_code != 0:
            return self._error(route_id, raw_ref, f"ocr review exited {run.exit_code}")
        raw = _read_confined_bounded(raw_path.parent, raw_path.name)
        if raw is None:
            return self._error(route_id, raw_ref, "ocr output file missing, unsafe or oversized")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError) as exc:
            return self._error(route_id, raw_ref, f"unparseable ocr output: {exc}")
        if not isinstance(payload, dict):
            return self._error(route_id, raw_ref, "ocr output was not an object")

        empty_reason = self._empty_review_reason(payload)
        if empty_reason is not None:
            # A skipped/empty review is an input/coverage failure, not a provider
            # outage. Changing reviewer cannot repair an empty selected range.
            return self._error(route_id, raw_ref, empty_reason)

        observed = self._observed_model(payload)
        if observed is None:
            # Positive coverage without a usable OCR-reported model is not a pass.
            # ``manifest.execution.model`` is what OCR reports, not a verified
            # gateway-served identity. Missing, blank, non-string, and opaque
            # values cannot be trusted and are not stringified into an identity.
            # This error is reviewer-scoped: another reviewer may report a usable
            # model, so review() reselects. Coverage vetoes do not. Checked before
            # the all-failed veto so an unusable model is not hidden by that veto.
            return self._error(
                route_id,
                raw_ref,
                f"identity_unobserved: selected {route_id}, OCR reported no usable model",
            )
        if self._every_item_failed(payload):
            return self._error(route_id, raw_ref, "every reviewed item failed")
        if observed.removeprefix("omniroute/") != route_id.removeprefix("omniroute/"):
            # Fail closed on substitution: the review ran on a model Verdict did
            # not select, so it is not evidence from the selected reviewer.
            return self._error(
                route_id, raw_ref, f"identity_mismatch: selected {route_id}, observed {observed}"
            )
        findings = self._parse_findings(payload)
        reviewer = self._reviewer_label(payload)
        lost = self._lost_comment_calls(payload)
        if any(f.blocking() for f in findings):
            status, detail = "FAIL", ""
        elif lost:
            # Never PASS with unknown findings, never invent them, and never
            # count them as blocking: the review is incomplete, so it errors.
            status = "ERROR"
            detail = f"findings_lost: {lost} code_comment call(s) dropped by the review tool"
        else:
            status, detail = "PASS", ""
        # Runtime persists attempts in the sealed event stream, unlike receipt summaries.
        if status == "PASS" and evidence is not None:
            evidence.update(
                raw_ref=raw_ref,
                review_digest="sha256:" + hashlib.sha256(raw).hexdigest(),
                findings_lost=lost,
                unresolved_findings=len(findings),
            )
        # A real review pass is itself proof: the route executed a tool-using
        # review and passed verification. Mint session evidence so review proof
        # is not a bootstrap paradox — no route can ever get its first review
        # proof without already having one.
        try:
            from verdict.orchestration.health_cache import HealthCache, default_cache_path

            cache = HealthCache(default_cache_path())
            cache.merge_and_save(
                lambda c: (
                    c.record_agentic_evidence(
                        route_id,
                        passed=True,
                        at=datetime.now(timezone.utc),
                        source="review_pass",
                        child_id=raw_path.name,
                    ),
                    None,
                )[1]
            )
        except Exception:
            # Never fail a clean review because proof recording failed.
            pass
        return ReviewResult(
            status=status,
            reviewer=reviewer,
            route_id=route_id,
            findings=tuple(findings),
            raw_ref=raw_ref,
            detail=detail,
            observed_model=observed or "",
            findings_lost=lost,
            token_budget_used=token_budget_used,
            token_budget_source=token_budget_source,
        )

    @staticmethod
    def _lost_comment_calls(payload: Mapping[str, object]) -> int:
        """Count ``code_comment`` tool calls OCR recorded as failed.

        OCR reports a call whose arguments it could not parse under
        ``tool_calls.failure_by_tool`` and ``tool_calls.failure_details`` and
        then drops it, so its comments never reach ``comments``. The larger of
        the two counts is used so a partial report cannot hide a loss.
        """
        tool_calls = payload.get("tool_calls")
        if not isinstance(tool_calls, Mapping):
            return 0
        by_tool = tool_calls.get("failure_by_tool")
        raw = by_tool.get("code_comment") if isinstance(by_tool, Mapping) else None
        counted = raw if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else 0
        details = tool_calls.get("failure_details")
        listed = (
            sum(
                1
                for item in details
                if isinstance(item, Mapping) and item.get("tool_name") == "code_comment"
            )
            if isinstance(details, list)
            else 0
        )
        return max(counted, listed)

    @staticmethod
    def _observed_model(payload: Mapping[str, object]) -> str | None:
        """OCR-reported model, or None when it cannot be trusted.

        ``manifest.execution.model`` is what OCR reports. It is not, by itself,
        a verified gateway-served identity. Only a non-blank string that is not
        an opaque router alias is usable. Mappings, lists, numbers, booleans,
        blanks, and ``auto/`` ``combo/`` ``router/`` ``virtual/`` values are
        unobserved; they are never ``str()``'d into an identity.
        """
        manifest = payload.get("manifest")
        execution = manifest.get("execution") if isinstance(manifest, Mapping) else None
        model = execution.get("model") if isinstance(execution, Mapping) else None
        if not isinstance(model, str):
            return None
        stripped = model.strip().removeprefix("omniroute/")
        if not stripped or stripped.lower().startswith(_OPAQUE_PREFIXES):
            return None
        return model.strip()

    @staticmethod
    def _provider_failure(result: ReviewResult) -> bool:
        detail = result.detail.lower()
        return any(
            token in detail
            for token in (
                "identity_mismatch",
                "identity_unobserved",
                "exited",
                "timed out",
                "provider",
                "504",
                "429",
                "503",
            )
        )

    def _error(self, route_id: str, raw_ref: str, detail: str) -> ReviewResult:
        return ReviewResult(
            status="ERROR",
            reviewer=self._REVIEWER_PREFIX,
            route_id=route_id,
            raw_ref=raw_ref,
            detail=detail,
        )

    @staticmethod
    def _empty_review_reason(payload: Mapping[str, object]) -> str | None:
        """Check for explicit coverage vetoes, then require positive evidence.

        Returns an ERROR detail when the review was explicitly skipped or lacks
        positive coverage, otherwise None to proceed to findings analysis.

        Precedence (Design § 1):
        1. Explicit vetoes: skipped status/terminal, empty selected list,
           invalid/nonpositive file count
        2. Require at least one positive signal: non-empty selected list OR
           non-empty completed list OR positive files_reviewed count
        3. If no positive signal exists, return "review coverage missing"
        """
        manifest = payload.get("manifest")
        terminal = manifest.get("terminal_state") if isinstance(manifest, Mapping) else None

        # Veto 1: Explicit skipped status or terminal state
        if any(
            str(value).strip().lower() == "skipped" for value in (payload.get("status"), terminal)
        ):
            return "review skipped: no items reviewed"

        coverage = manifest.get("coverage") if isinstance(manifest, Mapping) else None

        # Veto 2: Explicitly empty selected list (Design § 1, precedence example)
        if isinstance(coverage, Mapping) and coverage.get("selected") == []:
            return "review skipped: no items selected"

        # Veto 3: Partial review (budget exhausted before all items were reviewed).
        # A partial result is not a pass: some files were never reviewed.
        summary = payload.get("summary")
        status_val = str(payload.get("status", "")).strip().lower()
        budget_exceeded = isinstance(summary, Mapping) and summary.get("budget_exceeded") is True
        if status_val == "partial" or budget_exceeded:
            total_tokens = (
                int(summary["total_tokens"])
                if isinstance(summary, Mapping) and isinstance(summary.get("total_tokens"), int)
                else 0
            )
            token_part = f" after {total_tokens} tokens" if total_tokens else ""
            return f"review partial: budget exhausted{token_part}; not all files were reviewed"

        # Veto 4: Invalid file count
        if isinstance(summary, Mapping) and "files_reviewed" in summary:
            try:
                count = int(summary["files_reviewed"])
            except (ValueError, TypeError, OverflowError):
                return "review coverage invalid: files_reviewed is not a count"
            # Veto 5: Zero or negative file count
            if count <= 0:
                return "review skipped: zero files reviewed"

        # After vetoes, check for positive evidence (Design § 1)
        # Positive signal 1: non-empty selected list
        has_selected = (
            isinstance(coverage, Mapping)
            and isinstance(coverage.get("selected"), list)
            and len(coverage.get("selected", [])) > 0
        )

        # Positive signal 2: non-empty completed list
        has_completed = (
            isinstance(coverage, Mapping)
            and isinstance(coverage.get("completed"), list)
            and len(coverage.get("completed", [])) > 0
        )

        # Positive signal 3: valid positive files_reviewed count
        # (already validated above; if we reach here it's either absent or valid)
        has_positive_count = False
        if isinstance(summary, Mapping) and "files_reviewed" in summary:
            try:
                count = int(summary["files_reviewed"])
                has_positive_count = count > 0
            except (ValueError, TypeError, OverflowError):
                pass  # Already caught as veto above

        # Require at least one positive signal (Design § 1, AC 2)
        if not (has_selected or has_completed or has_positive_count):
            return "review coverage missing"

        return None

    @staticmethod
    def _every_item_failed(payload: Mapping[str, object]) -> bool:
        manifest = payload.get("manifest")
        if not isinstance(manifest, Mapping):
            return False
        coverage = manifest.get("coverage")
        if not isinstance(coverage, Mapping):
            return False
        selected = coverage.get("selected")
        failed = coverage.get("failed")
        if not isinstance(selected, list) or not selected:
            return False
        if not isinstance(failed, list):
            return False
        return len(failed) >= len(selected)

    @staticmethod
    def _parse_findings(payload: Mapping[str, object]) -> list[ReviewFinding]:
        comments = payload.get("comments")
        findings: list[ReviewFinding] = []
        if not isinstance(comments, list):
            return findings
        for item in comments:
            if not isinstance(item, Mapping):
                continue
            line_raw = item.get("start_line", item.get("line"))
            line: int | None
            try:
                line = int(line_raw) if line_raw is not None else None
            except (TypeError, ValueError):
                line = None
            findings.append(
                ReviewFinding(
                    severity=_normalize_severity(item.get("severity")),
                    category=str(item.get("category", "") or ""),
                    file=str(item.get("path", item.get("file", "")) or ""),
                    line=line,
                    message=str(item.get("content", item.get("message", "")) or ""),
                )
            )
        return sorted(
            findings,
            key=lambda finding: (
                finding.severity,
                finding.file,
                -1 if finding.line is None else finding.line,
                finding.message,
                finding.category,
            ),
        )

    def _reviewer_label(self, payload: Mapping[str, object]) -> str:
        version = self._resolve_version(payload)
        return f"{self._REVIEWER_PREFIX} {version}".strip()

    def _resolve_version(self, payload: Mapping[str, object]) -> str:
        manifest = payload.get("manifest")
        if isinstance(manifest, Mapping):
            execution = manifest.get("execution")
            if isinstance(execution, Mapping):
                version = execution.get("ocr_version")
                if version:
                    return str(version)
        return self._probe_version()

    def _probe_version(self) -> str:
        run = self._runner([self._ocr_bin, "--version"], env={}, timeout=30)
        first = (run.stdout or run.stderr).strip().splitlines()
        if not first:
            return "unknown"
        # e.g. "open-code-review v1.12.9 (bccbc15) linux/amd64"
        parts = first[0].split()
        for token in parts:
            if token.startswith("v") and token[1:2].isdigit():
                return token
        return parts[-1] if parts else "unknown"


class DiffLister(Protocol):
    def __call__(self, *, repo: Path, base_ref: str, head_ref: str) -> Sequence[str]: ...


def _git_diff_names(*, repo: Path, base_ref: str, head_ref: str) -> Sequence[str]:
    """Return literal, NUL-separated diff names exactly as Git represents them.

    ``--name-only -z`` avoids Git quoting and line splitting, so whitespace,
    separators and backslashes stay in the intended filename and are never
    rewritten into a different path. Bytes are decoded with ``os.fsdecode``
    (surrogateescape) so undecodable filename bytes are preserved exactly and
    no universal-newline translation alters a literal ``\\r`` in a name.
    """
    completed = subprocess.run(
        ["git", "-C", str(repo), "diff", "--name-only", "-z", f"{base_ref}..{head_ref}"],
        capture_output=True,
        check=True,
    )
    return [os.fsdecode(name) for name in completed.stdout.split(b"\x00") if name]
