"""Tripwire: no verdict module may contain a literal mutating gh call.

Statically scans every Python file under ``verdict/``. This catches accidental
merge/approve/close/label calls written as literals; it is NOT a proof that verdict
cannot mutate, since runtime-built argv is invisible to it (see
``test_known_undetected_forms_are_pinned_not_exhaustive``).

Flagged commands
----------------
* ``gh pr merge``, ``gh pr close``, ``gh pr reopen``, ``gh issue close``, ``gh issue reopen``
* ``gh pr review`` with ``--approve`` or a short-flag cluster containing ``a``
* ``gh pr edit`` / ``gh issue edit`` with ``--add-label`` or ``--remove-label``
* ``gh pr create`` / ``gh issue create`` with ``--label`` or ``-l`` (also inside a short-flag
  cluster such as ``-dl``): a label applied at creation is still a label
* ``gh issue delete``, ``gh label`` subcommands other than ``list``, and
  ``gh repo edit --enable-auto-merge``
* ``gh api`` calls that are not GET and either match ``_DANGEROUS_API`` (argv-wide
  substring, not path scoped) or send a body read from a file
* any string (docstrings excluded) that is a GitHub GraphQL mutation named in
  ``_DANGEROUS_MUTATION``, or that names ``api.github.com`` with a merge, merges, review or
  label path (``urllib``, ``httpx`` and ``curl`` calls do not go through gh; their HTTP
  method is invisible to a text scan, so such a URL is flagged whatever the method)

Where it looks
--------------
* argv list/tuple literals: the first element whose basename is ``gh``; non-constant
  elements become the placeholder ``X``.
* call arguments to the helper names in ``_GH_WRAPPERS``: ``_call`` always wraps ``gh api``
  and ``_graphql`` is ``gh api graphql -f query=<first argument>`` (``pr_watcher_github``).
* string constants (docstrings excluded) and f-string literal parts, parsed as shell.

In every form gh global flags (``-R``, ``--repo``, ``--hostname``) are removed and the
verb pair must then be ADJACENT tokens (``pr merge``), compared exactly.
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

# A mutation is a gh verb pair (adjacent tokens after global flags are removed) or a gh api write.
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
        ("pr", "create"),  # only a mutation with a label flag; see _create_labels
        ("issue", "create"),
        ("issue", "delete"),
        ("repo", "edit"),  # only a mutation with --enable-auto-merge; see _is_write
        ("pr", "lock"),
        ("issue", "lock"),
    }
)
_GLOBAL_VALUE_FLAGS = ("-R", "--repo", "--hostname")

# `gh pr create` / `gh issue create` flags that take a value (from `gh pr create --help`, gh 2.89).
_CREATE_VALUE_SHORT = frozenset("aBbFHlmprTt")
_CREATE_VALUE_LONG = frozenset(
    {
        "--assignee",
        "--base",
        "--body",
        "--body-file",
        "--head",
        "--label",
        "--milestone",
        "--project",
        "--recover",
        "--reviewer",
        "--template",
        "--title",
    }
)


def _create_labels(rest: list[str]) -> bool:
    """True when the words after ``gh pr create`` / ``gh issue create`` apply a label.

    ``--label``/``--label=`` or a short flag ``l``, alone (``-l``), with its value attached
    (``-lbug``) or at the end of a boolean cluster (``-dl``). The value of another flag is
    skipped, so ``--title -l`` is not a hit.
    """
    skip = False
    for t in rest:
        if skip:
            skip = False
            continue
        if t.startswith("--"):
            if t == "--label" or t.startswith("--label="):
                return True
            skip = t in _CREATE_VALUE_LONG
            continue
        if re.fullmatch(r"-[A-Za-z].*", t):
            for k, ch in enumerate(t[1:], start=1):
                if ch == "l":
                    return True
                if ch in _CREATE_VALUE_SHORT:
                    skip = k == len(t) - 1  # value is the next word unless attached here
                    break
    return False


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
# `/merges` is POST /repos/{owner}/{repo}/merges: it merges a branch with no pull request.
_DANGEROUS_API = re.compile(
    r"/merges?\b|/reviews\b|/labels\b|/close\b|state=clos|event=approve|labels\[\]|labels="
    r"|mergePullRequest|closePullRequest|closeIssue|addLabelsToLabelable|addPullRequestReview"
    r"|enablePullRequestAutoMerge|submitPullRequestReview|\bmutation\b",
    re.IGNORECASE,
)

# GitHub GraphQL mutations that merge, approve, close, reopen, lock or label
# (docs.github.com GraphQL reference: pulls, issues, branches and labels). Searched in every
# non-docstring string, because a query can be a module constant handed to a helper by name.
# The state check stops at the argument list's `)`, so quoted values before `state` count.
_DANGEROUS_MUTATION = re.compile(
    r"\b(?:mergePullRequest|mergeBranch|enqueuePullRequest|enablePullRequestAutoMerge"
    r"|closePullRequest|reopenPullRequest|archivePullRequest|closeIssue|reopenIssue"
    r"|deleteIssue|lockLockable|addPullRequestReview|submitPullRequestReview"
    r"|addLabelsToLabelable|removeLabelsFromLabelable|clearLabelsFromLabelable"
    r"|createLabel|updateLabel|deleteLabel)\b"
    r"|\bupdate(?:PullRequest|Issue)\b[^)]*?\bstate\s*:\s*CLOSED\b",
    re.DOTALL,
)
# A REST URL on api.github.com with a merge, merges, review or label path.
_GITHUB_REST_WRITE = re.compile(
    r"api\.github\.com/\S*?/(?:merges?|reviews|labels)\b", re.IGNORECASE
)
# A merge URL whatever the host: the base may be a variable or a module constant
# (`f"{base}/pulls/{n}/merge"` reads as `X/pulls/X/merge`). The string must start with a base
# (a URL or an f-string field), so a bare `repos/...` path, which `gh api` takes and the argv
# check judges with its method, is left to that check: `GET .../pulls/{n}/merge` is a read.
# Only merge paths, because reviews and labels have GET reads too.
_GITHUB_MERGE_PATH = re.compile(
    r"^(?:https?://\S*?|X)/(?:\S*?/)?(?:pulls/[^/\s]+/merge|repos/[^/\s]+/[^/\s]+/merges)\b",
    re.IGNORECASE,
)
# A close sent as a JSON body in the same string as a GitHub URL, as in a curl command.
_GITHUB_JSON_CLOSE = re.compile(
    r"(?:api\.github\.com|/pulls/|/issues/)[\s\S]*?[\"']?state[\"']?\s*:\s*[\"']closed",
    re.IGNORECASE,
)


def _string_findings(text: str) -> str | None:
    """Flag a GraphQL mutation, or a GitHub URL, that merges, approves, closes or labels."""
    if _DANGEROUS_MUTATION.search(text):
        return "GitHub GraphQL merge/approve/close/label mutation"
    if _GITHUB_REST_WRITE.search(text) or _GITHUB_MERGE_PATH.search(text):
        return "GitHub merge/review/label URL (method not visible to a text scan)"
    if _GITHUB_JSON_CLOSE.search(text):
        return "GitHub URL with a JSON state=closed body"
    return None


def _api_write(rest: list[str]) -> str | None:
    """Flag a ``gh api`` call that is not a GET and either matches ``_DANGEROUS_API`` or has a body
    this scan cannot read.

    A call is a non-GET when it sets ``-X``/``--method`` to anything but GET, or carries a
    ``-f``/``-F``/``--field``/``--raw-field``/``--input`` flag without an explicit GET (gh then sends a
    POST). ``_DANGEROUS_API`` is searched over the whole argv joined by spaces: a plain substring
    match, NOT scoped to the endpoint path, so a dangerous name in any argument counts. A non-GET call
    with ``--input`` or an ``-F``/``--field`` value containing ``=@`` is flagged regardless (fail
    closed: gh reads that body from a file). Lowercase ``-f``/``--raw-field`` send the literal text, so
    ``-f query=@file`` is just a string and is judged by ``_DANGEROUS_API`` alone.
    """
    method_get = False
    writes = False
    opaque = False
    for k, t in enumerate(rest):
        nxt = rest[k + 1] if k + 1 < len(rest) else ""
        if t == "--input" or t.startswith("--input="):
            opaque = True
        elif t in ("-F", "--field"):
            opaque = opaque or "=@" in nxt
        elif t.startswith(("-F", "--field=")) and "=@" in t:
            opaque = True
        if t in ("-X", "--method"):
            nxt = rest[k + 1].upper() if k + 1 < len(rest) else ""
            method_get = method_get or nxt == "GET"
            writes = writes or nxt != "GET"
        elif t.startswith("--method="):
            v = t.split("=", 1)[1].upper()
            method_get = method_get or v == "GET"
            writes = writes or v != "GET"
        elif t.startswith("-X"):
            v = t[2:].removeprefix("=").upper()
            method_get = method_get or v == "GET"
            writes = writes or v != "GET"
    has_field = any(t.startswith(("-f", "-F", "--field", "--raw-field", "--input")) for t in rest)
    if has_field and not method_get:
        writes = True  # gh api turns a field into a POST unless the method is GET
    if not writes:
        return None
    if opaque:
        return "gh api write with a body read from a file (--input / -F x=@file)"
    if _DANGEROUS_API.search(" ".join(rest)):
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
            # A short-flag cluster (`-a`, `-ab`) approves when it is all letters, contains `a`
            # and is not the value of -b/--body.
            for k, t in enumerate(rest):
                if k and rest[k - 1] in ("-b", "--body"):
                    continue
                if t.startswith("--approve") or (re.fullmatch(r"-[A-Za-z]+", t) and "a" in t):
                    return "gh pr review --approve"
            return None
        if verb in {("pr", "edit"), ("issue", "edit")}:
            if any(t.startswith(("--add-label", "--remove-label")) for t in rest):
                return f"gh {verb[0]} edit labels"
            return None
        if verb in {("pr", "create"), ("issue", "create")}:
            return f"gh {verb[0]} create --label" if _create_labels(rest) else None
        if verb == ("repo", "edit"):
            if any(t.startswith("--enable-auto-merge") for t in rest):
                return "gh repo edit --enable-auto-merge"
            return None
        return f"gh {verb[0]} {verb[1]}"
    if len(words) >= 2 and words[0] == "label" and words[1] != "list":
        return f"gh label {words[1]}"
    if words and words[0] == "api":
        return _api_write(words[1:])
    return None


_SHELLS = ("sh", "bash", "zsh", "dash", "ksh")
# Words that can stand before a command: wrappers, shell keywords and grouping.
_CMD_PREFIXES = (
    "env", "sudo", "time", "command", "exec", "timeout", "nohup", "nice", "xargs",
    "if", "then", "else", "elif", "while", "until", "do", "!", "{", "{}",
)  # fmt: skip


def _is_gh(token: str) -> bool:
    """``gh`` or ``gh.exe``, bare or as the last part of a / or \\ path."""
    return re.split(r"[\\/]", token)[-1] in ("gh", "gh.exe")


def _gh_index(toks: list[str]) -> int | None:
    """Index of ``gh`` in command position: any path ending in ``/gh``, or the first word after
    leading ``_CMD_PREFIXES``, ``VAR=value`` assignments, flags and numbers or durations
    (``timeout 30``, ``nice -n 10``)."""
    for i, t in enumerate(toks):
        if re.search(r"[\\/]gh(?:\.exe)?$", t):
            return i
    i = 0
    while i < len(toks) and (
        toks[i] in _CMD_PREFIXES
        or toks[i].startswith("-")
        or re.match(r"\w+=", toks[i])
        or re.fullmatch(r"\d+(?:\.\d+)?[smhd]?", toks[i])
    ):
        i += 1
    return i if i < len(toks) and _is_gh(toks[i]) else None


def _shell_findings(text: str, depth: int = 0) -> str | None:
    """Scan a shell string for a mutating gh call.

    Joins backslash and indented-flag continuations, splits on ``&&``, ``||``, ``;``, newline,
    ``|``, ``&``, ``$(``, backtick and ``(``, then shlex-splits each segment (whitespace split when
    quoting is unbalanced). A token whose basename is sh/bash/zsh/dash/ksh followed by a short-flag
    cluster containing ``c`` (``-c``, ``-lc``, ``-ec``) has its next token scanned recursively;
    beyond three nested levels the string is flagged rather than skipped. gh is only matched in
    command position (see ``_gh_index``), so ``echo gh pr merge`` is not a hit.
    """
    if depth > 3:
        return "sh -c nesting too deep to scan"
    text = text.replace("\\\n", " ")
    text = re.sub(r"\n\s+(?=-)", " ", text)  # an indented flag line continues the command
    for segment in re.split(r"&&|\|\||;|\n|\||&|\$\(|`|\(", text):
        try:
            toks = shlex.split(segment, posix=True)
        except ValueError:
            toks = segment.split()
        for idx, tok in enumerate(toks):
            if tok == "eval" and idx + 1 < len(toks):
                hit = _shell_findings(" ".join(toks[idx + 1 :]), depth + 1)
                if hit:
                    return hit
            if Path(tok).name in _SHELLS:
                c_at = next(
                    (
                        j
                        for j in range(idx + 1, len(toks))
                        if re.fullmatch(r"-[a-z]*c[a-z]*", toks[j])
                    ),
                    None,
                )
                if c_at is not None and c_at + 1 < len(toks):
                    hit = _shell_findings(toks[c_at + 1], depth + 1)
                    if hit:
                        return hit
        gh_at = _gh_index(toks)
        if gh_at is not None:
            hit = _is_write(toks[gh_at + 1 :])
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


# Helpers that take gh's words as positional arguments: `self._run_gh("pr", "merge", n)`, or
# as one list: `run_gh(["pr", "merge", n])`.
_GH_WRAPPERS = frozenset({"_call", "_graphql", "_run_gh", "run_gh", "_gh", "gh"})


def _wrapper_words(callee: str, node: ast.Call) -> list[str]:
    """The gh words a wrapper call stands for."""
    args = node.args
    if len(args) == 1 and isinstance(args[0], (ast.List, ast.Tuple)):
        toks = _str_args(args[0])
    else:
        toks = _str_args(node)
    if callee == "_graphql":  # pr_watcher_github: gh api graphql -f query=<first argument>
        return ["api", "graphql", "-f", f"query={toks[0] if toks else 'X'}"]
    if callee == "_call" and toks[:1] != ["api"]:  # _call always wraps `gh api`
        return ["api", *toks]
    if toks and toks[0].startswith("-"):
        return ["api", *toks]  # `_gh("--method", "PUT", ...)` is gh api
    return toks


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
            gh_at = next((i for i, t in enumerate(toks) if _is_gh(t)), None)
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
                hit = _is_write(_wrapper_words(callee, node))
                if hit:
                    findings.append((node.lineno, f"wrapper call: {hit}"))
        elif (
            isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip
        ):
            hit = _shell_findings(node.value) or _string_findings(node.value)
            if hit:
                findings.append((node.lineno, hit))
        elif isinstance(node, ast.JoinedStr):
            joined = "".join(
                part.value
                if isinstance(part, ast.Constant) and isinstance(part.value, str)
                else "X"
                for part in node.values
            )
            hit = _shell_findings(joined) or _string_findings(joined)
            if hit:
                findings.append((node.lineno, f"f-string: {hit}"))
    return findings


_MERGE_COMPONENT = "verdict/orchestration/merge_submit.py"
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
    sanctioned: list[str] = []
    for path in py_files:
        try:
            source = path.read_text(encoding="utf-8")
        except OSError as exc:
            violations.append(f"{path}: could not read file: {exc}")
            continue
        # An unparsable file is reported as a finding, so the walk fails closed.
        findings = find_forbidden_gh_calls(source)
        for line, description in findings:
            rel = path.relative_to(_VERDICT_DIR.parent).as_posix()
            if rel == _MERGE_COMPONENT and description == "gh pr merge":
                sanctioned.append(f"{rel}:{line}")
                continue
            violations.append(f"{rel}:{line}: {description}")

    # ADR-052 Amendment 1: one merge command, in the one component that guards it.
    assert len(sanctioned) == 1, sanctioned
    source = (_VERDICT_DIR.parent / _MERGE_COMPONENT).read_text(encoding="utf-8")
    assert "--admin" not in source and "--auto" not in source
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
        "verdict/intake_reads.py",
        "verdict/orchestration/ci_repair_evidence.py",
        "verdict/orchestration/deliver_publish.py",
        "verdict/orchestration/merge_submit.py",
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
        pytest.param(
            'import subprocess\nsubprocess.run(["gh", "api", "-X", "PUT", "repos/o/r/pulls/1/merge", "-t", "repos/o/r/actions/runs/1/rerun"])',
            id="put_merge_with_trailing_template_arg",
        ),
    ],
)
def test_detector_trips_on_global_flag_short_cluster_shell_separator_and_put_merge_forms(
    snippet: str,
) -> None:
    assert find_forbidden_gh_calls(snippet), snippet


# Runtime-built argv a text scan cannot see. This list is PARTIAL: it pins a few known
# undetected forms so nobody mistakes the scan for a proof; it does not enumerate every gap.
# If one of these ever starts being detected, move it to a tripwire list above.
@pytest.mark.parametrize(
    "snippet",
    [
        'import subprocess\nsubprocess.run(["gh", "pr", verb, "1"])',
        'import subprocess\nsubprocess.run(["gh", "api", "-X" + m, "repos/o/r/pulls/1/merge"])',
        'import shutil, subprocess\nsubprocess.run([shutil.which("gh"), "pr", "merge", "1"])',
        'import subprocess\nGH = "gh"\nsubprocess.run([GH, "pr", "merge", "1"])',
        'import os\nos.system("gh pr " + "merge 1")',
        'import os\nos.system("gh pr {} 1".format("merge"))',
        'import os\nos.system("gh pr %s 1" % "merge")',
        'import subprocess\nsubprocess.run(["gh"] + ["pr", "merge", "1"])',
        'import subprocess\nsubprocess.run(["gh", *("pr", "merge"), "1"])',
        'getattr(client, "_" + "call")("repos/o/r/pulls/1/merge", "--method", "PUT")',
        # A close sent as a JSON body: the state is a dict value, not a string the scan reads.
        'import httpx\nhttpx.patch(f"https://api.github.com/repos/{o}/{r}/pulls/{n}", json={"state": "closed"})',
        # A merge path joined to its base at runtime: the string alone does not start with one.
        'import httpx\nhttpx.put(base + f"/pulls/{n}/merge")',
        'from urllib.parse import urljoin\nimport httpx\nhttpx.put(urljoin(base, f"repos/{o}/{r}/pulls/{n}/merge"))',
    ],
)
def test_known_undetected_forms_are_pinned_not_exhaustive(snippet: str) -> None:
    assert not find_forbidden_gh_calls(snippet), snippet


def _nested_sh(cmd: str, levels: int) -> str:
    for _ in range(levels):
        cmd = "sh -c " + shlex.quote(cmd)
    return cmd


@pytest.mark.parametrize(
    "snippet",
    [
        "import os\nos.system(\"bash -lc 'gh pr merge 1'\")",
        "import os\nos.system(\"sh -ec 'gh pr merge 1'\")",
        "import os\nos.system(\"dash -c 'gh pr merge 1'\")",
        "import os\nos.system(\"ksh -c 'gh pr merge 1'\")",
        'import os\nos.system("x=$(gh pr merge 1)")',
        'import os\nos.system("echo `gh pr merge 1`")',
        'import os\nos.system("(gh pr merge 1)")',
        'import os\nos.system("sleep 1 & gh pr merge 1")',
        'import os\nos.system("env FOO=1 gh pr merge 1")',
        'import os\nos.system("sudo gh pr merge 1")',
        'import os\nos.system("echo hi /usr/bin/gh pr merge 1")',
        f"import os\nos.system({_nested_sh('echo hi', 5)!r})",
        'import subprocess\nsubprocess.run(["gh", "api", "-X", "POST", "repos/o/r/x", "--input", "body.json"])',
        'import subprocess\nsubprocess.run(["gh", "api", "repos/o/r/x", "--input=body.json"])',
        'import subprocess\nsubprocess.run(["gh", "api", "repos/o/r/x", "-F", "body=@f.txt"])',
        'import subprocess\nsubprocess.run(["gh", "api", "repos/o/r/x", "--field=body=@f.txt"])',
    ],
)
def test_detector_trips_on_shell_wrapper_subshell_and_opaque_input_forms(snippet: str) -> None:
    assert find_forbidden_gh_calls(snippet), snippet


@pytest.mark.parametrize(
    "snippet",
    [
        'import subprocess\nsubprocess.run(["gh", "api", "-X=GET", "repos/o/r/pulls/1/merge"])',
        'import subprocess\nsubprocess.run(["gh", "api", "graphql", "-f", "query=@file"])',
        'import subprocess\nsubprocess.run(["gh", "api", "-X", "GET", "repos/o/r/x", "-F", "q=@f"])',
        'import subprocess\nsubprocess.run(["gh", "pr", "review", "1", "--comment", "-b", "- add a test"])',
        "import os\nos.system(\"gh pr review 1 --comment -b '- add a test'\")",
        'import os\nos.system("echo gh pr merge 1")',
    ],
)
def test_detector_leaves_get_literal_field_comment_and_echo_forms_alone(snippet: str) -> None:
    assert not find_forbidden_gh_calls(snippet), snippet


@pytest.mark.parametrize(
    "snippet",
    [
        'import subprocess\nsubprocess.run(["gh", "pr", "create", "--draft", "--label", "merge:auto"])',
        'import subprocess\nsubprocess.run(["gh", "pr", "create", "--label=merge:auto"])',
        'import subprocess\nsubprocess.run(["gh", "pr", "create", "-l", "merge:auto"])',
        'import subprocess\nsubprocess.run(["gh", "pr", "create", "-dl", "merge:auto"])',
        'import subprocess\nsubprocess.run(["gh", "pr", "create", "-lmerge:auto"])',
        'import subprocess\nsubprocess.run(["gh", "--repo", "o/r", "issue", "create", "-t", "x", "-l", "bug"])',
        'import os\nos.system(f"gh pr create --draft --title {t} --label merge:auto")',
        'class A:\n    def go(self, b):\n        self._run_gh("issue", "create", "--label", b)',
    ],
)
def test_detector_trips_on_label_at_create(snippet: str) -> None:
    """A label applied by ``gh pr create`` / ``gh issue create`` is a label call."""
    assert find_forbidden_gh_calls(snippet), snippet


@pytest.mark.parametrize(
    "snippet",
    [
        # The argv shape verdict deliver uses today (deliver_publish.create_draft_pr).
        'import subprocess\nsubprocess.run(["gh", "pr", "create", "--draft", "--base", b, "--head", h, "--title", t, "--body-file", f])',
        'import subprocess\nsubprocess.run(["gh", "pr", "create", "--title", "-l", "--body-file", "b.md"])',
        'import subprocess\nsubprocess.run(["gh", "pr", "create", "-tlabel", "-dfw"])',
        "import os\nos.system(\"gh issue create -t bug -b '-l is a flag'\")",
    ],
)
def test_detector_leaves_create_without_label_alone(snippet: str) -> None:
    assert not find_forbidden_gh_calls(snippet), snippet


# ---------------------------------------------------------------------------
# Review of 983fab5: GitHub channels the repository really uses, and shell forms
# ---------------------------------------------------------------------------

_MERGE_MUTATION = 'mutation{mergePullRequest(input:{pullRequestId:"x"}){clientMutationId}}'


@pytest.mark.parametrize(
    "snippet",
    [
        # pr_watcher_github._graphql is the live GraphQL channel; _call always wraps `gh api`.
        f"class C:\n    def go(self):\n        self._graphql({_MERGE_MUTATION!r}, {{}})",
        f"_MERGE = {_MERGE_MUTATION!r}\nclass C:\n    def go(self):\n        self._graphql(_MERGE, {{}})",
        'Q = "mutation { addLabelsToLabelable(input: {labelableId: $id}) { clientMutationId } }"',
        'Q = "mutation($id: ID!) { enqueuePullRequest(input: {pullRequestId: $id}) { clientMutationId } }"',
        'Q = "mutation { updatePullRequest(input: {pullRequestId: $id, state: CLOSED}) { clientMutationId } }"',
        'class C:\n    def go(self, o, r, n):\n        self._call(f"repos/{o}/{r}/pulls/{n}/merge", "--method", "PUT")',
        'class C:\n    def go(self, o, r, n):\n        self._call(f"repos/{o}/{r}/issues/{n}/labels", "-f", "labels[]=merge:auto")',
        'run_gh(["pr", "merge", "1"])',
        # POST /repos/{owner}/{repo}/merges merges a branch with no pull request.
        'import subprocess\nsubprocess.run(["gh", "api", "-X", "POST", "repos/o/r/merges", "-f", "base=main", "-f", "head=x"])',
        # Calls that do not go through gh at all.
        'import urllib.request\nurllib.request.Request(f"https://api.github.com/repos/{o}/{r}/pulls/{n}/merge", method="PUT")',
        'import httpx\nhttpx.put("https://api.github.com/repos/o/r/pulls/1/merge")',
        'import httpx\nhttpx.post(f"https://api.github.com/repos/{o}/{r}/merges", json={})',
        'import os\nos.system("curl -X PUT https://api.github.com/repos/o/r/pulls/1/merge")',
        # A REST merge whose host comes from a variable or a module constant.
        "import urllib.request\nurllib.request.Request(f'{base}/pulls/{n}/merge', method='PUT')",
        "_API = 'https://api.github.com'\nimport httpx\nhttpx.post(f'{_API}/repos/{o}/{r}/merges', json={})",
        # A close sent as a JSON body inside a curl string.
        'import os\nos.system(\'curl -X PATCH https://api.github.com/repos/o/r/pulls/1 -d {"state":"closed"}\')',
        # More GraphQL mutations: reopen, lock, label create, and a quoted value before state.
        'Q = "mutation { reopenPullRequest(input: {pullRequestId: $id}) { clientMutationId } }"',
        'Q = "mutation { lockLockable(input: {lockableId: $id}) { clientMutationId } }"',
        'Q = "mutation { createLabel(input: {repositoryId: $r, name: \\"merge:auto\\", color: \\"fff\\"}) { label { id } } }"',
        "Q = 'mutation { updatePullRequest(input: {pullRequestId: \"x\", state: CLOSED}) { clientMutationId } }'",
    ],
)
def test_detector_trips_on_graphql_call_wrapper_merges_and_non_gh_forms(snippet: str) -> None:
    assert find_forbidden_gh_calls(snippet), snippet


@pytest.mark.parametrize(
    "snippet",
    [
        'import os\nos.system("timeout 30 gh pr merge 1")',
        'import os\nos.system("timeout --signal=KILL 5m gh pr merge 1")',
        'import os\nos.system("echo 1 | xargs -n1 gh pr merge")',
        'import os\nos.system("if gh pr merge 1; then echo ok; fi")',
        'import os\nos.system("{ gh pr merge 1; }")',
        'import os\nos.system("! gh pr merge 1")',
        "import os\nos.system(\"eval 'gh pr merge 1'\")",
        'import os\nos.system("nohup gh pr merge 1")',
        'import subprocess\nsubprocess.run(["gh.exe", "pr", "merge", "1"])',
        'import os\nos.system("gh.exe pr merge 1")',
        'import subprocess\nsubprocess.run(["gh", "label", "create", "merge:auto"])',
        'import subprocess\nsubprocess.run(["gh", "issue", "delete", "1", "--yes"])',
        'import subprocess\nsubprocess.run(["gh", "repo", "edit", "--enable-auto-merge"])',
        'import subprocess\nsubprocess.run(["gh", "pr", "lock", "1"])',
        'import os\nos.system("gh issue lock 1")',
    ],
)
def test_detector_trips_on_prefixed_shell_forms_and_more_verbs(snippet: str) -> None:
    assert find_forbidden_gh_calls(snippet), snippet


@pytest.mark.parametrize(
    "snippet",
    [
        # The read forms pr_watcher_github and worktree_registry use today.
        'Q = "query($owner: String!) { repository(owner: $owner) { pullRequests(first: 50, labels: [$l]) { nodes { number } } } }"',
        'class C:\n    def go(self, q):\n        self._graphql(q, {"owner": "o"})',
        'class C:\n    def go(self, o, n, j):\n        self._call("--method", "POST", f"repos/{o}/{n}/actions/jobs/{j}/rerun")',
        'class C:\n    def go(self):\n        self._call("repos/o/r/pulls", "--method", "GET")',
        'import urllib.request\nurllib.request.urlopen("https://api.github.com/repos/o/r/commits?path=x&per_page=1")',
        'import subprocess\nsubprocess.run(["gh", "label", "list"])',
        'import subprocess\nsubprocess.run(["gh", "repo", "edit", "--description", "x"])',
        'x = "mutation testing finds weak tests"',
        'import os\nos.system("timeout 30 gh pr view 1")',
    ],
)
def test_detector_leaves_read_graphql_rest_and_prose_alone(snippet: str) -> None:
    assert not find_forbidden_gh_calls(snippet), snippet


_SCRIPTS_DIR = Path(__file__).parent.parent / "scripts"


def test_no_script_invokes_a_mutating_github_call() -> None:
    """``scripts/`` runs with the operator's gh login too, so it gets the same scan."""
    py_files = sorted(_SCRIPTS_DIR.rglob("*.py"))
    assert len(py_files) >= 20, f"only {len(py_files)} scripts found; has scripts/ moved?"
    violations = [
        f"{path.relative_to(_SCRIPTS_DIR.parent)}:{line}: {description}"
        for path in py_files
        for line, description in find_forbidden_gh_calls(path.read_text(encoding="utf-8"))
    ]
    assert not violations, "\n".join(violations)
