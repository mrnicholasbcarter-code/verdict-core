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
import shlex
import textwrap
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Detection configuration
# ---------------------------------------------------------------------------

#: Ordered subsequences to look for inside argv list/tuple literals.
# A mutation is a gh verb pair (adjacent tokens) or a gh api call carrying a write flag.
_VERB_PAIRS: frozenset[tuple[str, str]] = frozenset(
    {
        ("pr", "merge"),
        ("pr", "close"),
        ("pr", "reopen"),
        ("issue", "close"),
        ("issue", "reopen"),
        ("pr", "review"),  # only a mutation with an approve flag; see _is_write
        ("pr", "edit"),
        ("issue", "edit"),
    }
)
_API_WRITE_FLAGS = ("-X", "--method", "-f", "-F", "--field", "--raw-field", "--input")
#: A GraphQL query text containing any of these names is a write, not a read.
_GRAPHQL_WRITE_MARKERS = (
    "mutation",
    "mergePullRequest",
    "closePullRequest",
    "closeIssue",
    "addLabelsToLabelable",
    "addPullRequestReview",
    "enablePullRequestAutoMerge",
    "submitPullRequestReview",
)


_GLOBAL_VALUE_FLAGS = ("-R", "--repo", "--hostname")


def _strip_globals(tokens: list[str]) -> list[str]:
    """Remove gh global flags (-R o/r, -Ro/r, --repo o/r, --repo=o/r) wherever they appear."""
    out: list[str] = []
    skip = False
    for t in tokens:
        if skip:
            skip = False
            continue
        if t in _GLOBAL_VALUE_FLAGS:
            skip = True
            continue
        if (
            t.startswith("--repo=")
            or t.startswith("--hostname=")
            or (t.startswith("-R") and len(t) > 2)
        ):
            continue
        out.append(t)
    return out


# Endpoints and GraphQL names that merge, approve, close or label.
_DANGEROUS_API = re.compile(
    r"/merge\b|/reviews\b|/labels\b|/close\b|state=clos|event=approve|labels\[\]|labels="
    r"|mergePullRequest|closePullRequest|closeIssue|addLabelsToLabelable|addPullRequestReview"
    r"|enablePullRequestAutoMerge|submitPullRequestReview|\bmutation\b",
    re.IGNORECASE,
)


def _api_write(rest: list[str]) -> str | None:
    """A gh api call is flagged when it can write AND names a merge/approve/close/label surface.

    ``-F query=@file`` is flagged because gh expands ``@path`` and the text is unreadable here.
    """
    method_get = False
    writes = False
    for k, t in enumerate(rest):
        if t in ("-X", "--method"):
            nxt = rest[k + 1].upper() if k + 1 < len(rest) else ""
            method_get = method_get or nxt == "GET"
            writes = writes or nxt != "GET"
        elif t.startswith("--method="):
            v = t.split("=", 1)[1].upper()
            method_get = method_get or v == "GET"
            writes = writes or v != "GET"
        elif t.startswith("-X"):
            v = t[2:].upper()
            method_get = method_get or v == "GET"
            writes = writes or v != "GET"
    has_field = any(t.startswith(("-f", "-F", "--field", "--raw-field", "--input")) for t in rest)
    if has_field and not method_get:
        writes = True  # gh api turns a field into a POST unless the method is GET
    file_query = any(t.startswith(("-F", "--field")) and "=@" in t for t in rest) or any(
        a.startswith(("query=@", "@")) for a in rest
    )
    if not writes and not file_query:
        return None
    if _DANGEROUS_API.search(" ".join(rest)) or file_query:
        return "gh api merge/approve/close/label write"
    return None


def _is_write(tokens: list[str]) -> str | None:
    """Return a description when ``tokens`` (the words after ``gh``) form a mutating call."""
    if not tokens:
        return None
    # Skip global flags that sit between gh and the verb, e.g. `gh --repo o/r pr merge`.
    words = _strip_globals(tokens)
    if len(words) >= 2 and (words[0], words[1]) in _VERB_PAIRS:
        verb = (words[0], words[1])
        rest = words[2:]
        if verb == ("pr", "review"):
            if any(
                t == "-a"
                or t.startswith("--approve")
                or (t.startswith("-") and not t.startswith("--") and "a" in t[1:])
                for t in rest
            ):
                return "gh pr review --approve"
            return None
        if verb in {("pr", "edit"), ("issue", "edit")}:
            if any(t.startswith(("--add-label", "--remove-label")) for t in rest):
                return f"gh {verb[0]} edit labels"
            return None
        return f"gh {verb[0]} {verb[1]}"
    if words and words[0] == "api":
        return _api_write(words[1:])
    return None


def _shell_findings(text: str, depth: int = 0) -> str | None:
    """Split a shell string on command separators, recurse into ``sh -c``, then look for gh."""
    if depth > 3:
        return None
    text = text.replace("\\\n", " ")
    text = re.sub(r"\n\s+(?=-)", " ", text)  # an indented flag line continues the command
    for segment in re.split(r"&&|\|\||;|\n|\|", text):
        try:
            toks = shlex.split(segment, posix=True)
        except ValueError:
            toks = segment.split()
        for idx, tok in enumerate(toks):
            if Path(tok).name in ("sh", "bash", "zsh") and "-c" in toks[idx:]:
                inner = toks[toks.index("-c", idx) + 1 :]
                if inner:
                    hit = _shell_findings(inner[0], depth + 1)
                    if hit:
                        return hit
            if Path(tok).name == "gh":
                hit = _is_write(toks[idx + 1 :])
                if hit:
                    return hit
    return None


def _docstring_nodes(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and (
            node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        ):
            ids.add(id(node.body[0].value))
    return ids


def _arg_text(a: ast.AST) -> str:
    if isinstance(a, ast.Constant) and isinstance(a.value, (str, bytes)):
        return a.value.decode() if isinstance(a.value, bytes) else a.value
    if isinstance(a, ast.JoinedStr):  # keep the literal parts so `/merge` in an f-string survives
        return "".join(
            p.value if isinstance(p, ast.Constant) and isinstance(p.value, str) else "X"
            for p in a.values
        )
    return "X"


def _str_args(node: ast.AST) -> list[str]:
    elts = getattr(node, "elts", None) or getattr(node, "args", None) or []
    return [_arg_text(a) for a in elts]


# Helpers that take gh's words as positional arguments: `self._run_gh("pr", "merge", n)`.
_GH_WRAPPERS = frozenset({"_call", "_run_gh", "run_gh", "_gh", "gh"})


def find_forbidden_gh_calls(source: str) -> list[tuple[int, str]]:
    """Return (line, description) for every mutating gh call found in ``source``.

    Covers argv lists (adjacent tokens, global flags allowed), shell strings and f-strings via
    shlex, call-site argument lists passed to wrappers (``self._run_gh("pr", "merge", n)``), and
    ``gh api`` writes. Docstrings are not scanned. This is a TRIPWIRE for accidental mutation, not a
    proof: runtime-built argv (a computed verb or method, ``shutil.which('gh')``, a ``gh_api``
    adapter call) cannot be seen by a text scan. ``test_gh_spawn_allowlist`` only notices a NEW
    module with a literal ``"gh"`` argv; it does not bound the rest.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [(exc.lineno or 0, f"unparsable source: {exc.msg}")]
    skip = _docstring_nodes(tree)
    findings: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple)):
            toks = _str_args(node)
            gh_at = next((i for i, t in enumerate(toks) if Path(t).name == "gh"), None)
            if gh_at is not None:
                hit = _is_write(toks[gh_at + 1 :])
                if hit:
                    findings.append((node.lineno, hit))
        elif isinstance(node, ast.Call):
            callee = (
                node.func.attr
                if isinstance(node.func, ast.Attribute)
                else getattr(node.func, "id", "")
            )
            if callee in _GH_WRAPPERS:
                toks = _str_args(node)
                if toks and toks[0].startswith("-"):
                    toks = ["api", *toks]  # `_call("--method", "PUT", ...)` is gh api
                hit = _is_write(toks)
                if hit:
                    findings.append((node.lineno, f"wrapper call: {hit}"))
        elif (
            isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip
        ):
            hit = _shell_findings(node.value)
            if hit:
                findings.append((node.lineno, hit))
        elif isinstance(node, ast.JoinedStr):
            joined = "".join(
                part.value
                if isinstance(part, ast.Constant) and isinstance(part.value, str)
                else "X"
                for part in node.values
            )
            hit = _shell_findings(joined)
            if hit:
                findings.append((node.lineno, f"f-string: {hit}"))
    return findings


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


@pytest.mark.parametrize(
    "snippet",
    [
        'import subprocess\nsubprocess.run(["gh", "pr", "list", "--search", "merge"])',
        'import subprocess\nsubprocess.run(["gh", "pr", "list", "--label", "close"])',
        'import subprocess\nsubprocess.run(["gh", "api", "-X", "GET", "repos/o/r/pulls/1"])',
        'import subprocess\nsubprocess.run(["gh", "api", "graphql", "-f", "query=query{viewer{login}}"])',
        'def f():\n    """Never run gh pr merge from here."""\n    return 1',
    ],
)
def test_detector_has_no_false_positive_on_read_forms(snippet: str) -> None:
    assert not find_forbidden_gh_calls(snippet), snippet


@pytest.mark.parametrize(
    "snippet",
    [
        'class A:\n    def go(self, n):\n        self._run_gh("pr", "merge", n)',
        'class A:\n    def go(self, p):\n        self._call("api", "--method", "PUT", f"repos/o/r/pulls/{p}/merge")',
        'import subprocess\nsubprocess.run(["gh", "api", "p", "-fstate=closed"])',
        'import os\nos.system("gh --repo o/r pr merge 1")',
        'import os\nos.system("""gh pr review 1\n  -a""")',
        'import subprocess\nsubprocess.run(["gh", "--repo", "o/r", "pr", "merge", "1"])',
    ],
)
def test_detector_trips_on_wrapper_and_attached_flag_forms(snippet: str) -> None:
    assert find_forbidden_gh_calls(snippet), snippet


# Modules that may build a literal `gh` argv today. A new module spawning gh fails this test
# and needs a reviewed decision; this bounds the runtime-built-argv gap a text scan cannot see.
_GH_SPAWN_ALLOWLIST = frozenset(
    {
        "verdict/closeout/execute.py",
        "verdict/closeout/identity.py",
        "verdict/closeout/onmain.py",
        "verdict/credentials_registry.py",
        "verdict/doctor_diagnostics.py",
        "verdict/orchestration/deliver_publish.py",
        "verdict/orchestration/ready_gate.py",
        "verdict/pr_watcher_github.py",
        "verdict/provider_detection.py",
        "verdict/worktree_registry.py",
    }
)


def test_gh_spawn_allowlist() -> None:
    root = Path(__file__).resolve().parents[1]
    found: set[str] = set()
    for path in sorted((root / "verdict").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.List, ast.Tuple)) and any(
                isinstance(e, ast.Constant) and e.value == "gh" for e in node.elts
            ):
                found.add(path.relative_to(root).as_posix())
                break
    assert found == set(_GH_SPAWN_ALLOWLIST), {
        "new_modules_spawning_gh": sorted(found - _GH_SPAWN_ALLOWLIST),
        "allowlisted_but_gone": sorted(_GH_SPAWN_ALLOWLIST - found),
    }


@pytest.mark.parametrize(
    "snippet",
    [
        'import subprocess\nsubprocess.run(["/usr/bin/gh", "pr", "merge", "1"])',
        'import subprocess\nsubprocess.run(["gh", "api", "-X", "POST", "repos/o/r/issues/1/labels", "-f", "labels[]=x"])',
        'import subprocess\nsubprocess.run(["gh", "api", "graphql", "-f", "query=mutation{mergePullRequest(input:{})}"])',
        'import subprocess\nsubprocess.run(["gh", "api", "repos/o/r/pulls/1/reviews", "-f", "event=APPROVE"])',
    ],
)
def test_detector_trips_on_binary_path_and_dangerous_api_forms(snippet: str) -> None:
    assert find_forbidden_gh_calls(snippet), snippet


@pytest.mark.parametrize(
    "snippet",
    [
        'import subprocess\nsubprocess.run(["gh", "api", "repos/o/r/actions/runs/1/rerun", "-X", "POST"])',
        'import subprocess\nsubprocess.run(["gh", "api", "-X", "GET", "repos/o/r/pulls/1", "-f", "per_page=1"])',
        'import subprocess\nsubprocess.run(["gh", "api", "graphql", "-f", "query=query{viewer{login}}"])',
    ],
)
def test_detector_leaves_non_merge_api_calls_alone(snippet: str) -> None:
    assert not find_forbidden_gh_calls(snippet), snippet


@pytest.mark.parametrize(
    "snippet",
    [
        'import subprocess\nsubprocess.run(["gh", "-Ro/r", "pr", "merge", "1"])',
        'import subprocess\nsubprocess.run(["gh", "pr", "-R", "o/r", "merge", "1"])',
        'import subprocess\nsubprocess.run(["gh", "pr", "--repo", "o/r", "merge", "1"])',
        'import subprocess\nsubprocess.run(["gh", "pr", "review", "1", "-ab"])',
        'import subprocess\nsubprocess.run(["gh", "pr", "review", "1", "--approve=true"])',
        "import subprocess\nsubprocess.run(\"sh -c 'gh pr merge 1'\", shell=True)",
        'import os\nos.system("cd x&&gh pr merge 1")',
        'import os\nos.system("echo hi;gh pr merge 1")',
        'import os\nos.system("gh pr \\\n  merge 1")',
        'import subprocess\nsubprocess.run(["gh", "api", "graphql", "-F", "query=@merge.graphql"])',
        'import subprocess\nsubprocess.run(["gh", "api", "-X", "PUT", "repos/o/r/pulls/1/merge", "-t", "repos/o/r/actions/runs/1/rerun"])',
    ],
)
def test_detector_trips_on_review_found_bypass_forms(snippet: str) -> None:
    assert find_forbidden_gh_calls(snippet), snippet


# Known gaps a text scan cannot close. They are listed so nobody mistakes the scan for a proof;
# if one of these ever starts passing, move it to the tripwire list above.
@pytest.mark.parametrize(
    "snippet",
    [
        'import subprocess\nsubprocess.run(["gh", "pr", verb, "1"])',
        'import subprocess\nsubprocess.run(["gh", "api", "-X" + m, "repos/o/r/pulls/1/merge"])',
        'import shutil, subprocess\nsubprocess.run([shutil.which("gh"), "pr", "merge", "1"])',
        'import subprocess\nGH = "gh"\nsubprocess.run([GH, "pr", "merge", "1"])',
        'import os\nos.system("gh pr " + "merge 1")',
    ],
)
def test_known_runtime_built_forms_are_not_detected(snippet: str) -> None:
    assert not find_forbidden_gh_calls(snippet), snippet
