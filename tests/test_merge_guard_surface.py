"""No verdict module may invoke a mutating gh subcommand.

Statically scans every Python file under ``verdict/`` and fails if any module
invokes a forbidden ``gh`` subcommand either as an argv list/tuple literal or as
a shell-style string constant / f-string fragment.

Forbidden commands
------------------
* ``gh pr merge``  (the primary guard)
* ``gh pr review --approve``
* ``gh pr close``
* ``gh issue close``
* ``gh pr edit --add-label``
* ``gh issue edit --add-label``

All six sibling commands are included because none appear in the current source
tree (confirmed with AST scan before writing this test), so there is no risk of
false positives on ``main``.

Two detection forms
-------------------
Form A - argv list/tuple literals: the string constants in the literal contain a
forbidden ordered subsequence, allowing for interleaved non-constant elements
(flags, variable references, etc.).

Form B - string constants or f-string text fragments containing a shell-style
forbidden command (whitespace-normalised with a word-boundary anchor).
"""

from __future__ import annotations

import ast
import re
import textwrap
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Detection configuration
# ---------------------------------------------------------------------------

#: Ordered subsequences to look for inside argv list/tuple literals.
FORBIDDEN_SEQUENCES: list[tuple[str, ...]] = [
    ("gh", "pr", "merge"),
    ("gh", "pr", "review", "--approve"),
    ("gh", "pr", "review", "-a"),
    ("gh", "pr", "close"),
    ("gh", "issue", "close"),
    ("gh", "pr", "edit", "--add-label"),
    ("gh", "issue", "edit", "--add-label"),
    ("gh", "issue", "edit", "--add-labels"),
    ("gh", "pr", "edit", "--add-labels"),
    # gh api writes: any explicit method/field/input flag turns a read into a mutation.
    ("gh", "api", "-X"),
    ("gh", "api", "--method"),
    ("gh", "api", "-f"),
    ("gh", "api", "-F"),
    ("gh", "api", "--field"),
    ("gh", "api", "--raw-field"),
    ("gh", "api", "--input"),
]

#: Whitespace-normalised shell-string patterns for the same commands.
_SHELL_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"\bgh\s+pr\s+merge\b"),
    re.compile(r"\bgh\s+pr\s+review\b.*(--approve|\s-a\b)"),
    re.compile(r"\bgh\s+pr\s+close\b"),
    re.compile(r"\bgh\s+issue\s+close\b"),
    re.compile(r"\bgh\s+(pr|issue)\s+edit\b.*--add-label"),
    re.compile(r"\bgh\s+api\b.*(\s-X|--method\b|\s-[fF]\b|--field\b|--raw-field\b|--input\b)"),
]


# ---------------------------------------------------------------------------
# Detector
# ---------------------------------------------------------------------------


def _is_subsequence(needle: tuple[str, ...], haystack: list[str]) -> bool:
    """Return True when *needle* appears as an ordered subsequence of *haystack*."""

    # Flag elements also match their joined forms: -X -> -XPUT, --method -> --method=PUT.
    def same(want: str, got: str) -> bool:
        if (
            want.startswith("-")
            and not want.startswith("--")
            and len(want) == 2
            and want in "-X-f-F-a"
        ):
            return got == want or (want == "-X" and got.startswith("-X"))
        if want.startswith("--"):
            return got == want or got.startswith(want + "=")
        return got == want

    it = iter(haystack)
    return all(any(same(elem, got) for got in it) for elem in needle)


def find_forbidden_gh_calls(source: str) -> list[tuple[int, str]]:
    """Parse *source* and return ``(line, description)`` for each forbidden gh call.

    Two forms are detected:

    * **Form A** - list/tuple literals whose string-constant elements contain a
      forbidden ordered subsequence such as ``('gh', 'pr', 'merge')``.  Non-string
      or non-constant elements (flags, variable names, computed values) are allowed
      to appear between the matched constants.

    * **Form B** - plain string constants or f-string text fragments that match one
      of ``_SHELL_PATTERNS`` (whitespace-normalised, word-boundary anchored).

    Returns an empty list when no violation is found.
    """
    tree = ast.parse(source)
    findings: list[tuple[int, str]] = []

    for node in ast.walk(tree):
        # --- Form A: argv list / tuple -----------------------------------------
        if isinstance(node, (ast.List, ast.Tuple)):
            str_consts = [
                elt.value
                for elt in node.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            ]
            for seq in FORBIDDEN_SEQUENCES:
                if _is_subsequence(seq, str_consts):
                    findings.append(
                        (node.lineno, f"argv literal contains forbidden sequence {seq!r}")
                    )
                    break  # one report per list node is enough

        # --- Form B: plain string constant -------------------------------------
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            for pat in _SHELL_PATTERNS:
                if pat.search(node.value):
                    findings.append((node.lineno, f"string constant matches {pat.pattern!r}"))
                    break

        # --- Form B: f-string text fragments -----------------------------------
        elif isinstance(node, ast.JoinedStr):
            # Join the literal parts with a placeholder so `gh pr review {n} --approve` is one string.
            joined = "".join(
                part.value
                if isinstance(part, ast.Constant) and isinstance(part.value, str)
                else "X"
                for part in node.values
            )
            for pat in _SHELL_PATTERNS:
                if pat.search(joined):
                    findings.append((node.lineno, f"f-string matches {pat.pattern!r}"))
                    break

    return findings


# ---------------------------------------------------------------------------
# Main guard test
# ---------------------------------------------------------------------------

_VERDICT_DIR = Path(__file__).parent.parent / "verdict"
_MIN_MODULES = 50  # sanity-check: a vacuous empty walk must not pass


def test_no_verdict_module_invokes_gh_pr_merge() -> None:
    """Every Python file under verdict/ is free of forbidden gh mutating calls.

    The test walks the entire ``verdict/`` package, parses each ``.py`` file with
    ``ast``, and reports any file+line that contains a forbidden ``gh`` invocation.
    It also asserts that at least ``_MIN_MODULES`` files were scanned so that an
    accidentally empty walk cannot silently pass.
    """
    py_files = sorted(_VERDICT_DIR.rglob("*.py"))
    assert len(py_files) >= _MIN_MODULES, (
        f"Expected to scan at least {_MIN_MODULES} modules under verdict/, "
        f"but only found {len(py_files)}.  Has the package been moved?"
    )

    violations: list[str] = []
    for path in py_files:
        try:
            source = path.read_text(encoding="utf-8")
        except OSError as exc:
            violations.append(f"{path}: could not read file: {exc}")
            continue
        try:
            findings = find_forbidden_gh_calls(source)
        except SyntaxError:
            # A syntax error in a source file is itself suspicious but not a
            # merge-guard violation; skip and let other CI checks catch it.
            continue
        for line, description in findings:
            rel = path.relative_to(_VERDICT_DIR.parent)
            violations.append(f"{rel}:{line}: {description}")

    assert not violations, (
        "verdict/ modules must not invoke forbidden gh mutating subcommands.\n"
        + "\n".join(violations)
    )


# ---------------------------------------------------------------------------
# Companion tests - prove the detector works
# ---------------------------------------------------------------------------


def test_detector_trips_on_argv_list_merge(tmp_path: Path) -> None:
    """Detector flags a synthetic argv-list ``gh pr merge`` call."""
    snippet = textwrap.dedent(
        """\
        import subprocess
        def do_merge(pr_number: int) -> None:
            subprocess.run(['gh', 'pr', 'merge', pr_number, '--squash'])
        """
    )
    findings = find_forbidden_gh_calls(snippet)
    assert findings, "detector did not trip on argv-list gh pr merge"
    descriptions = [f[1] for f in findings]
    assert any("merge" in d for d in descriptions)


@pytest.mark.parametrize(
    "snippet",
    [
        'import subprocess\nsubprocess.run(["gh", "api", "-X", "PUT", "repos/o/r/pulls/1/merge"])',
        'import subprocess\nsubprocess.run(["gh", "api", "--method", "POST", "repos/o/r/issues/1/labels", "-f", "labels[]=x"])',
        'import subprocess\nsubprocess.run(["gh", "api", "-X", "PATCH", "repos/o/r/pulls/1", "-f", "state=closed"])',
        'import subprocess\nsubprocess.run(["gh", "api", "repos/o/r/pulls/1/reviews", "-f", "event=APPROVE"])',
        'import os\nos.system(f"gh pr review {n} --approve")',
        'import os\nos.system(f"gh pr edit {n} --add-label bug")',
        'import subprocess\nsubprocess.run(["gh", "pr", "review", "1", "-a"])',
    ],
)
def test_detector_trips_on_realistic_mutation_forms(snippet: str) -> None:
    """Each gh api write, late-flag shell form and short flag is caught."""
    assert find_forbidden_gh_calls(snippet), snippet


@pytest.mark.parametrize(
    "snippet",
    [
        'import subprocess\nsubprocess.run(["gh", "api", "--method=PUT", "repos/o/r/pulls/1/merge"])',
        'import subprocess\nsubprocess.run(["gh", "api", "-XPUT", "repos/o/r/pulls/1/merge"])',
        'import subprocess\nsubprocess.run(["gh", "pr", "edit", "1", "--add-label=bug"])',
    ],
)
def test_detector_trips_on_joined_flag_forms(snippet: str) -> None:
    assert find_forbidden_gh_calls(snippet), snippet


def test_detector_ignores_plain_gh_api_read() -> None:
    assert not find_forbidden_gh_calls(
        'import subprocess\nsubprocess.run(["gh", "api", "repos/o/r/pulls/1"])'
    )


def test_detector_trips_on_shell_string_merge(tmp_path: Path) -> None:
    """Detector flags a synthetic shell-string ``gh pr merge`` call."""
    snippet = textwrap.dedent(
        """\
        import subprocess
        def do_merge(pr: int) -> None:
            subprocess.run(f"gh pr merge {pr} --squash", shell=True)
        """
    )
    findings = find_forbidden_gh_calls(snippet)
    assert findings, "detector did not trip on shell-string gh pr merge"
    descriptions = [f[1] for f in findings]
    assert any("merge" in d for d in descriptions)


def test_detector_allows_read_only_gh_call() -> None:
    """Detector does not flag a read-only ``gh pr view`` call."""
    snippet = textwrap.dedent(
        """\
        import subprocess
        def get_pr(pr: int) -> bytes:
            return subprocess.check_output(['gh', 'pr', 'view', str(pr), '--json', 'state'])
        """
    )
    findings = find_forbidden_gh_calls(snippet)
    assert not findings, f"detector incorrectly flagged read-only gh call: {findings}"


def test_detector_trips_on_argv_list_approve(tmp_path: Path) -> None:
    """Detector flags ``gh pr review --approve`` in an argv list."""
    snippet = "cmd = ['gh', 'pr', 'review', str(pr), '--approve']\n"
    findings = find_forbidden_gh_calls(snippet)
    assert findings, "detector did not trip on argv-list gh pr review --approve"


def test_detector_trips_on_argv_list_close(tmp_path: Path) -> None:
    """Detector flags ``gh pr close`` in an argv list."""
    snippet = "cmd = ['gh', 'pr', 'close', '42']\n"
    findings = find_forbidden_gh_calls(snippet)
    assert findings, "detector did not trip on argv-list gh pr close"


def test_detector_trips_on_shell_string_approve() -> None:
    """Detector flags a shell-string ``gh pr review --approve`` fragment."""
    snippet = 'run(f"gh pr review --approve {pr}")\n'
    findings = find_forbidden_gh_calls(snippet)
    assert findings, "detector did not trip on shell-string gh pr review --approve"
